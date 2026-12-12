"""Poll locally authorized directories and resume the exact sync receipt."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from time import monotonic
from unicodedata import normalize
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from .snapshots import IGNORED, MAX_FILES, SECRET_NAMES, CollectionError, included
from .sync import atomic_private

DEBOUNCE_SECONDS = 1.0
RECONCILE_SECONDS = 120.0
HEARTBEAT_SECONDS = 30.0
STATE_FILE = "directory-status.json"
CONTROL_FILE = "directory-control.json"
CONTROLS = {"pause", "resume", "scan", "replay"}


def directory_stamp(root):
    """Use metadata as a change hint. Only the authorized snapshotter reads bytes."""
    root = Path(root)
    if not root.is_dir() or root.is_symlink() or getattr(root, "is_junction", lambda: False)():
        raise CollectionError("VKS_SOURCE_READ_FAILED", "授权来源目录暂不可读取")
    entries, identities = {}, set()
    directories = visited = 0

    def scan(folder, prefix="", depth=0):
        nonlocal directories, visited
        directories += 1
        if depth > 64 or directories > 10_000:
            raise CollectionError("VKS_LIMIT_EXCEEDED", "来源目录层级或数量超限")
        with os.scandir(folder) as iterator:
            for entry in iterator:
                visited += 1
                if visited > 100_000:
                    raise CollectionError("VKS_LIMIT_EXCEEDED", "来源目录条目数量超限")
                name = entry.name.casefold()
                if name in IGNORED or name in SECRET_NAMES or name.startswith(".env") or entry.is_symlink():
                    continue
                relative = prefix + entry.name
                if isinstance(folder, Path) and getattr(Path(entry.path), "is_junction", lambda: False)():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if isinstance(folder, int):
                        child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
                        try:
                            scan(child, relative + "/", depth + 1)
                        finally:
                            os.close(child)
                    else:
                        scan(Path(entry.path), relative + "/", depth + 1)
                    continue
                if not included(relative):
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise CollectionError("VKS_SOURCE_READ_FAILED", "来源含无法读取的特殊文件")
                identity = normalize("NFC", relative).casefold()
                if identity in identities:
                    raise CollectionError("VKS_SYNC_PATH_CONFLICT", "来源含大小写或 Unicode 写法冲突的路径")
                identities.add(identity)
                info = entry.stat(follow_symlinks=False)
                entries[relative] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                if len(entries) > MAX_FILES:
                    raise CollectionError("VKS_LIMIT_EXCEEDED", "来源文件数量超限")

    try:
        if os.name == "nt":
            scan(root)
        else:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                scan(root_fd)
            finally:
                os.close(root_fd)
        return entries
    except OSError:
        raise CollectionError("VKS_SOURCE_READ_FAILED", "授权目录检查失败；保留上次同步游标") from None


class DirectoryWatch:
    def __init__(self, agent, profile, client, *, clock=monotonic):
        if profile.provider != "directory":
            raise CollectionError("VKS_INVALID_INPUT", "目录监听需要已授权的本机目录")
        self.agent, self.profile, self.client, self.clock = agent, profile, client, clock
        self.interval = profile.interval_seconds
        self.next_check = 0.0
        self.root = Path(profile.root)
        self.base = agent.paths(profile)
        self.lock = RLock()
        self.paused = False
        self.closed = False
        self.session = str(uuid4())
        self.stamp = self.checked = self.inflight_stamp = None
        self.changed_at = self.scanned_at = self.next_poll = 0.0
        cursor_path = self.base / "cursor.json"
        try:
            cursor = json.loads(cursor_path.read_bytes())
            if not isinstance(cursor, dict) or cursor.get("consent_sha256") != profile.consent_sha256:
                raise ValueError
        except FileNotFoundError:
            cursor = {}
        except (OSError, ValueError):
            raise CollectionError("VKS_SYNC_SCOPE_CHANGED", "无法核对监听游标与本机授权配置") from None
        self.last_status = self._persist("watching", cursor)

    def _persist(self, state, result=None, code=None, *, checked=True):
        result = result or {}
        delta = result.get("delta", {})
        previous = getattr(self, "last_status", {})
        stamp = datetime.now(UTC).isoformat()
        status = {
            "project_id": self.profile.project_id,
            "watch_session": self.session,
            "analysis_set_id": self.profile.analysis_set_id
            or result.get("analysis_set_id")
            or previous.get("analysis_set_id"),
            "base_url": self.profile.base_url,
            "source_key": self.profile.source_key,
            "state": "disconnected" if self.closed else "paused" if self.paused else state,
            "checked_at": stamp if checked else previous.get("checked_at", stamp),
            "heartbeat_at": stamp,
            "last_synced_at": result.get("last_synced_at") or previous.get("last_synced_at"),
            "job_id": result.get("job_id", previous.get("job_id")),
            "error_code": code,
            "changes": {key: len(delta.get(key, ())) for key in ("added", "modified", "removed", "moved")}
            if delta
            else previous.get("changes", {}),
        }
        atomic_private(self.base / STATE_FILE, (json.dumps(status, ensure_ascii=False) + "\n").encode())
        self.last_status = status
        return status

    def pause(self):
        self.paused = True
        return self._persist("paused", code=self.last_status.get("error_code"), checked=False)

    def resume(self):
        self.paused = False
        self.next_poll = self.next_check = 0.0
        return self._persist("watching", checked=False)

    def close(self):
        self.closed = self.paused = True
        return self._persist("disconnected")

    def scan_once(self, *, force=False, replay=False):
        with self.lock:
            return self._scan_once(force, replay)

    def _scan_once(self, force, replay):
        if self.closed:
            return self.last_status
        try:
            control = json.loads((self.base / CONTROL_FILE).read_bytes())
            (self.base / CONTROL_FILE).unlink(missing_ok=True)
        except (OSError, ValueError):
            control = {}
        if control.get("watch_session") == self.session:
            action = control.get("action")
            if action == "pause":
                return self.pause()
            if action == "resume":
                self.resume()
            force = force or action == "scan"
            replay = replay or action == "replay"
        now = self.clock()
        if now < self.next_poll and not (force or replay):
            return self.last_status
        if self.paused and not (force or replay):
            self.next_poll = now + HEARTBEAT_SECONDS
            return self._persist("paused", code=self.last_status.get("error_code"), checked=False)
        try:
            pending = self.base / "pending.json"
            if pending.is_file():
                if self.last_status["state"] in {"failed", "cancelled", "conflict"} and not replay:
                    self.next_poll = now + HEARTBEAT_SECONDS
                    return self._persist(self.last_status["state"], code=self.last_status.get("error_code"), checked=False)
                result = self.agent.sync_once(self.profile, self.client, retry_failed=replay, keep_target=True)
                self.next_poll = now + 3.0
                if result["state"] == "succeeded" and self.inflight_stamp is not None:
                    self.checked, self.scanned_at = self.inflight_stamp, now
                    self.next_check = now + self.interval
                    self.inflight_stamp = None
                code = result.get("error_code")
                return self._persist(
                    "conflict" if code == "VKS_SYNC_DOCUMENT_CONFLICT" else result["state"], result, code
                )
            # Commands, job polling and heartbeats remain responsive between scans.
            if now < self.next_check and not (force or replay):
                self.next_poll = min(self.next_check, now + HEARTBEAT_SECONDS)
                return self._persist(self.last_status["state"], checked=False)
            current = directory_stamp(self.root)
            if self.stamp != current:
                self.stamp, self.changed_at = current, now
                if not force:
                    return self._persist("pending")
            reconcile_due = self.checked is None or now - self.scanned_at >= RECONCILE_SECONDS
            if now - self.changed_at < DEBOUNCE_SECONDS and not force:
                return self.last_status
            # Recover from a failed or interrupted observation by verifying the source once,
            # even when the metadata matches the last committed snapshot.
            transient = self.last_status["state"] in {"pending", "unavailable", "conflict"}
            if current == self.checked and not (force or reconcile_due or transient):
                if now >= self.next_poll:
                    self.next_check = now + self.interval
                    self.next_poll = now + 3.0
                    return self._persist(self.last_status["state"])
                return self.last_status
            self.inflight_stamp = current
            result = self.agent.sync_once(self.profile, self.client, retry_failed=replay, keep_target=True)
            if result["state"] in {"succeeded", "unchanged"}:
                self.checked, self.scanned_at = current, now
                self.next_check = now + self.interval
                self.inflight_stamp = None
            self.next_poll = now + (0.0 if result["state"] in {"succeeded", "unchanged"} else 3.0)
            return self._persist(result["state"], result, result.get("error_code"))
        except CollectionError as error:
            self.next_poll = now + 10.0
            return self._persist(
                "conflict"
                if error.code
                in {
                    "VKS_SYNC_DOCUMENT_CONFLICT",
                    "VKS_SYNC_PATH_CONFLICT",
                }
                else "unavailable",
                code=error.code,
            )


def local_directory_request(directory, request, origin):
    """Use only existing live profiles. The browser has no filesystem parameters."""
    project, analysis = request.get("project_id"), request.get("analysis_set_id")
    UUID(project)
    if analysis:
        UUID(analysis)
    action = request.get("action", "status")
    if action not in CONTROLS | {"status"}:
        raise ValueError("未知目录同步操作")
    origin_host = urlsplit(origin).hostname
    local_hosts = {"127.0.0.1", "::1", "localhost"}
    statuses = []
    if action == "status":
        candidates = sorted(Path(directory).glob("*/" + STATE_FILE))
    else:
        try:
            profile_id = str(UUID(request.get("profile_id", "")))
        except (ValueError, TypeError, AttributeError):
            return {"queued": False}
        candidates = [Path(directory) / profile_id / STATE_FILE]
    for base in candidates:
        if base.is_symlink() or base.parent.is_symlink():
            continue
        try:
            profile_id = str(UUID(base.parent.name))
            state = json.loads(base.read_bytes())
            heartbeat = datetime.fromisoformat(state.get("heartbeat_at", state["checked_at"]))
            if state["project_id"] != project or state.get("analysis_set_id") not in (None, analysis):
                continue
            if state["base_url"] != origin and not (
                origin_host in local_hosts and urlsplit(state["base_url"]).hostname in local_hosts
            ):
                continue
            alive = (datetime.now(UTC) - heartbeat).total_seconds() < 180 and state["state"] != "disconnected"
            if action != "status" and alive:
                payload = {"watch_session": state["watch_session"], "action": action}
                atomic_private(base.parent / CONTROL_FILE, json.dumps(payload).encode())
                return {"queued": True}
            if alive:
                statuses.append(
                    {
                        "profile_id": profile_id,
                        **{
                            key: state.get(key)
                            for key in ("source_key", "state", "checked_at", "last_synced_at", "job_id", "error_code", "changes")
                        },
                    }
                )
                if len(statuses) == 100:
                    break
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return {"profiles": statuses} if action == "status" else {"queued": False}
