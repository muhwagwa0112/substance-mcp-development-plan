"""Native Painter assets and nonblocking baking, called on the host main thread."""

import dataclasses
import importlib
import inspect
import threading
import types
import typing

from painter_mcp_contract.assets import TOOLS


_MODULES = ("source", "layerstack", "properties", "resource", "baking",
            "textureset", "colormanagement", "levels")


def _api(name):
    return importlib.import_module("substance_painter." + name)


def _members(cls):
    members = getattr(cls, "__members__", None)
    if members is not None:
        return dict(members)
    return {name: getattr(cls, name) for name in dir(cls)
            if not name.startswith("_") and isinstance(getattr(cls, name), cls)}


def _path(cls):
    for module in _MODULES:
        if getattr(_api(module), cls.__name__, None) is cls:
            return module + "." + cls.__name__
    raise TypeError("No public asset type for " + cls.__name__)


def _wire(ctx, value):
    """Preserve type information, including Color, for lossless client round trips."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return ctx.encode(value)
    if isinstance(value, _api("colormanagement").Color):
        r, g, b = value.value_raw
        return {"$type": "colormanagement.Color", "fields":
                {"r": r, "g": g, "b": b, "color_space": _wire(ctx, value.color_space)}}
    if isinstance(value, dict):
        return {str(key): _wire(ctx, item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_wire(ctx, item) for item in value]
    members = _members(type(value))
    for name, member in members.items():
        if member == value:
            return {"$enum": _path(type(value)), "value": name}
    if dataclasses.is_dataclass(value):
        return {"$type": _path(type(value)), "fields":
                {f.name: _wire(ctx, getattr(value, f.name))
                 for f in dataclasses.fields(value) if f.init and not f.name.startswith("_")}}
    return ctx.encode(value)


def _annotations(cls):
    try:
        return typing.get_type_hints(cls)
    except (NameError, TypeError, AttributeError):
        return getattr(cls, "__annotations__", {})


def _value_class(cls):
    if cls is _api("colormanagement").Color:
        return True
    if not inspect.isclass(cls) or not dataclasses.is_dataclass(cls):
        return False
    # Context objects and native handles must always enter through ctx.refs.
    return all(not field.name.startswith("_") and field.name not in
               {"handle", "material_id", "stack_id"}
               for field in dataclasses.fields(cls) if field.init)


def _coerce(value, annotation):
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin in (typing.Union, types.UnionType):
        if value is None:
            return None
        for item in args:
            if typing.get_origin(item) in (tuple, list) and isinstance(value, (list, tuple)):
                return _coerce(value, item)
    if origin in (tuple, list) and isinstance(value, (tuple, list)):
        items = [_coerce(item, args[0] if len(args) == 2 and args[1] is Ellipsis
                         else args[i] if i < len(args) else typing.Any)
                 for i, item in enumerate(value)]
        return tuple(items) if origin is tuple else items
    return value


def _decode(ctx, value):
    if isinstance(value, list):
        return [_decode(ctx, item) for item in value]
    if not isinstance(value, dict):
        return value
    if "$type" in value:
        path = value["$type"]
        module, separator, name = path.partition(".")
        if not separator or module not in _MODULES or name.startswith("_") or not name.isidentifier():
            raise ValueError("Use a public asset type from painter_assets_catalog")
        cls = getattr(_api(module), name, None)
        fields = value.get("fields", {})
        if not isinstance(fields, dict):
            raise ValueError("Native fields must be an object")
        decoded = {key: _decode(ctx, item) for key, item in fields.items()}
        if cls is _api("colormanagement").Color:
            if set(decoded) - {"r", "g", "b", "color_space"}:
                raise ValueError("Color fields are r, g, b and color_space")
            return cls(**decoded)
        if not _value_class(cls):
            raise ValueError("Only native parameter dataclasses and Color may be constructed")
        annotations = _annotations(cls)
        decoded = {key: _coerce(item, annotations.get(key)) for key, item in decoded.items()}
        return ctx.decode({"$type": path, "fields": decoded})
    if "$enum" in value:
        return ctx.decode(value)
    return {key: _decode(ctx, item) for key, item in value.items()}


def _enum(ctx, path, value):
    cls = getattr(_api(path.split(".")[0]), path.split(".")[1])
    result = ctx.enum(path, value) if isinstance(value, str) else _decode(ctx, value)
    if not isinstance(result, cls):
        raise TypeError("Expected " + path)
    return result


def _resolve(ctx, ref, expected):
    obj = ctx.refs.resolve(ref)
    if not isinstance(obj, expected):
        raise TypeError("Reference has the wrong native object type")
    return obj


def _source(ctx, ref, cls=None):
    return _resolve(ctx, ref, cls or typing.get_args(_api("source").Source))


def _source_ref(ctx, source):
    if source is None:
        return None
    return {"ref": ctx.refs.put(source, "source", key=source.uid()),
            "type": _path(type(source))}


def _fill(ctx, ref):
    layerstack = _api("layerstack")
    return _resolve(ctx, ref, (layerstack.FillLayerNode, layerstack.FillEffectNode))


def _id(ctx, value):
    resource = _api("resource")
    if isinstance(value, str):
        return resource.ResourceID.from_url(value)
    obj = ctx.refs.resolve(value) if isinstance(value, dict) and "handle" in value else _decode(ctx, value)
    if isinstance(obj, resource.Resource):
        return obj.identifier()
    if isinstance(obj, resource.ResourceID):
        return obj
    raise TypeError("Expected a resource URL, ResourceID or resource reference")


def _resource(ctx, value):
    resource = _api("resource")
    if isinstance(value, dict) and "handle" in value:
        obj = ctx.refs.resolve(value)
        if isinstance(obj, resource.Resource):
            return obj
    matches = resource.Resource.retrieve(_id(ctx, value))
    if not matches:
        raise ValueError("Resource not found")
    return matches[0]


def _shelf(ctx, value):
    resource = _api("resource")
    if isinstance(value, dict):
        return _resolve(ctx, value, resource.Shelf)
    for shelf in resource.Shelves.all():
        if shelf.name() == value:
            return shelf
    raise ValueError("Shelf not found: " + str(value))


def _texture_set(ctx, value):
    cls = _api("textureset").TextureSet
    return cls.from_name(value) if isinstance(value, str) else _resolve(ctx, value, cls)


def _ts_ref(ctx, texture_set):
    from ..codec import texture_set_name
    return {"ref": ctx.refs.put(texture_set, "texture_set", key=texture_set.material_id),
            "name": texture_set_name(texture_set)}


def _record(ctx, value, current=None, allowed=None):
    if isinstance(value, dict) and "$type" not in value:
        if current is None or not dataclasses.is_dataclass(current):
            raise ValueError("Supply a tagged native parameter object")
        names = {f.name for f in dataclasses.fields(current) if f.init and not f.name.startswith("_")}
        if set(value) - names:
            raise ValueError("Unknown parameter fields: " + ", ".join(sorted(set(value) - names)))
        annotations = _annotations(type(current))
        changes = {}
        for name, item in value.items():
            previous = getattr(current, name)
            changes[name] = (_record(ctx, item, previous) if dataclasses.is_dataclass(previous)
                             and isinstance(item, dict) and "$type" not in item
                             else _coerce(_decode(ctx, item), annotations.get(name)))
        result = dataclasses.replace(current, **changes)
    else:
        result = _decode(ctx, value)
    if allowed is not None and not isinstance(result, allowed):
        raise TypeError("Wrong native parameter object type")
    return result


def _property_value(ctx, prop, value):
    if isinstance(value, dict) and set(value) == {"enum_label"}:
        return prop.enum_value(value["enum_label"])
    decoded = _decode(ctx, value)
    if isinstance(decoded, list):
        decoded = tuple(decoded)
    # Painter's procedural boolean widgets use integer PropertyValues.
    if isinstance(decoded, bool) and type(prop.value()) is int:
        return int(decoded)
    return decoded


def _property_data(ctx, prop):
    return {"ref": ctx.refs.put(prop, "property"), "name": prop.name(),
            "short_name": prop.short_name(), "label": prop.label(),
            "value": _wire(ctx, prop.value()), "widget_type": prop.widget_type(),
            "enum_values": prop.enum_values(), "metadata": _wire(ctx, prop.properties())}


def _property_map(ctx, properties):
    return {name: _property_data(ctx, prop) for name, prop in properties.items()}


def _assets_catalog(ctx, args):
    modules = args.get("modules", _MODULES)
    if any(module not in _MODULES for module in modules):
        raise ValueError("Unknown asset module")
    catalog = {}
    for module in modules:
        native = _api(module)
        for name in dir(native):
            if name.startswith("_"):
                continue
            obj = getattr(native, name)
            path = module + "." + name
            if typing.get_origin(obj) in (typing.Union, types.UnionType):
                catalog[path] = {"kind": "union", "types": [str(item) for item in typing.get_args(obj)]}
                continue
            if not inspect.isclass(obj) or not obj.__module__.startswith(("substance_painter", "_substance_painter")):
                continue
            members = _members(obj)
            if members:
                catalog[path] = {"kind": "enum", "members": [
                    {"name": member, "value": {"$enum": path, "value": member}} for member in members]}
                continue
            item = {"kind": "type", "properties": [], "methods": []}
            for attribute in dir(obj):
                if attribute.startswith("_"):
                    continue
                member = inspect.getattr_static(obj, attribute)
                if isinstance(member, property):
                    item["properties"].append({"name": attribute, "writable": member.fset is not None})
                elif callable(getattr(obj, attribute)):
                    try:
                        signature = str(inspect.signature(getattr(obj, attribute)))
                    except (TypeError, ValueError):
                        signature = None
                    item["methods"].append({"name": attribute, "signature": signature})
            if dataclasses.is_dataclass(obj):
                item["fields"] = [{"name": f.name, "type": str(f.type),
                                   "required": f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING}
                                  for f in dataclasses.fields(obj) if f.init and not f.name.startswith("_")]
            try:
                item["constructor"] = str(inspect.signature(obj))
            except (TypeError, ValueError):
                item["constructor"] = None
            item["value_constructible"] = _value_class(obj)
            catalog[path] = item
    return {"types": catalog, "runtime_state": "implemented_unverified"}


def _owner(ctx, args):
    layerstack = _api("layerstack")
    return _resolve(ctx, args["owner"], (layerstack.Node, _api("source").SourceSubstance))


def _selector(ctx, owner, args):
    source = _api("source")
    if isinstance(owner, source.SourceSubstance):
        if "channel" in args or "material" in args:
            raise ValueError("Substance inputs use input, not channel/material")
        identifier = args.get("input")
        if identifier not in owner.image_inputs:
            raise ValueError("Choose an existing Substance image input")
        return "input", identifier
    if isinstance(owner, source.SourceEditorMixin):
        if "input" in args:
            raise ValueError("Fill sources use channel or material")
        material = args.get("material", owner.source_mode == source.SourceMode.Material)
        if material:
            if "channel" in args:
                raise ValueError("Material sources do not accept a channel")
            return "material", None
        return "channel", (_enum(ctx, "textureset.ChannelType", args["channel"])
                            if args.get("channel") is not None else None)
    layerstack = _api("layerstack")
    if isinstance(owner, (layerstack.GeneratorEffectNode, layerstack.FilterEffectNode)):
        if any(name in args for name in ("channel", "input", "material")):
            raise ValueError("Generator/filter sources have no selector")
        return "effect", None
    raise TypeError("This layer/effect has no editable sources")


def _source_value(ctx, value):
    if isinstance(value, str):
        return _id(ctx, value)
    if isinstance(value, dict) and "handle" in value:
        obj = ctx.refs.resolve(value)
        if isinstance(obj, _api("resource").Resource):
            return obj.identifier()
    else:
        obj = _decode(ctx, value)
    if not isinstance(obj, (_api("resource").ResourceID, _api("colormanagement").Color,
                            _api("layerstack").AnchorPointEffectNode)):
        raise TypeError("Source value must be a resource, Color or anchor reference")
    return obj


def _source_get(ctx, args):
    owner = _owner(ctx, args)
    kind, selector = _selector(ctx, owner, args)
    result = (owner.get_material_source() if kind == "material" else
              owner.get_source() if kind == "effect" else owner.get_source(selector))
    return _source_ref(ctx, result)


def _source_set(ctx, args):
    owner = _owner(ctx, args)
    kind, selector = _selector(ctx, owner, args)
    value = _source_value(ctx, args["value"])
    if kind in ("material", "effect") and isinstance(value, _api("colormanagement").Color):
        raise TypeError("Material and effect sources require a resource or supported anchor")
    if kind == "effect" and not isinstance(value, _api("resource").ResourceID):
        raise TypeError("Generator/filter sources require a ResourceID")
    result = (owner.set_material_source(value) if kind == "material" else
              owner.set_source(value) if kind == "effect" else owner.set_source(selector, value))
    ctx.bump()
    return _source_ref(ctx, result)


def _source_reset(ctx, args):
    owner = _owner(ctx, args)
    kind, selector = _selector(ctx, owner, args)
    if kind == "effect":
        raise ValueError("Use painter_source_remove for generator/filter sources")
    if kind == "material":
        owner.reset_material_source()
    else:
        owner.reset_source(selector)
    ctx.bump()
    return {"reset": True}


def _source_remove(ctx, args):
    owner = _owner(ctx, args)
    kind, selector = _selector(ctx, owner, args)
    if kind == "input":
        owner.remove_source(selector)
    elif kind == "effect":
        owner.remove_source()
    else:
        raise ValueError("Use painter_source_reset for fills")
    ctx.bump()
    return {"removed": True}


def _source_preset_set(ctx, args):
    owner = _fill(ctx, args["owner"])
    owner.set_sources_from_preset(_id(ctx, args["preset"]))
    ctx.bump()
    return {"applied": True}


def _source_channels_set(ctx, args):
    owner = _owner(ctx, args)
    if not isinstance(owner, _api("source").ActiveChannelsMixin):
        raise TypeError("This owner has no active channel selection")
    owner.active_channels = {_enum(ctx, "textureset.ChannelType", value) for value in args["channels"]}
    ctx.bump()
    return {"active_channels": _wire(ctx, owner.active_channels)}


def _source_describe(ctx, args):
    source = _source(ctx, args["source"])
    native = _api("source")
    result = _source_ref(ctx, source)
    if isinstance(source, native.SourceUniformColor):
        result["color"] = _wire(ctx, source.get_color())
    elif isinstance(source, native.SourceReference):
        anchor = source.anchor
        result.update(alpha_matte=_wire(ctx, source.alpha_matte), levels=_wire(ctx, source.get_levels()),
                      anchor=ctx.refs.put(anchor, "node", key=anchor.uid()) if anchor else None)
    else:
        result["resource_url"] = source.resource_id.url()
        if isinstance(source, native.SourceBitmap):
            result.update(color_space=_wire(ctx, source.get_color_space()),
                          available_color_spaces=_wire(ctx, source.list_available_color_spaces()))
        else:
            result["parameters"] = _wire(ctx, source.get_parameters())
            if isinstance(source, native.SourceSubstance):
                result.update(image_inputs=source.image_inputs, image_outputs=source.image_outputs,
                              presets=source.get_preset_list())
    return result


def _parameter_source(ctx, ref):
    source = _api("source")
    return _source(ctx, ref, (source.SourceSubstance, source.SourceFont, source.SourceVectorial))


def _source_parameters_get(ctx, args):
    return {"parameters": _wire(ctx, _parameter_source(ctx, args["source"]).get_parameters())}


def _source_parameters_set(ctx, args):
    source = _parameter_source(ctx, args["source"])
    if isinstance(source, _api("source").SourceSubstance):
        properties = source.get_properties()
        unknown = set(args["parameters"]) - set(properties)
        if unknown:
            raise ValueError("Unknown procedural properties: " + ", ".join(sorted(unknown)))
        values = {key: _property_value(ctx, properties[key], value) for key, value in args["parameters"].items()}
    else:
        current = source.get_parameters()
        values = _record(ctx, args["parameters"], current, type(current))
    source.set_parameters(values)
    ctx.bump()
    return {"parameters": _wire(ctx, source.get_parameters())}


def _source_properties(ctx, args):
    source = _source(ctx, args["source"], _api("source").SourceSubstance)
    return {"properties": _property_map(ctx, source.get_properties())}


def _property_get(ctx, args):
    prop = _resolve(ctx, args["property"], _api("properties").Property)
    return {"value": prop.enum_value(args["enum_label"])} if "enum_label" in args else _property_data(ctx, prop)


def _source_color_get(ctx, args):
    return {"color": _wire(ctx, _source(ctx, args["source"], _api("source").SourceUniformColor).get_color())}


def _source_color_set(ctx, args):
    source = _source(ctx, args["source"], _api("source").SourceUniformColor)
    color = _decode(ctx, args["color"])
    if not isinstance(color, _api("colormanagement").Color):
        raise TypeError("Expected a tagged colormanagement.Color")
    source.set_color(color)
    ctx.bump()
    return {"color": _wire(ctx, source.get_color())}


def _source_color_space_get(ctx, args):
    source = _source(ctx, args["source"], _api("source").SourceBitmap)
    return {"color_space": _wire(ctx, source.get_color_space()),
            "available": _wire(ctx, source.list_available_color_spaces())}


def _source_color_space_set(ctx, args):
    source = _source(ctx, args["source"], _api("source").SourceBitmap)
    source.set_color_space(_decode(ctx, args["color_space"]))
    ctx.bump()
    return {"color_space": _wire(ctx, source.get_color_space())}


def _source_color_space_reset(ctx, args):
    source = _source(ctx, args["source"], _api("source").SourceBitmap)
    source.reset_color_space()
    ctx.bump()
    return {"color_space": _wire(ctx, source.get_color_space())}


def _source_preset_list(ctx, args):
    return {"presets": _source(ctx, args["source"], _api("source").SourceSubstance).get_preset_list()}


def _source_preset_apply(ctx, args):
    source = _source(ctx, args["source"], _api("source").SourceSubstance)
    if args["name"] not in source.get_preset_list():
        raise ValueError("Preset not found")
    source.apply_preset(args["name"])
    ctx.bump()
    return {"parameters": _wire(ctx, source.get_parameters())}


def _source_resolution_get(ctx, args):
    return {"resolution": _wire(ctx, _source(ctx, args["source"], _api("source").SourceSubstance).resolution)}


def _source_resolution_set(ctx, args):
    source = _source(ctx, args["source"], _api("source").SourceSubstance)
    source.resolution = _record(ctx, args["resolution"], source.resolution, _api("source").ResolutionOverride)
    ctx.bump()
    return {"resolution": _wire(ctx, source.resolution)}


def _mapping(ctx, mapping):
    return [{"channel": _wire(ctx, channel), "value": _wire(ctx, mapping[channel])} for channel in mapping]


def _source_outputs_get(ctx, args):
    source = _source(ctx, args["source"], _api("source").SourceSubstance)
    if args["context"] == "single":
        return {"active_output": source.active_output, "image_outputs": source.image_outputs}
    return {"mapping": _mapping(ctx, source.output_mapping), "mask_output": source.mask_output,
            "image_outputs": source.image_outputs}


def _source_outputs_set(ctx, args):
    source = _source(ctx, args["source"], _api("source").SourceSubstance)
    if not any(key in args for key in ("active_output", "mask_output", "mapping")):
        raise ValueError("Supply an output selection")
    if "active_output" in args and ("mask_output" in args or "mapping" in args):
        raise ValueError("Choose single or multiple channel output selection")
    outputs = source.image_outputs
    updates = []
    mapping = source.output_mapping if "mapping" in args else None
    for entry in args.get("mapping", []):
        channel = _enum(ctx, "textureset.ChannelType", entry["channel"])
        # The public OutputMapping.__setitem__ creates a channel mapping.
        # A missing automatic/usage-derived entry must not prevent assigning
        # an explicit, existing procedural output to a native ChannelType.
        if entry["value"] not in outputs:
            raise ValueError("Unknown image output")
        updates.append((channel, entry["value"]))
    for key in ("active_output", "mask_output"):
        if key in args and args[key] not in outputs:
            raise ValueError("Unknown image output")
    for channel, value in updates:
        mapping[channel] = value
        ctx.bump()
    for key in ("active_output", "mask_output"):
        if key in args:
            setattr(source, key, args[key])
            ctx.bump()
    readback = {}
    if "mapping" in args:
        readback["mapping"] = _mapping(ctx, source.output_mapping)
    for key in ("active_output", "mask_output"):
        if key in args:
            readback[key] = getattr(source, key)
    return {"updated": True, **readback}


def _source_reference_get(ctx, args):
    source = _source(ctx, args["source"], _api("source").SourceReference)
    anchor = source.anchor
    result = {"anchor": ctx.refs.put(anchor, "node", key=anchor.uid()) if anchor else None,
              "alpha_matte": _wire(ctx, source.alpha_matte), "levels": _wire(ctx, source.get_levels())}
    if args.get("context") == "single":
        result["referenced_channel"] = _wire(ctx, source.referenced_channel)
    elif args.get("context") == "multiple":
        result["mapping"] = _mapping(ctx, source.channel_mapping)
    return result


def _source_reference_set(ctx, args):
    source = _source(ctx, args["source"], _api("source").SourceReference)
    if not any(key in args for key in ("levels", "alpha_matte", "referenced_channel", "mapping")):
        raise ValueError("Supply reference parameters")
    if "referenced_channel" in args and "mapping" in args:
        raise ValueError("Choose single or multiple channel mapping")
    levels = _record(ctx, args["levels"], source.get_levels(), typing.get_args(_api("levels").LevelsParams)) if "levels" in args else None
    alpha = _enum(ctx, "source.AlphaMatte", args["alpha_matte"]) if "alpha_matte" in args else None
    channel = _enum(ctx, "textureset.ChannelType", args["referenced_channel"]) if "referenced_channel" in args else None
    mapping = source.channel_mapping if "mapping" in args else None
    updates = [(_enum(ctx, "textureset.ChannelType", entry["channel"]),
                _enum(ctx, "textureset.ChannelType", entry["value"])) for entry in args.get("mapping", [])]
    if mapping is not None and any(key not in mapping for key, _ in updates):
        raise ValueError("Unknown channel mapping key")
    if levels is not None:
        source.set_levels(levels)
        ctx.bump()
    for key, value in (("alpha_matte", alpha), ("referenced_channel", channel)):
        if value is not None:
            setattr(source, key, value)
            ctx.bump()
    for key, value in updates:
        mapping[key] = value
        ctx.bump()
    return {"updated": True}


def _projection_get(ctx, args):
    node = _fill(ctx, args["node"])
    return {"mode": _wire(ctx, node.get_projection_mode()), "parameters": _wire(ctx, node.get_projection_parameters())}


def _projection_set(ctx, args):
    node = _fill(ctx, args["node"])
    if ("mode" in args) == ("parameters" in args):
        raise ValueError("Supply exactly one of mode or parameters; native parameters select their mode")
    if "parameters" in args:
        params = _record(ctx, args["parameters"], node.get_projection_parameters(), typing.get_args(_api("layerstack").ProjectionParams))
        node.set_projection_parameters(params)
    else:
        node.set_projection_mode(_enum(ctx, "layerstack.ProjectionMode", args["mode"]))
    ctx.bump()
    return _projection_get(ctx, args)


def _symmetry_get(ctx, args):
    node = _fill(ctx, args["node"])
    return {"enabled": node.is_symmetry_enabled(), "parameters": _wire(ctx, node.get_symmetry_parameters())}


def _symmetry_set(ctx, args):
    node = _fill(ctx, args["node"])
    if not any(key in args for key in ("parameters", "enabled")):
        raise ValueError("Supply parameters or enabled")
    if "parameters" in args:
        node.set_symmetry_parameters(_record(ctx, args["parameters"], node.get_symmetry_parameters(), typing.get_args(_api("layerstack").SymmetryParams)))
        ctx.bump()
    if "enabled" in args:
        node.set_symmetry_enabled(args["enabled"])
        ctx.bump()
    return _symmetry_get(ctx, args)


def _resource_summary(ctx, resource):
    identifier = resource.identifier()
    return {"ref": ctx.refs.put(resource, "resource", key=identifier.url()),
            "url": identifier.url(), "identifier": _wire(ctx, identifier),
            "name": resource.gui_name(), "type": _wire(ctx, resource.type()),
            "usages": _wire(ctx, resource.usages()), "location": _wire(ctx, resource.location()),
            "category": resource.category(), "tags": resource.tags()}


def _resource_page(ctx, resources, args):
    offset, limit = args.get("offset", 0), args.get("limit", 100)
    if not isinstance(offset, int) or offset < 0 or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("Invalid resource page")
    return {"resources": [_resource_summary(ctx, item) for item in resources[offset:offset + limit]],
            "total": len(resources), "offset": offset, "limit": limit}


def _resource_search(ctx, args):
    return _resource_page(ctx, _api("resource").search(args.get("query", "")), args)


def _resource_get(ctx, args):
    resource = _resource(ctx, args["resource"])
    result = _resource_summary(ctx, resource)
    parent = resource.parent()
    include_metadata = args.get("include_internal_metadata", True)
    result.update(metadata=_wire(ctx, resource.internal_properties()) if include_metadata else None,
                  metadata_state="native" if include_metadata else "not_requested",
                  parent=_resource_summary(ctx, parent) if parent else None,
                  children=[_resource_summary(ctx, item) for item in resource.children()])
    return result


def _resource_import(ctx, args):
    resource = _api("resource")
    usage = _enum(ctx, "resource.Usage", args["usage"])
    target = args["target"]
    options = {name: args[name] for name in ("name", "group") if name in args}
    if target != "shelf" and ("shelf" in args or "uuid" in args):
        raise ValueError("shelf and uuid are only valid for shelf imports")
    if target == "project":
        ctx.require_project()
        imported = resource.import_project_resource(args["file_path"], usage, **options)
    elif target == "session":
        imported = resource.import_session_resource(args["file_path"], usage, **options)
    elif target == "shelf":
        shelf = _shelf(ctx, args["shelf"])
        if not shelf.can_import_resources():
            raise ValueError("Shelf is read-only")
        if "uuid" in args:
            options["uuid"] = args["uuid"]
        imported = shelf.import_resource(args["file_path"], usage, **options)
    else:
        raise ValueError("Unknown import target")
    ctx.bump()
    return _resource_summary(ctx, imported)


def _resource_preview_set(ctx, args):
    resource = _resource(ctx, args["resource"])
    resource.set_custom_preview(args["file_path"])
    ctx.bump()
    return _resource_summary(ctx, resource)


def _resource_preview_reset(ctx, args):
    resource = _resource(ctx, args["resource"])
    resource.reset_preview()
    ctx.bump()
    return _resource_summary(ctx, resource)


def _resource_show(ctx, args):
    resources = [_resource(ctx, value) for value in args["resources"]]
    _api("resource").show_resources_in_ui(resources)
    return {"shown": len(resources)}


def _project_resources(ctx, args):
    resource = _api("resource")
    if args.get("outdated", False):
        return {"replacements": [{"old": old.url(), "new": new.url()}
                                 for old, new in resource.list_project_outdated_resources().items()]}
    return {"resources": [_wire(ctx, identifier) for identifier in resource.list_project_resources()]}


def _project_resources_replace(ctx, args):
    replacements = {}
    for pair in args["replacements"]:
        old, new = _id(ctx, pair["old"]), _id(ctx, pair["new"])
        if old in replacements:
            raise ValueError("Duplicate old resource identifier")
        replacements[old] = new
    resource = _api("resource")
    result = resource.replace_project_resources(replacements, args.get("allow_parameters_mismatch", False))
    data = {"native_status": _wire(ctx, result.status), "errors": [
        {"old": error.old_resource_id.url(), "new": error.new_resource_id.url(), "details": error.details}
        for error in result.errors]}
    if result.status != resource.UpdateProjectStatus.SUCCESS:
        return {"status": "partial_failure", "data": data}
    if replacements:
        ctx.bump()
    return data


def _shelf_summary(ctx, shelf):
    return {"ref": ctx.refs.put(shelf, "shelf", key=shelf.name()), "name": shelf.name(),
            "path": shelf.path(), "can_import_resources": shelf.can_import_resources(),
            "is_crawling": shelf.is_crawling()}


def _shelves_list(ctx, args):
    resource = _api("resource")
    return {"shelves": [_shelf_summary(ctx, shelf) for shelf in resource.Shelves.all()],
            "user_shelf": resource.Shelves.user_shelf().name(),
            "application_shelf": resource.Shelves.application_shelf().name()}


def _shelf_get(ctx, args):
    return _shelf_summary(ctx, _shelf(ctx, args["shelf"]))


def _shelf_add(ctx, args):
    shelf = _api("resource").Shelves.add(args["name"], args["path"])
    ctx.bump()
    return _shelf_summary(ctx, shelf)


def _shelf_remove(ctx, args):
    if _api("project").is_open():
        raise ValueError("Close the project before removing a Python-created shelf")
    shelf = _shelf(ctx, args["shelf"])
    name = shelf.name()
    _api("resource").Shelves.remove(name)
    if isinstance(args["shelf"], dict):
        ctx.refs.remove(args["shelf"])
    ctx.bump()
    return {"removed": name}


def _shelf_resources(ctx, args):
    return _resource_page(ctx, _shelf(ctx, args["shelf"]).resources(args.get("query", "")), args)


def _shelves_refresh(ctx, args):
    if "shelf" in args:
        shelf = _shelf(ctx, args["shelf"])
        shelf.refresh()
        ctx.bump()
        return {"refresh_requested": True, "shelf": _shelf_summary(ctx, shelf)}
    _api("resource").Shelves.refresh_all()
    ctx.bump()
    return {"refresh_requested": True, "shelves": _shelves_list(ctx, {})["shelves"]}


def _resource_reload_state(ctx, args):
    return {"running": _api("resource").is_reload_modified_resources_running()}


def _reload_filter(ctx, args):
    resource = _api("resource")
    scope = args["scope"]
    if "resources" in args and scope != "resources" or "shelves" in args and scope != "shelves":
        raise ValueError("Resource/shelf selections must match the reload scope")
    if scope in ("project", "used_by_project"):
        ctx.require_project()
    factories = {"all": resource.AllResourcesFilter, "project": resource.ProjectFilter,
                 "used_by_project": resource.ResourcesUsedByProjectFilter, "session": resource.SessionFilter}
    if scope in factories:
        return factories[scope]()
    if scope == "resources":
        identifiers = [_id(ctx, value) for value in args["resources"]]
        if not identifiers:
            raise ValueError("Choose at least one resource")
        return resource.ResourcesListFilter(identifiers)
    if scope == "shelves":
        shelves = [_shelf(ctx, value) for value in args["shelves"]]
        if not shelves:
            raise ValueError("Choose at least one shelf")
        return resource.ShelvesListFilter(shelves)
    raise ValueError("Unknown resource reload scope")


def _disconnect_all(callbacks):
    errors = []
    while callbacks:
        try:
            callbacks.pop()()
        except Exception as exc:
            errors.append(str(exc))
    if errors:
        raise RuntimeError("Event cleanup failed: " + "; ".join(errors))


def _resource_reload_start(ctx, args):
    resource = _api("resource")
    if resource.is_reload_modified_resources_running():
        raise RuntimeError("Painter already has a resource reload running")
    resource_filter = _reload_filter(ctx, args)
    job = ctx.jobs.create("resource_reload", operation="painter_resource_reload")
    subscriptions = []
    state = {"launching": True, "accepted": False, "closed": False, "pending": []}

    def cleanup():
        state["closed"] = True
        state["pending"].clear()
        _disconnect_all(subscriptions)

    def ended(evt):
        if state["closed"] or evt.filter != resource_filter:
            return
        if state["launching"]:
            state["pending"].append(evt)
            return
        if not state["accepted"]:
            return
        data = {"reloaded_resources": [{"old": item.old_resource_id.url(), "new": item.new_resource_id.url()}
                                      for item in evt.reloaded_resources],
                "resource_errors": [{"resource": item.resource_id.url(), "message": item.error_msg}
                                    for item in evt.resource_errors]}
        if evt.resource_errors:
            job.fail("resource_reload_partial_failure", "Some resources could not be reloaded", data)
        else:
            job.succeed(data)

    job.add_cleanup(cleanup)
    job.start()
    try:
        subscriptions.append(ctx.events.bind(_api("event").ReloadResourcesEnded, ended))
        state["accepted"] = resource.reload_modified_resources_async(resource_filter)
        state["launching"] = False
        if not state["accepted"]:
            job.fail("resource_reload_busy", "Native resource reload did not start")
        else:
            pending, state["pending"] = state["pending"], []
            for evt in pending:
                ended(evt)
    except Exception as exc:
        state["launching"] = False
        job.fail("resource_reload_failed", str(exc))
    return job.accepted({"scope": args["scope"], "cancellable": False})


def _baking_params(ctx, value):
    return _api("baking").BakingParameters.from_texture_set(_texture_set(ctx, value))


def _map_usages(ctx, values):
    return [_enum(ctx, "textureset.MeshMapUsage", value) for value in values]


def _baking_parameters_get(ctx, args):
    parameters = _baking_params(ctx, args["texture_set"])
    usages = _map_usages(ctx, args["maps"]) if "maps" in args else list(_members(_api("textureset").MeshMapUsage).values())
    return {"texture_set": _ts_ref(ctx, parameters.texture_set()),
            "common": _property_map(ctx, parameters.common()), "bakers": [
                {"map": _wire(ctx, usage), "properties": _property_map(ctx, parameters.baker(usage))}
                for usage in dict.fromkeys(usages)]}


def _baking_parameters_set(ctx, args):
    parameters = _baking_params(ctx, args["texture_set"])
    values = {}

    def add(properties, updates):
        unknown = set(updates) - set(properties)
        if unknown:
            raise ValueError("Unknown baking properties: " + ", ".join(sorted(unknown)))
        for name, value in updates.items():
            prop = properties[name]
            if prop in values:
                raise ValueError("Duplicate baking property assignment")
            values[prop] = _property_value(ctx, prop, value)

    add(parameters.common(), args.get("common", {}))
    for entry in args.get("bakers", []):
        add(parameters.baker(_enum(ctx, "textureset.MeshMapUsage", entry["map"])), entry["values"])
    # Explicit property refs must belong to this texture set's baking parameters.
    allowed = list(parameters.common().values())
    if args.get("properties"):
        for usage in dict.fromkeys(_members(_api("textureset").MeshMapUsage).values()):
            allowed.extend(parameters.baker(usage).values())
    for entry in args.get("properties", []):
        prop = _resolve(ctx, entry["property"], _api("properties").Property)
        if prop not in allowed:
            raise ValueError("Property does not belong to this texture set's baking parameters")
        if prop in values:
            raise ValueError("Duplicate baking property assignment")
        values[prop] = _property_value(ctx, prop, entry["value"])
    if not values:
        raise ValueError("Supply at least one baking property")
    _api("baking").BakingParameters.set(values)
    ctx.bump()
    return {"properties": [_property_data(ctx, prop) for prop in values]}


def _uv_tiles(ctx, texture_set, values):
    tiles = []
    available = texture_set.all_uv_tiles()
    coordinates = {(tile.u, tile.v) for tile in available}
    for value in values:
        if isinstance(value, dict) and "handle" in value:
            tile = _resolve(ctx, value, _api("textureset").UVTile)
            if tile not in available:
                raise ValueError("UV tile reference does not belong to this texture set")
        elif isinstance(value, (tuple, list)) and len(value) == 2:
            tile = texture_set.uv_tile(*value)
        elif isinstance(value, dict) and set(value) == {"u", "v"}:
            tile = texture_set.uv_tile(value["u"], value["v"])
        else:
            raise TypeError("UV tiles use refs, [u,v] or {u,v}")
        if (tile.u, tile.v) not in coordinates:
            raise ValueError("UV tile does not exist in this texture set")
        tiles.append(tile)
    return tiles


def _selection_data(ctx, parameters):
    return {"texture_set": _ts_ref(ctx, parameters.texture_set()), "enabled": parameters.is_textureset_enabled(),
            "maps": _wire(ctx, parameters.get_enabled_bakers()),
            "uv_tiles": [[tile.u, tile.v] for tile in parameters.get_enabled_uv_tiles()],
            "curvature_method": _wire(ctx, parameters.get_curvature_method())}


def _baking_selection_get(ctx, args):
    return _selection_data(ctx, _baking_params(ctx, args["texture_set"]))


def _baking_selection_set(ctx, args):
    parameters = _baking_params(ctx, args["texture_set"])
    if not any(key in args for key in ("enabled", "maps", "uv_tiles", "curvature_method")):
        raise ValueError("Supply at least one baking selection setting")
    maps = _map_usages(ctx, args["maps"]) if "maps" in args else None
    tiles = _uv_tiles(ctx, parameters.texture_set(), args["uv_tiles"]) if "uv_tiles" in args else None
    curvature = _enum(ctx, "baking.CurvatureMethod", args["curvature_method"]) if "curvature_method" in args else None
    if "enabled" in args:
        parameters.set_textureset_enabled(args["enabled"])
        ctx.bump()
    if maps is not None:
        parameters.set_enabled_bakers(maps)
        ctx.bump()
    if tiles is not None:
        parameters.set_enabled_uv_tiles(tiles)
        ctx.bump()
    if curvature is not None:
        parameters.set_curvature_method(curvature)
        ctx.bump()
    return _selection_data(ctx, parameters)


def _baking_links_get(ctx, args):
    baking = _api("baking")
    usage = _enum(ctx, "textureset.MeshMapUsage", args["map"]) if "map" in args else None
    if "texture_set" in args:
        texture_set = _texture_set(ctx, args["texture_set"])
        linked = (baking.get_linked_texture_sets(texture_set, usage) if usage is not None
                  else baking.get_linked_texture_sets_common_parameters(texture_set))
    else:
        linked = baking.get_link_group(usage) if usage is not None else baking.get_link_group_common_parameters()
    return {"texture_sets": [_ts_ref(ctx, item) for item in linked], "map": _wire(ctx, usage)}


def _baking_links_set(ctx, args):
    baking = _api("baking")
    group = [_texture_set(ctx, value) for value in args["texture_sets"]]
    reference = _texture_set(ctx, args["reference"])
    if not group or reference.material_id not in {item.material_id for item in group}:
        raise ValueError("The reference texture set must be in a nonempty group")
    if "map" in args:
        baking.set_linked_group(group, reference, _enum(ctx, "textureset.MeshMapUsage", args["map"]))
    else:
        baking.set_linked_group_common_parameters(group, reference)
    ctx.bump()
    return {"texture_sets": [_ts_ref(ctx, item) for item in group], "reference": _ts_ref(ctx, reference)}


def _baking_links_unlink(ctx, args):
    baking = _api("baking")
    if "map" in args:
        baking.unlink_all(_enum(ctx, "textureset.MeshMapUsage", args["map"]))
    else:
        baking.unlink_all_common_parameters()
    ctx.bump()
    return {"unlinked": True}


class _BakeOperation:
    """Correlate unkeyed native progress/end events through their preceding StopSource."""

    def __init__(self, ctx, data, texture_set, usages):
        self.ctx = ctx
        self.data = data
        self.job = ctx.jobs.create("baking", cancel=self.cancel, operation="painter_bake_start")
        self.document = ctx.document_id
        self.texture_set = texture_set
        self.usages = list(dict.fromkeys(usages))
        self.stop = None
        self.active_stop = None
        self.launching = True
        self.finished = False
        self.closed = False
        self.cancel_requested = False
        self.cancel_inflight = False
        self.end_queued = False
        self.pending = []
        self.subscriptions = []
        self.job.add_cleanup(self.cleanup)

    def bind(self):
        event = _api("event")
        for kind, callback in ((event.BakingProcessAboutToStart, self.about),
                               (event.BakingProcessProgress, self.progress),
                               (event.BakingProcessEnded, self.ended),
                               (event.ProjectAboutToClose, self.document_closing)):
            self.subscriptions.append(self.ctx.events.bind(kind, callback))

    def about(self, evt):
        if self.closed:
            return
        previous = self.active_stop
        self.active_stop = evt.stop_source
        if not self.launching and not self.end_queued and self.stop is not None and previous == self.stop and self.active_stop != self.stop:
            self.job.fail("bake_correlation_lost", "A different native bake started before this job completed", self.data)

    def owns(self, token):
        return (not self.closed and not self.finished and not self.end_queued and self.ctx.document_id == self.document
                and self.stop is not None and token == self.stop)

    def progress(self, evt):
        if self.closed:
            return
        if self.launching:
            self.pending.append(("progress", self.active_stop, evt))
        elif self.owns(self.active_stop):
            self.job.update(progress=evt.progress, data=self.data)

    def ended(self, evt):
        if self.closed:
            return
        if self.launching:
            self.pending.append(("end", self.active_stop, evt))
        elif self.owns(self.active_stop):
            if self.cancel_inflight:
                # Job.cancel must return before a synchronous stop callback finishes the job.
                from PySide6.QtCore import QTimer
                self.end_queued = True
                QTimer.singleShot(0, lambda: self.complete(evt))
            else:
                self.complete(evt)

    def complete(self, evt):
        if self.closed or self.finished:
            return
        self.finished = True
        data = {**self.data, "native_status": _wire(self.ctx, evt.status)}
        status = _api("baking").BakingStatus
        if evt.status == status.Success:
            self.data = {**data, "phase": "awaiting_map_resources"}
            self.job.set_cancel(None)
            self.job.update(progress=1.0, data=self.data)
            try:
                _api("project").execute_when_not_busy(self.outputs_ready)
            except Exception as exc:
                self.job.fail("bake_output_readback_failed", str(exc), self.data)
        elif evt.status == status.Cancel:
            self.job.finish("cancelled", data=data)
        else:
            self.job.fail("bake_failed", "Painter baking failed; consult Painter's log for the native cause", data)

    def outputs_ready(self):
        if self.closed:
            return
        if self.ctx.document_id != self.document:
            self.job.fail("document_changed", "The baked document changed before map resources could be read", self.data)
            return
        if self.active_stop != self.stop:
            self.job.fail("bake_output_context_changed", "Another bake started before the completed bake's map resources could be read", self.data)
            return
        outputs = []
        try:
            self.ctx.require_project()
            for usage in self.usages:
                output = {"map": _wire(self.ctx, usage), "available": False,
                          "resource_id": None, "resource_url": None}
                try:
                    identifier = self.texture_set.get_mesh_map_resource(usage)
                    if identifier is not None:
                        output["resource_id"] = _wire(self.ctx, identifier)
                        output["resource_url"] = identifier.url()
                        output["available"] = bool(_api("resource").Resource.retrieve(identifier))
                except Exception as exc:
                    output["error"] = {"code": type(exc).__name__, "message": str(exc)}
                outputs.append(output)
            data = {**self.data, "phase": "completed", "outputs": outputs,
                    "all_requested_maps_available": all(item["available"] for item in outputs)}
            if any("error" in item for item in outputs):
                self.job.fail("bake_output_readback_failed", "Native bake ended successfully but map resources could not all be read", data)
            elif not data["all_requested_maps_available"]:
                self.job.fail("bake_outputs_missing", "Native bake ended successfully but requested map resources are unavailable", data)
            else:
                self.job.succeed(data)
        except Exception as exc:
            self.job.fail("bake_output_readback_failed", str(exc), {**self.data, "outputs": outputs})

    def launched(self, stop_source):
        self.stop = stop_source
        self.launching = False
        if self.closed:
            if not self.finished:
                self.stop.request_stop()
            return
        pending, self.pending = self.pending, []
        for kind, token, evt in pending:
            if self.owns(token):
                if kind == "end":
                    self.complete(evt)
                else:
                    self.job.update(progress=evt.progress, data=self.data)
        if not self.closed and not self.finished and self.active_stop is not None and self.active_stop != self.stop:
            self.job.fail("bake_correlation_lost", "A different native bake replaced the launched process", self.data)
        if not self.closed and not self.finished and not self.stop:
            self.job.fail("bake_launch_rejected", "Painter returned no active baking stop source", self.data)
        if not self.closed and self.cancel_requested:
            self.cancel()

    def cancel(self):
        if self.closed or self.finished:
            return False
        if self.stop is None:
            self.cancel_requested = True
            return True
        self.cancel_inflight = True
        try:
            requested = self.stop.stop_requested() or self.stop.request_stop()
        finally:
            self.cancel_inflight = False
        if requested:
            self.cancel_requested = True
            self.data = {**self.data, "cancellation_requested": True}
            self.job.update(data=self.data)
        return requested

    def document_closing(self, evt):
        if not self.closed:
            self.job.fail("document_closed", "Project closed before baking completed", self.data)

    def cleanup(self):
        self.closed = True
        self.pending.clear()
        errors = []
        if not self.finished and self.stop is not None:
            try:
                self.stop.request_stop()
            except Exception as exc:
                errors.append(str(exc))
        try:
            _disconnect_all(self.subscriptions)
        except Exception as exc:
            errors.append(str(exc))
        if errors:
            raise RuntimeError("Bake cleanup failed: " + "; ".join(errors))


def _bake_start(ctx, args):
    texture_set = _texture_set(ctx, args["texture_set"])
    parameters = _api("baking").BakingParameters.from_texture_set(texture_set)
    maps = _map_usages(ctx, args["maps"]) if "maps" in args else parameters.get_enabled_bakers()
    if not maps:
        raise ValueError("Choose at least one enabled baking map")
    tiles = _uv_tiles(ctx, texture_set, args["uv_tiles"]) if "uv_tiles" in args else None
    if tiles is not None and not tiles:
        raise ValueError("Choose at least one UV tile for baking")
    # Configure actual enable state; bake_async itself accepts only a TextureSet.
    if "maps" in args:
        parameters.set_enabled_bakers(maps)
        ctx.bump()
    if tiles is not None:
        parameters.set_enabled_uv_tiles(tiles)
        ctx.bump()
    parameters.set_textureset_enabled(True)
    ctx.bump()
    data = _selection_data(ctx, parameters)
    # Jobs retain snapshots across revisions; store identity without a stale ref.
    from ..codec import texture_set_name
    data["texture_set"] = texture_set_name(texture_set)
    operation = _BakeOperation(ctx, data, texture_set, maps)
    operation.job.start()
    try:
        operation.bind()
        operation.launched(_api("baking").bake_async(texture_set))
    except Exception as exc:
        operation.launching = False
        operation.job.fail("bake_launch_failed", str(exc), data)
    return operation.job.accepted({**data, "cancellable": True})


def _guard(handler):
    def invoke(ctx, args):
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("Painter asset operations must run on the main thread")
        return handler(ctx, args)
    return invoke


def register(registry):
    for descriptor in TOOLS:
        handler = globals()["_" + descriptor["name"].removeprefix("painter_")]
        registry.add(descriptor, _guard(handler))
