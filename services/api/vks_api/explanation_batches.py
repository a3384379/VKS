"""Saved prototype explanations and durable batches that fill missing ones."""

import json
import re
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from math import ceil, floor
from typing import Annotated

from fastapi import Depends, Header, Query, Request
from pydantic import Field
from sqlalchemy import func, select

from .ai_gateway import ModelPolicy, ModelUsage
from .association_limits import host_request_ceiling
from .association_pressure import ASSOCIATION_PRESSURE
from .chatgpt_plan import require_api_key_batch
from .exports import allow_artifact, canonical, digest, read_original
from .interactive import InteractiveKnowledgeService
from .jobs import current_actor, job_timing
from .lecture_validation import RULE, inspect_lecture, lecture_citations
from .materials import MaterialService
from .models import Analysis, Artifact, Job, Project, Relation, Revision, now
from .prototype_contracts import PrototypeEnvelope
from .prototype_edit import Input, Ref, _artifact, version
from .reading import ReadingService, chunks, review_policy_scope, revision_policy
from .reassociation_batches import MIGRATION_BLOCKED, pending_migration
from .service import DomainError, future

KIND = "explanation_batch"
ACTIVE = ("queued", "running", "retry_wait", "cancelling")


def _records(service, s, pid, bindings, caps, *, cutoff=None, unordered=False, reserved=None):
    """Return the saved text only when the exact binding and full source set match."""
    # Saving a Studio version clones relation rows. The immutable point and
    # exact prototype anchor survive that clone, but the relation ID does not.
    by_anchor = {(row["point_revision_id"], anchor_digest(row)): row for row in bindings}
    found = set()
    for batch in chunks({point for point, _ in by_anchor}):
        query = select(Artifact).where(
            Artifact.project_id == pid,
            Artifact.kind == "generated",
            Artifact.relative_path.startswith("prototype-explanations/"),
            Artifact.metadata_json["point_revision_id"].as_string().in_(batch),
        )
        if cutoff:
            query = query.where(Artifact.created_at <= cutoff)
        artifacts = list(s.scalars(query.order_by(Artifact.created_at.desc(), Artifact.id.desc())))
        # Prime only authorized catalogue rows. Keep strong references while
        # read_original verifies each object's bytes and the artifact digest.
        if len(batch) > 1 and s.info.get("vks_read_only"):
            from .object_store import ObjectCatalog

            keys = {a.object_key for a in artifacts if allow_artifact(a, caps, s)
                    and (a.metadata_json.get("point_revision_id"), a.metadata_json.get("anchor_digest")) in by_anchor}
            _catalogue = [row for group in chunks(keys) for row in s.scalars(
                select(ObjectCatalog).where(ObjectCatalog.hash.in_(group))
            )]
        for artifact in artifacts:
            meta = artifact.metadata_json
            binding = by_anchor.get((meta.get("point_revision_id"), meta.get("anchor_digest")))
            if (
                not binding
                or binding["id"] in found
                or (meta.get("section_ids") != binding["section_ids"] and (
                    not unordered or sorted(meta.get("section_ids") or []) != sorted(binding["section_ids"])
                ))
            ):
                continue
            # A revoked pinned lecture must never silently fall back to an older answer.
            found.add(binding["id"])
            # Write-side callers must distinguish "no record" from a hidden
            # or damaged latest revision. Only retain the supplied binding ID.
            if reserved is not None:
                reserved.add(binding["id"])
            if not allow_artifact(artifact, caps, s):
                continue
            data = json.loads(read_original(service, artifact))
            if not data.get("section_ids") or not set(data["section_ids"]) <= set(binding["section_ids"]):
                continue
            yield binding["id"], artifact, data


@dataclass
class Lecture:
    artifact_id: str
    original: dict
    status: str
    candidate: dict | None = None
    gaps: tuple = ()
    verified_inputs: bool = False


def source_role(row):
    inspected = row.metadata_json.get("origin") == "prototype_inspection" or "· 原型核对 " in row.name
    return "prototype" if inspected else "document"


def _roles(rows):
    # The point may already cite a prototype chapter in its own numbered prose.
    # Only the separate evidence renewal path adds a proof outside that sequence.
    direct = rows[0].metadata_json.get("citation_revision_ids", [])
    return ["supplement" if source_role(r) == "prototype" and r.id not in direct else source_role(r) for r in rows[1:]]


def _assess(artifact, data, revisions):
    """Re-evaluate legacy artifacts in memory. Never mutate the historical answer."""
    from .interactive_ai import SCHEMA

    meta = artifact.metadata_json
    blocked = Lecture(artifact.id, data, "gap")
    ids = [meta["point_revision_id"], *meta["section_ids"]]
    rows = [revisions.get(rid) for rid in ids]
    if (any(not r or r.project_id != artifact.project_id for r in rows)
            or len(set(ids)) != len(ids)
            or data.get("confidence", 1) < 0.7):
        return blocked
    proof = meta.get("input_revision_provenance", [])
    if (not isinstance(proof, list) or any(not isinstance(p, dict) for p in proof)):
        return blocked
    if [(p.get("revision_id"), p.get("sha256"), p.get("artifact_id"), p.get("entity_id")) for p in proof] != [
        (r.id, r.content_sha256, r.artifact_id, r.entity_id) for r in rows
    ]:
        return blocked
    roles = _roles(rows)
    if meta.get("lecture_roles", roles) != roles:
        return blocked
    chosen = data["section_ids"]
    if len(set(chosen)) != len(chosen):
        return blocked

    # Distinguish intact historical bytes with citation gaps from an
    # invalid receipt. Neither establishes that the lecture is reusable.
    blocked.verified_inputs = True

    def valid(answer):
        groups = lecture_citations(answer["explanation"], chosen)
        if not groups or "supplement" not in roles:
            return bool(groups)
        # Keep static observations distinct from independent business material.
        prototype = [row.id for row, role in zip(rows[1:], roles, strict=True) if role == "supplement"]
        return (prototype == chosen[:1] and set(groups[0]) == {"1"}
                and ("document" not in roles or len(chosen) > 1)
                and list(dict.fromkeys(n for group in groups for n in group))
                == [str(i + 1) for i in range(len(chosen))])

    if valid(data):
        if meta.get("preserved_status"):
            return Lecture(artifact.id, data, "gap")
        return Lecture(artifact.id, data, "reusable", verified_inputs=True)
    candidate = {**data, "unknowns": list(data.get("unknowns", []))}
    move_lecture_gap(candidate, SCHEMA["properties"]["unknowns"])
    if candidate["explanation"] != data["explanation"] and valid(candidate):
        return Lecture(artifact.id, data, "local", candidate, verified_inputs=True)
    groups, gaps = inspect_lecture(candidate["explanation"], chosen)
    if not gaps or len(gaps) > 8 or len(chosen) > 3:
        return blocked
    covered = {n for group in groups for n in group}
    if len(chosen) - len(covered) > len(gaps):
        return blocked
    return Lecture(artifact.id, data, "pending", candidate, tuple(gaps), verified_inputs=True)


def assess_explanations(service, s, pid, bindings, caps, *, unordered=False, cutoff=None, reserved=None):
    records = list(_records(service, s, pid, bindings, caps, unordered=unordered, cutoff=cutoff, reserved=reserved))
    ids = {rid for _, artifact, _ in records for rid in [
        artifact.metadata_json["point_revision_id"], *artifact.metadata_json["section_ids"],
    ]}
    revisions = {r.id: r for r in ReadingService(service).revision_rows(s, ids, metadata_only=True)}
    return {key: _assess(artifact, data, revisions) for key, artifact, data in records}


def saved_explanations(service, s, pid, bindings, caps, *, cutoff=None, unordered=False, historical=False):
    if historical:
        if not cutoff:
            raise ValueError("Historical lectures need a frozen cutoff")
        return {k: (a.id, data) for k, a, data in _records(service, s, pid, bindings, caps,
                                                         cutoff=cutoff, unordered=unordered)}
    states = assess_explanations(service, s, pid, bindings, caps, unordered=unordered, cutoff=cutoff)
    return {k: (v.artifact_id, v.original) for k, v in states.items() if v.status == "reusable"}


def anchor_digest(binding):
    return digest(canonical([binding["package_id"], binding["target"]]))


def binding_reference(binding):
    return {
        "id": binding["id"],
        "point_revision_id": binding["point_revision_id"],
        "section_ids": [section["revision_id"] for section in binding["sections"]],
        "package_id": binding["package_id"],
        "target": binding["target"],
    }


def readable_capabilities(service, s, actor, pid):
    source = service._can(s, actor, pid, "source:read")
    return {
        "allowed_source": source,
        "allowed_confidential": source,
        "allowed_trace": service._can(s, actor, pid, "trace:read"),
    }


def move_lecture_gap(answer, limits):
    """Keep one explicitly labelled final uncertainty in the non-evidence field."""
    from markdown_it import MarkdownIt

    if re.search(r"\r(?!\n)", answer["explanation"]):
        return
    text = answer["explanation"].rstrip()
    body, separator, last = text.rpartition("\n")
    if not separator or not body.rstrip(" \t\r").endswith("\n") or not body.strip():
        return
    match = re.fullmatch(r"\*\*(?:资料缺口|未证实事项)：\*\*[ \t]*(.+)", last)
    if not match or len(last) > limits["items"]["maxLength"] or len(answer["unknowns"]) >= limits["maxItems"]:
        return
    if re.search(r"[\[\]`<>]", last):
        return
    # Do not strip a section, fenced example, list, or quoted content.
    final = MarkdownIt("commonmark").parse(text)[-3:]
    if not final or final[0].type != "paragraph_open" or final[0].level or final[1].content != last:
        return
    clauses = [s.strip() for s in re.split("[。！？；;!?]", match[1]) if s.strip()]
    if not clauses or not all(re.search(
        r"未(?:得到|提供|说明|明确|证实|给出|确认|展示|披露|记录|涵盖)|无法(?:确认|核实|判断|确定|证明)|"
        r"^(?:不要|不可|不能)仅凭", clause
    ) for clause in clauses):
        return
    answer["unknowns"].append(last)
    answer["explanation"] = body.rstrip()


def store_bound_explanation(service, s, actor, pid, item, data, *, checked_sections=None, repair=None,
                            original_artifact_id=None):
    """Persist validated text for this exact control and its original sources."""
    service.require(s, actor, pid, "knowledge:edit")
    # Also guard immutable explanation carry-over after source migrations.
    # Invalid historical data stays intact, without being cloned to new revisions.
    if data.get("confidence", 1) < 0.7 or not set(data["section_ids"]) <= set(item["section_ids"]) or not lecture_citations(
        data["explanation"], data["section_ids"]
    ):
        return False
    edge = s.get(Relation, item["id"])
    if (not edge or edge.project_id != pid or edge.excluded or edge.validity_status != "valid"
            or edge.relation_type != "has_business_point" or edge.to_revision_id != item["point_revision_id"]
            or not service._visible_relation(s, actor, pid, edge)):
        return False
    draft = s.get(Analysis, edge.analysis_set_id)
    action = s.get(Revision, edge.from_revision_id)
    if (not draft or draft.state != "draft" or not service._visible_revision(s, actor, pid, action)
            or action.artifact_id != item["package_id"]
            or action.metadata_json.get("interactive_anchor", {}).get("target") != item["target"]):
        return False
    caps = readable_capabilities(service, s, actor, pid)
    reserved = set()
    current = assess_explanations(service, s, pid, [item], caps, reserved=reserved).get(item["id"])
    if repair is not None:
        if current != repair or not repair.candidate:
            return False
        if repair.status == "local" and data != repair.candidate:
            return False
        if repair.status == "pending":
            # Preserve every non-gap line, original source number and existing
            # uncertainty even if a caller supplies an incorrect replacement.
            baseline = repair.candidate
            before, after = baseline["explanation"].split("\n"), data["explanation"].split("\n")
            affected = {gap.line for gap in repair.gaps}
            if (len(before) != len(after) or any(line != after[i] for i, line in enumerate(before) if i not in affected)
                    or data["section_ids"][:len(baseline["section_ids"])] != baseline["section_ids"]
                    or data["unknowns"][:len(baseline["unknowns"])] != baseline["unknowns"]
                    or any(data.get(k) != baseline[k] for k in baseline if k not in {"section_ids", "explanation", "unknowns"})):
                return False
    elif reserved:
        # Never replace an old answer wholesale when a verified patch is required.
        return False
    ids = [item["point_revision_id"], *item["section_ids"]]
    by_id = {row.id: row for row in ReadingService(service).revision_rows(s, ids)}
    rows = [by_id.get(rid) for rid in ids]
    # A single answer can cite hundreds of chapters sharing the same draft
    # ancestry. Load that closure once, expire the scope before writing.
    with review_policy_scope(s):
        ReadingService._preload_policy_records(s, pid, {r.artifact_id for r in rows if r and r.artifact_id})
        if not all(service._visible_revision(s, actor, pid, row) for row in rows):
            raise DomainError("VKS_VERSION_CONFLICT", "讲解依据的读取权限已变化", 412)
        provenance = [{
            "revision_id": row.id,
            "entity_id": row.entity_id,
            "sha256": row.content_sha256,
            "artifact_id": row.artifact_id,
            **((checked_sections or {}).get(row.id) or revision_policy(s, row)),
        } for row in rows]
    lineage = {}
    if repair or original_artifact_id:
        from .reading import artifact_policy, inherited_input_policy

        parent = s.get(Artifact, repair.artifact_id if repair else original_artifact_id)
        if (not parent or parent.project_id != pid or parent.kind != "generated"
                or not parent.relative_path.startswith("prototype-explanations/")
                or not allow_artifact(parent, caps, s)):
            return False
        lineage = {
            "original_artifact_id": parent.id, "lecture_input_sha256": parent.sha256,
            **inherited_input_policy(parent, artifact_policy(s, parent)),
        }
    pack = s.get(Artifact, item["package_id"])
    _artifact(
        s, service, pid, pack.snapshot_id, "prototype-explanations", canonical(data),
        "generated", "application/json",
        {
            "anchor_digest": anchor_digest(item),
            "point_revision_id": item["point_revision_id"],
            "section_ids": item["section_ids"],
            "input_revision_provenance": provenance,
            "lecture_roles": _roles(rows),
            "lecture_rule": RULE,
            **lineage,
            **({"repaired_from": repair.artifact_id} if repair else {}),
        },
    )
    return True


def read_explanation(engine, s, actor, pid, form):
    binding = engine._binding(actor, pid, form, session=s)
    if not binding or binding["excluded"] or binding["validity_status"] != "valid":
        return None
    analysis, release = engine.links.reader.reading.baseline(s, actor, pid, form.analysis_set_id, form.release_id, graph=True)
    found = saved_explanations(
        engine.service, s, pid, [binding_reference(binding)], readable_capabilities(engine.service, s, actor, pid),
        # Saving a version can reorder relations. Citation order comes from the saved answer.
        unordered=bool(release), historical=bool(release), cutoff=release.created_at if release else None,
    )
    if binding["id"] not in found:
        return None
    _, data = found[binding["id"]]
    refs = {section["revision_id"]: section for section in binding["sections"]}
    return {
        **{key: data[key] for key in ("title", "explanation", "unknowns", "confidence", "model_id")},
        "sections": [refs[rid] for rid in data["section_ids"]],
        "cached": True,
        "binding_id": None,
        "saved": False,
        "selection_version": analysis.selection_version,
        "retrieval": "已保存 AI 讲解",
    }


class ExplanationBatchInput(Input):
    analysis_set_id: Ref
    binding_ids: list[Ref] = Field(min_length=1, max_length=10000)


class EvidenceReviewResult(Input):
    selection_version: int
    documents: dict[str, Ref]
    added: int


class HistoryRange(Input):
    lower_seconds: int
    upper_seconds: int


class ExplanationBatchState(Input):
    job_id: Ref
    state: str
    processed: int
    total: int
    saved: int
    reused: int
    failed: int
    timing: dict
    history: HistoryRange | None = None


def current_model(s, pid):
    policy = s.scalar(select(ModelPolicy).where(ModelPolicy.project_id == pid))
    return policy.settings.get("model_id") if policy and policy.settings.get("enabled") else None


def explanation_history(s, pid, aid, owner, model_id, pending):
    """Estimate execution time from recent, comparable generation runs."""
    if not model_id or not pending:
        return None
    history = s.scalars(
        select(Job)
        .where(
            Job.project_id == pid,
            Job.created_by == owner,
            Job.kind == KIND,
            Job.state == "succeeded",
            Job.attempt == 1,
            Job.input_json["analysis_set_id"].as_string() == aid,
            Job.updated_at >= future(-7 * 24 * 3600),
        )
        .order_by(Job.updated_at.desc(), Job.id.desc())
        .limit(12)
    )
    estimates = []
    for job in history:
        counts = Counter(job.result_json.get("items", {}).values())
        work = counts["saved"] + counts["failed"]
        start = job.input_json.get("_run_started_at")
        if (
            not start
            or not counts["saved"]
            or pending > work * 2
            or work > pending * 2
            or counts["reused"] > work
            or counts["failed"] > work / 5
        ):
            continue
        # Older batches did not stamp a model ID. Require real ledger records
        # from the same actor and interval, with no evidence of mixed models.
        used = dict(
            s.execute(
                select(ModelUsage.model_id, func.count())
                .where(
                    ModelUsage.project_id == pid,
                    ModelUsage.actor_id == owner,
                    ModelUsage.created_at >= start,
                    ModelUsage.created_at <= job.updated_at,
                    ModelUsage.state.in_(("failed", "succeeded")),
                )
                .group_by(ModelUsage.model_id)
            ).all()
        )
        if len(used) != 1 or used.get(model_id, 0) < counts["saved"]:
            continue
        duration = (datetime.fromisoformat(job.updated_at) - datetime.fromisoformat(start)).total_seconds()
        if duration > 0:
            estimates.append(duration * pending / work)
        if len(estimates) == 5:
            break
    if not estimates:
        return None
    # A single historical run still gives a rough reference, with more room
    # for changing concurrency and one-time setup than several samples need.
    low, high = (0.7, 1.5) if len(estimates) < 3 else (0.85, 1.2)
    return {"lower_seconds": max(1, floor(min(estimates) * low)), "upper_seconds": ceil(max(estimates) * high)}


def latest(s, pid, aid, owner):
    return s.scalars(
        select(Job)
        .where(
            Job.project_id == pid,
            Job.created_by == owner,
            Job.kind == KIND,
            Job.input_json["analysis_set_id"].as_string() == aid,
        )
        .order_by(Job.created_at.desc(), Job.id.desc())
        .limit(1)
    ).first()


def _visible_batch_items(links, s, actor, pid, job):
    items = job.input_json["items"]
    caps = readable_capabilities(links.service, s, actor, pid)
    if caps["allowed_source"] and caps["allowed_trace"]:
        return set(items)
    return {
        row["id"]
        for row in links.bindings(actor, pid, job.input_json["analysis_set_id"], session=s)
        if row["id"] in items and binding_reference(row) == items[row["id"]]
    }


def install_explanation_batches(app, service, actor, envelope):
    links = InteractiveKnowledgeService(service)
    ActorDep = Annotated[object, Depends(actor)]
    prefix = "/api/v3/projects/{pid}/interactive/explanation-batches"

    @app.post(prefix + "/renew-evidence", response_model=PrototypeEnvelope[EvidenceReviewResult])
    def review_evidence(
        pid: str,
        request: Request,
        a: ActorDep,
        payload: ExplanationBatchInput,
        expected: Annotated[str, Header(alias="If-Match")],
        key: Annotated[str, Header(alias="Idempotency-Key", max_length=96)],
    ):
        from .chatgpt_plan import studio_plan
        from .explanation_review import review

        with studio_plan(service, request, a, pid), service.db() as s:
            service.require(s, a, pid, "knowledge:read")
            service.require(s, a, pid, "source:import")
            s.scalar(select(Project.id).where(Project.id == pid).with_for_update())
            manager = MaterialService(service)
            analysis = manager._draft(s, a, pid, payload.analysis_set_id)
            manager._complete_access(s, a, pid, analysis)
            response = service.idem(
                s, a, pid, "explanation.review", key,
                {**payload.model_dump(), "expected": expected, "access": readable_capabilities(service, s, a, pid)},
                lambda: review(service, s, a, pid, analysis, payload.binding_ids, expected),
            )
            return envelope(request, response)

    @app.post(prefix, status_code=202, response_model=PrototypeEnvelope[ExplanationBatchState])
    def create(
        pid: str,
        request: Request,
        a: ActorDep,
        payload: ExplanationBatchInput,
        expected: Annotated[str, Header(alias="If-Match")],
        key: Annotated[str, Header(alias="Idempotency-Key", max_length=96)],
    ):
        with service.db() as s:
            s.scalar(select(Project).where(Project.id == pid).with_for_update())
            analysis = MaterialService(service)._draft(s, a, pid, payload.analysis_set_id)
            bindings = {row["id"]: row for row in links.bindings(a, pid, analysis.id, session=s)}
            items = {}
            for binding_id in dict.fromkeys(payload.binding_ids):
                binding = bindings.get(binding_id)
                if (
                    not binding
                    or binding["excluded"]
                    or binding["validity_status"] != "valid"
                    or not binding["sections"]
                ):
                    raise DomainError("VKS_VERSION_CONFLICT", "所选关联已变化或没有有效引用，请刷新后重试", 412)
                items[binding_id] = binding_reference(binding)

            caps = readable_capabilities(service, s, a, pid)
            full_scope = caps["allowed_source"] and caps["allowed_trace"]

            def apply():
                version(analysis.selection_version, expected)
                if pending_migration(s, pid, analysis.id):
                    raise DomainError("VKS_STATE_CONFLICT", MIGRATION_BLOCKED, 409)
                previous = latest(s, pid, analysis.id, a.id)
                if previous and previous.state in ACTIVE:
                    raise DomainError("VKS_STATE_CONFLICT", "当前草稿已有批量讲解任务，请查看进度", 409)
                require_api_key_batch(service, request, a, pid, "批量讲解")
                model_id = current_model(s, pid)
                history = None
                if previous and model_id and full_scope:
                    existing = saved_explanations(service, s, pid, list(items.values()), caps)
                    history = explanation_history(s, pid, analysis.id, a.id, model_id, len(items) - len(existing))
                job = service._new_job(
                    s,
                    a,
                    pid,
                    KIND,
                    {
                        "analysis_set_id": analysis.id,
                        "selection_version": analysis.selection_version,
                        "items": items,
                        **({"_history_range": history, "_history_model": model_id} if history else {}),
                    },
                )
                return batch_state(job, set(items), model_id=model_id)

            response = service.idem(s, a, pid, KIND, key, payload.model_dump(), apply)
            return envelope(request, response if full_scope else {**response, "history": None})

    @app.get(prefix + "/latest", response_model=PrototypeEnvelope[ExplanationBatchState | None])
    def status(pid: str, request: Request, a: ActorDep, analysis_set_id: Ref):
        with ReadingService(service).db() as s:
            service.require(s, a, pid, "knowledge:edit")
            analysis, _, _, _ = links.reader.scope(s, a, pid, analysis_set_id, None)
            job = latest(s, pid, analysis.id, a.id)
            if not job:
                return envelope(request, None)
            caps = readable_capabilities(service, s, a, pid)
            items = _visible_batch_items(links, s, a, pid, job)
            model_id = (
                current_model(s, pid)
                if (job.input_json.get("_history_range") and caps["allowed_source"] and caps["allowed_trace"])
                else None
            )
            return envelope(request, batch_state(job, items, model_id=model_id))


    @app.get(prefix + "/{job_id}", response_model=PrototypeEnvelope[dict])
    def details(
        pid: str, request: Request, a: ActorDep, job_id: Ref,
        offset: int = Query(default=0, ge=0), limit: int = Query(default=10, ge=1, le=50),
    ):
        with ReadingService(service).db() as s:
            service.require(s, a, pid, "knowledge:edit")
            job = s.get(Job, str(job_id))
            if not job or job.kind != KIND or job.project_id != pid or job.created_by != a.id:
                raise DomainError("VKS_NOT_FOUND", "未找到讲解任务", 404)
            links.reader.scope(s, a, pid, job.input_json["analysis_set_id"], None)
            visible = _visible_batch_items(links, s, a, pid, job)
            outcomes = job.result_json.get("items", {})
            codes = job.result_json.get("failure_codes", {})
            # Preserve submission order within each status, with uncompleted work first.
            ordered = sorted(
                (key for key in job.input_json["items"] if key in visible),
                key=lambda key: {"failed": 0, "pending": 1, "saved": 2, "reused": 3}.get(outcomes.get(key, "pending"), 4),
            )
            rows = [
                {"item_id": key, "label": job.input_json["items"][key]["target"]["label"],
                 "status": outcomes.get(key, "pending"), **({"error_code": codes[key]} if key in codes else {})}
                for key in ordered[offset : offset + limit]
            ]
            return envelope(request, {
                **batch_state(job, visible),
                "items": rows,
                "next_offset": offset + len(rows) if offset + len(rows) < len(ordered) else None,
            })


def batch_state(job, visible, *, model_id=None):
    counts = Counter(value for key, value in job.result_json.get("items", {}).items() if key in visible)
    timing = job_timing(job) if len(visible) == len(job.input_json["items"]) else {}
    history = (
        job.input_json.get("_history_range")
        if timing and model_id and model_id == job.input_json.get("_history_model")
        else None
    )
    baseline = sum(counts.values()) if job.state == "queued" else timing.get("baseline", 0)
    if history and baseline:
        fraction = max(0, len(visible) - baseline) / len(visible)
        history = {key: max(1, ceil(value * fraction)) for key, value in history.items()}
    return {
        "job_id": job.id,
        "state": job.state,
        "processed": sum(counts.values()),
        "total": len(visible),
        "saved": counts["saved"],
        "reused": counts["reused"],
        "failed": counts["failed"],
        "timing": timing,
        "history": history,
    }


def run_explanation_batch(service, jid):
    from .interactive_ai import ExplanationInput, InteractiveAssistant
    from .maintenance_targets import control_lock

    reading = ReadingService(service)
    engine = InteractiveAssistant(service)
    with reading.db() as s:
        job = s.get(Job, jid)
        pid, owner, attempt = job.project_id, job.created_by, job.attempt
        payload = job.input_json
        outcomes = dict(job.result_json.get("items", {}))
        failure_codes = dict(job.result_json.get("failure_codes", {}))

    aid = payload["analysis_set_id"]

    def fence(s):
        job = s.get(Job, jid, populate_existing=True)
        if (
            not job
            or job.attempt != attempt
            or job.state != "running"
            or job.cancel_requested
            or not job.lease_until
            or job.lease_until <= now()
        ):
            raise DomainError("VKS_CANCELLED", "批量讲解已停止", 409)
        actor = current_actor(service, owner, pid, s, job=job)
        service.require(s, actor, pid, "knowledge:edit")
        analysis = s.get(Analysis, aid, populate_existing=True)
        if (not analysis or analysis.state != "draft" or analysis.project_id != pid
                or analysis.selection_version != payload["selection_version"] or pending_migration(s, pid, aid)):
            raise DomainError("VKS_VERSION_CONFLICT", "资料或关联已变化，请刷新后重新选择", 412)
        return actor, job

    def generate(item):
        target = item["target"]
        form = ExplanationInput(
            analysis_set_id=aid,
            package_id=item["package_id"],
            # The shared control lock rechecks durable results after any competing writer.
            refresh=False,
            target=target,
            context={"scope": "module" if target["selector"] == "body" else "control", "page_title": target["label"]},
        )

        def validate(s):
            principal, _ = fence(s)
            binding = engine._binding(principal, pid, form, session=s)
            if (
                not binding
                or binding["excluded"]
                or binding["validity_status"] != "valid"
                or binding_reference(binding) != item
            ):
                raise DomainError("VKS_VERSION_CONFLICT", "讲解目标或原文权限已变化", 412)

        try:
            # A reassociation holds its control lock before requesting a model slot.
            # Follow that order even if the host only permits one concurrent request.
            from .association_decisions import participating

            lock = control_lock(service, pid, aid, item["package_id"], form.target.model_dump(mode="json"))
            with participating(lock), lock:
                with reading.db() as s:
                    actor, _ = fence(s)
                    if saved_explanations(service, s, pid, [item], readable_capabilities(service, s, actor, pid)):
                        return "reused", None
                with ASSOCIATION_PRESSURE.request():
                    answer = engine.run(actor, pid, form, validate_scope=validate, persist_bound=True)
        except DomainError as exc:
            if exc.details.get("upstream_status") == 429:
                ASSOCIATION_PRESSURE.throttled()
            if exc.code in {"VKS_CANCELLED", "VKS_VERSION_CONFLICT", "VKS_FORBIDDEN", "VKS_UNAUTHENTICATED"}:
                raise
            return "failed", exc.code
        citations = [row["revision_id"] for row in answer["sections"]]
        if (
            not citations
            or answer["confidence"] < 0.7
            or not answer["explanation"].strip()
            or not set(citations) <= set(item["section_ids"])
        ):
            return "failed", "VKS_INVALID_EVIDENCE"
        with reading.db() as s:
            validate(s)
            if not saved_explanations(service, s, pid, [item], readable_capabilities(service, s, actor, pid)):
                return "failed", "VKS_INVALID_EVIDENCE"
        return ("reused" if answer.get("cached") else "saved"), None

    def locked_job(s):
        s.scalar(select(Project.id).where(Project.id == pid).with_for_update())
        s.scalar(select(Job.id).where(Job.id == jid).with_for_update())
        return fence(s)

    def record(job, updates, errors=None):
        outcomes.update(updates)
        for key in updates:
            failure_codes.pop(key, None)
        failure_codes.update(errors or {})
        job.result_json = result()
        job.progress = min(99, int(len(outcomes) * 100 / len(payload["items"])))
        job.stage = "EXPLAIN"
        job.updated_at = now()

    def persist(item, status, error_code):
        with service.db() as s:
            _, job = locked_job(s)
            record(job, {item["id"]: status}, {item["id"]: error_code} if error_code else None)

    def result():
        return {
            "items": dict(outcomes), "failure_codes": dict(failure_codes),
            "processed": len(outcomes), "total": len(payload["items"]),
        }

    def outstanding():
        pending = (item for item in payload["items"].values() if item["id"] not in outcomes)
        for group in chunks(pending, 32):
            if len(group) == 1:
                yield group[0]
                continue
            # A rerun commonly finds dozens of durable lectures. Verify their
            # artifacts and checkpoint the hits in the same bounded transaction.
            with service.db() as s:
                actor, job = locked_job(s)
                existing = saved_explanations(service, s, pid, group, readable_capabilities(service, s, actor, pid))
                if existing:
                    record(job, dict.fromkeys(existing, "reused"))
            yield from (item for item in group if item["id"] not in existing)

    remaining = outstanding()
    capacity = host_request_ceiling()
    with ThreadPoolExecutor(max_workers=capacity, thread_name_prefix="vks-explanation") as pool:
        pending = {pool.submit(generate, item): item for _, item in zip(range(capacity), remaining)}
        try:
            while pending:
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    item = pending.pop(future)
                    persist(item, *future.result())
                    if next_item := next(remaining, None):
                        pending[pool.submit(generate, next_item)] = next_item
        finally:
            for future in pending:
                future.cancel()
    return result()
