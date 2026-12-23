"""Opt-in HTTP CONNECT for the public collector only."""

import re

from .sync import atomic_private

PUBLIC_ORIGIN = "https://vks-collector.tianmens.chatgpt.site"


def validate_port(port):
    if not re.fullmatch(r"[1-9][0-9]{0,4}", port) or int(port) > 65535:
        raise ValueError("请输入 1 到 65535 之间的端口号")
    return port


def load_port(directory):
    try:
        return validate_port((directory / "proxy.port").read_text(encoding="ascii"))
    except FileNotFoundError:
        return None


def save_port(directory, port):
    path = directory / "proxy.port"
    if port is None:
        path.unlink(missing_ok=True)
    else:
        atomic_private(path, validate_port(port).encode("ascii"))


def collector_proxy(origin, port):
    if port is None or origin.rstrip("/") not in (PUBLIC_ORIGIN, PUBLIC_ORIGIN + ":443"):
        return None
    return "http://127.0.0.1:" + validate_port(port)
