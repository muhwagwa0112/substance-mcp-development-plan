"""Observed tool actions and brush parameter controls, scoped to Painter's UI."""
import math
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QWidget, QToolButton, QLineEdit
from substance_painter import application, ui as painter_ui
from ..errors import PainterError
from . import ui

PROFILES = {"paint": ("Paint", "Paint", "1"), "eraser": ("Eraser", "Eraser", "2"),
            "smudge": ("Smudge", "Smudge", "5"), "clone_relative": ("Clone", "clone_relative", "6"),
            "clone_absolute": ("Clone", "clone_absolute", "Ctrl+6"),
            "polygon_fill": ("Geometry", "Geometry", "4"), "projection": ("PaintProjective", "PaintProjective", "3"),
            "path_paint": ("Curve", "Curve_Stroke_3D", ""), "path_fill": ("Curve", "Curve_Fill", ""),
            "path_ribbon": ("Curve", "Curve_Ribbon", ""), "path_eraser": ("Curve", "Curve_Eraser_Stroke_3D", ""),
            "path_smudge": ("Curve", "Curve_Smudge_Stroke_3D", "")}
FIELDS = ("size", "flow", "opacity", "spacing", "size_pressure", "flow_pressure")
POLYGON_MODES = {"triangle": "triangle", "polygon": "polygon", "mesh": "element", "uv_chunk": "uvchunk"}


def _version():
    if application.version() != "12.1.5":
        raise PainterError("ui_version_unprobed", "The paint UI profile is established only for Painter 12.1.5.")


def action(tool):
    _version()
    button, name, shortcut = PROFILES[tool]
    buttons = [w for w in ui._root().findChildren(QWidget)
               if w.objectName() == button and w.metaObject().className() == "Alg::ToolButtonMenu"]
    if len(buttons) != 1:
        raise PainterError("ui_contract_changed", "Expected the observed native tool button: " + button)
    actions = [a for a in buttons[0].actions() if a.objectName() == name and a.shortcut().toString() == shortcut]
    if len(actions) != 1 or not actions[0].isCheckable():
        raise PainterError("ui_contract_changed", "Expected the observed native tool action: " + name)
    return actions[0]


def tools():
    result = {}
    for key in PROFILES:
        if painter_ui.get_current_mode() == painter_ui.UIMode.Baking and key not in {"paint", "eraser", "polygon_fill"}:
            result[key] = {"enabled": False, "selected": False, "reason": "Tool is unavailable in native skew painting."}
            continue
        a = action(key)
        result[key] = {"enabled": a.isEnabled(), "selected": a.isChecked(), "native_name": a.objectName()}
    return result


def select(tool):
    a = action(tool)
    if not a.isEnabled():
        raise PainterError("paint_tool_unavailable", "The native tool action is disabled: " + tool)
    if not a.isChecked():
        a.trigger()
    if not a.isChecked():
        raise PainterError("tool_selection_unconfirmed", "Native tool selection did not read back: " + tool)


def _controls():
    _version()
    panels = [w for w in ui._root().findChildren(QWidget)
              if w.objectName() == "paint_editor_toolbar_current_tool"
              and w.metaObject().className() == "Alg::ToolBarBrushStampParametersView" and w.isVisible()]
    if len(panels) != 1:
        raise PainterError("brush_controls_unavailable", "The observed native brush parameter toolbar is unavailable for this tool.")
    controls = {}
    for name in FIELDS:
        native_name = name.replace("_pressure", "_binding_button") if name.endswith("_pressure") else name
        native_class = "Alg::PressureToolButton" if name.endswith("_pressure") else "Alg::Slider"
        matches = [w for w in panels[0].findChildren(QWidget) if w.objectName() == native_name
                   and w.metaObject().className() == native_class]
        if len(matches) != 1:
            raise PainterError("ui_contract_changed", "Expected one native brush control: " + native_name)
        controls[name] = matches[0]
    return controls


def read():
    controls = _controls()
    result = {}
    for key, w in controls.items():
        if key.endswith("_pressure"):
            if not isinstance(w, QToolButton) or not w.isCheckable():
                raise PainterError("ui_contract_changed", "Native brush pressure button is not checkable.")
            result[key] = {"value": w.isChecked(), "enabled": w.isEnabled()}
        else:
            result[key] = {"value": w.property("value"), "minimum": w.property("editorMin"),
                           "maximum": w.property("editorMax"), "precision": w.property("precision"),
                           "enabled": w.isEnabled()}
    return result


def apply(values):
    if not values:
        return read()
    controls, before = _controls(), read()
    for key, value in values.items():
        if key not in controls:
            raise ValueError("Unknown brush parameter: " + key)
        if not controls[key].isEnabled():
            raise PainterError("brush_control_disabled", "Native brush control is disabled: " + key)
        if key.endswith("_pressure"):
            if not isinstance(value, bool):
                raise ValueError(key + " must be a boolean.")
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not before[key]["minimum"] <= value <= before[key]["maximum"]:
            raise ValueError(key + " is outside its observed native editor range.")
        elif before[key]["precision"] == 0 and int(value) != value:
            raise ValueError(key + " requires an integer value.")
    for key, value in values.items():
        w = controls[key]
        if key.endswith("_pressure"):
            if w.isChecked() != value:
                w.click()
        elif not w.setProperty("value", value):
            raise PainterError("brush_write_failed", "Native brush property setter failed: " + key)
    after = read()
    if any(not math.isclose(float(after[key]["value"]), float(value), abs_tol=1e-6) for key, value in values.items()):
        raise PainterError("brush_write_unconfirmed", "Native brush settings do not match the requested values.", {"current": after})
    return after


def mask_value(value=None):
    """Observed grayscale editor: numeric header inside the native color slider."""
    _version()
    panels = [w for w in ui._root().findChildren(QWidget)
              if w.objectName() == "grayscaleView" and w.metaObject().className() == "Alg::MonoChannelParametersView"
              and w.isVisible() and w.isEnabled()]
    sliders = [w for panel in panels for w in panel.findChildren(QWidget, "GrayScaleSlider")
               if w.metaObject().className() == "Alg::GrayScaleSlider" and w.isVisible() and w.isEnabled()]
    headers = [w for slider in sliders for w in slider.findChildren(QWidget)
               if w.metaObject().className() == "Alg::SliderHeader" and w.isVisible() and w.isEnabled()]
    if len(panels) != 1 or len(sliders) != 1 or len(headers) != 1:
        raise PainterError("mask_value_unavailable", "Expected the observed grayscale paint editor for the selected target.")
    header = headers[0]
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError("mask_value must be a finite number between 0 and 1.")
        editors = [w for w in header.findChildren(QLineEdit, "value")
                   if w.metaObject().className() == "Alg::CustomLineEdit" and w.isVisible() and w.isEnabled() and not w.isReadOnly()]
        if len(editors) != 1:
            raise PainterError("mask_value_unavailable", "The native grayscale numeric editor is unavailable.")
        editor = editors[0]
        editor.setFocus(Qt.FocusReason.OtherFocusReason)
        editor.setText(editor.locale().toString(float(value), "g", 12))
        # The header's value setter updates its presentation only. Commit the
        # actual native numeric edit through the public QLineEdit input path.
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QApplication.sendEvent(editor, QKeyEvent(kind, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier, "\r"))
    current = header.property("value")
    if isinstance(current, bool) or not isinstance(current, (int, float)) or not math.isfinite(current):
        raise PainterError("mask_value_unavailable", "The native grayscale editor did not return a numeric value.")
    if value is not None and not math.isclose(current, value, abs_tol=1e-6):
        raise PainterError("mask_value_write_unconfirmed", "Native grayscale value does not match the request.")
    return {"value": current, "class": "Alg::SliderHeader"}


def _polygon_controls():
    _version()
    panels = [w for w in ui._root().findChildren(QWidget)
              if w.objectName() == "paint_editor_toolbar_current_tool"
              and w.metaObject().className() == "Alg::ToolBarDecalParametersView" and w.isVisible()]
    if len(panels) != 1:
        raise PainterError("polygon_controls_unavailable", "Select Polygon Fill before using its native fill mode controls.")
    controls = {}
    for key, name in POLYGON_MODES.items():
        buttons = panels[0].findChildren(QToolButton, name)
        if len(buttons) != 1 or not buttons[0].isCheckable():
            raise PainterError("ui_contract_changed", "Expected one observed Polygon Fill mode button: " + name)
        controls[key] = buttons[0]
    return controls


def polygon_modes():
    buttons = _polygon_controls()
    selected = [key for key, button in buttons.items() if button.isChecked()]
    if len(selected) != 1:
        raise PainterError("polygon_mode_unconfirmed", "The native Polygon Fill toolbar does not have one selected mode.")
    return {"current": selected[0], "modes": {key: {"enabled": button.isEnabled(), "selected": button.isChecked()}
                                             for key, button in buttons.items()}}


def select_polygon_mode(mode):
    button = _polygon_controls()[mode]
    if not button.isEnabled():
        raise PainterError("polygon_mode_unavailable", "The native Polygon Fill mode is disabled: " + mode)
    if not button.isChecked():
        button.click()
    result = polygon_modes()
    if result["current"] != mode:
        raise PainterError("polygon_mode_unconfirmed", "The requested Polygon Fill mode did not read back.")
    return result
