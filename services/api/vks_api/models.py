from __future__ import annotations
from datetime import datetime, timezone
from hashlib import sha256
from uuid import uuid4
from sqlalchemy import String, Integer, Text, JSON, ForeignKey, UniqueConstraint, Boolean, Index, CheckConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, object_session, query_expression, synonym


def uid():
    return str(uuid4())


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class Base(DeclarativeBase):
    pass


class InputEpoch(Base):
    __tablename__ = "input_epoch"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token: Mapped[str] = mapped_column(String(32))


def external_text(session, key):
    from .object_store import CorruptObject

    if session is None or "vks_objects" not in session.info:
        raise CorruptObject("External text requires the instance's object store")
    info = session.info
    if not (info.get("vks_read_only") and (info.get("vks_inspection_batch") or info.get("vks_graph_read_facts"))):
        return info["vks_objects"].read(key, session=session).decode("utf-8")

    # Evidence alignment revisits immutable chapters. Keep verified text only
    # inside this read snapshot, never across transactions or permission checks.
    from collections import OrderedDict
    from sys import getsizeof

    texts = info.get("vks_inspection_texts")
    if texts is None:
        texts = info["vks_inspection_texts"] = OrderedDict()
    if key in texts:
        texts.move_to_end(key)
        return texts[key]
    value = info["vks_objects"].read(key, session=session).decode("utf-8")
    size = getsizeof(value)
    budget = 512 * 1024
    if size <= budget:
        used = info.get("vks_inspection_text_bytes", 0)
        while used + size > budget or len(texts) >= 128:
            used -= getsizeof(texts.popitem(last=False)[1])
        texts[key] = value
        info["vks_inspection_text_bytes"] = used + size
    return value


def payload_text(inline, external):
    def read(row):
        key = getattr(row, external)
        if key is None:
            return getattr(row, inline)
        return external_text(object_session(row), key)

    def write(row, value):
        if key := getattr(row, external):
            if sha256(value.encode("utf-8")).hexdigest() == key:
                return
            setattr(row, external, None)
        setattr(row, inline, value)

    return synonym(inline, descriptor=property(read, write))


class Identified:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class Project(Identified, Base):
    __tablename__ = "project"
    key: Mapped[str] = mapped_column(String(96), unique=True)
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="active")
    owner_id: Mapped[str] = mapped_column(String(36))
    row_version: Mapped[int] = mapped_column(Integer, default=1)
    current_release_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    __mapper_args__ = {"version_id_col": row_version}


class PrototypeSettings(Base):
    __tablename__ = "prototype_settings"
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    entry_page_key: Mapped[str | None] = mapped_column(String(96), nullable=True)
    menu_order: Mapped[list] = mapped_column(JSON, default=list)
    menu_groups: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    row_version: Mapped[int] = mapped_column(Integer, default=1)
    __mapper_args__ = {"version_id_col": row_version}


class Member(Base):
    __tablename__ = "project_member"
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    role: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="active")


class Credential(Identified, Base):
    __tablename__ = "credential"
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(20))
    actor_id: Mapped[str] = mapped_column(String(36))
    project_id: Mapped[str | None] = mapped_column(ForeignKey("project.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(160), default="")
    scopes: Mapped[list] = mapped_column(JSON, default=list)
    csrf_token: Mapped[str] = mapped_column(String(128), default="")
    expires_at: Mapped[str] = mapped_column(String(40))
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class Analysis(Identified, Base):
    __tablename__ = "analysis_set"
    __table_args__ = (UniqueConstraint("project_id", "key"),)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    key: Mapped[str] = mapped_column(String(96))
    name: Mapped[str] = mapped_column(String(160))
    state: Mapped[str] = mapped_column(String(30), default="draft")
    selection_version: Mapped[int] = mapped_column(Integer, default=1)
    sources: Mapped[list] = mapped_column(JSON, default=list)
    ruleset_version: Mapped[str] = mapped_column(String(96), default="explicit-binding-v1")
    runtime_alignment: Mapped[str] = mapped_column(String(20), default="unknown")
    created_by: Mapped[str] = mapped_column(String(36))
    __mapper_args__ = {"version_id_col": selection_version}


class Artifact(Identified, Base):
    __tablename__ = "artifact"
    __table_args__ = (
        UniqueConstraint("project_id", "snapshot_id", "relative_path"),
        Index("ix_artifact_scope_facts", "id", "project_id"),
        Index("ix_artifact_project_kind_snapshot", "project_id", "kind", "snapshot_id"),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    snapshot_id: Mapped[str] = mapped_column(String(36))
    relative_path: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(40))
    media_type: Mapped[str] = mapped_column(String(128), default="application/octet-stream")
    sensitivity: Mapped[str] = mapped_column(String(20), default="internal")
    object_key: Mapped[str] = mapped_column(String(64))
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)


class Entity(Identified, Base):
    __tablename__ = "entity"
    __table_args__ = (
        UniqueConstraint("project_id", "type", "stable_key"),
        Index("ix_entity_scope_facts", "id", "project_id", "type", "stable_key"),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    type: Mapped[str] = mapped_column(String(20))
    stable_key: Mapped[str] = mapped_column(String(1000))


class Revision(Identified, Base):
    __tablename__ = "entity_revision"
    __table_args__ = (
        UniqueConstraint("entity_id", "content_sha256"),
        Index(
            "ix_revision_scope_inputs",
            "id",
            "project_id",
            "entity_id",
            "artifact_id",
            "content_sha256",
            "semantic_content_sha256",
        ),
    )
    entity_id: Mapped[str] = mapped_column(ForeignKey("entity.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    artifact_id: Mapped[str | None] = mapped_column(ForeignKey("artifact.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(1000))
    inline_content: Mapped[str] = mapped_column("content", Text, default="")
    external_content_hash: Mapped[str | None] = mapped_column(String(64))
    content = payload_text("inline_content", "external_content_hash")
    content_sha256: Mapped[str] = mapped_column(String(64))
    semantic_content_sha256: Mapped[str] = mapped_column(String(64))
    locator: Mapped[dict] = mapped_column(JSON, default=dict)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)
    # Read-only SQLite graph batches can ask for structure separately. The
    # mapped metadata_json column always remains the complete source value.
    _graph_structure = query_expression()


def document_structure(revision):
    """Only for status, material identity and section membership checks."""
    if isinstance(revision, Revision):
        # load_only() may defer the optional SQL expression itself. Never
        # trigger a lazy load for an expression that has no backing column.
        state = vars(revision)
        if "metadata_json" not in state and state.get("_graph_structure") is not None:
            return state["_graph_structure"]
    return getattr(revision, "metadata_json", {})


class Selection(Base):
    __tablename__ = "analysis_set_entity"
    __table_args__ = (Index("ix_selection_revision_inputs", "analysis_set_id", "entity_revision_id", "entity_id"),)
    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"), primary_key=True)
    entity_id: Mapped[str] = mapped_column(ForeignKey("entity.id"), primary_key=True)
    entity_revision_id: Mapped[str] = mapped_column(ForeignKey("entity_revision.id"))


class DocumentReferenceGeneration(Base):
    __tablename__ = "document_reference_generation"
    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    scope_fingerprint: Mapped[str] = mapped_column(String(64))
    generation: Mapped[str] = mapped_column(String(64))
    index_state: Mapped[str] = mapped_column(String(20))
    generated_at: Mapped[str] = mapped_column(String(40))
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    inputs: Mapped[dict] = mapped_column(JSON, default=dict)
    reference_count: Mapped[int] = mapped_column(Integer, default=0)


class DocumentReferenceIndex(Base):
    __tablename__ = "document_reference_index"
    __table_args__ = (
        UniqueConstraint("analysis_set_id", "source_document_revision_id", "occurrence_key"),
        Index(
            "ix_document_reference_source",
            "analysis_set_id",
            "source_document_revision_id",
            "source_section_revision_id",
        ),
        Index(
            "ix_document_reference_target",
            "analysis_set_id",
            "target_document_revision_id",
            "target_section_revision_id",
        ),
        Index("ix_reference_out_page", "analysis_set_id", "source_document_revision_id",
              "source_section_revision_id", "reference_id"),
        Index("ix_reference_in_page", "analysis_set_id", "target_document_revision_id",
              "target_section_revision_id", "reference_id"),
        Index("ix_document_reference_selector", "analysis_set_id", "selector_sha256"),
    )

    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"), primary_key=True)
    reference_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    source_document_id: Mapped[str] = mapped_column(ForeignKey("entity.id"))
    source_document_revision_id: Mapped[str] = mapped_column(ForeignKey("entity_revision.id"))
    source_section_revision_id: Mapped[str | None] = mapped_column(ForeignKey("entity_revision.id"), nullable=True)
    target_document_revision_id: Mapped[str | None] = mapped_column(ForeignKey("entity_revision.id"), nullable=True)
    target_section_revision_id: Mapped[str | None] = mapped_column(ForeignKey("entity_revision.id"), nullable=True)
    occurrence_key: Mapped[str] = mapped_column(String(128))
    selector_sha256: Mapped[str] = mapped_column(String(64))
    resolution_status: Mapped[str] = mapped_column(String(20))
    content_status: Mapped[str] = mapped_column(String(20))
    excluded: Mapped[bool] = mapped_column(Boolean, default=False)
    declaration_sha256: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)


class Evidence(Identified, Base):
    __tablename__ = "evidence"
    __table_args__ = (Index("ix_evidence_scope_id", "project_id", "analysis_set_id", "id"),)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"), index=True)
    artifact_id: Mapped[str] = mapped_column(ForeignKey("artifact.id"))
    stable_key: Mapped[str] = mapped_column(String(1000))
    evidence_kind: Mapped[str] = mapped_column(String(20))
    content_sha256: Mapped[str] = mapped_column(String(64))
    locator: Mapped[dict] = mapped_column(JSON, default=dict)
    inline_excerpt: Mapped[str] = mapped_column("excerpt", Text, default="")
    inline_claim: Mapped[str] = mapped_column("claim", Text, default="")
    external_excerpt_hash: Mapped[str | None] = mapped_column(String(64))
    external_claim_hash: Mapped[str | None] = mapped_column(String(64))
    excerpt = payload_text("inline_excerpt", "external_excerpt_hash")
    claim = payload_text("inline_claim", "external_claim_hash")


class Relation(Identified, Base):
    __tablename__ = "relation"
    __table_args__ = (UniqueConstraint("analysis_set_id", "from_revision_id", "to_revision_id", "relation_type"),)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"), index=True)
    from_revision_id: Mapped[str] = mapped_column(ForeignKey("entity_revision.id"))
    to_revision_id: Mapped[str] = mapped_column(ForeignKey("entity_revision.id"))
    relation_type: Mapped[str] = mapped_column(String(40))
    excluded: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    validity_status: Mapped[str] = mapped_column(String(20), default="valid")
    causal_basis: Mapped[str] = mapped_column(String(40), default="not_established")
    evidence_ids: Mapped[list] = mapped_column(JSON, default=list)
    reason: Mapped[str] = mapped_column(Text, default="")
    row_version: Mapped[int] = mapped_column(Integer, default=1)
    manual_lock: Mapped[bool] = mapped_column(Boolean, default=False)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    __mapper_args__ = {"version_id_col": row_version}

    def citation_order(self):
        return self.created_at, (self.metadata_json or {}).get("citation_source_id", self.id)


class Job(Identified, Base):
    __tablename__ = "job"
    __table_args__ = (
        Index("ix_job_project_creator_time", "project_id", "created_by", "created_at", "id"),
        Index("ix_job_project_creator_state", "project_id", "created_by", "state"),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    state: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    stage: Mapped[str] = mapped_column(String(96), default="VALIDATE")
    completeness: Mapped[str] = mapped_column(String(20), default="none")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    issue_count: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[str] = mapped_column(String(36))
    input_json: Mapped[dict] = mapped_column(JSON, default=dict)
    result_json: Mapped[dict] = mapped_column(JSON, default=dict)
    error_json: Mapped[dict] = mapped_column(JSON, default=dict)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    lease_until: Mapped[str | None] = mapped_column(String(40), nullable=True)
    updated_at: Mapped[str] = mapped_column(String(40), default=now)


class Outbox(Identified, Base):
    __tablename__ = "outbox_event"
    job_id: Mapped[str] = mapped_column(ForeignKey("job.id"), unique=True)
    dispatched: Mapped[bool] = mapped_column(Boolean, default=False)


RELEASE_FORMAT_CHECK = (
    "(storage_format = 'legacy_manifest' AND analysis_set_id IS NOT NULL "
    "AND manifest_json IS NOT NULL AND manifest_sha256 IS NOT NULL "
    "AND commit_id IS NULL AND root_hash IS NULL) OR "
    "(storage_format = 'state_root' AND analysis_set_id IS NULL "
    "AND manifest_json IS NULL AND manifest_sha256 IS NULL "
    "AND commit_id IS NOT NULL AND root_hash IS NOT NULL)"
)


class Release(Identified, Base):
    __tablename__ = "knowledge_release"
    __table_args__ = (
        UniqueConstraint("project_id", "release_no"),
        UniqueConstraint("analysis_set_id"),
        CheckConstraint(RELEASE_FORMAT_CHECK, name="ck_knowledge_release_format"),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    analysis_set_id: Mapped[str | None] = mapped_column(ForeignKey("analysis_set.id"))
    release_no: Mapped[str] = mapped_column(String(64))
    manifest_sha256: Mapped[str | None] = mapped_column(String(64))
    manifest_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    storage_format: Mapped[str] = mapped_column(String(20), default="legacy_manifest", server_default="legacy_manifest")
    commit_id: Mapped[str | None] = mapped_column(ForeignKey("project_commit.id", name="fk_release_commit"), index=True)
    root_hash: Mapped[str | None] = mapped_column(String(64))
    published_by: Mapped[str] = mapped_column(String(36))
    change_note: Mapped[str] = mapped_column(Text)


class Upload(Identified, Base):
    __tablename__ = "upload_session"
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    artifact_id: Mapped[str] = mapped_column(String(36), unique=True)
    created_by: Mapped[str] = mapped_column(String(36))
    filename: Mapped[str] = mapped_column(String(255))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    media_type: Mapped[str] = mapped_column(String(128))
    complete: Mapped[bool] = mapped_column(Boolean, default=False)
    expires_at: Mapped[str] = mapped_column(String(40))


class Idempotency(Identified, Base):
    __tablename__ = "idempotency"
    __table_args__ = (UniqueConstraint("project_id", "actor_id", "operation", "key"),)
    project_id: Mapped[str] = mapped_column(String(36))
    actor_id: Mapped[str] = mapped_column(String(36))
    operation: Mapped[str] = mapped_column(String(100))
    key: Mapped[str] = mapped_column(String(128))
    payload_hash: Mapped[str] = mapped_column(String(64))
    response_json: Mapped[dict] = mapped_column(JSON)


class Audit(Identified, Base):
    __tablename__ = "audit_event"
    project_id: Mapped[str | None] = mapped_column(ForeignKey("project.id"), nullable=True, index=True)
    actor_id: Mapped[str] = mapped_column(String(36))
    action: Mapped[str] = mapped_column(String(100))
    resource_id: Mapped[str] = mapped_column(String(36))
    outcome: Mapped[str] = mapped_column(String(20), default="succeeded")
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)


def relation_payload(value):
    """Read legacy immutable snapshots without rewriting their bytes/hash."""
    row = dict(value)
    legacy = row.pop("review_status", None)
    row.setdefault("excluded", legacy == "rejected")
    return row


class KnowledgePropertySchema(Base):
    __tablename__ = "knowledge_property_schema"
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), primary_key=True)
    schema_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    definitions_json: Mapped[list] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class KnowledgeSavedView(Identified, Base):
    __tablename__ = "knowledge_saved_view"
    __table_args__ = (Index("ix_knowledge_saved_view_project", "project_id", "archived", "id"),)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    owner_id: Mapped[str] = mapped_column(String(36))
    visibility: Mapped[str] = mapped_column(String(20))
    row_version: Mapped[int] = mapped_column(Integer, default=1)
    name: Mapped[str] = mapped_column(String(160))
    definition_json: Mapped[dict] = mapped_column(JSON)
    updated_at: Mapped[str] = mapped_column(String(40), default=now)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    __mapper_args__ = {"version_id_col": row_version}


class KnowledgeEvidencePack(Identified, Base):
    __tablename__ = "knowledge_evidence_pack"
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"), index=True)
    actor_id: Mapped[str] = mapped_column(String(36))
    fingerprint: Mapped[str] = mapped_column(String(64))
    object_key: Mapped[str] = mapped_column(String(64))


class KnowledgeOriginEvent(Identified, Base):
    __tablename__ = "knowledge_origin_event"
    __table_args__ = (Index("ix_knowledge_origin_pending", "processed", "created_at", "id"),)
    project_id: Mapped[str] = mapped_column(ForeignKey("project.id"))
    analysis_set_id: Mapped[str] = mapped_column(ForeignKey("analysis_set.id"))
    actor_id: Mapped[str] = mapped_column(String(36))
    kind: Mapped[str] = mapped_column(String(48))
    input_sha256: Mapped[str] = mapped_column(String(64))
    inputs_json: Mapped[dict] = mapped_column(JSON)
    processed: Mapped[bool] = mapped_column(Boolean, default=False)
