"""Schemas for native exports, viewport controls and fixed JavaScript operations."""

from . import BOOL, OBJECT, REF, STRING, spec


_STRINGS = {"type": "array", "items": STRING}
_STACK_PATH = {"type": "array", "items": STRING, "minItems": 1, "maxItems": 2}
_SHADER_ID = {"type": "integer", "minimum": 0}
_VALUE = {"description": "JSON value; never interpreted as source code."}
_ENUM_VALUE = {"oneOf": [STRING, OBJECT]}
_ASYNC = {"type": "boolean", "default": True,
          "description": "Return an accepted job before native export; false waits for completion."}
_SCOPE = {"type": "string", "enum": ["project", "general"], "default": "project",
          "description": "Persistent plugin settings, not Painter application preferences."}
_MAP_INFO = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "padding": {"type": "string", "enum": ["Passthrough", "Infinite", "Transparent", "Color", "Diffusion"]},
        "dilation": {"type": "integer", "minimum": 0},
        "dithering": {"type": "string", "enum": ["disabled", "enabled"]},
        "resolution": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 2, "maxItems": 2},
        "bitDepth": {"type": "integer", "enum": [8, 16, 32]},
        "keepAlpha": BOOL,
    },
}
_DOCUMENT_MAPS = {
    "preset": STRING, "path": STRING, "format": STRING,
    "stack_paths": {"type": "array", "items": _STACK_PATH},
}
_VECTOR = {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3}
_CAMERA_FIELDS = {
    "position": _VECTOR, "rotation": _VECTOR, "projection_type": _ENUM_VALUE,
    "field_of_view": {"type": "number"}, "focal_length": {"type": "number"},
    "focus_distance": {"type": "number"}, "aperture": {"type": "number"},
    "orthographic_height": {"type": "number"},
}


TOOLS = [
    spec("painter_output_catalog", "Inspect installed export/display enum members, camera fields and fixed JavaScript capabilities.", requires_project=False),
    spec("painter_export_default_path", "Get Painter's application default texture export directory.", requires_project=False),
    spec("painter_export_presets", "List native predefined and resource export presets with URLs and opaque references.", requires_project=False),
    spec("painter_export_preset_maps", "Inspect output maps of a preset. Predefined presets require a stack reference.",
         {"preset": REF, "stack": REF}, ("preset",)),
    spec("painter_export_textures_preview", "Resolve native export configuration to stack-grouped output paths without rendering or writing.",
         {"config": OBJECT}, ("config",)),
    spec("painter_export_textures", "Export textures using Painter's JSON configuration, normally as an accepted job. Completion uses native status and actual file evidence; warnings/cancellation/missing files are failures with partial output data.",
         {"config": OBJECT, "async": _ASYNC}, ("config",), mutates=True),
    spec("painter_export_mesh_info", "Inspect triangulation, tessellation and native mesh export options."),
    spec("painter_export_mesh", "Export mesh to .usd/.obj/.fbx/.dae/.ply/.gltf using a native MeshExportOption, normally as an accepted job; completion includes native result and file evidence.",
         {"path": STRING, "option": {**_ENUM_VALUE, "default": "BaseMesh"}, "async": _ASYNC}, ("path",), mutates=True),
    spec("painter_output_files", "Read existence, size and modification time of explicitly supplied output files; optionally compute SHA256. Existing files alone do not establish export success.",
         {"paths": {**_STRINGS, "minItems": 1}, "sha256": BOOL}, ("paths",), requires_project=False, busy_safe=True),
    spec("painter_map_catalog", "Get native channel, converted-map and mesh-map identifiers; optionally inspect a channel format and texture-set resolution.",
         {"stack_path": _STACK_PATH, "texture_set": STRING, "channel": STRING, "include_document_structure": BOOL}, route="javascript"),
    spec("painter_export_map", "Export one channel, converted map, baked mesh map or layer/mask data path through documented mapexport functions.",
         {"kind": {"type": "string", "enum": ["channel", "converted", "mesh", "data"]},
          "path": STRING, "map": STRING, "stack_path": _STACK_PATH,
          "texture_set": STRING, "data_path": {"type": "array", "items": {"oneOf": [STRING, {"type": "integer"}]}, "minItems": 2},
          "map_info": _MAP_INFO, "async": _ASYNC}, ("kind", "path"), mutates=True, route="javascript"),
    spec("painter_export_document_maps_preview", "Resolve legacy preset export paths without rendering or disk writing.",
         _DOCUMENT_MAPS, ("preset", "path", "format"), route="javascript"),
    spec("painter_export_document_maps", "Export document maps through the documented legacy preset API and return reported outputs plus actual file evidence.",
         {**_DOCUMENT_MAPS, "map_info": _MAP_INFO, "export_shader_params": BOOL, "export_usd": BOOL, "async": _ASYNC},
         ("preset", "path", "format"), mutates=True, route="javascript"),
    spec("painter_export_options_get", "Read the project export options, preset and directory.", route="javascript"),
    spec("painter_export_options_set", "Set documented project export options and/or preset; return resulting native settings.",
         {"preset": STRING, "options": {"type": "object", "additionalProperties": False,
          "properties": {"fileFormat": STRING, "padding": _MAP_INFO["properties"]["padding"],
                         "dilation": {"type": "integer", "minimum": 0},
                         "bitDepth": _MAP_INFO["properties"]["bitDepth"],
                         "exportShaderParams": BOOL, "exportUSD": BOOL}}},
         mutates=True, route="javascript"),
    spec("painter_display_get", "Read environment and color LUT URLs/references and tone mapping availability."),
    spec("painter_display_set", "Set environment/LUT from resource URL, ref or encoded ResourceID, and/or tone mapping. Returns actual resulting settings.",
         {"environment": {"oneOf": [STRING, OBJECT]}, "color_lut": {"oneOf": [STRING, OBJECT]},
          "tone_mapping": _ENUM_VALUE}, mutates=True),
    spec("painter_camera_get", "Read all documented properties of the default viewport camera."),
    spec("painter_camera_set", "Set documented default camera properties and return values after Painter clamping. Supply either field_of_view or focal_length.",
         {"properties": {"type": "object", "properties": _CAMERA_FIELDS, "additionalProperties": False, "minProperties": 1}},
         ("properties",), mutates=True),
    spec("painter_shader_instances", "List native shader instances and their resource URLs.", route="javascript"),
    spec("painter_shader_parameters", "Read native shader parameter values and descriptions, groups and materials.",
         {"shader_id": _SHADER_ID, "group": STRING}, ("shader_id",), route="javascript"),
    spec("painter_shader_parameter", "Read one native shader parameter's value and description.",
         {"shader_id": _SHADER_ID, "identifier": STRING}, ("shader_id", "identifier"), route="javascript"),
    spec("painter_shader_set_parameters", "Set a key/value map of native shader parameters with optional undo behavior and return actual resulting values.",
         {"shader_id": _SHADER_ID, "parameters": {**OBJECT, "minProperties": 1}, "undoable": BOOL},
         ("shader_id", "parameters"), mutates=True, route="javascript"),
    spec("painter_shader_update", "Replace the shader resource of a native shader instance.",
         {"shader_id": _SHADER_ID, "url": STRING}, ("shader_id", "url"), mutates=True, route="javascript"),
    spec("painter_shader_state_get", "Get the documented shader instances and texture-set assignment object.", route="javascript"),
    spec("painter_shader_state_set", "Load the documented shader instances object, creating missing instances and assigning texture sets.",
         {"state": OBJECT}, ("state",), mutates=True, route="javascript"),
    spec("painter_settings_keys", "List keys in documented project or general persistent plugin settings.",
         {"scope": _SCOPE}, requires_project=False, route="javascript"),
    spec("painter_settings_get", "Read a persistent plugin setting with native contains and optional default value.",
         {"scope": _SCOPE, "key": STRING, "default": _VALUE}, ("key",), requires_project=False, route="javascript"),
    spec("painter_settings_set", "Write a JSON value to documented persistent plugin settings and return native readback.",
         {"scope": _SCOPE, "key": STRING, "value": _VALUE}, ("key", "value"),
         mutates=True, requires_project=False, route="javascript"),
    spec("painter_settings_remove", "Remove a persistent plugin setting and its sub-settings.",
         {"scope": _SCOPE, "key": STRING}, ("key",), mutates=True, requires_project=False, route="javascript"),
    spec("painter_settings_clear", "Clear every key in the selected persistent plugin settings scope.",
         {"scope": _SCOPE}, mutates=True, requires_project=False, route="javascript"),
]

for _tool in TOOLS:
    if _tool["name"] in {"painter_export_textures", "painter_export_mesh", "painter_export_map", "painter_export_document_maps"}:
        _tool["inputSchema"]["properties"]["overwrite"] = {"type": "boolean", "default": False,
            "description": "Explicitly permit replacing existing output files."}
