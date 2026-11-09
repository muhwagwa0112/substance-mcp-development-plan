import json
import math
import socket
import time
import uuid
from . import PROTOCOL_VERSION
from .session import session_dir, process_matches
from .wire import send, receive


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

    def call(self, operation, args=None, *, timeout=30, request_id=None):
        request_id, sent = request_id or str(uuid.uuid4()), False
        try:
            if not math.isfinite(timeout) or not 0 < timeout <= 120:
                raise ValueError("Bridge timeout must be between 0 and 120 seconds.")
            info = self.discover()
            request = {"protocol_version": PROTOCOL_VERSION, "session_id": info["session_id"],
                       "request_id": request_id, "operation": operation, "args": args or {},
                       "deadline": time.time() + timeout, "token": info["token"]}
            with socket.create_connection((info["host"], info["port"]), timeout=min(timeout, 5)) as sock:
                sock.settimeout(timeout + 2)
                sent = True
                send(sock, request)
                response = receive(sock)
            if not isinstance(response, dict) or response.get("request_id") != request_id:
                raise ValueError("Bridge response identity mismatch.")
            return response
        except (OSError, EOFError, ValueError, TypeError) as exc:
            return {"request_id": request_id, "status": "outcome_unknown" if sent else "error",
                    "error": {"code": "bridge_unavailable", "message": str(exc)},
                    "changes_applied": "unknown" if sent else False,
                    "recovery": {"message": "Read document/job/request state after reconnecting; do not replay a write.", "request_id": request_id}}
