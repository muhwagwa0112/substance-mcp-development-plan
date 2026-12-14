import json
import math
import struct
import time
from . import MAX_FRAME


class FrameTooLargeError(ValueError):
    def __init__(self, total_bytes, max_bytes=MAX_FRAME):
        super().__init__(f"Bridge output ({total_bytes} bytes) exceeds frame limit ({max_bytes} bytes); narrow the query.")
        self.total_bytes = total_bytes
        self.max_bytes = max_bytes


def _apply_deadline(sock, deadline_monotonic):
    if deadline_monotonic is None:
        return
    remaining = deadline_monotonic - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Bridge I/O deadline elapsed.")
    sock.settimeout(remaining)


def _read(sock, size, deadline_monotonic=None):
    data = bytearray()
    while len(data) < size:
        _apply_deadline(sock, deadline_monotonic)
        block = sock.recv(size - len(data))
        if not block:
            raise EOFError("Bridge connection closed before frame completion.")
        data.extend(block)
    return bytes(data)


def _invalid_constant(value):
    raise ValueError("Non-finite JSON number: " + value)


def _finite_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("Non-finite JSON float: " + value)
    return parsed


def receive(sock, *, deadline_monotonic=None):
    size = struct.unpack("!I", _read(sock, 4, deadline_monotonic))[0]
    if not 0 < size <= MAX_FRAME:
        raise ValueError("Invalid bridge frame size.")
    raw = _read(sock, size, deadline_monotonic).decode("utf-8")
    return json.loads(raw, parse_constant=_invalid_constant, parse_float=_finite_float)


def encode_frame(value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if not 0 < len(data) <= MAX_FRAME:
        raise FrameTooLargeError(len(data), MAX_FRAME)
    return data


def send(sock, value, *, deadline_monotonic=None):
    data = encode_frame(value)
    _apply_deadline(sock, deadline_monotonic)
    sock.sendall(struct.pack("!I", len(data)) + data)


def shrink_oversized_response(response, total_bytes, max_bytes=MAX_FRAME):
    """Build a small recoverable receipt when an encoded response exceeds MAX_FRAME (R04)."""
    if not isinstance(response, dict):
        response = {}
    data = response.get("data")
    summary = {"data_type": type(data).__name__}
    if isinstance(data, list):
        summary["item_count"] = len(data)
        summary["pagination_hint"] = "Narrow the query or paginate/filter results."
    elif isinstance(data, dict):
        summary["keys"] = sorted(list(data.keys()))[:64]
        summary["key_count"] = len(data)
        summary["pagination_hint"] = "Narrow the query or request specific fields/items."
    receipt = {
        "request_id": response.get("request_id"),
        "status": response.get("status", "outcome_unknown"),
        "changes_applied": response.get("changes_applied", "unknown"),
        "warnings": list(response.get("warnings") or [])[:16] + [{
            "code": "response_frame_limit_exceeded",
            "message": f"Original response ({total_bytes} UTF-8 bytes) exceeded the {max_bytes}-byte transport frame limit and was reduced to a compact receipt.",
            "total_bytes": total_bytes,
            "max_bytes": max_bytes,
        }],
        "error": response.get("error") or {
            "code": "response_frame_limit_exceeded",
            "message": f"Response exceeded {max_bytes} bytes ({total_bytes} bytes); inspect the original effect/job_id and narrow the query.",
            "data": {"total_bytes": total_bytes, "max_bytes": max_bytes},
        },
        "data": {
            "truncated_receipt": True,
            "original_status": response.get("status"),
            "original_changes_applied": response.get("changes_applied"),
            "total_bytes": total_bytes,
            "max_bytes": max_bytes,
            "summary": summary,
        },
    }
    if "observed_revision" in response:
        receipt["observed_revision"] = response["observed_revision"]
    if "job_id" in response:
        receipt["job_id"] = response["job_id"]
    if "effect_scope" in response:
        receipt["effect_scope"] = response["effect_scope"]
    if "recovery" in response:
        receipt["recovery"] = response["recovery"]
    return receipt
