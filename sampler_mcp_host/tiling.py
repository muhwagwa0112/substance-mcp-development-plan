"""Public parameter editing for Sampler 6.0.4's shipped Tiling filter.

StarterAssets/Tiling.sbsar and the extracted tileanorganicmaterial.saqa resource
share SHA256 7C0D120340AA8A21A253AB57017E51D7FE81F4143FF05C2F2724DA6309F17145.
The shipped quick action inserts this resource with Asset.insert_filter and
assigns Parameter.value. Its wrapper's advisory bounds are not used here;
the live filter's matrix 0..2 and offset 0..1 bounds remain authoritative.
"""
import math
from sampler_mcp_contract.tiling import EXPECTED_SETTINGS, SETTINGS
from substance_mcp_common.errors import HostError, PreconditionError
from substance_mcp_common.validation import validate
from .native import enum_name


PARAMETERS = {"matrix": "float4", "offset": "float2", "edge_threshold": "float",
              "edge_blur": "float", "edge_smoothness": "float"}
OVERRIDE = "edge_use_threshold_per_channel"


class TilingService:
    def __init__(self, adapter):
        self.a = adapter
        self.verified = set()

    def profile(self, layer):
        from PySide6.QtCore import QCoreApplication
        from .host_versions import TILING_VERSIONS, VERIFIED_6_1_0
        version = QCoreApplication.instance().applicationVersion()
        if version not in TILING_VERSIONS:
            raise PreconditionError("tiling_host_version_unprobed", "The Tiling profile has not been verified in this Sampler version.")
        native = layer.native
        outputs = {usage.id for usage in native.output_usages}
        # Sampler 6.1.0.0 returns an empty Layer.output_usages list on all layers;
        # require basecolor/normal/height whenever outputs are populated, and on 6.1.0
        # rely additionally on the exact 7-parameter signature & non-ImageAutoTiling guard.
        outputs_ok = {"basecolor", "normal", "height"}.issubset(outputs) or (version in VERIFIED_6_1_0 and not outputs)
        if enum_name(native.type) != "layer_filter" or list(native.presets) != ["Tiling"] or not outputs_ok:
            raise PreconditionError("native_tiling_required", "Use the shipped Tiling filter with basecolor, normal and height outputs, not ImageAutoTiling.")
        params = {}
        for parameter in self.a.parameters.parameters(native, "layer"):
            if parameter.identifier in params:
                raise PreconditionError("tiling_parameter_profile", "Tiling parameter identifiers are ambiguous.")
            params[parameter.identifier] = parameter
        signature = {**PARAMETERS, OVERRIDE: "integer", "detect_edges": "integer"}
        if "scan1" in params or any(name not in params or enum_name(params[name].type) != kind
                                    for name, kind in signature.items()):
            raise PreconditionError("tiling_parameter_profile", "The Tiling parameter signature differs from the observed profile.")
        return params

    def prepare(self, ctx, params, settings):
        # The JSON domain also applies to internal callers. ParameterService
        # then enforces the actual native numeric types and installed bounds.
        validate(SETTINGS, settings, "settings")
        return {name: self.a.parameters.typed_value(ctx, params[name],
                    {"kind": "vector" if PARAMETERS[name] in ("float4", "float2") else "float",
                     "value": settings[name]})
                for name in PARAMETERS if name in settings}

    @staticmethod
    def json_settings(settings):
        return {name: list(value) if isinstance(value, tuple) else value
                for name, value in settings.items()}

    @staticmethod
    def boolean(parameter):
        value = parameter.value
        if type(value) not in (int, bool) or value not in (0, 1):
            raise PreconditionError("tiling_parameter_profile", "The Tiling boolean parameter has an unrecognized value.")
        return bool(value)

    def values(self, ctx, params):
        raw = {name: list(params[name].value) if kind in ("float4", "float2") else params[name].value
               for name, kind in PARAMETERS.items()}
        settings = self.json_settings(self.prepare(ctx, params, raw))
        settings["per_channel_overrides"] = self.boolean(params[OVERRIDE])
        evidence_layers = {
            "settings_readback_verified": True,
            "native_ui_commit_verified": False,
            "pointer_event_delivered": False,
            "render_pixel_parity_verified": False,
            "save_reopen_verified": False,
        }
        return {"settings": settings, "detect_edges": self.boolean(params["detect_edges"]),
                "verification_scope": "native_parameter_readback",
                "evidence_layers": evidence_layers,
                **evidence_layers,
                "rendered_result_verified": False, "saved_result_verified": False}

    @staticmethod
    def matches(actual, expected):
        if set(actual) != set(expected):
            return False
        for name, value in expected.items():
            observed = actual[name]
            if isinstance(value, bool):
                if observed is not value:
                    return False
            else:
                left = observed if isinstance(observed, (tuple, list)) else [observed]
                right = value if isinstance(value, (tuple, list)) else [value]
                if len(left) != len(right) or not all(math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6)
                                                     for a, b in zip(left, right)):
                    return False
        return True

    def get(self, ctx, args):
        layer = self.a.layers.resolve(ctx, args["layer"])
        state = self.values(ctx, self.profile(layer))
        return {"layer": self.a.layers.describe(ctx, layer), **state}

    def set(self, ctx, args):
        validate(EXPECTED_SETTINGS, args["expected_settings"], "expected_settings")
        layer = self.a.layers.resolve(ctx, args["layer"])
        params = self.profile(layer)
        before = self.values(ctx, params)
        if before["settings"]["per_channel_overrides"]:
            raise PreconditionError("tiling_per_channel_override", "Disable per-channel threshold overrides before editing common Tiling settings.", before)
        expected = self.json_settings(self.prepare(ctx, params,
            {name: args["expected_settings"][name] for name in PARAMETERS}))
        expected["per_channel_overrides"] = False
        if not self.matches(before["settings"], expected):
            raise PreconditionError("tiling_expectation_mismatch", "Current Tiling settings differ from expected_settings; no parameter was changed.", before)
        edits = self.prepare(ctx, params, args["settings"])
        requested = self.json_settings(edits)
        target = {**before["settings"], **requested}
        applied, attempted = [], None
        try:
            # Every requested value was typed and bounded before the first write.
            for name, value in edits.items():
                attempted = name
                params[name].value = value
                applied.append(name)
            after = self.values(ctx, params)
            if (not self.matches(after["settings"], target)
                    or after["detect_edges"] != before["detect_edges"]):
                raise ValueError("Native Tiling readback differs from the requested common settings.")
            described = self.a.layers.describe(ctx, layer)
        except Exception as exc:
            raise HostError("tiling_edit_incomplete", str(exc),
                {"completed_assignments": applied, "attempted_assignment": attempted,
                 "before": before, "requested_settings": requested,
                 "native_commit_required": True,
                 "native_commit_operation": "sampler_ui_tiling_commit",
                 "automatic_retry": False, "rollback_performed": False}) from exc
        self.verified.add("settings")
        return {"layer": described, "before": before, "requested_settings": requested,
                **after, "native_commit_required": True,
                "native_commit_operation": "sampler_ui_tiling_commit",
                "automatic_retry": False, "rollback_performed": False}
