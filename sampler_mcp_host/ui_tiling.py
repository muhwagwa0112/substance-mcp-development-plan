"""One guarded native Threshold text commit, without model introspection.

Installed 6.0.4 resources in Adobe Substance 3D Sampler.exe:
:/qt/qml/Components/Tweak.qml:636-670 binds the scalar slider and commit.
:/qt-spectrum/Spectrum/Controls/SpectrumSlider.qml:165,209-232,271-287,361-366 binds
SliderTextField and its top-row label. This is not AlgNumberField.
:/qt/qml/Panels/PropertiesPanel.qml:175-180,606-610,626-658 binds the selected
layer heading and presets; :/qt/qml/Substance/RenderableAssetsTweaker.qml:
74-78,142-161 binds Tweak to valueRole/committedValueRole and the undo stack.
Only standard Qt text and visual ancestry are read at runtime.
"""
import math

from sampler_mcp_contract.tiling import EXPECTED_SETTINGS
from substance_mcp_common.errors import PreconditionError
from substance_mcp_common.validation import validate
from .tiling import PARAMETERS
from .ui_export import bases


class TilingUIService:
    def __init__(self, adapter):
        self.a = adapter
        self.verified = False

    @staticmethod
    def reject(message):
        raise PreconditionError("tiling_commit_unconfirmed", message)

    @staticmethod
    def names(item):
        return {name.split("_QMLTYPE_")[0].split("_QML_")[0] for name in bases(item)}

    def association(self, control, name):
        from shiboken6 import isValid
        controls = self.a.ui.controls
        controls.validate(control)
        if control.role != "input" or "SliderTextField" not in self.names(control.native):
            self.reject("Observe the native scalar SliderTextField, not another numeric editor.")
        required = ("SpectrumSlider", "Tweak", "RenderableAssetsTweaker", "PropertiesPanel")
        captured = {}
        for kind in required:
            matches = [obj for key, obj in control.observed_ancestors if key == kind]
            if len(matches) != 1 or not isValid(matches[0]):
                self.reject("Observe the Threshold input again with its complete captured Tiling ancestry.")
            captured[kind] = matches[0]
        # The live visual chain must still contain those exact captured objects,
        # in source order. Generated QML numeric suffixes are not identities.
        chain, item, found = [], control.native, []
        for _ in range(32):
            if item is None or not isValid(item):
                break
            chain.append(item)
            for kind in required:
                if controls.same_window(item, captured[kind]):
                    found.append(kind)
            if controls.same_window(item, captured["PropertiesPanel"]):
                break
            item = item.parentItem()
        if found != list(required) or len(chain) < 4:
            self.reject("The observed input no longer has the shipped selected-layer editor ancestry.")
        if ("QQuickRowLayout" not in self.names(chain[1])
                or "QQuickColumnLayout" not in self.names(chain[2])
                or not controls.same_window(chain[3], captured["SpectrumSlider"])):
            self.reject("The input is not the shipped top-row compact scalar editor.")
        row = chain[1]
        labels, editors = [], []
        for sibling in row.childItems():
            if not isValid(sibling) or not sibling.isVisible():
                continue
            if "QQuickTextInput" in self.names(sibling):
                editors.append(sibling)
            # SpectrumSlider.qml:281-287: Label is inside the sibling Item,
            # not a direct sibling of SliderTextField.
            if sibling.metaObject().className() == "QQuickItem":
                labels.extend(child for child in sibling.childItems()
                              if isValid(child) and child.isVisible()
                              and "QQuickLabel" in self.names(child))
        if (len(editors) != 1 or not controls.same_window(editors[0], control.native)
                or len(labels) != 1 or labels[0].property("text") != "Threshold"):
            self.reject("Require the unique visible Threshold label and its sole scalar input in the shipped top row.")

        # PropertiesPanel.qml:94-180: header Loader / Item / RowLayout /
        # ColumnLayout / Label. Exclude tweak labels and picker internals by
        # this exact local shape; no custom headerContent/model getter.
        panel = captured["PropertiesPanel"]
        queue, headers, visited = [(panel, ())], [], 0
        while queue:
            current, trail = queue.pop()
            visited += 1
            if visited > 2000 or len(trail) > 32:
                self.reject("The selected-layer heading observation exceeded its fixed bound.")
            if not isValid(current):
                self.reject("The selected-layer UI changed during association.")
            if not current.isVisible():
                continue
            names = self.names(current)
            if "RenderableAssetsTweaker" in names:
                continue
            if "QQuickLabel" in names and len(trail) >= 4:
                shape = ("QQuickColumnLayout", "QQuickRowLayout", "QQuickItem", "QQuickLoader")
                if all(kind in parent for kind, parent in zip(shape, reversed(trail[-4:]))):
                    headers.append(current.property("text"))
            queue.extend((child, (*trail, names)) for child in current.childItems())
        if headers != [name]:
            self.reject("The unique selected-layer PropertiesPanel heading must match the native Tiling layer name.")
        return {"parameter": "edge_threshold", "label": "Threshold",
                "selected_layer_heading": name, "association": "shipped_visual_ancestry_and_standard_Qt_labels"}

    def commit(self, ctx, args):
        from PySide6.QtCore import QLocale
        validate(EXPECTED_SETTINGS, args["expected_settings"], "expected_settings")
        layer = self.a.layers.resolve(ctx, args["layer"])
        control = ctx.refs.resolve(args["control"], "sampler_qt_control")
        service = self.a.tiling
        params = service.profile(layer)
        expected = service.json_settings(service.prepare(ctx, params,
            {name: args["expected_settings"][name] for name in PARAMETERS}))
        expected["per_channel_overrides"] = False
        threshold, parsed = QLocale().toDouble(args["expected_text"])
        if (not parsed or not math.isfinite(threshold)
                or not math.isclose(threshold, expected["edge_threshold"], rel_tol=1e-6, abs_tol=1e-6)):
            self.reject("expected_text must represent the current expected edge_threshold exactly within native float tolerance.")
        before = service.values(ctx, params)
        stack = self.a.ui.named.stack(layer.asset)
        name = layer.native.name
        if not name or sum(entry[0] == name for entry in stack) != 1:
            self.reject("The referenced native Tiling layer name must be unique in this asset.")
        dirty_before = None

        def domain():
            self.a.ui.named.selected(ctx, layer.asset)
            self.a.refs.validate(layer, "sampler_layer")
            if self.a.ui.named.stack(layer.asset) != stack or layer.native.name != name:
                self.reject("The referenced native Tiling stack changed.")
            state = service.values(ctx, service.profile(layer))
            if (not service.matches(state["settings"], expected)
                    or state["detect_edges"] is not True
                    or state["detect_edges"] != before["detect_edges"]):
                self.reject("Require all expected common settings unchanged, per-channel overrides disabled and detect_edges enabled.")
            return state

        def preflight():
            nonlocal dirty_before
            domain()
            self.association(control, name)
            dirty = self.a.ui.document_state(ctx, {}).get("dirty")
            if type(dirty) is not bool:
                self.reject("A confirmed native project-header dirty witness is required before input.")
            if dirty_before is None:
                dirty_before = dirty
            elif dirty != dirty_before:
                self.reject("The document dirty state changed before the one native commit.")

        def verify():
            state = domain()
            association = self.association(control, name)
            dirty = self.a.ui.document_state(ctx, {}).get("dirty")
            transition = dirty_before is False and dirty is True
            if transition:
                self.verified = True
            evidence_layers = {
                "settings_readback_verified": True,
                "native_ui_commit_verified": transition,
                "pointer_event_delivered": True,
                "render_pixel_parity_verified": False,
                "save_reopen_verified": False,
            }
            return {"verified": transition, "terminal_unverified": dirty_before is True,
                    "native_commit_verified": transition, "dirty_before": dirty_before,
                    "dirty_after": dirty, "dirty_transition_observed": transition,
                    "reason": "clean_to_dirty_with_unchanged_expected_Tiling_settings" if transition else
                              "already_dirty_cannot_prove_new_native_commit" if dirty_before else
                              "native_commit_not_yet_confirmed",
                    "parameters_unchanged": True, "settings": state["settings"],
                    "association": association, "evidence_layers": evidence_layers,
                    **evidence_layers,
                    "saved_verified": False,
                    "saved_result_verified": False, "rendered_result_verified": False,
                    "automatic_retry": False, "rollback_performed": False}

        # perform repeats preflight in its queued callback immediately before
        # input, and owns document epoch, foreground, lifetime and hit guards.
        return self.a.ui.controls.perform(ctx, {**args, "commit": True}, control,
            args["expected_text"], preflight=preflight, verify=verify,
            job_kind="sampler_ui_tiling_commit")
