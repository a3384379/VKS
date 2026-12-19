"""Reader choices follow immutable versions and share project authorization."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
from vks_api import ai_gateway, diagram_statistics
from vks_api.ai_gateway import ModelPolicy, PolicyInput
from vks_api.document_presentation import PresentationInput, PresentationService
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.materials import RestoreMaterialVersion
from vks_api.models import Analysis, Artifact, Project, Revision, Selection, uid
from vks_api.service import DomainError

from tests.interactive import test_assistant, test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.interactive.test_native_documents_browser import login, native_studio
from tests.ui.test_frontend_browser import chromium_path

materials = test_materials.materials


@pytest.mark.parametrize("writer", ["service", "database"])
def test_catalog_returns_legacy_diagram_count_during_another_write(materials, writer):
    _, service, owner, manager, projects = materials
    (pid, aid), (other_pid, _) = projects
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents", "# Guide\n\n```mermaid\nA --> B\n```",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    links = InteractiveKnowledgeService(service)
    revision_id = links.catalog(owner, pid, aid)["documents"][0]["revision_id"]
    key = (revision_id, diagram_statistics._COUNTER_VERSION)
    with service.db() as s:
        s.delete(s.get(diagram_statistics.DocumentDiagramCount, key))

    transaction = service.db if writer == "service" else service.engine.begin
    with ThreadPoolExecutor(max_workers=2) as pool:
        with transaction() as conn:
            conn.execute(update(Project).where(Project.id == other_pid).values(name="Uncommitted project"))
            read = pool.submit(links.catalog, owner, pid, aid)
            assert read.result(timeout=2)["diagram_count"] == 1
            assert conn.execute(
                select(diagram_statistics.DocumentDiagramCount.diagram_count).where(
                    diagram_statistics.DocumentDiagramCount.revision_id == revision_id
                )
            ).scalar_one_or_none() is None

        reads = [pool.submit(links.catalog, owner, pid, aid) for _ in range(2)]
        assert [read.result(timeout=2)["diagram_count"] for read in reads] == [1, 1]
    with service.db() as s:
        assert s.get(diagram_statistics.DocumentDiagramCount, key).diagram_count == 1
        assert s.connection().exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 30000
    purged_revision = uid()
    diagram_statistics.remember_document_counts(service, {revision_id: 9, purged_revision: 9})
    with service.db() as s:
        assert s.get(diagram_statistics.DocumentDiagramCount, key).diagram_count == 1
        assert s.get(diagram_statistics.DocumentDiagramCount, (purged_revision, key[1])) is None


def test_overview_counts_exact_visible_diagram_blocks_for_drafts_and_releases(materials, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    markdown = (
        "# Guide\n\n```mermaid\nflowchart LR\nA --> B\n```\n\n"
        "![Ordinary image](image.png)\n\n| A | B |\n| - | - |\n\n"
        "````markdown\n```mermaid\nflowchart TD\nC --> D\n```\n````\n\n"
        "## Second section\n\n> ~~~PUML\n> Alice -> Bob\n> ~~~\n"
    )
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", markdown)
    test_materials.activate(service, owner, manager, pid, aid, [package])
    overview = f"/api/v3/projects/{pid}/document-presentation/overview"
    assert web.post("/api/v1/auth/login", json={"username": "owner", "password": "owner"}).status_code == 200
    catalog_url = f"/api/v3/projects/{pid}/interactive/catalog"
    full = web.get(overview, params={"analysis_set_id": aid}).json()["data"]
    assert full["diagram_count"] == 2
    frozen = manager.checkpoint(owner, pid, aid, "With both diagrams", uid())
    links = InteractiveKnowledgeService(service)
    catalog = links.catalog(owner, pid, aid)
    assert catalog["diagram_count"] == 2
    doc = catalog["documents"][0]
    revision_id = doc["revision_id"]
    with service.db() as s:
        derived = s.scalar(select(diagram_statistics.DocumentDiagramCount).where(
            diagram_statistics.DocumentDiagramCount.revision_id == revision_id
        ))
        assert derived.diagram_count == 2
        s.delete(derived)
    # A revision created before the upgrade gets a derived row on first read.
    assert web.get(catalog_url, params={"analysis_set_id": aid}).json()["data"]["diagram_count"] == 2

    def unexpected_parse(_body):
        pytest.fail("A complete cached revision was parsed again")

    with monkeypatch.context() as patch:
        patch.setattr(diagram_statistics, "count_diagrams", unexpected_parse)
        assert links.catalog(owner, pid, aid)["diagram_count"] == 2
        assert links.catalog(owner, pid, release_id=frozen["id"])["diagram_count"] == 2
    section = links.document(owner, pid, doc["revision_id"], aid)["sections"][-1]
    with service.db() as s:
        s.delete(s.get(Selection, (aid, section["id"])))
        s.get(Analysis, aid).selection_version += 1
    assert web.get(overview, params={"analysis_set_id": aid}).json()["data"] == {
        "selection_version": full["selection_version"] + 1, "diagram_count": 1,
    }
    assert web.get(overview, params={"release_id": frozen["id"]}).json()["data"]["diagram_count"] == 2
    assert links.catalog(owner, pid, aid)["diagram_count"] == 1
    assert links.catalog(owner, pid, release_id=frozen["id"])["diagram_count"] == 2
    credential = service.create_token(owner, pid, {"name": "Reader", "scopes": ["knowledge:read"]})
    limited = service.authenticate(credential["token"], "token")
    with service.db() as s:
        revision = s.get(Revision, doc["revision_id"])
        s.get(Artifact, revision.artifact_id).sensitivity = "confidential"
    assert PresentationService(service).overview(limited, pid, release_id=frozen["id"])["diagram_count"] == 0
    assert links.catalog(limited, pid, release_id=frozen["id"])["diagram_count"] == 0


@pytest.mark.parametrize("hosted", [False, True])
def test_studio_handbook_overview_reads_diagram_count_without_opening_documents(materials, tmp_path, monkeypatch, hosted):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Guide\n\n```mermaid\ngraph LR\nA --> B\n```")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as p,
        p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser,
    ):
        page = browser.new_page()
        reads = []
        page.on("request", lambda request: reads.append(request.url))
        with page.expect_response(lambda response: "/interactive/catalog?" in response.url) as catalog:
            if hosted:
                page.add_init_script("""const marker = document.createElement('meta');
                    marker.name = 'vks-hosted-studio';
                    document.addEventListener('readystatechange', () => document.head?.append(marker), {once: true});""")
                page.goto(url + f"/#project={pid}")
                page.get_by_label("密码", exact=True).fill("owner")
                page.get_by_role("button", name="打开交互工作台", exact=True).click()
            else:
                login(page, url, pid, aid)
        assert catalog.value.json()["data"]["diagram_count"] == 1
        cover = page.get_by_role("region", name="手册阅读总览")
        expect(cover.locator(".hb-stats strong")).to_have_text(["1", "1", "1"])
        expect(cover.get_by_text("个资料包", exact=True)).to_have_count(0)
        assert not any("/interactive/documents/" in url or "/document-presentation/overview" in url for url in reads)
        assert "doc=" not in page.url
        cover.get_by_role("button", name="开始阅读").click()
        expect(page.locator(".document-reader")).to_contain_text("Guide")
        page.get_by_role("button", name="工作台", exact=True).click()
        page.get_by_role("button", name="知识文档", exact=True).click()
        expect(page.locator(".document-reader")).to_contain_text("Guide")
        page.reload()
        expect(page.locator(".document-reader")).to_contain_text("Guide")
        page.locator(".document-advanced-tools summary").click()
        page.get_by_role("button", name="总览", exact=True).click()
        expect(cover).to_be_visible()


def test_studio_previews_document_and_attachment_links_and_restores_reading_position(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    padding = "Extra material for scrolling.\n\n" * 40
    java = "\n".join(f"// Source line {line}" for line in range(1, 240))
    archive = zip_docs([
        ("guide/a.md", "# Alpha\n\n" + padding + "| Citation | Evidence |\n| --- | --- |\n"
         "| [Internal rule](b.md#custom-point) | [Billing source](../outside/rules.xml#L736) |\n"
         "| [Java source](preview.java#L103-L104) | |\n\n" + padding),
        ("guide/b.md", "# Beta\n\nOpening context.\n\n" + padding + "## Charge rule\n\n"
         '<a id="custom-point"></a>\n\nExact linked rule.\n\n' + padding
         + "## Appendix\n\nClosing context."),
        ("guide/c.md", "# Gamma\n\nThird document."),
        ("guide/preview.java", java),
    ])
    pack = test_materials.stage(service, owner, manager, pid, aid, "documents", archive, filename="guide.zip")
    test_materials.activate(service, owner, manager, pid, aid, [pack])
    catalog = InteractiveKnowledgeService(service).catalog(owner, pid, aid)
    alpha = next(doc["revision_id"] for doc in catalog["documents"] if doc["name"] == "Alpha")
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as p,
        p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 1380, "height": 900})
        downloads = []
        page.on("download", lambda download: downloads.append(download))

        def catalog_with_native_namespaces(route):
            response = route.fetch()
            payload = response.json()
            for doc in payload["data"]["documents"]:
                if doc["name"] in {"Alpha", "Beta"}:
                    doc.update(namespace=doc["name"], native_package_id="shared-original-handbook")
            route.fulfill(response=response, json=payload)

        page.route(lambda url: "/interactive/catalog?" in url, catalog_with_native_namespaces)
        with page.expect_response(lambda response: "/attachments/availability?" in response.url) as availability:
            login(page, url, pid, aid, f"&doc={alpha}&reader=standard")
        assert availability.value.ok, availability.value.status
        assert availability.value.json()["data"]["paths"] == ["preview.java"]
        header = page.locator(".contextbar")
        overview = header.get_by_role("button", name="总览", exact=True)
        go_back = header.get_by_role("button", name="返回引用", exact=True)
        reader = page.locator(".document-reader")
        expect(overview).to_be_visible()
        source = reader.get_by_text("Billing source", exact=True)
        expect(source).to_be_visible()
        expect(source).to_have_css("text-decoration-line", "none")
        expect(reader.get_by_role("button", name="Billing source", exact=True)).to_have_count(0)
        expect(reader.get_by_role("link", name="Billing source", exact=True)).to_have_count(0)
        attachment = page.get_by_role("dialog", name="附件预览")
        origin_url = page.url
        source.click()
        expect(attachment).to_have_count(0)
        assert page.url == origin_url
        reader.get_by_role("button", name="Java source", exact=True).click()
        highlighted = attachment.locator("mark")
        expect(highlighted).to_have_text("// Source line 103 // Source line 104")
        expect(highlighted).to_be_in_viewport()
        assert attachment.locator("pre").inner_text() == java
        expect(attachment.get_by_role("link", name="下载附件", exact=True)).to_be_visible()
        attachment.get_by_role("button", name="返回文档", exact=True).click()

        link = reader.get_by_role("link", name="Internal rule", exact=True)
        link.click()
        preview = page.get_by_role("dialog", name="引用预览", exact=True)
        expect(preview.get_by_text("Exact linked rule.", exact=True)).to_be_in_viewport()
        expect(preview.get_by_text("Beta / Charge rule", exact=True)).to_be_visible()
        assert page.url == origin_url
        assert not downloads
        origin_top = reader.evaluate("element => element.scrollTop")
        assert origin_top > 300
        preview.get_by_role("button", name="关闭", exact=True).click()
        expect(link).to_be_focused()
        expect(go_back).to_have_count(0)
        link.click()
        preview.get_by_role("button", name="打开原文章节", exact=True).click()
        expect(reader.locator("#user-content-custom-point")).to_have_count(1)
        expect(reader.get_by_text("Exact linked rule.", exact=True)).to_be_in_viewport()
        expect(reader.get_by_role("heading", name="Beta", exact=True).first).to_be_visible()
        go_back.click()
        expect(page).to_have_url(origin_url)
        expect(link).to_be_in_viewport()
        page.wait_for_function(
            "(top) => Math.abs(document.querySelector('.document-reader').scrollTop - top) <= 2", arg=origin_top,
        )

        footer = reader.get_by_role("navigation", name="文章翻页")
        next_page = footer.get_by_role("button", name="下一篇 Beta")
        expect(next_page).to_be_visible()
        for width in (1440, 390):
            page.set_viewport_size({"width": width, "height": 900})
            assert next_page.evaluate("""button => {
                const { x, width } = button.getBoundingClientRect();
                return [...button.children].every(child => {
                    const bounds = child.getBoundingClientRect();
                    return Math.abs(bounds.x + bounds.width / 2 - x - width / 2) <= 1;
                });
            }""")
        page.set_viewport_size({"width": 1440, "height": 900})
        next_page.click()
        expect(reader.get_by_role("heading", name="Beta", exact=True).first).to_be_visible()

        def check_back_to_top(scroll_root, selector):
            expect(page.locator(".navigation-feedback")).to_have_attribute("data-phase", "located")
            back_to_top = page.get_by_role("button", name="回到顶部", exact=True)
            expect(back_to_top).to_be_visible()
            expect(back_to_top).to_have_text("")
            expect(scroll_root.get_by_role("navigation", name="文章翻页").get_by_role(
                "button", name="回到顶部", exact=True
            )).to_have_count(0)
            position = back_to_top.bounding_box()
            assert position is not None
            assistant = page.locator(".assistant-launcher").bounding_box()
            assert assistant is not None and position["y"] + position["height"] <= assistant["y"]
            assert 0 <= page.viewport_size["width"] - position["x"] - position["width"] < 40
            scroll_root.evaluate("element => element.scrollTo({ top: 700, behavior: 'instant' })")
            assert scroll_root.evaluate("element => element.scrollTop") >= 600
            assert back_to_top.bounding_box() == position
            back_to_top.press("Enter")
            page.wait_for_function("(selector) => document.querySelector(selector).scrollTop === 0", arg=selector)
            expect(scroll_root).to_be_focused()

        check_back_to_top(reader, ".document-reader")
        footer.get_by_role("button", name="上一篇 Alpha").click()
        expect(reader.get_by_role("heading", name="Alpha", exact=True).first).to_be_visible()
        overview.click()
        cover = page.get_by_role("region", name="手册阅读总览")
        expect(cover).to_be_visible()
        more = page.locator(".hb-topbar .document-advanced-tools summary")
        expect(page.get_by_role("button", name="总览", exact=True)).to_be_hidden()
        more.click()
        expect(page.get_by_role("button", name="总览", exact=True)).to_have_count(1)
        page.keyboard.press("Escape")
        expect(more).to_be_focused()
        expect(page.get_by_role("button", name="回到顶部", exact=True)).to_have_count(0)
        page.set_viewport_size({"width": 390, "height": 844})
        page.emulate_media(reduced_motion="reduce")
        cover.get_by_role("button", name="开始阅读").click()
        expect(reader.get_by_role("heading", name="Alpha", exact=True).first).to_be_visible()
        check_back_to_top(page.locator(".hb-main"), ".hb-main")
        assert not downloads


def test_attachment_availability_respects_exact_versions_and_source_permissions(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    pack = test_materials.stage(service, owner, manager, pid, aid, "documents", zip_docs([
        ("guide.md", "# Guide\n\nThe attachments document the implementation."),
        ("public.java", "// visible"),
        ("restricted.java", "// source readers only"),
    ]), filename="guide.zip")
    test_materials.activate(service, owner, manager, pid, aid, [pack])
    links = InteractiveKnowledgeService(service)
    catalog = links.catalog(owner, pid, aid)
    doc = catalog["documents"][0]
    with service.db() as session:
        asset = session.scalar(select(Artifact).where(
            Artifact.project_id == pid, Artifact.relative_path == "documents/restricted.java"
        ))
        asset.sensitivity = "confidential"
    release = manager.checkpoint(owner, pid, aid, "Saved attachments", uid())
    endpoint = f"/api/v1/documents/{doc['id']}/revisions/{doc['revision_id']}/attachments/availability"
    readers = {
        name: {"Authorization": "Bearer " + service.create_token(owner, pid, {
            "name": name, "scopes": scopes
        })["token"]}
        for name, scopes in (
            ("Viewer", ["knowledge:read"]),
            ("Source reader", ["knowledge:read", "source:read"]),
            ("Editor", ["knowledge:read", "knowledge:edit"]),
        )
    }
    paths = {"paths": ["missing.md", "public.java", "restricted.java", "../../restricted.java", "public.java"]}
    draft = {"analysis_set_id": aid, "selection_version": catalog["selection_version"]}
    assert web.post(endpoint, params=draft, json=paths).status_code == 401
    assert web.post(endpoint, params=draft, json=paths, headers=readers["Viewer"]).status_code == 403
    saved_version = {"release_id": release["id"]}
    visible = web.post(endpoint, params=saved_version, json=paths, headers=readers["Viewer"])
    assert visible.is_success, visible.text
    assert visible.json()["data"]["paths"] == ["public.java"]
    full = web.post(endpoint, params=saved_version, json=paths, headers=readers["Source reader"])
    assert full.is_success, full.text
    assert full.json()["data"]["paths"] == ["public.java", "restricted.java"]
    stale = web.post(endpoint, params={**draft, "selection_version": catalog["selection_version"] + 100}, json=paths,
                     headers=readers["Editor"])
    assert stale.status_code == 412
    assert web.post(endpoint, params=draft, json={"paths": ["public.java"] * 129}, headers=readers["Editor"]).status_code == 422


def test_presentation_is_versioned_without_rewriting_document_or_source(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Rules\n\nExact original text.")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    links = InteractiveKnowledgeService(service)
    before = links.catalog(owner, pid, aid)
    settings = PresentationService(service)
    original = settings.get(owner, pid, aid)
    assert original["settings"]["mode"] == "auto"
    changed = settings.update(
        owner, pid, PresentationInput(analysis_set_id=aid, mode="handbook"), str(original["selection_version"]), uid()
    )
    frozen = manager.checkpoint(owner, pid, aid, "Handbook version", uid())
    assert frozen["manifest"]["document_presentation"]["mode"] == "handbook"
    assert links.catalog(owner, pid, aid)["documents"] == before["documents"]
    assert links.catalog(owner, pid, aid)["packages"] == before["packages"]
    settings.update(
        owner, pid, PresentationInput(analysis_set_id=aid, mode="standard"), str(changed["selection_version"]), uid()
    )
    assert settings.get(owner, pid, release_id=frozen["id"])["settings"]["mode"] == "handbook"
    restored = manager.restore(
        owner,
        pid,
        RestoreMaterialVersion(analysis_set_id=aid, release_id=frozen["id"]),
        str(settings.get(owner, pid, aid)["selection_version"]),
        uid(),
    )
    assert settings.get(owner, pid, restored["analysis_set_id"])["settings"]["mode"] == "handbook"
    with pytest.raises(DomainError):
        settings.update(
            owner,
            pid,
            PresentationInput(analysis_set_id=frozen["manifest"]["analysis_set_id"], mode="standard"),
            "0",
            uid(),
        )


def test_presentation_access_idempotency_conflict_and_http_schema(materials):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    other, other_aid = projects[1]
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", "# Reader\n\nVisible content.")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    shared = PresentationService(service)
    initial = shared.get(owner, pid, aid)
    form = PresentationInput(analysis_set_id=aid, mode="handbook")
    key = uid()
    first = shared.update(owner, pid, form, str(initial["selection_version"]), key)
    assert shared.update(owner, pid, form, str(initial["selection_version"]), key) == first
    with pytest.raises(DomainError, match="变化"):
        shared.update(
            owner,
            pid,
            PresentationInput(analysis_set_id=aid, mode="standard"),
            str(initial["selection_version"]),
            uid(),
        )
    with pytest.raises(DomainError):
        shared.update(owner, pid, PresentationInput(analysis_set_id=other_aid, mode="handbook"), "1", uid())
    assert shared.get(owner, other, other_aid)["settings"]["mode"] == "auto"
    credential = service.create_token(owner, pid, {"name": "Reader", "scopes": ["knowledge:read"]})
    limited = service.authenticate(credential["token"], "token")
    with pytest.raises(DomainError):
        shared.get(limited, pid, aid)
    frozen = test_materials.MaterialService(service).checkpoint(owner, pid, aid, "Reader version", uid())
    assert shared.get(limited, pid, release_id=frozen["id"])["settings"]["mode"] == "handbook"
    with pytest.raises(DomainError):
        shared.update(limited, pid, form, str(first["selection_version"]), uid())
    assert web.post("/api/v1/auth/login", json={"username": "owner", "password": "owner"}).status_code == 200
    assert (
        web.get(f"/api/v3/projects/{pid}/document-presentation?analysis_set_id={aid}").json()["data"]["settings"][
            "mode"
        ]
        == "handbook"
    )


def test_template_search_uses_exact_visible_chapters_and_rechecks_restrictions(materials):
    _, service, owner, manager, projects = materials
    from vks_api.document_presentation import PresentationSearchInput

    pid, aid = projects[0]
    p = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "documents",
        "# Policy\n\nPublic intro.\n\n## Invoice\n\nneedle-rule invoice fact.",
    )
    test_materials.activate(service, owner, manager, pid, aid, [p])
    shared = PresentationService(service)
    credential = service.create_token(owner, pid, {"name": "Reader", "scopes": ["knowledge:read"]})
    limited = service.authenticate(credential["token"], "token")
    frozen = manager.checkpoint(owner, pid, aid, "Search version", uid())
    result = shared.search(limited, pid, PresentationSearchInput(release_id=frozen["id"], query="needle-rule"))
    assert result and any(item["section"] and "needle-rule" in item["snippet"] for item in result)
    with service.db() as s:
        ids = [item["document"] for item in result]
        for revision in s.scalars(select(Revision).where(Revision.id.in_(ids))):
            s.get(Artifact, revision.artifact_id).sensitivity = "confidential"
    assert shared.search(limited, pid, PresentationSearchInput(release_id=frozen["id"], query="needle-rule")) == []


def test_document_questions_work_without_prototype_and_do_not_create_bindings(materials, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(
        service, owner, manager, pid, aid, "documents", "# 发票规则\n\n开票前核对账单金额与抬头。"
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    links = InteractiveKnowledgeService(service)
    doc = links.catalog(owner, pid, aid)["documents"][0]
    with service.db() as s:
        s.add(
            ModelPolicy(
                id=uid(),
                project_id=pid,
                settings=PolicyInput(enabled=True, allow_external=True, model_id="synthetic").model_dump(),
            )
        )
    calls = []

    def model(_config, body):
        payload = json.loads(body["input"][1]["content"])
        calls.append(payload)
        return test_assistant.response(payload["chapters"][0]["revision_id"])

    monkeypatch.setattr(ai_gateway, "request_model", model)
    auth = web.post("/api/v1/auth/login", json={"username": "owner", "password": "owner"}).json()["data"]
    body = {
        "analysis_set_id": aid,
        "package_id": None,
        "document_revision_id": doc["revision_id"],
        "target": {
            "route": "/documents",
            "frame_path": [],
            "selector": "body",
            "label": "发票规则",
            "state": "",
            "open_steps": [],
        },
        "context": {"scope": "module", "page_title": "发票规则"},
        "question": "开票前核对什么？",
        "history": [],
    }
    response = web.post(
        f"/api/v3/projects/{pid}/interactive/questions", json=body, headers={"X-CSRF-Token": auth["csrf_token"]}
    )
    assert response.status_code == 200, response.text
    answer = response.json()["data"]
    assert answer["sections"] and not answer["saved"] and answer["binding_id"] is None
    assert len(calls) == 1 and links.bindings(owner, pid, aid) == []
    body["document_revision_id"] = uid()
    rejected = web.post(
        f"/api/v3/projects/{pid}/interactive/questions", json=body, headers={"X-CSRF-Token": auth["csrf_token"]}
    )
    assert rejected.status_code == 404 and len(calls) == 1
    body["document_revision_id"] = doc["revision_id"]
    body["package_id"] = uid()
    ambiguous = web.post(
        f"/api/v3/projects/{pid}/interactive/questions",
        json=body,
        headers={"X-CSRF-Token": auth["csrf_token"]},
    )
    assert ambiguous.status_code == 422 and len(calls) == 1


def test_document_entry_waits_for_full_catalog(materials, tmp_path, monkeypatch):
    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    test_materials.install(service, owner, manager, pid, aid)
    with (
        native_studio(web.app, tmp_path, monkeypatch) as url,
        sync_playwright() as p,
        p.chromium.launch(executable_path=chromium_path(p), headless=True) as browser,
    ):
        page = browser.new_page()
        loading = page.get_by_text("正在读取文档目录…", exact=True)
        observed = []

        def fail_first_catalog(route):
            if "prototype_entry=" in route.request.url or observed:
                route.continue_()
                return
            observed.append((
                loading.is_visible(),
                page.get_by_text("当前版本没有可阅读的文档", exact=True).count(),
                page.get_by_text("选择一篇文档开始阅读", exact=True).count(),
            ))
            route.fulfill(status=500, json={"error": {"code": "TEMPORARY", "message": "目录加载失败"}})

        page.route("**/interactive/catalog?*", fail_first_catalog)
        page.goto(url + f"/#project={pid}&analysis={aid}&view=prototype")
        page.get_by_label("密码", exact=True).fill("owner")
        page.get_by_role("button", name="打开交互工作台", exact=True).click()
        page.get_by_role("button", name="知识文档", exact=True).click()
        retry = page.get_by_role("button", name="重新读取文档目录", exact=True)
        expect(retry).to_be_visible()
        assert observed == [(True, 0, 0)]
        retry.click()
        expect(page.get_by_role("region", name="手册阅读总览")).to_be_visible()
        expect(loading).to_have_count(0)
