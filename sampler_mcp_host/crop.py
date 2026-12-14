"""Native Crop creation and normalized, axis-aligned rectangle editing."""
from substance_mcp_common.errors import HostError, PreconditionError
from .crop_coordinates import close, from_transform, rectangle, transform
from .native import enum_name


class CropService:
    def __init__(self, adapter):
        self.a = adapter
        self.verified = set()

    @staticmethod
    def require_version():
        from PySide6.QtCore import QCoreApplication
        from .host_versions import CROP_VERSIONS
        version = QCoreApplication.instance().applicationVersion()
        if version not in CROP_VERSIONS:
            raise PreconditionError("crop_host_version_unprobed", "The native Crop profile has not been verified in this Sampler version.")

    def profile(self, layer):
        from PySide6.QtCore import QCoreApplication
        from .host_versions import VERIFIED_6_1_0
        self.require_version()
        version = QCoreApplication.instance().applicationVersion()
        native = layer.native
        outputs = [usage.id for usage in native.output_usages]
        outputs_ok = outputs == ["output_resolution"] or (version in VERIFIED_6_1_0 and not outputs)
        if enum_name(native.type) != "layer_filter" or list(native.presets) != ["Crop"] or not outputs_ok:
            raise PreconditionError("native_crop_required", "Use the current Crop created by the native side tool. The legacy catalog Crop is a different filter.")
        params = {}
        for p in native.parameters:
            if p.identifier in params:
                raise PreconditionError("crop_parameter_profile", "Crop parameter identifiers are ambiguous.")
            params[p.identifier] = p
        expected = {"matrix": "float4", "offset": "float2", "filtering": "integer", "advanced": "integer"}
        if any(name not in params or enum_name(params[name].type) != kind for name, kind in expected.items()):
            raise PreconditionError("crop_parameter_profile", "The native Crop parameter signature does not match the observed profile.")
        return params

    @staticmethod
    def values(params):
        matrix, offset = tuple(params["matrix"].value), tuple(params["offset"].value)
        evidence_layers = {
            "settings_readback_verified": True,
            "native_ui_commit_verified": False,
            "pointer_event_delivered": False,
            "render_pixel_parity_verified": False,
            "save_reopen_verified": False,
        }
        return {"matrix": list(matrix), "offset": list(offset),
                "filtering": params["filtering"].value,
                "per_channel_overrides": bool(params["advanced"].value),
                "rectangle": from_transform(matrix, offset),
                "coordinates": "normalized_input_image_origin_top_left",
                "verification_scope": "native_parameter_readback",
                "evidence_layers": evidence_layers,
                **evidence_layers,
                "rendered_result_verified": False, "saved_result_verified": False}

    def get(self, ctx, args):
        layer = self.a.layers.resolve(ctx, args["layer"])
        return {"layer": self.a.layers.describe(ctx, layer), **self.values(self.profile(layer))}

    def set(self, ctx, args):
        requested = rectangle(args["rectangle"])
        expected = rectangle(args["expected_rectangle"])
        matrix, offset = transform(requested)
        layer = self.a.layers.resolve(ctx, args["layer"])
        params = self.profile(layer)
        before = self.values(params)
        if before["per_channel_overrides"]:
            raise PreconditionError("crop_per_channel_override", "Disable per-channel overrides before setting a common crop rectangle.")
        current = before["rectangle"]
        if current is None or not close(tuple(current[k] for k in expected), tuple(expected.values())):
            raise PreconditionError("crop_expectation_mismatch", "The current native rectangle differs from expected_rectangle; no parameter was changed.", before)
        filtering = args.get("filtering", before["filtering"])
        options = self.a.parameters.labels(params["filtering"])
        if type(filtering) is not int or filtering not in (0, 1) or not any(
                type(item["value"]) is int and item["value"] == filtering for item in options):
            raise PreconditionError("crop_filtering", "Use the installed Bilinear=0 or Nearest=1 filtering option.")
        edits = [("matrix", matrix), ("offset", offset), ("filtering", filtering)]
        applied = []
        try:
            # Crop's native gizmo writes values beyond the generic slider's
            # advisory max=1. The validated rectangle is the domain bound here;
            # leave generic parameter validation unchanged.
            for name, value in edits:
                params[name].value = value
                applied.append(name)
            after = self.values(params)
            if not close(after["matrix"], matrix) or not close(after["offset"], offset) or after["filtering"] != filtering:
                raise ValueError("Native Crop readback differs from the requested transform.")
        except Exception as exc:
            raise HostError("crop_edit_incomplete", str(exc),
                {"completed_assignments": applied, "before": before, "requested_rectangle": requested,
                 "automatic_retry": False, "rollback_performed": False}) from exc
        self.verified.add("rectangle")
        return {"layer": self.a.layers.describe(ctx, layer), "before": before,
                "requested_rectangle": requested, **after, "automatic_retry": False}

    @staticmethod
    def signature(native):
        return (native.name, enum_name(native.type), tuple(native.presets), tuple(native.image_names),
                tuple(usage.id for usage in native.applied_channels))

    def add(self, ctx, args):
        from PySide6.QtCore import QPointF, Qt
        from .qt_input import qtest as _qtest
        QTest = _qtest()
        from .ui_export import ancestor
        self.require_version()
        source = self.a.layers.resolve(ctx, args["source_layer"])
        controls = self.a.ui.controls
        button = ctx.refs.resolve(args["control"], "sampler_qt_control")
        row_control = ctx.refs.resolve(args["source_control"], "sampler_qt_control")
        row = ancestor(row_control.native, "LayerBase")
        if (row is None or row_control.role != "layer_name"
                or row_control.native.property("text") != source.native.name):
            raise PreconditionError("crop_source_row", "Observe the exact source layer's LayerBase name label.")
        if button.native.objectName() != "side_button_crop" or button.role != "named_side_button":
            raise PreconditionError("crop_side_control", "Use the observed native side_button_crop control.")
        if not controls.same_window(row_control.window, button.window):
            raise PreconditionError("crop_control_window", "Source row and Crop button must belong to the same Sampler window.")
        with self.a._asset_snapshot.readonly_native_read():
            layers = list(source.asset.native.get_layers())
        position = source.native.position
        if sorted(item.position for item in layers) != list(range(len(layers))):
            raise PreconditionError("crop_stack_positions", "Crop creation requires a consecutive native layer stack.")
        before = [self.signature(item) for item in sorted(layers, key=lambda item: item.position)]
        if sum(item.name == source.native.name for item in layers) != 1:
            raise PreconditionError("crop_source_ambiguous", "The source layer name must be unique for the native row association.")
        if any(item.position == position + 1 and list(item.presets) == ["Crop"]
               and ([u.id for u in item.output_usages] == ["output_resolution"]
                    or (not item.output_usages and {"matrix", "offset", "filtering", "advanced"}.issubset(
                        {p.identifier for p in item.parameters})))
               for item in layers):
            raise PreconditionError("crop_already_present", "A native Crop already follows this source. Use sampler_crop_get/set on it instead of adding another.")

        def preflight():
            self.a.ui.named.selected(ctx, source.asset)
            self.a.refs.validate(source, "sampler_layer")
            actual = sorted(source.asset.native.get_layers(), key=lambda item: item.position)
            if [self.signature(item) for item in actual] != before:
                raise PreconditionError("crop_stack_changed", "The source stack changed before adding Crop.")

        def select_source():
            state = controls.validate(row_control, action=True)
            if row_control.native.property("text") != source.native.name:
                raise PreconditionError("crop_source_row", "The observed source label changed.")
            controls.require_hit(row_control, state, hit_target=row)
            QTest.mouseClick(row_control.window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                             QPointF(*state["center"]).toPoint())
            # Selection changes the properties panel. Recheck the actual side
            # button after that event before perform sends its guarded click.
            current = controls.validate(button, action=True)
            if current["geometry"] != button_state["geometry"]:
                raise PreconditionError("crop_control_moved", "The Crop control moved after source selection; no Crop click was sent.")
            controls.require_hit(button, current)

        def verify():
            actual = sorted(source.asset.native.get_layers(), key=lambda item: item.position)
            if len(actual) != len(before) + 1:
                return {"verified": False, "layer_count": len(actual), "automatic_retry": False}
            created = actual[position + 1]
            rest = actual[:position + 1] + actual[position + 2:]
            if [self.signature(item) for item in rest] != before or [item.position for item in actual] != list(range(len(actual))):
                return {"verified": False, "other_layer_structure_preserved": False, "automatic_retry": False}
            self.a.refs.observe_stack(source.asset, invalidate=True)
            record = self.a.refs.layer(source.asset, created)
            state = self.values(self.profile(record))
            self.verified.add("add")
            return {"verified": True, "layer": self.a.layers.describe(ctx, record), **state,
                    "source_position": position, "other_layer_structure_preserved": True,
                    "preservation_scope": "names_types_presets_image_names_applied_channels_and_order"}

        button_state = controls.validate(button, action=True)
        return controls.perform(ctx, args, button, None, verify=verify, preflight=preflight,
                                before_delivery=select_source, job_kind="sampler_ui_crop_add")
