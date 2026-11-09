"""Sampler QML proxy. The panel never owns or stops the host bridge."""
from PySide6 import QtCore, QtQml, QtQuick
from . import stop, current_bridge, phases
import weakref

_registered = False
_panels = weakref.WeakSet()


class BridgePanel(QtQuick.QQuickItem):
    changed = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SamplerMCPNextBridgeProxy")
        _panels.add(self)
        phases.record("qml.proxy.created", main_thread=True)
        self._ready_logged = False
        self._state = {"enabled": False, "version": "", "job": "", "error": "", "connection": "Disabled"}
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(750)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self.refresh()

    @QtCore.Slot()
    def refresh(self):
        bridge = current_bridge()
        state = {"enabled": bridge is not None, "version": "", "job": "", "error": "", "connection": "Disabled"}
        if bridge is None:
            from .startup import status as startup_status
            startup = startup_status()
            state["connection"] = "Startup: " + startup["state"]
            if startup["state"] == "failed":
                state["error"] = startup.get("reason", "Startup failed")
        if bridge is not None:
            try:
                # The panel must not perform SDK reads during app startup.
                # Native state is refreshed by explicit bridge requests only.
                status = {**bridge.adapter._last_status,
                          "jobs": [job.snapshot() for job in bridge.context.jobs.active()]}
                version = QtCore.QCoreApplication.instance().applicationVersion()
                state.update(version=str(version or "Unknown"), connection="Listening on local authenticated bridge",
                    job=", ".join(job["kind"] + ": " + job["state"] for job in status["jobs"]),
                    error=bridge.adapter.last_error or "")
                responses = list(bridge.registry.responses.values())
                if responses and responses[-1][1].get("error"):
                    state["error"] = responses[-1][1]["error"]["message"]
            except Exception as exc:
                state["error"] = str(exc)
        if state != self._state:
            self._state = state
            self.changed.emit()
        if state["enabled"] and not self._ready_logged:
            self._ready_logged = True
            phases.record("qml.proxy.ready", main_thread=True)

    @QtCore.Slot(bool)
    def set_enabled(self, enabled):
        try:
            if enabled:
                from .startup import request_start
                request_start(register_qml=True, source="panel")
            else:
                stop()
        except Exception as exc:
            self._state["error"] = str(exc)
            self.changed.emit()
        self.refresh()

    bridgeEnabled = QtCore.Property(bool, lambda self: self._state["enabled"], notify=changed)
    version = QtCore.Property(str, lambda self: self._state["version"], notify=changed)
    connection = QtCore.Property(str, lambda self: self._state["connection"], notify=changed)
    job = QtCore.Property(str, lambda self: self._state["job"], notify=changed)
    error = QtCore.Property(str, lambda self: self._state["error"], notify=changed)


def register_qml_type():
    """No arguments. Register only after the GUI-only startup readiness gate."""
    global _registered
    if not _registered:
        from .startup import gui_readiness
        observation, _ = gui_readiness()
        if not observation["ready"]:
            raise RuntimeError("Delay Sampler QML registration until the main GUI is exposed.")
        phases.record("qml.register.begin", main_thread=True)
        type_id = QtQml.qmlRegisterType(BridgePanel, "SamplerMCPNext", 1, 0, "SamplerBridgePanel")
        if type_id < 0:
            phases.record("qml.register.failed", reason="invalid_qml_type_id")
            raise RuntimeError("Sampler QML type registration failed.")
        _registered = True
        phases.record("qml.register.end")


def panel_state():
    from shiboken6 import isValid
    return {"qml_type_registered": _registered, "proxies": [
        {"object_name": panel.objectName(), "bridgeEnabled": panel.bridgeEnabled,
         "visible": panel.isVisible(), "connection": panel.connection, "version": panel.version,
         "error": panel.error} for panel in list(_panels) if isValid(panel)]}


def stop_panel_timers():
    from shiboken6 import isValid
    for panel in list(_panels):
        if isValid(panel):
            panel._timer.stop()
            panel._timer.timeout.disconnect(panel.refresh)
    phases.record("qml.panel_timers.stopped")


def initialize():
    """Schedule the optional panel/transport without early document SDK reads."""
    from .startup import request_start
    return request_start(register_qml=True, source="plugin")
