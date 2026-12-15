"""Observed Designer viewer Qt controls, with explicit native texture pairing.

No QObject method/property names or executable callbacks come from requests.
Only controls/actions actually belonging to an initialized viewer are exposed.
"""
import dataclasses
import hashlib
import json
from pathlib import Path

from substance_mcp_common.errors import HostError, PreconditionError
from substance_mcp_common.output_spec import inspect_image_header
from .base import handle, NATIVE_ERRORS
from .output import _probe_file, _classify_post_error, _sha256_path


@dataclasses.dataclass
class PreviewReceipt:
    """Explicit separation of live_graph vs exported_material preview provenance (D06)."""
    preview_source: str  # "live_graph" | "exported_material"
    appearance_state: str  # "evaluated" | "not_evaluated" | "preview_source_mismatch"
    appearance_reasons: list[str]
    screenshot_integrity_verified: bool
    exported_material_verified: bool
    target_graph: dict
    source_graph_digest: str | None
    exported_material_digest: str | None
    viewer_binding: dict
    channel_mapping: dict | str
    uv_tangent_normal_convention: dict
    viewport_profile: dict

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def build_preview_receipt(
    *,
    preview_source: str = "live_graph",
    target_graph: dict | None = None,
    target_graph_url: str | None = None,
    source_graph_digest: str | None = None,
    observed_viewer_graph_url: str | None = None,
    viewer_binding: dict | None = None,
    export_receipt: dict | None = None,
    viewer_state: dict | None = None,
    captured: dict | None = None,
    native_output: dict | None = None,
) -> PreviewReceipt:
    """Evaluate viewer preview provenance and binding honesty (D06).

    Explicitly separates:
    - screenshot integrity (file readable/valid PNG) from appearance evaluation;
    - `live_graph` preview from `exported_material` preview;
    - catches negative cases where graph A is displayed in viewer while graph B is saved,
      or exported files were replaced / swizzled / stale after export.
    """
    if preview_source not in ("live_graph", "exported_material"):
        raise PreconditionError("invalid_preview_source", "preview_source must be 'live_graph' or 'exported_material'.")

    reasons = []
    mismatches = []
    binding = dict(viewer_binding or {})
    binding_observable = bool(binding.get("binding_observable", False))
    binding_verified = bool(binding.get("binding_verified", False))
    bound_graph_url = binding.get("graph_url") or observed_viewer_graph_url

    # Negative check: viewer explicitly displays a different graph than the target graph!
    if bound_graph_url and target_graph_url and bound_graph_url != target_graph_url:
        mismatches.append(f"viewer_displays_different_graph:observed={bound_graph_url},target={target_graph_url}")

    exported_digest = None
    channel_mapping = binding.get("channel_mapping", "unknown")
    uv_convention = {
        "uv_set": binding.get("uv_set", "unknown"),
        "tangent_basis": binding.get("tangent_basis", "unknown"),
        "normal_convention": binding.get("normal_convention", "unknown"),
        "color_interpretation": binding.get("color_interpretation", "unknown"),
    }

    exported_material_verified = False
    if preview_source == "exported_material":
        if not isinstance(export_receipt, dict) or not export_receipt:
            reasons.append("export_receipt_missing")
        else:
            exported_digest = export_receipt.get("digest") or export_receipt.get("sha256")
            # Re-verify exported file(s) on disk haven't been replaced after export!
            receipt_files = export_receipt.get("files") or (
                [{"path": export_receipt["path"], "sha256": exported_digest}]
                if export_receipt.get("path") and exported_digest
                else []
            )
            for item in receipt_files:
                fpath = item.get("path")
                expected_sha = item.get("sha256")
                if fpath and expected_sha:
                    p = Path(fpath)
                    actual_sha = _sha256_path(p)
                    if actual_sha is None:
                        mismatches.append(f"exported_file_missing:{fpath}")
                    elif actual_sha != expected_sha:
                        mismatches.append(f"exported_file_replaced_after_export:{fpath}")
            if not binding_observable:
                reasons.append("viewer_bound_resource_unobservable")
            else:
                bound_digest = binding.get("bound_resource_digest")
                if exported_digest and bound_digest and bound_digest != exported_digest:
                    mismatches.append(f"stale_or_mismatched_texture_binding:bound={bound_digest},expected={exported_digest}")
                elif exported_digest and not bound_digest:
                    reasons.append("bound_resource_digest_unobservable")
                if export_receipt.get("channel_mapping") is not None and binding.get("channel_mapping") is not None:
                    if export_receipt["channel_mapping"] != binding["channel_mapping"]:
                        mismatches.append("channel_mapping_mismatch")
                if export_receipt.get("normal_convention") and binding.get("normal_convention"):
                    if export_receipt["normal_convention"] != binding["normal_convention"]:
                        mismatches.append("normal_convention_mismatch")
                if export_receipt.get("color_interpretation") and binding.get("color_interpretation"):
                    if export_receipt["color_interpretation"] != binding["color_interpretation"]:
                        mismatches.append("color_interpretation_mismatch")
    else:
        # live_graph preview NEVER promotes to exported_material verification.
        if not binding_observable or not binding_verified:
            reasons.append("viewer_material_binding_unobservable")

    if mismatches:
        appearance_state = "preview_source_mismatch"
        appearance_reasons = mismatches + reasons
    elif reasons:
        appearance_state = "not_evaluated"
        appearance_reasons = reasons
    else:
        appearance_state = "evaluated"
        appearance_reasons = []
        if preview_source == "exported_material":
            exported_material_verified = True

    screenshot_ok = False
    if isinstance(captured, dict):
        cap_path = captured.get("path")
        if cap_path and Path(cap_path).is_file():
            hdr = inspect_image_header(cap_path)
            screenshot_ok = bool(hdr.get("header_verified"))
        elif captured.get("width") and captured.get("height"):
            screenshot_ok = True

    vs = viewer_state or {}
    viewport_profile = {
        "viewer_kind": vs.get("kind", "unknown"),
        "viewer_title": vs.get("title", "unknown"),
        "render_size": [captured.get("width"), captured.get("height")] if isinstance(captured, dict) and captured.get("width") else vs.get("size", "unknown"),
        "control_state_sha256": vs.get("control_state_sha256", "unknown"),
        "camera": vs.get("camera_transform") or "unknown",
        "light": binding.get("light", "unknown"),
        "environment": binding.get("environment", "unknown"),
        "exposure": binding.get("exposure", "unknown"),
        "tone_mapping": binding.get("tone_mapping", "unknown"),
        "color_display": binding.get("color_display", "unknown"),
    }

    return PreviewReceipt(
        preview_source=preview_source,
        appearance_state=appearance_state,
        appearance_reasons=appearance_reasons,
        screenshot_integrity_verified=screenshot_ok,
        exported_material_verified=exported_material_verified,
        target_graph=dict(target_graph or {"url": target_graph_url}),
        source_graph_digest=source_graph_digest or (native_output.get("sha256") if isinstance(native_output, dict) else None),
        exported_material_digest=exported_digest,
        viewer_binding={
            "observed_graph_url": bound_graph_url,
            "bound_resource_url": binding.get("bound_resource_url"),
            "bound_resource_digest": binding.get("bound_resource_digest"),
            "binding_observable": binding_observable,
            "binding_verified": binding_verified and not mismatches,
        },
        channel_mapping=channel_mapping,
        uv_tangent_normal_convention=uv_convention,
        viewport_profile=viewport_profile,
    )


class Viewers:
    @staticmethod
    def widget_path(widget):
        parts = []
        while widget is not None:
            parts.append({"name": widget.objectName(), "class": widget.metaObject().className()})
            widget = widget.parent()
        return list(reversed(parts))

    def viewer_widgets(self):
        import shiboken6
        from PySide6.QtWidgets import QLabel
        # The title labels are read from the running UI. Panel IDs such as
        # areaD_0 are layout allocations, not a stable viewer type API.
        labels = {"3D View": "3d", "3D VIEW": "3d", "3D 보기": "3d",
                  "2D View": "2d", "2D VIEW": "2d", "2D 보기": "2d"}
        result, candidates = [], []
        window = self.qt_window()
        for label in window.findChildren(QLabel):
            if not shiboken6.isValid(label):
                continue
            # Native titles include the active mesh/renderer or node prefix,
            # e.g. "Rounded Cube - Rasterizer - 3D View" / "Output - 2D 보기".
            kind = next((kind for title, kind in labels.items()
                         if label.text() == title or label.text().endswith(" - " + title)), None)
            toolbar = label.parentWidget()
            if label.objectName() == "title-label":
                candidates.append({"title": label.text(), "kind": kind,
                                   "toolbar_valid": toolbar is not None and shiboken6.isValid(toolbar),
                                   "toolbar_name": toolbar.objectName() if toolbar is not None and shiboken6.isValid(toolbar) else None,
                                   "panel_available": toolbar is not None and shiboken6.isValid(toolbar) and toolbar.parentWidget() is not None})
            if kind and label.objectName() == "title-label" and toolbar is not None and shiboken6.isValid(toolbar) and toolbar.objectName() == "main-toolbar":
                panel = toolbar.parentWidget()
                if panel is not None and shiboken6.isValid(panel):
                    result.append((panel, kind, label.text()))
        self._viewer_discovery = candidates
        return result

    def viewer_widget(self, ref):
        widget = self.resolve(ref, "qt_viewer")
        if not any(panel is widget for panel, _, _ in self.viewer_widgets()):
            raise PreconditionError("viewer_closed", "The referenced viewer no longer belongs to the current Designer layout.")
        return widget

    @staticmethod
    def within(widget, panel):
        while widget is not None:
            if widget is panel:
                return True
            widget = widget.parent()
        return False

    def viewer_actions(self, panel):
        import shiboken6
        from PySide6.QtWidgets import QWidget, QMenu, QMenuBar, QToolButton
        result, seen = [], set()
        def visit(action, path):
            if not shiboken6.isValid(action) or id(action) in seen:
                return
            seen.add(id(action))
            menu = action.menu()
            if menu is not None:
                for child in menu.actions():
                    visit(child, path + [action.text()])
            elif not action.isSeparator() and action.text():
                result.append((action, path))
        for widget in [panel] + panel.findChildren(QWidget):
            if not shiboken6.isValid(widget):
                continue
            if isinstance(widget, (QMenu, QMenuBar)):
                path = [widget.title()] if isinstance(widget, QMenu) else []
                for action in widget.actions():
                    visit(action, path)
            else:
                for action in widget.actions():
                    visit(action, [])
                if isinstance(widget, QToolButton):
                    if widget.defaultAction() is not None:
                        visit(widget.defaultAction(), [])
                    if widget.menu() is not None:
                        for action in widget.menu().actions():
                            visit(action, [widget.text() or widget.objectName()])
        # Lazy menus retire old QActions with deleteLater. Those objects can
        # still be QObject descendants while no longer belonging to any live
        # menu/control; do not report their stale checked states as selection.
        return result

    def viewer_controls(self, panel):
        import shiboken6
        from PySide6.QtWidgets import QWidget, QComboBox, QSpinBox, QDoubleSpinBox, QCheckBox, QRadioButton
        result = []
        for widget in panel.findChildren(QWidget):
            if not shiboken6.isValid(widget):
                continue
            item = {"object_name": widget.objectName(), "path": self.widget_path(widget),
                    "label": widget.accessibleName(), "tooltip": widget.toolTip(),
                    "enabled": widget.isEnabled(), "visible": widget.isVisible()}
            if isinstance(widget, QComboBox):
                item.update(kind="choice", index=widget.currentIndex(), text=widget.currentText(),
                            choices=[{"index": i, "text": widget.itemText(i)} for i in range(widget.count())])
            elif isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                item.update(kind="integer" if isinstance(widget, QSpinBox) else "number", value=widget.value(),
                            minimum=widget.minimum(), maximum=widget.maximum(), step=widget.singleStep())
            elif isinstance(widget, (QCheckBox, QRadioButton)):
                item.update(kind="toggle", value=widget.isChecked(), text=widget.text())
            else:
                continue
            item["ref"] = self.ref(widget, "qt_viewer_control")
            result.append(item)
        return result

    def viewer_buttons(self, panel):
        import shiboken6
        from PySide6.QtWidgets import QAbstractButton, QCheckBox, QRadioButton
        return [{"ref": self.ref(w, "qt_viewer_button"), "text": w.text(), "tooltip": w.toolTip(),
                 "object_name": w.objectName(), "visible": w.isVisible(), "enabled": w.isEnabled(),
                 "checkable": w.isCheckable(), "checked": w.isChecked(), "path": self.widget_path(w)}
                for w in panel.findChildren(QAbstractButton)
                if shiboken6.isValid(w) and w.isVisible() and not isinstance(w, (QCheckBox, QRadioButton))]

    def viewer_state(self, panel):
        import shiboken6
        from PySide6.QtCore import QPoint
        from PySide6.QtWidgets import QMenu
        kind, title = next((kind, title) for widget, kind, title in self.viewer_widgets() if widget is panel)
        actions = [{"ref": self.ref(action, "qt_action"), "path": path, "text": action.text(),
                    "object_name": action.objectName(), "enabled": action.isEnabled(), "visible": action.isVisible(),
                    "checkable": action.isCheckable(), "checked": action.isChecked(), "opens_menu": action.menu() is not None}
                   for action, path in self.viewer_actions(panel)]
        controls = self.viewer_controls(panel)
        buttons = self.viewer_buttons(panel)
        menus = [{"ref": self.ref(menu, "qt_viewer_menu"), "object_name": menu.objectName(),
                  "title": menu.title(), "items": len(menu.actions())}
                 for menu in panel.findChildren(QMenu) if shiboken6.isValid(menu) and menu.title()]
        observed = {"controls": [{k: v for k, v in c.items() if k not in ("ref", "tooltip")} for c in controls],
                    "checked_actions": [{"path": a["path"], "text": a["text"], "checked": a["checked"]} for a in actions if a["checkable"]],
                    "buttons": [{k: v for k, v in b.items() if k != "ref"} for b in buttons]}
        signature = hashlib.sha256(json.dumps(observed, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        origin = panel.mapToGlobal(QPoint(0, 0))
        return {"ref": self.ref(panel, "qt_viewer"), "kind": kind, "title": title, "widget": panel.objectName(),
                "visible": panel.isVisible(), "size": [panel.width(), panel.height()], "actions": actions, "controls": controls, "menus": menus, "buttons": buttons,
                "screen_rect": [origin.x(), origin.y(), panel.width(), panel.height()], "device_pixel_ratio": panel.devicePixelRatioF(),
                "control_state_sha256": signature, "camera_transform": None,
                "camera_transform_state": "not_exposed_by_public_SDK; only enumerated_Qt_controls_observed",
                "native_visual_state_verified": False}

    def op_viewers(self, args):
        return {"viewers": [self.viewer_state(panel) for panel, _, _ in self.viewer_widgets()],
                "host_version": self.app.getVersion(), "profile": "observed_prefixed_English_Korean_viewer_titles_v2_and_actual_Qt_controls",
                "discovery": self._viewer_discovery,
                "support": "actions_and_controls_are_discovered_per_initialized_viewer; no_camera_environment_or_mesh_setters_in_SDUIMgr"}

    def op_viewer_state(self, args):
        return self.viewer_state(self.viewer_widget(args["viewer"]))

    def viewer_scene_trees(self, panel):
        import shiboken6
        from PySide6.QtWidgets import QTreeView
        return [w for w in panel.findChildren(QTreeView)
                if shiboken6.isValid(w) and w.isVisible() and w.model() is not None]

    def viewer_scene_tree_state(self, tree):
        from PySide6.QtCore import QModelIndex, Qt
        model, rows = tree.model(), []
        truncated = False
        def visit(parent, path):
            nonlocal truncated
            for row in range(model.rowCount(parent)):
                if len(rows) >= 500 or len(path) >= 32:
                    truncated = True
                    return
                index = model.index(row, 0, parent)
                flags = model.flags(index)
                rows.append({"path": path + [row], "text": str(model.data(index, Qt.ItemDataRole.DisplayRole) or ""),
                             "enabled": bool(flags & Qt.ItemFlag.ItemIsEnabled),
                             "selectable": bool(flags & Qt.ItemFlag.ItemIsSelectable),
                             "selected": tree.selectionModel().isSelected(index),
                             "expanded": tree.isExpanded(index)})
                if model.hasChildren(index):
                    visit(index, path + [row])
        visit(QModelIndex(), [])
        state = {"rows": rows, "truncated": truncated, "visible": tree.isVisible(), "enabled": tree.isEnabled(),
                 "class": tree.metaObject().className(), "object_name": tree.objectName()}
        digest = hashlib.sha256(json.dumps(state, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        return {**state, "tree": self.ref(tree, "qt_viewer_tree"), "state_sha256": digest,
                "scope": "actual_viewer_QTreeView_model_column_zero; no_scene_object_API_inferred"}

    def op_viewer_scene_tree(self, args):
        panel = self.viewer_widget(args["viewer"])
        return {"trees": [self.viewer_scene_tree_state(tree) for tree in self.viewer_scene_trees(panel)]}

    def op_viewer_scene_select(self, args):
        from PySide6.QtCore import QModelIndex, QItemSelectionModel
        from PySide6.QtWidgets import QApplication
        panel = self.viewer_widget(args["viewer"])
        tree = self.resolve(args["tree"], "qt_viewer_tree")
        if not any(tree is w for w in self.viewer_scene_trees(panel)) or not tree.isEnabled():
            raise PreconditionError("viewer_tree_unavailable", "Choose an observed visible enabled tree inside this viewer.")
        if QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None:
            raise PreconditionError("modal_blocked", "Finish the existing native dialog/menu before selecting a scene item.")
        state = self.viewer_scene_tree_state(tree)
        if state["state_sha256"] != args["expected_state"]:
            raise PreconditionError("viewer_tree_changed", "Read the native scene tree again before selecting its item.")
        if not args["path"]:
            tree.selectionModel().clear()
            return {"selected": False, "selection_cleared": True,
                    "tree_state": self.viewer_scene_tree_state(tree), "properties_subject_verified": False}
        item = next((row for row in state["rows"] if row["path"] == args["path"]), None)
        if item is None or not item["selectable"] or not item["enabled"]:
            raise PreconditionError("viewer_tree_item", "Choose an exact selectable enabled path from the observed tree.")
        index = QModelIndex()
        for row in item["path"]:
            index = tree.model().index(row, 0, index)
        tree.selectionModel().setCurrentIndex(index, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)
        return {"selected": tree.selectionModel().isSelected(index), "item": {**item, "selected": tree.selectionModel().isSelected(index)},
                "tree_state": self.viewer_scene_tree_state(tree), "properties_subject_verified": False}

    def op_viewer_menu_populate(self, args):
        import shiboken6
        from PySide6.QtWidgets import QMenu, QWidgetAction
        from .qt_lifetime import retain_window
        panel = self.viewer_widget(args["viewer"])
        menu = self.resolve(args["menu"], "qt_viewer_menu")
        if not isinstance(menu, QMenu) or not self.within(menu, panel):
            raise PreconditionError("wrong_viewer_menu", "Menu must belong to the explicitly referenced viewer.")
        retain_window(menu)
        # Designer lazily builds these menus in its native aboutToShow slot.
        # Dispatch that fixed signal without a popup or foreground activation.
        menu.aboutToShow.emit()
        entries = []
        actions = menu.actions()
        for action in actions[:128]:
            if not shiboken6.isValid(action):
                continue
            widget = action.defaultWidget() if isinstance(action, QWidgetAction) else None
            entries.append({"text": action.text(), "separator": action.isSeparator(),
                "enabled": action.isEnabled(), "visible": action.isVisible(),
                "action_class": action.metaObject().className(),
                "widget": {"class": widget.metaObject().className(), "object_name": widget.objectName()}
                          if widget is not None and shiboken6.isValid(widget) else None,
                "submenu_title": action.menu().title() if action.menu() is not None else None})
        # Empty-label widget actions and separators are not executable leaf
        # actions. Preserve their observed structure without inventing commands.
        populated = {"title": menu.title(), "object_name": menu.objectName(),
                     "entries": entries, "truncated": len(actions) > 128}
        return {**self.viewer_state(panel), "populated_menu": populated}

    def op_viewer_control_set(self, args):
        return self.set_viewer_control(self.viewer_widget(args["viewer"]), args)

    def op_viewer_button(self, args):
        panel = self.viewer_widget(args["viewer"])
        button = self.resolve(args["button"], "qt_viewer_button")
        def guard():
            if self.viewer_state(panel)["control_state_sha256"] != args["expected_state"]:
                raise PreconditionError("viewer_state_changed", "Read the viewer's actual controls again before clicking its button.")
        guard()
        return self.queue_panel_button(panel, button, "qt_viewer_button", "designer_viewer_button", guard, self.viewer_state)

    def set_viewer_control(self, panel, args):
        from PySide6.QtWidgets import QComboBox, QSpinBox, QDoubleSpinBox, QCheckBox, QRadioButton
        from PySide6.QtCore import QMetaObject, Qt, Q_ARG
        control = self.resolve(args["control"], "qt_viewer_control")
        if not self.within(control, panel) or not control.isVisible() or not control.isEnabled():
            raise PreconditionError("viewer_control_unavailable", "Control must be visible/enabled in the explicitly referenced viewer.")
        value = args["value"]
        commit_profile = "native_Qt_control_signals"
        if isinstance(control, QComboBox):
            if type(value) is not int or not 0 <= value < control.count():
                raise PreconditionError("viewer_choice", "Use an exact index from this control's observed choices.")
            control.setCurrentIndex(value)
            control.activated.emit(value)
        elif isinstance(control, (QSpinBox, QDoubleSpinBox)):
            import math
            if (type(value) not in (int, float) or not math.isfinite(value)
                    or isinstance(control, QSpinBox) and type(value) is not int
                    or not control.minimum() <= value <= control.maximum()):
                raise PreconditionError("viewer_number", "Use a value within this control's observed native range and type.")
            parent = control.parentWidget()
            designer_slider = (control.metaObject().className() == "Alg::Gui::SpinBoxEdit" and parent is not None
                               and parent.metaObject().className() == "Alg::Gui::SliderEdit")
            if designer_slider:
                # Installed Designer's SpinBoxEdit adds valueChanged() over
                # QDoubleSpinBox.valueChanged(double). setValue only emits the
                # inherited signal; its Properties editor listens to the
                # zero-argument signal and SliderEdit.editingFinished(double).
                if (control.metaObject().indexOfSignal("valueChanged()") < 0
                        or parent.metaObject().indexOfSignal("editingFinished(double)") < 0):
                    raise PreconditionError("viewer_numeric_profile", "Native Designer slider edit signal schema changed.")
            control.setValue(value)
            control.interpretText()
            if designer_slider:
                changed = QMetaObject.invokeMethod(control, "valueChanged", Qt.ConnectionType.DirectConnection)
                finished = QMetaObject.invokeMethod(parent, "editingFinished", Qt.ConnectionType.DirectConnection, Q_ARG("double", float(value)))
                if not changed or not finished:
                    raise HostError("viewer_numeric_commit", "Native Designer slider edit commit signal was not dispatched.")
                commit_profile = "Designer_SpinBoxEdit_valueChanged_and_SliderEdit_editingFinished"
            else:
                control.editingFinished.emit()
        elif isinstance(control, (QCheckBox, QRadioButton)):
            if type(value) is not bool:
                raise PreconditionError("viewer_boolean", "Toggle requires a JSON boolean.")
            if control.isChecked() != value:
                control.click()
        else:
            raise PreconditionError("viewer_control_kind", "Only discovered choice/numeric/toggle controls can be set.")
        readback = next(c for c in self.viewer_controls(panel) if c["ref"]["handle"] == args["control"]["handle"])
        return {"control": readback,
                "commit_profile": commit_profile,
                "verification_scope": "actual_Qt_control_value_readback", "native_visual_state_verified": False}

    def op_viewer_action(self, args):
        panel = self.viewer_widget(args["viewer"])
        action = self.resolve(args["action"], "qt_action")
        if not any(a is action for a, _ in self.viewer_actions(panel)):
            raise PreconditionError("wrong_viewer_action", "Action was not discovered in this explicit viewer.")
        if not action.isEnabled() or not action.isVisible() or action.menu() is not None:
            raise PreconditionError("viewer_action_unavailable", "Choose an enabled leaf action from the viewer's actual menu.")
        # Return accepted before an action can enter a modal Qt event loop.
        # Busy-safe dialog tools can finish that specific modal workflow.
        state = {"cancelled": False}
        def work(job):
            owner = (panel, job, state)
            self._viewer_dialog_owner = owner
            job.update(data={"viewer": self.ref(panel, "qt_viewer"), "action": action.text(), "dialog_may_be_open": True})
            try:
                action.trigger()
                result = {"text": action.text(), "dispatched": True, "checkable": action.isCheckable(),
                          "checked": action.isChecked(), "state": self.viewer_state(panel),
                          "verification_scope": "Qt_action_checked_state" if action.isCheckable() else "dispatch_only",
                          "native_visual_state_verified": False}
                if state["cancelled"]:
                    job.finish("cancelled", result)
                return result
            finally:
                if getattr(self, "_viewer_dialog_owner", None) is owner:
                    self._viewer_dialog_owner = None
        result = self.queue_job("designer_viewer_action", work)
        job = self.ctx.jobs.get(result["job_id"])
        def cancel():
            if job.state == "queued":
                state["cancelled"] = True
                job.finish("cancelled", {"cancelled_before_dispatch": True})
                return True
            dialog = self.owned_viewer_dialog(panel)
            if dialog is None:
                return False
            state["cancelled"] = True
            dialog.reject()
            return True
        job.set_cancel(cancel)
        result["data"] = {"cancellable": True, "cancellation_scope": "queued action or owned Qt dialog; dispatched native changes are retained",
                          "next": "Read viewer_dialog_state while the action waits for a dialog; submit its explicit file or cancel the job."}
        return result

    def owned_viewer_dialog(self, panel):
        from PySide6.QtWidgets import QApplication, QDialog
        owner = getattr(self, "_viewer_dialog_owner", None)
        if owner is None or owner[0] is not panel or owner[1].state not in ("running", "cancelling"):
            return None
        dialog = QApplication.activeModalWidget()
        return dialog if isinstance(dialog, QDialog) else None

    def op_viewer_dialog_state(self, args):
        return self.panel_dialog_state(self.viewer_widget(args["viewer"]))

    def panel_dialog_state(self, panel):
        from PySide6.QtWidgets import QFileDialog
        dialog = self.owned_viewer_dialog(panel)
        if dialog is None:
            return {"dialog": None, "state": "no_observable_Qt_dialog_for_this_viewer_action",
                    "native_OS_dialog": "requires_a_separate_UI_slot_if_not_exposed_by_Qt"}
        result = {"dialog": self.ref(dialog, "qt_viewer_dialog"), "title": dialog.windowTitle(),
                  "class": dialog.metaObject().className(), "visible": dialog.isVisible(),
                  "job_id": self._viewer_dialog_owner[1].id}
        if isinstance(dialog, QFileDialog):
            result.update(kind="file", selected_files=dialog.selectedFiles(), filters=dialog.nameFilters(),
                          accept_mode="open" if dialog.acceptMode() == QFileDialog.AcceptMode.AcceptOpen else "save",
                          file_mode=dialog.fileMode().name)
        else:
            result.update(kind="settings", controls=self.viewer_controls(dialog))
        return result

    def op_viewer_dialog_submit(self, args):
        return self.panel_dialog_submit(self.viewer_widget(args["viewer"]), args)

    def panel_dialog_submit(self, panel, args):
        from pathlib import Path
        import shiboken6
        from PySide6.QtWidgets import QFileDialog, QDialog
        dialog = self.resolve(args["dialog"], "qt_viewer_dialog")
        if dialog is not self.owned_viewer_dialog(panel) or not dialog.isVisible():
            raise PreconditionError("viewer_dialog_changed", "Dialog no longer belongs to the active viewer action.")
        if "path" in args:
            if not isinstance(dialog, QFileDialog) or dialog.acceptMode() != QFileDialog.AcceptMode.AcceptOpen:
                raise PreconditionError("viewer_file_dialog_required", "Path submission requires the active viewer's open-file dialog.")
            path = self.file_path(args["path"], exists=True)
            dialog.selectFile(path)
            selected = list(dialog.selectedFiles())
            if len(selected) != 1 or Path(selected[0]).resolve() != Path(path).resolve():
                raise HostError("viewer_file_not_selected", "Native dialog did not retain the exact selected file.", {"selected_files": selected})
        elif isinstance(dialog, QFileDialog):
            raise PreconditionError("viewer_file_required", "Explicitly supply the viewer asset file path.")
        else:
            selected = None
        dialog.accept()
        result = int(dialog.result()) if shiboken6.isValid(dialog) else None
        return {"submitted": True, "selected_files": selected, "dialog_result": result,
                "accepted": result == QDialog.DialogCode.Accepted if result is not None else None,
                "viewer_asset_readback_required": True}

    def op_viewer_dialog_control_set(self, args):
        panel = self.viewer_widget(args["viewer"])
        dialog = self.resolve(args["dialog"], "qt_viewer_dialog")
        if dialog is not self.owned_viewer_dialog(panel):
            raise PreconditionError("viewer_dialog_changed", "Dialog no longer belongs to this viewer action.")
        return self.set_viewer_control(dialog, args)

    def op_viewer_snapshot(self, args):
        from substance_mcp_common.windows_capture import capture
        panel = self.viewer_widget(args["viewer"])
        if not panel.isVisible():
            raise PreconditionError("viewer_hidden", "The referenced viewer is not visible.")
        node = self.node(args["node"])
        graph = self.node_graphs[handle(node)]
        texture = self.output_texture(node, args["output"])
        path = self.file_path(args["path"], suffix=".png", overwrite=args.get("overwrite", False))
        output = self.file_path(args["output_path"], suffix=".png", overwrite=args.get("overwrite", False))
        if path.casefold() == output.casefold():
            raise PreconditionError("snapshot_paths", "Viewer and native output require distinct files.")
        preview_source = args.get("preview_source", "live_graph")
        if preview_source not in ("live_graph", "exported_material"):
            raise PreconditionError("invalid_preview_source", "preview_source must be 'live_graph' or 'exported_material'.")
        before = self.viewer_state(panel)
        if args.get("expected_control_state", before["control_state_sha256"]) != before["control_state_sha256"]:
            raise PreconditionError("viewer_state_changed", "Observed viewer controls changed before capture.")

        # DS-02: Track both viewer capture and native output through pending -> written -> verified.
        viewer_prior = _probe_file(Path(path))
        output_prior = _probe_file(Path(output))
        viewer_rec = {"role": "viewer_capture", "path": path, "stage": "pending", "prior_exists": viewer_prior["exists"], "prior_sha256": viewer_prior["sha256"]}
        output_rec = {"role": "native_output", "path": output, "stage": "not_attempted", "prior_exists": output_prior["exists"], "prior_sha256": output_prior["sha256"]}

        try:
            captured = capture(
                self.qt_window().window(),
                panel,
                {"path": path, "overwrite": args.get("overwrite", False), "viewport": before["kind"] + "_viewer"},
            )
            viewer_after = _probe_file(Path(path))
            hdr = inspect_image_header(path) if viewer_after["is_file"] else {"header_verified": False}
            viewer_rec.update(
                stage="verified" if hdr.get("header_verified") else "written",
                bytes=viewer_after["bytes"],
                sha256=viewer_after["sha256"],
            )
        except NATIVE_ERRORS as exc:
            viewer_after = _probe_file(Path(path))
            outcome = _classify_post_error(viewer_prior, viewer_after)
            viewer_rec.update(
                stage="unknown" if outcome != "unchanged" else "failed_unchanged",
                file_outcome=outcome,
                bytes=viewer_after["bytes"],
                sha256=viewer_after["sha256"],
            )
            raise HostError(
                getattr(exc, "code", "viewer_capture_failed"),
                str(exc),
                {
                    "changes_applied": outcome != "unchanged",
                    "files": [viewer_rec] if outcome != "unchanged" else [],
                    "file_states": [viewer_rec, output_rec],
                },
            ) from exc

        try:
            native = self.save_texture(texture, output, state_sink=output_rec)
        except NATIVE_ERRORS as exc:
            return {
                "status": "partial_failure",
                "changes_applied": True,
                "error": {"code": getattr(exc, "code", "native_output_save_failed"), "message": str(exc)},
                "data": {
                    "viewer_capture_retained": captured,
                    "native_output_path": output,
                    "files": [viewer_rec] + ([output_rec] if output_rec.get("stage") in ("written", "verified", "written_unverified", "unknown") else []),
                    "file_states": [viewer_rec, output_rec],
                },
            }

        # DS-02: Decouple post-process metadata & preview receipt failures from already-saved files.
        try:
            after = self.viewer_state(panel)
            source_node = self.node_info(node, graph)
            graph_ctx = self.graph_context(graph)
            observed_graph_url = None
            try:
                ui_mgr = self.app.getUIMgr()
                cur_graph = ui_mgr.getCurrentGraph() if ui_mgr is not None else None
                if cur_graph is not None:
                    observed_graph_url = cur_graph.getUrl()
            except NATIVE_ERRORS:
                observed_graph_url = None
            target_graph_url = graph_ctx.get("root_graph") or (graph.getUrl() if hasattr(graph, "getUrl") else None)
            receipt = build_preview_receipt(
                preview_source=preview_source,
                target_graph=graph_ctx,
                target_graph_url=target_graph_url,
                observed_viewer_graph_url=observed_graph_url,
                viewer_binding=getattr(self, "_observed_viewer_binding", None),
                export_receipt=args.get("export_receipt"),
                viewer_state=after,
                captured=captured,
                native_output=native,
            )
            return {
                "viewer_path": path,
                "viewer_size": [captured["width"], captured["height"]],
                "viewer_capture": captured,
                "native_output": native,
                "file_states": [viewer_rec, output_rec],
                "source_node": source_node,
                "source_port": args["output"],
                "graph": graph_ctx,
                "control_state_sha256": after["control_state_sha256"],
                "observed_controls_unchanged": before["control_state_sha256"] == after["control_state_sha256"],
                "camera_environment_modified_by_adapter": False,
                "camera_transform_observable": False,
                "viewer_material_assignment_verified": receipt.viewer_binding["binding_verified"],
                "sdf_visual_result_verified": False,
                "preview_receipt": receipt.to_dict(),
            }
        except NATIVE_ERRORS as post_exc:
            return {
                "status": "partial_failure",
                "changes_applied": True,
                "error": {"code": getattr(post_exc, "code", "viewer_snapshot_postprocess_failed"), "message": str(post_exc)},
                "data": {
                    "viewer_capture_retained": captured,
                    "native_output_retained": native,
                    "files": [viewer_rec, output_rec],
                    "file_states": [viewer_rec, output_rec],
                },
            }
