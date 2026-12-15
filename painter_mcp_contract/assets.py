"""Public asset, source, projection and baking interfaces."""

from . import BOOL, OBJECT, REF, STRING, spec


NATIVE = {"anyOf": [STRING, OBJECT], "description":
          "A native enum member name or a tagged native value from painter_assets_catalog."}
VALUE = {"description": "JSON value; native objects use {$type,fields} or {$enum,value}."}
TARGET = {"anyOf": [STRING, REF], "description": "Native name/URL or session reference."}
NATIVES = {"type": "array", "items": NATIVE}
TARGETS = {"type": "array", "items": TARGET}


def _entries(properties, required):
    return {"type": "array", "items": {"type": "object", "properties": properties,
            "required": list(required), "additionalProperties": False}}


OUTPUT_MAPPING = _entries({"channel": NATIVE, "value": STRING}, ("channel", "value"))
CHANNEL_MAPPING = _entries({"channel": NATIVE, "value": NATIVE}, ("channel", "value"))
REPLACEMENTS = _entries({"old": TARGET, "new": TARGET}, ("old", "new"))
BAKER_VALUES = _entries({"map": NATIVE, "values": OBJECT}, ("map", "values"))
PROPERTY_VALUES = _entries({"property": REF, "value": VALUE}, ("property", "value"))
UV_TILES = {"type": "array", "items": {"anyOf": [REF,
    {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
    {"type": "object", "properties": {"u": {"type": "integer"}, "v": {"type": "integer"}},
     "required": ["u", "v"], "additionalProperties": False}]}}
SELECTOR = {"owner": REF, "channel": NATIVE, "input": STRING, "material": BOOL}
PAGE = {"offset": {"type": "integer", "minimum": 0, "default": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100}}


TOOLS = [
    spec("painter_assets_catalog", "Discover native enums, type fields, unions and constructors for assets, sources, projection and baking.",
         {"modules": {"type": "array", "items": STRING}}, requires_project=False, busy_safe=True),
    spec("painter_source_get", "Get a layer/effect source, material source, or a Substance image input as a source reference.",
         SELECTOR, ("owner",)),
    spec("painter_source_set", "Assign a resource URL/reference, tagged Color, or anchor node reference to a layer/effect or Substance input.",
         {**SELECTOR, "value": VALUE}, ("owner", "value"), mutates=True),
    spec("painter_source_reset", "Reset a fill channel, material source or Substance image input.",
         SELECTOR, ("owner",), mutates=True),
    spec("painter_source_remove", "Remove a generator/filter source or a Substance image input.",
         {"owner": REF, "input": STRING}, ("owner",), mutates=True),
    spec("painter_source_preset_set", "Apply a native resource preset to all fill sources.",
         {"owner": REF, "preset": TARGET}, ("owner", "preset"), mutates=True),
    spec("painter_source_channels_set", "Set enabled channels on a fill, generator or filter; omitted channels become disabled.",
         {"owner": REF, "channels": NATIVES}, ("owner", "channels"), mutates=True),
    spec("painter_source_describe", "Read a source's native type, resource, parameters, graph inputs/outputs and presets.",
         {"source": REF}, ("source",)),
    spec("painter_source_parameters_get", "Read procedural, vector or font source parameters as native tagged values.",
         {"source": REF}, ("source",)),
    spec("painter_source_parameters_set", "Set procedural parameters or tagged native font/vector parameter objects; plain fields patch existing parameters.",
         {"source": REF, "parameters": OBJECT}, ("source", "parameters"), mutates=True),
    spec("painter_source_properties", "Discover live procedural property values, widgets, ranges, enum labels and property references.",
         {"source": REF}, ("source",)),
    spec("painter_property_get", "Read a native property descriptor or resolve one of its enum labels.",
         {"property": REF, "enum_label": STRING}, ("property",)),
    spec("painter_source_color_get", "Read a uniform source's color with color space.",
         {"source": REF}, ("source",)),
    spec("painter_source_color_set", "Set a uniform source's tagged native Color.",
         {"source": REF, "color": OBJECT}, ("source", "color"), mutates=True),
    spec("painter_source_color_space_get", "Read a bitmap's current and available color spaces.",
         {"source": REF}, ("source",)),
    spec("painter_source_color_space_set", "Override a bitmap's color space with a native enum or OCIO name.",
         {"source": REF, "color_space": NATIVE}, ("source", "color_space"), mutates=True),
    spec("painter_source_color_space_reset", "Restore a bitmap's automatic color space.",
         {"source": REF}, ("source",), mutates=True),
    spec("painter_source_preset_list", "List the procedural source's native presets.",
         {"source": REF}, ("source",)),
    spec("painter_source_preset_apply", "Apply an existing procedural preset by name.",
         {"source": REF, "name": STRING}, ("source", "name"), mutates=True),
    spec("painter_source_resolution_get", "Read procedural source resolution override.",
         {"source": REF}, ("source",)),
    spec("painter_source_resolution_set", "Set a tagged ResolutionOverride or patch its fields.",
         {"source": REF, "resolution": OBJECT}, ("source", "resolution"), mutates=True),
    spec("painter_source_outputs_get", "Read procedural output selection for a single or multiple channel context.",
         {"source": REF, "context": {"type": "string", "enum": ["single", "multiple"]}}, ("source", "context")),
    spec("painter_source_outputs_set", "Set procedural active output, mask output, or channel/output mapping entries. Mapping alone does not enable the owning fill's channels; use painter_source_channels_set explicitly and read the owner active_channels.",
         {"source": REF, "active_output": STRING, "mask_output": STRING, "mapping": OUTPUT_MAPPING}, ("source",), mutates=True),
    spec("painter_source_reference_get", "Read an anchor source's levels, alpha matte and optional single/multiple channel mapping.",
         {"source": REF, "context": {"type": "string", "enum": ["single", "multiple"]}}, ("source",)),
    spec("painter_source_reference_set", "Set anchor source levels, alpha matte, referenced channel or channel mapping entries.",
         {"source": REF, "levels": OBJECT, "alpha_matte": NATIVE,
          "referenced_channel": NATIVE, "mapping": CHANNEL_MAPPING}, ("source",), mutates=True),
    spec("painter_projection_get", "Read a fill layer/effect's projection mode and native parameters.",
         {"node": REF}, ("node",)),
    spec("painter_projection_set", "Set a native projection mode or tagged projection parameters; parameters also choose the native mode.",
         {"node": REF, "mode": NATIVE, "parameters": OBJECT}, ("node",), mutates=True),
    spec("painter_symmetry_get", "Read enabled state and native symmetry parameters for a supported 3D fill projection.",
         {"node": REF}, ("node",)),
    spec("painter_symmetry_set", "Set native symmetry parameters and/or enabled state.",
         {"node": REF, "parameters": OBJECT, "enabled": BOOL}, ("node",), mutates=True),
    spec("painter_resource_search", "Search real Painter resources with native query syntax and return paged resource references.",
         {"query": STRING, **PAGE}, requires_project=False),
    spec("painter_resource_get", "Resolve a resource URL/reference and read parent/children. Internal metadata is included by default; explicitly disable it for identity-only readback.",
         {"resource": TARGET, "include_internal_metadata": BOOL}, ("resource",), requires_project=False),
    spec("painter_resource_import", "Import a disk asset into the project, session or writable shelf using native Usage.",
         {"file_path": STRING, "usage": NATIVE, "target": {"type": "string", "enum": ["project", "session", "shelf"]},
          "shelf": TARGET, "name": STRING, "group": STRING, "uuid": STRING},
         ("file_path", "usage", "target"), mutates=True, requires_project=False),
    spec("painter_resource_preview_set", "Set a resource preview to an image file.",
         {"resource": TARGET, "file_path": STRING}, ("resource", "file_path"), mutates=True, requires_project=False),
    spec("painter_resource_preview_reset", "Restore the default resource preview.",
         {"resource": TARGET}, ("resource",), mutates=True, requires_project=False),
    spec("painter_resource_show", "Highlight resolved resources in Painter's Assets window.",
         {"resources": TARGETS}, ("resources",), requires_project=False),
    spec("painter_project_resources", "List used project resource IDs or outdated old/new version pairs.", {"outdated": BOOL}),
    spec("painter_project_resources_replace", "Replace project resource version pairs atomically using the native compatibility policy.",
         {"replacements": REPLACEMENTS, "allow_parameters_mismatch": BOOL}, ("replacements",), mutates=True),
    spec("painter_resource_reload_start", "Start asynchronous modified-resource reload with a native scope filter and return a job.",
         {"scope": {"type": "string", "enum": ["all", "project", "used_by_project", "session", "resources", "shelves"]},
          "resources": TARGETS, "shelves": TARGETS}, ("scope",), mutates=True, requires_project=False),
    spec("painter_resource_reload_state", "Read whether a native modified-resource reload is running.",
         requires_project=False, busy_safe=True),
    spec("painter_shelves_list", "List real shelves, paths, writability and asynchronous crawling state.", requires_project=False),
    spec("painter_shelf_get", "Resolve a shelf by name/reference and read its lifecycle state.",
         {"shelf": TARGET}, ("shelf",), requires_project=False),
    spec("painter_shelf_add", "Add a native session shelf monitoring a disk folder.",
         {"name": STRING, "path": STRING}, ("name", "path"), mutates=True, requires_project=False),
    spec("painter_shelf_remove", "Remove a shelf created with the Python API; Painter requires the project to be closed.",
         {"shelf": TARGET}, ("shelf",), mutates=True, requires_project=False),
    spec("painter_shelf_resources", "Search resources belonging to one shelf with native query syntax.",
         {"shelf": TARGET, "query": STRING, **PAGE}, ("shelf",), requires_project=False),
    spec("painter_shelves_refresh", "Request native resource discovery on one shelf or all shelves, without waiting for crawling.",
         {"shelf": TARGET}, mutates=True, requires_project=False),
    spec("painter_baking_parameters_get", "Discover common and selected/all map baking properties with live values, enums and metadata.",
         {"texture_set": TARGET, "maps": NATIVES}, ("texture_set",)),
    spec("painter_baking_parameters_set", "Set native common/map baking property values by discovered names or property refs; {enum_label:label} resolves live enum options.",
         {"texture_set": TARGET, "common": OBJECT, "bakers": BAKER_VALUES, "properties": PROPERTY_VALUES}, ("texture_set",), mutates=True),
    spec("painter_baking_selection_get", "Read texture-set, map, UV tile enable states and curvature method.",
         {"texture_set": TARGET}, ("texture_set",)),
    spec("painter_baking_selection_set", "Configure texture-set, map, UV tile enable states and curvature method.",
         {"texture_set": TARGET, "enabled": BOOL, "maps": NATIVES, "uv_tiles": UV_TILES, "curvature_method": NATIVE},
         ("texture_set",), mutates=True),
    spec("painter_baking_links_get", "Read linked baking parameter groups; omit map to query common parameters.",
         {"map": NATIVE, "texture_set": TARGET}),
    spec("painter_baking_links_set", "Link texture sets' common or map-specific baking parameters using an explicit reference texture set.",
         {"texture_sets": TARGETS, "reference": TARGET, "map": NATIVE}, ("texture_sets", "reference"), mutates=True),
    spec("painter_baking_links_unlink", "Unlink all texture sets for common or one map's baking parameters.", {"map": NATIVE}, mutates=True),
    spec("painter_bake_start", "Enable requested maps/UV tiles and launch bake_async without waiting. The job correlates native progress/end, supports cancellation, and reads requested map resource IDs/availability after Painter becomes idle.",
         {"texture_set": TARGET, "maps": {**NATIVES, "minItems": 1}, "uv_tiles": {**UV_TILES, "minItems": 1}},
         ("texture_set",), mutates=True),
]
