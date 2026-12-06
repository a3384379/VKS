# 退款图谱合成回归样例

两份 Markdown 是隔离 SQLite 回归的固定输入。验证从无资料缺口的已保存图谱开始，按原句、字符范围和章节修订更新同一个旧节点。两份资料对回写失败后的动作给出了冲突规则。

在仓库根目录运行以下用例。把 `VKS_REFUND_REPLAY_DIR` 指向雷电盘测试卷上的新目录。

```sh
uv run pytest -q --basetemp "$VKS_REFUND_REPLAY_DIR" \
  tests/versioning/test_graph_evolution.py::test_manual_evolution_preserves_keys_freezes_history_and_replays_receipt \
  tests/versioning/test_graph_business_issues.py::test_business_issue_lifecycle_requires_evidence_and_keeps_graph_revision
```

退款用例在自己的临时目录生成 `refund-graph-evidence.zip`，包含两份输入、旧保存版与采用后的场景快照、采用回执及保存版事实。用例会重放采用请求、核对原文章节，并回读恢复后的事实记录。业务问题用例会验证只有制度来源、缺少实际反证时，确认请求返回 422。
