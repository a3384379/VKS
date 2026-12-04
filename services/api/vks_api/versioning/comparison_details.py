"""Human-readable fields from the exact immutable records being compared."""

import json
from functools import lru_cache

from sqlalchemy import select

from ..models import Artifact, Entity, Revision, relation_payload
from .domains import prototype_action


POINT_FIELDS = ("applicability", "outcome", "exceptions")


def short(value, limit=1200):
    text = value.strip() if isinstance(value, str) else ""
    return text[:limit].rstrip() + "…" if len(text) > limit else text or None


class ComparisonDetails:
    def __init__(self, session, pid, objects):
        self.session = session
        self.pid = pid
        self.objects = objects
        self.endpoint_names = {}
        self.revision_name = lru_cache(maxsize=4096)(self._revision_name)
        self.artifact_title = lru_cache(maxsize=1024)(self._artifact_title)

    def _revision_name(self, revision_id):
        if revision_id in self.endpoint_names:
            return self.endpoint_names[revision_id]
        return self.session.scalar(select(Revision.name).where(Revision.id == revision_id, Revision.project_id == self.pid))

    def _artifact_title(self, artifact_id):
        return self.session.scalar(select(Revision.name).join(Entity).where(
            Revision.artifact_id == artifact_id, Revision.project_id == self.pid, Entity.type == "business_point",
        ).order_by(Revision.id).limit(1))

    def _point_asset(self, row):
        wording = {}
        if key := row.get("object_key"):
            try:
                value = json.loads(self.objects.read(key, session=self.session))
            except (json.JSONDecodeError, UnicodeDecodeError):
                value = None
            if isinstance(value, dict):
                wording = value
        return {
            "title": short(wording.get("title"), 1000) or "原型业务点内容",
            "description": short(wording.get("summary")),
            **{field: short(wording.get(field)) for field in POINT_FIELDS},
        }

    def _source(self, artifact_id):
        artifact = self.session.get(Artifact, artifact_id) if artifact_id else None
        if not artifact or artifact.project_id != self.pid:
            return None
        path = artifact.relative_path
        if path.startswith("prototype-points/"):
            return self.artifact_title(artifact_id) or "原型业务点内容"
        return short(path.rsplit("/", 1)[-1], 180)

    def side(self, collection, row):
        if not row:
            return None
        if collection == "relations":
            # Legacy mixed comparisons group identical logical endpoints.
            records = row.get("relations")
            relation = relation_payload(records[0] if records else row)
            return {
                "title": self.revision_name(relation["from_revision_id"]) or "来源资料",
                "target": self.revision_name(relation["to_revision_id"]) or "目标资料",
                "description": short(relation.get("reason")),
                "status": relation.get("validity_status"),
                "basis": relation.get("causal_basis"),
                "excluded": relation["excluded"],
                "count": len(records) if records else 1,
            }
        if collection == "artifacts" and row.get("relative_path", "").startswith("prototype-points/"):
            return self._point_asset(row)
        if collection == "evidence":
            return {
                "title": short(row.get("claim"), 160) or self._source(row.get("artifact_id")) or "原文证据",
                "description": short(row.get("excerpt")),
                "source": self._source(row.get("artifact_id")),
            }
        if collection == "properties":
            return {"title": "属性定义", "count": len(row["properties"])}
        if collection == "entities":
            entity_type = row.get("entity_type")
            metadata = row.get("metadata_json", {})
            if entity_type in {"document", "section"} and row.get("payload_hash"):
                return {"title": row["name"], "source": self._source(row.get("artifact_id"))}
            if entity_type == "business_point" or (entity_type == "action" and
                                                   (row.get("point_action") or prototype_action(metadata))):
                revision = self.session.get(Revision, row.get("revision_id") or row["id"])
                if revision and revision.project_id == self.pid:
                    return {
                        "title": revision.name,
                        "description": short(revision.content),
                        **{field: short(revision.metadata_json.get(field))
                           for field in POINT_FIELDS},
                    }
        return None

    def describe(self, collection, before, after):
        old, new = self.side(collection, before), self.side(collection, after)
        if not (old or new):
            return {}
        row = after or before
        label, fields = None, []
        if collection == "relations":
            label = row.get("relation_type") or row.get("title")
            if before and after:
                old_records = before.get("relations") or [before]
                new_records = after.get("relations") or [after]
                for key, name in (
                    ("from_revision_id", "来源修订"), ("to_revision_id", "目标修订"),
                    ("validity_status", "有效性"), ("excluded", "排除状态"),
                    ("causal_basis", "关系依据"), ("reason", "备注"), ("evidence_ids", "关联证据"),
                ):
                    if {repr(item.get(key)) for item in old_records} != {repr(item.get(key)) for item in new_records}:
                        fields.append(name)
        elif collection == "artifacts":
            label = "业务点内容资源"
        elif collection == "evidence":
            label = "原文证据"
        elif collection == "properties":
            label = "属性定义"
            previous = {item["key"]: item for item in (before or {}).get("properties", ())}
            current = {item["key"]: item for item in (after or {}).get("properties", ())}
            fields = [
                (current.get(key) or previous[key])["label"]
                for key in sorted(previous.keys() | current.keys()) if previous.get(key) != current.get(key)
            ]
        elif collection == "entities":
            entity_type = row["entity_type"]
            if entity_type in {"document", "section"}:
                label = "文档" if entity_type == "document" else "章节"
                if before and after and before.get("payload_hash") and after.get("payload_hash"):
                    if before["payload_hash"] != after["payload_hash"]:
                        fields.append("正文")
                    if before.get("artifact_id") != after.get("artifact_id"):
                        fields.append("来源制品")
                    if before.get("locator") != after.get("locator"):
                        fields.append("定位")
            else:
                label = "业务点" if entity_type == "business_point" else "原型操作"
        return {"details": {"label": label, "before": old, "after": new, "changed_fields": fields}}
