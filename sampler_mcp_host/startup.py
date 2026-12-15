"""GUI-only readiness gate. No substance_sampler API is queried here."""
import time
from PySide6.QtCore import QObject, QCoreApplication, QThread, QTimer, Qt, Slot
from PySide6.QtGui import QGuiApplication
from . import phases

_coordinator = None
_document_probed = False
POLL_MS = 250
SETTLE_MS = 2000
TIMEOUT_MS = 90000


def gui_readiness():
    """Inspect Qt objects only; this does not establish a current document."""
    app = QCoreApplication.instance()
    result = {"ready": False, "reason": "no_qt_application", "main_thread": False, "window_count": 0}
    if app is None:
        return result, None
    result["main_thread"] = QThread.currentThread() == app.thread()
    if not result["main_thread"]:
        result["reason"] = "not_qt_main_thread"
        return result, None
    if QCoreApplication.closingDown():
        result["reason"] = "application_closing"
        return result, None
    if QCoreApplication.startingUp() or app.thread().eventDispatcher() is None:
        result["reason"] = "event_loop_starting"
        return result, None
    if not isinstance(app, QGuiApplication):
        result["reason"] = "no_gui_application"
        return result, None
    windows = QGuiApplication.topLevelWindows()
    result["window_count"] = len(windows)
    # Splash, popup, transient dialogs and hidden windows do not qualify. Do not
    # inspect QML context objects, renderers, Hydra state or native documents.
    for window in windows:
        if (window.type() == Qt.WindowType.Window and window.transientParent() is None
                and window.isVisible() and window.isExposed() and window.width() > 0 and window.height() > 0):
            result.update(ready=True, reason="exposed_main_window")
            return result, window
    result["reason"] = "waiting_exposed_main_window"
    return result, None


def status():
    """Read cached gate state without touching Qt or the document SDK."""
    if _coordinator is None:
        return {"state": "not_scheduled", "document_sdk_probed": _document_probed,
                "log": phases.log_path(), "logging_error": phases.logging_failure()}
    return {**_coordinator.snapshot, "document_sdk_probed": _document_probed,
            "log": phases.log_path(), "logging_error": phases.logging_failure()}


def note_native_probe():
    global _document_probed
    _document_probed = True


class StartupCoordinator(QObject):
    def __init__(self, app, register_qml, source):
        super().__init__(app)
        self.register_qml = register_qml
        self.source = source
        self.started = time.monotonic()
        self.stable_since = None
        self.window = None
        self.stable_ticks = 0
        self.snapshot = {"state": "waiting_gui", "document_sdk_probed": False,
                         "qml_requested": register_qml, "reason": "scheduled"}
        self.timer = QTimer(self)
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(self.poll)
        app.aboutToQuit.connect(self.shutdown)
        self.timer.start()
        phases.record("gui.wait.begin", source=source, qml_requested=register_qml)

    @Slot()
    def cancel(self):
        self.timer.stop()
        self.window = None
        if self.snapshot["state"] not in ("failed", "stopped"):
            self.snapshot["state"] = "stopped"
            phases.record("startup.stopped")

    @Slot()
    def shutdown(self):
        global _coordinator
        phases.record("shutdown.begin", main_thread=True)
        self.cancel()
        import sys
        plugin = sys.modules.get("sampler_mcp_host.plugin")
        if plugin is not None:
            plugin.stop_panel_timers()
        from . import stop
        stop()
        self.timer.timeout.disconnect(self.poll)
        QCoreApplication.instance().aboutToQuit.disconnect(self.shutdown)
        _coordinator = None
        self.deleteLater()
        phases.record("shutdown.end", main_thread=True)

    def add_qml(self):
        self.register_qml = True
        self.snapshot["qml_requested"] = True
        if self.snapshot["state"] == "ready":
            # This is requested only from a run_in_main_thread callback/panel.
            ready, _ = gui_readiness()
            if not ready["ready"]:
                raise RuntimeError("QML registration requires an exposed main GUI window.")
            from .plugin import register_qml_type
            register_qml_type()

    @Slot()
    def poll(self):
        try:
            self._poll()
        except Exception as exc:
            self.timer.stop()
            self.snapshot.update(state="failed", reason=type(exc).__name__)
            phases.record("startup.failed", exception_type=type(exc).__name__)

    def _poll(self):
        elapsed = int((time.monotonic() - self.started) * 1000)
        if elapsed >= TIMEOUT_MS:
            self.timer.stop()
            self.snapshot.update(state="failed", reason="gui_readiness_timeout")
            phases.record("gui.wait.timeout", elapsed_ms=elapsed)
            return
        observation, window = gui_readiness()
        old_reason = self.snapshot.get("reason")
        self.snapshot.update(observation, elapsed_ms=elapsed, state="waiting_gui")
        if old_reason != observation["reason"]:
            phases.record("gui.wait.state", reason=observation["reason"], main_thread=observation["main_thread"],
                          window_count=observation["window_count"], elapsed_ms=elapsed)
        if not observation["ready"]:
            self.window, self.stable_since, self.stable_ticks = None, None, 0
            return
        now = time.monotonic()
        if window is not self.window:
            self.window, self.stable_since, self.stable_ticks = window, now, 1
            return
        self.stable_ticks += 1
        if (now - self.stable_since) * 1000 < SETTLE_MS:
            return
        self.timer.stop()
        self.snapshot.update(state="initializing", stable_ticks=self.stable_ticks)
        phases.record("gui.ready", stable_ticks=self.stable_ticks, elapsed_ms=elapsed,
                      main_thread=True, window_count=observation["window_count"])
        if self.register_qml:
            phases.record("qml.module_import.begin")
            from .plugin import register_qml_type
            phases.record("qml.module_import.end")
            register_qml_type()
        from . import start
        start()
        self.snapshot.update(state="ready", document_sdk_probed=False)
        phases.record("startup.ready", source=self.source)


def request_start(register_qml=False, source="bootstrap"):
    """Call via substance_sampler.run_in_main_thread; returns a cached state."""
    global _coordinator
    if source not in ("bootstrap", "plugin", "panel"):
        raise ValueError("Use a fixed startup source.")
    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        raise RuntimeError("Schedule Sampler startup on the Qt main thread.")
    if _coordinator is not None and _coordinator.snapshot["state"] not in ("failed", "stopped"):
        if register_qml:
            _coordinator.add_qml()
        return status()
    if _coordinator is not None:
        _coordinator.deleteLater()
    _coordinator = StartupCoordinator(app, register_qml, source)
    return status()


def cancel_pending():
    if _coordinator is not None:
        _coordinator.cancel()


def note_transport_restart():
    """Domain-only reload preserves this Qt coordinator instead of reloading it."""
    if _coordinator is not None:
        _coordinator.snapshot.update(state="ready", reason="domain_transport_restarted")
