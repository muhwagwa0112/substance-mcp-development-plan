"""Shared wire framing delegated to substance_mcp_common.wire (R04)."""
from substance_mcp_common.wire import (
    FrameTooLargeError,
    _read as recv_exact,
    encode_frame,
    receive,
    send,
    shrink_oversized_response,
)

__all__ = [
    "FrameTooLargeError",
    "recv_exact",
    "encode_frame",
    "receive",
    "send",
    "shrink_oversized_response",
]
