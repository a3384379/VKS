"""Shared reference service endpoints used by Studio and the MCP gateway."""

from typing import Annotated

from fastapi import Depends, Request

from .document_reference_contracts import (
    ReferenceCompare,
    ReferenceComparison,
    ReferenceRebuild,
    ReferenceRebuildResult,
    SectionIdentityPreview,
    SectionIdentityPreviewResult,
    StudioReferenceCheck,
    StudioReferenceCheckPage,
    StudioReferencePage,
    StudioReferenceQuery,
)
from .prototype_contracts import PrototypeEnvelope
from .service import Actor


def install_document_reference_routes(app, service, actor, envelope):
    prefix = "/api/v4/projects/{pid}/document-references"
    actor_dependency = Depends(actor)

    @app.post(prefix + "/query", response_model=PrototypeEnvelope[StudioReferencePage], response_model_exclude_unset=True)
    def query(pid: str, form: StudioReferenceQuery, request: Request, a: Annotated[Actor, actor_dependency]):
        from .document_references import DocumentReferenceService

        values = form.model_dump(mode="json", exclude_none=True, exclude={"include_comparison", "suggest_for_selection_version"})
        data = DocumentReferenceService(service).query(a, pid, values)
        if form.include_comparison and any(
            item["reference_id"] == form.reference_id and item["direction"] in {"both", "outgoing"}
            for item in data["items"]
        ):
            from .document_reference_comparison import compare
            from .service import DomainError

            comparison = compare(service, a, pid, values)
            if comparison["scope"] != data["scope"]:
                raise DomainError("VKS_VERSION_CONFLICT", "引用范围已更新，请重新读取", 412)
            data["comparison"] = comparison
        if form.suggest_for_selection_version is not None:
            from .chatgpt_plan import studio_plan
            from .document_reference_suggestions import suggest_reference
            from .service import DomainError

            if data["scope"].get("selection_version") != form.suggest_for_selection_version:
                raise DomainError("VKS_VERSION_CONFLICT", "草稿已更新，请重新检查后再匹配", 412)
            with studio_plan(service, request, a, pid):
                data["suggestion"] = suggest_reference(service, a, pid, data)
        return envelope(request, data)

    @app.post(
        prefix + "/check", response_model=PrototypeEnvelope[StudioReferenceCheckPage], response_model_exclude_unset=True
    )
    def check(pid: str, form: StudioReferenceCheck, request: Request, a: Annotated[Actor, actor_dependency]):
        from .document_references import DocumentReferenceService

        data = DocumentReferenceService(service).check(a, pid, form.model_dump(mode="json", exclude_none=True))
        return envelope(request, data)

    @app.post(prefix + "/comparison", response_model=PrototypeEnvelope[ReferenceComparison])
    def compare_content(pid: str, form: ReferenceCompare, request: Request, a: Annotated[Actor, actor_dependency]):
        from .document_reference_comparison import compare

        return envelope(request, compare(service, a, pid, form.model_dump(mode="json", exclude_none=True)))

    @app.post(prefix + "/rebuild", response_model=PrototypeEnvelope[ReferenceRebuildResult], response_model_exclude_unset=True)
    def rebuild(pid: str, form: ReferenceRebuild, request: Request, a: Annotated[Actor, actor_dependency]):
        from .document_references import DocumentReferenceService

        data = DocumentReferenceService(service).rebuild(a, pid, str(form.analysis_set_id))
        return envelope(request, data)

    @app.post(
        prefix + "/section-identity/preview",
        response_model=PrototypeEnvelope[SectionIdentityPreviewResult],
        response_model_exclude_unset=True,
    )
    def preview_identity(
        pid: str, form: SectionIdentityPreview, request: Request, a: Annotated[Actor, actor_dependency]
    ):
        from .documents import DocumentService, parse_sections
        from .models import Entity
        from .prototype_read import selected_id
        from .reading import ReadingService
        from .service import DomainError, sha

        if len(form.markdown.encode()) > 1_000_000:
            raise DomainError("VKS_LIMIT_EXCEEDED", "文档草稿超过大小限制", 413)
        reader = ReadingService(service)
        with reader.db() as s:
            service.require(s, a, pid, "knowledge:edit")
            analysis, release = reader.baseline(s, a, pid, str(form.analysis_set_id))
            if release or analysis.state != "draft":
                raise DomainError("VKS_STATE_CONFLICT", "请在工作草稿中预览章节身份", 409)
            service._version(analysis.selection_version, form.expected_selection_version)
            chosen, _ = reader.selections(s, analysis, None)
            current = chosen.get(str(form.document_id))
            if current is None:
                raise DomainError("VKS_NOT_FOUND", "未找到当前文档", 404)
            document, revision = selected_id(s, service, a, pid, chosen, current, "document")
            if revision.id != str(form.base_revision_id):
                raise DomainError("VKS_VERSION_CONFLICT", "文档修订已更新，请重新预览", 412)
            chapters = DocumentService._sections(s, document, revision, analysis.id)
            old_sections = [
                {
                    "section_key": s.get(Entity, row.entity_id).stable_key,
                    "revision_id": row.id,
                    "title": row.name[:300],
                }
                for row in chapters
                if chosen.get(row.entity_id) == row.id and service._visible_revision(s, a, pid, row)
            ]
            selection_version = analysis.selection_version
            title = revision.name
        parsed = parse_sections(form.markdown, title)
        if len(parsed) + len(old_sections) > 2000:
            raise DomainError("VKS_BUDGET_EXCEEDED", "章节过多，请通过准确章节身份映射保存", 413)
        new_sections = [
            {
                "ordinal": row["ordinal"],
                "title": row["title"][:300],
                "content_sha256": sha(row["content"].encode()),
            }
            for row in parsed
        ]
        return envelope(
            request,
            {
                "scope": {
                    "project_id": pid,
                    "analysis_set_id": str(form.analysis_set_id),
                    "selection_version": selection_version,
                },
                "old_sections": old_sections,
                "new_sections": new_sections,
            },
        )
