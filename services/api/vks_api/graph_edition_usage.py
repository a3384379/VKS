"""Record explicit scene generation and verification separately, atomically with usage."""
from contextvars import ContextVar

from .models import Idempotency
from .service import DomainError, canonical, sha

edition_scope = ContextVar("edition_scope", default=None)


class EditionCall:
    operation = "graph.edition.call"

    def __init__(self, service, actor, pid, scope, config, body):
        self.service, self.actor, self.pid = service, actor, pid
        # Local rates, budgets and credential rotations do not authorize a
        # second delivery of an identical request to the same model route.
        route = [config.get(k) for k in ("protocol", "endpoint", "_chatgpt_plan")]
        self.key = sha(canonical([pid, actor.id, scope, route, body]))
        self.path = service.data_dir / "graph-readings" / "responses" / (self.key + ".json")
        self.result = None

    def _row(self, s):
        self.service._idempotency_lock(s, self.actor, self.pid, self.operation, self.key)
        return self.service._idempotency_record(s, self.actor, self.pid, self.operation, self.key, self.key)

    def replay(self, schema):
        from .graph_editions import read

        with self.service.db() as s:
            self.service.require(s, self.actor, self.pid, "knowledge:edit")
            row = self._row(s)
            if not row:
                return None
            receipt = row.response_json
        if receipt["state"] == "succeeded":
            try:
                result = read(self.path)
                if result and sha(canonical(result)) == receipt.get("digest"):
                    return schema.model_validate(result, strict=True)
            except (OSError, ValueError):
                # A lost, truncated or obsolete response must never trigger
                # the correction branch in generate().
                pass
        raise DomainError("VKS_STATE_CONFLICT", "讲解请求已发送，响应未确认或无法恢复，请先核对用量。", 409,
                          {"usage_id": receipt["usage_id"], "safe_to_retry": False})

    def reserve(self, s, usage_id):
        # The losing reservation rolls back before it can be sent.
        self.service.require(s, self.actor, self.pid, "knowledge:edit")
        if existing := self._row(s):
            raise DomainError("VKS_STATE_CONFLICT", "同一讲解请求已有记录，请回读结果。", 409,
                              {"usage_id": existing.response_json["usage_id"], "safe_to_retry": False})
        s.add(Idempotency(project_id=self.pid, actor_id=self.actor.id, operation=self.operation, key=self.key,
                          payload_hash=self.key, response_json={"state": "reserved", "usage_id": usage_id}))

    def settle(self, s, usage):
        row = self._row(s)
        if not row or row.response_json["usage_id"] != usage.id:
            raise DomainError("VKS_STATE_CONFLICT", "讲解模型用量记录不匹配", 409)
        if usage.state == "not_sent":
            s.delete(row)
            return
        receipt = {"state": usage.state, "usage_id": usage.id}
        if self.result is not None:
            receipt["digest"] = sha(canonical(self.result))
        row.response_json = receipt
