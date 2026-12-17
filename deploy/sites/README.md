# 知境 Studio 私有 Sites

站点部署 Studio 的 Vite 构建产物和同源 API 代理。Mac 网关连接正在使用的 Studio，数据库、模型、任务和资料由同一个 Mac 实例管理。

## 构建与部署

1. 保持 Mac Studio 运行。网关默认转发到 `127.0.0.1:5193`，可通过 `VKS_STUDIO_PORT` 指定其他现有实例。
2. 创建所有者私有 Sites，在独立源码目录写入平台生成的 `.openai/hosting.json`。构建 Studio 后执行 `node deploy/sites/stage.mjs <Sites 源码目录>`。该命令只复制生产构建和 Worker 源码。通过 Sites 流程运行该目录的 `npm run build`、保存和部署。
3. 在 Mac 设置 `VKS_SITES_ORIGINS` 为实际 Sites HTTPS 来源，用 `node deploy/sites/mac-gateway.mjs` 启动网关。网关从标准输入或 `VKS_SITES_GATEWAY_TOKEN` 读取随机共享凭据，默认仅监听 `127.0.0.1:5294`。
4. 将命名 Cloudflare Tunnel 和 Access 服务策略指向网关，为 Sites 设置服务端变量 `VKS_MAC_GATEWAY`、`VKS_SITES_GATEWAY_TOKEN`、`CF_ACCESS_CLIENT_ID` 和 `CF_ACCESS_CLIENT_SECRET`。站点凭据需通过 Sites 机密管理设置。重新部署保存版本使配置生效。

## 远程编辑 MCP

站点通过 `POST /mcp` 提供文档和图谱编辑。打包会声明 `mcp` 能力，Sites 为已有私有站点注册接入入口。用站点所有者账号连接 Site 提供的应用即可在受支持的 Codex 中使用。

Mac 网关需要 `VKS_SITES_MCP_OWNER_EMAIL` 和 `VKS_SITES_MCP_TOKEN_FILE`。前者匹配 Sites 验证的所有者邮件，后者指向由网关账户持有的 0600 私有文件，内容是 VKS 项目令牌。令牌需要 `knowledge:read` 与 `knowledge:edit`，图谱引用受限来源时还须有相应读取权限。通过 `import_business_graph_supplements` 提交补充正文还需要 `source:import`、`source:read` 和 `trace:read`。Site 工作进程只传递受信身份到 Mac，凭据文件留在 Mac。专用令牌过期或撤销后，编辑会按 VKS 权限拒绝。

独立 MCP 客户端可通过同域的 `POST /vks-mcp` 直连。该接口同时校验站点服务访问头 `OAI-Sites-Authorization` 和 VKS 项目令牌 `Authorization`。两者均使用 Bearer 格式，从客户端的凭据存储注入。直连调用始终以调用方提供的 VKS 凭据为准。Site 的远程工具只包含项目发现、工作区、文档、保存版和关联图谱接口。

```toml
[mcp_servers.vks_site]
url = "https://<private-site>/vks-mcp"
bearer_token_env_var = "VKS_PROJECT_TOKEN"
env_http_headers = { "OAI-Sites-Authorization" = "VKS_SITE_ACCESS_HEADER" }
```

`VKS_PROJECT_TOKEN` 的值是项目令牌本身。`VKS_SITE_ACCESS_HEADER` 的值包含 `Bearer ` 前缀。用所在环境的凭据存储注入这两个变量。

## 本机预览与检查

网关可为本机预览添加 `http://127.0.0.1:5293` 到逗号分隔的来源列表。运行 `node deploy/sites/preview.mjs <Sites 源码目录>/client`，在标准输入提供同一网关凭据。预览使用相同 Worker 逻辑，只监听回环地址。

`node --test deploy/sites/worker.test.mjs deploy/sites/stage.test.mjs` 检查身份校验、跨来源写保护、静态资源缓存和跨版本打包、Cookie 与条件请求转发。`uv run pytest -q tests/interactive/test_prototype_revalidation.py` 使用独立回环 API 和 Mac 网关验证条件响应的正文大小、权限及完整性。

站点首次打开知识文档时显示总览。文档和章节链接直接定位到指定内容。原型标签通过站点会话读取并校验原始资料，在浏览器中使用独立的不透明来源运行。原型可以操作界面和本地嵌套页面，其网络请求受浏览器策略限制。原型运行所需的文件随 Studio 构建部署。原样手册在本机 Studio 打开。

有导入权限的账号可以在「资料管理」使用「上传新版本」更新交互原型或知识文档，完成「解析并预览」后启用。回源 API 创建上传会话后，Sites Worker 将上传地址转换成同站点的项目上传路径，文件仍由 Mac 上的 VKS 校验和保存。上传遇到临时连接故障时，页面在原上传会话中最多自动重传四次。

打包会用本机 Python 生成带版本指纹的文档助手外壳并压缩。Worker 仅对当期生产构建清单和随 Studio 打包的指纹资源启用私有浏览器缓存。下一次在同一 Sites 源码目录打包时会保留上一版指纹资源，让旧标签页能继续加载；入口 HTML 和 API 每次都经过现有授权流程。

浏览文档时站点预热文档助手外壳，只有遇到 Mermaid 图表才加载图表引擎。已指定草稿的入口同时读取草稿目录，等工作区确认同一选择版本后再展示。文档页拿到当前授权目录即可用低优先级预取当前原型。Mac 网关可以压缩传输，浏览器解压后核对原始摘要。浏览器按账号和原件摘要保存最多两份已验证原型，总计不超过 24 MiB，退出工作台时清除。再次打开时，Mac 的 API 在验证当前权限、准确版本和原件摘要并写入访问审计后返回 304，从 API 到网关及客户端均无需传输正文。应同时更新 Mac 上的 API 和网关以启用条件请求。

### 回源中断与增量保存

可选服务端变量 `VKS_MAC_GATEWAY_FALLBACK` 指向同一台 Mac、同一实例及鉴权策略的备用 HTTPS 入口。只配置自己控制的入口。主入口断开或网关故障时，GET、HEAD、列举、明确允许的 MCP 查询、图谱保存以及下列有回执的 MCP 写入至多切换一次。调用取消、业务校验失败及其他写入不会自动重发。图谱保存会先按用户、项目、图谱、基线与请求内容核对写入回执。临时隧道重建后须更新对应地址并重新部署。两条隧道仍共用 Mac、网络和网关；长期使用建议配置固定域名的命名隧道。

### 临时双线路的恢复

- 保存文档、保存快照须有非空且符合契约的 `idempotency_key`，独立核实须有 UUID 格式的 `operation_id`。站点只在连接异常、响应中断或上游网关故障时向另一入口转发原请求字节，不创建新编号。业务错误、主动取消、缺少标识、自动补证及未列出的写入不重发。两端必须共用实例、身份、幂等记录和资料权限。
- Mac 用 launchd 每分钟运行 `scripts/vks_tunnel_guard.py --root <日常卷> --origin <站点来源> --labels <主服务标签> <备用服务标签>`。先核对本机网关，再经两个公开 HTTPS 入口校验实际实例和启动标识。仅凭连接数不能判定正常。探测禁止跳转。连续三轮异常且无在途请求、无新流量时，复查后一次只重启一条线路，冷却五分钟。整机离线或本地服务不可用时保留原地址，避免反复重启。
- 加 `--routes` 只探测，返回通过验证的入口。临时入口变化后，需要单独的 Sites 配置任务更新两个网关地址，重新部署同一私有保存版，再经 Site 调用只读 MCP 查询。此任务依赖已登录的 Codex 设备在线。不要把网关令牌、回执或含凭据的日志提交到仓库。使用固定域名后应停用临时线路轮换。

### 图谱静态资源和浏览器缓存

工作台、图谱和预览资源保持同源，协议与连接池由浏览器和托管层协商。图谱工具和富文本按需加载，首节点就绪后再预热预览。稳定的框架、图标和图谱共享代码分别打包，减少小文件。入口校验与工作台代码并行，登录、项目及权限检查保持原流程。

托管层可能将指纹资源的缓存头改为每次验证。托管入口注册同源的 `/studio-cache.js`，本机工作台不注册。打包时仅将当前版本不超过 1 MiB 的指纹脚本和样式列入清单，写入浏览器缓存前核对文件的 SHA-256。前一版标签页可从站点读取保留的旧文件。新缓存脚本激活时清理自己缓存里已过期的文件，不操作其他缓存。首次启动前加载的静态文件只通过 `only-if-cached` 从本机 HTTP 缓存补齐。浏览器禁用此功能或本机配额不足时走正常网络加载。

入口、导航、账号、API、文档内容、原型和带参数的请求不走这层缓存。登录、退出和原型条件请求保持原流程。使用 `node --test deploy/sites/*.test.mjs` 核对生成清单、校验失败、隔离和更新清理。

2026-12-17 用云收费同一隔离副本、Chrome 1440 × 900、模拟延迟 150 毫秒及 v162 实测的静态响应头，直达收费台图谱。每版三个独立浏览器上下文，每个上下文依次打开三次，计时至画布可见及首节点关联文档可见。首次画布中位数从 1459 降到 854 毫秒，第二次从 1340 降到 695 毫秒。首次节点资料中位数从 1621 降到 1017 毫秒。首节点就绪时已完成的构建资源从 37 个减至 17 个，另有一次缓存脚本请求。第二次打开后再观察 1050 毫秒，服务端记录到的构建资源请求从 37 个减至 0 个。缓存脚本自身仍可检查更新。这里的页面计时只反映隔离环境。
