# VKS 5.0 开发预览的迁移与灾备

## 4.1 数据转换

以停写状态下的源目录和数据库为起点。准备独立目标，保留并验证旧实例备份。有自定义业务图谱位置时传入 `--graph-dir`。本地预检会创建临时数据库快照，并报告所需空间、缺失与坏对象、已登记旧清单和图谱侧文件。

```bash
uv run --frozen python scripts/migrate_v5.py --source "$VKS_SOURCE_DIR" --destination "$VKS_TARGET_DIR"
uv run --frozen python scripts/migrate_v5.py --source "$VKS_SOURCE_DIR" --destination "$VKS_TARGET_DIR" --apply
uv run --frozen python scripts/verify_v5_snapshot.py --data-dir "$VKS_TARGET_DIR"
```

PostgreSQL 在上述命令中都增加 `--postgres`。从安全的进程环境设置 `VKS_MIGRATION_SOURCE_DATABASE_URL` 和 `VKS_MIGRATION_TARGET_DATABASE_URL`，目标使用不同名称的空数据库。客户端工具使用与验收相同的 PostgreSQL 17.6 或包含 `pg_dump --restrict-key` 的匹配版本。使用本机或容器内客户端时，导入前都会确认它连接的是通过预检的同一个数据库。每次启动只连接其中一个实例的数据目录及数据库。迁移过程中保持源业务停写。数据库占用由 PostgreSQL 主机独立检查。

中断后使用相同源和目标重跑。检查点核对源数据库快照、旧发布清单与目标身份。迁移完成后，以隔离端口启动目标，核对历史保存版 ID、清单 SHA-256、关键文档、图谱、引用、原型和成品权限。已转换目录自动启用 5.0 存储。全新实例可设置 `VKS_OBJECT_STORAGE_FORMAT=vks-catalogue-1`。

续跑已验证的暂存区时，迁移命令会重新核对实例身份和 `object-storage-format`。格式标记缺失时从已经核对的迁移检查点重建，再校验对象与历史映射后发布。标记内容无效或实例身份不符时中止发布。

预检统计超过 64 KiB 的修订正文、证据摘录和主张。转换在目标实例将这些内容按原始 UTF-8 字节写入共享对象目录，保留修订与证据的 ID、元数据和摘要。SQLite 暂存库完成外置后会重建数据库文件。PostgreSQL 释放的空间可供同库重用，磁盘占用由单独的维护窗口处理。

每个旧保存版保留原清单 SHA-256，并登记一个受保留策略保护的状态根。原保存版仍可通过旧链接和旧清单读取。转换报告中的图谱覆盖区分准确绑定到保存版的侧文件和缺乏原始状态记录的保存版。目标确认会再次核对原清单、映射及状态根中的修订身份和摘要。

切换前可回到保留的 4.1 源实例。切换后的 5.0 写入由新的状态根和灾备保管，回到旧实例时需另行处理新增内容。

数据目录位于外接卷时，可将 `VKS_EXPECTED_INSTANCE_ID` 设为该实例 `owner-id` 文件中的标识。启动和写事务会核对卷上的实例身份。卷断开或标识有差异时，实例返回存储不可用。

## 增量备份与恢复

配置 `VKS_RESTIC_EXECUTABLE`、`VKS_RESTIC_SHA256`、`VKS_RESTIC_REPOSITORY` 和 `VKS_RESTIC_PASSWORD_FILE` 后，在 Studio 的「存储与备份」手工启动或启用计划。数据库快照和对象闭包同次汇总。恢复计划显示快照标识与清单摘要。

```bash
uv run --frozen python scripts/vks_restic_restore.py \
  --snapshot "$VKS_BACKUP_SNAPSHOT" \
  --expected-manifest-sha256 "$VKS_BACKUP_MANIFEST" \
  --destination "$VKS_RECOVERY_DIR" \
  --cache-dir "$VKS_RECOVERY_CACHE"
```

恢复会验证命名版、当前工作区和业务引用的对象闭包。备份中已隔离或已经进入删除的对象会从恢复副本的目录清单移除，缺少依赖且没有保留依据的上游对象也一并清理。恢复后可以重新上传相同内容，并生成新的物理存储代次。

PostgreSQL 恢复还需在进程环境设置 `VKS_RESTORE_DATABASE_URL` 指向空应用数据库，并提供同版本的 `pg_restore` 与 `psql`。连接地址使用单一主机、明确端口和数据库名，省略 URL 查询参数。接收数据库转储前，恢复客户端必须确认连接的是通过预检的同一个数据库。数据库导入、对象闭包校验和凭据撤销在同一个 PostgreSQL 事务中完成。对象目录安装成功后才提交事务。提交前发生可捕获错误时，数据库回滚，已经安装的本次恢复目录移回暂存区，原目标可以重试。

提交应答丢失时，恢复命令会查询准确事务标识。已提交则返回成功，已回滚则移回本次恢复目录。连接暂时不可用时保留目录并报告事务标识。在启动恢复实例前，管理员可对隔离数据库查询 `pg_xact_status('<事务标识>'::xid8)`，确认状态后再启动实例，或在已回滚的情况下将残留目录移到别处后重试。进程在报告事务标识前被强制终止时，先确认恢复连接已结束，再检查目标数据库。如果应用表仍为空，将残留目录移到别处，然后重试。如果应用表已提交，使用目标数据库和恢复目录核对必要对象闭包后再启动实例。此次验证包含进程强制终止，跨数据库与文件系统的实际掉电未验证。

恢复较早的 PostgreSQL 备份时，先在隔离目标执行当前版本的 Alembic 升级，再独立启动并用新实例凭据读回关键范围。版本载荷回收、restic 仓库的快照保留与清理、数据库的空间收缩是独立操作，各自查看临时空间与影响范围。

仓库维护预检可以单独运行。快照保留计划按实例过滤，物理回收预检统计整个仓库。

```bash
uv run --frozen python scripts/vks_restic_maintenance.py forget --data-dir "$VKS_TARGET_DIR" --keep-last 7
uv run --frozen python scripts/vks_restic_maintenance.py prune --data-dir "$VKS_TARGET_DIR"
```
