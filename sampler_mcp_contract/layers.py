from substance_mcp_common.protocol import spec, REF, STRING, BOOL
from .models import INDEX, STRINGS, choice

TOOLS = [
    spec("sampler_layers_list", "Read the stack bottom to top; position zero is the bottom. native_index is the get_layers list index, not remove_layer's top-to-bottom index in Sampler 6.0.4.", {"asset": REF}, ("asset",)),
    spec("sampler_layer_get", "Read a surviving layer handle and its stack generation.", {"layer": REF}, ("layer",)),
    spec("sampler_layer_insert", "Insert a catalog filter or material with an explicit relative placement.",
         {"asset": REF, "kind": choice("filter", "material"), "resource": REF,
          "position": INDEX, "insert_above": BOOL, "blend_mode": STRING}, ("asset", "kind", "resource", "position", "insert_above"), mutates=True),
    spec("sampler_layer_remove", "Remove the referenced layer, rejecting stale stacks. Sampler 6.0.4 uses a top-to-bottom removal index although Layer.position is bottom-to-top; adapt that index and verify the remaining names/types/presets/image names/order. Refuse other unprobed host versions; no automatic retry or rollback on readback mismatch.", {"layer": REF}, ("layer",), mutates=True),
    spec("sampler_layer_replace", "Replace a layer by a catalog filter or material.",
         {"layer": REF, "kind": choice("filter", "material"), "resource": REF, "blend_mode": STRING}, ("layer", "kind", "resource"), mutates=True),
    spec("sampler_layer_preset", "Apply a named layer preset or reset its parameter defaults.",
         {"layer": REF, "action": choice("apply", "reset"), "name": STRING}, ("layer", "action"), mutates=True),
    spec("sampler_layer_channels", "Set layer or material-blend target usages. Reject documented blend no-ops on non-material layers.",
         {"layer": REF, "channels": STRINGS, "namespace": choice("layer", "blend")}, ("layer", "channels"), mutates=True),
    spec("sampler_image_output_usage", "Change a named imported image's output usage.",
         {"layer": REF, "image_name": STRING, "usage": STRING}, ("layer", "image_name", "usage"), mutates=True),
    spec("sampler_flatten", "Irreversibly flatten an asset or a layer and every layer below it. Original procedural edits are lost.",
         {"asset": REF, "layer": REF, "confirm_destructive": BOOL}, ("confirm_destructive",), mutates=True),
]
