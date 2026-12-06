"""Measure graph interactions on production Studio using a disposable SQLite project.

Build Studio first, then run with PYTHONPATH=.:services/api:packages/analyzers:
python scripts/benchmark_graph_workspace.py /path/to/isolated-output
"""

import argparse
import asyncio
import json
import os
import platform
import re
import socket
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from io import BytesIO
from math import ceil
from pathlib import Path
from zipfile import ZipFile

import uvicorn
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import event
from vks_api import identity
from vks_api.app import create_app
from vks_api.business_graphs import BusinessGraphService
from vks_api.graph_evolution import GraphEvolution
from vks_api.materials import MaterialService
from vks_api.models import Project
from vks_api.versioning.service import VersionService

from tests.interactive import test_business_graphs, test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.ui.test_frontend_browser import chromium_path
from tests.versioning.test_fixed_library_export import data

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "graph-benchmark-fixture"
ROLES = ("viewer", "editor")
BUDGETS = {"scene": 800, "node": 250, "select_group": 150}
MENU_COUNT = 100
CHAPTER_COUNT = 2000
PROPOSAL_SIZES = [8] * 35 + [20]
FIRST_PAGE_SIZE = 30
SCENES = {"normal": "日常办理", "exception": "例外复核"}


def open_app(directory):
    db_path = directory / "sqlite" / "vks.db"
    os.environ["VKS_BUSINESS_GRAPH_DIR"] = str(db_path.parent / "business-graphs")
    app = create_app(db_path.parent, database_url=f"sqlite:///{db_path}", enable_worker=False)
    app.state.service.catalogue_writes = True
    return app


def quote(index):
    return f"第 {index:04} 项办理时必须核对纸质凭证，并记录核对结果。"


def step_label(index):
    return f"步骤 {index:02} 核对业务资料、复核经办人记录并确认后续处理方式"


def graph_fixture(pid, origin, menu, evidence, index):
    keys = [f"step-{i:02}" for i in range(40)]
    pairs = [(i, i + 1) for i in range(39)]
    pairs += [(i, i + 2) for i in range(38)]
    pairs += [(i + 3, i) for i in range(23)]
    transitions = [
        {
            "key": f"edge-{i:03}", "from_step": keys[start], "to_step": keys[end],
            "kind": "next" if i < 39 else "conditional" if start < end else "check",
            "condition": f"条件 {i:03}，需检查凭证信息和对应的经办记录",
            "outcome": f"处理结果 {i:03}", "evidence_keys": ["fixture"],
        }
        for i, (start, end) in enumerate(pairs)
    ]
    return {
        "schema_version": 1, "project_id": pid, "release_id": origin["id"],
        "manifest_sha256": origin["manifest_sha256"], "graph_key": f"capacity-{index:03}",
        "title": menu["label"], "default_scenario_key": "normal", "evidence_keys": ["fixture"],
        "menu": {**menu, "kind": "menu"},
        "modules": [{"key": "operations", "kind": "menu", "label": menu["label"], "prototype_refs": [menu]}],
        "scenarios": [
            {"key": key, "label": label, "applicability": f"{label}场景范围",
             "start_step": keys[0], "terminal_steps": keys[-1:], "main_path": keys, "step_keys": keys,
             "transition_keys": [edge["key"] for edge in transitions], "evidence_keys": ["fixture"]}
            for key, label in SCENES.items()
        ],
        "steps": [
            {"key": key, "module_key": "operations", "label": step_label(i), "action": f"依据示例文档办理 {i:02}",
             "evidence_keys": ["fixture"]}
            for i, key in enumerate(keys)
        ],
        "transitions": transitions, "data_objects": [], "effects": [], "evidence": [evidence], "gaps": [],
    }


def seed(directory):
    metadata = directory / "fixture.json"
    if metadata.is_file():
        return json.loads(metadata.read_text())
    if (directory / "sqlite").exists():
        raise ValueError("Specify a new benchmark directory or reuse a completed fixture.")
    app = open_app(directory)
    service = app.state.service
    _, owner = service.login(service.bootstrap_token)
    pid = service.create_project(owner, {"key": "graph-capacity", "name": "图谱容量合成项目"}, "project")["id"]
    manager = MaterialService(service)
    aid = manager.open(owner, pid)["analysis_set_id"]
    archive = BytesIO()
    with ZipFile(archive, "w") as package:
        for i in range(MENU_COUNT):
            package.writestr(f"menu-{i:03}.html", f"<title>业务菜单 {i:03}</title><main>合成业务页面</main>")
    prototype = test_materials.stage(
        service, owner, manager, pid, aid, "prototype", archive.getvalue(), filename="menus.zip",
    )
    documents = [
        (f"fixture-{start:04}.md", "\n\n".join(f"## 合成条款 {i:04}\n\n{quote(i)}"
                                              for i in range(start, start + 100)) + "\n")
        for start in range(0, CHAPTER_COUNT, 100)
    ]
    docs = test_materials.stage(
        service, owner, manager, pid, aid, "documents", zip_docs(documents), filename="documents.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [prototype, docs])
    origin = manager.checkpoint(owner, pid, aid, "合成图谱基线", "origin")
    graphs = BusinessGraphService(service)
    evolution = GraphEvolution(graphs)
    with graphs.reading.db() as session:
        choices = evolution._source_scope(session, owner, pid, aid, origin["id"])
        pages = sorted(graphs.previews._html_pages(session, owner, pid, choices, package_key=prototype["package_id"]),
                       key=lambda page: page.page["label"])
        chapters = {
            section.name: (document.id, section.id, section.content_sha256)
            for document, _, section in evolution._sources(session, owner, pid, choices)
        }
    assert len(pages) == MENU_COUNT and len(chapters) == CHAPTER_COUNT, (len(pages), len(chapters))
    did, sid, digest = chapters["合成条款 0000"]
    evidence = {"key": "fixture", "document_revision_id": did, "section_revision_id": sid,
                "content_sha256": digest, "claim": quote(0)}
    versions = VersionService(service)
    versions.save_workspace(owner, pid, {"name": "合成材料基线", "analysis_set_id": aid}, "baseline")
    root = service.data_dir / "business-graphs"
    registry = []
    for index, page in enumerate(pages):
        menu = {key: page.page[key] for key in ("label", "page_ref")}
        menu["package_key"] = prototype["package_id"]
        raw = graph_fixture(pid, origin, menu, evidence, index)
        key = raw["graph_key"]
        path = root / "releases" / origin["id"] / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        test_business_graphs.private_json(path, raw)
        registry.append({"graph_key": key, "menu": raw["menu"], "source_release_id": origin["id"]})
    test_business_graphs.private_json(root / "projects" / f"{pid}.json", {
        "schema_version": 1, "project_id": pid, "menus": registry,
    })
    base = f"/api/v5/projects/{pid}"
    with TestClient(app) as web:
        auth = data(web.post("/api/v1/auth/session", json={"bootstrap_token": service.bootstrap_token}))
        adoption = data(web.get(base + "/graphs/adoption"))
        assert adoption["eligible"] == MENU_COUNT, adoption["eligible"]
        data(web.post(base + "/graphs/adoption", json={"fingerprint": adoption["fingerprint"]},
                      headers={"X-CSRF-Token": auth["csrf_token"], "Idempotency-Key": "adopt"}))
    saved = versions.save_workspace(owner, pid, {"name": "图谱已保存合成版", "analysis_set_id": aid}, "saved")
    for role in ROLES:
        account = identity.create_user(service, owner, {
            "username": role, "display_name": role, "password": PASSWORD,
        })
        with service.Session() as session:
            version = session.get(Project, pid).row_version
        identity.set_member(service, owner, pid, {"user_id": account["id"], "role": role, "status": "active"}, version)

    scope = {"analysis_set_id": aid, "target_release_id": saved["release_id"]}
    url = base + "/graph-evolution"
    with TestClient(app) as web:
        auth = data(web.post("/api/v1/auth/login", json={"username": "editor", "password": PASSWORD}))
        graph_key = registry[0]["graph_key"]
        group_start = 0
        for size in PROPOSAL_SIZES:
            changes = []
            for i in range(group_start, group_start + size):
                did, sid, _ = chapters[f"合成条款 {i:04}"]
                source = data(web.get(f"{url}/sources/{did}/{sid}", params=scope))
                start = source["text"].index(quote(i))
                changes.append({
                    "kind": "rule", "scenario_key": "normal", "step_key": f"step-{(i - group_start):02}",
                    "condition": f"第 {i:04} 项办理",
                    "source": {"document_revision_id": did, "section_revision_id": sid,
                               "start": start, "end": start + len(quote(i)), "quote": quote(i)},
                })
            response = web.post(f"{url}/proposals", json={**scope, "graph_key": graph_key, "changes": changes},
                                headers={"X-CSRF-Token": auth["csrf_token"], "Idempotency-Key": f"groups-{group_start}"})
            assert response.status_code == 201, response.text
            assert len(response.json()["data"]["groups"]) == size
            group_start += size
    fixture = {"project": pid, "analysis": aid, "release": saved["release_id"],
               "menu": registry[0]["menu"]["label"], "graph": graph_key}
    metadata.write_text(json.dumps(fixture, ensure_ascii=False))
    return fixture


def serve(directory, port_file):
    app = open_app(directory)
    request_sql = ContextVar("request_sql", default=None)
    engine = app.state.service.engine

    @event.listens_for(engine, "before_cursor_execute")
    def start_cursor(_conn, _cursor, _statement, _params, context, _many):
        if request_sql.get() is not None:
            context.benchmark_start = time.perf_counter()

    @event.listens_for(engine, "after_cursor_execute")
    def finish_cursor(_conn, _cursor, _statement, _params, context, _many):
        if (details := request_sql.get()) is not None and hasattr(context, "benchmark_start"):
            details["count"] += 1
            details["ms"] += (time.perf_counter() - context.benchmark_start) * 1000

    @app.middleware("http")
    async def time_sql(request, call_next):
        if not request.url.path.startswith("/api/"):
            return await call_next(request)
        details = {"count": 0, "ms": 0}
        token = request_sql.set(details)
        try:
            response = await call_next(request)
        finally:
            request_sql.reset(token)
        response.headers.append("Server-Timing", f'sql;dur={details["ms"]:.2f};desc="{details["count"]}"')
        return response

    app.mount("/", StaticFiles(directory=ROOT / "apps/studio/dist", html=True))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))

        async def report_started():
            async def publish_port():
                while not server.started and not server.should_exit:
                    await asyncio.sleep(0.02)
                if server.started:
                    port_file.write_text(str(sock.getsockname()[1]))

            await asyncio.gather(server.serve(sockets=[sock]), publish_port())

        asyncio.run(report_started())


@contextmanager
def server(directory):
    port_file = directory / "benchmark-port"
    port_file.unlink(missing_ok=True)
    with subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(directory), "--serve", str(port_file)],
                          cwd=ROOT) as process:
        try:
            deadline = time.monotonic() + 30
            while not (port_file.exists() and port_file.stat().st_size) and time.monotonic() < deadline:
                assert process.poll() is None, f"Benchmark server exited with {process.returncode}"
                time.sleep(0.05)
            yield f"http://127.0.0.1:{int(port_file.read_text())}"
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()


INIT_TIMING = """() => {
  performance.setResourceTimingBufferSize(5000);
  window.bench = {longTasks: [], started: null};
  new PerformanceObserver(list => {
    bench.longTasks.push(...list.getEntries().map(e => ({start: e.startTime, duration: e.duration})));
  }).observe({entryTypes: ['longtask']});
  document.addEventListener('click', () => { bench.started ??= performance.now(); }, {capture: true});
}"""


def layout_counts(metrics):
    wanted = {"LayoutCount", "RecalcStyleCount"}
    return {metric["name"]: int(metric["value"]) for metric in metrics.send("Performance.getMetrics")["metrics"]
            if metric["name"] in wanted}


def record(page, button, ready, metrics):
    before = layout_counts(metrics)
    page.evaluate("() => { bench.started = null; }")
    button.click()
    ready()
    timing = page.evaluate("""async () => {
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      const end = performance.now();
      if (bench.started === null) throw new Error('Expected a browser click');
      return {
        ms: end - bench.started,
        network: performance.getEntriesByType('resource').filter(e =>
          e.startTime >= bench.started && e.startTime <= end).map(e => {
            const sql = e.serverTiming.find(entry => entry.name === 'sql');
            return {
              path: new URL(e.name).pathname, status: e.responseStatus, body_bytes: e.encodedBodySize,
              transfer_bytes: e.transferSize, ms: e.duration, sql_count: sql ? Number(sql.description) : null,
              sql_ms: sql?.duration ?? null,
            };
        }),
        long_tasks: bench.longTasks.filter(e => e.start <= end && e.start + e.duration >= bench.started),
      };
    }""")
    timing["layout"] = {name: count - before.get(name, 0) for name, count in layout_counts(metrics).items()}
    return timing


def ready_canvas(page):
    expect(page.locator(".business-graph-loading")).to_have_count(0)
    expect(page.locator(".react-flow [data-node-id]")).to_have_count(40)
    expect(page.locator(".react-flow [data-node-id]").first).to_be_visible()


def directory_entry(page, fixture):
    return page.get_by_role("button", name=f"查看{fixture['menu']}图谱", exact=True)


def open_graph(page, url, fixture, role, metrics):
    page.add_init_script(f"({INIT_TIMING})()")
    scope = f"release={fixture['release']}" if role == "viewer" else f"analysis={fixture['analysis']}"
    page.goto(url + f"/#project={fixture['project']}&{scope}&view=business-graphs")
    page.get_by_label("登录名", exact=True).fill(role)
    page.get_by_label("密码", exact=True).fill(PASSWORD)
    directory = directory_entry(page, fixture)
    directory_result = record(
        page, page.get_by_role("button", name=re.compile("^打开(交互工作台|工作空间)$")),
        lambda: expect(directory).to_be_visible(), metrics,
    )
    module_result = record(page, directory, lambda: ready_canvas(page), metrics)
    return {"directory_from_login": directory_result, "open_module": module_result}


def exercise(page, index, metrics):
    scenario, target = (("exception", 1), ("normal", 0))[index % 2]
    scene = page.get_by_role("button", name=SCENES[scenario], exact=True)

    def show_scene():
        expect(scene).to_have_attribute("aria-pressed", "true")
        expect(page).to_have_url(re.compile(r"scenario=" + scenario))
        ready_canvas(page)

    scene_result = record(page, scene, show_scene, metrics)
    node = page.locator(f".react-flow [data-node-id='step:step-{target:02}']")
    panel = page.get_by_role("complementary", name="选中项详情")
    detail = panel.get_by_role("heading", name=step_label(target), exact=True)
    node_result = record(page, node, lambda: expect(detail).to_be_visible(), metrics)
    return {"scene": scene_result, "node": node_result}


def revisit(page, fixture, metrics):
    directory = directory_entry(page, fixture)
    nav = page.get_by_role("navigation", name="项目工作区")
    open_directory = nav.get_by_role("button", name="关联图谱目录", exact=True)
    directory_result = record(page, open_directory, lambda: expect(directory).to_be_visible(), metrics)
    module_result = record(page, directory, lambda: ready_canvas(page), metrics)
    return {"return_to_directory": directory_result, "open_module": module_result}


def open_proposal(page, metrics):
    page.get_by_role("button", name="分析资料变化", exact=True).click()
    dialog = page.get_by_role("dialog", name="分析资料变化")
    saved = dialog.get_by_role("button", name="已保存候选", exact=True)
    candidates = dialog.locator(".graph-evolution-pending button").filter(has_text="已应用")
    first = record(page, saved, lambda: expect(candidates).to_have_count(FIRST_PAGE_SIZE, timeout=15_000), metrics)
    more = dialog.get_by_role("button", name="加载更多候选", exact=True)
    next_page = record(page, more, lambda: expect(candidates).to_have_count(len(PROPOSAL_SIZES)), metrics)
    expect(more).to_have_count(0)
    count = PROPOSAL_SIZES[-1]
    selected = dialog.get_by_text(f"选择 {count} / {count} 组", exact=True)
    preview = record(page, candidates.first, lambda: expect(selected).to_be_visible(), metrics)
    return dialog, {"list_candidates": first, "load_more_candidates": next_page, "open_candidate": preview}


def select_group(page, dialog, index, metrics):
    selector = dialog.locator(".graph-evolution-group input").first
    count = PROPOSAL_SIZES[-1]
    selected = count - 1 if index % 2 == 0 else count

    def ready():
        expect(dialog.get_by_text(f"选择 {selected} / {count} 组", exact=True)).to_be_visible()
        expect(dialog.get_by_text("拟应用内容", exact=True)).to_be_visible()

    return {"select_group": record(page, selector, ready, metrics)}


def capture(browser, url, fixture, role, warmups, samples, *, revisit_directory=False, trace_path=None):
    with browser.new_context(viewport={"width": 1440, "height": 960}) as context:
        if trace_path:
            context.tracing.start(screenshots=True, snapshots=True)
        page = context.new_page()
        page.set_default_timeout(12_000)
        metrics = context.new_cdp_session(page)
        metrics.send("Performance.enable")
        entry = open_graph(page, url, fixture, role, metrics)
        scenarios = []
        for i in range(warmups + samples):
            row = exercise(page, i, metrics)
            if i >= warmups:
                scenarios.append(row)
        if revisit_directory:
            for i in range(warmups + samples):
                row = revisit(page, fixture, metrics)
                if i >= warmups:
                    scenarios[i - warmups].update(row)
        if role == "editor":
            dialog, candidate = open_proposal(page, metrics)
            entry.update(candidate)
            for i in range(warmups + samples):
                row = select_group(page, dialog, i, metrics)
                if i >= warmups:
                    scenarios[i - warmups].update(row)
        if trace_path:
            context.tracing.stop(path=trace_path)
        return entry, scenarios



def verify_dense_layout(browser, url, fixture, output):
    with browser.new_context(viewport={"width": 1440, "height": 960}) as context:
        context.tracing.start(screenshots=True, snapshots=True)
        page = context.new_page()
        metrics = context.new_cdp_session(page)
        metrics.send("Performance.enable")
        open_graph(page, url, fixture, "editor", metrics)
        exercise(page, 0, metrics)
        selected = page.locator(".react-flow [data-node-id='step:step-01']")
        expect(selected).to_have_attribute("aria-pressed", "true")
        assert selected.locator("strong").text_content() == step_label(1)
        pane = page.locator(".react-flow__pane")
        viewport = page.locator(".react-flow__viewport")
        transform = viewport.evaluate("node => node.style.transform")
        route = page.url
        for dx, dy in [(52, 32), (-36, 22)]:
            point = pane.evaluate("""node => {
              const box = node.getBoundingClientRect();
              for (const dx of [.18, .42, .58, .76]) for (const dy of [.22, .48, .64]) {
                const x = box.left + box.width * dx, y = box.top + box.height * dy;
                if (document.elementFromPoint(x, y) === node) return [x, y];
              }
              return null;
            }""")
            assert point, "Expected a draggable point on the canvas"
            x, y = point
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(x + dx, y + dy, steps=5)
            page.mouse.up()
            page.wait_for_function(
                "transform => document.querySelector('.react-flow__viewport').style.transform !== transform",
                arg=transform,
            )
            transform = viewport.evaluate("node => node.style.transform")
            assert page.url == route
            expect(selected).to_have_attribute("aria-pressed", "true")

        locate = page.get_by_role("button", name="定位选中项", exact=True)
        locate.press("Enter")
        expect(locate).to_be_focused()
        expect(selected).to_have_attribute("aria-pressed", "true")
        expect(page).to_have_url(route)
        page.set_viewport_size({"width": 390, "height": 844})
        main_path = page.get_by_role("list", name="主路径", exact=True)
        expect(main_path.locator(".business-graph-node")).to_have_count(40)
        actual = main_path.locator(".business-graph-node b").all_text_contents()
        assert actual == [step_label(i) for i in range(40)]
        expect(main_path.locator(".business-graph-node").nth(1)).to_have_attribute("aria-pressed", "true")
        assert main_path.evaluate("node => node.scrollWidth <= node.clientWidth + 1")
        context.tracing.stop(path=output / "dense-layout-playwright.zip")
    print("Dense desktop and 390px layout verified", flush=True)


def aggregate(rows):
    grouped = defaultdict(list)
    for row in rows:
        for name, result in row.items():
            grouped[name].append(result)
    summary = {}
    for name, records in grouped.items():
        elapsed = sorted(row["ms"] for row in records)
        network = [request for row in records for request in row["network"]]
        sql = [request for request in network if request["sql_count"] is not None]
        tasks = [task["duration"] for row in records for task in row["long_tasks"]]
        summary[name] = {
            "samples": len(elapsed), "p50_ms": round(elapsed[ceil(.50 * len(elapsed)) - 1], 2),
            "p95_ms": round(elapsed[ceil(.95 * len(elapsed)) - 1], 2), "max_ms": round(elapsed[-1], 2),
            "budget_ms": BUDGETS.get(name), "requests": len(network),
            "non_success_requests": [row for row in network if row["status"] >= 400],
            "body_bytes": sum(row["body_bytes"] for row in network),
            "transfer_bytes": sum(row["transfer_bytes"] for row in network),
            "sql_instrumented_requests": len(sql), "sql_count": sum(row["sql_count"] for row in sql),
            "sql_ms": round(sum(row["sql_ms"] for row in sql), 2),
            "long_tasks": len(tasks), "longest_task_ms": max(tasks, default=0),
            "layout_count": sum(row["layout"].get("LayoutCount", 0) for row in records),
            "style_recalculation_count": sum(row["layout"].get("RecalcStyleCount", 0) for row in records),
        }
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--seed-only", action="store_true")
    parser.add_argument("--layout-only", action="store_true")
    parser.add_argument("--serve", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--warmups", type=int, default=5)
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--cold", type=int, default=3)
    args = parser.parse_args()
    directory = args.output.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    if args.serve:
        serve(directory, args.serve)
        return
    fixture = seed(directory)
    print("Fixture ready", flush=True)
    if args.seed_only:
        return
    if args.samples < 1 or args.cold < 1 or args.warmups < 0:
        parser.error("samples and cold must be positive and warmups must be nonnegative")
    results = {
        "host": platform.platform(), "cpus": os.cpu_count(), "database": "SQLite",
        "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "working_tree": subprocess.check_output(["git", "status", "--short"], cwd=ROOT, text=True).splitlines(),
        "fixture": {"menus": MENU_COUNT, "chapters": CHAPTER_COUNT, "steps": 40, "transitions": 100,
                    "pending_groups": sum(PROPOSAL_SIZES), "scenario": fixture["graph"]},
        "warmups": args.warmups, "samples_per_role": args.samples, "cold_restarts_per_role": args.cold, "roles": {},
    }
    with sync_playwright() as playwright:
        executable = chromium_path(playwright)
        with playwright.chromium.launch(executable_path=executable, headless=True) as browser:
            results["chromium"] = browser.version
            if args.layout_only:
                with server(directory) as url:
                    verify_dense_layout(browser, url, fixture, directory)
                return
            for role in ROLES:
                cold_rows = []
                for _ in range(args.cold):
                    with server(directory) as url:
                        entry, [first] = capture(browser, url, fixture, role, 0, 1)
                    cold_rows.append({**entry, **first})
                print(f"{role} cold complete", flush=True)
                with server(directory) as url:
                    _, hot_rows = capture(
                        browser, url, fixture, role, args.warmups, args.samples, revisit_directory=True,
                    )
                    capture(browser, url, fixture, role, 0, 1, trace_path=directory / f"{role}-playwright.zip")
                results["roles"][role] = {"cold": aggregate(cold_rows), "hot": aggregate(hot_rows),
                                          "cold_samples": cold_rows, "hot_samples": hot_rows}
                print(f"{role} hot complete", flush=True)
    (directory / "result.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print(directory / "result.json")


if __name__ == "__main__":
    main()
