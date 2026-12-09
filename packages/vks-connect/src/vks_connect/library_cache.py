"""Versioned, discardable keyword statistics for a verified offline library."""

import json
import os
import tempfile
import unicodedata
from hashlib import sha256
from pathlib import Path

INDEX_VERSION = 1
MIN_SECTIONS = 512
ENTRY_BYTES = 64 * 1024 * 1024
DISK_BYTES = 512 * 1024 * 1024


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
        for _, size, path in sorted(entries):
            if total <= DISK_BYTES:
                break
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
            total -= size
        return total <= DISK_BYTES
