"""Host entry points. Call on Sampler's main thread (use run_in_main_thread)."""

_bridge = None
_starting = False


def start():
    global _bridge, _starting
    if _bridge is None:
        from . import phases
        from .startup import gui_readiness
        observation, _ = gui_readiness()
        if not observation["ready"]:
            phases.record("host.start.rejected", reason=observation["reason"], main_thread=observation["main_thread"])
            raise RuntimeError("Sampler GUI is not ready. Use sampler_mcp_host.startup.request_start through run_in_main_thread.")
        if _starting:
            raise RuntimeError("Sampler bridge startup is already in progress.")
        _starting = True
        adapter, bridge = None, None
        try:
            phases.record("hostbridge.import.begin")
            from substance_mcp_common.host import HostBridge
            phases.record("hostbridge.import.end")
            phases.record("adapter.import.begin")
            from .adapter import Adapter
            phases.record("adapter.import.end")
            adapter = Adapter()
            phases.record("hostbridge.constructor.begin")
            bridge = HostBridge("sampler", adapter)
            phases.record("hostbridge.constructor.end")
            phases.record("hostbridge.start.begin")
            bridge.start()
            phases.record("hostbridge.start.end")
            bridge.adapter.transport_ready()
            _bridge = bridge
        except Exception as exc:
            phases.record("host.start.failed", exception_type=type(exc).__name__)
            try:
                if bridge is not None:
                    bridge.stop()
                elif adapter is not None:
                    adapter.close()
            except Exception as cleanup_exc:
                phases.record("host.start.cleanup_failed", exception_type=type(cleanup_exc).__name__)
            raise
        finally:
            _starting = False
    return _bridge


def stop():
    global _bridge
    from .startup import cancel_pending
    cancel_pending()
    if _bridge is not None:
        from . import phases
        phases.record("host.stop.begin")
        bridge = _bridge
        _bridge = None
        bridge.stop()
        phases.record("host.stop.end")


def current_bridge():
    return _bridge


# Dependency order is explicit and never accepts a client-supplied module name.
# Qt/QML registered classes, startup coordinator and phase logger stay loaded.
_RELOAD_MODULES = (
    "substance_mcp_common.protocol", "substance_mcp_common.jobs", "substance_mcp_common.window_target",
    "substance_mcp_common.runtime", "substance_mcp_common.host",
    "sampler_mcp_contract.models",
    "sampler_mcp_contract.project", "sampler_mcp_contract.catalog", "sampler_mcp_contract.assets",
    "sampler_mcp_contract.layers", "sampler_mcp_contract.parameters", "sampler_mcp_contract.output",
    "sampler_mcp_contract.workflows", "sampler_mcp_contract.ui", "sampler_mcp_contract.tiling", "sampler_mcp_contract.clone_patch", "sampler_mcp_contract.clone_brush", "sampler_mcp_contract",
    "sampler_mcp_host.host_versions", "sampler_mcp_host.native", "sampler_mcp_host.document_state", "sampler_mcp_host.request_snapshot", "sampler_mcp_host.references",
    "sampler_mcp_host.catalog", "sampler_mcp_host.project", "sampler_mcp_host.assets",
    "sampler_mcp_host.layers", "sampler_mcp_host.parameters", "sampler_mcp_host.qt_state",
    "sampler_mcp_host.crop_coordinates", "sampler_mcp_host.crop", "sampler_mcp_host.tiling", "sampler_mcp_host.clone_patch",
    "sampler_mcp_host.qt_input", "sampler_mcp_host.qt_quick_actions", "sampler_mcp_host.qt_project_navigation", "sampler_mcp_host.qt_controls", "sampler_mcp_host.qt_selection", "sampler_mcp_host.qt_asset_selection", "sampler_mcp_host.ui_layers",
    "sampler_mcp_host.ui_viewport", "sampler_mcp_host.ui_definitions", "sampler_mcp_host.ui_export", "sampler_mcp_host.ui_layer_move",
    "sampler_mcp_host.ui_history", "sampler_mcp_host.ui_settings", "sampler_mcp_host.ui_panel", "sampler_mcp_host.ui_project_creation", "sampler_mcp_host.ui_tiling", "sampler_mcp_host.ui_clone_patch", "sampler_mcp_host.ui",
    "sampler_mcp_host.output", "sampler_mcp_host.folder_inputs", "sampler_mcp_host.workflows",
    "sampler_mcp_host.adapter",
)


def reload_installed():
    """Called by the common delayed reload operation, on Qt main, while idle.

    Stops only our transport. No native project create/open/save/close is called.
    Sessions/references/history expire; the existing native document stays open.
    There is no automatic retry or rollback on an import/start failure.
    """
    import importlib
    import sys
    from PySide6.QtCore import QCoreApplication, QThread
    from substance_mcp_common.errors import PreconditionError
    from . import phases
    from .startup import gui_readiness, note_transport_restart

    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        raise PreconditionError("reload_main_thread_required", "Reload fixed Sampler modules on the host Qt main thread.")
    if _starting:
        raise PreconditionError("busy", "Sampler bridge startup is still in progress.")
    previous = current_bridge()
    if previous is None:
        raise PreconditionError("bridge_not_started", "Start the installed bridge before requesting its domain reload.")
    ctx = previous.context
    if (ctx.jobs.active() or previous.adapter.output.operations or previous.adapter.workflows.busy()
            or previous.adapter._asset_vector_inflight
            or ctx.writing or ctx.current_operation is not None):
        raise PreconditionError("busy", "Reload is refused while a job, native controller, batch or request is active.")
    observation, _ = gui_readiness()
    if not observation["ready"]:
        raise PreconditionError("gui_not_ready", "Leave the main Sampler window exposed before reloading the bridge.")
    document = previous.adapter.reload_state()
    phases.record("reload.begin", main_thread=True)
    try:
        stop()
        importlib.invalidate_caches()
        root = importlib.reload(sys.modules[__name__])
        for name in root._RELOAD_MODULES:
            phases.record("reload." + name + ".begin")
            if name in sys.modules:
                importlib.reload(sys.modules[name])
            else:
                importlib.import_module(name)
            phases.record("reload." + name + ".end")
        bridge = root.start()
        bridge.adapter.restore_reload_state(document)
        note_transport_restart()
        phases.record("reload.ready")
        return bridge
    except Exception as exc:
        phases.record("reload.failed", exception_type=type(exc).__name__)
        # The native document is deliberately left intact for manual recovery.
        # The caller must rediscover any surviving/new session before writing.
        raise
