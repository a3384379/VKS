# 本机成品库读取契约

四个新增工具注册于本机 stdio。所有请求固定 `library_ref`，成功以 `structuredContent.data` 返回，失败使用 `isError` 和结构化错误。

| 工具 | 读取范围 |
| --- | --- |
| `list_vks_library_graphs` | 匹配图谱、菜单和场景名称，返回固定句柄 |
| `read_vks_library_graph` | `overview`、分页 `scene` 或按准确场景和证据键的 `evidence` |
| `trace_vks_library_flow` | 按场景中保存的连线及明确影响边界追踪 |
| `read_vks_library_document` | 文档 `toc` 或完整 Markdown 的 `read` |

`scope` 指当前文件所含保存快照。图谱的 `source_scope` 指实际图谱来源。证据的 `origin` 描述原始依据，`readable_locator` 指当前文件内准确可读位置。正文按原始 Unicode 码点分页，`body_sha256` 对完整未渲染 UTF-8 正文计算。旧库读取历史归档时仍可给出本地正文及摘要，来源身份是 `null`。新格式历史链接同图谱、场景、证据键、原文修订和正文摘要绑定。

证据的 `reference_source` 是供渲染使用的补充定义，最多 4,000 字符。当前修订的 `reference_source_truncated` 为真时，部分定义因超过预算或超出可用阅读范围而未提供。辅助字段不计入正文字数、摘要或分页。

目录、图谱结构与追踪的 `scope_applied` 为 `library_only`。文档和图谱证据操作支持成对视图字段，`within_view` 的限制在服务端执行。目录只返回允许的条目，全文要求整个文档被选择。任何未能证明来源或超出范围的图谱证据均只返回错误。

图谱与证据游标绑定文件身份、请求分支、对象和范围。换路径且内容相同的后续请求可继续使用它，选库期间的在途结果由选择代次拦截。追踪上限为四跳、40 节点和 100 条边。资源达到限制后返回截断状态及原因。

机器可读契约由运行定义生成。 [vks-library-mcp.json](../../../packages/contracts/vks-library-mcp.json)
