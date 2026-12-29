"""Scope a macOS scheduling hint to synchronous foreground graph verification."""

import os
import sys
from contextlib import contextmanager
from functools import cache


@cache
def _pthread():
    if sys.platform != "darwin":
        return None
    try:
        import ctypes

        lib = ctypes.CDLL(None)
        # Darwin pthread/qos.h. The thread and override handles are pointers,
        # so neither may use ctypes' default int return type.
        lib.pthread_self.argtypes = []
        lib.pthread_self.restype = ctypes.c_void_p
        start = lib.pthread_override_qos_class_start_np
        start.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int]
        start.restype = ctypes.c_void_p
        end = lib.pthread_override_qos_class_end_np
        end.argtypes = [ctypes.c_void_p]
        end.restype = ctypes.c_int
        return lib.pthread_self, start, end
    except (AttributeError, ImportError, OSError):
        return None


@contextmanager
def foreground_graph_read():
    """Do not span an await or a handoff to another pool thread."""
    local = os.getenv("VKS_LAUNCHER_INSTANCE") and os.getenv("VKS_STUDIO_GRAPH_QOS", "1") == "1"
    api = _pthread() if local else None
    if not api:
        yield
        return
    current, start, end = api
    # QOS_CLASS_USER_INITIATED is for work the user is waiting on. The
    # override expires explicitly, without changing the thread's base class.
    handle = start(current(), 0x19, 0)
    try:
        yield
    finally:
        if handle:
            end(handle)
