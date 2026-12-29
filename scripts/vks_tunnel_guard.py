"""Mac launchd watchdog for a pair of authenticated Quick Tunnels.

Never send business requests, restart Studio or change Site credentials. Only
--routes emits verified addresses, for the private Site configuration job.
"""

import argparse
import hashlib
import json
import mmap
import os
import plistlib
import re
import secrets
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

HOST = re.compile(r"https://[a-z0-9]+(?:-[a-z0-9]+)+\.trycloudflare\.com")
THRESHOLD = 3
COOLDOWN = 300
# A new connector may be registered well before its public name resolves.
# Limit the wait to the first verification of each *connected* address.
REGISTRATION_GRACE = 20 * 60
LOG_WINDOW = 256 * 1024
REGISTRATION = "Requesting new quick Tunnel"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def get(url, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    opener = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=6) as response:
        return response.read(256 * 1024).decode()


def active_url(log):
    # Never select an old address after a failed registration.
    current = log.rsplit(REGISTRATION, 1)[-1]
    for line in reversed(current.splitlines()):
        if " INF |" in line:
            candidate = line.split(" INF |", 1)[1].strip(" |")
            if HOST.fullmatch(candidate):
                return candidate
    return None


def registered_url(log):
    """Trust only the local launchd banner, never a name supplied by a client."""
    with log.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        stream.seek(max(0, size - LOG_WINDOW))
        tail = stream.read(LOG_WINDOW).decode(errors="replace")
        if REGISTRATION in tail or size <= LOG_WINDOW:
            return active_url(tail)
        # A long-running connector can have hundreds of MiB of diagnostics.
        # Find the latest registration without decoding the entire file.
        with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            start = data.rfind(REGISTRATION.encode())
            if start < 0:
                return active_url(tail)
            return active_url(data[start:start + LOG_WINDOW].decode(errors="replace"))


def ready(base, expected, headers):
    try:
        response = json.loads(get(base + "/api/v1/ready?probe=" + secrets.token_hex(12), headers))
        return (isinstance(response, dict) and response.get("status") == "ready"
                and all(response.get(k) == expected[k] for k in ("instance_id", "launcher_instance")))
    except (OSError, ValueError, TimeoutError):
        return False


def observe(root, label, expected, headers):
    if not re.fullmatch(r"com\.vks\.studio\.cloudflare-[a-z0-9-]+", label):
        raise ValueError("invalid tunnel label")
    plist = plistlib.loads((root / "maintenance" / (label + ".plist")).read_bytes())
    args = plist["ProgramArguments"]
    metrics = args[args.index("--metrics") + 1]
    log = Path(plist["StandardErrorPath"])
    if (plist["Label"] != label or args[args.index("--url") + 1] != "http://127.0.0.1:5294"
            or not re.fullmatch(r"127\.0\.0\.1:[0-9]+", metrics) or log.resolve().parent != root / "logs"):
        raise ValueError("unexpected tunnel configuration")
    try:
        address = "http://" + metrics
        stats = get(address + "/metrics")
        busy = any(float(v) > 0 for v in re.findall(
            r"^cloudflared_tunnel_concurrent_requests_per_tunnel (\S+)", stats, re.MULTILINE))
        total = re.search(r"^cloudflared_tunnel_total_requests (\S+)", stats, re.MULTILINE)
        connected = json.loads(get(address + "/ready")).get("readyConnections", 0) > 0
        host = registered_url(log) if connected else None
        if host:
            try:
                reported = json.loads(get(address + "/quicktunnel")).get("hostname")
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
            else:
                if reported not in (host, host.removeprefix("https://")):
                    host = None
    except (OSError, ValueError, TimeoutError):
        return {"ok": False, "busy": False, "count": None}
    ok = bool(connected and host and ready(host, expected, headers))
    return {"ok": ok, "busy": busy, "count": total[1] if total else None, "url": host if ok else None,
            "registration": hashlib.sha256(host.encode()).hexdigest() if host else None}


def decide(state, observations, now):
    candidates = []
    for label, obs in observations.items():
        row = state.setdefault(label, {})
        traffic = obs["count"] is not None and row.get("count") != obs["count"]
        registering = False
        if identity := obs.get("registration"):
            if row.get("registration") != identity:
                row.update(registration=identity, first_seen=now, verified=False, failures=0)
            if obs["ok"]:
                row["verified"] = True
            registering = not row["verified"] and 0 <= now - row["first_seen"] < REGISTRATION_GRACE
        failures = 0 if obs["ok"] or obs["busy"] or traffic or registering else row.get("failures", 0) + 1
        row.update(count=obs["count"], failures=failures)
        if failures >= THRESHOLD:
            candidates.append(label)
    if candidates and now - state.get("last_restart", 0) >= COOLDOWN:
        return min(candidates, key=lambda key: state[key].get("restarted", 0))
    return None


def online():
    # During a local outage rotating both URLs would make recovery harder.
    try:
        get("https://api.trycloudflare.com/")
    except urllib.error.HTTPError as exc:
        return 400 <= exc.code < 500
    except (OSError, ValueError):
        return False
    return True


def run(root, origin, labels, routes):
    import fcntl

    if not re.fullmatch(r"https://[a-z0-9.-]+", origin) or len(set(labels)) != 2:
        raise ValueError("expected one Site origin and two distinct tunnel labels")
    maintenance = root / "maintenance"
    expected = json.loads((maintenance / "current-release.json").read_text())
    headers = {"X-VKS-Sites-Origin": origin,
               "X-VKS-Sites-Gateway": (root / "gateway/site-gateway-token").read_text().strip()}
    if not ready("http://127.0.0.1:5294", expected, headers):
        return {"status": "local_unavailable"}
    path = maintenance / "tunnel-health.json"
    with (maintenance / "tunnel-health.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        observations = {label: observe(root, label, expected, headers) for label in labels}
        healthy = list(dict.fromkeys(r["url"] for r in observations.values() if r["ok"]))
        status = {"status": "healthy" if len(healthy) == 2 else "degraded", "ready": len(healthy)}
        if routes:
            return {**status, "routes": healthy}
        now = int(time.time())
        state = json.loads(path.read_text()) if path.exists() else {}
        label = decide(state, observations, now)
        if label and (healthy or online()):
            # Verify quiescence immediately before stopping a connector.
            current = observe(root, label, expected, headers)
            if (not current["ok"] and not current["busy"] and current["count"] == observations[label]["count"]
                    and current.get("registration") == observations[label].get("registration")):
                result = subprocess.run(["/bin/launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"],
                                        timeout=30, check=False)
                state[label].update(restarted=now, failures=0)
                state["last_restart"] = now
                status["restart"] = result.returncode
        state.update(checked_at=now, ready=len(healthy))
        temporary = path.with_suffix(".next")
        temporary.write_text(json.dumps(state))
        temporary.replace(path)
        return status


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--labels", nargs=2, required=True)
    parser.add_argument("--routes", action="store_true", help="Read-only probe for the Site deployment job")
    args = parser.parse_args()
    report = run(args.root.resolve(), args.origin, args.labels, args.routes)
    if args.routes or report["status"] != "healthy":
        print(json.dumps(report))
