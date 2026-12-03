"""Cross-document traversal and exact evidence from the normal workbench routes."""

from uuid import uuid4

from vks_api.models import Artifact, Revision

from tests.documents.test_reference_core import documents, install
from tests.interactive import test_materials

materials = test_materials.materials


def test_three_hops_evidence_pagination_and_revoked_dependency(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    install(workspace, {
        "alpha.md": "# Alpha\n\nneedle-chain 请求上下文。\n\n[Next](beta.md#Beta)\n",
        "beta.md": "# Beta\n\n规则一。\n\n[Next](gamma.md#Gamma)\n",
        "gamma.md": "# Gamma\n\n规则二。\n\n[Next](omega.md)\n",
        "omega.md": "# Omega\n\n唯一文件级依据。\n\n[Cycle](alpha.md#Alpha)\n",
    })
    docs = documents(workspace)
    release = manager.checkpoint(owner, pid, aid, "Search scope", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "Evidence", "scopes": ["knowledge:read"]})["token"]
    auth = {"Authorization": f"Bearer {token}"}
    scope = {"release_id": release["id"]}
    search = f"/api/v1/projects/{pid}/search"
    pack_path = f"/api/v4/projects/{pid}/knowledge/evidence-packs"
    form = {**scope, "query": "needle-chain", "retrieval_mode": "keyword", "limit": 8}
    for depth in range(4):
        response = web.post(search, headers=auth, json={**form, "reference_depth": depth})
        assert response.is_success, response.text
        payload = response.json()
        related = [item for item in payload["data"] if item["match_kind"] == "reference"]
        assert [item["traversal"]["depth"] for item in related] == list(range(1, depth + 1))
        assert payload["retrieval"]["reached_depth"] == depth
        if depth == 3:
            assert related[-1]["entity"]["type"] == "document"
            assert related[-1]["target_section_revision_id"] is None
            assert "reference_path" not in related[-1]
            assert len(related[-1]["traversal"]["steps"]) == 3

    assert web.post(search, headers=auth, json={
        **form, "reference_depth": 2, "include_references": False,
    }).json()["error"]["code"] == "VKS_INVALID_INPUT"

    collect = web.post(pack_path, headers=auth, json={
        **scope, "question": "needle-chain", "reference_depth": 3, "page_size": 1,
    })
    assert collect.is_success, collect.text
    first = collect.json()["data"]
    assert first["assessment"] is None and first["next_cursor"]
    assert first["items"][0]["source"]["source_span"]["unit"] == "unicode_codepoint"
    current = first
    seen = set()
    while True:
        item = current["items"][0]
        assert item["item_id"] not in seen
        seen.add(item["item_id"])
        ref = item["source"]
        with service.db() as s:
            original = s.get(Revision, ref.get("section_revision_id") or ref["document_revision_id"])
            span = ref["source_span"]
            assert original.content[span["start"]:span["end"]] == item["quote"]
            assert original.semantic_content_sha256 == ref["content_sha256"]
        if not current["next_cursor"]:
            break
        more = web.get(f"{pack_path}/{first['pack_id']}", headers=auth, params={"cursor": current["next_cursor"]})
        assert more.is_success, more.text
        current = more.json()["data"]
    assert len(seen) == 4

    with service.db() as s:
        doc = s.get(Revision, docs["Gamma"]["revision_id"])
        s.get(Artifact, doc.artifact_id).sensitivity = "confidential"
    failed = web.get(f"{pack_path}/{first['pack_id']}", headers=auth)
    assert failed.status_code == 404
    assert "规则二" not in failed.text
    search_again = web.post(search, headers=auth, json={**form, "reference_depth": 3}).json()
    assert search_again["retrieval"]["reached_depth"] == 1
    assert all(hit["entity"]["name"] not in {"Gamma", "Omega"} for hit in search_again["data"])


def test_collect_evidence_rechecks_intermediate_paths_after_search(materials, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    install(workspace, {
        "alpha.md": "# Alpha\n\ncheckpoint-needle [Next](beta.md#Beta)",
        "beta.md": "# Beta\n\n[Next](omega.md#Omega)",
        "omega.md": "# Omega\n\nAccessible target beyond the intermediate step.",
    })
    docs = documents(workspace)
    release = manager.checkpoint(owner, pid, aid, "Evidence scope", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "Evidence reader", "scopes": ["knowledge:read"]})["token"]
    search = service.search

    def change_permission(*args, **kwargs):
        matches = search(*args, **kwargs)
        # Keep a direct passage and the two-hop passage, so reauthorizing only
        # the returned targets does not detect the hidden intermediate revision.
        matches = [item for item in matches if item.get("traversal", {}).get("depth") in {None, 2}]
        assert any(item.get("traversal", {}).get("depth") == 2 for item in matches)
        with service.db() as s:
            doc = s.get(Revision, docs["Beta"]["revision_id"])
            s.get(Artifact, doc.artifact_id).sensitivity = "confidential"
        return matches

    monkeypatch.setattr(service, "search", change_permission)
    response = web.post(f"/api/v4/projects/{pid}/knowledge/evidence-packs", headers={
        "Authorization": f"Bearer {token}",
    }, json={"release_id": release["id"], "question": "checkpoint-needle", "reference_depth": 2})
    assert response.status_code == 404
    assert docs["Beta"]["revision_id"] not in response.text


def test_document_only_results_seed_exact_document_targets(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    install(workspace, {
        "entry.md": "# Document seed\n\n[Follow the reference](target.md)",
        "target.md": "# Target\n\nDocument-level evidence.",
    })
    docs = documents(workspace)
    results = service.search(owner, pid, {
        "analysis_set_id": aid, "query": "Document seed", "reference_depth": 1,
        "retrieval_mode": "keyword", "limit": 8, "kinds": ["document"],
    })
    [target] = [hit for hit in results if hit["match_kind"] == "reference"]
    assert target["entity"]["entity_revision_id"] == docs["Target"]["revision_id"]
    assert target["target_section_revision_id"] is None
    assert target["traversal"]["steps"][0]["source_document_revision_id"] == docs["Document seed"]["revision_id"]


def test_bidirectional_search_and_quoted_incoming_evidence(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    citation = "[Here is the limit](seed.md#Seed)"
    install(workspace, {
        "seed.md": "# Seed\n\naxiommarker\n\n[Details](detail.md#Detail)\n\n## Sibling\n\nConcerning another rule.",
        "detail.md": "# Detail\n\nForward dependency.",
        "policy.md": "# Policy\r\n\r\n" + "留" * 1600 + "\r\n\r\n🐣 " + citation + "\r\n",
        "procedure.md": "# Procedure\n\n[Apply the policy](policy.md#Policy)",
        "whole.md": "# Whole document\n\n[See the complete policy](seed.md).",
        "sibling.md": "# Sibling reference\n\n[See another rule](seed.md#Sibling).",
        "private.md": "# Hidden incoming\n\n[Internal-only citation](seed.md#Seed).",
    })
    docs = documents(workspace)
    release = manager.checkpoint(owner, pid, aid, "Mixed direction", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "Evidence reader", "scopes": ["knowledge:read"]})["token"]
    auth = {"Authorization": f"Bearer {token}"}
    editor = service.create_token(owner, pid, {
        "name": "Draft evidence reader", "scopes": ["knowledge:read", "knowledge:edit"],
    })["token"]
    search = f"/api/v1/projects/{pid}/search"
    evidence = f"/api/v4/projects/{pid}/knowledge/evidence-packs"

    def make_confidential(name):
        with service.db() as s:
            doc = s.get(Revision, docs[name]["revision_id"])
            s.get(Artifact, doc.artifact_id).sensitivity = "confidential"

    make_confidential("Hidden incoming")
    for scope in ({"analysis_set_id": aid}, {"release_id": release["id"]}):
        for direction, names in (
            ("outgoing", {"Detail"}),
            ("incoming", {"Policy", "Procedure", "Whole document"}),
            ("both", {"Policy", "Procedure", "Detail", "Whole document"}),
        ):
            form = {
                **scope, "query": "axiommarker", "retrieval_mode": "keyword",
                "reference_direction": direction, "reference_depth": 2, "kinds": ["section"],
                "max_excerpt_chars": 120,
            }
            scope_auth = {"Authorization": f"Bearer {editor}"} if "analysis_set_id" in scope else auth
            response = web.post(search, headers=scope_auth, json=form)
            assert response.is_success, response.text
            assert "Hidden incoming" not in response.text and docs["Hidden incoming"]["revision_id"] not in response.text
            data = response.json()
            assert data["retrieval"]["requested_direction"] == direction
            [seed] = [hit for hit in data["data"] if hit["entity"]["name"] == "Seed"]
            related = {hit["entity"]["name"]: hit for hit in data["data"] if hit["match_kind"] == "reference"}
            assert related.keys() == names
            if "Policy" in related:
                policy = related["Policy"]
                [step] = policy["traversal"]["steps"]
                assert step["direction"] == "incoming"
                assert step["source_section_revision_id"] == policy["entity"]["entity_revision_id"]
                assert step["target_section_revision_id"] == seed["entity"]["entity_revision_id"]
                assert step["source_document_revision_id"] == policy["document_revision_id"]
                assert "reference_path" not in policy and citation in policy["excerpt"]
                assert policy["excerpt_start"] > 1200
                assert [item["direction"] for item in related["Procedure"]["traversal"]["steps"]] == [
                    "incoming", "incoming",
                ]
                [whole] = related["Whole document"]["traversal"]["steps"]
                assert whole["direction"] == "incoming"
                assert whole["target_document_revision_id"] == docs["Seed"]["revision_id"]
                assert whole["target_section_revision_id"] is None

    filtered = {
        "release_id": release["id"], "query": "axiommarker", "retrieval_mode": "keyword", "kinds": ["section"],
        "reference_direction": "incoming", "reference_depth": 2,
        "property_filter": {"field": "title", "op": "eq", "value": "Seed"},
    }
    within = web.post(search, headers=auth, json={**filtered, "dependency_scope": "within_view"})
    assert within.is_success, within.text
    assert all(row["entity"]["name"] == "Seed" for row in within.json()["data"])
    within_release = web.post(search, headers=auth, json={**filtered, "dependency_scope": "within_release"})
    assert within_release.is_success, within_release.text
    assert {
        row["entity"]["name"] for row in within_release.json()["data"] if row.get("outside_view")
    } == {"Policy", "Procedure", "Whole document"}

    collected = web.post(evidence, headers=auth, json={
        "release_id": release["id"], "question": "axiommarker", "reference_direction": "incoming",
        "reference_depth": 2, "max_page_chars": 120, "page_size": 3,
    })
    assert collected.is_success, collected.text
    pack = collected.json()["data"]
    rows = pack["items"]
    while pack["next_cursor"]:
        page = web.get(f"{evidence}/{pack['pack_id']}", headers=auth, params={"cursor": pack["next_cursor"]})
        assert page.is_success, page.text
        pack = page.json()["data"]
        rows.extend(pack["items"])
    [quote] = [row for row in rows if row["source"]["document_revision_id"] == docs["Policy"]["revision_id"]]
    assert citation in quote["quote"]
    assert quote["traversal"]["steps"][0]["direction"] == "incoming"
    source = quote["source"]
    with service.db() as s:
        original = s.get(Revision, source["section_revision_id"]).content
        span = source["source_span"]
        assert original[span["start"]:span["end"]] == quote["quote"]
    make_confidential("Policy")
    assert web.get(f"{evidence}/{pack['pack_id']}", headers=auth).status_code == 404
    assert web.post(search, headers=auth, json={
        "release_id": release["id"], "query": "axiommarker", "reference_direction": "reverse",
    }).status_code == 422


def test_direct_match_keeps_rank_and_quotes_its_verified_incoming_occurrence(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    citation = "[Follow the governing limit](seed.md#Seed)"
    install(workspace, {
        "seed.md": "# Seed\n\nimpactneedle establishes the limit.",
        "source.md": "# Procedure\n\nimpactneedle appears in the index.\n\n"
        + "其他流程。" * 400 + "\n\n🧾 Apply " + citation + " before closing.\n",
    })
    docs = documents(workspace)
    release = manager.checkpoint(owner, pid, aid, "Direct and incoming", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "Evidence reader", "scopes": ["knowledge:read"]})["token"]
    auth = {"Authorization": f"Bearer {token}"}
    form = {
        "release_id": release["id"], "query": "impactneedle", "retrieval_mode": "keyword", "kinds": ["section"],
        "max_excerpt_chars": 120,
    }
    direct = web.post(f"/api/v1/projects/{pid}/search", headers=auth, json=form)
    both = web.post(f"/api/v1/projects/{pid}/search", headers=auth, json={
        **form, "reference_direction": "both", "reference_depth": 1,
    })
    assert direct.is_success and both.is_success
    ranked = both.json()["data"]
    assert [row["entity"]["entity_revision_id"] for row in ranked] == [
        row["entity"]["entity_revision_id"] for row in direct.json()["data"]
    ]
    [procedure] = [row for row in ranked if row["entity"]["name"] == "Procedure"]
    assert procedure["match_kind"] != "reference" and procedure["retrieval_origin"] == "direct"
    assert procedure["excerpt_start"] > 1200 and citation in procedure["excerpt"]
    assert procedure["traversal"]["steps"][-1]["direction"] == "incoming"

    evidence = web.post(f"/api/v4/projects/{pid}/knowledge/evidence-packs", headers=auth, json={
        "release_id": release["id"], "question": "impactneedle", "reference_direction": "both", "reference_depth": 1,
    })
    assert evidence.is_success, evidence.text
    [quote] = [
        row for row in evidence.json()["data"]["items"]
        if row["source"]["document_revision_id"] == docs["Procedure"]["revision_id"]
    ]
    assert quote["retrieval_origin"] == "direct" and citation in quote["quote"]
    source = quote["source"]
    with service.db() as s:
        content = s.get(Revision, source["section_revision_id"]).content
    span = source["source_span"]
    assert content[span["start"]:span["end"]] == quote["quote"]


def test_incoming_evidence_fits_whole_occurrence_in_remaining_pack_budget(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    citation = "[适用期限](seed.md#Seed)"
    install((service, owner, pid, aid, manager), {
        "seed.md": "# Seed\n\n" + "甲" * 800 + "\n\nbudgetanchor",
        "source.md": "# Procedure\n\n" + "乙" * 800 + "\n\n🧾 核对 " + citation + "。\n\n" + "丙" * 320,
    })
    release = manager.checkpoint(owner, pid, aid, "Quote allowance", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "Evidence reader", "scopes": ["knowledge:read"]})["token"]
    auth = {"Authorization": f"Bearer {token}"}
    url = f"/api/v4/projects/{pid}/knowledge/evidence-packs"
    form = {
        "release_id": release["id"], "question": "budgetanchor", "reference_direction": "incoming",
        "reference_depth": 1,
    }
    full = web.post(url, headers=auth, json=form)
    assert full.is_success, full.text
    [direct] = [item for item in full.json()["data"]["items"] if item["retrieval_origin"] == "direct"]
    total = len(direct["quote"]) + len(citation)

    fitted = web.post(url, headers=auth, json={**form, "max_total_chars": total})
    assert fitted.is_success, fitted.text
    fitted = fitted.json()["data"]
    [item] = [item for item in fitted["items"] if item["retrieval_origin"] == "reference"]
    assert item["quote"] == citation
    source = item["source"]
    span = source["source_span"]
    with service.db() as s:
        content = s.get(Revision, source["section_revision_id"]).content
    assert content[span["start"]:span["end"]] == citation
    assert sum(len(item["quote"]) for item in fitted["items"]) == total

    for budget in ({"max_total_chars": total - 1}, {"max_page_chars": len(citation) - 1}):
        skipped = web.post(url, headers=auth, json={**form, **budget})
        assert skipped.is_success, skipped.text
        skipped = skipped.json()["data"]
        assert skipped["truncated"] and "response_budget" in skipped["stop_reasons"]
        assert {item["retrieval_origin"] for item in skipped["items"]} == {"direct"}
        assert any(gap["kind"] == "reference_quote_budget" for gap in skipped["gaps"])


def test_evidence_keeps_and_reauthorizes_each_path_to_one_passage(materials, tmp_path, monkeypatch):
    from vks_api.readonly_export import html_library, projection
    from vks_connect.library import LibraryStore

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    install(workspace, {
        "root.md": "# Root\n\nalpha-needle\n\n[Left](left.md#Left) and [Right](right.md#Right)",
        "left.md": "# Left\n\n[Shared](shared.md#Shared)",
        "right.md": "# Right\n\n[Shared](shared.md#Shared)",
        "shared.md": "# Shared\n\nOne original passage.",
    })
    docs = documents(workspace)
    release = manager.checkpoint(owner, pid, aid, "Converging sources", str(uuid4()))
    with service.db() as s:
        exported, _, _ = projection(service, s, owner, pid, release["id"], {
            "allowed_source": False, "allowed_confidential": False, "allowed_trace": False,
        })
    path = tmp_path / "converging.html"
    path.write_bytes(html_library(exported))
    library = LibraryStore(tmp_path / "selected.json").select(path)
    offline = library.workbench.evidence(operation="collect", question="alpha-needle", reference_depth=2)

    # A search may omit a standalone passage for an intermediate node. Its
    # reference still belongs to a returned path and needs current permission.
    search = service.search

    def only_destination(*args, **kwargs):
        rows = search(*args, **kwargs)
        [shared] = [row for row in rows if row["entity"]["name"] == "Shared"]
        assert len(shared["traversal_paths"]) == 1
        return [shared]

    monkeypatch.setattr(service, "search", only_destination)
    token = service.create_token(owner, pid, {"name": "Path reader", "scopes": ["knowledge:read"]})["token"]
    auth = {"Authorization": f"Bearer {token}"}
    url = f"/api/v4/projects/{pid}/knowledge/evidence-packs"
    result = web.post(url, headers=auth, json={
        "release_id": release["id"], "question": "alpha-needle", "reference_depth": 2,
    })
    assert result.is_success, result.text
    online = result.json()["data"]
    for pack in (online, offline):
        [item] = [item for item in pack["items"] if item["source"]["document_revision_id"] == docs["Shared"]["revision_id"]]
        paths = [item["traversal"], *item["traversal_paths"]]
        assert {route["steps"][0]["target_document_revision_id"] for route in paths} == {
            docs["Left"]["revision_id"], docs["Right"]["revision_id"],
        }
        assert item["reference_ids"] == list(dict.fromkeys(
            step["reference_id"] for route in paths for step in route["steps"]
        ))
    alternate = online["items"][0]["traversal_paths"][0]["steps"][0]["target_document_revision_id"]
    with service.db() as s:
        s.get(Artifact, s.get(Revision, alternate).artifact_id).sensitivity = "confidential"
    denied = web.get(f"{url}/{online['pack_id']}", headers=auth)
    assert denied.status_code == 404
    assert alternate not in denied.text


def test_evidence_reports_only_actual_budget_truncation(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    install((service, owner, pid, aid, manager), {"doc.md": "# Topic\n\nneedle evidence."})
    release = manager.checkpoint(owner, pid, aid, "Budgets", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "Reader", "scopes": ["knowledge:read"]})["token"]
    url = f"/api/v4/projects/{pid}/knowledge/evidence-packs"

    def collect(**budget):
        res = web.post(url, headers={"Authorization": f"Bearer {token}"}, json={
            "release_id": release["id"], "question": "needle", "reference_depth": 0, **budget,
        })
        assert res.is_success, res.text
        return res.json()["data"]

    whole = collect()
    assert len(whole["items"]) == 1 and not whole["truncated"]
    assert not collect(max_items=1)["truncated"]
    for budget in ({"max_total_chars": 5}, {"max_page_chars": 5}):
        limited = collect(**budget)
        assert limited["truncated"] and "response_budget" in limited["stop_reasons"]
        assert limited["items"][0]["quote"] == whole["items"][0]["quote"][:5]


def test_many_long_matches_keep_exact_quotes_and_batch_page_reauthorization(materials):
    from sqlalchemy import event

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    files = {
        f"guide-{i}.md": f"# Guide {i}\n\n" + ("singleprobe " if i == 0 else "") +
        f"wideprobe 🙂 row {i} " + "long original passage " * 90
        for i in range(12)
    }
    install((service, owner, pid, aid, manager), files)
    release = manager.checkpoint(owner, pid, aid, "Many passages", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "Reader", "scopes": ["knowledge:read"]})["token"]
    auth = {"Authorization": f"Bearer {token}"}
    path = f"/api/v4/projects/{pid}/knowledge/evidence-packs"

    def collect(question):
        response = web.post(path, headers=auth, json={
            "release_id": release["id"], "question": question, "reference_depth": 0, "page_size": 1,
        })
        assert response.is_success, response.text
        return response.json()["data"]["pack_id"]

    statements = []

    def count_sql(_conn, _cursor, statement, *_args):
        statements.append(statement)

    def read_first(pack_id):
        statements.clear()
        event.listen(service.engine, "before_cursor_execute", count_sql)
        try:
            response = web.get(f"{path}/{pack_id}", headers=auth)
        finally:
            event.remove(service.engine, "before_cursor_execute", count_sql)
        assert response.is_success, response.text
        return response.json()["data"], len(statements)

    single_id, full_id = collect("singleprobe"), collect("wideprobe")
    _, single_queries = read_first(single_id)
    page, full_queries = read_first(full_id)
    seen = {}
    while True:
        [item] = page["items"]
        source = item["source"]
        span = source["source_span"]
        with service.db() as s:
            revision = s.get(Revision, source["section_revision_id"])
            assert item["quote"] == revision.content[span["start"]:span["end"]]
            assert "wideprobe" in item["quote"]
            assert revision.id not in seen
            seen[revision.id] = revision.artifact_id
        if not page["next_cursor"]:
            break
        page = web.get(f"{path}/{full_id}", params={"cursor": page["next_cursor"]}, headers=auth).json()["data"]
    assert len(seen) == len(files)
    assert full_queries <= single_queries + 3
    # The first page must reauthorize even the last passage before revealing anything.
    with service.db() as s:
        s.get(Artifact, next(reversed(seen.values()))).sensitivity = "confidential"
    denied = web.get(f"{path}/{full_id}", headers=auth)
    assert denied.status_code == 404
    assert all(rid not in denied.text for rid in seen)


def test_multiroute_evidence_advances_within_the_encoded_byte_budget():
    from types import SimpleNamespace

    from vks_api.knowledge_evidence import MAX_PAGE_BYTES, EvidencePage, _page
    from vks_api.service import canonical
    from vks_connect.library_workbench import LibraryWorkbench
    from vks_connect.reference_traversal import MAX_DEPTH, MAX_PATHS, evidence_attribution

    scope = {
        "project_id": str(uuid4()), "release_id": str(uuid4()), "manifest_sha256": "a" * 64,
        "scope_fingerprint": "b" * 64,
    }
    routes = []
    for _ in range(MAX_PATHS):
        steps = [{
            "reference_id": uuid4().hex * 3,
            "edge_kind": "embed", "content_status": "unchanged",
            "source_document_revision_id": str(uuid4()), "source_section_revision_id": str(uuid4()),
            "target_document_revision_id": str(uuid4()), "target_section_revision_id": str(uuid4()),
        } for _ in range(MAX_DEPTH)]
        steps[-1]["source_scope"] = scope
        routes.append({"depth": MAX_DEPTH, "root_section_revision_id": steps[0]["source_section_revision_id"], "steps": steps})
    quote = "📕" * 1200
    span = {"start": 0, "end": len(quote)}
    source = {
        "document_id": str(uuid4()), "document_revision_id": str(uuid4()), "document_key": "📕" * 1000,
        "section_revision_id": str(uuid4()), "section_key": "📕" * 1000, "source_scope": scope,
        "scope_relation": "pinned_dependency", "content_sha256": "a" * 64, "quote": quote,
        "source_span": {**span, "unit": "unicode_codepoint"},
    }
    pack = {
        "pack_id": str(uuid4()), "fingerprint": "c" * 64, "question": "📕" * 1000,
        "scope": scope, "schema_version": "vks.evidence-pack/1", "gaps": [], "truncated": False, "stop_reasons": [],
        "items": [{
            "item_id": str(i), "source": source, "quote": quote, "retrieval_origin": "reference",
            "quote_range": {**span, "basis": "section_unicode_codepoints"},
            **evidence_attribution({"traversal": routes[0], "traversal_paths": routes[1:]}),
        } for i in range(5)],
    }
    service = SimpleNamespace(bootstrap_token="fixture")
    offline = LibraryWorkbench.__new__(LibraryWorkbench)
    offline.library = SimpleNamespace(ref="fixture")
    for page_for in (
        lambda cursor: _page(service, {**pack, "page_size": 8, "max_page_chars": 6000}, cursor),
        lambda cursor: offline._pack_page(pack, cursor),
    ):
        seen, cursors, cursor = [], set(), None
        while True:
            page = page_for(cursor)
            EvidencePage.model_validate(page)
            assert page["items"] and len(canonical(page).encode()) <= MAX_PAGE_BYTES
            seen.extend(item["item_id"] for item in page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
            assert cursor not in cursors
            cursors.add(cursor)
        assert cursors and seen == [str(i) for i in range(5)]


def test_offline_file_has_the_same_frozen_view_paths_and_evidence(materials, tmp_path):
    from vks_api.readonly_export import html_library, projection
    from vks_connect.library import LibraryStore

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    install(workspace, {
        "1.md": "---\nmodule: Billing\n---\n# Intake\n\ncheckoutneedle request\n\n![[Rules#Rules]]\n",
        "2.md": "# Rules\n\nKeep the receipt. [Details](3.md#Appendix)\n",
        "3.md": "# Appendix\n\nRetention is seven days.\n",
    })
    editor = service.create_token(owner, pid, {
        "name": "Workbench author", "scopes": ["knowledge:read", "knowledge:edit"],
    })["token"]
    headers = {"Authorization": f"Bearer {editor}", "Idempotency-Key": "view"}
    prefix = f"/api/v4/projects/{pid}/knowledge"
    view = web.post(prefix + "/views", headers=headers, json={
        "name": "Billing notes", "visibility": "project", "workspace": {"analysis_set_id": aid},
        "definition": {"filter": {"field": "props.module", "op": "eq", "value": "Billing"}},
    })
    assert view.is_success, view.text
    saved = view.json()["data"]
    release = service.save_snapshot(owner, pid, {
        "analysis_set_id": aid, "saved_views": [{"view_id": saved["view_id"], "row_version": saved["row_version"]}],
    }, str(uuid4()))
    with service.db() as s:
        exported, _, _ = projection(
            service, s, owner, pid, release["id"],
            {"allowed_source": False, "allowed_confidential": True, "allowed_trace": True},
        )
    path = tmp_path / "workbench.html"
    path.write_bytes(html_library(exported))
    library = LibraryStore(tmp_path / "library.json").select(path)
    context = library.context()
    assert context["capabilities"]["properties"] == "ready"
    assert context["capabilities"]["embeds"] == "ready"
    assert context["capabilities"]["saved_views"] == "ready"
    assert context["capabilities"]["reference_depth_max"] == 3
    query = {"view_id": saved["view_id"], "view_row_version": saved["row_version"]}
    doc_ids, section_ids = library.workbench.selection(**query)
    assert len(doc_ids) == len(section_ids) == 1
    doc, = doc_ids
    embed_return = library.workbench.read_embeds(document_revision_id=doc)
    assert embed_return["items"][0]["target_document_title"] == "Rules"
    assert "Keep the receipt." in embed_return["items"][0]["markdown"]

    args = {"release_id": release["id"], "reference_depth": 3, **query}
    response = web.post(f"/api/v1/projects/{pid}/search", headers=headers, json={
        **args, "query": "checkoutneedle", "retrieval_mode": "keyword",
    })
    assert response.is_success, response.text
    online = [item for item in response.json()["data"] if item["match_kind"] == "reference"]
    offline = library.workbench.evidence(operation="collect", question="checkoutneedle", reference_depth=3, **query)
    evidence = web.post(prefix + "/evidence-packs", headers=headers, json={**args, "question": "checkoutneedle"})
    assert evidence.is_success, evidence.text
    root_source = next(it["source"] for it in evidence.json()["data"]["items"] if it["retrieval_origin"] == "direct")
    offline_source = next(it["source"] for it in offline["items"] if it["retrieval_origin"] == "direct")
    assert offline_source["section_revision_id"] == root_source["section_revision_id"]
    assert offline_source["composite_content_fingerprint"] == root_source["composite_content_fingerprint"]
    assert library.workbench.read_embeds(
        document_revision_id=doc, section_id=root_source["section_revision_id"],
    )["composite_content_fingerprint"] == root_source["composite_content_fingerprint"]
    for data in (evidence.json()["data"], offline):
        assert all(it.get("outside_view") == (True if it["retrieval_origin"] == "reference" else None) for it in data["items"])
    related = [item for item in offline["items"] if item["retrieval_origin"] == "reference"]
    assert [
        (item["traversal"]["depth"], item["target_section_revision_id"]) for item in online
    ] == [
        (item["traversal"]["depth"], item["source"]["section_revision_id"]) for item in related
    ] == [(1, embed_return["items"][0]["target"]["section_revision_id"]), (
        2, next(rid for rid, section in library.sections.items() if section.title == "Appendix"),
    )]
    restricted = library.workbench.evidence(
        operation="collect", question="checkoutneedle", reference_depth=3, dependency_scope="within_view", **query,
    )
    assert all(item["retrieval_origin"] == "direct" for item in restricted["items"])

    old = {key: value for key, value in exported.items() if key not in {
        "knowledge_schema", "knowledge_properties", "knowledge_views", "document_embeds",
    }}
    path.write_bytes(html_library(old))
    old_library = LibraryStore(tmp_path / "old.json").select(path)
    assert old_library.context()["capabilities"]["saved_views"] == "not_available"
    assert old_library.read(next(iter(section_ids)), 0, 100)["content"]


def test_portable_property_definition_and_overrides_survive_reimport(materials, tmp_path):
    from vks_api.exports import reimport_bundle, visible_release
    from vks_api.knowledge_properties import (
        PropertySchemaWrite,
        effective_properties,
        freeze_property_schema,
        save_property_schema,
    )
    from vks_api.materials import MaterialService
    from vks_api.models import Analysis, Release
    from vks_api.project_tools import DocumentWrite, ProjectTools
    from vks_api.service import Service

    from packages.analyzers.vks_ingest import parse_bundle

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    work = service, owner, pid, aid, manager
    install(work, {"rule.md": "---\nmodule: 输入模块\ntags: [旧标签]\n---\n# Rules\n\nExplicit transfer.\n"})
    with service.db() as s:
        builtin = freeze_property_schema(s, pid)
        selection = s.get(Analysis, aid).selection_version
    schema = save_property_schema(service, owner, pid, PropertySchemaWrite.model_validate({
        "expected_schema_version": builtin["schema_version"],
        "properties": builtin["properties"] + [
            {"property_id": "retention", "key": "retention", "label": "保留天数", "type": "number"},
        ],
    }), "create-retention")
    doc = documents(work)["Rules"]
    original = service.get_document(owner, doc["id"], doc["revision_id"])
    result = ProjectTools(service).save_document(owner, pid, DocumentWrite.model_validate({
        "analysis_set_id": aid, "document_id": doc["id"], "base_revision_id": doc["revision_id"],
        "row_version": original["row_version"], "expected_selection_version": selection,
        "expected_property_schema_version": schema["schema_version"],
        "property_patches": [
            {"op": "set", "property_id": "retention", "value": 7},
            {"op": "block_inheritance", "property_id": "prop_tags"},
        ],
    }), "set-retention")
    assert result["markdown"] == original["markdown"]
    saved = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, "freeze")
    caps = {"allowed_source": False, "allowed_trace": False, "allowed_confidential": False}
    with service.db() as s:
        release = s.get(Release, saved["id"])
        rows, relations, evidence = visible_release(s, release, caps)
        archive, *_ = reimport_bundle(service, s, owner, release, caps, rows, relations, evidence)
    parsed = parse_bundle(archive, "material-0")
    assert parsed.knowledge_property_definitions[-1]["property_id"] == "retention"

    imported = Service(tmp_path / "destination")
    _, importer = imported.login(imported.bootstrap_token)
    new_pid = imported.create_project(importer, {"key": "material-0", "name": "Destination"}, "project")["id"]
    other = MaterialService(imported)
    with imported.db() as s:
        mounted = imported._commit_bundle(s, new_pid, importer.id, parsed, actor=importer)
    imported_aid = mounted["analysis_set_id"]
    new_doc = documents((imported, importer, new_pid, imported_aid, other))["Rules"]
    with imported.db() as s:
        revision = s.get(Revision, new_doc["revision_id"])
        schema = freeze_property_schema(s, new_pid)
        props = effective_properties(revision, schema)
        assert revision.content == original["markdown"]
        assert props["prop_module"]["value"] == "输入模块"
        assert props["prop_tags"] == {"value": None, "origin": "blocked", "inherited": False}
        assert props["retention"] == {"value": 7, "origin": "document", "inherited": False}
    imported.engine.dispose()
