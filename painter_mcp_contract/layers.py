"""Typed layer-stack operations shared by the MCP client and Painter host."""

from . import BOOL, REF, STRING, spec


def _object(properties, required=()):
    return {"type": "object", "properties": properties,
            "required": list(required), "additionalProperties": False}


def _array(items, **limits):
    return {"type": "array", "items": items, **limits}


def _enum(path):
    return {"oneOf": [
        {**STRING, "description": "Native " + path + " member; see painter_layer_catalog."},
        _object({"$enum": {"const": path}, "value": STRING}, ("$enum", "value")),
    ]}


def _typed(path, fields=None, required=()):
    return _object({"$type": {"const": path},
                    "fields": _object(fields, required) if fields is not None else {"type": "object"}},
                   ("$type", "fields"))


UNIT = {"type": "number", "minimum": 0, "maximum": 1}
NUMBER = {"type": "number"}
CHANNEL = _enum("textureset.ChannelType")
RESOURCE = {"oneOf": [
    {**STRING, "minLength": 1, "description": "Native resource URL, for example shelf://..."},
    REF,
]}
POSITION = {"oneOf": [
    _object({"where": {"const": "top"}, "stack": REF}, ("where", "stack")),
    _object({"where": {"const": "above"}, "node": REF}, ("where", "node")),
    _object({"where": {"const": "below"}, "node": REF}, ("where", "node")),
    _object({"where": {"const": "inside"}, "node": REF,
             "node_stack": {"enum": ["Substack", "Content", "Mask"]}},
            ("where", "node", "node_stack")),
], "description": "Explicit native InsertPosition. Layers use top/above/below or a group Substack; effects use Content/Mask or effect siblings."}
STACK_QUERY = {"stack": REF, "texture_set": STRING, "stack_name": STRING}
BLEND = _object({"channel": {"oneOf": [CHANNEL, {"type": "null"}]},
                 "opacity": UNIT, "blending_mode": _enum("layerstack.BlendingMode")})
PATCH = {"name": STRING, "visible": BOOL, "collapsed": BOOL,
         "blending": _array(BLEND), "active_channels": _array(CHANNEL, uniqueItems=True)}

_levels_mono = {key: NUMBER for key in ("input_min", "input_max", "gamma", "output_min", "output_max")}
_levels_rgb = {key: _array(NUMBER, minItems=3, maxItems=3) for key in _levels_mono}
_levels_mono["clamp"] = BOOL
_levels_rgb["clamp"] = BOOL
LEVELS = {"oneOf": [_typed("levels.LevelsParamsMono", _levels_mono),
                     _typed("levels.LevelsParamsRGB", _levels_rgb)]}
COLOR = _object({"r": NUMBER, "g": NUMBER, "b": NUMBER,
                 "color_space": {"oneOf": [_enum("colormanagement.GenericColorSpace"),
                                               {"type": "null"}]}}, ("r", "g", "b"))
_compare = {"channel": CHANNEL,
            "left_operand": _enum("layerstack.CompareMaskEffectOperand"),
            "right_operand": _enum("layerstack.CompareMaskEffectOperand"),
            "operation": _enum("layerstack.CompareMaskEffectOperation"),
            "constant": UNIT, "tolerance": UNIT, "hardness": UNIT}
_color_selection = {"id_mask": {"oneOf": [RESOURCE, {"type": "null"}]},
                    "output_value": UNIT, "hardness": UNIT, "tolerance": UNIT,
                    "background_color": _enum("layerstack.ColorSelectionBackgroundColor"),
                    "colors": _array(COLOR)}
EFFECT_PARAMETERS = {"oneOf": [*LEVELS["oneOf"],
    _typed("layerstack.CompareMaskEffectParams", _compare, _compare),
    _typed("layerstack.ColorSelectionEffectParams", _color_selection, _color_selection),
]}
PROJECTION = {"oneOf": [_typed("layerstack." + name) for name in (
    "UVProjectionParams", "TriplanarProjectionParams", "PlanarProjectionParams",
    "SphericalProjectionParams", "CylindricalProjectionParams", "WarpProjectionParams",
    "UVSetToUVSetProjectionParams")],
    "description": "Native dataclass fields and nested $type/$enum values from painter_layer_catalog."}
SYMMETRY = {"oneOf": [_typed("layerstack.MirrorSymmetryParams"),
                       _typed("layerstack.RadialSymmetryParams")]}
GEOMETRY = {"oneOf": [
    _object({"type": {"const": "Mesh"}, "inclusion_list": BOOL,
             "meshes": _array(STRING, uniqueItems=True)}, ("type", "inclusion_list", "meshes")),
    _object({"type": {"const": "UVTile"}, "inclusion_list": BOOL,
             "uv_tiles": _array(_object({"u": {"type": "integer"}, "v": {"type": "integer"}},
                                         ("u", "v")), uniqueItems=True)},
            ("type", "inclusion_list", "uv_tiles")),
]}


TOOLS = [
    spec("painter_layer_catalog", "Discover installed layer/effect enums, native parameter fields, and supported Python insertion operations.",
         requires_project=False),
    spec("painter_layer_tree", "Read ordered nested groups, content effects, mask effects, and UID-based references. Defaults to the active stack.",
         {**STACK_QUERY, "include_properties": BOOL}),
    spec("painter_layer_get", "Read a layer or effect, its UID, relationships, channel properties, native settings and source references.",
         {"node": REF}, ("node",)),
    spec("painter_layer_create", "Insert a real paint/fill/group layer at an explicit position. Returns the new layer reference and subtree.",
         {"kind": {"enum": ["paint", "fill", "group"]}, "position": POSITION,
          "properties": _object(PATCH)}, ("kind", "position"), mutates=True),
    spec("painter_layer_update", "Update a layer/effect name, visibility, group collapse, per-channel blending/opacity or active channels. Mask blending uses null channel. Multi-field failures return applied changes.",
         {"node": REF, "properties": _object(PATCH)}, ("node", "properties"), mutates=True),
    spec("painter_layer_delete", "Detach affected native selection, then delete a layer or effect with its descendants and invalidate their references. Unaffected selected node UIDs are preserved; an unconfirmed selection prevents deletion.",
         {"node": REF}, ("node",), mutates=True),
    spec("painter_layer_selection_get", "Read selected node references and selected layer parts for a stack. Defaults to the active stack.", STACK_QUERY),
    spec("painter_layer_selection_set", "Select native layer/effect references in the active stack; [] clears selection. Optional selection_type selects Content/Mask/GeometryMask/Properties on exactly one layer. Completion requires matching native UID/part readback; rejected native selection returns partial_failure with readable actual state.",
         {"nodes": _array(REF, uniqueItems=True), "selection_type": _enum("layerstack.SelectionType")},
         ("nodes",), mutates=True),
    spec("painter_mask_add", "Add a black or white mask to an unmasked layer; optionally enable/disable it. Existing masks are preserved by rejecting add.",
         {"node": REF, "background": _enum("layerstack.MaskBackground"), "enabled": BOOL},
         ("node", "background"), mutates=True),
    spec("painter_mask_update", "Change an existing layer mask's background or enabled state and return its effects and references.",
         {"node": REF, "background": _enum("layerstack.MaskBackground"), "enabled": BOOL},
         ("node",), mutates=True),
    spec("painter_mask_remove", "Detach selection of the existing mask or its effects before removal; invalidate effect references. An unconfirmed selection prevents removal.",
         {"node": REF}, ("node",), mutates=True),
    spec("painter_geometry_mask_set", "Set geometry masking from an explicit inclusion/exclusion list of mesh names or existing UV tile coordinates.",
         {"node": REF, "parameters": GEOMETRY}, ("node", "parameters"), mutates=True),
    spec("painter_fill_settings_set", "Set native fill projection/symmetry settings. Parameter dataclasses select their associated mode. Symmetry requires a 3D projection.",
         {"node": REF, "projection_mode": _enum("layerstack.ProjectionMode"),
          "projection_parameters": PROJECTION, "symmetry_parameters": SYMMETRY,
          "symmetry_enabled": BOOL}, ("node",), mutates=True),
    spec("painter_effect_create", "Insert a native paint/fill/levels/compare-mask/filter/generator/color-selection/anchor effect at an explicit effect-stack position. Anchors require a name; filter/generator resource is optional.",
         {"kind": {"enum": ["paint", "fill", "levels", "compare_mask", "filter", "generator", "color_selection", "anchor"]},
          "position": POSITION, "name": STRING, "resource": RESOURCE,
          "parameters": EFFECT_PARAMETERS, "affected_channel": CHANNEL,
          "properties": _object(PATCH)}, ("kind", "position"), mutates=True),
    spec("painter_effect_update", "Set real levels/compare-mask/color-selection parameters or filter/generator resource (null removes it), and optional affected/active channels. Returns actual effect/source references.",
         {"node": REF, "parameters": EFFECT_PARAMETERS, "affected_channel": CHANNEL,
          "resource": {"oneOf": [RESOURCE, {"type": "null"}]},
          "active_channels": _array(CHANNEL, uniqueItems=True)}, ("node",), mutates=True),
    spec("painter_smart_material_insert", "Insert a native smart material as a group at an explicit layer position.",
         {"position": POSITION, "resource": RESOURCE}, ("position", "resource"), mutates=True),
    spec("painter_smart_material_create", "Create a native shelf smart material resource from a group; returns its resource reference and URL.",
         {"node": REF, "name": {**STRING, "minLength": 1}}, ("node", "name"), mutates=True),
    spec("painter_smart_material_export", "Export a group as a native smart material with observed output files. Existing files require explicit overwrite.",
         {"node": REF, "name": {**STRING, "minLength": 1}, "path": {**STRING, "minLength": 1}, "overwrite": BOOL},
         ("node", "name", "path"), mutates=True),
    spec("painter_smart_mask_insert", "Insert the real effects of a smart mask into an existing mask stack, returning every inserted effect reference.",
         {"position": POSITION, "resource": RESOURCE}, ("position", "resource"), mutates=True),
    spec("painter_smart_mask_create", "Create a native shelf smart mask resource from a layer's mask stack; returns resource reference and URL.",
         {"node": REF, "name": {**STRING, "minLength": 1}}, ("node", "name"), mutates=True),
    spec("painter_smart_mask_export", "Export a layer's mask stack as a native smart mask with observed output files. Existing files require explicit overwrite.",
         {"node": REF, "name": {**STRING, "minLength": 1}, "path": {**STRING, "minLength": 1}, "overwrite": BOOL},
         ("node", "name", "path"), mutates=True),
    spec("painter_anchor_link", "Bind a real anchor effect as a fill's material or channel/mask source. Optional reference channel mapping, alpha matte and levels use native SourceReference properties.",
         {"node": REF, "anchor": REF, "target": {"enum": ["material", "channel"]},
          "channel": {"oneOf": [CHANNEL, {"type": "null"}]},
          "referenced_channel": CHANNEL,
          "channel_mapping": _array(_object({"channel": CHANNEL, "referenced_channel": CHANNEL},
                                            ("channel", "referenced_channel"))),
          "alpha_matte": _enum("source.AlphaMatte"), "levels": LEVELS},
         ("node", "anchor", "target"), mutates=True),
    spec("painter_layer_instantiate", "Insert a native linked instance of an explicit source layer at an explicit position, using the official Python API. Returns the actual instance and instance_source reference. This is a linked instance, not an independent duplicate. Use the original source rather than an instance as source. Native channel compatibility and cycle limitations apply.",
         {"source": REF, "position": POSITION,
          "properties": _object({"name": STRING, "visible": BOOL, "blending": _array(BLEND)})},
         ("source", "position"), mutates=True),
]
