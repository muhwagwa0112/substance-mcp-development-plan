"""Observed native Clone Stamp mask input; no mask/render success assertion."""
from substance_mcp_common.protocol import spec, REF, STRING
from .models import obj
from .clone_patch import EXPECTED_SETTINGS


POINT = {"type": "array", "items": {"type": "number", "exclusiveMinimum": 0,
                                   "exclusiveMaximum": 1}, "minItems": 2, "maxItems": 2}
STACK_ENTRY = obj({"name": STRING, "position": {"type": "integer", "minimum": 0},
                   "type": STRING, "image_names": {"type": "array", "items": STRING},
                   "presets": {"type": "array", "items": STRING}},
                  ("name", "position", "type", "image_names", "presets"))
EXPECTED_STACK = {"type": "array", "items": STACK_ENTRY, "minItems": 1, "maxItems": 256}

TOOLS = [
    spec("sampler_ui_clone_brush_observe", "Observe the unique visible flat 2D Clone Stamp BrushWidget MouseArea for the exact selected native leaf name and active asset. A group heading cannot identify its child. Return a guarded brush control, full common settings and expected_stack for the stroke tool. Requires the mask overlay/input to have positive effective opacity, matching flat QQTextureViewer extent and ClonePatchTextureTool ancestry. Reads standard Qt state and public SDK values only; no private brush/model calls or layer-rendering-visibility claim.",
         {"layer": REF}, ("layer",), route="qt_domain_adapter"),
    spec("sampler_ui_clone_brush_stroke", "Deliver one straight ordinary-left stroke between normalized interior points of the previously observed flat Clone Stamp mask extent. Require layer/control, exact observed text/object name, full expected_settings and expected_stack returned by clone_brush_observe. Revalidate selected asset/leaf, stack, settings, 2D provider, geometry, foreground and every sampled hit target. Refuse Ctrl/Alt/Shift, source placement and spherical views. Return a job whose success means Qt pointer events completed with the same receiver and unchanged common settings; mask pixels, rendering visibility, output bindings, rendered effect and save persistence remain unverified. The brush profile does not require or infer particular output_usages or export channel formats. Partial delivery has no replay or rollback. An unset native target may change settings and yield outcome_unknown; finite SDK positions alone do not prove native target initialization.",
         {"layer": REF, "control": REF, "expected_text": STRING, "expected_object_name": STRING,
          "expected_settings": EXPECTED_SETTINGS, "expected_stack": EXPECTED_STACK,
          "start": POINT, "end": POINT},
         ("layer", "control", "expected_text", "expected_object_name", "expected_settings",
          "expected_stack", "start", "end"), mutates=True, route="qt_domain_adapter"),
]
