"""Project tools shared by Studio conversations and the official MCP gateway."""

from contextlib import nullcontext
from typing import Annotated, Literal

from fastapi import Depends, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .document_embed_contracts import EmbedPatch
from .document_reference_contracts import ReferenceEdit
from .interactive import InteractiveBindingOutput
from .interactive_ai import AssistanceInput, InteractiveAssistant
from .knowledge_locator import DocumentSectionLocator, PrototypeBindingLocator, binding_reference, section_reference
from .knowledge_properties import PropertyPatch
from .knowledge_views import (
    FilterExpression,
    PropertyProjection,
    PropertyQuery,
    PropertyTarget,
    QueryPage,
    SavedViewQuery,
    ViewDefinition,
    WorkspaceScope,
    query_views,
)
from .prototype_contracts import PrototypeEnvelope
from .prototype_edit import Input, Ref
from .service import Actor, DomainError, canonical, sha

MAX_DOCUMENT_PAGE_BYTES = 75 * 1024


class DocumentRead(Input):
    analysis_set_id: Ref | None = None
    release_id: Ref | None = None
    document_id: Ref
    revision_id: Ref
    section_revision_ids: list[Ref] | None = Field(default=None, min_length=1, max_length=32)
    max_chars: int | None = Field(default=None, ge=100, le=30000)
    offset: int = Field(default=0, ge=0)
    include_properties: bool = False
    include_embeds: bool = False
    include_resolved_content: bool = False


class DocumentSlice(BaseModel):
    section_revision_id: str
    name: str
    content: str
    start_offset: int
    end_offset: int
    locator: DocumentSectionLocator | None = None
    studio_url: str | None = None


class DocumentWorkbenchFields(BaseModel):
    properties: PropertyProjection | None = None
    embeds: dict | None = None


class DocumentPage(DocumentWorkbenchFields):
    document_id: str
    entity_revision_id: str
    row_version: int
    sections: list[DocumentSlice]
    offset: int
    next_offset: int | None
    truncated: bool


class LegacyDocument(DocumentWorkbenchFields):
    model_config = ConfigDict(extra="allow")

    document_id: str
    entity_revision_id: str
    content_sha256: str
    markdown: str
    sections: list[dict]
    row_version: int


class ContextBinding(InteractiveBindingOutput):
    locator: PrototypeBindingLocator | None = None
    studio_url: str | None = None


class ToolContext(BaseModel):
    catalog: dict
    binding: ContextBinding | None
    related: dict


class DocumentWrite(ReferenceEdit):
    analysis_set_id: Ref
    document_id: Ref
    base_revision_id: Ref
    row_version: int = Field(ge=1)
    markdown: str | None = Field(default=None, max_length=1_000_000)
    property_patches: list[PropertyPatch] = Field(default_factory=list, max_length=100)
    expected_property_schema_version: int | None = Field(default=None, ge=1, strict=True)
    embed_patches: list[EmbedPatch] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def has_changes(self):
        if self.markdown is None and not (self.reference_patches or self.property_patches or self.embed_patches):
            raise ValueError("请提供正文、属性、引用或嵌入修改")
        return self


class WorkspaceDocumentQuery(Input):
    analysis_set_id: Ref
    query: str = Field(default="", max_length=160)
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=100000)


class FilteredWorkspaceDocuments(WorkspaceScope):
    query: str = Field(default="", max_length=160)
    limit: int = Field(default=30, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=96)
    view_id: Ref | None = None
    view_row_version: int | None = Field(default=None, ge=1, strict=True)
    property_filter: FilterExpression | None = None
    offset: int = Field(default=0, ge=0, le=100000)

    @model_validator(mode="after")
    def exact_pagination(self):
        if bool(self.view_id) != bool(self.view_row_version):
            raise ValueError("查看保存视图需要准确 ID 和版本")
        extended = bool(self.release_id or self.cursor or self.view_id or self.property_filter)
        if extended and self.offset:
            raise ValueError("按条件查询时请使用返回的游标")
        if self.view_id and (self.query or self.property_filter):
            raise ValueError("运行保存视图需沿用其范围和筛选条件")
        return self


class WorkspaceDocumentItem(BaseModel):
    document_id: str
    revision_id: str
    name: str
    path: str
    row_version: int


class WorkspaceDocumentList(BaseModel):
    analysis_set_id: str
    selection_version: int
    editable: bool
    documents: list[WorkspaceDocumentItem]
    next_offset: int | None


class WorkspaceExport(Input):
    analysis_set_id: Ref | None = None
    release_id: Ref | None = None
    format: Literal["markdown_bundle", "pdf", "vksbundle", "readonly_html"] = "readonly_html"
    include_source: bool = False
    local_vectors: bool = False
    document_ids: list[Ref] = Field(default_factory=list, max_length=20)
    document_mode: Literal["project", "original"] = "project"

    @model_validator(mode="after")
    def baseline(self):
        if bool(self.analysis_set_id) == bool(self.release_id):
            raise ValueError("请选择一个草稿或保存版本")
        if self.local_vectors and self.format != "readonly_html":
            raise ValueError("本地向量仅支持单文件 HTML 成品库")
        return self


class ProjectTools:
    def __init__(self, service, assistant=None):
        self.service = service
        self.assistant = assistant or InteractiveAssistant(service)
        self.links = self.assistant.links

    def context(self, actor, pid, form):
        result = self.links.catalog(actor, pid, form.analysis_set_id, form.release_id)
        binding = self.assistant._binding(actor, pid, form)
        if form.release_id and binding and not binding["excluded"]:
            package = next((p for p in result["packages"] if p["id"] == binding["package_id"]), None)
            if package:
                binding = {
                    **binding,
                    **binding_reference(self.service.studio_base_url, pid, form.release_id, package, binding),
                }
        return {
            "catalog": result,
            "binding": binding,
            "related": self.assistant.related(actor, pid, form),
        }

    def _document_headers(self, s, actor, pid, choices):
        from sqlalchemy import func, select

        from .graph_material import graph_evidence, graph_evidence_fields
        from .models import Artifact, Entity, Revision
        from .reading import lookup_batches, lookup_ids, revision_batch_filter

        reading = self.links.reader.reading
        if not (s.info.get("vks_read_only") and s.bind.dialect.name == "sqlite"
                and all(reading.permissions(s, actor, pid))):
            for entity, revision in self.links._rows(s, actor, pid, choices, types={"document"}):
                if not graph_evidence(revision):
                    meta = revision.metadata_json
                    path = meta.get("material_path") or s.get(Artifact, revision.artifact_id).relative_path
                    yield entity.id, revision.id, revision.name, path, meta.get("row_version", 1)
            return

        # Only the selected document headers are needed. Avoid loading section
        # bodies, attachment metadata and ORM relationships for a directory.
        docs = select(Entity.id).where(Entity.project_id == pid, Entity.type == "document")
        ids = [choices[eid] for group in lookup_batches(s, list(choices))
               for eid in s.scalars(docs.where(Entity.id.in_(lookup_ids(s, group))))]
        meta = Revision.metadata_json
        query = reading._owned_revisions(pid).where(Entity.type == "document").add_columns(
            Revision.name, Artifact.relative_path, meta["material_path"].as_string(),
            meta["material_purpose"].as_string(), Revision.locator["relative_path"].as_string(),
            meta["row_version"], func.json_type(meta, "$.row_version"),
        )
        for group in lookup_batches(s, ids):
            for rid, eid, name, path, material, purpose, location, version, kind in s.execute(
                query.where(revision_batch_filter(s, group))
            ):
                if choices.get(eid) != rid or graph_evidence_fields(
                    {"material_path": material, "material_purpose": purpose}, {"relative_path": location},
                ):
                    continue
                yield eid, rid, name, material or path, version if kind is not None else 1

    def workspace_documents(self, actor, pid, form, *, session=None):

        with nullcontext(session) if session is not None else self.links.reader.reading.db() as s:
            analysis, _, choices, _ = self.links.reader.scope(s, actor, pid, form.analysis_set_id, None)
            keyword = form.query.strip().casefold()
            rows = []
            for eid, rid, name, path, version in self._document_headers(s, actor, pid, choices):
                if keyword and keyword not in name.casefold() and keyword not in path.casefold():
                    continue
                rows.append(WorkspaceDocumentItem(
                    document_id=eid,
                    revision_id=rid,
                    name=name,
                    path=path,
                    row_version=version,
                ))
            rows.sort(key=lambda row: (row.path.casefold(), row.document_id))
            end = form.offset + form.limit
            return WorkspaceDocumentList(
                analysis_set_id=analysis.id,
                selection_version=analysis.selection_version,
                editable=analysis.state != "frozen" and self.service._can(s, actor, pid, "knowledge:edit"),
                documents=rows[form.offset:end],
                next_offset=end if end < len(rows) else None,
            )

    def document(self, actor, pid, form):
        from .prototype_read import missing, selected_id

        with self.links.reader.reading.db() as s:
            analysis, release, choices, _ = self.links.reader.scope(
                s, actor, pid, form.analysis_set_id, form.release_id, versioned=True,
            )
            entity, document = selected_id(s, self.service, actor, pid, choices, form.revision_id, "document")
            if entity.id != form.document_id:
                raise missing()
            chapters = self.links.documents._sections(s, entity, document)
            visible = [
                row
                for row in chapters
                if choices.get(row.entity_id) == row.id and self.service._visible_revision(s, actor, pid, row)
            ]
            projected = {}
            one_section = form.section_revision_ids[0] if len(form.section_revision_ids or ()) == 1 else None
            if form.include_properties:
                from .knowledge_views import _property_target

                projected["properties"] = _property_target(
                    self.service, s, actor, pid,
                    PropertyTarget(analysis_set_id=form.analysis_set_id, release_id=form.release_id,
                                   document_id=entity.id, document_revision_id=document.id,
                                   section_revision_id=one_section),
                )
            if form.include_embeds or form.include_resolved_content:
                from .document_embeds import document_embeds

                projected["embeds"] = document_embeds(
                    self.service, s, actor, analysis, release, document.id,
                    section_revision_id=one_section, include_content=form.include_resolved_content,
                )
            if form.max_chars is None and form.section_revision_ids is None and not form.offset:
                legacy = self.links.documents._dto(s, entity, document, sections=visible)
                if len(visible) != len(chapters):
                    legacy.update(
                        markdown="\n\n".join(row.content for row in visible), identity_ambiguities=[], partial=True
                    )
                return {**legacy, **projected}
            if form.section_revision_ids is not None:
                requested = set(form.section_revision_ids)
                if len(requested) != len(form.section_revision_ids):
                    raise DomainError("VKS_INVALID_INPUT", "章节修订不能重复")
                visible = [row for row in visible if row.id in requested]
                if len(visible) != len(requested):
                    raise missing()
            page = self._page_document(pid, release, document, visible, form.offset, form.max_chars or 8000)
            return {**page, **projected}

    def _page_document(self, pid, release, document, sections, offset, budget):
        total = sum(len(row.content) for row in sections)
        if offset > total:
            raise DomainError("VKS_INVALID_INPUT", "续读偏移超出当前可读原文")
        end = min(offset + budget, total)
        # MCP includes the JSON twice and escapes one copy as text. Reserve
        # space for that encoding and for page fields outside the sections.
        remaining = MAX_DOCUMENT_PAGE_BYTES - 1024
        parts, position, page_end = [], 0, offset
        for row in sections:
            if position >= end:
                break
            section_start = position
            start_offset = max(0, offset - position)
            end_offset = min(len(row.content), end - position)
            position += len(row.content)
            if start_offset >= end_offset:
                continue
            location = (
                section_reference(self.service.studio_base_url, pid, release.id, document, row) if release else {}
            )
            part = DocumentSlice(
                section_revision_id=row.id,
                name=row.name[:1000],
                content="",
                start_offset=start_offset,
                end_offset=end_offset,
                **location,
            )
            overhead = len(part.model_dump_json().encode()) + 1
            content_budget = remaining - overhead
            content = row.content[start_offset:end_offset]
            content_bytes = len(canonical(content).encode()) - 2
            if content_bytes > content_budget:
                if parts:
                    break
                # A single section can exhaust the byte budget before the
                # character ceiling. Find its longest fitting Unicode prefix.
                low, high = 0, len(content)
                while low + 1 < high:
                    middle = (low + high) // 2
                    if len(canonical(content[:middle]).encode()) - 2 <= content_budget:
                        low = middle
                    else:
                        high = middle
                if not low:
                    raise DomainError("VKS_BUDGET_EXCEEDED", "章节定位信息超过原文读取预算")
                content = content[:low]
                content_bytes = len(canonical(content).encode()) - 2
                part.end_offset = start_offset + low
            part.content = content
            parts.append(part)
            page_end = section_start + part.end_offset
            remaining -= overhead + content_bytes
            if part.end_offset < end_offset:
                break
        return DocumentPage(
            document_id=document.entity_id,
            entity_revision_id=document.id,
            row_version=document.metadata_json.get("row_version", 1),
            sections=parts,
            offset=offset,
            next_offset=page_end if page_end < total else None,
            truncated=page_end < total,
        ).model_dump(mode="json", exclude_unset=True)

    def save_document(self, actor, pid, form, key, *, validate=None, generation=None):
        from .documents import DocumentService
        from .integration_sync import record
        from .models import Entity, Revision

        service = self.service
        with service.db() as s:
            service.require(s, actor, pid, "knowledge:edit")
            entity = s.get(Entity, form.document_id)
            if not entity or entity.project_id != pid or entity.type != "document":
                raise DomainError("VKS_NOT_FOUND", "未找到文档", 404)

            applied = False

            def write():
                nonlocal applied
                applied = True
                if form.expected_property_schema_version is not None:
                    from .knowledge_properties import property_schema_version

                    project = service.require(s, actor, pid, "knowledge:edit")
                    s.refresh(project, with_for_update=True)
                    service._version(property_schema_version(s, pid), form.expected_property_schema_version)
                _document, _, _, current = DocumentService(service)._selected_document(
                    s, actor, form.document_id, form.analysis_set_id
                )
                locks = current.metadata_json.get("locked_section_ids", [])
                values = form.model_dump(mode="json", exclude_unset=True)
                del values["document_id"], values["row_version"]
                values["locked_section_ids"] = locks
                if validate is None:
                    from .versioning.tracking import track_document

                    track_document(service, s, pid, form.analysis_set_id)
                return DocumentService(service).save_draft(
                    actor,
                    form.document_id,
                    values,
                    form.row_version,
                    session=s,
                    validate=validate,
                    generation=generation,
                )

            result = service.idem(
                s, actor, pid, "workspace.document.save", key, form.model_dump(mode="json", exclude_unset=True), write
            )
            revision = s.get(Revision, result["entity_revision_id"])
            if not revision or not service._visible_revision(s, actor, pid, revision):
                raise DomainError("VKS_NOT_FOUND", "保存结果的当前来源不可访问", 404)
            if not applied or revision.id == form.base_revision_id:
                record(s, pid, "document", revision.id, role="observed" if applied else "replayed",
                       stable_id=form.document_id, scope_id=form.analysis_set_id)
            return result

    def document_snapshot(self, s, actor, pid, form):
        """Validate the selected documents and return their exact revisions."""
        from .documents import DocumentService
        from .models import Analysis, Entity, Release, Revision

        named = s.get(Release, form.release_id) if form.release_id else None
        if named and named.project_id == pid and named.storage_format == "state_root":
            from .versioning.export import release_projection

            release, choices, _ = release_projection(self.service, s, actor, pid, named, include_graphs=False)
            analysis = s.get(Analysis, release.analysis_set_id)
        else:
            analysis, release, choices, _ = self.links.reader.scope(
                s, actor, pid, form.analysis_set_id, form.release_id,
            )
        documents = []
        for eid in sorted(set(form.document_ids)):
            row = s.get(Revision, choices[eid]) if eid in choices else None
            entity = s.get(Entity, eid)
            if (not row or not entity or entity.type != "document"
                    or not self.service._visible_revision(s, actor, pid, row)):
                raise DomainError("VKS_NOT_FOUND", "所选版本中没有可导出的文档", 404)
            for section in DocumentService(self.service)._sections(s, entity, row, None if release else analysis.id):
                if not self.service._visible_revision(s, actor, pid, section):
                    raise DomainError("VKS_NOT_FOUND", "文档章节不可访问", 404)
            documents.append({"document_id": eid, "revision_id": row.id})
        return analysis, release, documents

    def export(self, actor, pid, form, key):
        from .materials import MaterialService
        from .versioning.commits import locked_head, working_analysis
        from .versioning.service import VersionService

        if form.document_ids and form.format == "vksbundle":
            raise DomainError("VKS_INVALID_INPUT", "指定文档导出支持 Markdown、PDF 或 HTML；可回导资料包请导出整个项目")
        operation_key = "chat-export." + sha(key)[:48]
        with self.service.db() as s:
            self.service.require(s, actor, pid, "knowledge:export")
            request = form.model_dump(exclude=set() if form.local_vectors else {"local_vectors"})
            self.service.idem(s, actor, pid, "workspace.export.request", key, request, lambda: {"accepted": True})

            def pin():
                if not form.release_id:
                    locked_head(s, pid)
                analysis, release, documents = self.document_snapshot(s, actor, pid, form) if form.document_ids else (
                    None, None, [],
                )
                if release or form.release_id:
                    return {"release_id": release.id if release else form.release_id}
                name = "指定文档导出" if documents else "会话 / MCP 导出"
                working = working_analysis(s, pid) if self.service.catalogue_writes else None
                if working and working.id == form.analysis_set_id:
                    return VersionService(self.service).save_workspace(
                        actor, pid, {"analysis_set_id": working.id, "name": name,
                                     "expected_selection_version": analysis.selection_version if analysis else None,
                                     "expected_documents": documents},
                        operation_key, session=s, intermediate=False,
                    )
                legacy = MaterialService(self.service).checkpoint(
                    actor, pid, form.analysis_set_id, name, operation_key, session=s,
                )
                return {"release_id": legacy["id"]}

            release = self.service.idem(s, actor, pid, "workspace.export.selection", key, request, pin)["release_id"]
        return self.service.export(
            actor,
            pid,
            {
                "release_id": release,
                "format": form.format,
                "include_source": form.include_source,
                "document_mode": form.document_mode,
                **({"local_vectors": True} if form.local_vectors else {}),
                **({"document_ids": list(form.document_ids)} if form.document_ids else {}),
                **({"documents_only": True} if form.document_ids else {}),
                **(
                    {"include_linked_graphs": True}
                    if form.format == "readonly_html" and not form.release_id and not form.document_ids
                    else {}
                ),
            },
            operation_key,
        )


def install_project_tools(app, service, actor, envelope, assistant):
    tools = ProjectTools(service, assistant)
    prefix = "/api/v3/projects/{pid}/interactive/tools"
    ActorDep = Annotated[Actor, Depends(actor)]

    @app.post(prefix + "/context", response_model=PrototypeEnvelope[ToolContext])
    def context(pid: str, payload: AssistanceInput, request: Request, a: ActorDep):
        return envelope(request, tools.context(a, pid, payload))

    @app.post(prefix + "/document", response_model=PrototypeEnvelope[DocumentPage | LegacyDocument],
              response_model_exclude_unset=True)
    def document(pid: str, payload: DocumentRead, request: Request, a: ActorDep):
        return envelope(request, tools.document(a, pid, payload))

    @app.get(prefix + "/documents", response_model=PrototypeEnvelope[WorkspaceDocumentList])
    def workspace_documents(pid: str, form: Annotated[WorkspaceDocumentQuery, Query()], request: Request, a: ActorDep):
        return envelope(request, tools.workspace_documents(a, pid, form))

    @app.post(prefix + "/documents/query", response_model=PrototypeEnvelope[QueryPage])
    def filtered_documents(pid: str, form: FilteredWorkspaceDocuments, request: Request, a: ActorDep):
        scope = form.model_dump(include={"analysis_set_id", "release_id", "cursor", "limit"}, exclude_none=True)
        if form.view_id:
            data = query_views(
                service, a, pid, SavedViewQuery(**scope, view_row_version=form.view_row_version), view_id=form.view_id,
            )
        else:
            definition = ViewDefinition(
                query=form.query, **({"filter": form.property_filter} if form.property_filter else {}),
            )
            data = query_views(service, a, pid, PropertyQuery(**scope, definition=definition))
        return envelope(request, data)

    @app.post(prefix + "/document/save", response_model=PrototypeEnvelope[dict])
    def save_document(
        pid: str,
        payload: DocumentWrite,
        request: Request,
        a: ActorDep,
        idempotency_key: str = Header(..., min_length=1, max_length=128),
    ):
        from .integration_sync import bind_write_target

        bind_write_target(payload.analysis_set_id, payload.document_id)
        return envelope(request, tools.save_document(a, pid, payload, idempotency_key))

    @app.post(prefix + "/export", response_model=PrototypeEnvelope[dict], status_code=202)
    def export(
        pid: str,
        payload: WorkspaceExport,
        request: Request,
        a: ActorDep,
        idempotency_key: str = Header(..., min_length=1, max_length=128),
    ):
        return envelope(request, tools.export(a, pid, payload, idempotency_key))
