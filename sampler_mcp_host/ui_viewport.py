"""Named viewport controls grounded in observed Sampler 6.0 QML ancestry."""
from substance_mcp_common.errors import PreconditionError


SETTINGS = {"view": "viewSettingsButton", "mesh": "meshSettingsButton",
            "material": "materialSettingsButton", "displacement": "displacementSettingsButton",
            "light": "lightSettingsButton"}


def has_named_ancestor(item, name):
    from shiboken6 import isValid
    for _ in range(32):
        if item is None or not isValid(item):
            return False
        if item.objectName() == name:
            return True
        item = item.parentItem()
    return False


def has_ancestor(item, name):
    from shiboken6 import isValid
    current = item
    for _ in range(32):
        if current is None or not isValid(current):
            return False
        meta = current.metaObject()
        for _ in range(20):
            if meta is None:
                break
            if meta.className().split("_QMLTYPE_")[0] == name:
                return True
            meta = meta.superClass()
        current = current.parentItem()
    return False


class ViewportUIService:
    def __init__(self, adapter):
        self.a = adapter
        self.verified = set()

    def settings(self, ctx, args):
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        section = args["section"]
        name = SETTINGS.get(section)
        before = self.a.ui.controls.validate(control, action=True)
        if (name is None or control.role != "button" or before["object_name"] != name
                or not before.get("checkable") or not has_ancestor(control.native, "View3DSettingsToolBar")
                or not has_ancestor(control.native, "Viewport3D")):
            raise PreconditionError("viewport_settings_control_unconfirmed", "Observe the named checkable setting button inside the actual Viewport3D toolbar.")
        desired = args["opened"]
        if type(desired) is not bool:
            raise PreconditionError("viewport_settings_arguments", "opened must be boolean.")
        if before["checked"] == desired:
            return {"section": section, "opened": desired, "already_in_requested_state": True,
                    "settings_button_verified": True, "viewport_parameter_change": False}

        def verify():
            from shiboken6 import isValid
            if not isValid(control.native):
                return {"verified": False, "control_deleted": True}
            current = self.a.ui.controls.state(control.native, "button")
            verified = current["checked"] == desired and has_ancestor(control.native, "Viewport3D")
            if verified:
                self.verified.add(section)
            return {"verified": verified, "section": section, "opened": current["checked"],
                    "settings_button_verified": verified, "viewport_parameter_change": False,
                    "completion": "native_Qt_toolbar_checked_state"}

        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify,
            job_kind="sampler_ui_view_settings")

    def channel(self, ctx, args):
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        before = self.a.ui.controls.validate(control, action=True)
        if (control.role != "button" or not before.get("checkable") or not before["text"]
                or not has_ancestor(control.native, "OutputsViewer") or not has_ancestor(control.native, "Viewer2D")):
            raise PreconditionError("viewport_channel_control_unconfirmed", "Observe an actual checkable channel tab inside OutputsViewer/Viewer2D.")

        def preflight():
            self.a.ui.named.selected(ctx, asset)
            if not has_ancestor(control.native, "OutputsViewer") or not has_ancestor(control.native, "Viewer2D"):
                raise PreconditionError("viewport_changed", "The observed tab no longer belongs to the 2D output viewer.")

        def verify():
            from shiboken6 import isValid
            preflight()
            parent = control.native.parentItem()
            if parent is None or not isValid(parent):
                return {"verified": False, "tab_row_deleted": True}
            children, checked = parent.childItems(), []
            if len(children) > 128:
                return {"verified": False, "tab_row_budget_exceeded": True}
            for child in children:
                meta, button = child.metaObject(), False
                for _ in range(20):
                    if meta is None:
                        break
                    if meta.className() == "QQuickAbstractButton":
                        button = True
                        break
                    meta = meta.superClass()
                if button and child.isVisible() and child.property("checked") is True:
                    checked.append(child.property("text"))
            verified = checked == [before["text"]] and control.native.property("checked") is True
            if verified:
                self.verified.add("channel")
            return {"verified": verified, "display_channel_label": before["text"], "checked_tabs": checked,
                    "asset": self.a.assets.describe(ctx, asset), "active_material_channels_changed": False,
                    "native_usage_binding_verified": False,
                    "completion": "selected_asset_and_exclusive_2D_channel_tab_readback"}

        preflight()
        if before["checked"]:
            result = verify()
            if result["verified"]:
                return {**result, "already_in_requested_state": True, "feature_result_verified": True}
            raise PreconditionError("viewport_channel_selection_ambiguous", "The channel tab row does not have one exclusive selected tab.")
        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify,
            preflight=preflight, job_kind="sampler_ui_view_channel")
