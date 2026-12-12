"""Local setup and the installed connector's stdio entry point."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from .config import (
    DEFAULT_ENDPOINT,
    REQUIREMENTS_READONLY,
    Connection,
    connection_path,
    default_directory,
    load_connection,
    save_connection,
)
from .library_tool_contract import CONNECTOR_VERSION, LIBRARY_HOSTS


def connection_arguments(parser):
    parser.add_argument("--connection", default="default")


def output_config(args, connection):
    from .credentials import session_variable
    from .gateway import READONLY_TOOLS

    transport = args.transport
    settings = {"enabled": True, "startup_timeout_sec": 15, "tool_timeout_sec": 40}
    if transport == "stdio":
        executable = args.command or (sys.executable if getattr(sys, "frozen", False) else shutil.which("vks-connect"))
        if not executable or not Path(executable).is_absolute() or not Path(executable).is_file():
            raise ValueError("请通过 --command 指定连接器的准确绝对可执行文件路径")
        config_dir = args.config_dir or os.getenv("VKS_CONNECT_CONFIG_DIR")
        profile_args = ["--config-dir", str(Path(config_dir).resolve())] if config_dir else []
        settings.update(
            command=str(Path(executable).resolve()),
            args=[*profile_args, "mcp", "--profile", REQUIREMENTS_READONLY, "--connection", args.connection],
            env_vars=[session_variable("api")] if args.session else [],
        )
    else:
        if not connection.mcp_url:
            raise ValueError("HTTP 模式需要先通过 configure 配置只读 MCP URL")
        settings["url"] = connection.mcp_url
        if args.session:
            settings["bearer_token_env_var"] = session_variable("mcp")
    settings["enabled_tools"] = list(READONLY_TOOLS)
    if args.existing:
        with args.existing.open(encoding="utf-8-sig") as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise ValueError("现有 TOML 文件超出配置比较大小限制")
        import tomllib

        try:
            existing = tomllib.loads(raw)
        except tomllib.TOMLDecodeError:
            raise ValueError("现有配置不是有效的 UTF-8 TOML 文件。") from None
        servers = existing.get("mcp_servers", {})
        plugins = existing.get("plugins", {})
        if not isinstance(servers, dict) or not isinstance(plugins, dict):
            raise ValueError("现有 TOML 中的插件或 MCP 配置格式无效")
        plugin_ids = [
            key
            for key, value in plugins.items()
            if key.split("@")[0] == "vks" and isinstance(value, dict) and value.get("enabled", True)
        ]
        aliases = [
            key
            for key, value in servers.items()
            if key != "vks"
            and isinstance(value, dict)
            and any(field in settings and settings[field] == value.get(field) for field in ("url", "command"))
        ]
        if plugin_ids or aliases:
            raise ValueError("已有 VKS 插件或同一地址/命令的 MCP 服务，请保留一种注册方式")
        current = servers.get("vks")
        if current is None:
            print("拟新增 mcp_servers.vks。", file=sys.stderr)
        elif not isinstance(current, dict):
            raise ValueError("现有 mcp_servers.vks 配置格式无效")
        elif current == settings:
            print("mcp_servers.vks 已匹配。", file=sys.stderr)
        else:
            fields = sorted(
                {
                    "url",
                    "command",
                    "args",
                    "enabled",
                    "env_vars",
                    "bearer_token_env_var",
                    "startup_timeout_sec",
                    "tool_timeout_sec",
                    "enabled_tools",
                }
                & {name for name in current.keys() | settings.keys() if current.get(name) != settings.get(name)}
            )
            print(f"mcp_servers.vks 已存在，差异字段 {', '.join(fields) or '其他现有字段'}。", file=sys.stderr)
    if args.format == "json":
        # Other clients can use the portable server definition. Secret input
        # remains the client's own environment/authorization configuration.
        if transport == "stdio":
            entry = {"type": "stdio", "command": settings["command"], "args": settings["args"]}
        else:
            entry = {"type": "streamable-http", "url": settings["url"]}
        print(json.dumps({"mcpServers": {"vks": entry}}, ensure_ascii=True, indent=2))
    else:
        print("[mcp_servers.vks]")
        for name, value in settings.items():
            print(f"{name} = {json.dumps(value, ensure_ascii=False)}")


def library_arguments(parser, *, default_host=None):
    parser.add_argument("--library-profile", help="独立的成品库选择档案")
    parser.add_argument("--host", choices=LIBRARY_HOSTS, default=default_host)


def library_preference(root, args):
    host = args.host or ("codex" if getattr(args, "codex_library", False) else "generic")
    legacy = getattr(args, "codex_library", False) or (args.action == "library" and args.host is None)
    profile = args.library_profile or (
        args.connection if legacy else "default" if host == "codex" else host
    )
    return connection_path(Path(root), profile).with_suffix(".library.json")


def library_store(root, args):
    from .library import LibraryStore

    return LibraryStore(library_preference(root, args))


def print_library_config(args, root):
    from .library_install import SERVER_NAME, update_config

    if args.host == "codex" and (args.apply or args.uninstall):
        raise ValueError("Codex 使用已有插件安装流程，或合并生成的 TOML 配置片段。")
    if args.uninstall:
        print(json.dumps({"vks_library": update_config(args.uninstall.resolve(), args.host, remove=True)}))
        return
    executable = args.command or (Path(sys.executable) if getattr(sys, "frozen", False) else shutil.which("vks-connect"))
    if not executable or not Path(executable).is_absolute() or not Path(executable).is_file():
        raise ValueError("请通过 --command 指定连接器的准确绝对可执行文件路径")
    library_store(root, args)  # Validate the profile before emitting a config.
    command = str(Path(executable).resolve())
    arguments = ["--config-dir", str(Path(root).resolve()), "mcp", "--library", "--host", args.host]
    if args.library_profile:
        arguments += ["--library-profile", args.library_profile]
    if args.host == "codex":
        print("[mcp_servers.vks_library]")
        print("command = " + json.dumps(command, ensure_ascii=False))
        print("args = " + json.dumps(arguments, ensure_ascii=False))
    else:
        entry = {"command": command, "args": arguments}
        if args.host == "generic":
            entry["type"] = "stdio"
        if args.apply:
            from .library_upgrade import verify_library_entry

            def verify(applied):
                try:
                    settings = build_parser().parse_args(applied["args"])
                except SystemExit as error:
                    raise ValueError("VKS 的已登记启动参数无效。") from error
                if (settings.action != "mcp" or not settings.library
                        or settings.host != args.host):
                    raise ValueError("VKS 的已登记启动参数与当前宿主不匹配。")
                config_dir = settings.config_dir or applied.get("env", {}).get("VKS_CONNECT_CONFIG_DIR") or root
                verify_library_entry(applied, library_preference(config_dir, settings), cwd=applied.get("cwd"))

            status = update_config(
                args.apply.resolve(), args.host, entry, verify=verify,
                preserve_args=not (args.config_dir or args.library_profile or os.getenv("VKS_CONNECT_CONFIG_DIR")),
            )
            print(json.dumps({"vks_library": status}))
        else:
            print(json.dumps({"mcpServers": {SERVER_NAME: entry}}, ensure_ascii=False, indent=2))


def build_parser(*, mcp_only=False):
    parser = argparse.ArgumentParser(prog="vks-connect")
    parser.add_argument("--version", action="version", version=CONNECTOR_VERSION)
    parser.add_argument("--config-dir", type=Path)
    commands = parser.add_subparsers(dest="action", required=True)

    mcp = commands.add_parser("mcp", help="启动只读 MCP stdio")
    mcp.add_argument("--profile", choices=(REQUIREMENTS_READONLY,), default=REQUIREMENTS_READONLY)
    source = mcp.add_mutually_exclusive_group()
    source.add_argument("--codex-sidebar", action="store_true", help="通过 VKS API 启用 Codex 左栏工作台")
    source.add_argument("--codex-library", action="store_true", help="读取本机成品库并启用 Codex 左栏")
    source.add_argument("--library", action="store_true", help="读取本机成品库")
    connection_arguments(mcp)
    library_arguments(mcp)

    if mcp_only:
        return parser

    configure = commands.add_parser("configure", help="保存连接地址与默认项目")
    connection_arguments(configure)
    configure.add_argument("--api-url", default=Connection.api_base_url)
    configure.add_argument("--studio-url", default=Connection.studio_base_url)
    configure.add_argument(
        "--runtime-mode", choices=("same-machine", "documents-only"), default=Connection.runtime_mode
    )
    configure.add_argument("--runtime-url")
    configure.add_argument("--mcp-url")
    configure.add_argument("--default-project-id")

    auth = commands.add_parser("auth", help="在系统密钥库中添加或移除连接凭据")
    auth.add_argument("operation", choices=("set", "remove"))
    auth.add_argument("--target", choices=("api", "mcp"), default="api")
    connection_arguments(auth)

    diagnosis = commands.add_parser("doctor", help="检查 VKS 实例、连接和可读版本")
    diagnosis.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    connection_arguments(diagnosis)

    library = commands.add_parser("library", help="选择、查看或打开本机成品库")
    library.add_argument("operation", choices=("use", "status", "open", "doctor"))
    library.add_argument("file", type=Path, nargs="?")
    connection_arguments(library)
    library_arguments(library)
    library.add_argument("--section-id")
    library.add_argument("--document-revision-id")
    library.add_argument("--reference-id")
    library.add_argument("--graph-ref")
    library.add_argument("--scenario-key")
    library.add_argument("--evidence-key")

    library_config = commands.add_parser("library-config", help="输出本机成品库的宿主配置")
    library_config.add_argument("--command", type=Path)
    changes = library_config.add_mutually_exclusive_group()
    changes.add_argument("--apply", type=Path, metavar="MCP_JSON", help="仅更新此 JSON 中登记的 VKS 条目")
    changes.add_argument("--uninstall", type=Path, metavar="MCP_JSON", help="仅移除此 JSON 中本程序登记的 VKS 条目")
    library_arguments(library_config, default_host="generic")

    upgrade = commands.add_parser("library-upgrade", help="升级 Codex 本地 VKS 插件并在自检失败时回退")
    upgrade.add_argument("--codex-marketplace", type=Path, required=True, metavar="DIRECTORY")
    upgrade.add_argument("--codex-command", type=Path, metavar="CODEX")

    embedding = commands.add_parser("embedding", help="管理成品库的查询嵌入连接")
    embedding.add_argument("operation", choices=("set", "status", "remove"))
    embedding.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    connection_arguments(embedding)

    for action in ("codex-config", "config-diff"):
        config = commands.add_parser(action, help="生成或比较配置片段")
        connection_arguments(config)
        config.add_argument("--format", choices=("toml", "json"), default="toml")
        config.add_argument("--transport", choices=("stdio", "http"), default="stdio")
        config.add_argument("--session", action="store_true")
        config.add_argument("--command", type=Path)
        config.add_argument("--existing", type=Path, required=action == "config-diff")
        config.add_argument("--dry-run", action="store_true", help="仅输出到终端")
    return parser


def _read_secret(prompt="VKS bearer token: "):
    import getpass
    import warnings

    from .credentials import validate_token

    if not sys.stdin.isatty():
        raise ValueError("auth set 需要交互式终端，请从终端输入凭据")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return validate_token(getpass.getpass(prompt))
        except (EOFError, getpass.GetPassWarning):
            raise ValueError("终端无法安全读取凭据") from None


def main(argv=None):
    # Console redirects on Windows can otherwise choose a legacy code page.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    if argv is None:
        argv = sys.argv[1:]
    # The stdio launcher can skip building all unrelated subcommands. Still
    # parse the very same MCP options, defaults, groups and validation rules.
    args = build_parser(mcp_only=bool(argv and argv[0] == "mcp")).parse_args(argv)
    root = args.config_dir or os.getenv("VKS_CONNECT_CONFIG_DIR") or default_directory()
    try:
        if args.action == "library-config":
            print_library_config(args, root)
            return 0
        if args.action == "library-upgrade":
            from .library_upgrade import upgrade_codex_marketplace

            codex = args.codex_command or shutil.which("codex")
            if not codex:
                raise ValueError("未找到 Codex CLI。请使用 --codex-command 指定程序路径。")
            print(json.dumps(upgrade_codex_marketplace(args.codex_marketplace, str(Path(codex).resolve()))))
            return 0
        path = connection_path(Path(root), args.connection)
        if args.action == "mcp" and not (args.library or args.codex_library) and (args.host or args.library_profile):
            raise ValueError("--host 和 --library-profile 适用于本机成品库。")
        if args.action == "mcp" and args.codex_library and args.host not in {None, "codex"}:
            raise ValueError("--codex-library 使用 Codex 入口。其他宿主请使用 --library。")
        if args.action == "embedding":
            from .library import LibraryStore
            from .library_embeddings import EmbeddingSettings, LibraryEmbeddings

            store = LibraryStore(path.with_suffix(".library.json"))
            embedding = LibraryEmbeddings(store.preference_path.with_suffix(".embedding.json"))
            if args.operation == "set":
                vectors = store.current().vectors
                if not vectors:
                    raise ValueError("当前成品库没有可用的向量索引。")
                settings = EmbeddingSettings(args.endpoint, vectors.model, vectors.dimensions)
                embedding.configure(settings, _read_secret("VKS embedding API Key: "))
                print("已在系统密钥库保存嵌入服务 Key。")
            elif args.operation == "remove":
                embedding.reset_key()
                print("已移除当前嵌入服务 Key，搜索可继续使用关键词。")
            else:
                settings = embedding.settings()
                print(
                    json.dumps(
                        {
                            "configured": settings is not None,
                            "endpoint": settings.endpoint if settings else None,
                            "model": settings.model if settings else None,
                        },
                        ensure_ascii=False,
                    )
                )
            return 0
        if args.action == "mcp" and (args.library or args.codex_library):
            host = "legacy" if args.codex_library else args.host or "generic"
            from .library_query_cache import cache_root

            preference = library_preference(root, args)
            query_cache = cache_root(preference)
            stdin = stdout = None
            if query_cache is not None and query_cache.is_dir():
                from .library_stdio import serve_cached

                sys.stdin.reconfigure(encoding="utf-8", errors="replace")
                streams = serve_cached(preference, query_cache, CONNECTOR_VERSION, host=host)
                if streams is None:
                    return 0
                stdin, stdout = streams
            import asyncio

            from .library import LibraryStore
            from .library_mcp import run_library_stdio

            asyncio.run(run_library_stdio(LibraryStore(preference), CONNECTOR_VERSION, host=host, stdin=stdin, stdout=stdout))
            return 0
        if args.action == "library":
            import asyncio

            from .library_mcp import open_library_section

            store = library_store(root, args)
            selectors = {key: getattr(args, key) for key in (
                "document_revision_id", "reference_id", "graph_ref", "scenario_key", "evidence_key",
            )}
            targeted = args.section_id is not None or any(value is not None for value in selectors.values())
            if args.operation == "open":
                if targeted:
                    if args.file:
                        raise ValueError("准确定位使用当前档案所选成品库。")
                    request = store.begin()
                    # The browser may read the redirect after the launcher returns.
                    handoff = Path(root).resolve() / "library-links"
                    handoff.mkdir(parents=True, exist_ok=True, mode=0o700)
                    asyncio.run(open_library_section(
                        request.library, args.section_id, handoff, **selectors,
                        verify=lambda: store.finish(request),
                    ))
                else:
                    from .library_reader import open_reader

                    open_reader(args.file, Path(root),
                                preference_path=store.preference_path if args.host or args.library_profile else None)
            elif not targeted and args.operation == "use" and args.file is not None:
                print(json.dumps(store.select(args.file).context(), ensure_ascii=False, indent=2))
            elif not targeted and args.operation in {"status", "doctor"} and args.file is None:
                request = store.begin()
                context = request.library.context()
                if args.operation == "doctor":
                    first = next(iter(request.library.sections), None)
                    if first:
                        request.library.read(first, 0, 100)
                    context["local_check"] = {"ok": True, "section_read": first is not None}
                    store.finish(request)
                print(json.dumps(context, ensure_ascii=False, indent=2))
            else:
                raise ValueError("用法：library use <HTML 路径>、library status、library doctor 或 library open")
            return 0
        if args.action == "configure":
            runtime = args.runtime_url
            if args.runtime_mode == "same-machine" and runtime is None:
                runtime = Connection.runtime_url
            connection = Connection(
                api_base_url=args.api_url,
                studio_base_url=args.studio_url,
                runtime_mode=args.runtime_mode,
                runtime_url=runtime,
                mcp_url=args.mcp_url,
                default_project_id=args.default_project_id,
            )
            save_connection(path, connection)
            print(f"已保存连接 {args.connection}。")
            return 0
        connection = load_connection(path)
        if args.action == "auth":
            endpoint = connection.mcp_url if args.target == "mcp" else connection.api_base_url
            if not endpoint:
                raise ValueError("请先配置凭据对应的连接地址")
            from .credentials import credential_store, token_reference

            reference = token_reference(path, args.target, endpoint)
            store = credential_store()
            if args.operation == "set":
                store.set(reference, _read_secret())
            else:
                store.remove(reference)
            print("已更新系统密钥库。")
        elif args.action == "doctor":
            if args.transport == "http" and not connection.mcp_url:
                raise ValueError("请先配置只读 MCP URL")
            import asyncio

            from .clinic import doctor

            result = asyncio.run(doctor(connection, path, args.transport))
            print(json.dumps(result, ensure_ascii=True, indent=2))
            return 0 if result["ok"] else 1
        elif args.action == "mcp":
            import asyncio

            from .credentials import load_token
            from .gateway import APIBridge, run_stdio

            token = load_token(path, "api", connection.api_base_url)
            asyncio.run(
                run_stdio(
                    args.profile,
                    APIBridge(connection.api_base_url, token),
                    default_project_id=connection.default_project_id,
                    sidebar_studio_url=connection.studio_base_url if args.codex_sidebar else None,
                )
            )
        else:
            output_config(args, connection)
        return 0
    except (OSError, UnicodeError):
        print("VKS 连接器无法读取文件或访问系统密钥库，请检查本机路径与权限。", file=sys.stderr)
    except (TypeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
    return 1
