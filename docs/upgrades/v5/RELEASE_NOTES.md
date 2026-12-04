# VKS 5.0.0-alpha.1 开发预览

Studio 的「版本管理」可查看自动记录与命名版、固定版本阅读、比较两版和恢复项目或单份资料。恢复成功后定位到新提交。大范围恢复在后台流式校验对象，工作区有新编辑时需要重新确认计划。共享的原型文件、正文、证据和向量由其准确内容标识复用。

5.0 提供按保存版本检索及回读的 MCP 工具、只读离线成品，以及对象占用统计、保留策略和 restic 增量灾备。4.1 保存版可在迁移后按原 ID 与清单摘要回读。兼容范围见[实施记录](IMPLEMENTATION.md)。

## 启动隔离预览

在当前版本工作树准备仓库依赖。以下 macOS 命令使用系统临时卷上的独立目录和端口。Runtime 来源密钥所在的卷需要启用文件所有权。初始本机测试账户由启动器准备。

```bash
make install
preview_dir=$(mktemp -d "${TMPDIR:-/tmp}/vks5-preview.XXXXXX")
env -u VKS_DB_HOST -u VKS_SELF_GUIDE_BUILD -u VKS_EXPECTED_INSTANCE_ID \
  -u VKS_RUNTIME_DATA_DIR -u VKS_BUSINESS_GRAPH_DIR \
  VKS_DATABASE_URL="sqlite:///$preview_dir/vks.db" \
  VKS_OBJECT_STORAGE_FORMAT=vks-catalogue-1 VKS_TASK_MODE=local \
  ./scripts/start-studio.sh --data-dir "$preview_dir" \
  --api-port 59280 --studio-port 59281 --runtime-port 59282
```

打开 [隔离 Studio](http://127.0.0.1:59281)，创建测试项目、导入资料，在「版本管理」命名当前版本。再次修改后，比较两版，从历史版恢复一份资料，核对恢复记录和当前正文。

## 升级与回退

4.1 实例升级前先保留源目录和数据库，把迁移结果写到独立目标。在目标验证历史、权限、对象和灾备，再决定日用切换。切换前可从保留的 4.1 源启动。切换后的 5.0 新写入需要通过 5.0 备份保全。操作命令与 PostgreSQL 范围见[迁移与灾备](MIGRATION.md)。

## 验收范围

macOS arm64、SQLite 和 PostgreSQL 的隔离实测覆盖迁移、REST、MCP 和灾备。VKS 自用手册已完成隔离同步和保存版回读。Windows 10/11、真实日用试点及外部模型仍待验收。4 GiB、200 文档与 5 万关系的本地容量样本中，200 次保存 P95 为 652.26 毫秒，10 次单篇恢复 P95 为 1,027.45 毫秒。样本、源码快照及结果见[验证记录](VERIFICATION.md)。
