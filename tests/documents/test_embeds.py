"""Cross-document reads preserve occurrence identities, versions and render limits."""

from uuid import uuid4

import pytest
from sqlalchemy import event
from vks_api.document_embeds import document_embeds
from vks_api.document_references import DocumentReferenceService
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.models import Analysis, Artifact, Release, Revision
from vks_api.reading import ReadingService

from packages.analyzers.document_references import extract
from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.interactive.test_materials import activate, stage
from tests.mcp.test_document_references import by_name

materials = test_materials.materials


def test_wiki_tokens_preserve_exact_codepoint_ranges():
    markdown = (
        "# Host\r\n\r\n🙂 ![[规则#限制]]、[[规则]]、![[规则#限制]]\r\n\r\n"
        "`![[literal]]` $[[math]]$\r\n\r\n```md\r\n![[literal]]\r\n```\r\n"
        "[准确嵌入](vks:embed/document/example.rules#limit)\r\n"
    )
    refs, _ = extract(markdown, "host.md")
    assert [item["href"].split("/")[0] for item in refs] == ["vks:embed", "vks:wiki", "vks:embed", "vks:embed"]
    assert [markdown[item["source_range"]["start_offset"] : item["source_range"]["end_offset"]] for item in refs] == [
        "![[规则#限制]]",
        "[[规则]]",
        "![[规则#限制]]",
        "[准确嵌入](vks:embed/document/example.rules#limit)",
    ]


def test_follow_embeds_are_bounded_and_keep_each_occurrence(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = zip_docs(
        (path, body.encode())
        for path, body in [
            ("host.md", "# Host\n\n![[Rules#Limit]]\n\n![[Rules#Limit]]\n\n![[Other]]"),
            ("rules.md", "# Rules\n\n## Limit\n\nThe actual limit.\n\n![[Host]]"),
            ("other.md", "# Other\n\nFirst candidate"),
            ("other-duplicate.md", "# Other\n\nSecond candidate"),
        ]
    )
    activate(
        service,
        owner,
        manager,
        pid,
        aid,
        [
            stage(service, owner, manager, pid, aid, "documents", package, filename="embeds.zip"),
        ],
    )
    docs, _ = by_name(service, owner, pid, aid)
    host = docs["Host"]
    refs = DocumentReferenceService(service).query(
        owner,
        pid,
        {
            "analysis_set_id": aid,
            "document_id": host["id"],
            "revision_id": host["revision_id"],
            "direction": "outgoing",
        },
    )["items"]
    assert len(refs) == 3
    assert all(ref["presentation"] == "embed" for ref in refs)
    with ReadingService(service).db() as s:
        analysis = s.get(Analysis, aid)
        first = document_embeds(service, s, owner, analysis, None, host["revision_id"])
        metadata = document_embeds(service, s, owner, analysis, None, host["revision_id"], include_content=False)
    a, b, ambiguous = first["items"]
    assert a["reference_id"] != b["reference_id"]
    assert "The actual limit." in a["markdown"] and a["markdown"] == b["markdown"]
    assert a["target"]["section_key"] and a["target"]["section_revision_id"]
    assert a["dependencies"][0]["render_state"] == "cycle"
    assert b["dependencies"][0]["render_state"] == "cycle"
    assert ambiguous["resolution_status"] == "ambiguous" and "target" not in ambiguous
    assert first["composite_content_fingerprint"] == metadata["composite_content_fingerprint"]
    assert "markdown" not in metadata["items"][0]

    release = manager.checkpoint(owner, pid, aid, "嵌入冻结", str(uuid4()))
    with ReadingService(service).db() as s:
        frozen = document_embeds(service, s, owner, None, s.get(Release, release["id"]), host["revision_id"])
    assert frozen["state"] == "ready"
    assert frozen["items"][0]["target"]["source_scope"]["release_id"] == release["id"]
    assert frozen["composite_content_fingerprint"] == first["composite_content_fingerprint"]


def test_warm_http_embed_reads_use_the_verified_release_index(materials):
    from tests.documents.test_reference_core import documents, install

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    work = service, owner, pid, aid, manager
    install(work, {"host.md": "# Entry\n\nentryneedle ![[Rules#Limit]]", "rules.md": "# Rules\n\n## Limit\n\n4 slots."})
    host = documents(work)["Entry"]
    saved = manager.checkpoint(owner, pid, aid, "Frozen", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "Reader", "scopes": ["knowledge:read"]})["token"]
    auth = {"Authorization": f"Bearer {token}"}
    path = f"/api/v3/projects/{pid}/interactive/embeds/resolve"
    args = {"release_id": saved["id"], "document_revision_id": host["revision_id"]}
    first = web.post(path, headers=auth, json=args)
    assert first.is_success, first.text

    statements = []

    def listen(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(service.engine, "before_cursor_execute", listen)
    try:
        warm = web.post(path, headers=auth, json=args)
        search = web.post(f"/api/v1/projects/{pid}/search", headers=auth, json={
            "release_id": saved["id"], "query": "entryneedle", "reference_depth": 1, "retrieval_mode": "keyword",
        })
    finally:
        event.remove(service.engine, "before_cursor_execute", listen)
    assert warm.json()["data"]["items"] == first.json()["data"]["items"]
    assert warm.json()["data"]["items"][0]["target_release_no"] == saved["release_no"]
    assert any(hit.get("traversal") for hit in search.json()["data"])
    assert not any("knowledge_release.manifest_json" in statement for statement in statements)


@pytest.mark.parametrize("same_revision", [False, True], ids=["different-revisions", "same-revision"])
def test_search_returns_both_saved_revisions_of_one_pinned_chapter(materials, same_revision):
    from vks_api.project_tools import ProjectTools

    from tests.documents.test_reference_core import documents, install, write_doc

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]

    workspace = service, owner, pid, aid, manager
    host_text = "# Host\n\npinneedle ![[Rules#Limit]]\n\nSecond exact edition ![[Rules#Limit]]"
    rules = "# Rules\n\n## Limit\n\nEarlier limit. ![[Basis#Basis]]"
    install(workspace, {"host.md": host_text, "rules.md": rules, "basis.md": "# Basis\n\nEarlier basis."})
    docs = documents(workspace)
    host = docs["Host"]

    def read_items():
        with ReadingService(service).db() as s:
            return document_embeds(service, s, owner, s.get(Analysis, aid), None, host["revision_id"])["items"]

    first, _ = read_items()
    earlier = manager.checkpoint(owner, pid, aid, "Earlier", str(uuid4()))
    ProjectTools(service).save_document(
        owner, pid, write_doc(
            workspace,
            docs["Basis" if same_revision else "Rules"],
            "# Basis\n\nUpdated basis." if same_revision else rules.replace("Earlier limit.", "Updated limit."),
        ), str(uuid4()),
    )
    _, second = read_items()
    later = manager.checkpoint(owner, pid, aid, "Later", str(uuid4()))
    assert (first["target"]["section_revision_id"] == second["target"]["section_revision_id"]) == same_revision
    patches = []
    for item, snapshot in [(first, earlier), (second, later)]:
        target = item["target"]
        patches.append({
            "op": "set", "mode": "pinned", "embed_id": item["embed_id"], "reference_id": item["reference_id"],
            "target": {
                **{name: target[name] for name in ("document_key", "section_key", "document_revision_id", "section_revision_id")},
                "release_id": snapshot["id"],
            },
        })
    ProjectTools(service).save_document(
        owner, pid, write_doc(workspace, host, host_text, embed_patches=patches), str(uuid4()),
    )
    hits = service.search(owner, pid, {
        "analysis_set_id": aid, "query": "pinneedle", "reference_depth": 1, "retrieval_mode": "keyword", "limit": 8,
    })
    found = {
        (hit["target_scope"]["release_id"], hit["target_section_revision_id"])
        for hit in hits if hit.get("target_scope")
    }
    assert found == {
        (earlier["id"], first["target"]["section_revision_id"]),
        (later["id"], second["target"]["section_revision_id"]),
    }

    root = manager.checkpoint(owner, pid, aid, "Both pinned editions", str(uuid4()))
    token = service.create_token(owner, pid, {"name": "Evidence reader", "scopes": ["knowledge:read"]})["token"]
    auth = {"Authorization": f"Bearer {token}"}
    path = f"/api/v4/projects/{pid}/knowledge/evidence-packs"
    collected = web.post(path, headers=auth, json={
        "release_id": root["id"], "question": "pinneedle", "reference_depth": 1, "page_size": 1,
    })
    assert collected.is_success, collected.text
    pack_id = collected.json()["data"]["pack_id"]
    cursor, quotes, composites = None, {}, set()
    while True:
        response = web.get(f"{path}/{pack_id}", headers=auth, params={"cursor": cursor} if cursor else {})
        assert response.is_success, response.text
        page = response.json()["data"]
        [item] = page["items"]
        source = item["source"]
        if source["scope_relation"] == "pinned_dependency":
            assert source["document_id"] == docs["Rules"]["entity_id"]
            key = source["source_scope"]["release_id"], source["section_revision_id"]
            assert key not in quotes
            quotes[key] = item["quote"]
            composites.add(source["composite_content_fingerprint"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert quotes.keys() == found
    assert len(composites) == 2
    assert "Earlier limit." in quotes[earlier["id"], first["target"]["section_revision_id"]]
    assert ("Earlier limit." if same_revision else "Updated limit.") in quotes[
        later["id"], second["target"]["section_revision_id"]
    ]


@pytest.mark.parametrize("target_section", [True, False], ids=["section", "document"])
def test_incoming_search_uses_the_effective_embed_target_in_each_scope(materials, target_section):
    from vks_api.project_tools import ProjectTools

    from tests.documents.test_reference_core import documents, install, write_doc

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    workspace = service, owner, pid, aid, manager
    host_text = "# Host\n\n![[Original#Original]]"
    install(workspace, {
        "host.md": host_text,
        "original.md": "# Original\n\noriginalmarker.",
        "actual.md": "# Actual\n\nactualmarker.",
        "native.md": "# Native\n\n![[Actual#Actual]]",
    })
    docs = documents(workspace)
    earlier = manager.checkpoint(owner, pid, aid, "Before changing the embed target", str(uuid4()))

    def read_embed(name, doc):
        with ReadingService(service).db() as s:
            [item] = document_embeds(service, s, owner, s.get(Analysis, aid), None, doc["revision_id"])["items"]
            assert item["target"]["document_revision_id"] == docs[name]["revision_id"]
            return item

    def replace_embed(previous, mode, target):
        ProjectTools(service).save_document(owner, pid, write_doc(
            workspace, documents(workspace)["Host"], host_text, embed_patches=[{
                "op": "set", "mode": mode, "embed_id": previous["embed_id"],
                "reference_id": previous["reference_id"], "target": target,
            }],
        ), str(uuid4()))

    original = read_embed("Original", docs["Host"])
    actual = read_embed("Actual", docs["Native"])["target"]
    if not target_section:
        actual = {**actual, "section_key": None, "section_revision_id": None}
    replace_embed(original, "follow_scope", {key: actual[key] for key in ("document_key", "section_key")})
    rebound = manager.checkpoint(owner, pid, aid, "After replacing the embed target", str(uuid4()))

    def incoming(marker, scope):
        hits = service.search(owner, pid, {
            **scope, "query": marker, "retrieval_mode": "keyword", "reference_depth": 1,
            "reference_direction": "incoming", "kinds": ["section"], "limit": 8,
        })
        related = {hit["entity"]["name"]: hit["traversal"]["steps"][0] for hit in hits
                   if hit["match_kind"] == "reference"}
        assert all(step["edge_kind"] == "embed" and step["direction"] == "incoming" for step in related.values())
        return related

    for scope in ({"analysis_set_id": aid}, {"release_id": rebound["id"]}):
        assert not incoming("originalmarker", scope)
        references = incoming("actualmarker", scope)
        assert references.keys() == {"Native", "Host"}
        assert references["Host"]["target_section_revision_id"] == actual["section_revision_id"]
    assert incoming("originalmarker", {"release_id": earlier["id"]}).keys() == {"Host"}
    assert incoming("actualmarker", {"release_id": earlier["id"]}).keys() == {"Native"}

    replace_embed(original, "pinned", {
        **{key: actual[key] for key in ("document_key", "section_key", "document_revision_id", "section_revision_id")},
        "release_id": earlier["id"],
    })
    pinned = manager.checkpoint(owner, pid, aid, "Pinned embed target", str(uuid4()))
    for scope in ({"analysis_set_id": aid}, {"release_id": pinned["id"]}):
        assert incoming("actualmarker", scope).keys() == {"Native"}


def test_search_resolves_pins_beyond_the_readers_card_budget(materials, tmp_path):
    from vks_api.project_tools import ProjectTools
    from vks_api.readonly_export import html_library, projection
    from vks_connect.library import LibraryStore

    from tests.documents.test_reference_core import documents, install, write_doc

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    work = service, owner, pid, aid, manager
    host_body = (
        "# Host\n\n" + "![[Padding#Padding]]\n\n" * 50 + "## Exact\n\npinneedle ![[Rules#Rules]]"
        "\n\n## Late\n\nfollowneedle ![[Padding#Padding]] [regular](ordinary.md#Ordinary)"
    )
    install(work, {
        "entry.md": host_body, "padding.md": "# Padding\n\nFiller.", "rules.md": "# Rules\n\nOriginal.",
        "ordinary.md": "# Ordinary\n\nAnother source.",
    })
    docs = documents(work)
    host = docs["Host"]
    saved = manager.checkpoint(owner, pid, aid, "Original rules", str(uuid4()))
    sections = service.get_document(owner, host["id"], host["revision_id"])["sections"]
    exact = next(row["entity_revision_id"] for row in sections if row["name"] == "Exact")
    with ReadingService(service).db() as s:
        [last] = document_embeds(
            service, s, owner, s.get(Analysis, aid), None, host["revision_id"], section_revision_id=exact,
        )["items"]
    target = last["target"]
    ProjectTools(service).save_document(owner, pid, write_doc(work, docs["Rules"], "# Rules\n\nReplacement."), str(uuid4()))
    ProjectTools(service).save_document(owner, pid, write_doc(work, host, host_body, embed_patches=[{
        "op": "set", "mode": "pinned", "embed_id": last["embed_id"], "reference_id": last["reference_id"],
        "target": {
            **{k: target[k] for k in ("document_key", "section_key", "document_revision_id", "section_revision_id")},
            "release_id": saved["id"],
        },
    }]), str(uuid4()))
    current = manager.checkpoint(owner, pid, aid, "Host with pin", str(uuid4()))
    for scope in ({"analysis_set_id": aid}, {"release_id": current["id"]}):
        hits = service.search(owner, pid, {
            **scope, "query": "pinneedle", "reference_depth": 2, "retrieval_mode": "keyword", "limit": 8,
        })
        [hit] = [row for row in hits if row["match_kind"] == "reference"]
        assert hit["entity"]["entity_revision_id"] == target["section_revision_id"]
        assert hit["target_scope"]["release_id"] == saved["id"]
        assert hit["traversal"]["steps"][0]["edge_kind"] == "embed"

    with service.db() as s:
        data, _, _ = projection(service, s, owner, pid, current["id"], {
            "allowed_source": False, "allowed_confidential": False, "allowed_trace": False,
        })
    path = tmp_path / "bounded-embeds.html"
    path.write_bytes(html_library(data))
    library = LibraryStore(tmp_path / "selected.json").select(path)

    def search_file(query):
        return library.workbench.expand(library.search(query, 8), 8, 4, 2)

    rows, summary = search_file("pinneedle")
    assert all(row.get("match") != "reference" for row in rows)
    assert "index_unavailable" in summary["stop_reasons"]
    rows, _ = search_file("followneedle")
    assert {row["title"]: row["traversal"]["steps"][0]["edge_kind"] for row in rows if row.get("match") == "reference"} == {
        "Padding": "embed", "Ordinary": "explicit_reference",
    }
    # Old truncated projections cannot prove which omitted occurrences were overridden.
    host_projection = data["document_embeds"]["documents"][documents(work)["Host"]["revision_id"]]
    del host_projection["unrendered_targets"]
    path = tmp_path / "old-bounded-embeds.html"
    path.write_bytes(html_library(data))
    library = LibraryStore(tmp_path / "old-selected.json").select(path)
    assert all(row.get("match") != "reference" for row in search_file("pinneedle")[0])
    rows, summary = search_file("followneedle")
    assert all(row.get("match") != "reference" for row in rows)
    assert "index_partial" in summary["stop_reasons"]
    rows, summary = library.workbench.expand(
        library.search("Another source", 8), 8, 4, 1, reference_direction="incoming",
    )
    assert all(row.get("match") != "reference" for row in rows)
    assert "index_partial" in summary["stop_reasons"]


def test_source_edit_changes_follow_fingerprint_and_preserves_pinned_content(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = zip_docs(
        [
            ("host.md", "# Host\n\n![[Rules#Limit]]\n\nSecond occurrence ![[Rules#Limit]]"),
            ("rules.md", "# Rules\n\n## Limit\n\nOriginal limit text."),
            ("independent.md", "# Independent\n\nUnrelated body."),
        ]
    )
    activate(
        service,
        owner,
        manager,
        pid,
        aid,
        [
            stage(service, owner, manager, pid, aid, "documents", package, filename="embeds.zip"),
        ],
    )
    docs, _ = by_name(service, owner, pid, aid)
    origin = manager.checkpoint(owner, pid, aid, "Source snapshot", str(uuid4()))

    def read(doc_id, saved=None, actor=owner):
        with ReadingService(service).db() as s:
            return document_embeds(
                service,
                s,
                actor,
                s.get(Analysis, aid) if saved is None else None,
                s.get(Release, saved) if saved else None,
                doc_id,
            )

    interactive = InteractiveKnowledgeService(service)
    host = interactive.document(owner, pid, docs["Host"]["revision_id"], aid)
    first, second = read(host["revision_id"])["items"]
    source = second["target"]
    saved_host = service.save_document(
        owner,
        docs["Host"]["id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": host["revision_id"],
            "expected_selection_version": by_name(service, owner, pid, aid)[1],
            "markdown": host["content"],
            "embed_patches": [
                {
                    "op": "set",
                    "mode": "pinned",
                    "embed_id": second["embed_id"],
                    "reference_id": second["reference_id"],
                    "target": {
                        "document_key": source["document_key"],
                        "section_key": source["section_key"],
                        "document_revision_id": source["document_revision_id"],
                        "section_revision_id": source["section_revision_id"],
                        "release_id": origin["id"],
                    },
                }
            ],
        },
        str(host["row_version"]),
    )
    rid = saved_host["revision_id"] if "revision_id" in saved_host else saved_host["entity_revision_id"]
    before = read(rid)
    rules = interactive.document(owner, pid, docs["Rules"]["revision_id"], aid)
    service.save_document(
        owner,
        docs["Rules"]["id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": rules["revision_id"],
            "markdown": rules["content"].replace("Original limit text.", "Updated limit text."),
        },
        str(rules["row_version"]),
    )
    after = read(rid)
    assert after["items"][0]["source"]["content_sha256"] == first["source"]["content_sha256"]
    assert "Updated limit text." in after["items"][0]["markdown"]
    assert "Original limit text." in after["items"][1]["markdown"]
    assert after["items"][0]["content_status"] == "changed"
    assert after["composite_content_fingerprint"] != before["composite_content_fingerprint"]
    assert after["items"][1]["dependency_fingerprint"] == before["items"][1]["dependency_fingerprint"]
    assert after["items"][1]["target"]["scope_relation"] == "pinned_dependency"
    assert after["items"][1]["target"]["source_scope"]["manifest_sha256"] == origin["manifest_sha256"]

    independent = interactive.document(owner, pid, docs["Independent"]["revision_id"], aid)
    service.save_document(
        owner,
        docs["Independent"]["id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": independent["revision_id"],
            "markdown": independent["content"] + "\n\nUnrelated change.",
        },
        str(independent["row_version"]),
    )
    assert read(rid)["composite_content_fingerprint"] == after["composite_content_fingerprint"]

    host_snapshot = manager.checkpoint(owner, pid, aid, "With pinned source", str(uuid4()))
    assert read(rid, host_snapshot["id"])["composite_content_fingerprint"] == after["composite_content_fingerprint"]
    limited_token = service.create_token(owner, pid, {"name": "embed reader", "scopes": ["knowledge:read"]})
    limited = service.authenticate(limited_token["token"], "token")
    with service.db() as s:
        old_rules = s.get(Revision, source["document_revision_id"])
        s.get(Artifact, old_rules.artifact_id).sensitivity = "confidential"
    restricted = read(rid, host_snapshot["id"], limited)
    blocked = restricted["items"][1]
    assert blocked["resolution_status"] == "unavailable"
    assert all(key not in blocked for key in ("target", "markdown", "target_document_title", "target_release_no"))
    assert restricted["composite_content_fingerprint"] != after["composite_content_fingerprint"]


def test_partial_embed_projection_and_expanded_exports(materials):
    from io import BytesIO
    from zipfile import ZipFile

    from pypdf import PdfReader
    from vks_api.document_embeds import embed_extension

    from packages.analyzers.vks_ingest import parse_bundle

    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = zip_docs([
        ("host.md", "# Host\n\n## Embeds\n\n![[Rules#Limit]]"),
        ("rules.md", "# Rules\n\n## Limit\n\nPortable limit sequence."),
    ])
    activate(service, owner, manager, pid, aid, [
        stage(service, owner, manager, pid, aid, "documents", package, filename="embeds.zip"),
    ])
    docs, version = by_name(service, owner, pid, aid)
    host_record = docs["Host"]
    host = InteractiveKnowledgeService(service).document(owner, pid, host_record["revision_id"], aid)
    with ReadingService(service).db() as s:
        [implicit] = document_embeds(service, s, owner, s.get(Analysis, aid), None, host["revision_id"])["items"]
    target = implicit["target"]
    installed = service.save_document(owner, host_record["id"], {
        "analysis_set_id": aid, "base_revision_id": host["revision_id"], "markdown": host["content"],
        "expected_selection_version": version,
        "embed_patches": [{
            "op": "set", "mode": "follow_scope", "embed_id": implicit["embed_id"],
            "reference_id": implicit["reference_id"],
            "target": {"document_key": target["document_key"], "section_key": target["section_key"]},
            "render": {"collapsed": True, "show_source": True},
        }],
    }, str(host["row_version"]))
    rid = installed["entity_revision_id"]
    release = manager.checkpoint(owner, pid, aid, "Expanded exports", str(uuid4()))

    with ReadingService(service).db() as s:
        saved = s.get(Release, release["id"])
        host_only = embed_extension(
            service, s, owner, saved, [rid], section_revision_ids={row["revision_id"] for row in host["sections"]},
        )
        [blocked] = host_only["documents"][rid]["items"]
        assert blocked["resolution_status"] == "out_of_scope"
        assert "target" not in blocked and "markdown" not in blocked
        projected = embed_extension(
            service, s, owner, saved, [rid], section_revision_ids={host["sections"][0]["revision_id"]},
        )
        assert projected["documents"][rid]["items"] == []

    def export(format, **params):
        job = service.export(owner, pid, {"release_id": release["id"], "format": format, **params}, str(uuid4()))
        service.process_job(job["id"])
        completed = service.get_job(owner, job["id"])
        assert completed["state"] == "succeeded", completed
        return service.download_export(owner, pid, job["id"])[0]

    with ZipFile(BytesIO(export("markdown_bundle", expand_embeds=True))) as f:
        body = f.read("expanded/" + host_record["id"] + ".md").decode()
        raw = f.read("knowledge/" + host_record["id"] + ".md").decode()
        assert "![[Rules#Limit]]" in raw and "Portable limit sequence." not in raw
        assert "内容嵌入 · Rules / Limit" in body and "Portable limit sequence." in body
    report = PdfReader(BytesIO(export("pdf")))
    assert "内容嵌入 · Rules / Limit" in "\n".join(page.extract_text() for page in report.pages)

    with service.db() as s:
        project = service.require(s, owner, pid)
        key = project.key
    bundle = parse_bundle(export("vksbundle"), key)
    transported = next(row for row in bundle.entities if row["type"] == "document" and row["display_name"] == "Host")
    [declaration] = transported["metadata"]["document_embeds"]["items"]
    assert declaration["embed_id"] == implicit["embed_id"]
    assert declaration["reference_id"] == implicit["reference_id"]
    assert declaration["mode"] == "follow_scope"
    assert declaration["render"]["collapsed"]
