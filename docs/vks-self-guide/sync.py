"""Rebuild and synchronize the managed VKS manual in the local Studio."""

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import httpx
from pack import PROTOTYPE, ROOT, build


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def fingerprint(data):
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Studio:
    def __init__(self, url, folder):
        address = urlsplit(url)
        if address.hostname not in {"127.0.0.1", "localhost"} or address.path.rstrip("/") or address.query:
            raise ValueError("同步地址必须是此 Mac 的 Studio 根地址")
        self.http = httpx.Client(base_url=url, trust_env=False, timeout=135)
        self.folder = folder
        response = self.http.get("/api/v1/ready")
        response.raise_for_status()
        instance = response.json()["instance_id"]
        expected = sha256((folder / "connector-instance-id").read_text().strip().encode()).hexdigest()
        if instance != expected:
            raise ValueError("Studio 返回的实例与指定数据目录不一致")

    @contextmanager
    def session(self):
        data = self.call(
            "POST", "/api/v1/auth/session", {"bootstrap_token": (self.folder / "bootstrap-token").read_text().strip()}
        )
        self.http.headers.update({"X-CSRF-Token": data["csrf_token"], "Origin": str(self.http.base_url).rstrip("/")})
        try:
            yield self
        finally:
            try:
                self.call("DELETE", "/api/v1/auth/session")
            finally:
                self.http.close()

    def call(self, method, path, body=None, *, version=None, key=None, content=None, extra=None):
        headers = dict(extra or {})
        if method not in {"GET", "HEAD"}:
            headers["Idempotency-Key"] = key or uuid4().hex
        if version is not None:
            headers["If-Match"] = f'"{version}"'
        response = self.http.request(method, path, json=body, content=content, headers=headers)
        if not response.is_success:
            try:
                error = response.json()["error"]
            except (ValueError, KeyError, TypeError):
                error = {"code": "HTTP_" + str(response.status_code), "message": "Studio 请求失败"}
            raise RuntimeError(error.get("code", "VKS_REQUEST_FAILED"), error.get("message", path))
        return response.json()["data"]

    def upload(self, project, path):
        raw = path.read_bytes()
        result = self.call(
            "POST",
            project + "/upload-sessions",
            {
                "filename": path.name,
                "size_bytes": len(raw),
                "sha256": sha256(raw).hexdigest(),
                "media_type": "application/zip",
            },
        )
        target = urlsplit(result["upload_url"])
        self.call("PUT", target.path, content=raw, extra={"Content-Type": "application/zip"})
        return result["artifact_id"]


def resolved_docs(call, catalog):
    return {
        row["path"]: (row, call("GET", f"/api/v1/documents/{row['id']}/revisions/{row['revision_id']}"))
        for row in catalog["documents"]
    }


def chapter(docs, file, heading):
    document, body = docs[file]
    matches = [row for row in body["sections"] if row["name"] == heading]
    if len(matches) != 1:
        raise ValueError(f"{file} 的章节标题须唯一：{heading}")
    return document, matches[0]


def graph_for_plan(plan, release, menu, pid, docs):
    main_path = [row[0] for row in plan["steps"]]
    all_steps = plan["steps"] + plan.get("branch_steps", [])
    normal = {
        "key": "normal",
        "label": "常规路径",
        "applicability": "有权访问当前项目资料",
        "path": main_path,
    }
    main_pairs = set(pairwise(main_path))
    decisions = {(row["from"], row["to"]): row for row in plan.get("decisions", [])}
    transitions = {}
    scenarios = []
    for route in [normal, *plan.get("cases", [])]:
        path = route["path"]
        route_edges = []
        for start, finish in pairwise(path):
            pair = (start, finish)
            decision = decisions.get(pair)
            if pair not in main_pairs and not decision:
                raise ValueError(f"{plan['key']} 的分支 {start} → {finish} 缺少判断条件")
            edge = transitions.setdefault(pair, {
                "key": f"to_{finish}" if pair in main_pairs else f"{start}_to_{finish}",
                "from_step": start,
                "to_step": finish,
                "kind": "conditional" if decision else "next",
                "condition": decision["condition"] if decision else "上一步核对完成",
                "outcome": decision["outcome"] if decision else "进入下一步",
                "evidence_keys": [start, finish],
            })
            route_edges.append(edge["key"])
        scenarios.append({
            **{key: route[key] for key in ("key", "label", "applicability")},
            "start_step": path[0],
            "main_path": path,
            "step_keys": path,
            "terminal_steps": path[-1:],
            "transition_keys": route_edges,
            "evidence_keys": path,
        })
    if decisions.keys() - transitions.keys():
        raise ValueError(f"{plan['key']} 有未使用的分支条件")
    graph = {
        "schema_version": 1,
        "graph_key": plan["key"],
        "title": plan["title"],
        "default_scenario_key": "normal",
        "evidence_keys": main_path,
        "modules": [
            {
                "key": "studio",
                "label": menu["label"],
                "kind": "menu",
                "prototype_refs": [{key: menu[key] for key in ("package_key", "page_ref", "label")}],
            }
        ],
        "steps": [
            {"key": key, "module_key": "studio", "label": label, "action": action, "evidence_keys": [key]}
            for key, label, action, _, _ in all_steps
        ],
        "transitions": list(transitions.values()),
        "scenarios": scenarios,
        "data_objects": [],
        "effects": [],
        "gaps": [],
        "evidence": [
            {"key": key, "claim": action, "document": file, "section": title}
            for key, _, action, file, title in all_steps
        ],
    }
    for item in graph["evidence"]:
        document, section = chapter(docs, item.pop("document"), item.pop("section"))
        item.update(
            document_revision_id=document["revision_id"],
            section_revision_id=section["revision_id"],
            content_sha256=section["content_sha256"],
        )
    graph.update(project_id=pid, release_id=release["id"], manifest_sha256=release["manifest_sha256"], menu=menu)
    return graph


def registered_menu(call, prefix, key, release, page_menu):
    """A renamed prototype page may still have its former label in a pinned graph."""
    context = call("GET", f"{prefix}/business-graphs/{key}/authoring?release_id={release['id']}")
    menu = context["menu"]
    if (context["graph_key"] != key or context["release_id"] != release["id"]
            or context["manifest_sha256"] != release["manifest_sha256"]
            or any(menu[field] != page_menu[field] for field in ("kind", "package_key", "page_ref"))):
        raise RuntimeError(f"保存版登记的图谱菜单与原型页面不一致：{key}")
    return menu


def sync_graphs(studio, graph_dir, prefix, pid, release, pages, docs, plans, *, finish_version=None):
    call = studio.call
    folder = graph_dir / "projects"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{pid}.json"
    registry = read_json(path) if path.exists() else {"schema_version": 1, "project_id": pid, "menus": []}
    if registry["project_id"] != pid:
        raise ValueError("图谱目录的项目标识不匹配")
    # The former sample receipt graph remains readable by its historical release.
    # Its menu entry is retired from this operational manual.
    rows = {row["graph_key"]: row for row in registry["menus"] if row["graph_key"] != "receipt-amendment"}
    graphs = []
    for plan in plans:
        page = pages[plan["menu"]]
        menu = {**{key: page[key] for key in ("label", "page_ref")}, "kind": "menu", "package_key": page["package_key"]}
        old = rows.get(plan["key"])
        if old is None or old["menu"] != menu:
            row = {"graph_key": plan["key"], "menu": menu, "source_release_id": release["id"]}
            if old and old.get("source_release_id"):
                row.update(
                    source_release_id=old["source_release_id"],
                    source_page_ref=old.get("source_page_ref", old["menu"]["page_ref"]),
                )
            rows[plan["key"]] = row
        if finish_version is not None and old is not None:
            menu = registered_menu(call, prefix, plan["key"], release, menu)
        graphs.append(graph_for_plan(plan, release, menu, pid, docs))
    updated = {**registry, "menus": list(rows.values())}
    if updated != registry:
        with NamedTemporaryFile("w", encoding="utf-8", dir=folder, delete=False) as temporary:
            json.dump(updated, temporary, ensure_ascii=False)
        Path(temporary.name).replace(path)
    body = {"release_id": release["id"], "graphs": graphs}
    preview = call("POST", prefix + "/business-graphs/import/preview", body)
    call("POST", prefix + "/business-graphs/import/confirm", {**body, "batch_digest": preview["batch_digest"]})
    if finish_version is not None:
        release = finish_version()
    overview = call("GET", prefix + "/business-graphs/gaps/overview?release_id=" + release["id"])
    listed = {row["graph_key"]: {scenario["key"] for scenario in row["scenarios"]}
              for row in overview["modules"] if row["has_graph"]}
    for graph in graphs:
        graph_key = graph["graph_key"]
        if listed.get(graph_key) != {scenario["key"] for scenario in graph["scenarios"]}:
            raise RuntimeError(f"固定版图谱场景回读不完整：{graph_key}")
        edges = {edge["key"]: edge for edge in graph["transitions"]}
        for scenario in graph["scenarios"]:
            key = scenario["key"]
            result = call(
                "GET",
                prefix + f"/business-graphs/{graph_key}/scenarios/{key}?release_id=" + release["id"],
            )
            expected_edges = {edge_key: edges[edge_key] for edge_key in scenario["transition_keys"]}
            if result["main_path"] != scenario["main_path"] or (
                {edge["key"]: edge for edge in result["transitions"]} != expected_edges
            ):
                raise RuntimeError(f"固定版图谱场景与已验收路径不符：{graph_key}/{key}")
    return overview, release


def sync_views(call, knowledge, aid, views):
    schema = call("GET", knowledge + f"/schema?analysis_set_id={aid}")
    fields = {"props." + row["key"]: "property:" + row["property_id"] for row in schema["properties"]}
    current = {row["name"]: row for row in call("GET", knowledge + f"/views?analysis_set_id={aid}")["items"]}
    results = []
    for spec in views:
        filters = [
            {"field": fields[spec["field"]], "op": "eq", "value": value}
            for value in spec.get("values", [spec.get("value")])
        ]
        chosen = filters[0] if len(filters) == 1 else {"or": filters}
        old = current.get(spec["name"])
        form = {
            "name": spec["name"],
            "visibility": "project",
            "workspace": {"analysis_set_id": aid},
            "definition": {"object_kind": "document", "filter": chosen},
        }
        if not old or old["definition"]["filter"] != chosen:
            if old:
                form.update(view_id=old["view_id"], row_version=old["row_version"])
            old = call("POST", knowledge + "/views", form)
        results.append({"view_id": old["view_id"], "row_version": old["row_version"], "name": spec["name"]})
    return results


def bind_targets(call, path, scope, package, docs, controls, modules, pages):
    live = call("GET", path + "/bindings" + scope)
    existing = {
        (row["target"]["route"], row["target"]["selector"]): row for row in live if row["package_id"] == package["id"]
    }
    choices = {row["page"]: pages[row["page"]]["label"] for row in modules}
    selections = [(row, row["label"], "#" + row["control_id"]) for row in controls]
    selections.extend((row, choices[row["page"]], "body") for row in modules)
    version = call("GET", path + "/catalog" + scope)["selection_version"]
    for row, label, selector in selections:
        route = "/" + row["page"]
        target = {"route": route, "frame_path": ["actualPage"], "selector": selector, "label": label}
        _, section = chapter(docs, row["document"], row["section"])
        previous = existing.get((route, selector))
        if previous and (previous["excluded"] or previous["validity_status"] == "valid" and previous["sections"]):
            continue
        point = {"title": label, "summary": "操作、适用条件与原文见「" + row["section"] + "」。[1]"}
        form = {
            "analysis_set_id": scope.split("=", 1)[1],
            "package_id": package["id"],
            "target": target,
            "point": point,
            "section_revision_ids": [section["revision_id"]],
        }
        if previous:
            form.update(
                binding_id=previous["id"],
                binding_version=previous["binding_version"],
                point_revision_id=previous["point_revision_id"],
                point={"title": previous["title"], "summary": previous["summary"]},
            )
        result = call("POST", path + "/bindings", form, version=version)
        version = result["selection_version"]
    live = call("GET", path + "/bindings" + scope)
    indexed = {
        (row["target"]["route"], row["target"]["selector"]): row for row in live if row["package_id"] == package["id"]
    }
    expected = [(indexed.get(("/" + row["page"], selector)), label) for row, label, selector in selections]
    if any(row is None or row["validity_status"] != "valid" and not row["excluded"] for row, _ in expected):
        raise RuntimeError("部分声明入口未完成准确关联")
    return [row for row, _ in expected if not row["excluded"]]


def explanation_targets(bindings, limit):
    return sorted(bindings, key=lambda row: row["target"]["selector"] != "body")[:limit]


def review_evidence(call, path, aid, bindings, limit, docs, journal, prior_id):
    targets = explanation_targets(bindings, limit)
    if not targets:
        return docs, bindings
    scope = "?analysis_set_id=" + aid
    version = call("GET", path + "/catalog" + scope)["selection_version"]
    payload = {"analysis_set_id": aid, "binding_ids": [row["id"] for row in targets]}
    try:
        result = call("POST", path + "/explanation-batches/renew-evidence", payload, version=version)
    except RuntimeError as error:
        if error.args[0] not in {"VKS_MODEL_NOT_CONFIGURED", "VKS_CHATGPT_RECONNECT"}:
            raise
        return docs, bindings
    if not result["added"]:
        return docs, bindings
    additions = result["documents"]
    if additions:
        # A failed later graph or version save can resume with precisely this receipt.
        receipt = {"analysis": aid, "prior": prior_id, "documents": additions}
        if journal.exists():
            previous = read_json(journal)
            if previous["analysis"] == aid and previous["prior"] == prior_id:
                receipt["documents"] = {**previous["documents"], **additions}
        with NamedTemporaryFile("w", dir=journal.parent, delete=False) as temporary:
            json.dump(receipt, temporary)
        Path(temporary.name).replace(journal)
    catalog = call("GET", path + "/catalog" + scope)
    updated = resolved_docs(call, catalog)
    if (catalog["selection_version"] != result["selection_version"]
            or any(updated.get(name) != value for name, value in docs.items())
            or retained_observations(updated, additions, docs).keys() != additions.keys()):
        raise RuntimeError("复核期间文档或关联范围发生变化")
    live = {row["id"]: row for row in call("GET", path + "/bindings" + scope)}
    for row in bindings:
        current = live.get(row["id"])
        if (not current or any(current[k] != row[k] for k in (
                "target", "package_id", "point_revision_id", "origin", "validity_status", "excluded"))
                or any(section not in current["sections"] for section in row["sections"])):
            raise RuntimeError("复核期间原关联或引用发生变化")
    return updated, [live[row["id"]] for row in bindings]


def warm_explanations(call, path, aid, bindings, limit):
    page_titles = {row["target"]["route"]: row["target"]["label"] for row in bindings if row["target"]["selector"] == "body"}

    def one(row):
        target = row["target"]
        body = {
            "analysis_set_id": aid,
            "package_id": row["package_id"],
            "target": target,
            "context": {
                "page_title": page_titles.get(target["route"], target["label"]),
                "section_title": "、".join(section["name"] for section in row["sections"])[:160],
                "scope": "module" if target["selector"] == "body" else "control",
            },
        }
        try:
            result = call("POST", path + "/explain", body, extra={"X-VKS-Save-Bound-Explanation": "verify"})
            if result.get("retrieval") == "已保存 AI 讲解":
                return {"target": row["target"], "model": result["model_id"], "saved": True}
            if not result.get("sections"):
                code = "VKS_EXPLANATION_NO_CITATIONS"
            elif result.get("confidence", 0) < 0.7:
                code = "VKS_EXPLANATION_LOW_CONFIDENCE"
            else:
                code = "VKS_EXPLANATION_UNCONFIRMED"
            return {"target": row["target"], "code": code}
        except (RuntimeError, httpx.HTTPError) as error:
            return {
                "target": target,
                "code": error.args[0] if isinstance(error, RuntimeError) else "VKS_HTTP_FAILED",
            }

    candidates = explanation_targets(bindings, limit)
    results = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for start in range(0, len(candidates), 3):
            batch = list(pool.map(one, candidates[start : start + 3]))
            results.extend(batch)
            print(f"讲解已回读 {sum(item.get('saved', False) for item in results)}/{len(results)}", flush=True)
            if all(
                item.get("code")
                in {"VKS_CHATGPT_NETWORK", "VKS_CHATGPT_RECONNECT", "VKS_MODEL_NOT_CONFIGURED", "VKS_HTTP_FAILED"}
                for item in batch
            ):
                break
    return results


def retained_observations(current, prior, desired):
    retained = {}
    for name in current.keys() - desired.keys():
        doc, body = current[name]
        digest = sha256(body["markdown"].encode()).hexdigest()[:16]
        if name != f"原型界面核对记录-{digest}.md" or doc["revision_id"] != prior.get(name):
            raise RuntimeError(f"草稿包含源目录没有的文档，请核对资料范围：{name}")
        retained[name] = (doc["id"], doc["revision_id"])
    return retained


def sync(studio, args):
    call = studio.call
    projects = call("GET", "/api/v1/projects?limit=100")
    project = next(row for row in projects if row["key"] == args.project_key)
    pid = project["id"]
    root, prefix = f"/api/v1/projects/{pid}", f"/api/v3/projects/{pid}"
    materials, inter = prefix + "/materials", prefix + "/interactive"
    knowledge = f"/api/v4/projects/{pid}/knowledge"
    prior_id = project["current_release_id"]
    workspace = call("POST", materials + "/open", {})
    aid = workspace["analysis_set_id"]
    if not workspace["editable"]:
        raise RuntimeError("当前项目没有可编辑的工作草稿")
    scope = f"?analysis_set_id={aid}"
    draft = call("GET", inter + "/catalog" + scope)
    baseline = call("GET", inter + "/catalog?release_id=" + prior_id)
    prior = {row["path"]: row["revision_id"] for row in baseline["documents"]}
    journal = args.report.with_suffix(".review.json")
    if journal.exists():
        receipt = read_json(journal)
        if receipt["analysis"] == aid and receipt["prior"] == prior_id:
            prior = {**receipt["documents"], **prior}
    desired = {path.name: path.read_text(encoding="utf-8") for path in (ROOT / "manual").glob("*.md")}
    current = resolved_docs(call, draft)
    # Machine-generated prototype observations belong to the workspace, not
    # the manual source tree. Pin their identities through activation and save.
    retained = retained_observations(current, prior, desired)
    for name, (document, body) in current.items():
        if name in desired and body["markdown"].strip() != desired[name].strip() and document["revision_id"] != prior.get(name):
            raise RuntimeError(f"草稿有尚未同步到源目录的编辑：{name}")
    plan = read_json(PROTOTYPE / "sync-plan.json")
    previous_report = read_json(args.report) if args.report.exists() else {}
    with TemporaryDirectory(dir=args.report.parent) as temporary:
        folder = Path(temporary)
        build(folder)
        raw_sha = sha256((folder / "vks-prototype.zip").read_bytes()).hexdigest()
        package = next(row for row in draft["packages"] if row["kind"] == "prototype")
        library = call("GET", materials + scope + "&include_versions=false")
        expected = draft["selection_version"]
        upgrade = []
        last = previous_report.get("prototype", {})
        if last != {"id": package["id"], "source_sha256": raw_sha}:
            upgrade.append(("prototype", package["package_key"], "vks-prototype.zip"))
        if desired.keys() - current.keys():
            package_group = next(row for row in library["packages"] if row["kind"] == "documents")
            upgrade.append(("documents", package_group["id"], "vks-manual.zip"))
        revisions = []
        for kind, package_key, filename in upgrade:
            group = next(row for row in library["packages"] if row["id"] == package_key)
            artifact = studio.upload(root, folder / filename)
            prepared = call(
                "POST",
                materials + "/prepare",
                {
                    "analysis_set_id": aid,
                    "kind": kind,
                    "package_id": package_key,
                    "name": group["name"],
                    "artifact_ids": [artifact],
                    "entry": "index.html" if kind == "prototype" else "",
                },
                version=expected,
            )
            if not prepared.get("unchanged"):
                revisions.append(prepared["revision_id"])
        if revisions:
            result = call(
                "POST",
                materials + "/activate",
                {
                    "analysis_set_id": aid,
                    "revision_ids": revisions,
                    "prepared": True,
                    "auto_migrate": True,
                },
                version=expected,
            )
            if job_id := result.get("job_id"):
                deadline = monotonic() + 80
                while monotonic() < deadline:
                    job = call("GET", f"/api/v1/jobs/{job_id}?project_id={pid}")
                    if job["state"] == "succeeded":
                        break
                    if job["state"] in {"failed", "cancelled"}:
                        raise RuntimeError(job["state"], "资料迁移未完成")
                    sleep(0.5)
                else:
                    raise RuntimeError("资料迁移仍在运行，可等待任务完成后重试")

    draft = call("GET", inter + "/catalog" + scope)
    current = resolved_docs(call, draft)
    if current.keys() != desired.keys() | retained.keys() or retained_observations(current, prior, desired) != retained:
        raise RuntimeError("启用后的项目手册清单和源文件不一致")
    for name, (doc, body) in current.items():
        if name in desired and body["markdown"].strip() != desired[name].strip():
            call(
                "PUT",
                f"/api/v1/documents/{doc['id']}/draft",
                {
                    "analysis_set_id": aid,
                    "base_revision_id": doc["revision_id"],
                    "markdown": desired[name],
                },
                version=body["row_version"],
            )
    draft = call("GET", inter + "/catalog" + scope)
    docs = resolved_docs(call, draft)
    if retained_observations(docs, prior, desired) != retained:
        raise RuntimeError("同步期间原型核对记录发生变化")
    package = next(row for row in draft["packages"] if row["kind"] == "prototype")

    def get_pages(scope):
        response = call("GET", inter + "/previews/pages" + scope + "&package=" + package["package_key"])
        return {row["route"].lstrip("/"): {**row, "package_key": package["package_key"]} for row in response["items"]}

    pages = get_pages(scope)
    controls = read_json(PROTOTYPE / "bindings.json")
    bindings = bind_targets(call, inter, scope, package, docs, controls, plan["modules"], pages)
    docs, bindings = review_evidence(call, inter, aid, bindings, args.explain_limit, docs, journal, prior_id)
    views = sync_views(call, knowledge, aid, plan["views"])
    explanations = warm_explanations(call, inter, aid, bindings, args.explain_limit)
    print(f"同一草稿核对完成：{len(docs)} 篇文档、{len(bindings)} 条有效关联、{len(views)} 个视图", flush=True)
    draft = call("GET", inter + "/catalog" + scope)
    known = [{"document_id": row["id"], "revision_id": row["revision_id"]} for row in draft["documents"]]
    expected_docs = {row["id"]: row["revision_id"] for row, _ in docs.values()}
    if {row["document_id"]: row["revision_id"] for row in known} != expected_docs:
        raise RuntimeError("同步期间文档发生变化")
    release_input = {
        "analysis_set_id": aid,
        "name": f"VKS 手册 · {args.build_id}",
        "expected_selection_version": draft["selection_version"],
        "expected_documents": known,
        "saved_views": [{"view_id": view["view_id"], "row_version": view["row_version"]} for view in views],
    }
    plans = plan["graphs"]
    managed_graphs = call("GET", prefix + "/business-graphs/gaps/overview?analysis_set_id=" + aid).get("versioned")
    source_input = dict(release_input, name=release_input["name"] + " · 图谱依据") if managed_graphs else release_input
    release = call("POST", materials + "/versions", source_input, key=fingerprint([source_input, plan]))
    fixed_scope = f"?release_id={release['id']}"
    fixed = call("GET", inter + "/catalog" + fixed_scope)
    fixed_docs = resolved_docs(call, fixed)
    assert {row["id"]: row["revision_id"] for row, _ in fixed_docs.values()} == expected_docs
    graph_dir = args.graph_dir or studio.folder / "business-graphs"
    def finish_version():
        return call("POST", materials + "/versions", release_input, key=fingerprint([release_input, plan, "graphs-applied"]))

    overview, release = sync_graphs(
        studio, graph_dir, prefix, pid, release, get_pages(fixed_scope), fixed_docs, plans,
        finish_version=finish_version if managed_graphs else None,
    )
    fixed_scope = f"?release_id={release['id']}"
    for view in views:
        readback = call(
            "POST",
            knowledge + "/views/" + view["view_id"] + "/query",
            {"release_id": release["id"], "view_row_version": view["row_version"], "limit": 30},
        )
        view["documents"] = readback["total"]
        assert readback["total"] > 0
    _, baseline_section = chapter(fixed_docs, "维护与回归.md", "回归测试基准")
    if release.get("storage_format") == "state_root":
        query = urlencode({"release_id": release["id"], "query": "回归测试基准"})
        search = call("GET", f"/api/v5/projects/{pid}/search?{query}")
        found = search["scope"]["release_id"] == release["id"] and any(
            hit["kind"] == "section" and hit["revision_id"] == baseline_section["revision_id"]
            for hit in search["items"]
        )
    else:
        hits = call(
            "POST",
            root + "/search",
            {
                "release_id": release["id"], "query": "回归测试基准", "reference_depth": 1,
                "retrieval_mode": "keyword", "kinds": ["section"], "limit": 20,
            },
        )
        found = any(
            (locator := hit.get("locator") or hit["entity"].get("locator") or {}).get("release_id") == release["id"]
            and locator.get("section_revision_id") == baseline_section["revision_id"]
            for hit in hits
        )
    if not found:
        raise RuntimeError("知识工作台未命中本保存版的基准原文章节")
    fixed_bindings = call("GET", inter + "/bindings" + fixed_scope)
    assert {row["point_revision_id"] for row in bindings} <= {
        row["point_revision_id"] for row in fixed_bindings if row["validity_status"] == "valid" and not row["excluded"]
    }
    original = call("GET", inter + "/catalog?release_id=" + prior_id)
    assert original["documents"] == baseline["documents"]
    if prior_id != release["id"]:
        call("PATCH", root, {"current_release_id": release["id"]}, version=project["row_version"])
    verified = sum(row.get("saved", False) for row in explanations)
    report = {
        "project_id": pid,
        "release": release,
        "build": args.build_id,
        "documents": len(docs),
        "sections": sum(len(body["sections"]) for _, body in fixed_docs.values()),
        "bindings": len(bindings),
        "graph_keys": [row["key"] for row in plans],
        "graph_scenarios": sum(len(row["scenarios"]) for row in overview["modules"]
                               if row["has_graph"] and row["graph_key"] in {plan["key"] for plan in plans}),
        "views": views,
        "baseline_section_revision_id": baseline_section["revision_id"],
        "prototype": {"id": package["id"], "source_sha256": raw_sha},
        "explanations": explanations,
        "explanations_verified": verified,
        "explanations_pending": len(bindings) - verified,
    }
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    journal.unlink(missing_ok=True)
    print(f"已保存 {release['release_no']}，图谱 {len(plans)} 张，已确认讲解 {verified}/{len(bindings)} 条", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--studio-url", default="http://127.0.0.1:5193")
    parser.add_argument("--project-key", default="vks")
    parser.add_argument("--graph-dir", type=Path, default=os.getenv("VKS_BUSINESS_GRAPH_DIR"))
    parser.add_argument("--build-id", required=True, help="实际要同步的 Studio 构建标识")
    parser.add_argument("--explain-limit", type=int, default=1000)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if not 0 <= args.explain_limit <= 1000:
        parser.error("--explain-limit 必须为 0–1000")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    with Studio(args.studio_url, args.data_dir).session() as studio:
        sync(studio, args)


if __name__ == "__main__":
    main()
