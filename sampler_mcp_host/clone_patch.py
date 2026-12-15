"""Public parameter settings for the installed Clone Patch.sbsar filter.

The shipped adjustimage quick action uses Asset.insert_filter on this resource.
Its clone_stamp.xml declares source/target float2 positions, native turns,
mask shaping and a separate tgt_mask image input. No brush API is synthesized.
"""
from substance_mcp_common.errors import HostError, PreconditionError
from substance_mcp_common.validation import validate
from sampler_mcp_contract.clone_patch import SETTINGS, EXPECTED_SETTINGS
from .native import enum_name
from .tiling import TilingService


KINDS = {
    "src_position": "vector", "tgt_position": "vector", "keep_ratio": "bool",
    "scale_uniform": "float", "scale_non_uniform": "vector", "rotation": "float",
    "flip_horizontal": "bool", "flip_vertical": "bool", "input_tiled": "bool",
    "edge_threshold": "float", "edge_blur": "float", "edge_smoothness": "float",
    "fade_blending": "float",
}


class ClonePatchService:
    def __init__(self, adapter):
        self.a = adapter
        self.verified = set()

    def profile(self, layer):
        from PySide6.QtCore import QCoreApplication
        from .host_versions import CLONE_PATCH_VERSIONS
        if QCoreApplication.instance().applicationVersion() not in CLONE_PATCH_VERSIONS:
            raise PreconditionError("clone_patch_host_version_unprobed", "The installed Clone Stamp profile has not been verified in this Sampler version.")
        if enum_name(layer.native.type) != "layer_filter" or list(layer.native.presets) != ["Clone Stamp"]:
            raise PreconditionError("clone_patch_filter_required", "Use the shipped Clone Stamp filter.")
        params = {}
        for p in self.a.parameters.parameters(layer.native, "layer"):
            if p.identifier in params:
                raise PreconditionError("clone_patch_parameter_profile", "Clone Stamp parameter identifiers are ambiguous.")
            params[p.identifier] = p
        expected = {name: {"bool": "integer", "vector": "float2", "float": "float"}[kind]
                    for name, kind in KINDS.items()}
        expected["tgt_mask"] = "image"
        if any(name not in params or enum_name(params[name].type) != kind for name, kind in expected.items()):
            raise PreconditionError("clone_patch_parameter_profile", "The native Clone Stamp parameter signature differs from the shipped patch profile.")
        if any(enum_name(params[name].widget_type) != "toggle_button"
               for name, kind in KINDS.items() if kind == "bool"):
            raise PreconditionError("clone_patch_parameter_profile", "Clone Stamp boolean settings must remain native toggle buttons.")
        return params

    def prepare(self, ctx, params, values):
        validate(SETTINGS, values, "settings")
        # These exact 6.0.4 toggles report min=max=0 while two defaults are 1.
        # The shipped graph explicitly declares label0=False,label1=True.
        # Enforce that finite boolean domain here; leave generic bounds intact.
        return {name: int(values[name]) if kind == "bool" else
                self.a.parameters.typed_value(ctx, params[name], {"kind": kind, "value": values[name]})
                for name, kind in KINDS.items() if name in values}

    def values(self, ctx, params):
        values = {}
        for name, kind in KINDS.items():
            value = params[name].value
            if kind == "bool":
                if type(value) not in (int, bool) or value not in (0, 1):
                    raise PreconditionError("clone_patch_boolean_profile", "A native Clone Stamp toggle is not boolean.")
                value = bool(value)
            elif kind == "vector":
                value = list(value)
            values[name] = value
        self.prepare(ctx, params, values)
        return values

    @staticmethod
    def result(settings):
        evidence_layers = {
            "settings_readback_verified": True,
            "native_ui_commit_verified": False,
            "pointer_event_delivered": False,
            "render_pixel_parity_verified": False,
            "save_reopen_verified": False,
        }
        return {"settings": settings, "coordinates": "normalized_input_image",
                "rotation_unit": "native_turns", "verification_scope": "native_parameter_readback",
                "evidence_layers": evidence_layers,
                **evidence_layers,
                "native_commit_required": None, "save_reopen_required": True,
                "brush_strokes_performed": False,
                "mask_pixels_verified": False, "rendered_result_verified": False,
                "saved_result_verified": False}

    def get(self, ctx, args):
        layer = self.a.layers.resolve(ctx, args["layer"])
        return {"layer": self.a.layers.describe(ctx, layer), **self.result(self.values(ctx, self.profile(layer)))}

    def set(self, ctx, args):
        validate(EXPECTED_SETTINGS, args["expected_settings"], "expected_settings")
        layer = self.a.layers.resolve(ctx, args["layer"])
        params = self.profile(layer)
        before = self.values(ctx, params)
        if not TilingService.matches(before, args["expected_settings"]):
            raise PreconditionError("clone_patch_expectation_mismatch", "Clone Stamp settings changed; no parameter was assigned.", self.result(before))
        edits = self.prepare(ctx, params, args["settings"])
        target = {**before, **args["settings"]}
        applied, attempted = [], None
        try:
            for name, value in edits.items():
                attempted = name
                params[name].value = value
                applied.append(name)
            after = self.values(ctx, params)
            if not TilingService.matches(after, target):
                raise ValueError("Clone Stamp common settings did not match the requested readback.")
        except Exception as exc:
            raise HostError("clone_patch_edit_incomplete", str(exc),
                {"completed_assignments": applied, "attempted_assignment": attempted,
                 "before": before, "requested_settings": args["settings"],
                 "automatic_retry": False, "rollback_performed": False}) from exc
        self.verified.add("settings")
        return {"layer": self.a.layers.describe(ctx, layer), "before": before,
                **self.result(after), "automatic_retry": False, "rollback_performed": False}
