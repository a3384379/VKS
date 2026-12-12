"""只读检查 VKS-Daily。按实际分配块统计，同一硬链接只计一次，不显示凭据或资料名。"""
import argparse
import json
import os
import stat
from collections import Counter
from pathlib import Path

VOLUME = Path("/Volumes/VKS-Daily")
GIB = 1024 ** 3


def walk(root, device):
    with os.scandir(root) as entries:
        for entry in entries:
            try:
                s = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if s.st_dev != device:
                continue
            if stat.S_ISDIR(s.st_mode):
                yield from walk(entry.path, device)
            else:
                yield Path(entry.path), s


def report(volume, *, expected_gib=0):
    if not os.path.ismount(volume):
        raise SystemExit("未挂载 VKS-Daily，请先核对挂载点。")
    release = json.loads((volume / "maintenance/current-release.json").read_text())
    if Path(release["data"]).resolve() != volume / "data":
        raise SystemExit("日常实例目录不匹配，跳过统计。")
    base = volume / "backups"
    backups = [p for p in base.glob("before-*") if not p.is_symlink() and p.is_dir()]
    alarms = []
    for key in ("backup", "followup_backup"):
        if not release.get(key) or not Path(release[key]).is_dir():
            alarms.append("当前发行记录中的备份目录缺失 " + key)

    objects = set()
    duplicate_bytes = 0
    raw_databases = 0
    partial = 0
    seen = set()
    groups, detail = Counter(), Counter()
    device = volume.stat().st_dev
    for path, st in walk(volume, device):
        parts = path.relative_to(volume).parts
        if st.st_ino in seen:
            continue
        seen.add(st.st_ino)
        allocated = st.st_blocks * 512
        groups[parts[0]] += allocated
        if parts[:2] == ("data", "upload-parts") and path.suffix == ".part":
            partial += allocated
        if parts[0] == "backups" and len(parts) >= 3:
            key = parts[2]
            kind = ("资料对象" if key == "objects" else "项目数据库" if key in ("vks.db", "vks.db.gz")
                    else "向量库" if key in ("rag-vectors.sqlite", "rag-vectors.sqlite.gz") else "其他")
            detail[kind] += allocated
            if key in ("vks.db", "rag-vectors.sqlite"):
                raw_databases += allocated
            if key == "objects" and stat.S_ISREG(st.st_mode) and len(path.name) == 64:
                identity = (path.name, st.st_size)
                if identity in objects:
                    duplicate_bytes += allocated
                objects.add(identity)
    stats = os.statvfs(volume)
    free = stats.f_frsize * stats.f_bavail / GIB
    capacity = stats.f_frsize * stats.f_blocks / GIB
    print(f"卷容量 {capacity:.2f} GiB，已用 {capacity-free:.2f} GiB，可用 {free:.2f} GiB")
    print(f"部署目录 {len(backups)} 个，其中含资料对象目录 {sum((p/'objects').is_dir() for p in backups)} 个。是否能恢复需另行验证。")
    for key, size in groups.most_common():
        print(f"{key:<22} {size/GIB:8.2f} GiB")
        if key == "backups":
            for label, n in detail.most_common():
                print(f"    {label}  {n/GIB:.2f} GiB")
    print(f"未压缩的备份数据库 {raw_databases/GIB:.2f} GiB，未完成上传 {partial/GIB:.3f} GiB")
    print(f"同名同大小的独立备份对象约 {duplicate_bytes/GIB:.2f} GiB，仅为候选，处理前须逐一核对摘要。")
    if free < 16:
        alarms.append("可用空间不足 16 GiB，建议暂停非必要的大文件写入，优先排查。")
    elif free < 32:
        alarms.append("可用空间不足 32 GiB，建议复核历史备份、归档和回收预览。")
    if groups["backups"] > 40 * GIB:
        alarms.append("历史备份超过 40 GiB，建议按恢复点清单复核。")
    print("只读统计，未执行删除、压缩、备份或服务变更。")
    for message in alarms:
        print("提醒  " + message)


    return free >= expected_gib + 16


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-gib", type=float, help="计划额外写入的峰值 GiB，包含临时副本。空间不足时退出码为 2。")
    args = parser.parse_args()
    if args.expected_gib is not None and not 0 <= args.expected_gib < float("inf"):
        parser.error("峰值必须为非负有限数值。")
    enough = report(VOLUME, expected_gib=args.expected_gib or 0)
    if args.expected_gib is not None and not enough:
        parser.exit(2, "峰值写入后不足 16 GiB。请先缩小写入范围或释放空间。\n")


if __name__ == "__main__":
    main()
