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
