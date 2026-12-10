"""Versioned, discardable keyword statistics for a verified offline library."""

import json
import os
import stat
import tempfile
import unicodedata
from hashlib import sha256
from hmac import compare_digest, digest
from pathlib import Path
from secrets import token_bytes

from .config import save_private_json

INDEX_VERSION = 1
MIN_SECTIONS = 512
ENTRY_BYTES = 64 * 1024 * 1024
DISK_BYTES = 512 * 1024 * 1024
QUERY_DISK_BYTES = 128 * 1024 * 1024
# Bump whenever exact Markdown reference-source validation changes.
REFERENCE_SYNTAX_VERSION = b"vks-reference-syntax-v1"
REFERENCE_SYNTAX_PACKAGES = ("markdown-it-py", "mdit-py-plugins", "beautifulsoup4")


def private_info(info, kind):
    return kind(info.st_mode) and (
        os.name != "posix" or info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0
    )


def private_cache_key(root, name):
    path = root / name
    if not path.exists():
        # Publish a complete private key atomically. A concurrent winner
        # supplies the one key both processes use.
        with tempfile.NamedTemporaryFile(dir=root, prefix=".cache-key-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(token_bytes(32))
                stream.close()
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    pass
            finally:
                temporary.unlink(missing_ok=True)
    if not private_info(path.stat(follow_symlinks=False), stat.S_ISREG):
        return None
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if private_info(os.fstat(stream.fileno()), stat.S_ISREG):
            key = stream.read(33)
            return key if len(key) == 32 else None
    return None


def version(package):
    from importlib.metadata import version as installed_version

    return installed_version(package)


class ReferenceValidationCache:
    """Remember the last successful source-syntax check for exact HTML bytes."""

    def __init__(self, root, source_hash):
        from importlib.metadata import PackageNotFoundError

        self.path = root / "reference-syntax.json"
        self.tag = None
        try:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if private_info(root.stat(follow_symlinks=False), stat.S_ISDIR):
                key = private_cache_key(root, "reference-syntax.key")
                if key is not None:
                    parser_versions = [version(package).encode("ascii") for package in REFERENCE_SYNTAX_PACKAGES]
                    facts = [REFERENCE_SYNTAX_VERSION, unicodedata.unidata_version.encode("ascii"),
                             *parser_versions, bytes.fromhex(source_hash)]
                    self.tag = digest(key, b"\0".join(facts), "sha256").hex()
        except (OSError, ValueError, PackageNotFoundError):
            pass

    def hit(self):
        if self.tag is None:
            return False
        try:
            if not private_info(self.path.stat(follow_symlinks=False), stat.S_ISREG):
                return False
            with self.path.open("rb") as stream:
                record = json.loads(stream.read(129))
            return compare_digest(bytes.fromhex(record["tag"]), bytes.fromhex(self.tag))
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return False

    def remember(self):
        if self.tag is not None:
            try:
                save_private_json(self.path, {"tag": self.tag})
            except OSError:
                pass


class LibraryTermCache:
    def __init__(self, root, source_hash, schema_version):
        self.root = root
        stamp = (source_hash, schema_version, INDEX_VERSION, unicodedata.unidata_version)
        self.key = sha256(json.dumps(stamp).encode("ascii")).hexdigest()
        self.path = self.root / (self.key + ".terms")

    def load(self, ids):
        try:
            if not self.path.is_file() or self.path.is_symlink():
                return None
            with self.path.open("rb") as stream:
                header = stream.read(130)
                raw = stream.read(ENTRY_BYTES + 1)
            if (len(raw) > ENTRY_BYTES or
                    header != f"{self.key}:{sha256(raw).hexdigest()}\n".encode("ascii")):
                return None
            rows = json.loads(raw)
            if not isinstance(rows, dict) or list(rows) != ids:
                return None
            if any(not isinstance(counts, dict) or any(
                not term or type(count) is not int or count < 1 or count > 2_010_000
                for term, count in counts.items()
            ) for counts in rows.values()):
                return None
        except (OSError, ValueError, RecursionError, UnicodeError):
            return None
        try:
            os.utime(self.path, None)
        except OSError:
            pass
        return rows

    def save(self, sections, *, checkpoint):
        temporary = None
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.root, prefix=".terms-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(b" " * 130)
                stream.write(b"{")
                digest = sha256(b"{")
                for index, (sid, section) in enumerate(sections.items()):
                    if index % 128 == 0:
                        checkpoint()
                    row = json.dumps({sid: section.counts}, ensure_ascii=False, separators=(",", ":"))
                    encoded = (("," if index else "") + row[1:-1]).encode("utf-8")
                    if stream.tell() + len(encoded) + 1 > ENTRY_BYTES + 130:
                        return
                    stream.write(encoded)
                    digest.update(encoded)
                stream.write(b"}")
                digest.update(b"}")
                size = stream.tell()
                stream.seek(0)
                stream.write(f"{self.key}:{digest.hexdigest()}\n".encode("ascii"))
            if self.prune(size):
                temporary.replace(self.path)
        except (OSError, ValueError):
            # The source remains authoritative even on read-only disks.
            return
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def prune(self, incoming):
        entries = []
        total = incoming
        for path in self.root.glob("*.terms"):
            if (path == self.path or len(path.stem) != 64 or any(c not in "0123456789abcdef" for c in path.stem)
                    or path.is_symlink() or not path.is_file()):
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            entries.append((info.st_mtime_ns, info.st_size, path))
            total += info.st_size
        budget = DISK_BYTES - QUERY_DISK_BYTES if os.name == "posix" else DISK_BYTES
        for _, size, path in sorted(entries):
            if total <= budget:
                break
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
            total -= size
        return total <= budget
