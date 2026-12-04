"""Project authorized immutable workbench data into optional HTML extensions."""

from collections import defaultdict

from .document_embeds import embed_extension
from .document_references import body_hash
from .documents import DocumentService
from .exports import allow_artifact
from .knowledge_properties import effective_properties, read_property_schema
from .knowledge_views import _frozen_views, _system_values
from .knowledge_workbench_scope import build_scope
from .models import Artifact, Entity, Revision
from .reading import ReadingService


def _reference_states(references):
    states = defaultdict(lambda: defaultdict(set))
    for row in (references or {}).get("references", ()):
        if row["excluded"] or row["resolution_status"] == "unavailable":
            continue
        for key in ("document_revision_id", "section_revision_id"):
            if rid := row["source"][key]:
                for field in ("content_status", "resolution_status"):
                    states[rid]["references." + field].add(row[field])
    return states


def _property_record(s, document, chapter, schema, states, release, *, original_body):
    entity, row = chapter or document
    key = entity.stable_key
    effective = effective_properties(document[1], schema, key if chapter else None)
    values = _system_values(s, document, chapter, states, release)
    # Titles and paths already belong to the v1 document projection.
    for field in ("title", "document_title", "system.path"):
        values.pop(field)
    return {
        "entity_id": entity.id,
        "key": key,
        "content_sha256": row.semantic_content_sha256 if original_body else None,
        "properties": effective,
        "fields": values,
    }


def _collect_dependency_revisions(s, extension):
    revisions = set()

    def collect(items):
        for item in items:
            target = item.get("target")
            if target and target["scope_relation"] == "pinned_dependency":
                did, sid = target["document_revision_id"], target.get("section_revision_id")
                revisions.add(did)
                if sid:
                    revisions.add(sid)
                else:
                    row = s.get(Revision, did)
                    entity = s.get(Entity, row.entity_id)
                    revisions.update(chapter.id for chapter in DocumentService._sections(s, entity, row))
            collect(item.get("dependencies", ()))

    for row in extension["documents"].values():
        collect(row["items"])
    return revisions


def _unrendered_targets(index, embeds, references, documents, rows):
    """Retain exact root edges beyond the card limit, and mark omitted historical closures."""
    hosts = {
        did: {item["reference_id"] for item in projection["items"]}
        for did, projection in embeds["documents"].items() if projection["truncated"]
    }
    if not hosts:
        return
    for did in hosts:
        embeds["documents"][did]["unrendered_targets"] = {}
    docs = {doc["id"]: doc for doc in documents}
    section_hosts = {section["id"]: doc["id"] for doc in documents for section in doc["sections"]}
    for row in (references or {}).get("references", ()):
        did, rid = row["source"]["document_revision_id"], row["id"]
        if did not in hosts or rid in hosts[did]:
            continue
        record = index.embed_by_reference.get(did, {}).get(rid)
        if record is None:
            continue
        targets = embeds["documents"][did]["unrendered_targets"]
        targets[rid] = None
        if record["resolution_status"] != "resolved" or record["declaration"]["mode"] == "pinned" or record.get("origin"):
            continue
        target = record["target"]
        doc_id, sid = target["document_revision_id"], target["section_revision_id"]
        if doc_id not in docs or (sid and section_hosts.get(sid) != doc_id) or (not sid and docs[doc_id]["partial"]):
            continue
        entity, revision = rows[sid or doc_id]
        if (
            rows[doc_id][0].stable_key != target["document_key"]
            or (sid and entity.stable_key != target["section_key"])
            or body_hash(revision) != target["content_sha256"]
        ):
            continue
        basis = record["reference"]["basis_target_content_sha256"]
        targets[rid] = {
            "document_revision_id": doc_id, "section_revision_id": sid,
            "content_status": ("unchanged" if basis == target["content_sha256"] else "changed") if basis else "unknown",
        }


def project_workbench_extensions(service, s, actor, release, rows, documents, caps, references):
    """Export no source names or values beyond the recipient's included material."""
    project_id = release.project_id
    scope = build_scope(service, s, None, release)
    schema = read_property_schema(service, s, project_id, release)
    extension = {}
    if schema["available"]:
        states = _reference_states(references)
        docs, sections = {}, {}
        for item in documents:
            did = item["id"]
            document = rows[did]
            docs[did] = _property_record(
                s, document, None, schema, states, release, original_body=not item["partial"],
            )
            for section in item["sections"]:
                sid = section["id"]
                sections[sid] = _property_record(
                    s, document, rows[sid], schema, states, release, original_body=True,
                )
        extension.update(
            knowledge_schema={"version": 1, "scope": scope, "schema": schema},
            knowledge_properties={"version": 1, "scope": scope, "documents": docs, "sections": sections},
            knowledge_views={
                "version": 1, "scope": scope, "items": [
                    view for view in _frozen_views(ReadingService(service), s, actor, release)
                    if view["definition"]["scope"] == {"mode": "frozen", "release_id": release.id}
                ],
            },
        )

    documents_exported = {item["id"] for item in documents}
    sections_exported = {section["id"] for item in documents for section in item["sections"]}

    def allow_revision(row):
        return allow_artifact(s.get(Artifact, row.artifact_id) if row.artifact_id else None, caps, s)

    embeds = embed_extension(
        service, s, actor, release, documents_exported,
        section_revision_ids=sections_exported, allow_revision=allow_revision,
    )
    dependencies = set()
    if embeds is not None:
        _unrendered_targets(ReadingService(service).index(s, release), embeds, references, documents, rows)
        extension["document_embeds"] = embeds
        dependencies = _collect_dependency_revisions(s, embeds)
    return extension, dependencies
