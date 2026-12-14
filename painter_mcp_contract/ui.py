from . import spec, STRING, REF, BOOL

OFFSET = {"type": "integer", "minimum": 0, "maximum": 4096}
INSPECT_PAGE = {"limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "offset": OFFSET, "include_inherited": BOOL}

TOOLS = [
    spec("painter_ui_catalog", "Inspect app-owned Qt actions/widgets; returns session references and observed IDs.", {"filter": STRING, "widgets": BOOL, "limit": {"type": "integer", "minimum": 1, "maximum": 2000}}, requires_project=False, busy_safe=True, route="qt6"),
    spec("painter_ui_mode", "Read/switch the official Edition, Baking or Visualisation (Iray) mode.", {"mode": STRING}, mutates=True, route="python"),
    spec("painter_ui_capture", "Save visible Windows desktop pixels of Painter's main client or named viewport, including native Vulkan presentation. Requires Painter foreground without covering top-level windows; does not activate it or claim render completion.",
         {"path": STRING, "overwrite": BOOL, "viewport": {"type": "string", "enum": ["2d", "3d"]}}, ["path"], mutates=True, requires_project=False, route="windows_desktop_composition"),
    spec("painter_ui_action", "Trigger an observed enabled Qt action with explicit session reference; returns observed UI state, not a claim of painting/render completion.", {"target": REF}, ["target"], mutates=True, route="qt6"),
    spec("painter_ui_layout", "Read/store or restore the official mode layout as base64.", {"mode": STRING, "layout_base64": STRING, "reset": BOOL}, mutates=True, requires_project=False),
    spec("painter_ui_show", "Show Painter's official main window; window visibility/focus can change.", mutates=True, requires_project=False),
    spec("painter_ui_inspect", "Read observed widget/action/QObject metadata, dynamic properties, children and attached actions without writing properties. Each section uses offset/limit (default 0/100); include_inherited defaults false. Optional model_data reads bounded public item-model roles/rows on an item view or directly referenced QAbstractItemModel; model_mime also reads native MIME payloads. model_parent is an observed hierarchy of column-zero row numbers. Child references support further inspection.", {"target": REF, **INSPECT_PAGE, "model_data": BOOL, "model_mime": BOOL,
         "model_parent": {"type": "array", "items": OFFSET, "maxItems": 16}}, ["target"], requires_project=False, busy_safe=True, route="qt6"),
    spec("painter_layer_ui_actions", "Select a native node UID and refresh current layer context actions through the observed Painter 12.1.5 Qt6 slot. Action discovery does not implement independent duplicate/move.", {"node": REF}, ["node"], mutates=True, route="qt6"),
    spec("painter_layer_ui_discover", "Read only the Painter 12.1.5 LayersStackView QObject subtree, native selection, public slot metadata and exposed MenuRole enums. Does not select nodes, open menus, invoke slots or implement duplicate/move. Objects use offset/limit (default 0/16); metadata sections use metadata_limit (default 32), with child references for further inspection.",
         {"offset": OFFSET, "limit": {"type": "integer", "minimum": 1, "maximum": 64},
          "metadata_limit": {"type": "integer", "minimum": 1, "maximum": 64}}, route="qt6"),
]

TOOLS.extend([
    spec("painter_layer_context_menu", "Select one native layer UID, correlate the unique selected LayerView, and open its native Qt context menu. Returns an accepted observation job with action references. No MenuRole value or screen coordinate is guessed.",
         {"node": REF, "keep_open": BOOL}, ["node"], mutates=True, route="qt6"),
    spec("painter_ui_menu_close", "Close an explicitly observed native QMenu.", {"target": REF}, ["target"], mutates=True, route="qt6"),
    spec("painter_ui_welcome_dismiss", "Dismiss the exact observed Painter 12.1.5 WelcomeScreen modal without activating a recent project or another dialog.", {"target": REF}, ["target"], mutates=True, requires_project=False, route="qt6"),
    spec("painter_viewport_display_status", "Read the actual 2D/3D viewport display selector, including native channel/mesh-map/material choices, labels and enabled states. Distinct from the layer-stack channel selector.",
         {"viewport": {"type": "string", "enum": ["2d", "3d"]}}, route="observed_qt6_display_selector"),
    spec("painter_viewport_display_set", "Select an enabled native viewport display choice by its observed index and exact text. Returns an asynchronous job verifying retained selector state; render completion is separate.",
         {"viewport": {"type": "string", "enum": ["2d", "3d"]}, "index": {"type": "integer", "minimum": 0, "maximum": 255}, "expected_text": STRING},
         ["index", "expected_text"], mutates=True, route="observed_qt6_display_selector"),
])

# These handlers already enforce this exact native UI version. Generic Qt
# inspection/actions and public SDK mode/layout operations have no such claim.
for _tool in TOOLS:
    if _tool["name"] in {
        "painter_layer_ui_actions", "painter_layer_ui_discover",
        "painter_layer_context_menu", "painter_ui_welcome_dismiss",
        "painter_viewport_display_status", "painter_viewport_display_set",
    }:
        _tool["host_versions"] = ["12.1.5", "12.2.1"]
