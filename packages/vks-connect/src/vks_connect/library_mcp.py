"""Read a user-selected offline VKS library over MCP stdio."""

import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

import anyio
from jsonschema import Draft202012Validator, ValidationError
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .chatgpt_plan import PlanError, PlanSession
from .credentials import CredentialError
from .library import LibraryError
from .library_analysis import analyze_library
from .library_embeddings import DEFAULT_ENDPOINT, EmbeddingSettings, LibraryEmbeddings
from .library_graph_contracts import INPUTS, LIST_GRAPHS, OUTPUTS, READ_DOCUMENT, READ_GRAPH, TRACE_FLOW
from .library_retrieval import planned_search, query_plan
from .library_tool_contract import (
    ANALYZE,
    BINDINGS,
    CHECK_REFERENCES,
    CONFIGURE,
    CONNECTOR_VERSION,  # noqa: F401 - public connector import
    CONTEXT,
    EMBEDS,
    EVIDENCE,  # noqa: F401 - public connector import
    IMAGE,
    INSTRUCTIONS,
    LIBRARY_HOSTS,  # noqa: F401 - public connector import
    OPEN,  # noqa: F401 - public connector import
    PICK,
    PLAN,
    REFERENCES,
    SCHEMA,
    SEARCH,
    SECTION,
    SERVER_NAME,
    SIDEBAR_TOOL,
    VIEW_FIELDS,
    VIEWS,
    WORKBENCH_TOOLS,
    library_output_schema,  # noqa: F401 - public connector import
    library_tool_data,
    selected_context,
)
from .local_embeddings import LocalModelError, local_query, model_directory
from .sidebar import open_browser_url, register_sidebar, supports_ui


def reference_options(arguments):
    depth = arguments.get("reference_depth")
    include = arguments.get("include_references")
    direction = arguments.get("reference_direction")
    if depth is not None and include is not None and depth != int(include):
        raise LibraryError("引用跳数与 include_references 参数不一致。", "VKS_INVALID_INPUT")
    if depth is None:
        depth = int(include if include is not None else direction is not None)
    return depth, direction or "outgoing"


MAC_PICKER = 'POSIX path of (choose file with prompt "选择 VKS 只读成品库 HTML" of type {"public.html"})'
WINDOWS_PICKER = """
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
$picker = New-Object System.Windows.Forms.OpenFileDialog
$picker.Title = 'VKS - Choose a read-only library'
$picker.Filter = 'VKS library (*.html;*.htm)|*.html;*.htm'
$picker.CheckFileExists = $true
$picker.RestoreDirectory = $true
if ($picker.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::WriteLine($picker.FileName) }
$picker.Dispose()
"""

MAC_KEY_PROMPT = """
on run argv
    set dialogText to "输入嵌入服务的 API Key。该服务接收你输入的查询词。" & return & item 1 of argv
    return text returned of (display dialog dialogText with title "VKS 向量检索" default answer "" with hidden answer buttons {"取消", "保存"} default button "保存" cancel button "取消")
end run
"""
WINDOWS_KEY_PROMPT = """
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
$form = New-Object System.Windows.Forms.Form
$form.Text = 'VKS - Embedding API Key'
$form.Width = 500
$form.Height = 175
$form.StartPosition = 'CenterScreen'
$label = New-Object System.Windows.Forms.Label
$label.SetBounds(12, 12, 460, 38)
$label.Text = "Query text will be sent to this embedding endpoint:`n" + $env:VKS_KEY_PROMPT_ENDPOINT
$box = New-Object System.Windows.Forms.TextBox
$box.SetBounds(12, 57, 460, 24)
$box.UseSystemPasswordChar = $true
$button = New-Object System.Windows.Forms.Button
$button.SetBounds(380, 94, 90, 25)
$button.Text = 'Save'
$button.DialogResult = [System.Windows.Forms.DialogResult]::OK
$form.AcceptButton = $button
$form.Controls.AddRange(@($label, $box, $button))
if ($form.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::WriteLine($box.Text) }
$form.Dispose()
"""


async def choose_library_file():
    if sys.platform == "darwin":
        command = ["/usr/bin/osascript", "-e", MAC_PICKER]
    elif sys.platform == "win32":
        command = ["powershell.exe", "-NoProfile", "-STA", "-NonInteractive", "-Command", WINDOWS_PICKER]
    else:
        command = ["zenity", "--file-selection", "--title=选择 VKS 只读成品库 HTML", "--file-filter=*.html *.htm"]
    try:
        with anyio.fail_after(115):
            result = await anyio.run_process(command, check=False)
    except (OSError, TimeoutError):
        raise LibraryError(
            "无法打开文件选择器。可用 vks-connect library use 设置成品库路径。", "VKS_LIBRARY_PICKER_UNAVAILABLE"
        ) from None
    if result.returncode == 0:
        return result.stdout.decode("utf-8-sig").rstrip("\r\n") or None
    if sys.platform == "darwin" and b"-128" in result.stderr or sys.platform != "darwin" and result.returncode == 1:
        return None
    raise LibraryError("本机文件选择器未能启动。", "VKS_LIBRARY_PICKER_UNAVAILABLE")


async def prompt_embedding_key(endpoint):
    env = None
    if sys.platform == "darwin":
        command = ["/usr/bin/osascript", "-e", MAC_KEY_PROMPT, endpoint]
    elif sys.platform == "win32":
        command = ["powershell.exe", "-NoProfile", "-STA", "-NonInteractive", "-Command", WINDOWS_KEY_PROMPT]
        env = {**os.environ, "VKS_KEY_PROMPT_ENDPOINT": endpoint}
    else:
        raise LibraryError("当前平台请使用终端配置嵌入服务。", "VKS_EMBEDDING_DIALOG_UNAVAILABLE")
    with anyio.fail_after(105):
        result = await anyio.run_process(command, env=env, check=False)
    if result.returncode == 0:
        return result.stdout.decode("utf-8-sig").rstrip("\r\n") or None
    if sys.platform == "darwin" and b"-128" in result.stderr:
        return None
    raise LibraryError("系统密钥输入窗口无法打开。", "VKS_EMBEDDING_DIALOG_UNAVAILABLE")


def ok(data, **metadata):
    value = {"data": data, **metadata}
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(value, ensure_ascii=False, separators=(",", ":")))],
        structuredContent=value,
    )


def failure(error):
    return types.CallToolResult(
        isError=True,
        content=[types.TextContent(type="text", text=str(error))],
        structuredContent={"error": {"code": error.code, "message": str(error)}},
    )


def library_tools(host="legacy", *, qoder_ui=False):
    return [types.Tool.model_validate(tool) for tool in library_tool_data(host, qoder_ui=qoder_ui)]


async def open_library_section(library, section, directory, *, document_revision_id=None, reference_id=None,
                               graph_ref=None, scenario_key=None, evidence_key=None, verify=None):
    target_url = None
    if any(value is not None for value in (graph_ref, scenario_key, evidence_key)):
        if not all((graph_ref, scenario_key, evidence_key)) or any(
            value is not None for value in (section, document_revision_id, reference_id)
        ):
            raise LibraryError("请提供准确的图谱、场景及证据键，或选择文档章节。", "VKS_INVALID_INPUT")
        evidence = library.graphs.read_graph(
            graph_ref, "evidence", scenario_key=scenario_key, evidence_key=evidence_key, max_chars=100,
        )
        target_url = evidence["file_url"]
        if target_url is None:
            raise LibraryError("当前成品库没有此证据的精确打开链接。", "VKS_TARGET_UNAVAILABLE")
    if reference_id is not None:
        if section is not None or document_revision_id is None:
            raise LibraryError("请提供准确的嵌入宿主文档。", "VKS_INVALID_INPUT")
        embed = library.workbench.exact_embed(document_revision_id, reference_id)
        if not embed or embed["resolution_status"] != "resolved" or not embed.get("markdown"):
            raise LibraryError("此成品库未包含该嵌入原文。", "VKS_TARGET_UNAVAILABLE")
    destination = library.path
    if verify is not None:
        await anyio.to_thread.run_sync(verify)
    if target_url is not None or section is not None or document_revision_id is not None:
        # A local redirect preserves the fragment when the OS opens the file.
        target = escape(
            target_url or library.url(section, document_revision_id=document_revision_id, reference_id=reference_id),
            quote=True,
        )
        with NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".html", dir=directory, delete=False) as link:
            link.write(
                '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                "<title>打开成品库原文章节</title>"
                f'<meta http-equiv="refresh" content="0;url={target}">'
                f'<a href="{target}">打开成品库原文章节</a></html>'
            )
            destination = Path(link.name)
    await open_browser_url(str(destination) if sys.platform == "win32" else destination.as_uri())


def create_library_server(store, version, embedding=None, plan=None, *, host="legacy"):
    embedding = embedding or LibraryEmbeddings(store.preference_path.with_suffix(".embedding.json"))
    plan = (plan or PlanSession(store.preference_path.parent)) if host == "legacy" else None
    local_capacity = anyio.CapacityLimiter(1)
    analysis_capacity = anyio.CapacityLimiter(1)

    @asynccontextmanager
    async def lifespan(_server):
        with TemporaryDirectory(prefix="vks-library-links-") as directory:
            yield Path(directory)

    tools = library_tools(host)
    sidebar_tools = library_tools(host, qoder_ui=True) if host == "qoder" else tools
    validators = {tool.name: Draft202012Validator(tool.inputSchema) for tool in sidebar_tools}
    ui_tools = {SIDEBAR_TOOL, PICK, IMAGE}
    output_validators = {name: Draft202012Validator(schema) for name, schema in OUTPUTS.items()}
    server = Server(
        SERVER_NAME,
        version=version,
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
    )
    def qoder_ui():
        if host != "qoder":
            return False
        client = server.request_context.session.client_params
        return client is not None and supports_ui(client.capabilities)

    if host in {"codex", "legacy"}:
        register_sidebar(server, offline=True)
    elif host == "qoder":
        register_sidebar(server, host=host, offline=True, available=qoder_ui)

    @server.list_tools()
    async def list_tools():
        return sidebar_tools if qoder_ui() else tools

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        try:
            validator = validators.get(name)
            app_ui = qoder_ui()
            if validator is None or (host == "qoder" and name in ui_tools and not app_ui):
                raise LibraryError("该工具不在当前成品库入口的范围。", "VKS_READONLY_PROFILE")
            if not validator.is_valid(arguments):
                raise LibraryError("工具参数不符合当前读取操作的契约。", "VKS_INVALID_INPUT")
            if name == SIDEBAR_TOOL:
                try:
                    picked = await anyio.to_thread.run_sync(
                        lambda: store.begin(checkpoint=anyio.from_thread.check_cancelled),
                    )
                    context = await anyio.to_thread.run_sync(
                        lambda: selected_context(picked.library, host, qoder_ui=app_ui),
                    )
                    store.checkpoint(picked)
                    data = {"library": context}
                except LibraryError as error:
                    data = {"message": str(error)}
                if app_ui:
                    native_picker = sys.platform in {"darwin", "win32"}
                    if not native_picker and "library" not in data:
                        data["message"] = "请通过 vks-connect library use <HTML> --host qoder 选择成品库。"
                    return ok({"view": "library", "host": host, "native_picker": native_picker, **data})
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="打开 VKL 成品库工作台")],
                    _meta={"vks/library": data},
                )
            if name == PICK:
                path = await choose_library_file()
                if path is None:
                    return ok({"cancelled": True})
                library = await anyio.to_thread.run_sync(
                    lambda: store.select(path, checkpoint=anyio.from_thread.check_cancelled),
                )
                return ok(selected_context(library, host, qoder_ui=app_ui))
            request = await anyio.to_thread.run_sync(
                lambda: store.begin(arguments.get("library_ref"), checkpoint=anyio.from_thread.check_cancelled),
            )
            library = request.library

            def verify_request():
                store.finish(request, checkpoint=anyio.from_thread.check_cancelled)
            if name == CONTEXT:
                context = await anyio.to_thread.run_sync(lambda: selected_context(library, host, qoder_ui=app_ui))
                store.checkpoint(request)
                return ok(context)
            if name in INPUTS:
                options = {key: value for key, value in arguments.items() if key != "library_ref"}

                def read_projection():
                    operation = {
                        LIST_GRAPHS: library.graphs.list_graphs, READ_GRAPH: library.graphs.read_graph,
                        TRACE_FLOW: library.graphs.trace, READ_DOCUMENT: library.graphs.read_document,
                    }[name]
                    if name == READ_GRAPH and options["operation"] == "evidence":
                        options["checkpoint"] = anyio.from_thread.check_cancelled
                    result = operation(**options)
                    try:
                        output_validators[name].validate({"data": result})
                    except ValidationError:
                        raise LibraryError("成品库记录与离线读取契约不一致。", "VKS_LIBRARY_GRAPH_INTEGRITY") from None
                    return result

                result = await anyio.to_thread.run_sync(read_projection)
                await anyio.to_thread.run_sync(verify_request)
                return ok(result)
            if name in {REFERENCES, CHECK_REFERENCES}:
                query = library.references.read if name == REFERENCES else library.references.check
                options = {key: value for key, value in arguments.items() if key != "library_ref"}
                result = await anyio.to_thread.run_sync(lambda: query(**options))
                await anyio.to_thread.run_sync(verify_request)
                return ok(result)
            if name in WORKBENCH_TOOLS:
                from .library_workbench import unavailable

                options = {key: value for key, value in arguments.items() if key != "library_ref"}

                def workbench():
                    if name == SCHEMA:
                        if library.workbench.schema is None:
                            raise unavailable("属性定义")
                        return library.workbench.schema
                    if name == VIEWS:
                        return library.workbench.view_list(**options)
                    if name == EMBEDS:
                        return library.workbench.read_embeds(**options)
                    return library.workbench.evidence(**options, checkpoint=anyio.from_thread.check_cancelled)

                result = await anyio.to_thread.run_sync(workbench)
                await anyio.to_thread.run_sync(verify_request)
                return ok(result)
            if name == PLAN:
                action = arguments["action"]

                def apply_plan():
                    if action in {"connect", "models"} and not library.plan_sections:
                        raise PlanError("VKS_LIBRARY_PLAN_UNAVAILABLE", "请用支持 AI 问答的 Studio 重新导出成品库。")
                    if action == "connect":
                        plan.begin()
                    elif action == "disconnect":
                        plan.disconnect()
                    state = plan.status()
                    profile = state.pop("profile_id")
                    models = plan.models(profile) if action == "models" else []
                    store.current(library.ref)
                    return {**state, "can_ask": bool(library.plan_sections), "models": models}

                return ok(await anyio.to_thread.run_sync(apply_plan))
            if name == ANALYZE:
                def analyze():
                    def check_scope():
                        store.current(library.ref)
                        anyio.from_thread.check_cancelled()

                    return analyze_library(
                        library, plan, arguments, check_scope, checkpoint=anyio.from_thread.check_cancelled,
                    )

                return ok(await anyio.to_thread.run_sync(analyze, limiter=analysis_capacity))
            if name == CONFIGURE:
                if library.vectors is None:
                    raise LibraryError("此成品库没有可用的向量索引。", "VKS_EMBEDDING_INDEX_MISSING")
                try:
                    settings = EmbeddingSettings(
                        arguments.get("endpoint") or DEFAULT_ENDPOINT, library.vectors.model, library.vectors.dimensions
                    )
                    key = await prompt_embedding_key(settings.endpoint)
                    if key is None:
                        return ok({"cancelled": True})
                    await anyio.to_thread.run_sync(verify_request)
                    await anyio.to_thread.run_sync(embedding.configure, settings, key)
                except CredentialError:
                    raise LibraryError("系统密钥库未能保存 Key。", "VKS_EMBEDDING_KEY_UNAVAILABLE") from None
                except LibraryError:
                    raise
                except ValueError:
                    raise LibraryError("请检查嵌入服务地址或 Key 格式。", "VKS_EMBEDDING_CONFIG_INVALID") from None
                return ok({"configured": True})
            if name == SEARCH:
                term = arguments["query"].strip()
                mode = arguments.get("retrieval_mode", "auto")
                subqueries = arguments.get("subqueries", ())
                if subqueries and (mode == "hybrid" or any(not text.strip() for text in subqueries)):
                    raise LibraryError("子查询仅支持本机构建，且每项都须包含查询文字。", "VKS_INVALID_INPUT")
                depth, direction = reference_options(arguments)
                filtered = {key: arguments[key] for key in (*VIEW_FIELDS, "property_filter") if key in arguments}
                docs, sections = await anyio.to_thread.run_sync(lambda: library.workbench.selection(**filtered))
                queries = (term,)
                if mode == "auto" or subqueries:
                    queries = await anyio.to_thread.run_sync(
                        lambda: query_plan(term, library=library, eligible=sections, subqueries=subqueries),
                    )
                vectors, fallback, source = (), None, None
                index = library.vectors
                if mode == "auto" and term:
                    index = library.local_vectors
                    if index is None:
                        fallback = "no_local_index"
                    else:
                        try:
                            vectors = await anyio.to_thread.run_sync(
                                lambda: tuple(local_query(query) for query in queries), limiter=local_capacity,
                            )
                            source = "local"
                        except LocalModelError:
                            fallback = "local_model_unavailable"
                    await anyio.to_thread.run_sync(store.checkpoint, request)
                elif mode == "hybrid" and term:
                    vector, fallback = await embedding.query(library.vectors, term)
                    source = "cloud" if vector is not None else None
                    vectors = (vector,) if vector is not None else ()
                    await anyio.to_thread.run_sync(verify_request)
                limit = arguments.get("limit", 8)

                def search():
                    if mode == "hybrid":
                        rows = library.search(term, limit, vectors[0] if vectors else None, index=index,
                                              eligible=sections)
                    else:
                        rows = planned_search(library, queries, limit, vectors=vectors, index=index, eligible=sections,
                                              primary=None if subqueries else term,
                                              checkpoint=anyio.from_thread.check_cancelled)
                    if ("reference_depth" in arguments or "reference_direction" in arguments or filtered
                            or (depth and library.workbench.embeds)):
                        return library.workbench.expand(
                            rows, limit, arguments.get("max_related", 6), depth, reference_direction=direction,
                            allowed=(docs | sections) if docs is not None else None,
                            within_view=arguments.get("dependency_scope") == "within_view",
                            checkpoint=anyio.from_thread.check_cancelled,
                        )
                    if not depth:
                        return rows, {}
                    return library.references.expand_search(
                        rows, limit, arguments.get("max_related", 6), checkpoint=anyio.from_thread.check_cancelled
                    )

                rows, reference_retrieval = await anyio.to_thread.run_sync(search)
                await anyio.to_thread.run_sync(verify_request)
                return ok(
                    rows,
                    retrieval={
                        "requested": mode,
                        "used": "hybrid" if vectors else "keyword",
                        "fallback": fallback,
                        "vector_source": source,
                        **({"query_count": len(queries)} if len(queries) > 1 else {}),
                        **reference_retrieval,
                    },
                )
            section = arguments.get("section_id")
            if name == SECTION:
                result = library.read(section, arguments.get("offset", 0), arguments.get("max_chars", 8000))
                store.checkpoint(request)
                return ok(result)
            if name == BINDINGS:
                result = library.associations(section, arguments.get("offset", 0), arguments.get("limit", 8))
                store.checkpoint(request)
                return ok(result)
            if name == IMAGE:
                media, data = library.image(section, arguments["path"])
                store.checkpoint(request)
                return types.CallToolResult(content=[types.ImageContent(type="image", data=data, mimeType=media)])
            await open_library_section(
                library, section, server.request_context.lifespan_context,
                document_revision_id=arguments.get("document_revision_id"), reference_id=arguments.get("reference_id"),
                graph_ref=arguments.get("graph_ref"), scenario_key=arguments.get("scenario_key"),
                evidence_key=arguments.get("evidence_key"), verify=verify_request,
            )
            return ok({"requested": True})
        except (LibraryError, PlanError) as error:
            return failure(error)
        except CredentialError:
            return failure(LibraryError("系统密钥库未能读取或更新 ChatGPT 连接。", "VKS_CHATGPT_CREDENTIAL"))
        except (OSError, TimeoutError, subprocess.CalledProcessError, UnicodeError):
            return failure(LibraryError("本机操作失败，请检查文件路径和打开权限。", "VKS_LIBRARY_LOCAL_ERROR"))

    return server


async def run_library_stdio(store, version, *, host="legacy", stdin=None, stdout=None):
    if sys.platform == "win32" and model_directory() is not None:
        # Load OpenBLAS before the stdin pipe reader starts (numpy/numpy#24290).
        try:
            import numpy  # noqa: F401
        except (ImportError, OSError):
            pass  # A missing optional runtime still allows keyword search.
    server = create_library_server(store, version, host=host)
    async with stdio_server(stdin=stdin, stdout=stdout) as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
