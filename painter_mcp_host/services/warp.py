"""Observed Warp grid controls, with native UID and input-context guards."""
import math
import time
import shiboken6
from PySide6.QtCore import QEvent, QPoint, QTimer, Qt
from PySide6.QtGui import QAction, QKeyEvent
from PySide6.QtWidgets import QApplication, QLineEdit, QMenu, QToolButton, QWidget
from substance_painter import application, layerstack, project, textureset, ui as painter_ui
from painter_mcp_contract.warp import TOOLS
from ..errors import PainterError, PreconditionError
from ..host_versions import require_supported
from . import history, layers, ui, uv_coordinates

FIELDS = ("linked", "rows", "columns", "automatic_tangents")
LABELS = {"rows": {"Rows", "Row", "\ud589"}, "columns": {"Columns", "Column", "\uc5f4"}}


def _target(ctx, args):
    require_supported(application.version(), "painter_warp_grid_status")
    node = layers._node(ctx, args["node"], (layerstack.FillLayerNode, layerstack.FillEffectNode))
    _selection(node.uid(), node.get_stack().stack_id)
    return node


def _selection(uid, stack_id):
    if painter_ui.get_current_mode() != painter_ui.UIMode.Edition:
        raise PreconditionError("warp_mode_required", "Warp controls require Edition mode.")
    node = layerstack.get_node_by_uid(uid)
    stack = textureset.get_active_stack()
    if stack.stack_id != stack_id or node.get_stack().stack_id != stack_id or [n.uid() for n in layerstack.get_selected_nodes(stack)] != [uid]:
        raise PreconditionError("warp_selection_changed", "Select exactly the requested Warp Fill layer/effect.")
    if not isinstance(node, (layerstack.FillLayerNode, layerstack.FillEffectNode)) or node.get_projection_mode() != layerstack.ProjectionMode.Warp:
        raise PreconditionError("warp_projection_required", "The selected Fill must use Warp projection.")
    if isinstance(node, layerstack.LayerNode) and layerstack.get_selection_type(node) != layerstack.SelectionType.Content:
        raise PreconditionError("warp_content_required", "Select the Fill layer's Content for Warp controls.")
    return node


def _panel():
    buttons = [w for w in ui._root().findChildren(QToolButton)
               if w.metaObject().className() == "Alg::WarpSettings" and w.isVisible() and w.isEnabled()]
    if len(buttons) != 1:
        raise PainterError("warp_controls_unavailable", "Expected one visible native Warp settings button.")
    button, menu = buttons[0], buttons[0].menu()
    if not isinstance(menu, QMenu):
        raise PainterError("ui_contract_changed", "The Warp settings button has no native menu.")
    panels = [w for w in menu.findChildren(QWidget) if w.metaObject().className() == "Alg::WarpSettingsMenu"]
    if len(panels) != 1:
        raise PainterError("ui_contract_changed", "Expected the observed Warp settings menu panel.")
    return button, menu, panels[0]


def _controls(panel):
    controls = {}
    for name, labels in LABELS.items():
        matches = [w for w in panel.findChildren(QWidget)
                   if w.metaObject().className() == "Alg::Slider" and w.property("text") in labels]
        if len(matches) != 1 or matches[0].property("precision") != 0:
            raise PainterError("ui_contract_changed", "Expected the observed integer Warp divisions editor: " + name)
        controls[name] = matches[0]
    links = panel.findChildren(QToolButton, "warp_grid_link_width_height")
    if len(links) != 1 or not links[0].isCheckable():
        raise PainterError("ui_contract_changed", "The Warp divisions link control is unavailable.")
    controls["linked"] = links[0]
    actions = [a for a in ui._root().findChildren(QAction) if a.objectName() == "warp_auto_tangent_action"]
    buttons = ui._root().findChildren(QToolButton, "warp_auto_tangent")
    if len(actions) != 1 or not actions[0].isCheckable() or len(buttons) != 1:
        raise PainterError("ui_contract_changed", "The native Warp automatic tangents control is unavailable.")
    controls["automatic_tangents"] = actions[0]
    controls["tangents_button"] = buttons[0]
    return controls


def _number(widget, name):
    value = widget.property(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value != int(value):
        raise PainterError("warp_readback_unavailable", "Native Warp divisions editor returned an invalid " + name + ".")
    return int(value)


def _read(ctx, uid, stack_id):
    node = _selection(uid, stack_id)
    button, menu, panel = _panel()
    if not menu.isVisible() or not panel.isVisible():
        raise PainterError("warp_menu_refresh_required", "Open the native Warp menu before observing its current values.")
    controls = _controls(panel)
    return {"uid": uid, "node": layers._ref(ctx, node),
            "rows": _number(controls["rows"], "value"), "columns": _number(controls["columns"], "value"),
            "linked": controls["linked"].isChecked(),
            "automatic_tangents": controls["automatic_tangents"].isChecked(),
            "controls": {**{name: {"enabled": controls[name].isEnabled(),
                                    "minimum": _number(controls[name], "editorMin"),
                                    "maximum": _number(controls[name], "editorMax")}
                              for name in ("rows", "columns")},
                         "linked": {"enabled": controls["linked"].isEnabled()},
                         "automatic_tangents": {"enabled": controls["automatic_tangents"].isEnabled()
                                                  and controls["tangents_button"].isEnabled()}},
            "menu_visible": menu.isVisible(), "divisions_readback": "native_ui_controls",
            "control_point_readback_available": False, "complete_warp_snapshot": False}


def status(ctx, args):
    return _grid_job(ctx, args, {})


def _numeric_input(slider, value):
    editors = [w for w in slider.findChildren(QLineEdit, "value")
               if w.metaObject().className() == "Alg::CustomLineEdit" and w.isVisible()
               and w.isEnabled() and not w.isReadOnly()]
    if len(editors) != 1:
        raise PainterError("warp_editor_unavailable", "The native Warp numeric input is unavailable.")
    editor = editors[0]
    editor.setFocus(Qt.FocusReason.OtherFocusReason)
    editor.setText(editor.locale().toString(value))
    for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
        QApplication.sendEvent(editor, QKeyEvent(kind, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier, "\r"))


def settings(ctx, args):
    requested = {name: args[name] for name in FIELDS if name in args}
    if not requested:
        raise ValueError("Supply Warp divisions, linking and/or automatic tangents.")
    return _grid_job(ctx, args, requested)


def _grid_job(ctx, args, requested):
    if QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PreconditionError("modal_dialog", "Resolve the host modal/popup before observing or changing Warp controls.")
    root = ui._root()
    if not uv_coordinates._foreground(root):
        raise PreconditionError("warp_foreground_required", "Painter must already be the actual Windows foreground before opening its Warp menu; no activation is requested.")
    node = _target(ctx, args)
    uid, stack_id = node.uid(), node.get_stack().stack_id
    project_uuid = str(project.get_uuid())
    button, menu, panel = _panel()
    watch = history.Watch("Warp grid settings", group=False)
    try:
        job = ctx.jobs.create("warp_grid_settings" if requested else "warp_grid_observe",
                              operation="painter_warp_grid_settings" if requested else "painter_warp_grid_status")
    except Exception:
        watch.close()
        raise
    job.start()
    timer = QTimer()
    timer.setSingleShot(True)
    pending = list(requested)
    applied = []
    before = None
    linked = None
    phase = {"name": "opening", "started": time.monotonic(), "menu_open_requests": 0}

    def close_menu():
        if shiboken6.isValid(menu):
            menu.close()

    def guard():
        if (ctx.document_id != job.document or not project.is_open()
                or str(project.get_uuid()) != project_uuid):
            raise PainterError("document_changed", "Document changed while applying Warp settings.")
        if watch.user_input:
            raise PainterError("warp_input_interrupted", "User input interrupted Warp settings.")
        _selection(uid, stack_id)
        if not all(shiboken6.isValid(w) for w in (root, button, menu, panel)) or ui._root() is not root:
            raise PainterError("warp_controls_unavailable", "The owned Warp controls disappeared.")
        current_button, current_menu, current_panel = _panel()
        if current_button is not button or current_menu is not menu or current_panel is not panel:
            raise PainterError("warp_controls_changed", "The native Warp control context was replaced.")
        if QApplication.activeModalWidget() or QApplication.activePopupWidget() not in (None, menu):
            raise PainterError("modal_dialog", "The native popup context changed during Warp settings.")
        if (not uv_coordinates._foreground(root)
                and (not menu.isVisible() or uv_coordinates._window_api().GetForegroundWindow() != int(menu.winId()))):
            raise PainterError("warp_foreground_changed", "Painter and its exact owned Warp menu lost the actual foreground.")
        if time.monotonic() - phase["started"] > 10:
            raise PainterError("warp_settings_timeout", "Native Warp settings did not complete in time.")

    def data(after=None):
        return {"uid": uid, "before": before, "requested": requested, "applied": list(applied),
                "after": after, "phase": phase["name"], "changes_may_remain": bool(applied),
                "opens_owned_menu": True, "requires_foreground": True,
                "menu_open_requests": phase["menu_open_requests"],
                "view_changes_may_remain": phase["menu_open_requests"] > 0,
                "control_point_readback_available": False}

    def step():
        nonlocal before, linked
        if job.state != "running":
            return
        try:
            guard()
            if not menu.isVisible():
                phase["menu_open_requests"] += 1
                menu.popup(button.mapToGlobal(QPoint(0, button.height())))
                phase["name"] = "applying"
                timer.start(150)
                return
            if before is None:
                # aboutToShow refreshes the menu from the current native grid.
                # Never use its hidden/default or prior-node values as baseline.
                before = _read(ctx, uid, stack_id)
                linked = requested.get("linked", before["linked"])
                if linked and "rows" in requested and "columns" in requested and requested["rows"] != requested["columns"]:
                    raise ValueError("Unlink the grid divisions before requesting unequal rows and columns.")
                for name, value in requested.items():
                    if name == "columns" and before["linked"] and requested.get("linked") is False:
                        pass  # Unlinking first enables columns; step() re-verifies enabled after toggling linked.
                    elif before[name] != value and not before["controls"][name]["enabled"]:
                        raise PreconditionError("warp_control_disabled", "Painter has disabled the Warp control: " + name)
                    if name in ("rows", "columns") and not before["controls"][name]["minimum"] <= value <= before["controls"][name]["maximum"]:
                        raise ValueError("Warp divisions are outside the native editor range.")
            if pending:
                name = pending.pop(0)
                current = _read(ctx, uid, stack_id)
                if current[name] != requested[name]:
                    if not current["controls"][name]["enabled"]:
                        raise PreconditionError("warp_control_disabled", "Painter disabled the Warp control: " + name)
                    controls = _controls(panel)
                    # Track attempts before input: a failed native commit can
                    # still leave a mutation behind.
                    applied.append(name)
                    if name in ("rows", "columns"):
                        _numeric_input(controls[name], requested[name])
                    elif name == "linked":
                        controls[name].click()
                    else:
                        controls[name].trigger()
                timer.start(150)
                return
            phase["name"] = "reading_result"
            after = _read(ctx, uid, stack_id)
            expected = dict(requested)
            if linked and ("rows" in expected or "columns" in expected):
                expected["rows"] = expected["columns"] = expected.get("columns", expected.get("rows"))
            if any(after[name] != value for name, value in expected.items()):
                close_menu()
                job.fail("warp_settings_unconfirmed", "Native Warp controls do not match the requested values.", data(after))
                return
            close_menu()
            after["menu_visible"] = menu.isVisible()
            job.succeed(data(after))
        except Exception as exc:
            close_menu()
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), data())

    def cancel():
        timer.stop()
        close_menu()
        job.finish("cancelled", data())

    timer.timeout.connect(step)
    job.set_cancel(cancel)
    for cleanup in (timer.stop, close_menu, watch.close, timer.deleteLater):
        job.add_cleanup(cleanup)
    timer.start(0)
    return job.accepted({"uid": uid, "requested": requested})


def register(registry):
    registry.add(TOOLS[0], status)
    registry.add(TOOLS[1], settings)
