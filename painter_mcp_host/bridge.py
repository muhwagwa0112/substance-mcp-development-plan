import hmac
import json
import math
import os
import secrets
import socketserver
import threading
import time
import uuid
from PySide6.QtCore import QObject, Signal, Slot, Qt, QCoreApplication, QThread
from painter_mcp_contract import PROTOCOL_VERSION
from painter_mcp_contract.session import session_dir, private_directory
from painter_mcp_contract.wire import FrameTooLargeError, receive, send, shrink_oversized_response
from substance_mcp_common.session import process_start_time
from .context import Context
from .registry import Registry


class Dispatcher(QObject):
    requested = Signal(object)

    def __init__(self, bridge):
        super().__init__()
        self.bridge = bridge
        self.requested.connect(self.run, Qt.ConnectionType.QueuedConnection)

    @Slot(object)
    def run(self, pending):
        if self.bridge.closed:
            pending["response"] = {"request_id": pending["request"]["request_id"], "status": "error", "changes_applied": False,
                                   "error": {"code": "bridge_stopped", "message": "Rediscover the active Painter bridge."}}
            pending["ready"].set()
            return
        with pending["lock"]:
            if pending["expired"]:
                return
            pending["started"] = True
        try:
            pending["response"] = self.bridge.registry.dispatch(pending["request"])
        except Exception as exc:
            pending["response"] = {"request_id": pending["request"]["request_id"], "status": "outcome_unknown",
                                   "changes_applied": "unknown", "error": {"code": "dispatch_failed", "message": str(exc)}}
        finally:
            pending["ready"].set()


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 16


def _safe_send(sock, payload):
    try:
        send(sock, payload)
    except FrameTooLargeError as exc:
        send(sock, shrink_oversized_response(payload, exc.total_bytes, exc.max_bytes))


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        bridge = self.server.bridge
        self.request.settimeout(15)
        try:
            request = receive(self.request)
            if not isinstance(request, dict) or not hmac.compare_digest(str(request.pop("token", "")), bridge.token):
                _safe_send(self.request, {"status": "error", "changes_applied": False,
                                          "error": {"code": "unauthorized", "message": "Invalid bridge session token."}})
                return
            if request.get("protocol_version") != PROTOCOL_VERSION or request.get("session_id") != bridge.session_id:
                _safe_send(self.request, {"request_id": request.get("request_id"), "status": "error", "changes_applied": False,
                                          "error": {"code": "session_mismatch", "message": "Refresh discovery."}})
                return
            if (not isinstance(request.get("request_id"), str) or not 0 < len(request["request_id"]) <= 128
                    or not isinstance(request.get("operation"), str) or not isinstance(request.get("args", {}), dict)):
                raise ValueError("Invalid request identity or arguments.")
            deadline = float(request.get("deadline", 0))
            if not math.isfinite(deadline):
                raise ValueError("Invalid request deadline.")
            deadline = min(deadline, time.time() + 120)
            request["deadline"] = deadline
            pending = {"request": request, "ready": threading.Event(), "lock": threading.Lock(),
                       "started": False, "expired": False}
            bridge.dispatcher.requested.emit(pending)
            if pending["ready"].wait(max(0, deadline - time.time())):
                _safe_send(self.request, pending["response"])
            else:
                with pending["lock"]:
                    pending["expired"] = not pending["started"]
                    started = pending["started"]
                _safe_send(self.request, {"request_id": request["request_id"],
                    "status": "outcome_unknown" if started else "error",
                    "error": {"code": "host_deadline", "message": "Host response deadline elapsed."},
                    "changes_applied": "unknown" if started else False})
        except (OSError, EOFError, ValueError, TypeError):
            # The peer may already have disconnected. Never replay its mutation.
            return


class HostBridge:
    def __init__(self):
        app = QCoreApplication.instance()
        if app is None or QThread.currentThread() != app.thread():
            raise RuntimeError("Painter bridge must start on the Qt main thread.")
        self.closed = False
        self.thread, self.path, self.server, self.dispatcher = None, None, None, None
        self.session_id = str(uuid.uuid4())
        self.token = secrets.token_urlsafe(32)
        self.context = Context(self.session_id)
        try:
            self.registry = Registry(self.context)
            from .services import project, layers, assets, output, ui, recipe, layer_ui, layer_drag, layer_group, iray, paint, history, warp, layer_export
            for module in (project, layers, assets, output, ui, recipe, layer_ui, layer_drag, layer_group, iray, paint, history, warp, layer_export):
                module.register(self.registry)
            self.dispatcher = Dispatcher(self)
            self.server = Server(("127.0.0.1", 0), Handler)
            self.server.bridge = self
        except Exception:
            self.stop()
            raise

    def start(self):
        if self.closed:
            raise RuntimeError("A stopped Painter bridge cannot be restarted; create a new session.")
        if self.thread is not None:
            return self
        root = session_dir()
        private_directory(root)
        self.path = root / (str(os.getpid()) + "-" + self.session_id + ".json")
        payload = {"protocol_version": PROTOCOL_VERSION, "session_id": self.session_id,
                   "product": "painter", "pid": os.getpid(), "started": time.time(),
                   "process_started": process_start_time(), "host": "127.0.0.1",
                   "port": self.server.server_address[1], "token": self.token,
                   "build_info": self.registry.build_info()}
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(payload), encoding="utf-8")
        if os.name != "nt":
            temp.chmod(0o600)
        os.replace(temp, self.path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name="PainterMCPNext-IO")
        self.thread.start()
        print("Painter MCP Next bridge started (session " + self.session_id + ").")
        return self

    def stop(self):
        if self.closed:
            return
        self.closed = True
        self.context.jobs.invalidate()
        for cleanup in self.context.runtime_cleanup:
            try:
                cleanup()
            except Exception as exc:
                self.context.cleanup_errors.append(str(exc))
        try:
            self.context.events.close()
        except Exception as exc:
            self.context.cleanup_errors.append(str(exc))
        if self.thread is not None:
            self.server.shutdown()
            self.thread = None
        if self.server is not None:
            self.server.server_close()
        if self.dispatcher is not None:
            self.dispatcher.deleteLater()
        if self.path:
            self.path.unlink(missing_ok=True)
