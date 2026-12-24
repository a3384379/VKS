"""Compact temporary read buffers. No changes to the version object codec."""

import zstandard


class BlockEncoder:
    def __init__(self):
        self._encoder = zstandard.ZstdCompressor(level=1)

    def compress(self, data):
        # python-zstandard may retain a full compressBound buffer even for
        # highly compressible text. Keep only the actual frame between stages.
        return memoryview(self._encoder.compress(data)).tobytes()


def assemble(parts):
    """Pack large disposable frames outside the heap so eviction returns pages.

    Only anonymous mappings: the lifetime of an active query never depends on
    a cache file remaining present or unmodified.
    """
    size = sum(map(len, parts))
    if size >= 256 * 1024:
        import mmap

        try:
            output = mmap.mmap(-1, size)
        except (OSError, OverflowError, ValueError):
            pass  # Restricted environments can still build the same index.
        else:
            while parts:
                output.write(parts.popleft())
            return memoryview(output).toreadonly()
    return b"".join(parts)
