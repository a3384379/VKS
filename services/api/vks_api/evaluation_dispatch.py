"""Per-phase delivery barriers and strictly bound private background decisions."""

import json
from uuid import UUID

from sqlalchemy import select

from packages.private_files import read_private_file, write_private_file

from .models import Idempotency, Project
from .service import DomainError, canonical, sha


def conflict():
    return DomainError("VKS_STATE_CONFLICT", "已有模型请求，请核对处理结果和用量，未重复发送", 409)


def _delivery(item):
    # Ignore wire IDs, presentation order and trailing packaging newlines only
    # for a possible delivery. Replay always requires the exact ordered input.
    passages = sorted({sha(text.rstrip("\r\n")) for text in item["excerpts"]})
    return [item["question"], item["missing"], item.get("target"), passages]


class EvaluationDispatch:
    def __init__(self, service, pid, context, body, items, config, correction):
        from .knowledge_assessments import model_fingerprint

        self.service = service
        self.pid = pid
        self.phase = "correction" if correction else "original"
        purpose, subject, binding = context
        self.operation = "evaluation." + purpose
        self.key = sha(canonical([subject, self.phase, [_delivery(i) for i in items]]))
        self.digest = sha(canonical([1, self.operation, self.key, binding, body, model_fingerprint(config)]))
        self.path = service.data_dir / "evaluation-results" / str(UUID(pid)) / f"{self.digest}.json"

    def _row(self, s, *, result=False):
        return s.scalar(select(Idempotency).filter_by(
            project_id=self.pid, operation=self.operation + (".result" if result else ""),
            key=self.digest if result else self.key,
        ).with_for_update())

    def lookup(self):
        with self.service.db() as s:
            row = self._row(s)
            if row and row.response_json["state"] in ("unconfirmed", "response_unavailable"):
                raise conflict()
            receipt = self._row(s, result=True)
            if not receipt:
                return None
            state = receipt.response_json
            try:
                raw = read_private_file(self.path, 1024 * 1024)
                if sha(raw) != state["digest"]:
                    raise conflict()
                payload = json.loads(raw)
            except (OSError, ValueError) as error:
                raise conflict() from error
            if state["state"] == "rejected":
                from .graph_review_citations import CitationError, ReplyRejected

                if issue := payload["details"].get("citation_issue"):
                    kind = CitationError if payload["correctable"] else ReplyRejected
                    error = kind(issue, payload["message"], payload["code"], status=payload["status"])
                    error.details.update(payload["details"])
                    raise error
                raise DomainError(payload["code"], payload["message"], payload["status"])
            return payload

    def reserve(self, s, usage):
        # Inside the budget transaction. A competing claim rolls back the reservation.
        project = s.get(Project, self.pid, with_for_update=True)
        row = self._row(s)
        if self._row(s, result=True) or row and row.response_json["state"] in ("unconfirmed", "response_unavailable"):
            raise conflict()
        if row is None:
            row = Idempotency(project_id=self.pid, actor_id=project.owner_id, operation=self.operation, key=self.key)
            s.add(row)
        row.payload_hash = self.digest
        row.response_json = {"usage_id": usage, "phase": self.phase, "state": "unconfirmed"}

    def settle(self, ai, usage, config, tokens, state, code, result=None):
        from .graph_review_citations import CitationError

        storage_error = None
        with self.service.db() as s:
            row = self._row(s)
            if not row or row.response_json["usage_id"] != usage or row.payload_hash != self.digest:
                raise conflict()
            ai.settle(usage, config, *tokens, state, code, session=s)
            if state == "not_sent":
                row.response_json = dict(row.response_json, state="not_sent")
            elif result is not None:
                rejected = isinstance(result, DomainError)
                if rejected:
                    result = {"message": result.message, "details": result.details, "code": result.code,
                              "status": result.status, "correctable": isinstance(result, CitationError)}
                try:
                    raw = canonical(result).encode()
                    self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                    write_private_file(self.path, raw, create_only=True)
                    if read_private_file(self.path, 1024 * 1024) != raw:
                        raise OSError("回执复读不一致")
                except (OSError, ValueError, TypeError) as error:
                    storage_error = error
                    row.response_json = dict(row.response_json, state="response_unavailable")
                else:
                    row.response_json = dict(row.response_json, state="rejected" if rejected else "recorded")
                    s.add(Idempotency(project_id=self.pid, actor_id=row.actor_id, operation=self.operation + ".result",
                                      key=self.digest, payload_hash=self.digest,
                                      response_json=dict(row.response_json, digest=sha(raw))))
        if storage_error:
            raise DomainError("VKS_STORAGE_ERROR", "模型已响应，私有回执无法确认，已停止重发", 503) from storage_error
