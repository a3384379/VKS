"""Authenticated call metadata between a hosted MCP gateway and its paired API."""

import os
import re
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest, digest
from time import time
from uuid import UUID, uuid4

CALL_HEADER = "X-VKS-Gateway-Call"
HOSTED_CALL = ContextVar("vks_hosted_call", default=None)
TOOL = re.compile(r"[a-z][a-z0-9_]{0,95}")


def secret():
    value = os.getenv("VKS_MCP_OBSERVATION_KEY", "")
    return value.encode() if len(value) >= 32 else None


def signature(key, claims, token):
    # The paired API requires the same validated bearer on every internal hop.
    identity = sha256(token.encode()).hexdigest()
    return digest(key, f"{claims}:{identity}".encode(), "sha256").hex()


@dataclass
class HostedCall:
    id: str
    project: str
    name: str
    started: int
    accepted: bool = False

    @classmethod
    def from_tool(cls, name, project):
        try:
            return cls(str(uuid4()), str(UUID(project)), name, int(time() * 1000))
        except (ValueError, AttributeError, TypeError):
            return None

    def header(self, key, token):
        claims = f"{self.id}:{self.project}:{self.name}:{self.started}"
        return f"{claims}:{signature(key, claims, token)}"


def from_header(value, key, token):
    if not key or not value or len(value) > 250:
        return None
    try:
        call, project, name, issued, _mac = value.split(":")
        if not TOOL.fullmatch(name) or not issued.isascii() or not issued.isdecimal() or abs(time() * 1000 - int(issued)) > 600_000:
            return None
        result = HostedCall(str(UUID(call)), str(UUID(project)), name, int(issued))
        return result if compare_digest(result.header(key, token), value) else None
    except ValueError:
        return None
