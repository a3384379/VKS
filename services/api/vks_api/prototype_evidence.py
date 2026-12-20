"""Local static inspection of a selected offline package. Never evaluate a factory."""

import base64
import gzip
import io
import json
import re
import zlib
from collections import Counter, defaultdict
from html.parser import HTMLParser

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
        text = data.decode("utf-8", "replace")
        if key == b"Payload":
            pages = json.loads(text)["pages"]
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


def inspect_pages(raw, routes):
    """Use exact module identities and direct importers, never a filename-only join."""
    pages, modules, resources = unpack(raw)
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
                    break
        if len(captions) >= 2:
            found[route] = captions, outer, facts
    return found


def marker(item):
    return sha(canonical([item["package_id"], item["target"]["route"]]))[:24]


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
    found = {}
    expected = {}
    for row in rows:
        key = row.name[-24:]
        if key not in suffix or not service._visible_revision(s, actor, pid, row):
            continue
        item = suffix[key]
        package_id = item["package_id"]
        if package_id not in expected:
            package = s.get(Artifact, package_id)
            if not safe_package(s, pid, package):
                continue
            routes = [x["target"]["route"] for x in items if x["package_id"] == package_id]
            expected[package_id] = inspect_safely(service.read_artifact(package), routes)
        evidence = expected[package_id].get(item["target"]["route"])
        if evidence and row.content.strip() == chapter(item, *evidence).strip():
            found[key] = row
    return found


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
        item["origin"] == "model"
        and item["target"]["selector"] == "body"
        and edge
        and not edge.manual_lock
        and not edge.excluded
    )


def safe_package(s, pid, package):
    from .reading import artifact_policy

    if not package or package.project_id != pid or package.sensitivity != "internal" or package.size_bytes > MAX_BYTES:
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
    from .knowledge_maintenance import run_origin
    from .material_parser import parse
    from .materials import ActivateMaterials, MaterialService, MaterialSource, SaveMaterialVersion
    from .models import Analysis, Artifact
    from .service import DomainError

    service = executor.service
    with executor.reader.db() as s:
        if not service._can(s, actor, pid, "source:import"):
            return False
        group = [x for x in candidates if eligible(s, x)]
        if not group:
            return False
        package_id = group[0]["package_id"]
        group = [x for x in group if x["package_id"] == package_id][:16]
        existing = available(service, s, actor, pid, aid, group)
        if marker(group[0]) in existing:
            return False
        package = s.get(Artifact, package_id)
        if not safe_package(s, pid, package):
            return False
        try:
            gap_model_config(service, actor, pid, session=s)
        except DomainError:
            return False
        routes = {x["target"]["route"]: x for x in group if marker(x) not in existing}
        raw = service.read_artifact(package)
    evidence = inspect_safely(raw, routes)
    if not evidence:
        return False
    title = "原型界面核对记录"
    chapters = [chapter(routes[k], *evidence[k]) for k in sorted(evidence)]
    content = ("# " + title + "\n\n" + "\n\n".join(chapters) + "\n").encode()
    files = [(f"{title}-{sha(content)[:16]}.md", content)]
    parsed = parse("documents", files)

    def write(s, job, run, principal, config, state):
        manager = MaterialService(service)
        analysis = s.get(Analysis, aid)
        service._version(analysis.selection_version, version)
        if not safe_package(s, pid, s.get(Artifact, package_id)):
            return False
        active = {x["id"]: x for x in executor_links(service, s, principal, pid, aid)}
        if any(active.get(x["id"]) != x or not eligible(s, x) for x in group):
            return False
        form = MaterialSource(analysis_set_id=aid, kind="documents", name=title)
        manager._prepare_access(s, principal, pid, analysis, form)
        staged = manager._prepare(s, principal, pid, analysis, form, parsed, files)
        if staged.get("unchanged"):
            return False
        manager._activate(
            s,
            principal,
            pid,
            analysis,
            ActivateMaterials(
                analysis_set_id=aid,
                revision_ids=[staged["revision_id"]],
                prepared=True,
                auto_migrate=False,
            ),
            version,
            None,
            maintenance_origin=run_origin(run),
        )
        release = manager.save_workspace_version(
            principal,
            pid,
            SaveMaterialVersion.model_construct(
                analysis_set_id=aid,
                name="自动维护 · " + title,
                expected_selection_version=analysis.selection_version,
            ),
            "maintenance." + run.id,
            session=s,
        )
        state["release_id"] = release["id"]
        state["prototype_tried"] = []
        state["steps"] = [
            *state.get("steps", []),
            *[step("inspect_prototype") for _ in chapters],
            step("save_snapshot"),
        ]
        return True

    return executor._change(write)


def executor_links(service, session, actor, pid, aid):
    from .interactive_ai import InteractiveAssistant

    return InteractiveAssistant(service).links.bindings(actor, pid, aid, session=session)
