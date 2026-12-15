"""Load in Designer's embedded Python, on its Qt main thread.

Plugin manager callbacks are initializeSDPlugin / uninitializeSDPlugin.
Installation and sys.path configuration belong to the external installer.
"""
_bridge = None


def start():
    global _bridge
    if _bridge is None:
        from substance_mcp_common.host import HostBridge
        from .adapter import Adapter
        adapter, bridge = None, None
        try:
            adapter = Adapter()
            bridge = HostBridge("designer", adapter)
            bridge.start()
        except BaseException:
            # Adapter construction registers SDK callbacks. Context/fingerprint
            # creation in HostBridge can fail before a bridge is assigned.
            if bridge is not None:
                bridge.stop()
            elif adapter is not None:
                adapter.close()
            raise
        _bridge = bridge
    return _bridge


def stop():
    global _bridge
    if _bridge is not None:
        bridge, _bridge = _bridge, None
        bridge.stop()


def initializeSDPlugin():
    return start()


def uninitializeSDPlugin():
    stop()


def reload_installed():
    """No-argument entry for the common bridge's delayed named reload."""
    from .lifecycle import reload_installed as fixed_reload
    return fixed_reload()


def _reload_dependencies_and_start():
    """Called only after lifecycle has stopped the bridge and refreshed root.

    SDK/PySide/registered UI singleton modules, qt_lifetime and _qt_drag_relay
    are retained. The old common
    dispatcher is stopped before common.host creates a new bridge dispatcher.
    Requests cannot supply modules, paths or source code.
    """
    import importlib
    import sys
    for name in ("substance_mcp_common.protocol", "substance_mcp_common.jobs",
                 "substance_mcp_common.runtime", "substance_mcp_common.host",
                 "substance_mcp_common.windows_capture",
                 "substance_mcp_common.window_target",
                 "substance_mcp_common.pointer_drag",
                 "designer_mcp_contract.domain", "designer_mcp_contract",
                 "designer_mcp_host.diagnostics", "designer_mcp_host.codec", "designer_mcp_host.base",
                 "designer_mcp_host.packages", "designer_mcp_host.graphs",
                 "designer_mcp_host.patch", "designer_mcp_host.output",
                 "designer_mcp_host.ui", "designer_mcp_host.specialized",
                 "designer_mcp_host.cli_jobs", "designer_mcp_host.resources",
                 "designer_mcp_host.viewer",
                 "designer_mcp_host.library",
                 "designer_mcp_host.dependencies",
                 "designer_mcp_host.inspector",
                 "designer_mcp_host.environment_drag",
                 "designer_mcp_host.environment_scene",
                 "designer_mcp_host.library_ui",
                 "designer_mcp_host.lifecycle",
                 "designer_mcp_host.adapter"):
        module = sys.modules.get(name)
        if module is not None:
            importlib.reload(module)
    return start()
