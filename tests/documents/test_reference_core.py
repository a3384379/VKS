"""Exact link occurrence, revision and permission regressions for VKS 4.0."""

import re
from io import BytesIO
from zipfile import ZipFile

import pytest
from sqlalchemy import delete, event, select
from vks_api.document_references import DocumentReferenceService
from vks_api.documents import DocumentService, digest, parse_sections
from vks_api.knowledge import KnowledgeService
from vks_api.materials import MaterialService
from vks_api.models import Analysis, Artifact, DocumentReferenceIndex, Entity, Relation, Revision, Selection
from vks_api.project_tools import DocumentWrite, ProjectTools
from vks_api.service import DomainError, Service

from packages.analyzers.document_references import extract, selector
from tests.interactive.test_materials import activate, stage


@pytest.fixture
def workspace(tmp_path):
    service = Service(tmp_path)
    _, actor = service.login(service.bootstrap_token)
    pid = service.create_project(actor, {"key": "docrefs", "name": "Document references"}, "create")["id"]
    manager = MaterialService(service)
    aid = manager.open(actor, pid)["analysis_set_id"]
    yield service, actor, pid, aid, manager
    service.engine.dispose()


def install(workspace, files, *, aid=None, package_id=None):
    service, actor, pid, original_aid, manager = workspace
    aid = aid or original_aid
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    material = stage(service, actor, manager, pid, aid, "documents", output.getvalue(), package_id, filename="docs.zip")
    activate(service, actor, manager, pid, aid, [material])
    return material


def documents(workspace, aid=None):
    service, actor, pid, original_aid, _ = workspace
    return {row["name"]: row for row in service.workspace(actor, pid, aid or original_aid)["documents"]}


def reference_query(workspace, document, *, aid=None, release=None, **params):
    service, actor, pid, original_aid, _ = workspace
    scope = {"release_id": release} if release else {"analysis_set_id": aid or original_aid}
    return DocumentReferenceService(service).query(
        actor,
        pid,
        dict(
            scope,
            document_id=document["entity_id"],
            revision_id=document["entity_revision_id"],
            **params,
        ),
    )


def write_doc(workspace, document, markdown=None, aid=None, **params):
    service, actor, _pid, original_aid, _ = workspace
    aid = aid or original_aid
    current = service.get_document(actor, document["entity_id"], document["entity_revision_id"])
    with service.db() as s:
        selection_version = s.get(Analysis, aid).selection_version
    return DocumentWrite(
        analysis_set_id=aid,
        document_id=document["entity_id"],
        base_revision_id=current["entity_revision_id"],
        row_version=current["row_version"],
        markdown=current["markdown"] if markdown is None else markdown,
        expected_selection_version=selection_version,
        **params,
    )


@pytest.mark.parametrize("surrounding", ["before", "after", "both"])
def test_repeated_links_keep_review_decisions_after_unrelated_text_edit(workspace, surrounding):
    service, actor, pid, _, _ = workspace
    links = "See [twice](rules.md#Detail) and [twice](rules.md#Detail)."
    paragraphs = []
    if surrounding in {"before", "both"}:
        paragraphs.append("Amendable prose.")
    paragraphs.append(links)
    if surrounding in {"after", "both"}:
        paragraphs.append("Amendable prose.")
    markdown = "# Source\n\n" + "\n\n".join(paragraphs)
    install(workspace, {"source.md": markdown, "rules.md": "# Rules\n\n## Detail\n\nExample."})
    document = documents(workspace)["Source"]
    before = reference_query(workspace, document, direction="outgoing")["items"]
    assert len(before) == 2 and before[0]["reference_id"] != before[1]["reference_id"]
    tools = ProjectTools(service)
    tools.save_document(
        actor,
        pid,
        write_doc(
            workspace,
            document,
            reference_patches=[
                {
                    "op": "exclude",
                    "reference_id": before[0]["reference_id"],
                    "expected_source_declaration_sha256": before[0]["source_declaration_sha256"],
                }
            ],
        ),
        "exclude-first",
    )
    document = documents(workspace)["Source"]
    tools.save_document(
        actor,
        pid,
        write_doc(
            workspace,
            document,
            markdown.replace("Amendable prose.", "Updated introductory or trailing material."),
        ),
        "unrelated-edit",
    )
    after = reference_query(workspace, documents(workspace)["Source"], direction="outgoing", include_excluded=True)[
        "items"
    ]
    assert [item["reference_id"] for item in after] == [item["reference_id"] for item in before]
    assert [item["excluded"] for item in after] == [True, False]


def test_parser_counts_unicode_and_reference_definitions_and_ignores_literal_links():
    raw = "# 🧾\r\n\r\n- 示例 [金额][规则]\r\n\r\n[规则]: ../../规则.md#金额\r\n\r\n"
    raw += "`[code](x.md)` ![image](x.md) [external](https://example.test/a.md)\r\n"
    raw += "```md\r\n[example](x.md)\r\n```\r\n"
    rows, _ = extract(raw, "a/b/example.md")
    assert len(rows) == 1
    row = rows[0]
    assert raw[row["source_range"]["start_offset"] : row["source_range"]["end_offset"]] == "[金额][规则]"
    assert raw[row["definition_range"]["start_offset"] : row["definition_range"]["end_offset"]].startswith("[规则]:")
    assert selector(row["href"], "a/b/example.md") == {"path": "规则.md", "fragment": "金额"}
    assert selector("../../../规则.md", "a/b/example.md") == {"unsupported": True}
    assert selector("../%252e%252e/%252e.md", "a/b/example.md")["path"] == "a/%2e%2e/%2e.md"


def test_batch_occurrences_patch_rebuild_identity_and_freeze(workspace):
    service, actor, pid, aid, _ = workspace
    install(
        workspace,
        {
            "sub/source.md": "# 来源\n\n已引用 [规则](../rules.md#金额)，再次 [金额规则](../rules.md#金额)。\n",
            "rules.md": "# 规则\n\n金额\n=====\n\n按比例支付。\n",
        },
    )
    old = documents(workspace)
    source, target = old["来源"], old["规则"]
    outgoing = reference_query(workspace, source, direction="outgoing", limit=1)
    assert outgoing["truncated"] and outgoing["index_state"] == "ready"
    item = outgoing["items"][0]
    assert item["target_section_title"] == "金额" and item["content_status"] == "unchanged"
    assert (
        reference_query(workspace, source, direction="outgoing", limit=1, cursor=outgoing["next_cursor"])["items"][0][
            "reference_id"
        ]
        != item["reference_id"]
    )
    incoming = reference_query(workspace, target, direction="incoming")
    assert len(incoming["items"]) == 2
    with service.db() as s:
        edge = s.scalar(select(Relation).where(Relation.analysis_set_id == aid, Relation.relation_type == "references"))
        assert edge.metadata_json["occurrence_count"] == 2
    snapshot = service.save_snapshot(actor, pid, {"analysis_set_id": aid}, "snapshot")
    saved = reference_query(workspace, source, release=snapshot["id"])
    assert saved["items"][0]["target_section_revision_id"] == item["target_section_revision_id"]

    draft = KnowledgeService(service).clone(actor, pid, aid, "Continue", "clone")["id"]
    target_detail = service.get_document(actor, target["entity_id"], target["entity_revision_id"])
    previous = next(row for row in target_detail["sections"] if row["name"] == "金额")
    markdown = "# 规则\n\n# 新金额\n\n按新金额支付。\n"
    section = parse_sections(markdown, "规则")[1]
    save = write_doc(
        workspace,
        target,
        markdown,
        aid=draft,
        section_identity_map=[
            {
                "new_heading_ordinal": 1,
                "section_key": previous["stable_key"],
                "expected_section_revision_id": previous["revision_id"],
                "new_section_content_sha256": digest(section["content"]),
            }
        ],
    )
    tools = ProjectTools(service)
    changed_target = tools.save_document(actor, pid, save, "change-target")
    assert changed_target["sections"][1]["entity_id"] == previous["entity_id"]
    after = reference_query(workspace, source, aid=draft)
    assert [row["content_status"] for row in after["items"]] == ["changed", "changed"]
    assert {row["target_section_title"] for row in after["items"]} == {"新金额"}
    assert reference_query(workspace, source, release=snapshot["id"]) == saved

    next_patch = {
        "op": "acknowledge_content",
        "reference_id": item["reference_id"],
        "expected_source_declaration_sha256": item["source_declaration_sha256"],
        "expect_target": {
            "document_revision_id": changed_target["entity_revision_id"],
            "section_revision_id": changed_target["sections"][1]["revision_id"],
            "content_sha256": digest(section["content"]),
        },
    }
    bad_patch = dict(next_patch, expected_source_declaration_sha256="0" * 64)
    with pytest.raises(DomainError) as exc:
        tools.save_document(actor, pid, write_doc(workspace, source, aid=draft, reference_patches=[bad_patch]), "bad")
    assert exc.value.code == "VKS_VERSION_CONFLICT"
    assert documents(workspace, draft)["来源"] == source
    save = write_doc(workspace, source, aid=draft, reference_patches=[next_patch])
    repaired = tools.save_document(actor, pid, save, "ack")
    assert tools.save_document(actor, pid, save, "ack") == repaired
    with service.db() as s:
        old_revision, current = (
            s.get(Revision, source["entity_revision_id"]),
            s.get(Revision, repaired["entity_revision_id"]),
        )
        assert current.artifact_id == old_revision.artifact_id
        assert current.metadata_json["section_revision_ids"] == old_revision.metadata_json["section_revision_ids"]
        s.execute(delete(DocumentReferenceIndex).where(DocumentReferenceIndex.analysis_set_id == draft))
    references = DocumentReferenceService(service)
    references.rebuild(actor, pid, draft)
    after = reference_query(workspace, documents(workspace, draft)["来源"], aid=draft)
    assert {row["content_status"] for row in after["items"]} == {"unchanged", "changed"}


def test_native_anchor_resolution_and_confidential_target_projection(workspace):
    service, actor, pid, aid, _ = workspace
    install(
        workspace,
        {
            "index.html": '<h1>Source</h1><nav><a href="rules.html#special">目录</a></nav><p>参见 <a href="rules.html#special">规则</a>。</p>',
            "rules.html": '<h1>Rules</h1><h2 id="special">Always visible for owners</h2><p>本文。</p>',
        },
    )
    old = documents(workspace)
    source, target = old["Source"], old["Rules"]
    result = reference_query(workspace, source)
    assert [row["target_section_title"] for row in result["items"]] == ["Always visible for owners"] * 2
    assert {row["role"] for row in result["items"]} == {"content", "navigation"}
    with service.db() as s:
        revision = s.get(Revision, target["entity_revision_id"])
        s.get(Artifact, revision.artifact_id).sensitivity = "confidential"
    saved = service.save_snapshot(actor, pid, {"analysis_set_id": aid}, "frozen")
    token = service.create_token(
        actor,
        pid,
        {"name": "reader", "scopes": ["knowledge:read"], "expires_in_days": 1},
    )
    viewer = service.authenticate(token["token"], "token")
    form = {"release_id": saved["id"], "document_id": source["entity_id"], "revision_id": source["entity_revision_id"]}
    redacted = DocumentReferenceService(service).query(viewer, pid, form)
    assert len(redacted["items"]) == 2
    for item in redacted["items"]:
        assert item["resolution_status"] == "unavailable"
        assert item["target_document_title"] is None and item["target_document_revision_id"] is None
        assert item["basis_target_content_sha256"] is None


def test_legacy_rebuild_job_swaps_atomically_and_persists_inferred_binding(workspace, monkeypatch):
    from vks_api import document_references as core

    service, actor, pid, aid, _ = workspace
    install(
        workspace,
        {
            "source.md": "# Source\n\nSee [the rules](rules.md#Figure).",
            "rules.md": "# Rules\n\n## Figure\n\nOriginal text.",
        },
    )
    before = documents(workspace)
    source = before["Source"]
    with service.db() as s:
        docs = DocumentService(service)
        old = s.get(Revision, source["entity_revision_id"])
        artifact = s.get(Artifact, old.artifact_id)
        doc = s.get(Entity, old.entity_id)
        metadata = dict(old.metadata_json)
        metadata.pop("reference_sidecar")
        metadata.pop("reference_sidecar_sha256")
        legacy = docs._revision(s, doc, artifact, old.name, old.content, old.locator, metadata)
        s.get(Selection, (aid, doc.id)).entity_revision_id = legacy.id
        s.get(Analysis, aid).selection_version += 1
        legacy_id, artifact_id = legacy.id, artifact.id

    monkeypatch.setattr(core, "REBUILD_INLINE_LIMIT", 1)
    ref_service = DocumentReferenceService(service)
    first = ref_service.rebuild(actor, pid, aid)
    assert first["index_state"] == "building"
    assert ref_service.rebuild(actor, pid, aid)["job_id"] == first["job_id"]
    assert reference_query(workspace, documents(workspace)["Source"])["index_state"] == "building"
    service.process_job(first["job_id"])
    job = service.get_job(actor, first["job_id"])
    assert job["state"] == "succeeded", job
    new_source = documents(workspace)["Source"]
    assert new_source["entity_revision_id"] != legacy_id
    with service.db() as s:
        new = s.get(Revision, new_source["entity_revision_id"])
        assert new.artifact_id == artifact_id
        assert "reference_sidecar" not in s.get(Revision, legacy_id).metadata_json
        assert new.metadata_json["reference_sidecar"]["declarations"][0]["binding_origin"] == "inferred"
    before = reference_query(workspace, new_source)["items"][0]

    replacement = "# Rules\n\n## Replacement\n\nOriginal text."
    target = documents(workspace)["Rules"]
    ProjectTools(service).save_document(actor, pid, write_doc(workspace, target, replacement), "rename-target")
    result = reference_query(workspace, new_source)["items"][0]
    assert result["reference_id"] == before["reference_id"]
    assert result["target_section_title"] == "Replacement"


def test_incremental_rebuild_does_not_reprocess_unrelated_source(workspace, monkeypatch):
    from vks_api import document_references as core

    service, actor, pid, _, _ = workspace
    install(
        workspace,
        {
            "one.md": "# One\n\nRead [the current rule](rule.md#Rule).",
            "rule.md": "# Rule\n\nBefore.",
            "three.md": "# Three\n\nRead [the unrelated rule](other.md#Other).",
            "other.md": "# Other\n\nUnrelated.",
        },
    )
    before = documents(workspace)
    seen = []
    declarations = core._declarations

    def track(document):
        seen.append(document.revision.id)
        return declarations(document)

    monkeypatch.setattr(core, "_declarations", track)
    edit = write_doc(workspace, before["Rule"], "# Rule\n\nAfter.")
    statements = []

    def record(_connection, _cursor, statement, params, _context, _executemany):
        statements.append((statement, params))

    event.listen(service.engine, "before_cursor_execute", record)
    try:
        ProjectTools(service).save_document(actor, pid, edit, "edit-rule")
    finally:
        event.remove(service.engine, "before_cursor_execute", record)
    payload_reads = [
        sql for sql, _ in statements if sql.startswith("SELECT") and "document_reference_index.payload" in sql
    ]
    assert payload_reads and all("source_document_revision_id IN" in sql for sql in payload_reads)
    assert any("selector_sha256 IN" in sql for sql, _ in statements if sql.startswith("SELECT"))
    assert any("relation.from_revision_id IN" in sql for sql, _ in statements if sql.startswith("SELECT"))
    body_reads = [
        params
        for sql, params in statements
        if sql.startswith("SELECT") and re.search(r"\bentity_revision\.content\b", sql)
    ]
    assert body_reads and all(before["Three"]["entity_revision_id"] not in params for params in body_reads)
    assert before["One"]["entity_revision_id"] in seen
    assert before["Three"]["entity_revision_id"] not in seen
    assert reference_query(workspace, before["One"])["items"][0]["content_status"] == "changed"
    assert reference_query(workspace, before["Three"])["items"][0]["content_status"] == "unchanged"


def test_late_target_binding_survives_rebuild_and_exact_section_rename(workspace, monkeypatch):
    from vks_api import document_references as core

    service, actor, pid, aid, _ = workspace
    files = {
        "source.md": "# Source\n\nSee [the rule](rule.md#Old).",
        "observer.md": "# Observer\n\nRead [the source document](source.md).",
        "spare.md": "# Spare\n\nRead [the separate rule](other.md#Other).",
        "other.md": "# Other\n\nSeparate text.",
    }
    package = install(workspace, files)
    old_source = documents(workspace)["Source"]
    original = reference_query(workspace, old_source, direction="outgoing")["items"][0]
    assert original["resolution_status"] == "missing_document"
    saved = service.save_snapshot(actor, pid, {"analysis_set_id": aid}, "freeze-before-target")
    original_frozen = reference_query(workspace, old_source, release=saved["id"], direction="outgoing")
    draft = KnowledgeService(service).clone(actor, pid, aid, "Add late target", "clone-for-target")["id"]

    refreshed_sources = []
    original_project = core._project

    def project(docs, warnings, *, affected=None, existing=()):
        if affected is not None:
            refreshed_sources.extend(doc.revision.id for doc in docs if doc.revision.id in affected)
        return original_project(docs, warnings, affected=affected, existing=existing)

    monkeypatch.setattr(core, "_project", project)
    prior_spare = documents(workspace, draft)["Spare"]
    install(
        workspace,
        {**files, "rule.md": "# Rules\n\n## Old\n\nBefore."},
        aid=draft,
        package_id=package["package_id"],
    )
    active = documents(workspace, draft)
    new_source = active["Source"]
    assert new_source["entity_revision_id"] != old_source["entity_revision_id"]
    assert active["Spare"] == prior_spare
    assert old_source["entity_revision_id"] in refreshed_sources
    assert prior_spare["entity_revision_id"] not in refreshed_sources
    observer = active["Observer"]
    assert observer["entity_revision_id"] not in refreshed_sources
    observed = reference_query(workspace, observer, aid=draft)["items"][0]
    assert observed["target_document_revision_id"] == new_source["entity_revision_id"]
    assert observed["content_status"] == "unchanged"
    projected = reference_query(workspace, new_source, aid=draft, direction="outgoing")["items"][0]
    assert projected["reference_id"] == original["reference_id"]
    assert projected["resolution_status"] == "resolved" and projected["content_status"] == "unchanged"
    with service.db() as s:
        previous = s.get(Revision, old_source["entity_revision_id"])
        current = s.get(Revision, new_source["entity_revision_id"])
        assert previous.artifact_id == current.artifact_id
        assert current.metadata_json["section_revision_ids"] == previous.metadata_json["section_revision_ids"]
        assert previous.metadata_json["reference_sidecar"]["declarations"][0]["binding"] is None
        assert current.metadata_json["reference_sidecar"]["declarations"][0]["binding_origin"] == "inferred"

    assert reference_query(workspace, old_source, release=saved["id"], direction="outgoing") == original_frozen
    target = active["Rules"]
    old_target_sections = service.get_document(actor, target["entity_id"], target["entity_revision_id"])["sections"]
    old_target = old_target_sections[1]
    source_markdown = "# Rules\n\n## New\n\nChanged."
    identity = {
        "new_heading_ordinal": 1,
        "section_key": old_target["stable_key"],
        "expected_section_revision_id": old_target["revision_id"],
        "new_section_content_sha256": digest(parse_sections(source_markdown, "Rules")[1]["content"]),
    }
    tools = ProjectTools(service)
    tools.save_document(
        actor,
        pid,
        write_doc(
            workspace,
            target,
            source_markdown,
            aid=draft,
            section_identity_map=[identity],
        ),
        "rename-late-target",
    )
    after = reference_query(workspace, new_source, aid=draft, direction="outgoing")
    assert after["items"][0]["target_section_title"] == "New"
    assert after["items"][0]["content_status"] == "changed"
    DocumentReferenceService(service).rebuild(actor, pid, draft)
    assert reference_query(workspace, new_source, aid=draft, direction="outgoing") == after

    # Recreate a draft left on the original unbound sidecar by an older indexer.
    # Rebuild should attach the first stable target to an existing sidecar as
    # well as to legacy sources that had no sidecar at all.
    with service.db() as s:
        s.get(Selection, (draft, old_source["entity_id"])).entity_revision_id = old_source["entity_revision_id"]
        s.get(Selection, (draft, target["entity_id"])).entity_revision_id = target["entity_revision_id"]
        for section in old_target_sections:
            s.get(Selection, (draft, section["entity_id"])).entity_revision_id = section["revision_id"]
        s.get(Analysis, draft).selection_version += 1
    DocumentReferenceService(service).rebuild(actor, pid, draft)
    rebuilt = reference_query(workspace, documents(workspace, draft)["Source"], aid=draft, direction="outgoing")[
        "items"
    ][0]
    assert rebuilt["reference_id"] == original["reference_id"] and rebuilt["content_status"] == "unchanged"

    with service.db() as s:
        s.get(Selection, (draft, old_source["entity_id"])).entity_revision_id = old_source["entity_revision_id"]
        s.get(Analysis, draft).selection_version += 1
    finalized = service.save_snapshot(actor, pid, {"analysis_set_id": draft}, "adopt-while-freezing")
    chosen = {item["entity_id"]: item["entity_revision_id"] for item in finalized["manifest"]["selections"]}
    references = finalized["manifest"]["reference_snapshot"]["references"]
    frozen = next(item for item in references if item["id"] == original["reference_id"])
    assert frozen["source"]["document_revision_id"] == chosen[old_source["entity_id"]]
    assert frozen["source"]["document_revision_id"] != old_source["entity_revision_id"]
    assert frozen["content_status"] == "unchanged"
    assert reference_query(workspace, old_source, release=saved["id"], direction="outgoing") == original_frozen


def test_unbind_uses_only_the_original_reference_target(workspace):
    service, actor, pid, _, _ = workspace
    install(
        workspace,
        {
            "source.md": "# Source\n\nSee [the original](original.md#Original).",
            "original.md": "# Original\n\nOriginal text.",
            "alternate.md": "# Override\n\nOverride text.",
        },
    )
    active = documents(workspace)
    source = active["Source"]
    item = reference_query(workspace, source)["items"][0]
    assert item["target_section_title"] == "Original"
    tools = ProjectTools(service)
    override = active["Override"]["entity_revision_id"]
    explicitly_bound = tools.save_document(
        actor,
        pid,
        write_doc(
            workspace,
            source,
            reference_patches=[
                {
                    "op": "bind",
                    "reference_id": item["reference_id"],
                    "expected_source_declaration_sha256": item["source_declaration_sha256"],
                    "target": {"document_revision_id": override},
                }
            ],
        ),
        "explicit-override",
    )
    explicit_source = documents(workspace)["Source"]
    bound = reference_query(workspace, explicit_source)["items"][0]
    assert bound["target_document_revision_id"] == override and bound["binding_origin"] == "explicit"
    unbound = tools.save_document(
        actor,
        pid,
        write_doc(
            workspace,
            explicit_source,
            reference_patches=[
                {
                    "op": "unbind",
                    "reference_id": item["reference_id"],
                    "expected_source_declaration_sha256": bound["source_declaration_sha256"],
                }
            ],
        ),
        "remove-override",
    )
    current_source = documents(workspace)["Source"]
    assert unbound["entity_revision_id"] == current_source["entity_revision_id"]
    current = reference_query(workspace, current_source)["items"][0]
    assert current["reference_id"] == item["reference_id"]
    assert current["raw_href"] == item["raw_href"]
    assert current["target_section_revision_id"] == item["target_section_revision_id"]
    assert current["binding_origin"] == "inferred"
    with service.db() as s:
        historical = s.get(Revision, explicitly_bound["entity_revision_id"])
        assert historical.metadata_json["reference_sidecar"]["declarations"][0]["binding_origin"] == "explicit"


def test_exact_selected_revision_fragments_become_stable_chapter_bindings(workspace):
    service, actor, pid, _, _ = workspace
    install(workspace, {"source.md": "# Source", "rules.md": "# Rules\n\n## Rule\n\nOriginal text."})
    active = documents(workspace)
    target = active["Rules"]
    detail = service.get_document(actor, target["entity_id"], target["entity_revision_id"])
    chapter = detail["sections"][1]
    chapter_revision = chapter["revision_id"]
    markdown = (
        f"# Source\n\nSee [exact](rules.md#{chapter_revision}) or [prefixed](rules.md#section-{chapter_revision})."
    )
    tools = ProjectTools(service)
    tools.save_document(actor, pid, write_doc(workspace, active["Source"], markdown), "exact-anchor-links")
    source = documents(workspace)["Source"]
    result = reference_query(workspace, source)["items"]
    assert len(result) == 2
    assert all(edge["target_section_revision_id"] == chapter_revision for edge in result)

    update = "# Rules\n\n## Renamed\n\nOriginal text."
    tools.save_document(actor, pid, write_doc(workspace, target, update), "rename-exact-anchor")
    renamed = reference_query(workspace, source)["items"]
    assert [edge["reference_id"] for edge in renamed] == [edge["reference_id"] for edge in result]
    assert all(edge["target_section_title"] == "Renamed" for edge in renamed)
    assert all(edge["target_section_revision_id"] != chapter_revision for edge in renamed)


def edit_source(workspace, document, key, markdown=None, **options):
    service, actor, pid, _, _ = workspace
    return ProjectTools(service).save_document(actor, pid, write_doc(workspace, document, markdown, **options), key)


def patch_for(row, op, **extra):
    return dict(
        op=op, reference_id=row["reference_id"], expected_source_declaration_sha256=row["declaration_sha256"], **extra
    )


@pytest.mark.parametrize("href", ["source.md", "#Details"], ids=["document", "section"])
@pytest.mark.parametrize("operation", ["acknowledge_content", "bind"])
def test_reference_patch_during_self_target_edit_preserves_snapshot(workspace, href, operation):
    service, actor, pid, aid, manager = workspace
    markdown = f"# Source\n\n[details]({href})\n\n## Details\n\nOld text.\n"
    install(workspace, {"source.md": markdown})
    source = documents(workspace)["Source"]
    snapshot = manager.checkpoint(actor, pid, aid, "Before edit", "reference-before-edit")
    frozen = reference_query(workspace, source, release=snapshot["id"], direction="outgoing")
    before = reference_query(workspace, source, direction="outgoing")["items"][0]
    assert before["resolution_status"] == "resolved" and before["content_status"] == "unchanged"
    target = {
        "document_revision_id": before["target_document_revision_id"],
        "section_revision_id": before["target_section_revision_id"],
    }
    assert bool(target["section_revision_id"]) == (href == "#Details")
    patch = patch_for(
        before,
        operation,
        expect_target=dict(target, content_sha256=before["target_content_sha256"]),
        **({"target": target} if operation == "bind" else {}),
    )
    edited = markdown.replace("Old text.", "New text.")
    result = edit_source(workspace, source, "edit-and-patch", edited, reference_patches=[patch])
    current = documents(workspace)["Source"]
    after = reference_query(workspace, current, direction="outgoing")["items"][0]
    assert current["entity_id"] == source["entity_id"]
    assert after["reference_id"] == before["reference_id"]
    assert after["target_document_revision_id"] == result["entity_revision_id"]
    assert after["target_section_stable_key"] == before["target_section_stable_key"]
    assert after["target_content_sha256"] != before["target_content_sha256"]
    assert after["resolution_status"] == "resolved"
    if operation == "acknowledge_content":
        assert after["basis_target_content_sha256"] == after["target_content_sha256"]
        assert after["content_status"] == "unchanged"
    else:
        assert after["binding_origin"] == "explicit"
        assert after["basis_target_content_sha256"] == before["target_content_sha256"]
        assert after["content_status"] == "changed"
    assert service.get_document(actor, source["entity_id"], source["entity_revision_id"])["markdown"] == markdown
    assert service.get_document(actor, current["entity_id"], current["entity_revision_id"])["markdown"] == edited
    assert reference_query(workspace, source, release=snapshot["id"], direction="outgoing") == frozen


@pytest.mark.parametrize("separator", [" ", "\n\n"])
def test_duplicate_append_and_truncate_preserve_only_the_surviving_occurrences(workspace, separator):
    link = "[rule](rules.md)"
    body = f"# Source\n\n{link}{separator}{link}"
    install(workspace, {"source.md": body, "rules.md": "# Rules", "other.md": "# Other"})
    active = documents(workspace)
    source = active["Source"]

    def ordered():
        items = reference_query(workspace, documents(workspace)["Source"], direction="outgoing", include_excluded=True)[
            "items"
        ]
        return sorted(items, key=lambda row: row["source_range"]["start_offset"])

    first, second = ordered()
    edit_source(
        workspace,
        source,
        "review",
        reference_patches=[
            patch_for(first, "bind", target={"document_revision_id": active["Other"]["entity_revision_id"]}),
            patch_for(second, "exclude"),
        ],
    )
    for body_after, size in [(body + separator + link, 3), (body, 2)]:
        edit_source(workspace, documents(workspace)["Source"], "resize-" + str(size), body_after)
        rows = ordered()
        assert len({row["reference_id"] for row in rows}) == len({row["occurrence_key"] for row in rows}) == size
        assert [(row["reference_id"], row["occurrence_key"]) for row in rows[:2]] == [
            (row["reference_id"], row["occurrence_key"]) for row in (first, second)
        ]
        assert rows[0]["target_document_title"] == "Other" and rows[0]["binding_origin"] == "explicit"
        assert rows[1]["excluded"]
        if size == 3:
            assert rows[2]["target_document_title"] == "Rules" and not rows[2]["excluded"]


def test_inferred_unbind_retains_basis_and_target_after_rename(workspace):
    install(
        workspace, {"source.md": "# Source\n\n[rule](rules.md#Detail)", "rules.md": "# Rules\n\n## Detail\n\nOld body."}
    )
    source, target = (documents(workspace)[name] for name in ("Source", "Rules"))
    before = reference_query(workspace, source)["items"][0]
    edit_source(workspace, target, "rename", "# Rules\n\n## Replacement\n\nOld body.")
    renamed = reference_query(workspace, source)["items"][0]
    assert renamed["content_status"] == "changed"
    edit_source(workspace, source, "already-inferred", reference_patches=[patch_for(renamed, "unbind")])
    current = reference_query(workspace, documents(workspace)["Source"])["items"][0]
    assert current["binding_origin"] == "inferred" and current["resolution_status"] == "resolved"
    assert current["target_section_revision_id"] == renamed["target_section_revision_id"]
    assert current["reference_id"] == before["reference_id"]
    assert current["basis_target_content_sha256"] == before["basis_target_content_sha256"]
    assert current["content_status"] == "changed"


@pytest.mark.parametrize("op", ["exclude", "restore", "unbind"])
def test_optional_target_precondition_rejects_whole_source_edit(workspace, op):
    service, actor, _, aid, _ = workspace
    markdown = "# Source\n\n[one](rules.md#Rule) and [two](rules.md#Rule)"
    install(workspace, {"source.md": markdown, "rules.md": "# Rules\n\n## Rule\n\nOriginal body."})
    active = documents(workspace)
    source = active["Source"]
    one, two = reference_query(workspace, source)["items"]
    stale = {
        "document_revision_id": two["target_document_revision_id"],
        "section_revision_id": two["target_section_revision_id"],
    }
    edit_source(workspace, active["Rules"], "retitle", "# Rules\n\n## Updated\n\nOriginal body.")
    current = reference_query(workspace, source)["items"]
    with service.db() as s:
        version = s.get(Analysis, aid).selection_version
    with pytest.raises(DomainError) as conflict:
        edit_source(
            workspace,
            source,
            "guarded-" + op,
            markdown + "\n\nNew content.",
            reference_patches=[patch_for(one, "exclude"), patch_for(two, op, expect_target=stale)],
        )
    assert conflict.value.status == 412 and conflict.value.code == "VKS_VERSION_CONFLICT"
    assert documents(workspace)["Source"]["entity_revision_id"] == source["entity_revision_id"]
    assert reference_query(workspace, source, include_excluded=True)["items"] == current
    with service.db() as s:
        assert s.get(Analysis, aid).selection_version == version
    assert service.get_document(actor, source["entity_id"], source["entity_revision_id"])["markdown"] == markdown


def test_native_anchor_and_individual_roles_survive_body_edit_and_identity_map(workspace):
    service, actor, _, _, _ = workspace
    install(
        workspace,
        {
            "docs.html": (
                '<h1>Guide</h1><h2 id="native-id">Chapter</h2>'
                '<pre><code><a href="#native-id">skipped</a></code></pre>'
                '<nav><a href="#native-id">same</a></nav>'
                '<p>See <a href="#native-id">same</a>.</p>'
            ),
        },
    )

    def outgoing():
        source = documents(workspace)["Guide"]
        return sorted(
            reference_query(workspace, source, direction="outgoing")["items"],
            key=lambda item: item["source_range"]["start_offset"],
        )

    def content(doc):
        return service.get_document(actor, doc["entity_id"], doc["entity_revision_id"])

    before = outgoing()
    assert [(r["role"], r["origin"]) for r in before] == [("navigation", "html"), ("content", "html")]
    source = documents(workspace)["Guide"]
    detail = content(source)
    chapter = detail["sections"][1]
    edit_source(
        workspace,
        source,
        "map",
        detail["markdown"],
        section_identity_map=[
            {
                "new_heading_ordinal": 1,
                "section_key": chapter["stable_key"],
                "expected_section_revision_id": chapter["revision_id"],
                "new_section_content_sha256": digest(parse_sections(detail["markdown"], "Guide")[1]["content"]),
            }
        ],
    )
    markdown = detail["markdown"] + "\n\nSee [again](#native-id)."
    edit_source(workspace, documents(workspace)["Guide"], "append-native", markdown)
    rows = outgoing()
    assert [r["reference_id"] for r in rows[:2]] == [r["reference_id"] for r in before]
    assert [(r["role"], r["origin"]) for r in rows] == [
        ("navigation", "html"),
        ("content", "html"),
        ("content", "markdown"),
    ]
    assert all(r["target_section_stable_key"] == chapter["stable_key"] for r in rows)
    # A subsequent edit has no original HTML artifact at its current revision.
    edit_source(workspace, documents(workspace)["Guide"], "remove-chapter", "# Guide\n\n[removed](#native-id)")
    assert outgoing()[0]["resolution_status"] == "missing_section"


def test_comparison_recovers_frozen_basis_after_live_map_loss_and_respects_current_access(workspace):
    from vks_api.document_reference_comparison import compare
    from vks_api.materials import MaterialTrash

    service, actor, pid, aid, manager = workspace
    install(workspace, {"source.md": "# Source\n\n[rule](rules.md#Detail)", "rules.md": "# Rules\n\n## Detail\n\nOld."})
    source, target = (documents(workspace)[name] for name in ("Source", "Rules"))
    old = manager.checkpoint(actor, pid, aid, "Old content", "history-before")
    [original] = reference_query(workspace, source)["items"]
    edit_source(workspace, target, "change-rule", "# Rules\n\n## Detail\n\nUpdated.")
    now = manager.checkpoint(actor, pid, aid, "Changed content", "history-now")
    token = service.create_token(actor, pid, {"name": "reader", "scopes": ["knowledge:read"]})["token"]
    viewer = service.authenticate(token)
    form = {
        "release_id": now["id"],
        "document_id": source["entity_id"],
        "revision_id": source["entity_revision_id"],
        "reference_id": original["reference_id"],
    }
    with service.db() as s:
        s.execute(delete(Selection).where(Selection.analysis_set_id == old["analysis_set_id"]))
        # Old revisions can predate the indexed semantic digest.
        s.get(Revision, original["target_section_revision_id"]).semantic_content_sha256 = ""
    result = compare(service, viewer, pid, form)
    assert result["before"]["revision_id"] == original["target_section_revision_id"]
    assert "Updated." in result["after"]["content"]
    with service.db() as s:
        s.add(MaterialTrash(project_id=pid, kind="version", target_id=old["id"], deleted_by=actor.id))
    assert compare(service, viewer, pid, form)["before"] is None
    with service.db() as s:
        s.delete(s.get(MaterialTrash, (pid, "version", old["id"])))
        current = s.get(Revision, result["after"]["revision_id"])
        s.get(Artifact, current.artifact_id).sensitivity = "confidential"
    with pytest.raises(DomainError) as denied:
        compare(service, viewer, pid, form)
    assert denied.value.code == "VKS_TARGET_UNAVAILABLE"


def test_native_html_href_spelling_resolves_and_round_trips_without_rewriting_markdown(workspace):
    from packages.analyzers.vks_ingest import parse_bundle

    service, actor, pid, aid, manager = workspace
    html = (
        '<h1>Guide</h1>🪶\r\n<nav><a title="href=fake.md" HREF="A&amp;B.md">same</a></nav>'
        "<p><a href='A&#38;B.md'>same</a></p>"
        '<p><a href="C&amp;amp;D.md">double</a></p>'
        '<p><a href="A&amp;B.md?a=1&copy=2&a=3">query</a></p>'
    )
    install(workspace, {"guide.html": html, "A&B.md": "# First", "C&amp;D.md": "# Double"})
    guide = documents(workspace)["Guide"]
    markdown = service.get_document(actor, guide["entity_id"], guide["entity_revision_id"])["markdown"]
    assert markdown.count("[same](A&B.md") == 2 and "[double](C&amp;D.md)" in markdown
    assert "[query](A&B.md?a=1©=2&a=3)" in markdown
    expected = ["A&amp;B.md", "A&#38;B.md", "C&amp;amp;D.md", "A&amp;B.md?a=1&copy=2&a=3"]
    with service.db() as s:
        native = s.get(Revision, guide["entity_revision_id"]).metadata_json["reference_native_source"]
        assert [html[start:end] for start, end in (link["original_href_range"] for link in native["links"])] == expected

    before = reference_query(workspace, guide)["items"]
    assert [r["raw_href"] for r in before] == expected
    assert [r["role"] for r in before] == ["navigation", "content", "content", "content"]
    assert [r["target_document_title"] for r in before] == ["First", "First", "Double", "First"]
    assert before[-1]["href"] == "A&B.md?a=1&copy=2&a=3"

    edit_source(workspace, guide, "append", markdown + "\n\nAdditional notes.")
    rows = reference_query(workspace, documents(workspace)["Guide"])["items"]
    assert [(r["raw_href"], r["reference_id"]) for r in rows] == [(r["raw_href"], r["reference_id"]) for r in before]
    release = manager.checkpoint(actor, pid, aid, "Native links", "native-links")
    job = service.export(actor, pid, {"release_id": release["id"], "format": "vksbundle"}, "export-native")
    service.process_job(job["id"])
    raw, _ = service.download_export(actor, pid, job["id"])
    parsed = parse_bundle(raw, "docrefs")
    document = next(r for r in parsed.entities if r["type"] == "document" and r["display_name"] == "Guide")
    assert [r["raw_href"] for r in document["metadata"]["reference_sidecar"]["declarations"]] == expected


def test_rendered_gfm_footnote_links_have_exact_source_offsets():
    source = "文中脚注[^n]。\n\n[^n]: [完整脚注文档](doc.md)\n\n[^unused]: [隐藏](unused.md)"
    [row], _ = extract(source, "guide.md")
    span = row["source_range"]
    assert source[span["start_offset"]:span["end_offset"]] == "[完整脚注文档](doc.md)"
    assert (row["href"], row["link_text"], row["line"]) == ("doc.md", "完整脚注文档", 3)


def test_html_link_crosses_markdown_blocks_with_attribute_context_decoding():
    markdown = '<div>\n<a href="doc.md?a=1&copy=2&a=3">\n\nOne\n\nTwo\n\n</a>\n</div>'
    [row], _ = extract(markdown, "index.md")
    start, end = row["source_range"]["start_offset"], row["source_range"]["end_offset"]
    assert markdown[start:end] == markdown[6 : markdown.index("</a>") + 4]
    assert row["href"] == row["raw_href"] == "doc.md?a=1&copy=2&a=3"
    assert row["link_text"].split() == ["One", "Two"]


def test_markdown_html_id_is_reread_on_each_document_save(workspace):
    original = '# Guide\n\n## Section\n\nParagraph.\n\n<div id="spot"></div>'
    install(workspace, {"guide.md": original})
    edit_source(workspace, documents(workspace)["Guide"], "add-link", original + "\n\n[added](#spot)")
    [added] = reference_query(workspace, documents(workspace)["Guide"])["items"]
    assert added["resolution_status"] == "resolved" and added["target_section_title"] == "Section"

    edit_source(
        workspace,
        documents(workspace)["Guide"],
        "remove-id",
        '# Guide\n\n## Section\n\nParagraph.\n\n[new occurrence](#spot)',
    )
    [later] = reference_query(workspace, documents(workspace)["Guide"])["items"]
    assert later["resolution_status"] == "missing_section"


def test_markdown_toc_recomputes_role_when_link_moves_out(workspace):
    body = "# Source\n\n<!-- vks:toc:start -->\n\n[item](rule.md)\n\n<!-- vks:toc:end -->"
    install(workspace, {"source.md": body, "rule.md": "# Rule"})
    source = documents(workspace)["Source"]
    [before] = reference_query(workspace, source)["items"]
    assert before["role"] == "navigation"
    edit_source(
        workspace, source, "move", "# Source\n\n<!-- vks:toc:start -->\n\n<!-- vks:toc:end -->\n\n[item](rule.md)"
    )
    [after] = reference_query(workspace, documents(workspace)["Source"])["items"]
    assert after["reference_id"] == before["reference_id"] and after["role"] == "content"


def test_sidecar_only_reference_tracks_its_exact_section_on_edit_and_reimport(workspace):
    import json

    from packages.analyzers.vks_ingest import canonical_json, parse_bundle
    from tests.ingest.test_bundles import pack, simple_bundle, synchronize
    from tests.prototype.test_v3_workflow import _upload

    service, actor, pid, _, _ = workspace
    path = "docs/readme.md"
    original = "# Guide\n\n## Owner\n\nOriginal text.\n\n## Other\n\nOther text."

    def upload(body, baseline, *, declare=False):
        files = simple_bundle(body.encode())
        manifest = json.loads(files["manifest.json"])
        manifest.update(project_key="docrefs", baseline_key=baseline)
        files["manifest.json"] = canonical_json(manifest)
        if declare:
            parsed = parse_bundle(pack(files), "docrefs")
            document = next(item["stable_key"] for item in parsed.entities if item["type"] == "document")
            owner = next(item["stable_key"] for item in parsed.entities if item["display_name"] == "Owner")
            row = {
                "id": "ref-sidecar",
                "occurrence_key": "occ-sidecar",
                "source_section_key": owner,
                "href": "manual.md",
                "raw_href": "manual.md",
                "link_text": "Manual attachment",
                "source_range": None,
                "definition_range": None,
                "role": "content",
                "origin": "explicit_binding",
                "anchor_text": digest("manual"),
                "binding": {"document_key": document, "section_key": None},
                "binding_origin": "explicit",
                "basis_target_content_sha256": digest(body),
                "excluded": True,
            }
            data = canonical_json(
                {
                    "schemaVersion": "1.0",
                    "projectKey": "docrefs",
                    "baselineKey": baseline,
                    "documents": [
                        {
                            "documentKey": document,
                            "artifactPath": path,
                            "sidecar": {
                                "version": 1,
                                "artifact_sha256": digest(body),
                                "markdown_sha256": digest(body),
                                "declarations": [row],
                            },
                        }
                    ],
                }
            )
            ref_path = "docs/references.json"
            files[ref_path] = data
            manifest["documentReferencesManifest"] = {"path": ref_path, "sha256": digest(data)}
            manifest["artifacts"].append(
                dict(manifest["artifacts"][0], path=ref_path, kind="fixture", media_type="application/json")
            )
            files["manifest.json"] = canonical_json(manifest)
            synchronize(files)
        artifact = _upload(service, actor, pid, pack(files), "manual.vksbundle.zip")
        job = service.import_bundle(actor, pid, {"kind": "bundle", "artifact_ids": [artifact]}, baseline)
        service.process_job(job["id"])
        result = service.get_job(actor, job["id"])
        assert result["state"] == "succeeded", result.get("error")
        return result["result"]["analysis_set_id"]

    def read(aid):
        return reference_query(
            workspace, documents(workspace, aid)["Guide"], aid=aid, direction="outgoing", include_excluded=True
        )["items"]

    aid = upload(original, "with-sidecar", declare=True)
    [before] = read(aid)
    updated = original.replace("Other text.", "Updated elsewhere.")
    edit_source(workspace, documents(workspace, aid)["Guide"], "unrelated", updated, aid=aid)
    [edited] = read(aid)
    new_aid = upload(updated + "\n\nExtra text.", "new-import")
    [imported] = read(new_aid)
    for row in (before, edited, imported):
        assert row["reference_id"] == "ref-sidecar" and row["source_range"] is None
        assert row["source_section_stable_key"] == before["source_section_stable_key"] and row["excluded"]
        assert row["target_document_title"] == "Guide" and row["binding_origin"] == "explicit"
    # Unbinding a declaration that has no authored occurrence removes its
    # identity from the draft. The prior immutable selection remains readable.
    guide = documents(workspace, aid)["Guide"]
    manager = workspace[-1]
    previous = manager.checkpoint(actor, pid, aid, "Manually bound", "manual-before")
    edit_source(workspace, guide, "remove-binding", aid=aid, reference_patches=[patch_for(edited, "unbind")])
    assert read(aid) == []
    frozen = reference_query(workspace, guide, release=previous["id"], direction="outgoing", include_excluded=True)
    assert frozen["items"][0]["reference_id"] == "ref-sidecar"
    saved = manager.checkpoint(actor, pid, aid, "Removed binding", "manual-after")
    job = service.export(actor, pid, {"release_id": saved["id"], "format": "vksbundle"}, "export-unbound")
    service.process_job(job["id"])
    raw, _ = service.download_export(actor, pid, job["id"])
    parsed = parse_bundle(raw, "docrefs")
    assert all(
        not row["metadata"].get("reference_sidecar", {}).get("declarations")
        for row in parsed.entities if row["type"] == "document"
    )
    edit_source(
        workspace,
        documents(workspace, new_aid)["Guide"],
        "remove-owner",
        "# Guide\n\n## Other\n\nOther text.",
        aid=new_aid,
    )
    assert read(new_aid) == []


def test_indistinguishable_interior_insert_never_moves_exclusion(workspace):
    link = "[same](rules.md)"
    body = f"# Source\n\nStart.\n\n{link}\n\n{link}\n\nEnd."
    install(workspace, {"source.md": body, "rules.md": "# Rules"})
    source = documents(workspace)["Source"]
    old = reference_query(workspace, source)["items"]
    edit_source(workspace, source, "exclude", reference_patches=[patch_for(old[0], "exclude")])
    edit_source(workspace, documents(workspace)["Source"], "insert", body.replace("End.", link + "\n\nEnd."))
    new = reference_query(workspace, documents(workspace)["Source"], include_excluded=True)["items"]
    assert len(new) == 3 and not any(row["excluded"] for row in new)
    assert {row["reference_id"] for row in new}.isdisjoint(row["reference_id"] for row in old)


def test_math_and_currency_have_reader_boundaries_and_exact_unicode_ranges():
    href = "vks:document/规则%F0%9F%AA%B6#甲&amp;乙"
    source = "\r\n\r\n".join([
        r"公式 $\text{[inline](rules.md)}$。",
        "$$$meta\r\n[block](hidden.md)\r\n\r\n<a href='hidden.md'>block</a>\r\n$$$$",
        r"公式 $$[double](hidden.md)$$ 及 $$$[triple](hidden.md)$$$。",
        r"金额 \$5 和 \$10，[price](price.md)。",
        "$5 与 [ordinary](money.md)",
        "$5 到 $10 [after](rules.md)",
        ("表格\r\n\r\n| 费用 | 参考 |\r\n|---|---|\r\n| $5 [first](a.md) | $10 [second](b.md) |"
        "\r\n| $[math](hidden.md)$ | \\| [second](b.md) |"),
        f"🪶 <{href}> 与 <{href}>",
        "> $$\r\n> [quoted](hidden.md)\r\n\r\n[outside](doc.md)",
        "$$unclosed\r\n[hidden](hidden.md)",
    ])
    links, _ = extract(source, "guide.md")
    expected = [
        "[price](price.md)", "[ordinary](money.md)", "[after](rules.md)",
        "[first](a.md)", "[second](b.md)", "[second](b.md)", f"<{href}>", f"<{href}>", "[outside](doc.md)",
    ]
    spans = [link["source_range"] for link in links]
    assert [source[pos["start_offset"]:pos["end_offset"]] for pos in spans] == expected
    assert len({pos["start_offset"] for pos in spans}) == len(expected)
    assert [(row["href"], row["raw_href"], row["link_text"]) for row in links if row["href"] == href] == [
        (href, href, href), (href, href, href),
    ]


def test_heading_id_resolves_at_import_without_treating_literal_code_as_an_anchor(workspace):
    install(workspace, {
        "source.md": "# Source\n\n[exact](target.md#old-heading) [literal](target.md#unused-id) [duplicate](target.md#dup)",
        "target.md": (
            "# Target\n\n## Renamed<!-- heading-id: old-heading -->\n\nExact body.\n"
            "\n## Literal `<!-- heading-id: unused-id -->`\n\nLiteral code.\n"
            "\n## One <!-- heading-id: dup -->\n\n## Two <!-- heading-id: dup -->"
        ),
    })
    source = documents(workspace)["Source"]
    rows = reference_query(workspace, source, direction="outgoing")["items"]
    assert rows[0]["target_section_title"].startswith("Renamed")
    assert [row["resolution_status"] for row in rows] == ["resolved", "missing_section", "ambiguous"]


def test_numbered_reference_totals_follow_filters_and_clamp_after_results_shrink(workspace):
    service, actor, pid, aid, _ = workspace
    install(workspace, {"source.md": "# Source\n\n" + "\n\n".join(
        f"[Rule {i}](missing-{i}.md)" for i in range(23)
    ) + "\n\n[Local](#Source)"})
    source = documents(workspace)["Source"]
    first = reference_query(workspace, source, direction="outgoing", page=1, limit=10)
    assert first["pagination"] == {"page": 1, "page_size": 10, "total_count": 24, "total_pages": 3}
    assert first["next_cursor"] is None and not first["truncated"]
    check = DocumentReferenceService(service).check(actor, pid, {
        "analysis_set_id": aid, "page": 3, "limit": 10, "resolution_status": ["missing_document"],
    })
    assert check["pagination"] == {"page": 3, "page_size": 10, "total_count": 23, "total_pages": 3}
    assert [item["link_text"] for item in check["items"]] == ["Rule 20", "Rule 21", "Rule 22"]
    last = reference_query(workspace, source, direction="outgoing", page=99, limit=10)
    assert last["pagination"]["page"] == 3
    assert last["items"][-1]["link_text"] == "Local"


def test_legacy_handbook_paths_do_not_cross_unrelated_or_duplicate_materials():
    from types import SimpleNamespace

    from vks_api.document_references import Resolver

    def doc(key, namespace, path):
        return SimpleNamespace(
            entity=SimpleNamespace(stable_key=key), revision=SimpleNamespace(name=key),
            namespace=namespace, path=path,
        )

    source = doc("source", "charge-offline-handbook", "handbook/cases/source.md")
    path = "handbook/rules/target.md"
    target = doc("target", "material.b55c6368-3320-4569-82e0-59ff17a64bee", path)
    other = doc("other", "unrelated-source", path)
    declaration = {"href": "../rules/target.md", "binding": None}
    assert Resolver([source, target]).resolve(source, declaration)[:3] == ("resolved", "document", target)
    assert Resolver([source, other]).resolve(source, declaration)[0] == "missing_document"
    assert Resolver([source, target, other]).resolve(source, declaration)[0] == "missing_document"


def test_rebuild_result_counts_only_references_repaired_by_this_run(workspace, monkeypatch):
    from vks_api import document_references as core

    service, actor, pid, aid, _ = workspace
    original_aliases = core.heading_aliases

    def old_aliases(name):
        _, aliases = original_aliases(name)
        return set(), aliases

    with monkeypatch.context() as legacy:
        legacy.setattr(core, "heading_aliases", old_aliases)
        install(workspace, {
            "source.md": "# Source\n\n[old chapter](target.md#old-id) [absent](absent.md) [external file](../src/external.md)",
            "target.md": "# Target\n\n## Updated title <!-- heading-id: old-id -->\n\nExact body.",
        })

    references = DocumentReferenceService(service)
    monkeypatch.setattr(core, "REBUILD_INLINE_LIMIT", 1)
    pending = references.rebuild(actor, pid, aid)
    service.process_job(pending["job_id"])
    reply = service.get_job(actor, pending["job_id"])
    assert reply["state"] == "succeeded"
    repair = reply["result"]["repair"]
    assert repair["repaired_count"] == 1
    assert repair["remaining"] == {"missing_document": 1, "unsupported": 1}
    assert (repair["checked_count"], repair["resolved_count"], repair["excluded_count"]) == (3, 1, 0)
    assert sorted(item["status"] for item in repair["items"]) == ["missing_document", "resolved", "unsupported"]
    assert reply["outcome_counts"] == {"repaired": 1, "remaining": 2, "checked": 3, "resolved": 1, "excluded": 0}

    monkeypatch.setattr(core, "REBUILD_INLINE_LIMIT", 2_000)
    repeated = references.rebuild(actor, pid, aid)["repair"]
    assert repeated["repaired_count"] == 0
    assert repeated["remaining"] == repair["remaining"]
    assert all(item["status"] != "resolved" for item in repeated["items"])
