"""Painter-owned host plugin. No MCP SDK or foreign Qt bindings."""

_bridge = None


def start():
    global _bridge
    if _bridge is None:
        from .bridge import HostBridge
        candidate = HostBridge()
        try:
            candidate.start()
        except Exception:
            candidate.stop()
            raise
        _bridge = candidate
    return _bridge


def stop():
    global _bridge
    if _bridge is not None:
        _bridge.stop()
        _bridge = None


def reload_installed():
    import importlib
    import sys
    stop()
    # Dependencies first, then their consumers. This is limited to our own code.
    names = ["substance_mcp_common.errors", "substance_mcp_common.validation", "substance_mcp_common.windows_capture", "substance_mcp_common.window_target", "substance_mcp_common.pointer_drag", "painter_mcp_contract"]
    names += ["painter_mcp_contract." + n for n in ("core", "project", "layers", "assets", "output", "ui", "recipe", "layer_ui", "layer_drag", "layer_group", "iray", "paint", "history", "warp", "layer_export")]
    names += ["painter_mcp_host." + n for n in ("codec", "errors", "jobs", "context", "host_versions", "registry", "obj_geometry")]
    names += ["painter_mcp_host.services." + n for n in ("project", "layers", "assets", "output", "capture", "viewport_display", "ui", "recipe_cleanup", "recipe", "layer_serialization", "layer_ui", "layer_drag", "effect_move", "layer_flatten", "layer_move", "layer_clipboard_move", "layer_group", "iray", "paint_targets", "paint_controls", "paint_resources", "skew", "stencil", "history", "uv_affine", "uv_coordinates", "mesh_coordinates", "paint_raster", "paint_quality", "layer_export_image_headers", "layer_export", "paint_layer_raster", "paint_layer_history", "uv_calibration", "uv_navigation", "uv_mask_calibration", "paint", "warp")]
    names += ["painter_mcp_host.bridge"]
    importlib.invalidate_caches()
    for name in names:
        if name in sys.modules:
            importlib.reload(sys.modules[name])
    start()
