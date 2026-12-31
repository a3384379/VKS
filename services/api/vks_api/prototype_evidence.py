"""Local static inspection of a selected offline package. Never evaluate a factory."""

import base64
import gzip
import io
import json
import re
import zlib
from collections import Counter, OrderedDict, defaultdict
from html.parser import HTMLParser
from threading import RLock

from .service import canonical, sha

MAX_BYTES = 64 * 1024 * 1024
PACK = re.compile(rb'<script\s+id="prototypePack(Payload|Resource-\d+)"[^>]{0,256}>([^<]*)</script>')
BUNDLE = re.compile(r'__REAL_SFC_BUNDLES__\["[^"]{1,120}"\]\s*=\s*(?=\{)')


class Labels(HTMLParser):
    """Only literal captions. No expressions, comments, examples or user input values."""

    def __init__(self):
        super().__init__()
        self.values = []
        self.skip = 0

    def add(self, text):
        text = text.strip()
        if (
            not self.skip
            and 1 < len(text) <= 48
            and text not in self.values
            and re.fullmatch(r"[\u3400-\u9fff][\u3400-\u9fff ，、。？！：（）/]+", text)
            and len(self.values) < 40
        ):
            self.values.append(text)

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript", "title"}:
            self.skip += 1
        for key, value in attrs:
            if value and key in {"title", "label", "placeholder", "aria-label", "start-placeholder", "end-placeholder"}:
                self.add(value)

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript", "title"}:
            self.skip = max(0, self.skip - 1)

    def handle_data(self, data):
        self.add(data)


def labels(markup):
    parser = Labels()
    parser.feed(markup[:120000])
    return parser.values


def unpack(raw):
    from .static_evidence import unique

    pages, modules, resources = {}, {}, {}
    if len(raw) > MAX_BYTES:
        return pages, modules, resources
    remaining = MAX_BYTES
    seen = set()
    for match in PACK.finditer(raw):
        key, data = match.groups()
        if key in seen:
            raise ValueError("duplicate prototype resource")
        seen.add(key)
        if not data.startswith(b"H4sI"):
            continue
        with gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(data, validate=True))) as f:
            data = f.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise ValueError("prototype inspection limit")
        text = data.decode("utf-8", "strict" if key == b"Payload" else "replace")
        if key == b"Payload":
            pages = json.loads(text, object_pairs_hook=unique)["pages"]
            continue
        if len(text) <= 50000:
            resources[key.decode().split("-")[1]] = text
        for start in BUNDLE.finditer(text):
            bundle, _ = json.JSONDecoder().raw_decode(text, start.end())
            for path, module in bundle["modules"].items():
                if path in modules and modules[path] != module:
                    modules[path] = None
                else:
                    modules[path] = module
    return pages, modules, resources


class Controls(HTMLParser):
    """Collect literal field and button identities without evaluating bindings."""

    def __init__(self):
        super().__init__()
        self.selects = {}
        self.buttons = []
        self.conditional = set()
        self.counts = Counter()
        self.guarded = False
        self.button = None
        self.field = None
        self.close = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.button = None
        if tag == "el-dialog":
            self.close = attrs.get("@close")
        if tag == "el-form-item":
            self.field = attrs.get("label")
        if tag in {"el-select", "select"}:
            name = self.field or attrs.get("aria-label") or attrs.get("placeholder")
            binding = attrs.get("v-model") or ""
            if name and re.fullmatch(r"[A-Za-z_]\w*(?:\.\w+){0,4}", binding):
                self.selects[binding] = name
        if tag in {"el-button", "button"}:
            self.guarded = bool(attrs.get(":disabled") or attrs.get("v-bind:disabled"))
            self.button = attrs.get("@click") or attrs.get("v-on:click") or ""

    def handle_data(self, data):
        if self.button is not None:
            self.counts[data.strip()] += 1
        if self.button and re.fullmatch(r"[A-Za-z_]\w*", self.button):
            self.buttons.append((self.button, data.strip()))
            if self.guarded:
                self.conditional.add(data.strip())

    def handle_endtag(self, tag):
        self.button = None
        if tag == "el-form-item":
            self.field = None


def control_facts(module, captions):
    parser = Controls()
    parser.feed(module.get("template", "")[:120000])
    source = module.get("code", "")[:150000]
    facts = [
        f"“{label}”是带动态禁用条件的按钮。操作前核对按钮是否可用，禁用时不能直接点击。按钮可用也不表示后台已处理成功。"
        for label in captions
        if label in parser.conditional and parser.counts[label] == 1
    ]
    for field, name in list(parser.selects.items())[:12]:
        if name not in captions:
            continue
        facts.append(f"“{name}”使用下拉选择，操作前先核对当前选项。")
        for handler, label in parser.buttons[:16]:
            if label not in captions or parser.counts[label] != 1:
                continue
            # Only an entire unambiguous handler with a direct event and
            # optional close call supports an inference about the result.
            bodies = re.findall(r"(?m)^\s*" + re.escape(handler) + r"\s*\(\s*\)\s*\{([^{}]{1,400})\}", source)
            if len(bodies) != 1:
                continue
            body = re.sub(r"\s+", "", bodies[0])
            close = parser.close
            if handler == close and re.fullmatch(r"""this\.\$emit\(['"]update:visible['"],(?:false|''|"")\);?""", body):
                facts.append(f"“{label}”通知上层关闭当前弹窗。")
            elif re.fullmatch(
                r"""this\.\$emit\(['"][\w:-]+['"],this\.""" + re.escape(field) + r"\);?(?:this\.\w+\(\);?)?", body
            ):
                action = f"“{label}”将“{name}”的选值发送给上层组件"
                if close and f"this.{close}()" in body:
                    action += "，随后调用弹窗关闭处理"
                facts.append(action + "。是否保存成功仍需由上层页面核对。")
    return list(dict.fromkeys(facts))[:12]


def host_facts(script, route, pages, modules):
    """Trace literal loader declarations and separately mounted examples, never runtime state."""
    if not route.endswith(".html") or "new URLSearchParams(" not in script:
        return []
    defaults = re.findall(r"""\.get\(['"]route['"]\)\s*\|\|\s*['"]([\w./-]{1,100})['"]""", script)
    prefixes = re.findall(r"""\bprefix\s*=\s*['"]([\w./-]{1,180}/)['"]""", script)
    if len(defaults) != 1 or len(prefixes) != 1 or ".." in prefixes[0].split("/"):
        return []
    if not (re.search(r"""\.get\(['"]component['"]\)""", script) and ".components" in script
            and ".modules[" in script and "OfflinePrototype.mount(" in script):
        return []
    facts = [
        (f"加载脚本读取 route，未提供时声明的默认值为 {defaults[0]}。另读取 component 参数。"
        "这是动态预览入口，具体展示内容应按当前参数核对，不能把所有组件视为同时出现。"),
        "脚本引用组件清单与模块集合。资源缺失提示属于异常分支，不能据此判断当前已经发生故障。",
    ]
    folder = route.lstrip("/")[:-5] + "/"
    examples = []
    for path in sorted(pages):
        if not path.startswith(folder) or not re.fullmatch(r"[\w./-]+", path) or ".." in path.split("/"):
            continue
        entries = re.findall(r'"entry"\s*:\s*"([\w./-]{1,300}\.vue)"', pages[path].get("html", "")[:120000])
        if len(entries) != 1 or not entries[0].startswith(prefixes[0]) or ".." in entries[0].split("/"):
            continue
        module = modules.get(entries[0])
        if not module or not (names := labels(module.get("template", ""))):
            continue
        examples.append((entries[0], path, names))
        if len(examples) == 64:
            break
    if examples:
        facts.append("以下为同目录下独立预览页的入口与模板文字，仅供分别定位，不能证明当前已选中或可办理对应业务。")
        for entry, path, names in sorted(examples, key=lambda x: -len(x[2]))[:6]:
            facts.append(f"独立页 {path} 声明入口 {entry}，模板包含“{'、'.join(names[:5])}”。")
    return facts


def inspect_pages(raw, routes):
    """Use exact module identities and direct importers, never a filename-only join."""
    return _inspect_pages(unpack(raw), routes)


def _inspect_pages(bundle, routes):
    pages, modules, resources = bundle
    parents = defaultdict(list)
    for path, module in modules.items():
        if module and module.get("template"):
            for ref in module.get("imports", []):
                if ref.get("resolved"):
                    parents[ref["resolved"]].append(path)
    found = {}
    for route in routes:
        if not route or any(char in route for char in ("?", "#", "://", "\n", "\r")):
            continue
        html = pages.get(route.lstrip("/"), {}).get("html", "")
        paths = {path for path in re.findall(r'"([^"\n]{1,450}\.(?:vue|tsx|jsx))"', html) if path in modules}
        if not html or len(paths) > 1:
            continue
        captions, outer, facts = labels(html), [], []
        if paths:
            path = next(iter(paths))
            if not modules.get(path):
                continue
            captions = labels(modules[path].get("template", ""))
            facts = control_facts(modules[path], captions)
            if len(parents[path]) == 1:
                outer = labels(modules[parents[path][0]]["template"])
        # A dynamic host has no fixed component. Only describe its visible
        # fallback and preview boundary when both are statically identifiable.
        if not captions and not paths and not re.search(r"\.(?:vue|tsx|jsx)\b", html):
            for key in re.findall(r'<script[^>]{0,128}src="__PACK_URL_(\d+)__"', html):
                script = resources.get(key, "")
                if "OfflinePrototype.mount(" not in script or "component" not in script:
                    continue
                parser = Labels()
                for text in re.findall(r"(?:\.textContent\s*=|\+)\s*['\"]([^'\"]{2,48})['\"]", script):
                    parser.add(text.strip(" ·"))
                if len(parser.values) >= 2:
                    captions = parser.values
                    facts = host_facts(script, route, pages, modules)
                    break
        if len(captions) >= 2:
            found[route] = captions, outer, facts
    return found


def marker(item):
    target = item["target"]
    identity = target["route"] if target.get("selector", "body") == "body" else target
    return sha(canonical([item["package_id"], identity]))[:24]


def inspect_targets(raw, items):
    from .static_evidence import inspect_site, site_files

    if len(raw) > MAX_BYTES:
        return {}
    targets = {marker(item): item["target"] for item in items}
    try:
        files = site_files(raw)
        if files:
            return inspect_site(files, targets, labels)
        # A packed prototype stores literal page HTML separately from its
        # component modules. Never infer a control from a page-level caption.
        from .static_evidence import inspect_sources

        bundle = unpack(raw)
        pages = bundle[0]

        def source(path, types, limit):
            if "text/html" not in types:
                return ""
            html = pages.get(path, {}).get("html", "")
            return html if isinstance(html, str) and len(html.encode("utf-8")) <= limit else ""

        controls = {k: t for k, t in targets.items() if t["selector"] != "body"}
        result = inspect_sources(source, controls, labels)
        # The element type is an observation, not literal text on the page.
        result = {k: ([targets[k]["label"]], [], facts) for k, (_, _, facts) in result.items()}
        routes = {k: t["route"] for k, t in targets.items() if t["selector"] == "body"}
        evidence = _inspect_pages(bundle, routes.values())
        result.update({k: evidence[path] for k, path in routes.items() if path in evidence})
        return result
    except (ValueError, OSError, EOFError, KeyError, TypeError, AttributeError, RecursionError, zlib.error, AssertionError):
        return {}


def chapter(item, captions, outer, facts):
    title = "、".join(captions[:3])[:54]
    if outer:
        title = (outer[0] + " · " + title)[:54]
    body = [
        f"## {title} · 原型核对 {marker(item)}",
        "",
        "该页面的静态界面文字按模板顺序为“" + "”“".join(captions) + "”。",
    ]
    if outer:
        body.append("直接引用此组件的上层页面另有“" + "”“".join(outer[:24]) + "”。上层操作与组件内操作须区分。")
    if facts:
        body.append("控件核对。" + "".join(facts))
    body += [
        (
            "核对时先确认当前页面与要查看的组件一致，再按上述项目逐项比对页面显示值。"
            "若缺少对应项目，请先确认当前组件及显示状态。模板中的可选状态可能不会同时出现，"
            "不能据此认定服务端已执行或交易已完成。"
        ),
        "原型路径为 " + re.sub(r"[^\w./-]", " ", item["target"]["route"]) + "。",
    ]
    return "\n\n".join(body)


def _verified_digests(service, package, raw, items):
    """Cache hashes of immutable parser output, never access decisions or source text."""
    if len(raw) != package.size_bytes or sha(raw) != package.sha256:
        return {}
    keys = {marker(item): (package.id, package.sha256, sha(canonical(item["target"]))) for item in items}
    lock, cache = service.__dict__.setdefault("_inspection_digests", (RLock(), OrderedDict()))
    result = {}
    with lock:
        for marker_id, identity in keys.items():
            if identity in cache:
                result[marker_id] = cache[identity]
                cache.move_to_end(identity)
    remaining = {marker(item): item for item in items if marker(item) not in result}
    if remaining:
        facts = inspect_targets(raw, remaining.values())
        computed = {key: sha(chapter(remaining[key], *value).strip()) for key, value in facts.items()}
        result.update(computed)
        with lock:
            for key, digest in computed.items():
                cache[keys[key]] = digest
            while len(cache) > 512:
                cache.popitem(last=False)
    return result


def available(service, s, actor, pid, aid, items):
    from sqlalchemy import select

    from .models import Artifact, Entity, Revision, Selection

    suffix = {marker(x): x for x in items}
    if not suffix:
        return {}
    rows = s.scalars(
        select(Revision)
        .join(Selection, Selection.entity_revision_id == Revision.id)
        .join(Entity, Entity.id == Revision.entity_id)
        .where(
            Selection.analysis_set_id == aid,
            Revision.project_id == pid,
            Entity.type == "section",
            Revision.name.contains("· 原型核对 "),
        )
    )
    proof_documents = {}
    for entity, revision in s.execute(
        select(Entity, Revision)
        .join(Selection, Selection.entity_id == Entity.id)
        .join(Revision, Selection.entity_revision_id == Revision.id)
        .where(Selection.analysis_set_id == aid, Entity.project_id == pid, Entity.type == "prototype_proof")
    ):
        if revision.entity_id == entity.id and service._visible_revision(s, actor, pid, revision):
            proof_documents[entity.stable_key] = revision
    found = {}
    ambiguous = set()
    expected = {}
    for row in rows:
        key = row.name[-24:]
        if key not in suffix or not service._visible_revision(s, actor, pid, row):
            continue
        item = suffix[key]
        package_id = item["package_id"]
        document_key = row.metadata_json.get("document_key")
        document = proof_documents.get(document_key)
        if not document or row.id not in document.metadata_json.get("section_revision_ids", []):
            continue
        # Older converted batches retain their own document artifact. Their
        # exact package/target marker and freshly extracted text must still match.
        if not document.metadata_json.get("legacy_inspection") and (
            document_key != proof_key(item) or document.artifact_id != package_id or row.artifact_id != package_id
            or document.metadata_json.get("section_revision_ids") != [row.id] or document.content != row.content
            or document.name != row.name or row.metadata_json.get("origin") != "prototype_inspection"
            or row.locator.get("route") != item["target"]["route"] or document.locator != row.locator
        ):
            continue
        if package_id not in expected:
            package = s.get(Artifact, package_id)
            if not safe_package(s, pid, package):
                continue
            routes = [x for x in items if x["package_id"] == package_id]
            raw = service.read_artifact(package, session=s)
            expected[package_id] = _verified_digests(service, package, raw, routes)
        if sha(row.content.strip()) == expected[package_id].get(key):
            if key in found:
                ambiguous.add(key)
            found[key] = row
    return {key: row for key, row in found.items() if key not in ambiguous}


def inspect_safely(raw, routes):
    try:
        return inspect_pages(raw, routes)
    except (
        ValueError,
        OSError,
        EOFError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
        zlib.error,
        AssertionError,
    ):
        return {}


def eligible(s, item):
    from .models import Relation

    edge = s.get(Relation, item["id"])
    return (
        edge
        and ((item["origin"] == "model" and not edge.manual_lock)
             or (item["origin"] == "manual" and item["validity_status"] == "valid" and bool(item["sections"])))
        and not edge.excluded
    )


def safe_package(s, pid, package):
    from .reading import artifact_policy, permits_project_model

    if not package or package.project_id != pid or package.sensitivity != "internal" or package.size_bytes > MAX_BYTES:
        return False
    if not permits_project_model(s, pid, package, allow_source=False):
        return False
    policy = artifact_policy(s, package)
    return not any(
        policy.get(k)
        for k in (
            "requires_source_read",
            "requires_trace_read",
            "confidential",
            "no_export",
            "no_external",
            "restricted",
            "requires_confidential_read",
        )
    )


def investigate(executor, actor, pid, aid, version, candidates, step):
    """Record a bounded group once, then use the normal reassociation and lecture validators."""
    from .business_graph_gap_ai import gap_model_config
    from .materials import MaterialService
    from .models import Analysis, Artifact
    from .service import DomainError

    service = executor.service
    with executor.reader.db() as s:
        if not service._can(s, actor, pid, "source:import"):
            return False
        group = []
        for item in candidates:
            if group and item["package_id"] != group[0]["package_id"]:
                continue
            if eligible(s, item):
                group.append(item)
                if len(group) == 16:
                    break
        if not group:
            return False
        package_id = group[0]["package_id"]
        existing = available(service, s, actor, pid, aid, group)
        reuse = marker(group[0]) in existing
        if reuse and group[0]["validity_status"] != "valid":
            return False
        package = s.get(Artifact, package_id)
        if not safe_package(s, pid, package):
            return False
        try:
            gap_model_config(service, actor, pid, session=s)
        except DomainError:
            return False
        routes = {marker(x): x for x in group if marker(x) not in existing}
        raw = service.read_artifact(package, session=s) if not reuse else None
    if reuse:
        def reconnect(s, job, run, principal, config, state):
            analysis = s.get(Analysis, aid)
            service._version(analysis.selection_version, version)
            active = executor_links(service, s, principal, pid, aid, metadata_only=True)
            # Revalidate each visible target and its existing proof in the
            # write transaction, sharing one version change across the group.
            ready = [x for x in group if marker(x) in existing and x in active and eligible(s, x)]
            added = attach_supplements(service, s, principal, pid, analysis, ready)
            if not added:
                return False
            analysis.selection_version += 1
            service.audit(s, principal, pid, "prototype.supplement", run.id)
            s.flush()
            state.update(pending_snapshot=True, snapshot_version=analysis.selection_version)
            state["steps"] = [*state.get("steps", []), *[step("supplement_binding") for _ in range(added)]]
            return True

        return executor._change(reconnect)
    evidence = inspect_targets(raw, routes.values())
    if not evidence:
        return False

    def write(s, job, run, principal, config, state):
        manager = MaterialService(service)
        analysis = s.get(Analysis, aid)
        service._version(analysis.selection_version, version)
        if not safe_package(s, pid, s.get(Artifact, package_id)):
            return False
        active = {x["id"]: x for x in executor_links(service, s, principal, pid, aid, metadata_only=True)}
        if any(active.get(x["id"]) != x or not eligible(s, x) for x in group):
            return False
        service.require(s, principal, pid, "source:import")
        manager._complete_access(s, principal, pid, analysis)
        package = s.get(Artifact, package_id)
        store_proofs(manager, s, analysis, package, routes, evidence)
        added = attach_supplements(service, s, principal, pid, analysis, group)
        analysis.selection_version += 1
        service.audit(s, principal, pid, "prototype.supplement", run.id)
        s.flush()
        state.update(pending_snapshot=True, snapshot_version=analysis.selection_version)
        state["steps"] = [
            *state.get("steps", []),
            *[step("inspect_prototype") for _ in evidence],
            *[step("supplement_binding") for _ in range(added)],
        ]
        return True

    return executor._change(write)


def proof_key(item):
    return "prototype.inspection." + marker(item)


def store_proofs(manager, s, analysis, package, routes, evidence):
    from .document_references import refresh_index

    for key, facts in evidence.items():
        _store_proof(manager, s, analysis, package, routes[key], facts)
    if evidence:
        # Section selections participate in the reference generation fingerprint.
        refresh_index(manager.service, s, analysis)


def _store_proof(manager, s, analysis, package, item, facts):
    """Keep a citation source tied to the original prototype, outside document materials."""
    from .prototype_edit import _select

    body = chapter(item, *facts)
    title = body.splitlines()[0].removeprefix("## ")
    key = proof_key(item)
    locator = {"kind": "prototype", "relative_path": package.relative_path, "route": item["target"]["route"]}
    part = manager._revision(
        s, analysis.project_id, "section", key + ".section", package, title, body,
        {"document_key": key, "heading_path": [title], "origin": "prototype_inspection"}, locator,
    )
    proof = manager._revision(
        s, analysis.project_id, "prototype_proof", key, package, title, body,
        {"section_revision_ids": [part.id], "section_count": 1}, locator,
    )
    _select(s, analysis, part)
    _select(s, analysis, proof)


def executor_links(service, session, actor, pid, aid, *, metadata_only=False):
    from .interactive_ai import InteractiveAssistant

    return InteractiveAssistant(service).links.bindings(actor, pid, aid, session=session, metadata_only=metadata_only)


def supplement_point(s, analysis, item, section):
    from sqlalchemy import select

    from .models import Relation, Revision

    point = s.get(Revision, item["point_revision_id"])
    # A shared point would change the evidence set of unrelated, healthy bindings.
    if s.scalar(select(Relation.id).where(
        Relation.analysis_set_id == analysis.id,
        Relation.to_revision_id == point.id,
        Relation.relation_type == "has_business_point",
        Relation.id != item["id"], ~Relation.excluded,
    ).limit(1)):
        return None
    edges = list(s.scalars(select(Relation).where(
        Relation.analysis_set_id == analysis.id,
        Relation.from_revision_id == point.id,
        Relation.relation_type == "supported_by_section",
    )))
    if section and any(e.to_revision_id == section.id for e in edges):
        return None
    from .association_roles import ordered_edges

    active = ordered_edges(point, [e for e in edges if not e.excluded])
    ids = [e.to_revision_id for e in active]
    if (ids != [x["revision_id"] for x in item["sections"]]
            or ids != point.metadata_json.get("citation_revision_ids", ids)
            or any(e.validity_status != "valid" or e.causal_basis != "not_established" for e in active)):
        return None
    return point


def attach_supplements(service, s, actor, pid, analysis, group):
    from .models import Artifact
    from .prototype_edit import _evidence, _write_relation

    preserved = [x for x in group if x["validity_status"] == "valid"]
    verified = available(service, s, actor, pid, analysis.id, preserved)
    count = 0
    for item in preserved:
        section = verified.get(marker(item))
        if not section:
            continue
        point = supplement_point(s, analysis, item, section)
        if not point or not eligible(s, item):
            continue
        from .association_roles import resolve_roles
        from .models import Relation, Revision, Selection

        binding = s.get(Relation, item["id"])
        action = s.get(Revision, binding.from_revision_id)
        anchor = action.metadata_json.get("interactive_anchor", {})
        if (anchor.get("target") != item["target"] or anchor.get("package_id") != item["package_id"]
                or binding.row_version != item["binding_version"]):
            continue
        selected = {row.entity_id: selection.entity_revision_id for row in (point, action)
                    if (selection := s.get(Selection, (analysis.id, row.entity_id)))}
        selected.update({row.entity_id: sel.entity_revision_id for ref in item["sections"]
                         if (row := s.get(Revision, ref["revision_id"]))
                         and (sel := s.get(Selection, (analysis.id, row.entity_id)))})
        resolve_roles(service, s, actor, pid, binding, point, action, selected, projected=item["sections"],
                      automatic=item["origin"] == "model")
        ev = _evidence(s, analysis, section, s.get(Artifact, section.artifact_id))
        edge = _write_relation(s, analysis, point, section, "supported_by_section", ev, origin="prototype_inspection")
        edge.manual_lock = False
        count += 1
    return count


def citation_survives(old, current, point):
    if old.entity_id != current.entity_id or old.name != current.name:
        return False
    if old.content == current.content:
        return True
    # Only an explicit navigational pointer may survive an edit below its introduction.
    return bool(
        point
        and re.fullmatch(
            r"(?:「[^「」。！？\n]{1,60}」的)?"
            r"(?:(?:操作|步骤|范围|说明|流程|条件|原文|详情|用法|适用|指南|章节|资料|文档|[、及与和]){0,24})"
            r"(?:参见|详见|见)「"
            + re.escape(current.name) + r"」。\s*\[1\]", point.content.strip()
        )
        and len(old.content.split("\n\n")) > 1
        and old.content.split("\n\n")[:2] == current.content.split("\n\n")[:2]
    )


def refresh_citations(executor, pid, aid, version, rows, step):
    """Revalidate migrated, locked pointers only when the cited basis survived."""
    from sqlalchemy import select

    from .models import Analysis, Artifact, Evidence, Relation, Revision
    from .prototype_edit import _evidence

    service = executor.service
    expected = {(x["point_revision_id"], ref["revision_id"]) for x in rows
                if x["origin"] == "manual" and x["validity_status"] == "valid"
                for ref in x["sections"]}
    if not expected:
        return False

    from .navigation_repair import migrate_pointer, verified_pointers

    with executor.reader.db() as s:
        _, _, principal, _ = executor._fence(s)
        stale = set(s.scalars(select(Relation.from_revision_id).where(
            Relation.project_id == pid, Relation.analysis_set_id == aid, Relation.manual_lock,
            Relation.relation_type == "supported_by_section", ~Relation.excluded,
            Relation.validity_status == "stale",
        )))
        if not stale:
            return False
        # Only a stale manual navigation pointer needs the full chapter text.
        full = executor_links(service, s, principal, pid, aid)
        verified = verified_pointers(service, s, principal, pid, aid, [x for x in full if not x["excluded"]], stale)

    def write(s, job, run, actor, config, state):
        analysis = s.get(Analysis, aid)
        service._version(analysis.selection_version, version)
        repaired = []
        for edge in s.scalars(select(Relation).where(
            Relation.project_id == pid, Relation.analysis_set_id == aid, Relation.manual_lock,
            Relation.relation_type == "supported_by_section", ~Relation.excluded,
            Relation.validity_status == "stale",
        )):
            if (edge.from_revision_id, edge.to_revision_id) not in expected:
                continue
            current = s.get(Revision, edge.to_revision_id)
            proofs = [s.get(Evidence, key) for key in edge.evidence_ids]
            prior = [p for p in proofs if p and p.project_id == pid and p.stable_key.startswith("prototype.")]
            if len(prior) != 1 or not any(p and p.stable_key == "document-edit." + current.id for p in proofs):
                continue
            old = s.get(Revision, prior[0].stable_key.split(".", 1)[1])
            if not old or old.entity_id != current.entity_id or not service._visible_revision(s, actor, pid, old):
                continue
            if not citation_survives(old, current, s.get(Revision, edge.from_revision_id)):
                row = verified.get((edge.from_revision_id, current.id))
                if not row or not safe_package(s, pid, s.get(Artifact, row["package_id"])):
                    continue
                if not migrate_pointer(service, s, actor, analysis, row, edge, current):
                    continue
                state.setdefault("steps", []).append(step("refresh_pointer"))
            ev = _evidence(s, analysis, current, s.get(Artifact, current.artifact_id))
            edge.evidence_ids = [ev if key == prior[0].id else key for key in edge.evidence_ids]
            edge.validity_status = "valid"
            edge.row_version += 1
            repaired.append(edge.id)
        if not repaired:
            return False
        analysis.selection_version += 1
        service.audit(s, actor, pid, "prototype.citations.refresh", run.id)
        s.flush()
        state.update(pending_snapshot=True, snapshot_version=analysis.selection_version)
        state["steps"] = [*state.get("steps", []), *[step("refresh_citation") for _ in repaired]]
        return True

    return executor._change(write)
