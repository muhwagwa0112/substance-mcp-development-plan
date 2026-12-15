"""Typed controls in Designer's observed native Properties panel.

The panel can show graph, camera, environment or renderer settings. Its actual
title/labels/control state, rather than a guessed SDK camera object, identify
what will be edited. No OS activation, input injection or arbitrary QObject
methods are exposed.
"""
import hashlib
import json

from substance_mcp_common.errors import PreconditionError


class Inspectors:
    def property_panels(self):
        import shiboken6
        from PySide6.QtWidgets import QLabel
        result = []
        for label in self.qt_window().findChildren(QLabel):
            if not shiboken6.isValid(label) or label.objectName() != "title-label":
                continue
            title = label.text()
            if not any(title == suffix or title.endswith(" - " + suffix) for suffix in ("Properties", "PROPERTIES", "속성")):
                continue
            toolbar = label.parentWidget()
            if toolbar is not None and toolbar.objectName() == "main-toolbar" and toolbar.parentWidget() is not None:
                result.append((toolbar.parentWidget(), title))
        return result

    def property_panel(self, ref):
        panel = self.resolve(ref, "qt_property_panel")
        if not any(widget is panel for widget, _ in self.property_panels()):
            raise PreconditionError("property_panel_closed", "Referenced native Properties panel no longer exists.")
        return panel

    @staticmethod
    def row_context(widget, panel):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QLabel
        rows = []
        parent = widget.parentWidget()
        for _ in range(3):
            if parent is None or parent is panel:
                break
            labels = [label.text()[:256] for label in parent.findChildren(QLabel, options=Qt.FindChildOption.FindDirectChildrenOnly)
                      if label.isVisible() and label.text()]
            if labels:
                rows.append(labels[:12])
            parent = parent.parentWidget()
        return rows

    @staticmethod
    def property_identity(widget):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QLabel
        current = widget.parentWidget()
        while current is not None:
            if current.metaObject().className().endswith("::PropertyWidget"):
                label = next((w.text() for w in current.findChildren(QLabel, options=Qt.FindChildOption.FindDirectChildrenOnly)
                              if w.objectName() == "propertylabel"), None)
                return {"property_key": current.objectName(), "property_label": label}
            current = current.parentWidget()
        return {"property_key": None, "property_label": None}

    def property_panel_state(self, panel, include_hidden=False):
        import shiboken6
        from PySide6.QtWidgets import QWidget, QLabel, QLineEdit, QAbstractButton, QCheckBox, QRadioButton, QComboBox, QSpinBox, QDoubleSpinBox
        title = next(title for widget, title in self.property_panels() if widget is panel)
        labels = [{"text": w.text()[:1024], "path": self.widget_path(w)} for w in panel.findChildren(QLabel)
                  if shiboken6.isValid(w) and w.isVisible() and w.text()][:500]
        controls = self.viewer_controls(panel)
        native_controls = {self.ref(w, "qt_viewer_control")["handle"]: w for w in panel.findChildren(QWidget)
                           if shiboken6.isValid(w) and isinstance(w, (QCheckBox, QRadioButton, QComboBox, QSpinBox, QDoubleSpinBox))}
        for item in controls:
            control = native_controls[item["ref"]["handle"]]
            item["row_context"] = self.row_context(control, panel)
            item.update(self.property_identity(control))
        for control in panel.findChildren(QLineEdit):
            if (not shiboken6.isValid(control) or control.echoMode() != QLineEdit.EchoMode.Normal
                    or any(self.within(control, parent) for parent in native_controls.values())):
                continue
            controls.append({"ref": self.ref(control, "qt_property_control"), "kind": "text", "value": control.text(),
                             "read_only": control.isReadOnly(), "maximum_length": control.maxLength(),
                             "path": self.widget_path(control), "object_name": control.objectName(),
                             "visible": control.isVisible(), "enabled": control.isEnabled(),
                             "row_context": self.row_context(control, panel), **self.property_identity(control)})
        buttons = [{"ref": self.ref(w, "qt_property_button"), "text": w.text(), "tooltip": w.toolTip(),
                    "object_name": w.objectName(), "visible": w.isVisible(), "enabled": w.isEnabled(),
                    "path": self.widget_path(w), "row_context": self.row_context(w, panel),
                    "checkable": w.isCheckable(), "checked": w.isChecked(), **self.property_identity(w)}
                   for w in panel.findChildren(QAbstractButton)
                   if shiboken6.isValid(w) and not isinstance(w, (QCheckBox, QRadioButton))]
        observed = {"title": title, "labels": labels,
                    "controls": [{k: v for k, v in c.items() if k not in ("ref", "tooltip")} for c in controls if c["visible"]],
                    "buttons": [{k: v for k, v in b.items() if k != "ref"} for b in buttons if b["visible"]]}
        signature = hashlib.sha256(json.dumps(observed, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        return {"panel": self.ref(panel, "qt_property_panel"), "title": title, "visible": panel.isVisible(),
                "labels": labels, "controls": [c for c in controls if include_hidden or c["visible"]],
                "buttons": [b for b in buttons if include_hidden or b["visible"]], "state_sha256": signature,
                "digest_scope": "visible_controls_and_labels", "includes_hidden": include_hidden,
                "scope": "actual_native_Properties_panel; subject_is_observed_title_and_labels",
                "camera_transform_inferred": False, "native_3d_effect_verified": False}

    def checked_property_panel(self, args):
        panel = self.property_panel(args["panel"])
        if not panel.isVisible() or self.property_panel_state(panel)["state_sha256"] != args["expected_state"]:
            raise PreconditionError("property_panel_changed", "Read the exact Properties panel again before changing its controls.")
        return panel

    def op_property_panels(self, args):
        return {"panels": [self.property_panel_state(panel, args.get("include_hidden", False)) for panel, _ in self.property_panels()],
                "profile": "observed_English_Korean_native_Properties_title; open_the_desired_viewer_Edit_action_first"}

    def op_property_panel_state(self, args):
        return self.property_panel_state(self.property_panel(args["panel"]), args.get("include_hidden", False))

    def op_property_panel_assets(self, args):
        import shiboken6
        from PySide6.QtCore import QMetaMethod
        from PySide6.QtWidgets import QWidget, QLabel, QMenu
        panel = self.property_panel(args["panel"])
        assets = []
        for owner in panel.findChildren(QWidget):
            if (not shiboken6.isValid(owner) or not owner.isVisible()
                    or not owner.metaObject().className().endswith("::PropertyWidget")
                    or not owner.objectName().endswith("-environment_texture_name")):
                continue
            widgets = []
            for w in [owner] + owner.findChildren(QWidget):
                if not shiboken6.isValid(w):
                    continue
                meta = w.metaObject()
                widgets.append({"class": meta.className(), "object_name": w.objectName(),
                                "visible": w.isVisible(), "enabled": w.isEnabled(), "accepts_drops": w.acceptDrops(),
                                "tooltip": w.toolTip(), "accessible_name": w.accessibleName(),
                                "text": w.text() if isinstance(w, QLabel) else None,
                                "declared_properties": [meta.property(i).name() for i in range(meta.propertyOffset(), meta.propertyCount())],
                                "declared_signals": [bytes(meta.method(i).methodSignature()).decode("utf-8")
                                                     for i in range(meta.methodOffset(), meta.methodCount())
                                                     if meta.method(i).methodType() == QMetaMethod.MethodType.Signal]})
            menus = [{"title": menu.title(), "actions": [
                {"ref": self.ref(a, "qt_action"), "text": a.text(), "enabled": a.isEnabled(), "visible": a.isVisible(),
                 "checkable": a.isCheckable(), "checked": a.isChecked(), "submenu": a.menu() is not None}
                for a in menu.actions() if not a.isSeparator()]}
                for menu in owner.findChildren(QMenu)]
            assets.append({"property_key": owner.objectName(), "widgets": widgets, "menus": menus})
        return {"assets": assets, "scope": "observed_native_environment_asset_editor_Qt_metadata; no_arbitrary_getter_invocation"}

    def op_property_panel_control_info(self, args):
        from PySide6.QtCore import QMetaMethod
        panel = self.property_panel(args["panel"])
        control = self.resolve(args["control"])
        if args["control"]["kind"] not in ("qt_viewer_control", "qt_property_control", "qt_property_button") or not self.within(control, panel):
            raise PreconditionError("property_control_unavailable", "Reference must be an observed control inside this Properties panel.")
        schemas, current = [], control
        for _ in range(4):
            if current is None or current is panel:
                break
            meta = current.metaObject()
            signals = [bytes(meta.method(i).methodSignature()).decode("utf-8")
                       for i in range(meta.methodOffset(), meta.methodCount())
                       if meta.method(i).methodType() == QMetaMethod.MethodType.Signal]
            schemas.append({"class": meta.className(), "name": current.objectName(), "declared_signals": signals})
            current = current.parentWidget()
        return {**self.property_identity(control), "signal_schema": schemas,
                "scope": "read_only_Qt_metadata; no_requested_method_or_signal_is_executed"}

    def op_property_panel_control_set(self, args):
        from PySide6.QtWidgets import QLineEdit
        panel = self.checked_property_panel(args)
        if args["control"].get("kind") == "qt_viewer_control":
            result = self.set_viewer_control(panel, args)
        else:
            control = self.resolve(args["control"], "qt_property_control")
            if (not isinstance(control, QLineEdit) or not self.within(control, panel)
                    or not control.isVisible() or not control.isEnabled() or control.isReadOnly()
                    or control.echoMode() != QLineEdit.EchoMode.Normal):
                raise PreconditionError("property_control_unavailable", "Choose an observed visible writable text control.")
            text = args["value"]
            if not isinstance(text, str) or len(text) > control.maxLength():
                raise PreconditionError("property_text", "Text must fit the control's native maximum length.")
            control.setText(text)
            control.editingFinished.emit()
            result = {"value": control.text(), "verification_scope": "actual_Qt_control_readback"}
        return {**result, "panel_state": self.property_panel_state(panel), "native_3d_effect_verified": False}

    def op_property_panel_action(self, args):
        panel = self.checked_property_panel(args)
        button = self.resolve(args["button"], "qt_property_button")
        return self.queue_panel_button(panel, button, "qt_property_button", "designer_property_panel_action",
                                       lambda: self.checked_property_panel(args), self.property_panel_state)

    def queue_panel_button(self, panel, button, kind, job_kind, guard, describe):
        from PySide6.QtWidgets import QApplication, QAbstractButton, QToolButton
        if (not isinstance(button, QAbstractButton) or not self.within(button, panel)
                or not button.isVisible() or not button.isEnabled()):
            raise PreconditionError("property_button_unavailable", "Choose an observed visible enabled Properties button.")
        if QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None:
            raise PreconditionError("modal_blocked", "Finish the existing native dialog/menu first.")
        if isinstance(button, QToolButton) and button.menu() is not None:
            # This native popup dispatch was observed blocking transport job
            # polling until the menu closed. Avoid entering its nested loop.
            # Existing menu/action discovery provides the leaf-action route
            # without opening that blocking popup.
            raise PreconditionError("native_menu_button_requires_action", "Choose an observed leaf action from this button's native menu instead of clicking its popup button; no menu was opened.")
        state = {"cancelled": False}
        def work(job):
            guard()
            self.validate_reference(button, kind)
            if QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None:
                raise PreconditionError("modal_blocked", "A native dialog/menu opened before button dispatch.")
            if isinstance(button, QToolButton) and button.menu() is not None:
                raise PreconditionError("native_menu_button_requires_action", "The button acquired a native menu before dispatch; choose its observed leaf action instead.")
            owner = (panel, job, state)
            self._viewer_dialog_owner = owner
            try:
                button.click()
                if state["cancelled"]:
                    job.finish("cancelled", {"dialog_rejected": True, "native_changes_may_remain": True})
                return {"dispatched": True, "panel_state": describe(panel),
                        "verification_scope": "button_dispatch_and_actual_panel_readback", "native_3d_effect_verified": False}
            finally:
                if getattr(self, "_viewer_dialog_owner", None) is owner:
                    self._viewer_dialog_owner = None
        accepted = self.queue_job(job_kind, work)
        job = self.ctx.jobs.get(accepted["job_id"])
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
        return accepted

    def op_property_panel_dialog_state(self, args):
        return self.panel_dialog_state(self.property_panel(args["panel"]))

    def op_property_panel_dialog_submit(self, args):
        return self.panel_dialog_submit(self.property_panel(args["panel"]), args)

    def op_property_panel_dialog_control_set(self, args):
        panel = self.property_panel(args["panel"])
        dialog = self.resolve(args["dialog"], "qt_viewer_dialog")
        if dialog is not self.owned_viewer_dialog(panel):
            raise PreconditionError("property_dialog_changed", "Dialog no longer belongs to this Properties action.")
        return self.set_viewer_control(dialog, args)
