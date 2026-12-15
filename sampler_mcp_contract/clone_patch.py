"""Numeric settings of the shipped Clone Stamp patch filter."""
from substance_mcp_common.protocol import spec, REF, BOOL
from .models import obj


def number(low, high):
    return {"type": "number", "minimum": low, "maximum": high}


def vector(low, high):
    return {"type": "array", "items": number(low, high), "minItems": 2, "maxItems": 2}


FIELDS = {
    "src_position": vector(0, 1), "tgt_position": vector(0, 1),
    "keep_ratio": BOOL, "scale_uniform": number(0, 2),
    "scale_non_uniform": vector(0, 2), "rotation": number(-0.5, 0.5),
    "flip_horizontal": BOOL, "flip_vertical": BOOL, "input_tiled": BOOL,
    "edge_threshold": number(0, 1), "edge_blur": number(0, 1),
    "edge_smoothness": number(0, 1), "fade_blending": number(0, 1),
}
SETTINGS = {**obj(FIELDS), "minProperties": 1}
EXPECTED_SETTINGS = obj(FIELDS, tuple(FIELDS))

TOOLS = [
    spec("sampler_clone_patch_get", "Read common numeric settings of the shipped Sampler 6.0.4 Clone Stamp filter. Positions are normalized image coordinates; rotation is the native turns value. This reads the patch transform and mask shaping, not brush strokes or mask pixels. A target mask is required for a visible clone effect; use the separately observed image parameter rather than treating readback as painting.",
         {"layer": REF}, ("layer",)),
    spec("sampler_clone_patch_set", "Change a nonempty subset of Clone Stamp patch position/transform/mask-shaping settings with full expected_settings. Prevalidate numeric values against installed native bounds and known toggle buttons against the shipped False/True domain (6.0.4 reports max=0 even for default-true toggles); assign each once and read back all common settings. Does not draw a target mask. Readback alone does not establish persistence: save and reopen verification are separate. A selected native Clone editor persisted these settings in 6.0.4 without an additional UI commit; other editor states are unverified. No automatic retry or rollback.",
         {"layer": REF, "expected_settings": EXPECTED_SETTINGS, "settings": SETTINGS},
         ("layer", "expected_settings", "settings"), mutates=True),
]
