"""Named shipped light controls, written through Qt events and read back."""
import math
from substance_mcp_common.errors import PreconditionError
from .ui_export import ancestor, bases, items


LIGHT_NUMBERS = {"rotation": ("Rotation", -180, 180), "intensity": ("Intensity", -4, 4),
                 "reflection_opacity": ("Reflection opacity", 0, 1),
                 "reflection_roughness": ("Reflection roughness", 0, 1)}
LIGHT_TOGGLES = {"environment_visible": "Visibility", "shadows_enabled": "Shadows",
                 "groundplane_visible": "Groundplane", "reflections_enabled": "Reflections"}
CAMERA_VIEWS = ("(Viewport)", "Front", "Right", "Back", "Left", "Top", "Bottom")


class SettingsUIService:
    def __init__(self, adapter):
        self.a = adapter
        self.verified = set()

    @staticmethod
    def labelled(root, source, context="LightSettings"):
        from PySide6.QtCore import QCoreApplication
        labels = {source, QCoreApplication.translate(context, source)}
        return any(item.isVisible() and "QQuickText" in bases(item) and item.property("text") in labels
                   for item in items(root))

    def light_number(self, ctx, args):
        field = args["field"]
        if field not in LIGHT_NUMBERS:
            raise PreconditionError("light_field", "Choose a named installed light numeric field.")
        return self.number(ctx, args, LIGHT_NUMBERS[field], "LightSettings", "light")

    def camera_fov(self, ctx, args):
        return self.number(ctx, {**args, "field": "field_of_view"}, ("Field of view (deg°)", 3, 179), "ViewSettings", "camera")

    def number(self, ctx, args, definition, panel, feature):
        from PySide6.QtCore import QLocale
        field = args["field"]
        label, low, high = definition
        value = args["value"]
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            raise PreconditionError("viewport_setting_range", "The requested value is outside the shipped field's finite range.", {"minimum": low, "maximum": high})
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        wrapper = ancestor(control.native, "SpectrumSlider")
        if (control.role != "input" or wrapper is None or ancestor(control.native, panel) is None
                or not self.labelled(wrapper, label, panel)):
            raise PreconditionError("viewport_setting_editor_unconfirmed", "Observe the actual named numeric editor inside " + panel + "/SpectrumSlider.")
        sliders = [item for item in items(wrapper) if "QQuickSlider" in bases(item)]
        if len(sliders) != 1:
            raise PreconditionError("light_value_readback_unavailable", "Exactly one standard Qt slider must expose the value readback. No private contextSettings getter is used.")
        slider = sliders[0]
        if slider.property("from") != low or slider.property("to") != high:
            raise PreconditionError("light_range_changed", "The observed standard Qt slider range differs from the shipped binding.")
        text = format(value, ".10f").rstrip("0").rstrip(".")
        if text in ("-0", ""):
            text = "0"
        decimal = QLocale().decimalPoint()
        if decimal != ".":
            text = text.replace(".", decimal)

        def preflight():
            self.a.ui.named.selected(ctx, asset)
            from shiboken6 import isValid
            if (not isValid(slider) or not self.a.ui.controls.same_window(ancestor(control.native, "SpectrumSlider"), wrapper)
                or not self.labelled(wrapper, label, panel)
                    or slider.property("from") != low or slider.property("to") != high):
                raise PreconditionError("light_editor_changed", "The named light editor or its standard Qt value witness changed.")

        def verify():
            from shiboken6 import isValid
            preflight()
            if not isValid(slider):
                return {"verified": False, "slider_deleted": True}
            observed = slider.property("value")
            verified = type(observed) in (int, float) and math.isclose(observed, value, rel_tol=1e-8, abs_tol=1e-6)
            if verified:
                self.verified.add((feature, field))
            return {"verified": verified, "feature": feature, "field": field, "value": observed,
                    "state_source": "standard_Qt_slider_bound_by_shipped_" + panel,
                    "rendered_result_verified": False}

        values = {**args, "text": text, "commit": True}
        return self.a.ui.controls.perform(ctx, values, control, text, verify=verify, preflight=preflight,
            job_kind="sampler_ui_" + feature + "_number")

    def camera_select(self, ctx, args):
        from PySide6.QtCore import QCoreApplication
        field = args["field"]
        if field == "point_of_view":
            options, label = CAMERA_VIEWS, "Point of view"
            keys = ("viewport", "front", "right", "back", "left", "top", "bottom")
        elif field == "projection":
            options, label = ("Perspective", "Orthographic"), "Projection"
            keys = ("perspective", "orthographic")
        else:
            raise PreconditionError("camera_field", "Choose point_of_view or projection.")
        if args["value"] not in keys:
            raise PreconditionError("camera_option", "Choose an installed option for this camera field.", {"options": list(keys)})
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        picker = ancestor(control.native, "Picker")
        if (control.role != "combo_box" or picker is None or ancestor(control.native, "ViewSettings") is None
                or control.state["count"] != len(options) or not self.labelled(picker, label, "ViewSettings")):
            raise PreconditionError("camera_picker_unconfirmed", "Observe the named standard Qt camera Picker inside ViewSettings.")
        index = keys.index(args["value"])
        text = QCoreApplication.translate("ViewSettings", options[index])

        def preflight():
            self.a.ui.named.selected(ctx, asset)
            if not self.labelled(picker, label, "ViewSettings"):
                raise PreconditionError("camera_picker_changed", "The named camera picker label changed.")

        def verify():
            preflight()
            current = self.a.ui.controls.state(control.native, "combo_box")
            verified = current["current_index"] == index and current["text"] == text
            if verified:
                self.verified.add(("camera", field))
            return {"verified": verified, "feature": "camera", "field": field, "value": args["value"],
                    "current_index": current["current_index"], "current_text": current["text"],
                    "state_source": "standard_Qt_picker_bound_by_shipped_ViewSettings",
                    "rendered_result_verified": False}

        from .qt_selection import select_combo
        return select_combo(self.a.ui.controls, ctx, {**args, "index": index, "selected_text": text},
            verify=verify, preflight=preflight, job_kind="sampler_ui_camera_select")

    def light_toggle(self, ctx, args):
        field = args["field"]
        if field not in LIGHT_TOGGLES or type(args["enabled"]) is not bool:
            raise PreconditionError("light_field", "Choose a named installed light toggle and a boolean state.")
        asset = self.a.assets.resolve(ctx, args["asset"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        current = self.a.ui.controls.validate(control, action=True)
        if (control.role != "button" or not current.get("checkable")
                or ancestor(control.native, "LightSettings") is None
                or not self.labelled(control.native, LIGHT_TOGGLES[field])):
            raise PreconditionError("light_toggle_unconfirmed", "Observe the actual named standard Qt switch inside LightSettings.")

        def preflight():
            self.a.ui.named.selected(ctx, asset)

        def verify():
            from shiboken6 import isValid
            preflight()
            if not isValid(control.native):
                return {"verified": False, "control_deleted": True}
            checked = control.native.property("checked")
            if type(checked) is not bool:
                return {"verified": False, "field": field, "state_unavailable": True}
            verified = checked == args["enabled"]
            if verified:
                self.verified.add(("light", field))
            return {"verified": verified, "feature": "light", "field": field, "enabled": checked,
                    "state_source": "standard_Qt_switch_bound_by_shipped_LightSettings",
                    "rendered_result_verified": False}

        preflight()
        if current["checked"] == args["enabled"]:
            observed = verify()
            if observed.get("verified") is not True:
                raise PreconditionError("light_toggle_state_changed",
                    "The light switch changed while confirming the requested state. No input was sent; observe it again.", observed)
            return {**observed, "already_in_requested_state": True, "feature_result_verified": True}
        return self.a.ui.controls.perform(ctx, args, control, None, verify=verify, preflight=preflight,
            job_kind="sampler_ui_light_toggle")
