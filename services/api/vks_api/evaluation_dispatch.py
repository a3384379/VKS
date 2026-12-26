"""Per-phase delivery barriers and strictly bound private background decisions."""

import json
from uuid import UUID

from sqlalchemy import select

from packages.private_files import read_private_file, write_private_file

from .graph_review_dispatch import advance_billing, delivered, delivery_signature, pending_slots, slot_cursors
from .models import Idempotency, Project, uid
from .service import DomainError, canonical, sha


def conflict(*, duplicate=False):
    return DomainError("VKS_STATE_CONFLICT", "已有模型请求，请核对处理结果和用量，未重复发送", 409,
                       {"reason": "input_already_evaluated"} if duplicate else None)


def _delivery(item):
    # Ignore wire IDs, presentation order and trailing packaging newlines only
    # for a possible delivery. Replay always requires the exact ordered input.
    passages = sorted({sha(text.rstrip("\r\n")) for text in item["excerpts"]})
    return [item["question"], item["missing"], item.get("target"), passages]


def _delivery_key(subject, phase, items):
    return sha(canonical([subject, phase, [_delivery(i) for i in items]]))


def legacy_deliveries(s, pid, aid, graph, requests, identities):
    """An old maintenance key binds a draft, graph, question and text set.

    Match the stored permanent slot as well. A digest without a verifiable
    identity cannot establish that a re-created question has already run.
    """
    keys = {_delivery_key([aid, graph, key], "original", [item]): identities[key] for key, item in requests.items()}
    if not keys:
        return set()
    data = Idempotency.response_json
    rows = s.execute(select(Idempotency.key, data["graph_slot"].as_string()).where(
        Idempotency.project_id == pid, Idempotency.operation == "evaluation.maintenance",
        Idempotency.key.in_(keys), data["signature"].as_string().is_(None),
        data["state"].as_string().in_(("recorded", "rejected", "failed")),
    ))
    return {keys[key] for key, slot in rows if slot == sha(canonical([graph, keys[key]]))}


class EvaluationDispatch:
    def __init__(self, service, pid, context, body, items, config, correction, *, original=None):
        from .knowledge_assessments import model_fingerprint

        self.service = service
        self.pid = pid
        self.phase = "correction" if correction else "original"
        purpose, subject, binding, *slots = context
        self.slot = None
        self.receipt_id = None
        self.cursor = ...
        self.signature = None
        if purpose == "maintenance":
            _, self.graph, question = subject
            self.legacy = sha(canonical([self.graph, question]))
            self.slot = slots[0] if slots else self.legacy
            if len(slots) > 1 and self.slot != sha(canonical([self.graph, slots[1] or question])):
                raise conflict()
            if len(slots) > 1:
                item, = items
                self.signature = delivery_signature(self.graph, slots[1] or question, question, item)
            if len(slots) > 2:
                self.cursor = slots[2]
            # Both citation repairs and reverse checks follow the exact original,
            # including when it was loaded from the private result store.
            if correction is not None:
                if not original or original.slot != self.slot or not original.receipt_id:
                    raise conflict()
                self.cursor = original.receipt_id
            self.wire = sha(canonical([self.phase, self.slot, model_fingerprint(config),
                                       [{k: v for k, v in item.items() if k != "key"} for item in items]]))
        self.operation = "evaluation." + purpose
        self.key = _delivery_key(subject, self.phase, items)
        self.digest = sha(canonical([1, self.operation, self.key, binding, body, model_fingerprint(config)]))
        self.path = service.data_dir / "evaluation-results" / str(UUID(pid)) / f"{self.digest}.json"

    def _row(self, s, *, result=False):
        return s.scalar(select(Idempotency).filter_by(
            project_id=self.pid, operation=self.operation + (".result" if result else ""),
            key=self.digest if result else self.key,
        ).with_for_update())

    def _guard(self, s, row):
        if row and row.response_json["state"] in ("unconfirmed", "response_unavailable"):
            raise conflict()
        if not self.slot:
            return
        pending = pending_slots(s, self.pid, self.graph)
        if any(key in pending for key in (None, self.slot, self.legacy)):
            raise conflict()

    def _check_new_send(self, s, row):
        # A missing receipt index is not permission to repeat a paid request.
        if row and row.response_json["state"] != "not_sent" and row.payload_hash == self.digest:
            raise conflict()
        if not self.slot:
            return
        current = slot_cursors(s, self.pid, [self.slot])[self.slot]
        if self.cursor is ...:
            # Older callers only supply the slot. Pin the first lookup so
            # settlement between lookup and reservation still cancels a send.
            self.cursor = current
        elif current != self.cursor:
            raise conflict()
        # The first phase also fences accepted or rejected deliveries through
        # the interactive entry point. A correction follows its own paid original.
        if self.phase == "original" and self.signature and delivered(s, self.pid, {self.signature}):
            raise conflict(duplicate=True)
        # Older rows only have the unordered excerpt key. A change to the
        # ordered wire or to the source binding cannot justify charging again.
        if (row and row.response_json["state"] != "not_sent"
                and (not self.signature or not row.response_json.get("signature"))
                and row.response_json.get("graph_slot", self.slot) in (self.slot, self.legacy)):
            raise conflict(duplicate=True)
        if s.scalar(select(Idempotency.id).where(
            Idempotency.project_id == self.pid,
            Idempotency.operation.in_((self.operation, self.operation + ".result")),
            Idempotency.response_json["wire"].as_string() == self.wire,
            Idempotency.response_json["state"].as_string() != "not_sent",
        ).limit(1)):
            raise conflict(duplicate=True)

    def require_current(self, s):
        """A previously paid result cannot supersede a later independent attempt."""
        if self.slot:
            self._guard(s, self._row(s))
            if not self.receipt_id or slot_cursors(s, self.pid, [self.slot])[self.slot] != self.receipt_id:
                raise conflict()

    def lookup(self):
        with self.service.db() as s:
            row = self._row(s)
            self._guard(s, row)
            receipt = self._row(s, result=True)
            if not receipt:
                self._check_new_send(s, row)
                return None
            state = receipt.response_json
            if (receipt.payload_hash != self.digest or state.get("state") not in ("rejected", "recorded")
                    or (self.slot and state.get("graph_slot", self.slot) != self.slot)):
                raise conflict()
            try:
                raw = read_private_file(self.path, 1024 * 1024)
                if sha(raw) != state["digest"]:
                    raise conflict()
                payload = json.loads(raw)
            except (OSError, ValueError) as error:
                raise conflict() from error
            self.receipt_id = receipt.id
            if state["state"] == "rejected":
                from .graph_review_citations import CitationError, ReplyRejected

                if issue := payload["details"].get("citation_issue"):
                    kind = CitationError if payload["correctable"] else ReplyRejected
                    error = kind(issue, payload["message"], payload["code"], status=payload["status"])
                    # The correction prompt embeds details as JSON. Canonical
                    # storage sorts keys, so restore their original wire order.
                    details = payload["details"]
                    error.details = {k: details[k] for k in payload.get("detail_order", details)}
                    raise error
                raise DomainError(payload["code"], payload["message"], payload["status"])
            return payload

    def reserve(self, s, usage):
        # Inside the budget transaction. A competing claim rolls back the reservation.
        project = s.get(Project, self.pid, with_for_update=True)
        row = self._row(s)
        self._guard(s, row)
        if self._row(s, result=True):
            raise conflict()
        self._check_new_send(s, row)
        if row is None:
            row = Idempotency(project_id=self.pid, actor_id=project.owner_id, operation=self.operation, key=self.key)
            s.add(row)
        row.payload_hash = self.digest
        row.response_json = {"usage_id": usage, "phase": self.phase, "state": "unconfirmed",
                             **({"graph_slot": self.slot, "wire": self.wire} if self.slot else {}),
                             **({"signature": self.signature} if self.signature else {})}

    def settle(self, ai, usage, config, tokens, state, code, result=None):
        from .graph_review_citations import CitationError

        storage_error = None
        with self.service.db() as s:
            if self.slot:
                s.get(Project, self.pid, with_for_update=True)
            row = self._row(s)
            if (not row or row.response_json["usage_id"] != usage or row.payload_hash != self.digest
                    or row.response_json["state"] != "unconfirmed"):
                raise conflict()
            ai.settle(usage, config, *tokens, state, code, session=s)
            if state == "not_sent":
                row.response_json = dict(row.response_json, state="not_sent")
            elif result is not None:
                receipt_id = uid()
                rejected = isinstance(result, DomainError)
                if rejected:
                    result = {"message": result.message, "details": result.details, "code": result.code,
                              "detail_order": list(result.details),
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
                    s.add(Idempotency(
                        id=receipt_id, project_id=self.pid, actor_id=row.actor_id,
                        operation=self.operation + ".result", key=self.digest, payload_hash=self.digest,
                        response_json=dict(row.response_json, digest=sha(raw)),
                    ))
                    self.receipt_id = receipt_id
                    if self.slot:
                        advance_billing(s, self.pid, self.slot, receipt_id)
        if storage_error:
            raise DomainError("VKS_STORAGE_ERROR", "模型已响应，私有回执无法确认，已停止重发", 503) from storage_error
