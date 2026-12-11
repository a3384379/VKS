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


def file_signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def open_source(path, flags):
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def path_signature(path, signature_of=file_signature):
    # Windows Python can report birth time for stat(path) and change time for
    # fstat(fd). Use handle metadata for both pathname and stream checks there.
    if os.name == "nt":
        with open(path, "rb", opener=open_source) as stream:
            return signature_of(os.fstat(stream.fileno()))
    return signature_of(path.stat())


def verify_digest(path, expected_signature, checkpoint, *, signature_of=file_signature, chunk_bytes=1024 * 1024):
    digest = sha256()
    buffer = memoryview(bytearray(chunk_bytes))
    with open(path, "rb", opener=open_source) as stream:
        if signature_of(os.fstat(stream.fileno())) != expected_signature:
            return None
        remaining = expected_signature[2]
        while remaining:
            checkpoint()
            count = stream.readinto(buffer[:min(remaining, len(buffer))])
            if not count:
                return None
            digest.update(buffer[:count])
            remaining -= count
        if (stream.read(1) or signature_of(os.fstat(stream.fileno())) != expected_signature
                or path_signature(path, signature_of) != expected_signature):
            return None
    return digest.hexdigest()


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
    with open(path, "rb", buffering=0, opener=open_source) as stream:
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
        return path_signature(path, file_signature) == signature
    finally:
        stopped.set()
        for job in jobs:
            job.cancel()
