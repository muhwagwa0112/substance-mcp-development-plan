"""Baking-mode skew controls correlated with the native texture-set selection."""
import math
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget, QPushButton, QCheckBox, QAbstractItemView
from substance_painter import baking, textureset, event, resource, ui as painter_ui
from ..errors import PainterError, PreconditionError
from . import assets, ui, paint_controls


def _controls():
    paint_controls._version()
    panels = [w for w in ui._root().findChildren(QWidget)
              if w.objectName() == "skewSettingsView" and w.metaObject().className() == "QFrame"]
    if len(panels) != 1:
        raise PainterError("ui_contract_changed", "Expected one native skew settings panel.")
    result = {}
    for key, name, cls in (("painting", "paintSkewCorrection", QPushButton),
                           ("edge_protection", "skewEdgeProtectionEnable", QCheckBox),
                           ("edge_distance", "skewEdgeProtectionDistance", QWidget),
                           ("edge_contrast", "skewEdgeProtectionContrast", QWidget)):
        matches = [w for w in panels[0].findChildren(cls) if w.objectName() == name]
        if len(matches) != 1 or (key.startswith("edge_") and key != "edge_protection"
                                and matches[0].metaObject().className() != "Alg::Slider"):
            raise PainterError("ui_contract_changed", "Expected the observed skew control: " + name)
        result[key] = matches[0]
    if not result["painting"].isCheckable():
        raise PainterError("ui_contract_changed", "Native skew paint button is no longer checkable.")
    return result


def _selected():
    panels = [w for w in ui._root().findChildren(QWidget)
              if w.metaObject().className() == "Alg::TextureSetsView" and w.isVisible()]
    views = [w for panel in panels for w in panel.findChildren(QAbstractItemView)
             if w.metaObject().className() == "Alg::TreeView" and w.isVisible()]
    if len(views) != 1 or views[0].model() is None:
        raise PainterError("skew_selection_unconfirmed", "Expected the native Baking texture-set tree.")
    names = {views[0].model().data(i, Qt.ItemDataRole.DisplayRole)
             for i in views[0].selectionModel().selectedIndexes() if i.column() == 0}
    if len(names) != 1:
        raise PainterError("skew_selection_unconfirmed", "Select exactly one native Baking texture set.")
    name = names.pop()
    from ..codec import texture_set_name
    matches = [ts for ts in textureset.all_texture_sets() if texture_set_name(ts) == name]
    if len(matches) != 1:
        raise PainterError("skew_selection_unconfirmed", "Native selection does not identify one texture set.")
    return matches[0]


def status(ctx, args):
    controls = _controls()
    result = {"mode": ctx.encode(painter_ui.get_current_mode()),
              "painting": controls["painting"].isChecked(),
              "paint_enabled": controls["painting"].isEnabled(),
              "controls_visible": controls["painting"].isVisible()}
    for key in ("edge_protection", "edge_distance", "edge_contrast"):
        w = controls[key]
        result[key] = {"value": w.isChecked() if key == "edge_protection" else w.property("value"),
                       "enabled": w.isEnabled()}
        if key != "edge_protection":
            result[key].update(minimum=w.property("editorMin"), maximum=w.property("editorMax"))
    if painter_ui.get_current_mode() == painter_ui.UIMode.Baking:
        ts = _selected()
        result["texture_set"] = assets._ts_ref(ctx, ts)
        common = baking.BakingParameters.from_texture_set(ts).common()
        result["baking_conditions"] = {key: assets._wire(ctx, common[key].value())
                                       for key in ("LowAsHigh", "HipolyMesh", "CageMode", "SmoothNormals")}
    return result


def target(ctx, value):
    if painter_ui.get_current_mode() != painter_ui.UIMode.Baking or not _controls()["painting"].isChecked():
        raise PreconditionError("skew_painting_required", "Enable native skew painting in Baking mode first.")
    ts = assets._texture_set(ctx, value)
    if _selected().material_id != ts.material_id:
        raise PreconditionError("skew_selection_changed", "The native Baking selection must match the requested texture set.")
    stack = textureset.get_active_stack()
    if stack.material().material_id != ts.material_id or stack.name() != "Skew map":
        raise PreconditionError("skew_stack_unconfirmed", "The active stack is not the observed native skew map.")
    from substance_painter import layerstack
    nodes = layerstack.get_root_layer_nodes(stack)
    paint_nodes = [n for n in nodes if isinstance(n, layerstack.PaintLayerNode) and n.get_name() == "skew_paint_layer"]
    other_nodes = [n for n in nodes if n not in paint_nodes]
    if len(paint_nodes) != 1 or any(not isinstance(n, layerstack.FillLayerNode) or n.get_name() != "" for n in other_nodes):
        raise PreconditionError("skew_layer_unconfirmed", "Expected the native skew paint layer in its dedicated stack.")
    return ts, paint_nodes[0]


class RebakeWatch:
    """Match native start/end events within one uninterrupted skew stroke."""
    def __init__(self, ctx, ts, job):
        self.ctx, self.ts, self.job = ctx, ts, job
        self.started = 0
        self.token = None
        self.native_status = None
        self.invalid = None
        self.armed = False
        self.closed = False
        self.subscriptions = []
        try:
            self.subscriptions.append(ctx.events.bind(event.BakingProcessAboutToStart, self.about))
            self.subscriptions.append(ctx.events.bind(event.BakingProcessEnded, self.ended))
        except Exception:
            self.close()
            raise

    def about(self, evt):
        if self.closed or not self.armed:
            return
        self.started += 1
        if self.started != 1:
            self.invalid = "More than one native bake started during this stroke."
        self.token = evt.stop_source
        self.native_status = None
        try:
            from ..codec import texture_set_name
            if self.ctx.document_id != self.job.document or target(self.ctx, texture_set_name(self.ts))[0].material_id != self.ts.material_id:
                self.invalid = "Skew context changed at native bake start."
        except Exception as exc:
            self.invalid = str(exc)

    def ended(self, evt):
        if not self.closed and self.armed and self.token is not None:
            if self.native_status is not None:
                self.invalid = "More than one native bake end was observed."
            self.native_status = evt.status

    def result(self):
        outputs = []
        complete = self.started == 1 and self.native_status == baking.BakingStatus.Success and not self.invalid
        if complete:
            for usage in dict.fromkeys(assets._members(textureset.MeshMapUsage).values()):
                identifier = self.ts.get_mesh_map_resource(usage)
                if identifier is not None:
                    outputs.append({"map": assets._wire(self.ctx, usage), "resource_url": identifier.url(),
                                    "available": bool(resource.Resource.retrieve(identifier))})
            if not outputs or any(not o["available"] for o in outputs):
                complete = False
                self.invalid = "Completed bake map resources were not all available."
        return {"completion_established": bool(complete), "native_starts": self.started,
                "native_status": assets._wire(self.ctx, self.native_status), "outputs": outputs,
                "scope": "exclusive_native_bake_during_skew_stroke",
                "reason": self.invalid or (None if complete else "No exclusive successful native bake start/end was observed.")}

    def close(self):
        self.closed = True
        while self.subscriptions:
            self.subscriptions.pop()()


def settings(ctx, args):
    if painter_ui.get_current_mode() != painter_ui.UIMode.Baking:
        raise PreconditionError("baking_mode_required", "Enter Baking mode and select the target texture set first.")
    if QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PreconditionError("modal_dialog", "Resolve the host modal/popup before changing skew settings.")
    ts = assets._texture_set(ctx, args["texture_set"])
    if _selected().material_id != ts.material_id:
        raise PreconditionError("skew_selection_changed", "The native Baking selection must match the requested texture set.")
    values = {k: args[k] for k in ("painting", "edge_protection", "edge_distance", "edge_contrast") if k in args}
    if not values:
        raise ValueError("Supply at least one skew setting.")
    controls = _controls()
    for key, value in values.items():
        w = controls[key]
        will_enable = key in {"edge_distance", "edge_contrast"} and values.get("edge_protection") is True
        if not w.isVisible() or (not w.isEnabled() and not will_enable):
            raise PreconditionError("skew_control_disabled", "Native skew control is unavailable: " + key,
                                    status(ctx, {}))
        if key in ("painting", "edge_protection"):
            if not isinstance(value, bool):
                raise ValueError(key + " must be boolean.")
        elif isinstance(value, bool) or not math.isfinite(value) or not w.property("editorMin") <= value <= w.property("editorMax"):
            raise ValueError(key + " is outside the observed native editor range.")
    for key, value in values.items():
        w = controls[key]
        if not w.isEnabled():
            raise PainterError("skew_control_disabled", "Native skew control remained unavailable: " + key)
        if key in ("painting", "edge_protection"):
            if w.isChecked() != value:
                w.click()
        elif not w.setProperty("value", value):
            raise PainterError("skew_write_failed", "Native skew property setter failed: " + key)
    after = status(ctx, {})
    for key, value in values.items():
        observed = after[key] if key == "painting" else after[key]["value"]
        if not math.isclose(float(observed), float(value), abs_tol=1e-6):
            raise PainterError("skew_write_unconfirmed", "Requested skew settings did not read back.", after)
    return after
