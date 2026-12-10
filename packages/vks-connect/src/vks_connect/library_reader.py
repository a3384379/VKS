"""Serve one user-selected library through a trusted local reader."""

import asyncio
import json
import secrets
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

from jsonschema import ValidationError, validate

from .chatgpt_plan import PlanError, PlanSession
from .config import default_directory
from .credentials import CredentialError
from .library import LibraryError, LibraryStore
from .library_analysis import analyze_library, string
from .library_mcp import choose_library_file, open_library_section, reference_options
from .library_reference_contracts import CHECK_PROPERTIES, ID_PROPERTY, READ_PROPERTIES
from .library_retrieval import local_search
from .library_tool_contract import ANALYSIS_FIELDS, EVIDENCE_FIELDS, LOCAL_MODE_FIELD, OPEN_FIELDS, SCOPE_FIELDS, VIEW_FIELDS
from .sidebar_contract import markdown_assets

SEARCH_PROPERTIES = {
    **SCOPE_FIELDS,
    "question": EVIDENCE_FIELDS["question"],
    "retrieval_mode": LOCAL_MODE_FIELD,
    "include_references": {"type": "boolean"},
}
OFFSET = {"type": "integer", "minimum": 0}


def validate_options(data, properties, required=()):
    try:
        validate(data, {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        })
    except ValidationError:
        raise ValueError("查询参数无效。") from None


class LibraryReader:
    def __init__(self, store, library_ref, plan, link_directory=None):
        self.store, self.library_ref, self.plan = store, library_ref, plan
        self.link_directory = link_directory

    def handle(self, action, data):
        library = self.store.current(self.library_ref)
        workbench = library.workbench
        if action == "status":
            status = self.plan.status()
            status.pop("profile_id")
            return {**status, "can_ask": bool(library.plan_sections), "library": library.context()}
        if action == "connect":
            if not library.plan_sections:
                raise PlanError("VKS_LIBRARY_PLAN_UNAVAILABLE", "请用新版 Studio 导出可问答的成品库。")
            self.plan.begin()
            return {}
        if action == "disconnect":
            self.plan.disconnect()
            return {}
        if action == "models":
            return self.plan.models(self.plan.status()["profile_id"])
        if action == "search":
            validate_options(data, SEARCH_PROPERTIES, ("question",))
            if data.keys() - {"question", "include_references"}:
                depth, direction = reference_options(data)
                selection = {key: data[key] for key in (*VIEW_FIELDS, "property_filter") if key in data}
                docs, sections = workbench.selection(**selection)
                rows = local_search(
                    library, string(data, "question", 1000), 20, eligible=sections,
                    retrieval_mode=data.get("retrieval_mode", "auto"),
                )
                rows, retrieval = workbench.expand(
                    rows, 20, 6, depth, reference_direction=direction,
                    allowed=docs | sections if docs is not None else None,
                    within_view=data.get("dependency_scope") == "within_view",
                )
                self.store.current(self.library_ref)
                return {"items": rows, "retrieval": retrieval}
            rows = local_search(library, string(data, "question", 1000))
            if data.get("include_references") is True:
                if workbench.embeds:
                    rows, _ = workbench.expand(rows, 8, 6, 1)
                else:
                    rows, _ = library.references.expand_search(rows, 8, 6)
                self.store.current(self.library_ref)
            return rows
        if action == "workbench":
            validate_options(data, {"offset": OFFSET})
            views = workbench.view_list(**data) if workbench.views is not None else {"items": [], "next_offset": None}
            self.store.current(self.library_ref)
            return {
                "properties": workbench.schema["properties"] if workbench.properties is not None else [],
                "views": [
                    {key: row[key] for key in ("view_id", "row_version", "name", "compatible")}
                    for row in views["items"]
                ],
                "next_offset": views["next_offset"],
            }
        if action == "evidence":
            validate_options(data, EVIDENCE_FIELDS, ("operation",))
            result = workbench.evidence(**data)
            self.store.current(self.library_ref)
            return result
        if action == "embeds":
            validate_options(data, {
                "document_revision_id": ID_PROPERTY, "section_id": ID_PROPERTY,
                "reference_id": ID_PROPERTY, "offset": OFFSET,
            }, ("document_revision_id",))
            result = workbench.read_embeds(**data)
            self.store.current(self.library_ref)
            return result
        if action in {"references", "check-references"}:
            check = action == "check-references"
            validate_options(data, CHECK_PROPERTIES if check else READ_PROPERTIES)
            result = library.references.check(**data) if check else library.references.read(**data)
            self.store.current(self.library_ref)
            return result
        if action == "chapter":
            page = library.read(string(data, "section_id", 96), 0, 64000)
            return {
                **page, "file_url": library.url(page["section_id"]),
                "document_revision_id": library.section(page["section_id"]).document_id,
            }
        if action == "image":
            media, encoded = library.image(string(data, "section_id", 96), unquote(string(data, "path", 2048)))
            return {"url": f"data:{media};base64,{encoded}"}
        if action == "open":
            validate_options(data, OPEN_FIELDS)
            section_id = string(data, "section_id", 96) if "section_id" in data else None
            document_id = string(data, "document_revision_id", 96) if "document_revision_id" in data else None
            if (section_id is None) == (document_id is None):
                raise ValueError("请输入一个准确的文档或章节修订 ID。")
            try:
                asyncio.run(open_library_section(
                    library, section_id, self.link_directory, document_revision_id=document_id,
                    reference_id=data.get("reference_id"),
                ))
            except (OSError, TimeoutError, RuntimeError, subprocess.CalledProcessError) as exc:
                raise PlanError("VKS_LIBRARY_OPEN_FAILED", "无法打开原文件，可复制预览底部的地址。") from exc
            return {}
        if action != "ask":
            raise ValueError("未知成品库操作。")
        validate_options(data, {**ANALYSIS_FIELDS, "allow_external": {"type": "boolean"}}, ("question", "model"))
        return analyze_library(library, self.plan, data, lambda: self.store.current(self.library_ref))


def reader_page():
    js, css = markdown_assets()
    template = files("vks_connect").joinpath("library_reader.html").read_text(encoding="utf-8")
    return template.replace("<!-- markdown-css -->", f"<style>{css}</style>").replace(
        "<!-- markdown-js -->", f"<script>{js}</script>"
    ).encode()


class ReaderHandler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *_):
        pass

    def reply(self, status, value, mime="application/json"):
        data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "img-src data: blob:; font-src data:; connect-src 'self'; frame-src blob:; "
                         "frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers.get("Host") != self.server.authority or self.path != self.server.route + "/":
            self.reply(404, {"error": "未找到页面。"})
            return
        self.reply(200, self.server.page, "text/html")

    def do_POST(self):
        parsed = urlsplit(self.path)
        allowed = (
            self.headers.get("Host") == self.server.authority
            and self.headers.get("Origin") == "http://" + self.server.authority
            and self.headers.get("Content-Type") == "application/json"
            and self.headers.get("X-VKS-Reader") == "1"
            and not parsed.query and not parsed.netloc and parsed.path.startswith(self.server.route + "/")
        )
        if not allowed:
            self.reply(403, {"error": "此操作仅限本机成品库阅读器。"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16384:
                raise ValueError()
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise TypeError()
            result = self.server.reader.handle(parsed.path[len(self.server.route) + 1:], data)
        except (PlanError, LibraryError, CredentialError, ValueError, TypeError) as exc:
            self.reply(getattr(exc, "status", 422), {"error": str(exc) or "无效请求。"})
            return
        self.reply(200, result)


def open_reader(path, root=None, *, preference_path=None):
    import webbrowser

    root = root or default_directory()
    # Keep the Codex sidebar's selected file independent of standalone reading.
    store = LibraryStore(preference_path or root / "reader.library.json")
    if path is None and preference_path is None:
        from pathlib import Path

        selected = asyncio.run(choose_library_file())
        if not selected:
            return
        path = Path(selected)
    library = store.current() if path is None else store.select(path)
    with (ThreadingHTTPServer(("127.0.0.1", 0), ReaderHandler) as server,
          TemporaryDirectory(prefix="vks-reader-links-") as links):
        server.authority = f"127.0.0.1:{server.server_port}"
        server.route = "/" + secrets.token_urlsafe(24)
        server.reader = LibraryReader(store, library.ref, PlanSession(root), links)
        server.page = reader_page()
        url = "http://" + server.authority + server.route + "/"
        print("成品库阅读器已启动，按 Ctrl+C 退出。", flush=True)
        if not webbrowser.open(url):
            print(url, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
