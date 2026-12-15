"""Axis-aligned Crop coordinates observed in Sampler 6.0.4's native tool.

The matrix maps input coordinates about the image centre into output space.
The native Crop gizmo therefore writes inverse dimensions, not UV extents.
"""
import math
from substance_mcp_common.errors import PreconditionError


def rectangle(value):
    if not isinstance(value, dict) or set(value) != {"left", "top", "right", "bottom"}:
        raise PreconditionError("crop_rectangle", "Supply left/top/right/bottom in normalized input-image coordinates.")
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in value.values()):
        raise PreconditionError("crop_rectangle", "Crop coordinates must be finite numbers.")
    left, top, right, bottom = (float(value[k]) for k in ("left", "top", "right", "bottom"))
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise PreconditionError("crop_rectangle", "Require 0 <= left < right <= 1 and 0 <= top < bottom <= 1.")
    if min(right - left, bottom - top) < 1 / 8192:
        raise PreconditionError("crop_rectangle_too_small", "Each crop extent must be at least 1/8192 of the input image.")
    return dict(zip(("left", "top", "right", "bottom"), (left, top, right, bottom)))


def transform(value):
    rect = rectangle(value)
    sx = 1 / (rect["right"] - rect["left"])
    sy = 1 / (rect["bottom"] - rect["top"])
    return (sx, 0.0, 0.0, sy), ((0.5 - (rect["left"] + rect["right"]) / 2) * sx,
                                (0.5 - (rect["top"] + rect["bottom"]) / 2) * sy)


def from_transform(matrix, offset):
    values = tuple(matrix) + tuple(offset)
    if len(matrix) != 4 or len(offset) != 2 or any(
            type(v) not in (int, float) or not math.isfinite(v) for v in values):
        return None
    if abs(matrix[1]) > 1e-6 or abs(matrix[2]) > 1e-6 or matrix[0] <= 0 or matrix[3] <= 0:
        return None
    return {"left": 0.5 - (offset[0] + 0.5) / matrix[0],
            "top": 0.5 - (offset[1] + 0.5) / matrix[3],
            "right": 0.5 + (0.5 - offset[0]) / matrix[0],
            "bottom": 0.5 + (0.5 - offset[1]) / matrix[3]}


def close(left, right):
    return len(left) == len(right) and all(math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6)
                                          for a, b in zip(left, right))
