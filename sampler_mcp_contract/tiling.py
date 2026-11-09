"""Common settings for the installed 6.0.4 Tiling filter, not ImageAutoTiling."""
from substance_mcp_common.protocol import spec, REF, BOOL, STRING
from .models import obj


def vector(size, maximum):
    return {"type": "array", "items": {"type": "number", "minimum": 0, "maximum": maximum},
            "minItems": size, "maxItems": size}


COMMON_SETTINGS = {
    "matrix": vector(4, 2),
    "offset": vector(2, 1),
    "edge_threshold": {"type": "number", "minimum": 0, "maximum": 1},
    "edge_blur": {"type": "number", "minimum": 0, "maximum": 2},
    "edge_smoothness": {"type": "number", "minimum": 0, "maximum": 2},
}
SETTINGS = {**obj(COMMON_SETTINGS), "minProperties": 1}
EXPECTED_SETTINGS = obj({**COMMON_SETTINGS, "per_channel_overrides": {**BOOL, "const": False}},
                        (*COMMON_SETTINGS, "per_channel_overrides"))

TOOLS = [
    spec("sampler_tiling_get", "Read common native Tiling settings in Sampler 6.0.4. Require the Tiling preset, observed parameter types and basecolor/normal/height outputs; ImageAutoTiling is a different filter. Returns settings reusable as expected_settings, plus read-only detect_edges. Matrix/offset are direct native arrays, without scale or coordinate conversion. Parameter readback does not verify rendered pixels or persistence.",
         {"layer": REF}, ("layer",)),
    spec("sampler_tiling_set", "Edit a nonempty subset of common Tiling matrix/offset/edge_threshold/edge_blur/edge_smoothness. Require expected_settings containing every common value and per_channel_overrides=false; refuse enabled per-channel threshold overrides. Preflight all values against the domain and installed ParameterService bounds before assigning each requested parameter once. Read back all common settings with float tolerance. native_commit_required=true: in Sampler 6.0.4 SDK edits can render without dirtying the stored document tree; use the separately observed sampler_ui_tiling_commit before saving, then explicitly verify save/reopen. Partial writes have no automatic retry or rollback; rendered pixels and persistence require separate verification.",
         {"layer": REF, "expected_settings": EXPECTED_SETTINGS, "settings": SETTINGS},
         ("layer", "expected_settings", "settings"), mutates=True),
    spec("sampler_ui_tiling_commit", "Commit the same current Threshold text through the observed native Tiling SliderTextField. Require full expected_settings with per_channel_overrides=false, detect_edges enabled, exact expected_text/object name, unambiguous shipped Tweak/SpectrumSlider/PropertiesPanel association, unique selected native layer heading and active asset witness. Recheck stack/settings immediately before one controls.perform text commit; never assign or nudge parameters. Verify all common parameters unchanged and a clean-to-dirty header transition. If already dirty, return outcome_unknown rather than claim a new native commit. No automatic replay, rendered or saved persistence claim; saved_verified remains false pending explicit save/reopen verification.",
         {"layer": REF, "expected_settings": EXPECTED_SETTINGS, "control": REF,
          "expected_text": STRING, "expected_object_name": STRING},
         ("layer", "expected_settings", "control", "expected_text", "expected_object_name"),
         mutates=True, route="qt_domain_adapter"),
]
