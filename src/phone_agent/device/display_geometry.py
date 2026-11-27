"""Read-only CoreGraphics display geometry for window-mapping cache invalidation.

Each row is ``(display_id, x, y, width, height, mode_width, mode_height,
pixel_width, pixel_height, rotation)``. Bounds use global logical screen points;
mode sizes preserve CoreGraphics' logical/pixel distinction; rotation is degrees.
Rows are sorted by display ID. Only framework handles/signatures are cached:
every call samples current geometry and returns immutable, comparable tuples.
"""

from __future__ import annotations

import ctypes
import math
import sys
from functools import lru_cache
from typing import TypeAlias

from phone_agent.common.errors import AgentError

DisplayGeometry: TypeAlias = tuple[int, float, float, float, float, int, int, int, int, float]
DisplaySignature: TypeAlias = tuple[DisplayGeometry, ...]


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


@lru_cache(maxsize=1)
def _frameworks() -> tuple[ctypes.CDLL, ctypes.CDLL]:
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cg.CGGetActiveDisplayList.argtypes = [
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
    ]
    cg.CGGetActiveDisplayList.restype = ctypes.c_int32
    cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
    cg.CGDisplayBounds.restype = _CGRect
    cg.CGDisplayCopyDisplayMode.argtypes = [ctypes.c_uint32]
    cg.CGDisplayCopyDisplayMode.restype = ctypes.c_void_p
    cg.CGDisplayRotation.argtypes = [ctypes.c_uint32]
    cg.CGDisplayRotation.restype = ctypes.c_double
    for name in (
        "CGDisplayModeGetWidth",
        "CGDisplayModeGetHeight",
        "CGDisplayModeGetPixelWidth",
        "CGDisplayModeGetPixelHeight",
    ):
        function = getattr(cg, name)
        function.argtypes = [ctypes.c_void_p]
        function.restype = ctypes.c_size_t
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None
    return cg, cf


def display_signature() -> DisplaySignature:
    """Sample active displays, raising E_MAPPING_UNAVAILABLE for unsupported/failed reads.

    Uses public system-framework queries only. A copied display mode is released
    in all paths. Detected display-count changes fail this sample; callers decide
    when to sample again and how to invalidate their window-mapping cache.
    """
    if sys.platform != "darwin":
        raise AgentError("E_MAPPING_UNAVAILABLE", "Display geometry requires macOS")
    try:
        cg, cf = _frameworks()
        count = ctypes.c_uint32()
        status = cg.CGGetActiveDisplayList(0, None, ctypes.byref(count))
        if status or not count.value:
            raise ValueError(f"Active display count unavailable (CGError={status})")
        capacity = count.value
        displays = (ctypes.c_uint32 * capacity)()
        status = cg.CGGetActiveDisplayList(capacity, displays, ctypes.byref(count))
        if status or count.value != capacity:
            raise ValueError(f"Active display list unavailable or changed (CGError={status})")
        ids = tuple(displays)
        if 0 in ids or len(set(ids)) != len(ids):
            raise ValueError("Invalid active display IDs")
        rows = []
        for display_id in sorted(ids):
            bounds = cg.CGDisplayBounds(display_id)
            mode = cg.CGDisplayCopyDisplayMode(display_id)
            if not mode:
                raise ValueError(f"Display {display_id} has no current mode")
            try:
                row = (
                    display_id,
                    float(bounds.origin.x),
                    float(bounds.origin.y),
                    float(bounds.size.width),
                    float(bounds.size.height),
                    int(cg.CGDisplayModeGetWidth(mode)),
                    int(cg.CGDisplayModeGetHeight(mode)),
                    int(cg.CGDisplayModeGetPixelWidth(mode)),
                    int(cg.CGDisplayModeGetPixelHeight(mode)),
                    float(cg.CGDisplayRotation(display_id)),
                )
                if not all(math.isfinite(value) for value in row[1:]) or any(
                    value <= 0 for value in row[3:9]
                ):
                    raise ValueError(f"Display {display_id} has invalid geometry")
                rows.append(row)
            finally:
                cf.CFRelease(mode)
        status = cg.CGGetActiveDisplayList(0, None, ctypes.byref(count))
        if status or count.value != capacity:
            raise ValueError(f"Active display count changed during read (CGError={status})")
        return tuple(rows)
    except Exception as exc:
        raise AgentError(
            "E_MAPPING_UNAVAILABLE", "Cannot read macOS display geometry", reason=str(exc)
        ) from exc
