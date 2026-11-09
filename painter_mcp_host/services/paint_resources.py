"""Resource application through exact Assets/picker MIME and paint slot readback."""
import shiboken6
import time
import re
from PySide6.QtCore import QTimer, QUrl, Qt, QPointF, QEvent
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import (QApplication, QWidget, QAbstractItemView, QLabel, QMenu, QToolButton,
                              QComboBox, QCheckBox)
from substance_painter import resource, project, layerstack, textureset, ui as painter_ui
from ..errors import PainterError, PreconditionError
from . import assets, ui, paint_controls, paint_targets

SLOTS = {"alpha": "Alg::MaskParametersView", "stencil": "Alg::StencilParametersView",
         "material": "Alg::MaterialParametersView"}


def slot_metadata():
    """Bounded public metadata for the exact native applied-resource slots.

    Only Qt scalar/QUrl properties are read. Method signatures are metadata;
    no opaque resource conversion or inferred C++ getter is invoked.
    """
    relevant = re.compile(r"resource|source|url|identifier|value", re.I)
    scalars = {"QString", "QUrl", "bool", "int", "uint", "double", "float"}
    result = {}
    for name, panel_class in SLOTS.items():
        try:
            widget, objects = _slot(name), []
            while widget is not None and len(objects) < 8:
                meta = widget.metaObject()
                record = {"class": meta.className(), "object_name": widget.objectName(),
                          "properties": [], "method_signatures": []}
                for i in range(meta.propertyCount()):
                    prop = meta.property(i)
                    if not relevant.search(prop.name()):
                        continue
                    item = {"name": prop.name(), "type": prop.typeName(), "readable": prop.isReadable()}
                    if prop.isReadable() and prop.typeName() in scalars:
                        try:
                            value = prop.read(widget)
                            if isinstance(value, QUrl):
                                item["value"] = value.toString()
                            elif value is None or isinstance(value, (bool, int, float, str)):
                                item["value"] = value
                        except (RuntimeError, TypeError, ValueError) as exc:
                            item["read_error"] = str(exc)
                    record["properties"].append(item)
                for i in range(meta.methodCount()):
                    method = meta.method(i)
                    signature = bytes(method.methodSignature()).decode("utf-8", errors="replace")
                    if relevant.search(signature):
                        record["method_signatures"].append(signature)
                objects.append(record)
                if meta.className() == panel_class:
                    break
                widget = widget.parentWidget()
            result[name] = {"available": True, "objects": objects,
                            "applied_url_readback_available": False,
                            "scope": "public_metadata_and_scalar_properties_only"}
        except PainterError as exc:
            result[name] = {"available": False, "error": {"code": exc.code, "message": str(exc)}}
    return result


def _slot(name):
    panels = [w for w in ui._root().findChildren(QWidget)
              if w.metaObject().className() == SLOTS[name] and w.isVisible() and w.isEnabled()]
    candidates = []
    for panel in panels:
        for w in panel.findChildren(QWidget):
            if w.metaObject().className() != "Alg::DropZoneWidget" or not w.isVisible() or not w.isEnabled():
                continue
            if name == "material" and w.parent().objectName() != "sourceSelector":
                continue
            candidates.append(w)
    if len(candidates) != 1:
        raise PainterError("paint_resource_slot_unavailable", "Expected one observed native resource slot: " + name)
    return candidates[0]


def state():
    result = {}
    for name in SLOTS:
        try:
            widget = _slot(name)
            labels = widget.findChildren(QLabel, "dropzone_text")
            result[name] = labels[0].text() if len(labels) == 1 else widget.toolTip()
        except PainterError:
            result[name] = None
    try:
        result["brush_settings"] = paint_controls.read()
    except PainterError:
        result["brush_settings"] = None
    # Presets can differ only in alpha hardness/jitter/alignment while sharing
    # all six toolbar values. Include observed native parameter controls rather
    # than treating a valid preset application as unconfirmed in that case.
    result["brush_parameters"] = []
    for panel in ui._root().findChildren(QWidget):
        if panel.metaObject().className() not in {"Alg::BrushStampParametersView", "Alg::MaskParametersView"} or not panel.isVisible():
            continue
        for w in panel.findChildren(QWidget):
            if not w.isVisible():
                continue
            cls = w.metaObject().className()
            if cls == "Alg::Slider":
                value = w.property("value")
            elif isinstance(w, QComboBox):
                value = w.currentText()
            elif isinstance(w, QCheckBox):
                value = w.isChecked()
            else:
                continue
            if value is None or isinstance(value, (bool, int, float, str)):
                result["brush_parameters"].append({"panel": panel.metaObject().className(),
                                                    "name": w.objectName(), "class": cls, "value": value})
            if len(result["brush_parameters"]) >= 128:
                break
    return result


def material_observation():
    """Read public numeric controls and rendered color swatches, not opaque RGB types."""
    result = []
    for panel in ui._root().findChildren(QWidget):
        if panel.metaObject().className() not in {"Alg::MaterialParametersView", "Alg::MonoChannelParametersView"} or not panel.isVisible():
            continue
        for w in panel.findChildren(QWidget):
            if not w.isVisible():
                continue
            cls = w.metaObject().className()
            if cls == "Alg::ColorButton":
                zones = w.findChildren(QToolButton, "colorZone")
                if len(zones) == 1 and zones[0].width() > 2 and zones[0].height() > 2:
                    sample = zones[0].grab().toImage()
                    if not sample.isNull():
                        result.append({"label": w.property("label"), "class": cls,
                                       "displayed_swatch_center_rgba": list(sample.pixelColor(sample.width() // 2, sample.height() // 2).getRgb())})
            elif cls in {"Alg::Slider", "Alg::ColorSlider"}:
                try:
                    value = w.property("value")
                except RuntimeError:
                    continue
                if isinstance(value, (bool, int, float)):
                    result.append({"name": w.objectName(), "class": cls, "value": value})
    try:
        result.append({"name": "mask_grayscale", **paint_controls.mask_value()})
    except PainterError:
        pass
    return result


def _selected(identifier):
    expected = QUrl(identifier)
    matches = []
    for view in ui._root().findChildren(QAbstractItemView):
        if view.metaObject().className() != "Alg::ResourceListView" or not view.isVisible() or not view.isEnabled():
            continue
        model = view.model()
        if model is None or model.metaObject().className() != "Alg::NewResourceListModel":
            continue
        for index in view.selectionModel().selectedIndexes():
            mime = model.mimeData([index])
            if mime is None:
                continue
            if mime.urls() == [expected]:
                matches.append((view, index, mime))
            elif shiboken6.ownedByPython(mime):
                mime.deleteLater()
    if len(matches) != 1:
        for _, _, mime in matches:
            if shiboken6.ownedByPython(mime):
                mime.deleteLater()
        raise PainterError("resource_identity_unconfirmed", "The native Assets selection did not resolve uniquely to the requested MIME URL.")
    return matches[0]


def _activate(view, index):
    view.scrollTo(index)
    rect = view.visualRect(index)
    surface = view.viewport()
    if not rect.isValid() or not surface.rect().contains(rect.center()):
        raise PainterError("resource_item_unavailable", "The exact native resource item is not visible.")
    point = QPointF(rect.center())
    for kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                 QEvent.Type.MouseButtonDblClick, QEvent.Type.MouseButtonRelease):
        if not shiboken6.isValid(surface):
            break
        buttons = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else Qt.MouseButton.LeftButton
        event = QMouseEvent(kind, point, surface.mapToGlobal(point),
                            Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier)
        event.setTimestamp(int(time.monotonic() * 1000))
        QApplication.sendEvent(surface, event)


def _click(widget):
    point = QPointF(widget.rect().center())
    for kind, buttons in ((QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
                          (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
        event = QMouseEvent(kind, point, widget.mapToGlobal(point), Qt.MouseButton.LeftButton,
                            buttons, Qt.KeyboardModifier.NoModifier)
        event.setTimestamp(int(time.monotonic() * 1000))
        QApplication.sendEvent(widget, event)


def _picker():
    popup = QApplication.activePopupWidget()
    if not isinstance(popup, QMenu):
        raise PainterError("stencil_picker_unavailable", "The native stencil picker did not open its observed menu.")
    pickers = [w for w in popup.findChildren(QWidget) if w.metaObject().className() == "Alg::ResourcePickerWidget"]
    if len(pickers) != 1:
        raise PainterError("stencil_picker_unavailable", "The menu does not contain the observed native resource picker.")
    return popup, pickers[0]


def _picker_item(picker, identifier):
    expected, matches, profiles = QUrl(identifier), [], []
    for view in picker.findChildren(QAbstractItemView):
        if not view.isVisible() or not view.isEnabled() or view.model() is None:
            continue
        model = view.model()
        profiles.append({"class": view.metaObject().className(), "object_name": view.objectName(),
                         "model_class": model.metaObject().className()})
        for row in range(min(model.rowCount(), 4096)):
            index = model.index(row, 0)
            try:
                mime = model.mimeData([index])
            except (RuntimeError, TypeError):
                break
            if mime is None:
                continue
            try:
                if mime.urls() == [expected]:
                    matches.append((view, index))
            finally:
                if shiboken6.ownedByPython(mime):
                    mime.deleteLater()
    if len(matches) != 1:
        raise PainterError("stencil_resource_identity_unconfirmed", "The picker did not expose a unique MIME URL for the requested resource.", {"views": profiles, "matches": len(matches)})
    return matches[0]


def apply(ctx, args):
    paint_controls._version()
    if painter_ui.get_current_mode() != painter_ui.UIMode.Edition:
        raise PainterError("paint_mode_required", "Enter Edition mode before applying painting resources.")
    if QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PainterError("modal_dialog", "Resolve the host modal/popup before applying resources.")
    slot, clear = args["slot"], args["resource"] is None
    if clear and slot == "brush":
        raise ValueError("A brush preset cannot be cleared; select an explicit brush resource.")
    target = None if clear else assets._resource(ctx, args["resource"])
    name, identifier = (None, None) if clear else (target.gui_name(), target.identifier().url())
    if target is not None:
        usages = target.usages()
        required = {"brush": (resource.Usage.BRUSH,), "alpha": (resource.Usage.ALPHA,),
                    "material": (resource.Usage.BASE_MATERIAL,), "stencil": (resource.Usage.ALPHA, resource.Usage.TEXTURE)}[slot]
        if not any(usage in usages for usage in required):
            raise PainterError("resource_usage_mismatch", "The resource usage does not match the requested paint slot.")
    paint_target = paint_targets.selected()
    stack, mask = paint_target.stack, paint_target.part == "mask"
    if mask and slot == "material":
        raise PreconditionError("paint_material_mask_unavailable", "The mask editor has no multichannel material slot; use brush, alpha or stencil.")
    uid = paint_target.uid
    # Validate the target before changing Assets filtering or starting the job.
    if slot != "brush":
        _slot(slot)
    before = state()
    job = ctx.jobs.create("paint_resource")
    job.start()
    timer = QTimer()
    timer.setSingleShot(True)
    retained = {"phase": "clearing" if clear else "locating", "mime": None, "picker": None}

    def guard():
        if ctx.document_id != job.document or not project.is_open():
            raise PainterError("document_changed", "The document changed during resource application.")
        popup = QApplication.activePopupWidget()
        if painter_ui.get_current_mode() != painter_ui.UIMode.Edition or QApplication.activeModalWidget() or (popup is not None and popup is not retained["picker"]):
            raise PainterError("paint_mode_changed", "The native painting input context changed.")
        if not paint_target.matches():
            raise PainterError("selection_changed", "The target layer/" + ("Mask" if mask else "Content") + " selection changed.")

    def step():
        if job.state != "running":
            return
        try:
            if retained["phase"] == "picking" and retained["picker"] is None:
                retained["picker"], retained["picker_widget"] = _picker()
            guard()
            if retained["phase"] == "clearing":
                buttons = _slot(slot).findChildren(QToolButton, "clear")
                if len(buttons) != 1 or not buttons[0].isEnabled():
                    raise PainterError("paint_resource_clear_unavailable", "The native clear button is unavailable.")
                retained["phase"] = "observing"
                buttons[0].click()
                timer.start(250)
                return
            if retained["phase"] == "locating":
                view, index, mime = _selected(identifier)
                retained["mime"] = mime
                retained["phase"] = "observing"
                if slot != "stencil":
                    # Painter handles the native mouse event rather than the
                    # public QListView doubleClicked signal alone. Coordinates
                    # come from the exact MIME-correlated model index.
                    _activate(view, index)
                else:
                    widget = _slot(slot)
                    # Mouse press opens a native QMenu.exec() nested loop.
                    # Schedule observation first so the owned picker can be
                    # selected/closed while that native handler is running.
                    retained["phase"] = "picking"
                    timer.start(250)
                    _click(widget)
                    return
                timer.start(250)
                return
            if retained["phase"] == "picking":
                picker = retained["picker"]
                if picker is None or not shiboken6.isValid(picker):
                    raise PainterError("stencil_picker_unavailable", "The native stencil resource picker did not open.")
                view, index = _picker_item(retained["picker_widget"], identifier)
                retained["phase"] = "observing"
                _activate(view, index)
                if shiboken6.isValid(picker):
                    picker.close()
                timer.start(250)
                return
            after = state()
            if clear:
                confirmed = before[slot] != after[slot]
                evidence = "native_slot_state_changed_after_clear"
            elif slot == "brush":
                confirmed = before != after
                evidence = "native_brush_state_changed"
            else:
                confirmed = after[slot] == name
                evidence = "native_slot_display_matches_resolved_resource_name"
            if not confirmed:
                job.fail("paint_resource_unconfirmed", "Resource activation did not produce the required native state readback.",
                         {"resource_url": identifier, "slot": slot, "before": before, "after": after,
                          "changes_may_remain": True})
                return
            job.succeed({"resource_url": identifier, "resource_name": name, "slot": slot,
                         "node_uid": uid, "target": "mask" if mask else "content",
                         "evidence": evidence, "before": before, "after": after,
                         "cleared": clear, "applied_url_readback_available": False})
            ctx.registry.evidence.add("painter_paint_resource")
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                     {"resource_url": identifier, "slot": slot, "phase": retained["phase"],
                      "native_details": getattr(exc, "data", None),
                      "changes_may_remain": retained["phase"] == "observing"})

    def cleanup():
        mime = retained["mime"]
        if mime is not None and shiboken6.isValid(mime) and shiboken6.ownedByPython(mime):
            mime.deleteLater()
        picker = retained["picker"]
        if picker is None and retained["phase"] == "picking":
            try:
                picker, _ = _picker()
            except PainterError:
                pass
        if picker is not None and shiboken6.isValid(picker):
            picker.close()

    timer.timeout.connect(step)
    job.add_cleanup(timer.stop)
    job.add_cleanup(timer.deleteLater)
    job.add_cleanup(cleanup)
    job.set_cancel(lambda: job.finish("cancelled", {"slot": slot, "changes_may_remain": retained["phase"] == "observing"}))
    try:
        if target is not None:
            resource.show_resources_in_ui([target])
        timer.start(0 if clear else 250)
    except Exception as exc:
        job.fail(getattr(exc, "code", type(exc).__name__), str(exc))
    return job.accepted({"resource_url": identifier, "slot": slot})
