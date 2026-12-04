"""Bound foreground comparisons and publish reusable pages through durable jobs."""

import json
from collections import Counter
from contextlib import contextmanager
from itertools import batched
from tempfile import TemporaryFile
from time import monotonic

from sqlalchemy import insert, select

from ..jobs import Checkpoint
from ..models import Job, Project, uid
from ..service import DomainError, sha
from .compare import compare_scopes
from .service import VersionService
from .state_tree import encode

KIND = "version_compare"
PAGE_SIZE = 100
FOREGROUND_SECONDS = 0.70
LEGACY_ROWS = 2000
RESULT_STAGE = "VERSION_COMPARISON"
RESULT_FORMAT = "vks.comparison.pages.v3"
DOMAIN_RESULT_FORMAT = "vks.comparison.pages.v2"
LEGACY_RESULT_FORMAT = "vks.comparison.pages.v1"


class ComparisonBudgetExceeded(Exception):
    pass


def _scopes(versions, session, pid, pair):
    for side in ("from", "to"):
        if release := pair.get(f"{side}_release"):
            versions._named(session, pid, release)
        else:
            versions._commit(session, pid, pair[f"{side}_commit"])


def _task(job):
    return {"job_id": job.id, "state": job.state, "error": job.error_json.get("message")}


def _page_index(index):
    return f"{index:064x}"


class ComparisonJobs:
    def __init__(self, versions):
        self.versions = versions
        self.service = versions.service

    def compare(self, actor, pid, payload):
        offset, limit = payload.get("offset", 0), payload.get("limit", 100)
        domain = payload.get("domain")
        pair = {key: value for key, value in payload.items() if key not in {"offset", "limit", "domain"}}
        fingerprint = sha(encode([RESULT_FORMAT, pair]))
        with self.versions.reading.db() as s:
            self.versions._authorize(s, actor, pid)
            found = self._find(s, actor, pid, fingerprint)
            if found is not None:
                _scopes(self.versions, s, pid, pair)
                return self._result(s, found, offset, limit, domain)

        deadline = monotonic() + FOREGROUND_SECONDS

        def checkpoint():
            if monotonic() > deadline:
                raise ComparisonBudgetExceeded

        def preflight(cost):
            if cost > LEGACY_ROWS:
                raise ComparisonBudgetExceeded
            checkpoint()

        try:
            return compare_scopes(
                self.versions, actor, pid, payload, checkpoint=checkpoint, preflight=preflight, statistics=True,
            )
        except ComparisonBudgetExceeded:
            pass

        with self.service.db() as s:
            self.versions._authorize(s, actor, pid)
            s.scalar(select(Project.id).where(Project.id == pid).with_for_update())
            _scopes(self.versions, s, pid, pair)
            job = self._find(s, actor, pid, fingerprint)
            if job is None:
                job = self.service._new_job(s, actor, pid, KIND, {"pair": pair, "fingerprint": fingerprint})
            return self._result(s, job, offset, limit, domain)

    @staticmethod
    def _find(session, actor, pid, fingerprint):
        return session.scalar(
            select(Job).where(
                Job.project_id == pid,
                Job.created_by == actor.id,
                Job.kind == KIND,
                Job.input_json["fingerprint"].as_string() == fingerprint,
                Job.state.not_in(("failed", "cancelled")),
            ).order_by(Job.created_at.desc()).limit(1)
        )

    def read(self, actor, pid, job_id, offset, limit, domain=None):
        with self.versions.reading.db() as s:
            self.versions._authorize(s, actor, pid)
            job = s.get(Job, job_id)
            if not job or (job.project_id, job.kind, job.created_by) != (pid, KIND, actor.id):
                raise DomainError("VKS_NOT_FOUND", "未找到版本对比任务", 404)
            _scopes(self.versions, s, pid, job.input_json["pair"])
            return self._result(s, job, offset, limit, domain)

    @staticmethod
    def _result(session, job, offset, limit, domain=None):
        if job.state != "succeeded":
            return _task(job)
        result = dict(job.result_json)
        page_counts = result.pop("_domain_pages", None)
        result_format = result.pop("_result_format", DOMAIN_RESULT_FORMAT if page_counts is not None else LEGACY_RESULT_FORMAT)
        if domain:
            if page_counts is None or domain not in result["domain_counts"]:
                raise DomainError("VKS_CONTENT_UNAVAILABLE", "该旧对比结果未包含分类统计，请重新比较", 409)
            result["total"] = result["domain_counts"][domain]
        stop = min(result["total"], offset + limit)
        if stop <= offset:
            return {**result, "items": [], "next_offset": None}
        if domain:
            indexes, start, seen = [], None, 0
            for index, counts in enumerate(page_counts):
                count = counts.get(domain, 0)
                if count and seen + count > offset:
                    indexes.append(_page_index(index))
                    if start is None:
                        start = offset - seen
                seen += count
                if seen >= stop:
                    break
            if start is None:
                raise DomainError("VKS_CONTENT_UNAVAILABLE", "版本对比分类结果不完整，请重试任务", 409)
        else:
            first, last = offset // PAGE_SIZE, (stop - 1) // PAGE_SIZE
            indexes = [_page_index(index) for index in range(first, last + 1)]
            start = offset - first * PAGE_SIZE
        pages = session.scalars(
            select(Checkpoint.result_json)
            .where(
                Checkpoint.job_id == job.id,
                Checkpoint.stage == RESULT_STAGE,
                Checkpoint.processor_version == result_format,
                Checkpoint.input_hash.in_(indexes),
            )
            .order_by(Checkpoint.input_hash)
        ).all()
        if len(pages) != len(indexes):
            raise DomainError("VKS_CONTENT_UNAVAILABLE", "版本对比结果不完整，请重试任务", 409)
        items = [
            item for page in pages for item in page["items"]
            if not domain or item["domain"] == domain
        ][start : start + stop - offset]
        if len(items) != stop - offset:
            raise DomainError("VKS_CONTENT_UNAVAILABLE", "版本对比结果不完整，请重试任务", 409)
        return {**result, "items": items, "next_offset": stop if stop < result["total"] else None}


@contextmanager
def build_comparison(service, actor, pid, pair, cancelled):
    calls = 0

    def checkpoint():
        nonlocal calls
        calls += 1
        if calls % 128 == 0:
            cancelled()

    cancelled()
    with TemporaryFile(mode="w+t", encoding="utf-8", dir=service.data_dir) as changes:
        summary = compare_scopes(
            VersionService(service), actor, pid, pair, checkpoint=checkpoint,
            collect=lambda item: changes.write(json.dumps(item, ensure_ascii=False) + "\n"),
            statistics=True,
        )
        changes.seek(0)
        summary.pop("items")
        summary.pop("next_offset")
        yield summary, changes


def complete_comparison(service, session, actor, job, output):
    versions = VersionService(service)
    versions._authorize(session, actor, job.project_id)
    _scopes(versions, session, job.project_id, job.input_json["pair"])
    summary, changes = output
    domain_pages = []

    def pages():
        for index, page in enumerate(batched(changes, PAGE_SIZE)):
            items = [json.loads(line) for line in page]
            domain_pages.append(dict(Counter(item["domain"] for item in items)))
            yield {
                "id": uid(),
                "job_id": job.id,
                "stage": RESULT_STAGE,
                "input_hash": _page_index(index),
                "processor_version": RESULT_FORMAT,
                "result_json": {"items": items},
            }

    for batch in batched(pages(), 16):
        session.execute(insert(Checkpoint), list(batch))
    return {**summary, "_domain_pages": domain_pages, "_result_format": RESULT_FORMAT}
