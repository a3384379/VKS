# VKL 成品库插件 5.2.1-rc.13

使用本机只读成品库 HTML 检索原文、查看业务流程和核对保存版本。插件接入方式与 Studio 在线接入分别配置。

## 安装与选库

VKS 指项目和在线 Studio Site。离线使用 VKL，MCP 服务和 Skill 均为 `vkl`。从旧名称迁移时，先安装新插件，保留原 `VKS_CONNECT_CONFIG_DIR` 与缓存设置。核实 `vkl_get_library_context` 的项目和保存版一致后，使用 `codex plugin remove vks@vks-local` 和 `codex plugin marketplace remove vks-local` 移除旧登记。独立 MCP 用户也应将旧离线服务键换为 `vkl`，保留原参数与环境设置。

解压对应操作系统和处理器架构的候选包。保留 `bin/`、`models/` 和 `skills/` 的相对位置。下面命令中的 `vks-connect` 使用包内程序的完整路径。Windows 使用 `bin/vks-connect.exe`。

- **Codex** 使用标准包内的本地插件市场。把下面的路径换成解压目录，注册后打开 VKL 面板选库，或从默认档案恢复。旧启动参数 `mcp --codex-library` 继续读取旧档案。[Codex 插件说明](https://learn.chatgpt.com/docs/plugins)
- **TRAE** 在 MCP 设置中选择本地运行，合并下文生成的 `mcpServers.vkl` 项。可通过「技能与命令」导入包内 `skills/vkl/SKILL.md`。TRAE 官方说明要求 `command` 路径中没有空格。[MCP 设置](https://docs.trae.cn/ide_add-mcp-servers) · [技能设置](https://docs.trae.cn/ide_skills)
- **Qoder Desktop** 在支持 MCP Apps 的版本中进入「扩展 → 插件 → 添加插件」，导入对应平台的 `vkl-qoder-…zip`。启用后，从侧栏「更多」打开 VKL，选择成品库并查看流程。「交给 Qoder 分析」打开带当前库和检索范围的草稿。缺少消息能力时可复制提问。[Qoder Desktop 本地导入与调试](https://docs.qoder.com/developers/app-plugins/quickstart#package-and-import-locally)

- **Qoder IDE** 在 MCP 设置中添加 STDIO，合并下文生成的 `mcpServers.vkl` 项。复制同一 Skill 到 `.qoder/skills/vkl/`。Qoder CLI 可运行 `qoder mcp add vkl -- /absolute/path/vks-connect mcp --library --host qoder`。[IDE MCP](https://docs.qoder.com/user-guide/chat/model-context-protocol) · [CLI MCP](https://docs.qoder.com/cli/mcp-servers) · [技能设置](https://docs.qoder.com/extensions/skills)

```sh
codex plugin marketplace add "/absolute/path/VKL"
codex plugin add vkl@vkl-local
```

以 TRAE 为例，其他宿主将 `trae` 换成 `qoder` 或 `generic`。使用 `codex` 可生成 Codex 独立 MCP 的 TOML 片段。同一客户端选用插件或独立 MCP 中的一种注册方式。

```sh
vks-connect library-config --host trae --command /absolute/path/vks-connect
vks-connect library use "/absolute/path/业务成品库.html" --host trae
vks-connect library doctor --host trae
```

可为 MCP、选库和诊断命令一致添加 `--library-profile <档案名>`。不同档案分别记住选库。所有命令统一传 `--config-dir` 或继承 `VKS_CONNECT_CONFIG_DIR` 时，可将档案写到指定本地盘。

## 查询、流程与原文

1. 让宿主调用 `vkl_get_library_context` 获取指纹，再用 `vkl_search_library` 查具体规则。读回决定结论的章节。文档工具可读目录和导出时实际包含的整篇 Markdown。
2. 用图谱目录、场景和有限追踪查看已记录的步骤、条件及影响边界。读回原文以核对图谱主张。准确的历史证据链接仅来自支持该定位的新导出。
3. 用工具返回的 `file_url` 核对原文。宿主打不开本机链接时，可在本机运行 `vks-connect library open --host trae --section-id <准确章节ID>`。图谱证据位置用 `--graph-ref`、`--scenario-key` 和 `--evidence-key` 一起打开。
4. 展开「成品库信息」可以核对项目、保存版本、本机路径、文件指纹、库格式版本和插件版本。
5. Codex 面板可切换「业务流程」，展开保存的场景和证据。严格视图内的查询应继续使用视图内的文档证据。
6. 在 Codex 面板输入关键词或问题后，按回车或点「本地检索」。需要分析时，可直接在 Codex 对话中提问，例如「用 VKS 当前成品库说明实收规则，并引用原文」。

## 本机检索缓存

本机磁盘缓存默认关闭。选库和启动宿主 MCP 时使用相同的 `VKS_CONNECT_LIBRARY_CACHE` 设置。

| 值 | 写入本机的内容 |
| --- | --- |
| `off` 或未设置 | 不写派生缓存 |
| `references` | 仅保存引用语法校验凭据与本机随机密钥，不含原文 |
| `terms` | 在引用校验记录之外保存章节词频 |
| `on` | 还会在支持私有文件权限检查和 SQLite 序列化的 POSIX 系统上保存查询索引，含章节正文、倒排数据和可容纳的本地向量 |

选择 `on` 后，至少 512 章且原文件不超过 64 MiB 的成品库可建立查询索引。首次选库期间建立索引。直接沿用已有档案时，首次完整读取后在后台建立索引。后续启动可加速普通关键词、本地混合检索与打开原文。首次加载本地模型仍需额外时间。

查询索引位于连接器配置根目录的 `library-cache/query/`。每库的 SQLite 与可选向量各限 32 MiB，全部查询索引共限 128 MiB。超限、损坏或无写入权限时，插件仍可读取原始 HTML。检索和打开章节前后均核验来源。长章节首次显示最多 8,000 字，点「继续阅读」可读取后续内容。

宿主过滤继承的环境变量时，在 MCP 服务器的 `env` 中设置 `VKS_CONNECT_LIBRARY_CACHE` 和 `VKS_CONNECT_CONFIG_DIR`。后者使用选库命令使用的同一配置根目录。

关闭所有使用同一档案的连接器进程后，可删除 `library-cache/` 下的派生缓存来释放空间。下次读取时可重新生成。设置 `VKS_CONNECT_LIBRARY_CACHE=off` 可关闭缓存。

## 更新、回退与卸载

TRAE、Qoder IDE 和通用客户端的 JSON 配置可由 `library-config --host trae --command <程序路径> --apply <配置路径>` 安装或更新。省略 `--apply` 时只预览配置。已有同名但归属不同的项目会提示冲突。卸载时可用同一宿主参数和 `--uninstall <配置路径>` 移除由连接器登记的项目。

- 将新包解压到并列的版本目录。保存旧目录，切换本插件的程序路径后运行 `library doctor`，再确认宿主列出了四个读取工具并能回读一个现有章节。
- 升级已经安装且启用的 Codex 本地插件时，使用新版包内的 `vks-connect library-upgrade --codex-marketplace <新版解压目录>`。请保留原市场目录，新版启动、工具发现或原文回读自检失败时，程序重新登记原市场并安装旧版。首次安装按本指南的 Codex 安装步骤执行。
- 使用 `library-config --apply` 安装或升级 JSON MCP 配置时，程序验证新启动入口。只更换程序路径时沿用已登记的启动参数和档案。失败恢复原有 VKS 条目，保留其他配置。未选库时检查工具和空选库提示。选择了成品库时，还会查验当前文件并回读一章。自检在本机执行。

- 卸载时移除宿主中的 VKL 注册项及专用于该实例的 Skill，再移除程序目录。成品库原文件和档案按用户需要保留。

包内 `build-info.json` 记录构建提交、版本、平台、模型摘要和签名状态。原生包运行验证、宿主实机试用和系统支持范围各有独立记录。
