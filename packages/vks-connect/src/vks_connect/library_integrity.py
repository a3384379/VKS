"""Verify large files against byte segments derived from a freshly read library."""

import os
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from hashlib import sha256
from threading import Event

PARALLEL_MIN_BYTES = 16 * 1024 * 1024
VERIFY_CHUNK_BYTES = 256 * 1024
VERIFY_WORKERS = 4
_workers = ThreadPoolExecutor(max_workers=VERIFY_WORKERS, thread_name_prefix="vks-integrity")


@dataclass(frozen=True)
class Segment:
    offset: int
    length: int
    digest: bytes


def source_segments(data, checkpoint):
    if len(data) < PARALLEL_MIN_BYTES or (os.cpu_count() or 1) < VERIFY_WORKERS:
        return ()
    view = memoryview(data)
    width = (len(data) + VERIFY_WORKERS - 1) // VERIFY_WORKERS
    segments = []
    for offset in range(0, len(view), width):
        checkpoint()
        section = view[offset : offset + width]
        segments.append(Segment(offset, len(section), sha256(section).digest()))
    return tuple(segments)


def _verify_segment(path, signature, segment, file_signature, stopped):
    if stopped.is_set():
        return False
    digest = sha256()
    buffer = memoryview(bytearray(VERIFY_CHUNK_BYTES))
    with path.open("rb", buffering=0) as stream:
        if file_signature(os.fstat(stream.fileno())) != signature:
            return False
        stream.seek(segment.offset)
        remaining = segment.length
        while remaining:
            if stopped.is_set():
                return False
            count = stream.readinto(buffer[:min(remaining, len(buffer))])
            if not count:
                return False
            digest.update(buffer[:count])
            remaining -= count
        return digest.digest() == segment.digest and file_signature(os.fstat(stream.fileno())) == signature


def matches_segments(path, signature, segments, file_signature, checkpoint):
    checkpoint()
    stopped = Event()
    jobs = set()
    try:
        for segment in segments:
            jobs.add(_workers.submit(_verify_segment, path, signature, segment, file_signature, stopped))
        pending = jobs
        while pending:
            completed, pending = wait(pending, timeout=0.01, return_when=FIRST_COMPLETED)
            checkpoint()
            if not all(job.result() for job in completed):
                return False
        return file_signature(path.stat()) == signature
    finally:
        stopped.set()
        for job in jobs:
            job.cancel()
