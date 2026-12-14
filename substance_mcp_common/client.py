import json
import math
import socket
import time
import uuid
from . import PROTOCOL_VERSION
from .session import session_dir, process_matches
from .wire import FrameTooLargeError, encode_frame, receive, send


class BridgeClient:
    def __init__(self, product, session=None):
        self.product, self.session = product, session

    def discover(self):
        candidates = []
        for path in session_dir(self.product).glob("*.json"):
            try:
                info = json.loads(path.read_text(encoding="utf-8"))
                if (info.get("protocol_version") != PROTOCOL_VERSION or info.get("product") != self.product
                        or info.get("host") != "127.0.0.1" or not 1 <= info["port"] <= 65535):
                    continue
                if self.session and info["session_id"] != self.session:
                    continue
                if process_matches(self.product, info):
                    candidates.append(info)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        if len(candidates) != 1:
            raise ConnectionError("No active " + self.product + " MCP Next session." if not candidates else
                                  "Multiple sessions; set " + self.product.upper() + "_MCP_SESSION.")
        return candidates[0]

    def call(self, operation, args=None, *, timeout=30, request_id=None,
             deadline_monotonic=None, intent_id=None):
        request_id, sent = request_id or str(uuid.uuid4()), False
        session_id = self.session
        try:
            if not math.isfinite(timeout) or not 0 < timeout <= 120:
                raise ValueError("Bridge timeout must be between 0 and 120 seconds.")
            effective_timeout = timeout
            if deadline_monotonic is not None:
                remaining = deadline_monotonic - time.monotonic()
                if remaining <= 0:
                    return {
                        "request_id": request_id,
                        "status": "error",
                        "changes_applied": False,
                        "error": {"code": "client_deadline_expired", "message": "Remaining call budget reached zero before connecting."},
                        "recovery": {"message": "No request was transmitted.", "request_id": request_id, "session": session_id},
                    }
                effective_timeout = min(timeout, remaining)
            info = self.discover()
            session_id = info["session_id"]
            request = {
                "protocol_version": PROTOCOL_VERSION,
                "session_id": session_id,
                "request_id": request_id,
                "operation": operation,
                "args": args or {},
                "deadline": time.time() + effective_timeout,
                "token": info["token"],
            }
            if intent_id is not None:
                request["intent_id"] = intent_id
            # Validate JSON serialization and frame size BEFORE opening a socket or
            # transmitting so pre-send serialization failure is strictly no-effect (R04).
            try:
                encode_frame(request)
            except (ValueError, TypeError, FrameTooLargeError) as ser_exc:
                return {
                    "request_id": request_id,
                    "status": "error",
                    "changes_applied": False,
                    "error": {"code": "request_serialization_failed", "message": str(ser_exc)},
                    "recovery": {"message": "Request was rejected before transmission; no host effect occurred.",
                                 "request_id": request_id, "session": session_id},
                }
            io_deadline = deadline_monotonic if deadline_monotonic is not None else (time.monotonic() + effective_timeout + 2.0)
            connect_timeout = min(effective_timeout, 5.0)
            with socket.create_connection((info["host"], info["port"]), timeout=connect_timeout) as sock:
                sent = True
                send(sock, request, deadline_monotonic=io_deadline)
                response = receive(sock, deadline_monotonic=io_deadline)
            if not isinstance(response, dict) or response.get("request_id") != request_id:
                raise ValueError("Bridge response identity mismatch.")
            return response
        except (OSError, EOFError, TimeoutError, ValueError, TypeError) as exc:
            return {
                "request_id": request_id,
                "status": "outcome_unknown" if sent else "error",
                "error": {"code": "bridge_unavailable", "message": str(exc)},
                "changes_applied": "unknown" if sent else False,
                "recovery": {
                    "message": "Read document/job/request state after reconnecting; do not replay a write.",
                    "request_id": request_id,
                    "session": session_id,
                },
            }
