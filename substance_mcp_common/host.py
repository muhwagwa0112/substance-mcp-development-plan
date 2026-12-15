"""Authenticated loopback transport; domain execution stays on the host thread."""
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
from . import PROTOCOL_VERSION
from .runtime import Context, Registry
from .session import session_dir, private_directory, process_start_time
from .wire import FrameTooLargeError, receive, send, shrink_oversized_response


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
                                   "error": {"code": "bridge_stopped", "message": "Rediscover the active bridge before submitting another request."}}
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
    """Send payload or gracefully degrade oversized frames into a recoverable receipt (R04)."""
    try:
        send(sock, payload)
    except FrameTooLargeError as exc:
        receipt = shrink_oversized_response(payload, exc.total_bytes, exc.max_bytes)
        send(sock, receipt)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        bridge = self.server.bridge
        self.request.settimeout(15)
        try:
            request = receive(self.request)
            if not isinstance(request, dict) or not hmac.compare_digest(str(request.pop("token", "")), bridge.token):
                _safe_send(self.request, {"status": "error", "changes_applied": False,
                                          "error": {"code": "unauthorized", "message": "Invalid session token."}})
                return
            if request.get("protocol_version") != PROTOCOL_VERSION or request.get("session_id") != bridge.session_id:
                _safe_send(self.request, {"request_id": request.get("request_id"), "status": "error", "changes_applied": False,
                                          "error": {"code": "session_mismatch", "message": "Rediscover the intended host session."}})
                return
            if (not isinstance(request.get("request_id"), str) or not 0 < len(request["request_id"]) <= 128
                    or not isinstance(request.get("operation"), str) or not isinstance(request.get("args", {}), dict)):
                raise ValueError("Invalid request identity or arguments.")
            deadline = float(request.get("deadline", 0))
            if not math.isfinite(deadline):
                raise ValueError("Invalid request deadline.")
            request["deadline"] = min(deadline, time.time() + 120)
            pending = {"request": request, "ready": threading.Event(), "lock": threading.Lock(), "started": False, "expired": False}
            bridge.dispatcher.requested.emit(pending)
            if pending["ready"].wait(max(0, request["deadline"] - time.time())):
                _safe_send(self.request, pending["response"])
            else:
                with pending["lock"]:
                    pending["expired"] = not pending["started"]
                    started = pending["started"]
                _safe_send(self.request, {"request_id": request["request_id"], "status": "outcome_unknown" if started else "error",
                                          "changes_applied": "unknown" if started else False,
                                          "error": {"code": "host_deadline", "message": "Read the request result before attempting another write."}})
        except (OSError, EOFError, ValueError, TypeError):
            return


class HostBridge:
    def __init__(self, product, adapter):
        app = QCoreApplication.instance()
        if app is None or QThread.currentThread() != app.thread():
            raise RuntimeError("Create the " + product + " bridge on the host Qt main thread.")
        self.product, self.adapter = product, adapter
        self.closed = False
        self.session_id, self.token = str(uuid.uuid4()), secrets.token_urlsafe(32)
        self.context = Context(product, adapter, self.session_id)
        self.context.schedule_reload = self.schedule_reload
        self.context.sync_document()
        self.registry = Registry(self.context)
        self.dispatcher = Dispatcher(self)
        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.bridge = self
        self.thread, self.path = None, None

    def schedule_reload(self):
        import importlib
        from PySide6.QtCore import QTimer
        from .errors import PreconditionError
        module = importlib.import_module(self.product + "_mcp_host")
        callback = getattr(module, "reload_installed", None)
        if callback is None:
            raise PreconditionError("reload_unavailable", "The installed product has no fixed reload entry point.")
        # Send the acknowledgement before stopping the socket. No path, module
        # name or Python source is accepted from a caller.
        QTimer.singleShot(250, callback)

    def start(self):
        if self.closed:
            raise RuntimeError("A stopped bridge cannot be restarted; create a new session.")
        if self.thread is not None:
            return self
        root = session_dir(self.product)
        private_directory(root)
        self.path = root / (str(os.getpid()) + "-" + self.session_id + ".json")
        payload = {"protocol_version": PROTOCOL_VERSION, "product": self.product, "session_id": self.session_id,
                   "pid": os.getpid(), "started": time.time(), "process_started": process_start_time(),
                   "host": "127.0.0.1", "port": self.server.server_address[1], "token": self.token,
                   "build_info": self.registry.build_info()}
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        if os.name != "nt":
            temporary.chmod(0o600)
        os.replace(temporary, self.path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name=self.product + "MCPNext-IO")
        self.thread.start()
        return self

    def stop(self):
        if self.closed:
            return
        self.closed = True
        self.context.jobs.invalidate()
        for callback in self.context.runtime_cleanup:
            try:
                callback()
            except Exception as exc:
                self.context.cleanup_errors.append(str(exc))
        closer = getattr(self.adapter, "close", None)
        if closer is not None:
            try:
                closer()
            except Exception as exc:
                self.context.cleanup_errors.append(str(exc))
        if self.thread is not None:
            self.server.shutdown()
            self.thread = None
        self.server.server_close()
        self.dispatcher.deleteLater()
        if self.path is not None:
            self.path.unlink(missing_ok=True)
