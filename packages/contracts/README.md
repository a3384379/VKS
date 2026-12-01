# 运行契约

2026-10-31 起以[自用知识工作流](../../docs/PERSONAL_WORKFLOW.md)为准。本目录是可更新的运行契约；`docs/design/contracts` 原件保持字节完整。审批、提交、签署、计划确认和采集审批接口已移除，内容不再脱敏。

V2 HTTP 使用 `v2_contracts.py` 模型；通过 `VKS_DATA_DIR=<隔离目录> uv run python scripts/freeze_v2_contracts.py` 冻结到 `openapi_2.0.json`。当前完整 HTTP 定义可从运行实例 `/openapi.json` 获取。

MCP 构建器合并基础、V2、V3 与 V4 工具。执行 `make contracts` 冻结 HTTP 定义并生成自包含的 `mcp_tools.resolved.json`。项目知识的读取和直接保存沿用现有权限。`get_prototype_action_context` 和 `save_business_point_binding` 使用 V3 HTTP 端点，分别读取精确版本的动作说明与保存带草稿版本的关联。

`scenario.schema.json` 定义有限声明式浏览器步骤和讲解图，保留 role、expected_results、disabled 断言及 wait_until。导入材料仅作为数据；原始字节、逻辑身份、不可变修订、证据和来源范围分别保存，不执行来源脚本。历史不可变定义中的审批注记仅在读取时兼容，不产生新审批状态。

3.0 资料包可通过 `prototypeManifest` 或 `prototypeManifests` 引用 `prototype_manifest.schema.json` 描述的侧车。侧车中的 PNG 必须属于同来源，且原字节、像素尺寸、视口和状态引用均可校验。可回导包可包含 `businessPointsManifest`，以同包的原文、动作和状态重建证据。

Studio 的 `studioManifest` 侧车保存原包闭包、DOM 目标、业务点及有序章节引用。它与顶层项目、基线、制品摘要和所选原文交叉校验。ZIP 原始输入以带原字节摘要的 Base64 字段封装，在 Studio 预检时由现有资料解析器检查内容和展开限额。`uiManifest.documents` 保存文档逻辑键和锁定章节，适用于导出路径与原身份不同的资料。普通 1.0 包仍可沿用旧字段。

V3 HTTP 定义见 `openapi_3.0.json`。读取选择准确 `analysis_set_id` 或 `release_id`。图像接口还需要 `page_revision_id`。导入确认、热区及业务点保存使用 `If-Match` 和 `Idempotency-Key`，以当前草稿的 `selection_version` 作为并发条件。

[成品库引用 Schema](document_references.schema.json)描述 HTML 封套 `schema_version: 1` 中可选的 `document_references` 扩展。[合成示例](document_references.example.json)覆盖可定位引用、内容变化、章节缺失和导出范围外目标。实际回读同时校验端点归属、正文摘要和 Unicode 源范围。`document_reference_manifest.schema.json` 描述可回导资料包中的引用声明侧车。

回导资料包按制品字节上限保存完整链接文字和地址，在导入时与原文精确核对。超过 4096 个 Unicode 码点的地址保留在资料包中，引用索引标为部分可用。

混合导入预检传 `artifact_ids`，返回 `202` 和任务 ID。预检任务结果包含 `preview_digest`、`selection_version` 及按资料划分的映射、问题和可选范围。确认传 `preview_id`、`preview_digest`、`analysis_set_id`、`selected_artifact_ids`。原单件预检及确认仍接受 `artifact_id`。项目菜单设置可提交 `menu_groups`，菜单分页返回当前可见页面的 `group_name`。

D2 P0 的 Studio HTTP 增量使用 `/api/v3/projects/{pid}/interactive`，请求与响应由 `interactive.py` 的 Pydantic 模型冻结。新入口复用当前业务点及章节保存服务；原始包按准确版本及完整资料权限读取。Studio 增量包含 `get_interactive_context`、`save_interactive_binding`、`get_workspace_document`、`save_workspace_document` 与 `export_workspace_documents`。会话和 MCP 共用保存、权限、版本与导出服务；保存和导出需幂等键，文档保存保留人工章节锁和历史修订。

模型连接配置通过 `/api/v1/projects/{pid}/model-connections` 统一保存与切换，`/models` 查询当前输入或已保存连接的模型目录，`/test` 发起固定消息的预算内测试。连接输入由 `ConnectionForm` 校验，模型策略增加所选连接 ID 和隔离凭据引用；旧 `model-default` 继续兼容，密钥不进入连接 DTO、数据库策略或审计响应。
