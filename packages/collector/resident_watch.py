"""One local HTML file per existing VKS source. No browser, model or separate job queue."""

import calendar
import json
import time
from copy import copy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread

import httpx

from packages.analyzers.offline_prototype import HANDBOOK, PROTOTYPE, _handbook, _inflate, _scripts, handbook_toc
from packages.analyzers.vks_ingest import MAX_BUNDLE_BYTES, MAX_TRANSPORT_BYTES, _json

from .sync import atomic_private
from .windows_files import read_windows_html

RENEW_SECONDS = 25


def next_due(settings, previous):
    """Calendar schedules follow the Windows user's local time, including DST."""
    mode = settings["schedule"]
    if mode == "manual":
        return None
    if not previous:
        return 0
    if mode == "watch":
        return previous + 15
    if mode == "interval":
        return previous + settings["minutes"] * 60
    hour, minute = map(int, settings["daily"].split(":"))
    at = datetime.fromtimestamp(previous).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if mode == "monthly":
        for _ in range(2):
            day = min(settings.get("monthday", 1), calendar.monthrange(at.year, at.month)[1])
            at = at.replace(day=day)
            if at.timestamp() > previous:
                return at.timestamp()
            at = (at.replace(day=28) + timedelta(days=4)).replace(day=1)
    if mode == "weekly":
        at += timedelta(days=(settings.get("weekday", 1) - at.isoweekday()) % 7)
    if at.timestamp() <= previous:
        at += timedelta(days=7 if mode == "weekly" else 1)
    return at.timestamp()


def timestamp(value):
    return datetime.fromisoformat(value).timestamp() if value else 0


def iso(value):
    return datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z") if value else ""


def entry(path, raw):
    return {"path": path, "size": len(raw), "digest": sha256(raw).hexdigest()}


def handbook_members(raw):
    blocks = _scripts(
        raw,
        {
            HANDBOOK: "application/octet-stream",
            "fh-pack-meta": "application/json",
            PROTOTYPE: "application/octet-stream",
        },
    )
    if PROTOTYPE in blocks or HANDBOOK not in blocks or "fh-pack-meta" not in blocks:
        raise ValueError("请核对手册格式")
    inner = _inflate(blocks[HANDBOOK], handbook=True)
    bodies, paths, placement, seen = {}, {}, {}, set()
    total = 0
    for path, body in _handbook(inner, _json(blocks["fh-pack-meta"].encode()), paths=paths):
        total += len(body)
        if total > MAX_BUNDLE_BYTES or path.casefold() in seen or "\x00" in body.decode("utf-8-sig"):
            raise ValueError("手册容量、路径或正文不符合要求")
        seen.add(path.casefold())
        bodies[path] = body
    toc = handbook_toc(inner, paths, placement=placement)
    return [({**entry(p, bodies[p]), **placement.get(p, {})}, bodies[p]) for p in toc["order"]]


def stamp(path):
    info = path.stat(follow_symlinks=False)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def stable_read(path, limit, wait, reader=read_windows_html):
    before = stamp(path)
    if not 0 < before[2] <= limit or wait(2) or stamp(path) != before:
        raise OSError("文件暂不可用")
    raw = reader(path, limit)
    if len(raw) != before[2] or stamp(path) != before:
        raise OSError("文件正在变化")
    return raw, before


def synchronize(client, state, path, directory, stop, *, reader=read_windows_html):
    """Advance the local checkpoint only after an unambiguous server result."""
    limit = min(MAX_TRANSPORT_BYTES, state["settings"].get("html_mb", 128) * 1048576)
    raw, before = stable_read(path, limit, stop.wait, reader)

    def check():
        if stop.is_set() or stamp(path) != before:
            raise OSError("文件或设备状态已变化")

    item = entry(path.name, raw)
    manifest = {"files": [item]}
    check()
    plan = client.preview(manifest)
    if not plan["changes"] and state.get("confirmed"):
        return {"count": 0}
    uploads = {}
    if plan["changes"] and plan.get("format") == "charge-handbook":
        members = handbook_members(raw)
        if plan.get("compare_members"):
            manifest["members"] = [row for row, _ in members]
            check()
            plan = client.preview(manifest)
            selected = set(plan["changes"])
            if selected:
                package = b"VKS1" + b"".join(body for row, body in members if row["path"] in selected)
                check()
                manifest["member_upload"] = client.upload("members", package)
    if plan["changes"] and "members" not in manifest:
        if b"\0" in raw:
            raise ValueError("HTML 含无效字符")
        raw.decode("utf-8-sig")
        check()
        uploads[path.name] = client.upload(item["digest"], raw)
    check()
    return client.commit(directory, {**manifest, "uploads": uploads, "version": plan["version"]})


class Watch:
    def __init__(self, client, path, kind, directory, report, *, reader=read_windows_html, proxy_port=None):
        self.proxy_port = proxy_port
        self.client, self.path, self.kind = client, Path(path), kind
        self.directory = directory
        self.report, self.reader = report, reader
        self.checkpoint = directory / (client.binding + ".state")
        self.stop = Event()
        self.stop_batch = Event()
        self.wake = Event()
        self.requested = Event()
        self.due = None

    def close(self):
        self.stop.set()
        self.stop_batch.set()
        self.wake.set()

    def scan(self):
        self.requested.set()
        self.wake.set()

    def save(self, last, dirty, before=None):
        atomic_private(self.checkpoint, json.dumps({"last": last, "dirty": dirty, "stamp": before}).encode())

    def transfer(self, state):
        # The transfer retains its original lease even if a heartbeat observes a takeover.
        bound = copy(self.client)
        done = Event()

        def renew():
            while not done.wait(RENEW_SECONDS):
                try:
                    status = self.client.heartbeat(iso(self.due))
                    if status["paused"] or self.client.lease != bound.lease:
                        self.stop_batch.set()
                        return
                except (httpx.HTTPError, ValueError, TypeError, KeyError):
                    self.stop_batch.set()
                    return

        self.stop_batch.clear()
        if self.stop.is_set():
            raise InterruptedError
        thread = Thread(target=renew, daemon=True)
        thread.start()
        try:
            return synchronize(bound, state, self.path, self.directory, self.stop_batch, reader=self.reader)
        finally:
            done.set()
            thread.join()

    def tick(self):
        state = self.client.heartbeat(iso(self.due))
        if state["paused"]:
            self.due = None
            self.report("已在 Studio 暂停")
            return 30
        if (
            self.kind not in ("handbook", "prototype")
            or not state.get(self.kind)
            or self.path.name[:64] != state["label"]
        ):
            raise ValueError("来源不匹配")
        local = json.loads(self.checkpoint.read_bytes()) if self.checkpoint.exists() else {}
        if self.stop.is_set():
            return 0
        recovered = self.client.recover(self.directory)
        last = local.get("last", timestamp(state.get("checked")))
        self.due = next_due(state["settings"], max(last, timestamp(state.get("scheduled_at"))))
        now = time.time()
        if (
            not recovered
            and not local.get("dirty")
            and not self.requested.is_set()
            and not state["scan"]
            and (self.due is None or self.due > now)
        ):
            self.report(
                "等待手动检查"
                if self.due is None
                else "下次检查 " + datetime.fromtimestamp(self.due).strftime("%m-%d %H:%M:%S")
            )
            return 30 if self.due is None else min(30, self.due - now)
        if (
            state["settings"]["schedule"] == "watch"
            and not self.requested.is_set()
            and not state["scan"]
            and not recovered
            and not local.get("dirty")
            and last <= now < last + 120
            and local.get("stamp") == list(stamp(self.path))
        ):
            self.due = now + 15
            self.report("文件监测中")
            return 15
        self.requested.clear()
        self.save(last, True)
        self.report("正在核对文件")
        before = stamp(self.path)
        result = self.transfer(state)
        # Recheck even a successful receipt. An editor can replace the file while
        # the server is applying this version. Keep dirty until the next inventory.
        if result.get("replan") or stamp(self.path) != before:
            return 3
        last = time.time()
        self.save(last, False, before)
        self.due = next_due(state["settings"], last)
        self.report("本次更新 " + str(result["count"]) + " 项" if result["count"] else "已核对，无正文变化")
        return 1

    def run(self):
        failures = 0
        try:
            while not self.stop.is_set():
                self.wake.clear()
                try:
                    if self.proxy_port is not None:
                        self.client.set_proxy_port(self.proxy_port())
                    delay = self.tick()
                    failures = 0
                except Exception as exc:  # noqa: BLE001 - isolate each worker and never log secrets or local paths
                    code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                    if code in (401, 403):
                        self.report("设备授权失效或入口未开放，请核对连接")
                        return
                    delay = (5, 15, 30, 60, 120, 300)[min(failures, 5)]
                    failures += 1
                    reason = (
                        "文件不可用或内容无效"
                        if isinstance(exc, (ValueError, OSError))
                        else "服务返回 " + str(code)
                        if code
                        else "连接中断"
                        if isinstance(exc, httpx.TransportError)
                        else "检查失败"
                    )
                    self.report(f"{reason}，{delay} 秒后重试")
                self.wake.wait(delay)
        finally:
            self.client.close()
