"""Exercise reverse evidence, provider access, and pinned sources in an exported file."""

import json
from copy import deepcopy
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from playwright.sync_api import expect, sync_playwright
from vks_api.readonly_export import html_library, projection
from vks_connect import reference_traversal
from vks_connect.library import LibraryStore
from vks_connect.library_mcp import ANALYZE, EVIDENCE, SEARCH, create_library_server, open_library_section
from vks_connect.library_workbench import canonical, digest

from tests.documents.test_reference_core import install
from tests.interactive.test_materials import materials  # noqa: F401
from tests.mcp.test_chatgpt_plan import completed
from tests.mcp.test_offline_references import indexed_library  # noqa: F401
from tests.ui.test_frontend_browser import chromium_path
from tests.ui.test_knowledge_workbench_offline import offline_workbench  # noqa: F401


@pytest.fixture
def directional_export(indexed_library, tmp_path, request):  # noqa: F811
    docs = indexed_library["documents"]
    refs = indexed_library["document_references"]["references"]
    root, target, denied, downstream = (docs[i] for i in (0, 9, 11, 20))
    variant = getattr(request, "param", None)
    if variant == "direct_citing":
        root["sections"][0]["title"] = "settlementanchor 核销交接"
    prefix = "# 核销交接\n\n" + "无关内容。" * 210 + "\n\n🧾 仅在原款核销后执行。"
    root["markdown"] = prefix + root["markdown"][root["markdown"].index("[修正后"):]
    if variant in ("long_citation", "oversize_citation"):
        repetitions = 28 if variant == "long_citation" else 75
        root["markdown"] = root["markdown"].replace("修正后的引用", "修正后的引用" + "请复核计费凭证。" * repetitions)
        target["sections"][0]["title"] = "settlementanchor 准入规则"
        for doc in docs:
            if doc not in (root, target, denied):
                doc["markdown"] = doc["sections"][0]["content"] = "settlementanchor " + "本期应收按规则核定。" * 70
    root["sections"][0]["content"] = root["markdown"]
    target["markdown"] = target["sections"][0]["content"] = "settlementanchor 冻结的归档准入规则。"
    denied["markdown"] = denied["sections"][0]["content"] = "无发送许可的独立附录。"
    assert root["markdown"].index("[修正后") == len(prefix)
    changed = {doc["id"]: digest(doc["markdown"]) for doc in docs}
    for ref in refs:
        edge_source, edge_target = ref["source"], ref["target"]
        if edge_source["document_revision_id"] in changed:
            edge_source["content_sha256"] = changed[edge_source["document_revision_id"]]
        if edge_target["document_revision_id"] in changed:
            edge_target["content_sha256"] = changed[edge_target["document_revision_id"]]
            if ref["content_status"] == "unchanged":
                ref["basis_target_content_sha256"] = edge_target["content_sha256"]
    refs[0]["source_range"].update(
        start_offset=len(prefix), end_offset=len(root["markdown"].rstrip()),
    )

    def endpoint(doc):
        row = doc["sections"][0]
        return {
            "document_revision_id": doc["id"], "section_revision_id": row["id"],
            "document_stable_key": doc["path"], "section_stable_key": row["id"],
            "content_sha256": digest(row["content"]),
        }

    for index, (source, destination) in enumerate(((denied, target), (downstream, denied)), start=30):
        edge = {
            **deepcopy(refs[0]), "id": f"ref-{index}", "occurrence_key": f"occ-{index}",
            "source": endpoint(source), "target": endpoint(destination), "source_range": None,
            "content_status": "unchanged", "basis_target_content_sha256": digest(destination["markdown"]),
        }
        refs.append(edge)
    if variant == "document_target":
        refs[0]["target"].update(section_revision_id=None, section_stable_key=None)
        refs[0]["target_kind"] = "document"

    properties = {"properties": []}
    scope = indexed_library["document_references"]["scope"]
    scope = {**scope, "scope_fingerprint": digest(canonical({"version": "knowledge-scope-v1", **scope}))}

    def record(item, content):
        return {
            "entity_id": "entity-" + item["id"], "key": "key-" + item["id"],
            "content_sha256": digest(content), "properties": {}, "fields": {},
        }

    indexed_library.update(
        chatgpt_plan={"section_ids": [f"section-{i}" for i in (0, 9, 20)]},
        knowledge_schema={
            "version": 1, "scope": scope,
            "schema": {"available": True, "schema_version": 1, "sha256": digest(canonical(properties)), **properties},
        },
        knowledge_properties={
            "version": 1, "scope": scope,
            "documents": {doc["id"]: record(doc, doc["markdown"]) for doc in docs},
            "sections": {
                row["id"]: record(row, row["content"]) for doc in docs for row in doc["sections"]
            },
        },
    )
    if variant == "v4.0":
        for key in ("knowledge_schema", "knowledge_properties"):
            indexed_library.pop(key)
    path = tmp_path / "离线成品 # 冻结.html"
    path.write_bytes(html_library(indexed_library))
    store = LibraryStore(tmp_path / "library.json")
    return store, store.select(path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("directional_export", "reference_target_kind"),
    [("section_target", "section"), ("document_target", "document")], indirect=["directional_export"],
)
async def test_reverse_passages_cite_the_actual_citing_chapter_and_filter_plan(directional_export, reference_target_kind):
    store, library = directional_export

    class Plan:
        passages = None

        def status(self):
            return {"profile_id": "fixture"}

        def models(self, _):
            return [{"id": "fixture-model"}]

        def generate(self, _, body):
            self.passages = json.loads(body["input"][0]["content"])["chapters"]
            return completed("交接条件见 [2]。")

    plan = Plan()
    async with create_connected_server_and_client_session(create_library_server(store, "test", plan=plan)) as client:
        async def call(tool, **options):
            response = await client.call_tool(tool, {"library_ref": library.ref, "retrieval_mode": "keyword", **options})
            assert not response.isError, response.structuredContent
            return response.structuredContent

        result = await call(SEARCH, query="settlementanchor", reference_direction="incoming", reference_depth=2)
        hits = result["data"]
        assert result["retrieval"]["requested_direction"] == "incoming"
        assert hits[0]["section_id"] == "section-9" and hits[0]["match"] == "keyword"
        reverse = next(hit for hit in hits if hit["section_id"] == "section-0")
        assert "仅在原款核销后执行" in reverse["excerpt"] and "修正后的引用" in reverse["excerpt"]
        assert reverse["file_url"] == library.path.as_uri() + "#section=section-0"
        [step] = reverse["traversal"]["steps"]
        assert (step["direction"], step["source_section_revision_id"], step["target_section_revision_id"]) == (
            "incoming", "section-0", "section-9" if reference_target_kind == "section" else None,
        )
        assert "reference_path" not in reverse
        assert next(hit for hit in hits if hit["section_id"] == "section-20")["traversal"]["depth"] == 2

        pack = (await call(
            EVIDENCE, operation="collect", question="settlementanchor 影响", reference_direction="both", reference_depth=2,
        ))["data"]
        evidence = next(row for row in pack["items"] if row["source"]["section_revision_id"] == "section-0")
        span = evidence["source"]["source_span"]
        assert span["start"] > 480
        assert library.sections["section-0"].content[span["start"]:span["end"]] == evidence["quote"]

        analysis = (await call(
            ANALYZE, question="settlementanchor 影响", reference_depth=2, model="fixture-model", allow_external=True,
        ))["data"]
        assert analysis["retrieval"]["requested_direction"] == "both"
        assert [(row["number"], row["chapter"]) for row in plan.passages] == [
            (1, library.sections["section-9"].title), (2, library.sections["section-0"].title),
        ]
        assert plan.passages[1]["text"] == evidence["quote"]
        assert plan.passages[1]["reference_target_kind"] == reference_target_kind
        [source] = analysis["sources"]
        assert source["section_id"] == "section-0"
        assert source["quote_range"] == evidence["quote_range"] and source["file_url"] == evidence["file_url"]


@pytest.mark.parametrize("directional_export", ["v4.0"], indirect=True)
def test_older_export_uses_frozen_revision_identity_without_fabricating_keys(directional_export):
    _, library = directional_export
    assert library.workbench.properties is None and library.workbench.capabilities()["evidence_collection"] == "ready"
    pack = library.workbench.evidence(
        operation="collect", question="settlementanchor", reference_direction="incoming", reference_depth=1,
    )
    [citation] = [row for row in pack["items"] if row["source"]["section_revision_id"] == "section-0"]
    assert citation["source_identity"] == "frozen_revision"
    source = citation["source"]
    assert not source.keys() & {"document_id", "document_key", "section_key"}
    assert source["source_scope"] == library.workbench.scope
    original = library.sections["section-0"].content
    assert source["content_sha256"] == digest(original)
    span = source["source_span"]
    assert original[span["start"]:span["end"]] == citation["quote"]
    assert citation["file_url"] == library.path.as_uri() + "#section=section-0"


@pytest.mark.parametrize("directional_export", ["long_citation", "oversize_citation"], indirect=True)
def test_reverse_evidence_keeps_ranked_hits_and_the_whole_citation(directional_export):
    _, library = directional_export
    direct = library.search("settlementanchor", 20)
    rows, _ = library.workbench.expand(direct, 20, 6, 2, reference_direction="both")
    assert [row["section_id"] for row in rows[:15]] == [row["section_id"] for row in direct[:15]]
    position = library.references.by_id["ref-00"]["source_range"]
    content = library.sections["section-0"].content
    citation = content[position["start_offset"]:position["end_offset"]]
    pack = library.workbench.evidence(
        operation="collect", question="settlementanchor", reference_direction="incoming", reference_depth=1,
    )
    items = list(library.workbench.packs[pack["pack_id"]]["items"])
    quotes = [row for row in items if row["source"]["section_revision_id"] == "section-0"]
    if len(citation) > 480:
        assert not quotes
        assert "reference_quote_budget" in pack["stop_reasons"]
        assert any(gap["kind"] == "reference_quote_budget" for gap in pack["gaps"])
        return
    [item] = quotes
    assert 250 < len(citation) < 300
    assert citation in item["quote"]
    span = item["source"]["source_span"]
    assert content[span["start"]:span["end"]] == item["quote"]


def test_reverse_quote_maps_raw_crlf_document_to_exact_exported_section(materials, tmp_path):  # noqa: F811
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    citation = "[保存条件](rule.md#Rule)"
    install((service, owner, pid, aid, manager), {
        "rule.md": "# Rule\n\nretentionanchor 冻结保存条件。",
        "host.md": "# Host\r\n\r\n导言。\r\n\r\n## 核对\r\n\r\n"
        + "其余流程。" * 250 + "\r\n\r\n🧾 到期前核对 " + citation + "。\r\n",
    })
    release = manager.checkpoint(owner, pid, aid, "冻结引用", str(uuid4()))
    with service.db() as session:
        exported, _, _ = projection(service, session, owner, pid, release["id"], {
            "allowed_source": False, "allowed_confidential": False, "allowed_trace": False,
        })
    [host] = [doc for doc in exported["documents"] if doc["title"] == "Host"]
    assert "\r\n" in host["markdown"] and "\r\n" not in host["sections"][1]["content"]
    path = tmp_path / "crlf.html"
    path.write_bytes(html_library(exported))
    library = LibraryStore(tmp_path / "crlf.json").select(path)
    assert library.references.state == "ready"

    pack = library.workbench.evidence(
        operation="collect", question="retentionanchor", reference_direction="incoming", reference_depth=1,
    )
    [item] = [row for row in pack["items"] if row.get("reference_direction") == "incoming"]
    assert "🧾 到期前核对 " + citation in item["quote"]
    source = item["source"]
    assert source["section_revision_id"] == host["sections"][1]["id"]
    span = source["source_span"]
    assert span["start"] > 480
    original = library.sections[source["section_revision_id"]].content
    assert original[span["start"]:span["end"]] == item["quote"]


def test_bidirectional_budget_interleaves_incoming_and_outgoing(directional_export, monkeypatch):
    _, library = directional_export
    monkeypatch.setattr(reference_traversal, "MAX_OCCURRENCES", 1)
    direct = library.search("settlementanchor", 8)
    rows, summary = library.workbench.expand(direct, 8, 6, 3, reference_direction="both")
    assert [row["section_id"] for row in rows] == ["section-9", "section-0"]
    assert summary["stop_reasons"] == ["scan_budget"] and summary["truncated"]


def test_pinned_link_opens_exact_frozen_content_and_does_not_reverse_from_new_revision(offline_workbench, tmp_path):  # noqa: F811
    path, _ = offline_workbench
    library = LibraryStore(tmp_path / "library.json").select(path)
    search = library.workbench.expand
    rows, _ = search(library.search("archivekey", 8), 8, 6, 3, reference_direction="outgoing")
    [pinned] = [row for row in rows if row.get("target_scope")]
    assert "&embed=" + pinned["traversal"]["steps"][-1]["reference_id"] in pinned["file_url"]
    step = pinned["traversal"]["steps"][-1]
    links = library.references.read(section_id=step["source_section_revision_id"], direction="outgoing")["items"]
    [link] = [row for row in links if row["reference_id"] == step["reference_id"]]
    assert link["target"]["file_url"] == pinned["file_url"]
    assert link["target"]["scope_relation"] == "pinned_dependency"
    [current] = [sid for sid, row in library.sections.items() if "现行摘要" in row.content]
    current_links = library.references.read(section_id=current, direction="incoming")["items"]
    assert not any(row["reference_id"] == step["reference_id"] for row in current_links)
    rows, _ = search(library.search("现行摘要", 8), 8, 6, 1, reference_direction="incoming")
    assert not any(row.get("match") == "reference" and row["title"] == "交接" for row in rows)
    with sync_playwright() as playwright, playwright.chromium.launch(
        executable_path=chromium_path(playwright), headless=True,
    ) as browser:
        page = browser.new_page(offline=True)
        page.goto(pinned["file_url"])
        dialog = page.get_by_role("dialog", name="嵌入原文")
        expect(dialog.get_by_text("原版历史摘要。")).to_be_visible()
        expect(dialog.get_by_text("现行摘要。")).to_have_count(0)
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)


@pytest.mark.asyncio
async def test_exact_embed_open_is_independent_of_projection_page_budget(offline_workbench, tmp_path, monkeypatch):  # noqa: F811
    path, _ = offline_workbench
    library = LibraryStore(tmp_path / "library.json").select(path)
    host, item = next(
        (did, item)
        for did, projection in library.workbench.embeds.items()
        for item in projection["items"]
        if (item.get("target") or {}).get("scope_relation") == "pinned_dependency"
    )
    item["markdown"] = "可核对的固定版历史原文。" * 1900
    item["target"]["content_sha256"] = digest(item["markdown"])
    reference_id = item["reference_id"]
    page = library.workbench.read_embeds(document_revision_id=host, reference_id=reference_id)
    assert page["truncated"] and "markdown" not in page["items"][0]
    opened = []

    async def open_browser(url):
        opened.append(Path(unquote(urlsplit(url).path)) if url.startswith("file:") else Path(url))

    monkeypatch.setattr("vks_connect.library_mcp.open_browser_url", open_browser)
    await open_library_section(library, None, tmp_path, document_revision_id=host, reference_id=reference_id)
    [redirect] = opened
    assert f"#doc={host}&amp;embed={reference_id}" in redirect.read_text(encoding="utf-8")


@pytest.mark.parametrize("directional_export", ["direct_citing"], indirect=True)
def test_direct_citing_hit_keeps_rank_and_uses_verified_occurrence(directional_export, monkeypatch):
    _, library = directional_export
    options = {
        "limit": 6, "reference_depth": 1, "reference_direction": "incoming", "retrieval_mode": "keyword",
        "dependency_scope": "within_release", "eligible": library.plan_sections,
    }
    direct = library.search("settlementanchor", 6, eligible=library.plan_sections)
    passages, retrieval, _ = library.workbench.collect_passages("settlementanchor", **options)
    assert [hit["section_id"] for hit, _ in passages] == [row["section_id"] for row in direct]
    [original_hit] = [row for row in direct if row["section_id"] == "section-0"]
    [(hit, item)] = [(hit, item) for hit, item in passages if hit["section_id"] == "section-0"]
    assert "仅在原款核销后执行" not in original_hit["excerpt"]
    assert hit["match"] == original_hit["match"] == "keyword"
    assert item["retrieval_origin"] == "direct" and retrieval["reference_result_count"] == 0
    assert item["reference_direction"] == item["traversal"]["steps"][-1]["direction"] == "incoming"
    assert "仅在原款核销后执行" in item["quote"] and "修正后的引用" in item["quote"]
    span = item["source"]["source_span"]
    original = library.sections["section-0"].content
    assert span["start"] > 480 and original[span["start"]:span["end"]] == item["quote"]

    [occurrence] = [
        row for row in library.references.incoming["section", "section-9"]
        if row["source"]["section_revision_id"] == "section-0"
    ]
    monkeypatch.setitem(occurrence, "source_range", None)
    passages, _, _ = library.workbench.collect_passages("settlementanchor", **options)
    [item] = [item for hit, item in passages if hit["section_id"] == "section-0"]
    assert item["quote"] == original_hit["excerpt"] and "reference_direction" not in item
    assert item["traversal"]["steps"][-1]["direction"] == "incoming"
