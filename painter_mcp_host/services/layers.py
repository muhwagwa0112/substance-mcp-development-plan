"""Native layer-stack handlers, invoked on Painter's main thread by the registry."""

import dataclasses
import math
import os
import tempfile
from pathlib import Path
from contextlib import nullcontext

from painter_mcp_contract.layers import TOOLS
from ..errors import PainterError


def _api():
    from substance_painter import layerstack, textureset, resource, source, levels, colormanagement
    return layerstack, textureset, resource, source, levels, colormanagement


def _ready(ctx):
    ctx.require_project()
    ctx.require_idle()


def _node(ctx, ref, cls=None):
    ls = _api()[0]
    obj = ctx.refs.resolve(ref, "node")
    if not isinstance(obj, ls.Node):
        raise ValueError("Expected a native layer-stack node reference.")
    # Re-query the UID so UI deletion or changes cannot leave a cached wrapper in use.
    try:
        obj = ls.get_node_by_uid(obj.uid())
    except ValueError:
        ctx.refs.remove(ref)
        raise ValueError("The referenced layer-stack UID no longer exists.") from None
    if cls is not None and not isinstance(obj, cls):
        raise ValueError("This operation is unavailable on " + type(obj).__name__ + ".")
    return obj


def _ref(ctx, node):
    return ctx.refs.put(node, "node", key=node.uid()) if node is not None else None


def _stack(ctx, args):
    ts = _api()[1]
    if "stack" in args:
        if "texture_set" in args or "stack_name" in args:
            raise ValueError("Use a stack reference or texture-set/stack names, not both.")
        stack = ctx.refs.resolve(args["stack"], "stack")
        if not isinstance(stack, ts.Stack):
            raise ValueError("Expected a native stack reference.")
    elif "texture_set" in args:
        stack = ts.Stack.from_name(args["texture_set"], args.get("stack_name", ""))
    else:
        if "stack_name" in args:
            raise ValueError("stack_name requires texture_set.")
        stack = ts.get_active_stack()
    stack.name()  # Native validation of the stack ID.
    return stack


def _stack_read(ctx, stack):
    material = stack.material()
    return {"ref": ctx.refs.put(stack, "stack", key=stack.stack_id),
            "id": stack.stack_id, "name": stack.name(),
            "texture_set": {"ref": ctx.refs.put(material, "texture_set", key=material.material_id),
                            "name": material.name, "id": material.material_id}}


def _enum(ctx, path, value):
    if isinstance(value, str):
        return ctx.enum(path, value)
    if not isinstance(value, dict) or set(value) != {"$enum", "value"} or value.get("$enum") != path:
        raise ValueError("Expected a member of " + path + ".")
    return ctx.enum(path, value["value"])


def _resource_id(ctx, value):
    res = _api()[2]
    if isinstance(value, str):
        return res.ResourceID.from_url(value)
    obj = ctx.refs.resolve(value)
    if isinstance(obj, res.Resource):
        return obj.identifier()
    if isinstance(obj, res.ResourceID):
        return obj
    raise ValueError("Expected a resource URL or native resource reference.")


def _resource_read(ctx, obj):
    identifier = obj.identifier()
    return {"ref": ctx.refs.put(obj, "resource", key=identifier.url()),
            "url": identifier.url(), "name": obj.gui_name(),
            "usages": ctx.encode(obj.usages())}


def _pack(ctx, value):
    """Encode editable models without trying to serialize arbitrary native objects."""
    ls, ts, res, src, levels, cm = _api()
    if isinstance(value, res.ResourceID):
        return value.url()
    if isinstance(value, cm.Color):
        r, g, b = value.value_raw
        return {"r": r, "g": g, "b": b, "color_space": _pack(ctx, value.color_space)}
    if isinstance(value, (list, tuple, set)):
        return [_pack(ctx, item) for item in value]
    if isinstance(value, dict):
        return {key: _pack(ctx, item) for key, item in value.items()}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        module = type(value).__module__.rsplit(".", 1)[-1]
        return {"$type": module + "." + type(value).__name__,
                "fields": {field.name: _pack(ctx, getattr(value, field.name))
                           for field in dataclasses.fields(value) if not field.name.startswith("_")}}
    if value is not None and not isinstance(value, (str, bool, int, float)):
        for module, native_module in (("layerstack", ls), ("textureset", ts),
                                      ("source", src), ("colormanagement", cm)):
            name = type(value).__name__
            if getattr(native_module, name, None) is type(value):
                member = ctx.encode(value)
                if isinstance(member, str):
                    return {"$enum": module + "." + name, "value": member}
    return ctx.encode(value)


def _source_read(ctx, obj):
    if obj is None:
        return None
    src = _api()[3]
    data = {"ref": ctx.refs.put(obj, "source", key=obj.uid()),
            "uid": obj.uid(), "type": type(obj).__name__}
    if isinstance(obj, (src.SourceBitmap, src.SourceSubstance, src.SourceVectorial, src.SourceFont)):
        data["resource_url"] = obj.resource_id.url()
    elif isinstance(obj, src.SourceUniformColor):
        data["color"] = _pack(ctx, obj.get_color())
    elif isinstance(obj, src.SourceReference):
        data["anchor"] = _ref(ctx, obj.anchor)
        data["alpha_matte"] = _pack(ctx, obj.alpha_matte)
        data["levels"] = _pack(ctx, obj.get_levels())
    return data


def _geometry_read(ctx, layer):
    ls = _api()[0]
    params = layer.get_geometry_mask()
    if isinstance(params, ls.GeometryMaskMeshParams):
        return {"type": "Mesh", "inclusion_list": params.inclusion_list, "meshes": list(params.meshes)}
    return {"type": "UVTile", "inclusion_list": params.inclusion_list,
            "uv_tiles": [{"u": tile.u, "v": tile.v} for tile in params.uv_tiles]}


def _details(ctx, node):
    ls, _, _, src, _, _ = _api()
    data = {}
    if node.has_blending():
        channels = [None] if node.is_in_mask_stack() else list(node.get_stack().all_channels())
        data["blending"] = [{"channel": _pack(ctx, channel),
                             "opacity": node.get_opacity(channel),
                             "blending_mode": _pack(ctx, node.get_blending_mode(channel))}
                            for channel in channels]
    if isinstance(node, ls.LayerNode):
        data["geometry_mask"] = _geometry_read(ctx, node)
        data["instances"] = [_ref(ctx, other) for other in node.instances()]
    if isinstance(node, ls.InstanceLayerNode):
        data["instance_source"] = _ref(ctx, _resolved_instance_source(node))
    if isinstance(node, src.ActiveChannelsMixin) and not node.is_in_mask_stack():
        data["active_channels"] = [_pack(ctx, channel) for channel in node.active_channels]
    if isinstance(node, (ls.FillLayerNode, ls.FillEffectNode)):
        projection = node.get_projection_mode()
        data["projection_mode"] = _pack(ctx, projection)
        data["projection_parameters"] = _pack(ctx, node.get_projection_parameters())
        if ls.is_3d_projection_mode(projection):
            data["symmetry_enabled"] = node.is_symmetry_enabled()
            data["symmetry_parameters"] = _pack(ctx, node.get_symmetry_parameters())
        mode = node.source_mode
        data["source_mode"] = ctx.encode(mode)
        if mode == src.SourceMode.Material:
            data["material_source"] = _source_read(ctx, node.get_material_source())
        elif node.is_in_mask_stack():
            data["sources"] = [{"channel": None, "source": _source_read(ctx, node.get_source(None))}]
        else:
            data["sources"] = [{"channel": _pack(ctx, channel),
                                "source": _source_read(ctx, node.get_source(channel))}
                               for channel in node.active_channels]
    if isinstance(node, (ls.GeneratorEffectNode, ls.FilterEffectNode)):
        data["source"] = _source_read(ctx, node.get_source())
    if isinstance(node, (ls.LevelsEffectNode, ls.CompareMaskEffectNode, ls.ColorSelectionEffectNode)):
        data["parameters"] = _pack(ctx, node.get_parameters())
    if isinstance(node, ls.LevelsEffectNode) and not node.is_in_mask_stack():
        data["affected_channel"] = _pack(ctx, node.affected_channel)
    return data


def _snapshot(ctx, node, detailed=False, ancestors=frozenset()):
    ls = _api()[0]
    uid = node.uid()
    if uid in ancestors:
        raise ValueError("Cycle encountered in the native layer hierarchy.")
    data = {"ref": _ref(ctx, node), "uid": uid, "type": ctx.encode(node.get_type()),
            "name": node.get_name(), "visible": node.is_visible(),
            "in_mask_stack": node.is_in_mask_stack(), "has_blending": node.has_blending(),
            "parent": _ref(ctx, node.get_parent()), "stack": _stack_read(ctx, node.get_stack())}
    ancestors = ancestors | {uid}
    if isinstance(node, ls.LayerNode):
        has_mask = node.has_mask()
        data["mask"] = {"exists": has_mask}
        if has_mask:
            data["mask"].update(background=_pack(ctx, node.get_mask_background()), enabled=node.is_mask_enabled())
        data["content_effects"] = [_snapshot(ctx, effect, detailed, ancestors) for effect in node.content_effects()]
        data["mask_effects"] = [_snapshot(ctx, effect, detailed, ancestors) for effect in node.mask_effects()] if has_mask else []
    if isinstance(node, ls.GroupLayerNode):
        data["collapsed"] = node.is_collapsed()
        data["children"] = [_snapshot(ctx, child, detailed, ancestors) for child in node.sub_layers()]
    if detailed:
        try:
            data.update(_details(ctx, node))
        except Exception as exc:
            raise _ResultReadFailure(data, exc) from exc
    return data


class _ResultReadFailure(Exception):
    def __init__(self, result, cause):
        super().__init__(str(cause))
        self.result = result
        self.code = getattr(cause, "code", "layer_result_read_failed")
        self.data = {"readable_state": result, "cause": getattr(cause, "data", None)}


def _resolved_instance_source(node):
    """Keep a broken public instance link distinct from an absent dependency."""
    ls = _api()[0]
    try:
        original = node.instance_source()
    except (TypeError, ValueError, RuntimeError) as exc:
        raise PainterError("instance_source_unresolved", "The native instance source link could not be resolved.",
                           {"instance_uid": node.uid(), "native_error": str(exc)}) from exc
    if not isinstance(original, ls.LayerNode):
        raise PainterError("instance_source_unresolved", "The native instance has no resolvable source layer.",
                           {"instance_uid": node.uid()})
    return original


class _Changes:
    def __init__(self):
        self.applied = []
        self.attempted = None

    def run(self, label, action):
        self.attempted = label
        value = action()
        self.applied.append(label)
        return value


def _write(ctx, operation, read_result, name=None, prepare=None):
    """Group native edits in history without claiming that a macro is a rollback."""
    changes = _Changes()
    error = None
    try:
        if prepare is not None:
            prepare(changes)
        with _api()[0].ScopedModification(name) if name and not getattr(ctx, "layer_recipe_active", False) else nullcontext():
            operation(changes)
    except Exception as exc:
        if changes.attempted is None:
            raise
        error = {"code": getattr(exc, "code", "native_layer_operation_failed"), "message": str(exc)}
    if changes.attempted is not None:
        ctx.bump()
    try:
        result = read_result()
    except Exception as exc:
        read_error = {"code": getattr(exc, "code", "layer_result_read_failed"), "message": str(exc)}
        if error is None:
            error = read_error
        result = {"read_error": read_error}
        if isinstance(exc, _ResultReadFailure):
            result["readable_state"] = exc.result
    if error is not None:
        return {"status": "partial_failure", "error": error,
                "data": {"applied": changes.applied, "last_attempted": changes.attempted,
                         "state_may_have_changed": changes.attempted is not None,
                         "revision": ctx.revision, "result": result}}
    return result


def _position(ctx, raw, family, mask_only=False):
    ls = _api()[0]
    if not isinstance(raw, dict):
        raise ValueError("Insertion position must be an object.")
    fields = {"top": {"where", "stack"}, "above": {"where", "node"},
              "below": {"where", "node"}, "inside": {"where", "node", "node_stack"}}
    if raw.get("where") not in fields or set(raw) != fields[raw["where"]]:
        raise ValueError("Use the explicit top/above/below/inside position schema.")
    where = raw["where"]
    if where == "top":
        if family != "layer":
            raise ValueError("Effects require a layer Content/Mask position or an effect sibling.")
        stack = _stack(ctx, {"stack": raw["stack"]})
        return ls.InsertPosition.from_textureset_stack(stack), lambda: ls.get_root_layer_nodes(stack)
    node = _node(ctx, raw["node"])
    if where in ("above", "below"):
        if isinstance(node, ls.LayerNode) != (family == "layer"):
            raise ValueError("Layer insertions require layer siblings; effects require effect siblings.")
        if mask_only and not node.is_in_mask_stack():
            raise ValueError("This effect must be inserted in a mask stack.")
        if family == "layer":
            parent = node.get_parent()
            region = parent.sub_layers if parent is not None else lambda: ls.get_root_layer_nodes(node.get_stack())
        else:
            parent = node.get_parent()
            if not isinstance(parent, ls.LayerNode):
                raise ValueError("The effect has no native layer parent.")
            region = parent.mask_effects if node.is_in_mask_stack() else parent.content_effects
        position = ls.InsertPosition.above_node(node) if where == "above" else ls.InsertPosition.below_node(node)
        return position, region
    if where != "inside" or not isinstance(node, ls.LayerNode):
        raise ValueError("Inside positions require a layer reference.")
    location = raw["node_stack"]
    if family == "layer":
        if location != "Substack" or not isinstance(node, ls.GroupLayerNode):
            raise ValueError("Layers can be inserted inside group Substack only.")
        region = node.sub_layers
    else:
        if location not in ("Content", "Mask") or (mask_only and location != "Mask"):
            raise ValueError("Choose an appropriate Content or Mask effect stack.")
        if location == "Mask" and not node.has_mask():
            raise ValueError("Add a mask before inserting mask effects.")
        region = node.mask_effects if location == "Mask" else node.content_effects
    return ls.InsertPosition.inside_node(node, ctx.enum("layerstack.NodeStack", location)), region


def _patch_plan(ctx, node, raw):
    ls, _, _, src, _, _ = _api()
    if not raw:
        raise ValueError("Provide at least one node property to update.")
    unknown = set(raw) - {"name", "visible", "collapsed", "blending", "active_channels"}
    if unknown:
        raise ValueError("Unknown node properties: " + ", ".join(sorted(unknown)))
    actions = []
    if "name" in raw:
        if not isinstance(raw["name"], str):
            raise ValueError("name must be a string.")
        actions.append(("name", lambda: node.set_name(raw["name"])))
    if "visible" in raw:
        _bool(raw["visible"])
        actions.append(("visible", lambda: node.set_visible(raw["visible"])))
    if "collapsed" in raw:
        if not isinstance(node, ls.GroupLayerNode):
            raise ValueError("Only groups can be collapsed.")
        _bool(raw["collapsed"])
        actions.append(("collapsed", lambda: node.set_collapsed(raw["collapsed"])))
    if "blending" in raw:
        if not node.has_blending():
            raise ValueError("This node has no native blending properties.")
        for index, blend in enumerate(raw["blending"]):
            channel = _blend_channel(ctx, node, blend.get("channel"))
            if "opacity" not in blend and "blending_mode" not in blend:
                raise ValueError("Each blending entry requires opacity or blending_mode.")
            if "opacity" in blend:
                value = _unit(blend["opacity"])
                actions.append(("blending[%d].opacity" % index, lambda c=channel, v=value: node.set_opacity(v, c)))
            if "blending_mode" in blend:
                value = _enum(ctx, "layerstack.BlendingMode", blend["blending_mode"])
                actions.append(("blending[%d].blending_mode" % index, lambda c=channel, v=value: node.set_blending_mode(v, c)))
    if "active_channels" in raw:
        if not isinstance(node, src.ActiveChannelsMixin) or node.is_in_mask_stack():
            raise ValueError("Active channels require a multichannel fill, filter or generator.")
        channels = {_enum(ctx, "textureset.ChannelType", value) for value in raw["active_channels"]}
        if not channels.issubset(node.get_stack().all_channels()):
            raise ValueError("Active channels must exist in the node's stack.")
        actions.append(("active_channels", lambda: setattr(node, "active_channels", channels)))
    return actions


def _creation_properties(kind, raw):
    """Validate options independent of a UID before creating native state."""
    if not isinstance(raw, dict) or set(raw) - {"name", "visible", "collapsed", "blending", "active_channels"}:
        raise ValueError("Provide documented node properties.")
    if "name" in raw and not isinstance(raw["name"], str):
        raise ValueError("name must be a string.")
    for name in ("visible", "collapsed"):
        if name in raw:
            _bool(raw[name])
    if "collapsed" in raw and kind != "group":
        raise ValueError("Only groups can be collapsed.")
    if "active_channels" in raw and kind not in ("fill", "filter", "generator"):
        raise ValueError("Active channels require a fill, filter or generator.")
    for blend in raw.get("blending", []):
        if not isinstance(blend, dict) or set(blend) - {"channel", "opacity", "blending_mode"}:
            raise ValueError("Provide documented blending properties.")
        if "opacity" not in blend and "blending_mode" not in blend:
            raise ValueError("Each blending entry requires opacity or blending_mode.")
        if "opacity" in blend:
            _unit(blend["opacity"])


def _bool(value):
    if not isinstance(value, bool):
        raise ValueError("Expected a boolean.")
    return value


def _unit(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError("Expected a finite number between 0 and 1.")
    return value


def _blend_channel(ctx, node, value):
    if node.is_in_mask_stack():
        if value is not None:
            raise ValueError("Mask blending uses null channel.")
        return None
    if value is None:
        raise ValueError("Content blending requires an explicit channel.")
    channel = _enum(ctx, "textureset.ChannelType", value)
    if not node.get_stack().has_channel(channel):
        raise ValueError("The channel does not exist in this stack.")
    return channel


def _apply(changes, actions):
    for label, action in actions:
        changes.run(label, action)


def _insert(ctx, args, family, insert, *, mask_only=False, configure=None, verify=None):
    position, region = _position(ctx, args["position"], family, mask_only)
    previous = {node.uid() for node in region()}
    created = []
    def operation(changes):
        obj = changes.run("insert", lambda: insert(position))
        created.extend(obj if isinstance(obj, list) else [obj])
        if configure is not None:
            configure(changes, created[0])
    def result():
        # If a composite insertion raised, discover any surviving new root/effect UIDs.
        nodes = created or [node for node in region() if node.uid() not in previous]
        minimal = [{"ref": _ref(ctx, node), "uid": node.uid()} for node in nodes]
        try:
            if verify is not None:
                verify(nodes)
            return {"nodes": [_snapshot(ctx, node, True) for node in nodes]}
        except Exception as exc:
            raise _ResultReadFailure({"nodes": minimal}, exc) from exc
    return _write(ctx, operation, result, "Painter MCP: insert " + family)


def layer_tree(ctx, args):
    _ready(ctx)
    stack = _stack(ctx, args)
    ls = _api()[0]
    return {"stack": _stack_read(ctx, stack),
            "nodes": [_snapshot(ctx, node, args.get("include_properties", False)) for node in ls.get_root_layer_nodes(stack)],
            "selected": [_ref(ctx, node) for node in ls.get_selected_nodes(stack)]}


def layer_get(ctx, args):
    _ready(ctx)
    node = _node(ctx, args["node"])
    result = _snapshot(ctx, node, True)
    result["next_sibling"] = _ref(ctx, node.get_next_sibling())
    result["previous_sibling"] = _ref(ctx, node.get_previous_sibling())
    return result


def layer_create(ctx, args):
    _ready(ctx)
    ls = _api()[0]
    inserts = {"paint": ls.insert_paint, "fill": ls.insert_fill, "group": ls.insert_group}
    raw = args.get("properties")
    if raw is not None:
        _creation_properties(args["kind"], raw)
    def configure(changes, node):
        if raw:
            _apply(changes, _patch_plan(ctx, node, raw))
    return _insert(ctx, args, "layer", inserts[args["kind"]], configure=configure)


def layer_update(ctx, args):
    _ready(ctx)
    node = _node(ctx, args["node"])
    actions = _patch_plan(ctx, node, args["properties"])
    return _write(ctx, lambda changes: _apply(changes, actions), lambda: _snapshot(ctx, node, True), "Painter MCP: node properties")


def layer_instantiate(ctx, args):
    _ready(ctx)
    ls = _api()[0]
    source_node = _node(ctx, args["source"], ls.LayerNode)
    if isinstance(source_node, ls.InstanceLayerNode):
        raise ValueError("Use the instance_source original layer as the instance source.")
    raw = args.get("properties", {})
    _creation_properties("paint", raw)
    # A source group cannot contain its own instance: Painter disables that cycle.
    target_ref = args["position"].get("node")
    if target_ref is not None:
        target = _node(ctx, target_ref)
        if args["position"]["where"] != "inside":
            target = target.get_parent()
        while target is not None:
            if target.uid() == source_node.uid():
                raise ValueError("An instance cannot be inserted inside its own source layer.")
            target = target.get_parent()
    def configure(changes, node):
        if raw:
            _apply(changes, _patch_plan(ctx, node, raw))
    def verify(nodes):
        # The instance/source link is published when ScopedModification exits.
        if len(nodes) != 1 or not isinstance(nodes[0], ls.InstanceLayerNode) or _resolved_instance_source(nodes[0]).uid() != source_node.uid():
            raise PainterError("instance_result_mismatch", "Native insertion did not return the requested linked instance.")
    return _insert(ctx, args, "layer", lambda position: ls.instantiate(position, source_node), configure=configure, verify=verify)


def _descendants(node):
    ls = _api()[0]
    result = [node]
    if isinstance(node, ls.LayerNode):
        result.extend(node.content_effects())
        if node.has_mask():
            result.extend(node.mask_effects())
    if isinstance(node, ls.GroupLayerNode):
        for child in node.sub_layers():
            result.extend(_descendants(child))
    return result


def _release_removed_selection(changes, stack, removed_uids, mask_owner=None):
    """Detach UI selection before destroying its native painting target."""
    ls, ts, _, _, _, _ = _api()
    if ts.get_active_stack().stack_id != stack.stack_id:
        return
    selected = ls.get_selected_nodes(stack)
    def removed(node):
        return (node.uid() in removed_uids or
                (node.uid() == mask_owner and isinstance(node, ls.LayerNode)
                 and ls.get_selection_type(node) == ls.SelectionType.Mask))
    remaining = [node for node in selected if not removed(node)]
    if len(remaining) == len(selected):
        return
    changes.run("release_removed_selection", lambda: ls.set_selected_nodes(remaining))
    actual = [node.uid() for node in ls.get_selected_nodes(stack)]
    expected = [node.uid() for node in remaining]
    if set(actual) != set(expected) or len(actual) != len(expected):
        raise PainterError("selection_unconfirmed", "Native selection still references the target to be removed.")


def layer_delete(ctx, args):
    _ready(ctx)
    ls = _api()[0]
    node = _node(ctx, args["node"])
    objects = _descendants(node)
    refs = [_ref(ctx, obj) for obj in objects]
    stack = node.get_stack()
    removed_uids = {obj.uid() for obj in objects}
    def operation(changes):
        changes.run("delete_node", lambda: ls.delete_node(node))
        for ref in refs:
            ctx.refs.remove(ref)
    def result():
        deleted = []
        surviving = []
        for obj, ref in zip(objects, refs):
            try:
                live = ls.get_node_by_uid(obj.uid())
            except ValueError:
                deleted.append(obj.uid())
                ctx.refs.remove(ref)
            else:
                surviving.append({"ref": _ref(ctx, live), "uid": live.uid()})
        return {"deleted_uids": deleted, "surviving_nodes": surviving, "stack": _stack_read(ctx, stack)}
    return _write(ctx, operation, result, "Painter MCP: delete layer",
                  prepare=lambda changes: _release_removed_selection(changes, stack, removed_uids))


def selection_get(ctx, args):
    _ready(ctx)
    ls, ts, _, _, _, _ = _api()
    stack = _stack(ctx, args)
    active = ts.get_active_stack()
    same_material = active.material().material_id == stack.material().material_id
    selected = []
    for node in ls.get_selected_nodes(stack):
        data = {"ref": _ref(ctx, node), "uid": node.uid(), "type": ctx.encode(node.get_type())}
        if isinstance(node, ls.LayerNode) and same_material:
            data["selection_type"] = _pack(ctx, ls.get_selection_type(node))
        selected.append(data)
    return {"stack": _stack_read(ctx, stack), "active": active.stack_id == stack.stack_id, "selected": selected}


def selection_set(ctx, args):
    _ready(ctx)
    ls, ts, _, _, _, _ = _api()
    nodes = [_node(ctx, ref) for ref in args["nodes"]]
    if len({node.uid() for node in nodes}) != len(nodes):
        raise ValueError("Selection contains repeated node UIDs.")
    active = ts.get_active_stack()
    if any(node.get_stack().stack_id != active.stack_id for node in nodes):
        raise ValueError("Selection targets must belong to the active stack.")
    if nodes and any(isinstance(node, ls.LayerNode) != isinstance(nodes[0], ls.LayerNode) for node in nodes):
        raise ValueError("Select layers or effects as a homogeneous list.")
    part = None
    if "selection_type" in args:
        if len(nodes) != 1 or not isinstance(nodes[0], ls.LayerNode):
            raise ValueError("selection_type requires exactly one layer.")
        part = _enum(ctx, "layerstack.SelectionType", args["selection_type"])
        if part == ls.SelectionType.Mask and not nodes[0].has_mask():
            raise ValueError("The selected layer has no mask.")
        if part == ls.SelectionType.Properties and not isinstance(nodes[0], ls.InstanceLayerNode):
            raise ValueError("Properties selection is only available on instance layers.")
    def operation(changes):
        changes.run("set_selected_nodes", lambda: ls.set_selected_nodes(nodes))
        if part is not None:
            changes.run("set_selection_type", lambda: ls.set_selection_type(nodes[0], part))
    def result():
        current = selection_get(ctx, {})
        requested = [node.uid() for node in nodes]
        selected = [node["uid"] for node in current["selected"]]
        if set(selected) != set(requested) or len(selected) != len(requested):
            raise _ResultReadFailure({**current, "requested_uids": requested},
                                    PainterError("selection_unconfirmed", "Native selection does not match the requested node UIDs."))
        if part is not None and ls.get_selection_type(nodes[0]) != part:
            raise _ResultReadFailure(current,
                                    PainterError("selection_unconfirmed", "Native selection does not match the requested layer part."))
        return current
    # Painter explicitly forbids selection setters inside ScopedModification.
    return _write(ctx, operation, result)


def _mask(ctx, args, operation):
    _ready(ctx)
    ls = _api()[0]
    layer = _node(ctx, args["node"], ls.LayerNode)
    present = layer.has_mask()
    if (operation == "add" and present) or (operation != "add" and not present):
        raise ValueError("Mask already exists." if present else "The layer has no mask.")
    actions = []
    prepare = None
    if operation == "remove":
        effects = layer.mask_effects()
        refs = [_ref(ctx, node) for node in effects]
        removed_uids = {node.uid() for node in effects}
        prepare = lambda changes: _release_removed_selection(changes, layer.get_stack(), removed_uids, layer.uid())
        def remove():
            layer.remove_mask()
            for ref in refs:
                ctx.refs.remove(ref)
        actions.append(("remove_mask", remove))
    else:
        if "background" in args:
            value = _enum(ctx, "layerstack.MaskBackground", args["background"])
            setter = layer.add_mask if operation == "add" else layer.set_mask_background
            actions.append((operation + "_mask_background", lambda: setter(value)))
        elif operation == "add":
            raise ValueError("Mask creation requires a background.")
        if "enabled" in args:
            enabled = _bool(args["enabled"])
            actions.append(("enable_mask", lambda: layer.enable_mask(enabled)))
        if not actions:
            raise ValueError("Provide background or enabled.")
    return _write(ctx, lambda changes: _apply(changes, actions), lambda: _snapshot(ctx, layer, True),
                  "Painter MCP: mask " + operation, prepare=prepare)


def geometry_mask_set(ctx, args):
    _ready(ctx)
    ls = _api()[0]
    layer = _node(ctx, args["node"], ls.LayerNode)
    raw = args["parameters"]
    expected = {"Mesh": {"type", "inclusion_list", "meshes"},
                "UVTile": {"type", "inclusion_list", "uv_tiles"}}
    if not isinstance(raw, dict) or raw.get("type") not in expected or set(raw) != expected[raw["type"]]:
        raise ValueError("Use the explicit Mesh or UVTile geometry-mask schema.")
    inclusion = _bool(raw["inclusion_list"])
    material = layer.get_texture_set()
    if raw["type"] == "Mesh":
        meshes = raw["meshes"]
        if not isinstance(meshes, list) or any(not isinstance(name, str) for name in meshes):
            raise ValueError("meshes must be a list of names.")
        if len(set(meshes)) != len(meshes):
            raise ValueError("Geometry-mask mesh names must be unique.")
        if not set(meshes).issubset(material.all_mesh_names()):
            raise ValueError("Geometry mask contains mesh names outside this texture set.")
        params = ls.GeometryMaskMeshParams(inclusion_list=inclusion, meshes=list(meshes))
    elif raw["type"] == "UVTile":
        if not material.has_uv_tiles():
            raise ValueError("UVTile geometry masks require a texture set with UV tiles.")
        available = {(tile.u, tile.v): tile for tile in material.all_uv_tiles()}
        tiles = raw["uv_tiles"]
        if not isinstance(tiles, list) or any(not isinstance(tile, dict) or set(tile) != {"u", "v"}
                or any(not isinstance(tile[key], int) or isinstance(tile[key], bool) for key in ("u", "v")) for tile in tiles):
            raise ValueError("UV tiles require integer u and v coordinates.")
        keys = [(tile["u"], tile["v"]) for tile in tiles]
        if len(set(keys)) != len(keys):
            raise ValueError("Geometry-mask UV tile coordinates must be unique.")
        if any(key not in available for key in keys):
            raise ValueError("Geometry mask contains UV tiles outside this texture set.")
        params = ls.GeometryMaskUVTilesParams(inclusion_list=inclusion, uv_tiles=[available[key] for key in keys])
    else:
        raise ValueError("Geometry mask type must be Mesh or UVTile.")
    return _write(ctx, lambda changes: changes.run("set_geometry_mask", lambda: layer.set_geometry_mask(params)),
                  lambda: {"node": _ref(ctx, layer), "geometry_mask": _geometry_read(ctx, layer)})


def _model(ctx, raw, types):
    if not isinstance(raw, dict) or set(raw) != {"$type", "fields"} or raw.get("$type") not in types:
        raise ValueError("Choose a documented native parameter type: " + ", ".join(types))
    obj = ctx.decode(raw)
    if not isinstance(obj, tuple(types.values())):
        raise ValueError("Decoded parameters have the wrong native type.")
    return obj


def fill_settings_set(ctx, args):
    _ready(ctx)
    ls = _api()[0]
    node = _node(ctx, args["node"], (ls.FillLayerNode, ls.FillEffectNode))
    actions = []
    if "projection_mode" in args and "projection_parameters" in args:
        raise ValueError("Use projection_mode or projection_parameters; native parameters already select the mode.")
    mode = node.get_projection_mode()
    if "projection_mode" in args:
        mode = _enum(ctx, "layerstack.ProjectionMode", args["projection_mode"])
        actions.append(("projection_mode", lambda: node.set_projection_mode(mode)))
    if "projection_parameters" in args:
        type_modes = {"UVProjectionParams": "UV", "TriplanarProjectionParams": "Triplanar",
                      "PlanarProjectionParams": "Planar", "SphericalProjectionParams": "Spherical",
                      "CylindricalProjectionParams": "Cylindrical", "WarpProjectionParams": "Warp",
                      "UVSetToUVSetProjectionParams": "UVSetToUVSet"}
        types = {"layerstack." + key: getattr(ls, key) for key in type_modes}
        params = _model(ctx, args["projection_parameters"], types)
        mode = ctx.enum("layerstack.ProjectionMode", type_modes[type(params).__name__])
        actions.append(("projection_parameters", lambda: node.set_projection_parameters(params)))
    if "symmetry_parameters" in args or "symmetry_enabled" in args:
        if not ls.is_3d_projection_mode(mode):
            raise ValueError("Symmetry requires a native 3D projection mode.")
    if "symmetry_parameters" in args:
        symmetry = _model(ctx, args["symmetry_parameters"], {
            "layerstack.MirrorSymmetryParams": ls.MirrorSymmetryParams,
            "layerstack.RadialSymmetryParams": ls.RadialSymmetryParams})
        actions.append(("symmetry_parameters", lambda: node.set_symmetry_parameters(symmetry)))
    if "symmetry_enabled" in args:
        enabled = _bool(args["symmetry_enabled"])
        actions.append(("symmetry_enabled", lambda: node.set_symmetry_enabled(enabled)))
    if not actions:
        raise ValueError("Provide a projection or symmetry setting.")
    return _write(ctx, lambda changes: _apply(changes, actions), lambda: _snapshot(ctx, node, True), "Painter MCP: fill settings")


def _effect_parameters(ctx, raw):
    ls, _, _, _, levels, cm = _api()
    if not isinstance(raw, dict) or set(raw) != {"$type", "fields"} or not isinstance(raw["fields"], dict):
        raise ValueError("Effect parameters require $type and fields.")
    path = raw.get("$type")
    if path in ("levels.LevelsParamsMono", "levels.LevelsParamsRGB"):
        return _model(ctx, raw, {"levels.LevelsParamsMono": levels.LevelsParamsMono,
                                "levels.LevelsParamsRGB": levels.LevelsParamsRGB})
    fields = dict(raw["fields"])
    if path == "layerstack.CompareMaskEffectParams":
        for name, enum_type in (("channel", "textureset.ChannelType"),
                                ("left_operand", "layerstack.CompareMaskEffectOperand"),
                                ("right_operand", "layerstack.CompareMaskEffectOperand"),
                                ("operation", "layerstack.CompareMaskEffectOperation")):
            fields[name] = _enum(ctx, enum_type, fields[name])
        for name in ("constant", "tolerance", "hardness"):
            fields[name] = _unit(fields[name])
        return ls.CompareMaskEffectParams(**fields)
    if path == "layerstack.ColorSelectionEffectParams":
        fields["id_mask"] = _resource_id(ctx, fields["id_mask"]) if fields["id_mask"] is not None else None
        fields["background_color"] = _enum(ctx, "layerstack.ColorSelectionBackgroundColor", fields["background_color"])
        for name in ("output_value", "hardness", "tolerance"):
            fields[name] = _unit(fields[name])
        colors = []
        for color in fields["colors"]:
            space = color.get("color_space")
            if isinstance(space, dict):
                space = _enum(ctx, "colormanagement.GenericColorSpace", space)
            colors.append(cm.Color(color["r"], color["g"], color["b"], space))
        fields["colors"] = colors
        return ls.ColorSelectionEffectParams(**fields)
    raise ValueError("Unsupported effect parameter type.")


def _effect_plan(ctx, node, args, parameters=None, resource=None):
    ls = _api()[0]
    actions = []
    if "parameters" in args:
        expected = {ls.LevelsEffectNode: _api()[4].LevelsParamsMono,
                    ls.CompareMaskEffectNode: ls.CompareMaskEffectParams,
                    ls.ColorSelectionEffectNode: ls.ColorSelectionEffectParams}
        if parameters is None:
            parameters = _effect_parameters(ctx, args["parameters"])
        valid = ((isinstance(node, ls.LevelsEffectNode) and isinstance(parameters, (_api()[4].LevelsParamsMono, _api()[4].LevelsParamsRGB)))
                 or any(isinstance(node, node_type) and isinstance(parameters, param_type)
                        for node_type, param_type in expected.items()))
        if not valid:
            raise ValueError("The parameter model does not match this native effect.")
    if "affected_channel" in args:
        if not isinstance(node, ls.LevelsEffectNode) or node.is_in_mask_stack():
            raise ValueError("affected_channel requires a content-stack levels effect.")
        channel = _blend_channel(ctx, node, args["affected_channel"])
        actions.append(("affected_channel", lambda: setattr(node, "affected_channel", channel)))
    if "parameters" in args:
        actions.append(("parameters", lambda: node.set_parameters(parameters)))
    if "resource" in args:
        if not isinstance(node, (ls.FilterEffectNode, ls.GeneratorEffectNode)):
            raise ValueError("Resource assignment is available on filter/generator effects only.")
        if args["resource"] is None:
            actions.append(("remove_source", node.remove_source))
        else:
            if resource is None:
                resource = _resource_id(ctx, args["resource"])
            actions.append(("set_source", lambda: node.set_source(resource)))
    if "active_channels" in args:
        actions.extend(_patch_plan(ctx, node, {"active_channels": args["active_channels"]}))
    return actions


def effect_create(ctx, args):
    _ready(ctx)
    ls = _api()[0]
    kind = args["kind"]
    inserts = {"paint": ls.insert_paint, "fill": ls.insert_fill,
               "levels": ls.insert_levels_effect, "compare_mask": ls.insert_compare_mask_effect,
               "filter": ls.insert_filter_effect, "generator": ls.insert_generator_effect,
               "color_selection": ls.insert_color_selection_effect, "anchor": ls.insert_anchor_point_effect}
    if kind == "anchor" and not args.get("name"):
        raise ValueError("Anchor creation requires a non-empty name.")
    if "resource" in args and kind not in ("filter", "generator"):
        raise ValueError("Only filter/generator creation accepts a resource.")
    resource = _resource_id(ctx, args["resource"]) if "resource" in args else None
    parameters = _effect_parameters(ctx, args["parameters"]) if "parameters" in args else None
    if parameters is not None:
        allowed = {"levels": (_api()[4].LevelsParamsMono, _api()[4].LevelsParamsRGB),
                   "compare_mask": (ls.CompareMaskEffectParams,),
                   "color_selection": (ls.ColorSelectionEffectParams,)}
        if not isinstance(parameters, allowed.get(kind, ())):
            raise ValueError("The parameter model does not match the requested effect kind.")
    if "affected_channel" in args and kind != "levels":
        raise ValueError("affected_channel requires a levels effect.")
    if "properties" in args:
        _creation_properties(kind, args["properties"])
    def insert(position):
        if kind == "anchor":
            return inserts[kind](position, args["name"])
        if kind in ("filter", "generator"):
            return inserts[kind](position, resource)
        return inserts[kind](position)
    def configure(changes, node):
        settings = {key: args[key] for key in ("parameters", "affected_channel") if key in args}
        actions = _effect_plan(ctx, node, settings, parameters=parameters)
        if "name" in args and kind != "anchor":
            actions.append(("name", lambda: node.set_name(args["name"])))
        if args.get("properties"):
            actions.extend(_patch_plan(ctx, node, args["properties"]))
        _apply(changes, actions)
    return _insert(ctx, args, "effect", insert, mask_only=kind in ("compare_mask", "color_selection"), configure=configure)


def effect_update(ctx, args):
    _ready(ctx)
    ls = _api()[0]
    node = _node(ctx, args["node"])
    if isinstance(node, ls.LayerNode):
        raise ValueError("Expected an effect node.")
    actions = _effect_plan(ctx, node, args)
    if not actions:
        raise ValueError("Provide an effect parameter, resource or channel setting.")
    return _write(ctx, lambda changes: _apply(changes, actions), lambda: _snapshot(ctx, node, True), "Painter MCP: effect settings")


def _smart_insert(ctx, args, mask):
    _ready(ctx)
    ls = _api()[0]
    identifier = _resource_id(ctx, args["resource"])
    native = ls.insert_smart_mask if mask else ls.insert_smart_material
    return _insert(ctx, args, "effect" if mask else "layer", lambda position: native(position, identifier), mask_only=mask)


def _smart_save(ctx, args, mask, export):
    _ready(ctx)
    ls = _api()[0]
    node = _node(ctx, args["node"], ls.LayerNode if mask else ls.GroupLayerNode)
    if mask and not node.has_mask():
        raise ValueError("Creating/exporting a smart mask requires an existing mask.")
    if not args["name"]:
        raise ValueError("Smart resource name must not be empty.")
    created = []
    outputs = []
    if export:
        destination = Path(args["path"])
        if not destination.is_absolute():
            raise ValueError("Smart resource export requires an absolute directory.")
        if Path(args["name"]).name != args["name"] or args["name"] in {".", ".."}:
            raise ValueError("Smart resource name must be a file name without directories.")
    def operation(changes):
        if export:
            native = ls.export_as_smart_mask if mask else ls.export_as_smart_material
            destination.mkdir(parents=True, exist_ok=True)
            # Discover native file names in our own staging directory before replacing any user's file.
            with tempfile.TemporaryDirectory(prefix=".painter-mcp-export-", dir=destination) as staging:
                changes.run("export_smart_resource", lambda: native(node, args["name"], staging))
                files = [path for path in Path(staging).rglob("*") if path.is_file()]
                if not files or any(path.stat().st_size == 0 for path in files):
                    raise ValueError("Painter did not produce nonempty smart resource files.")
                targets = [(path, destination / path.relative_to(staging)) for path in files]
                if not args.get("overwrite") and any(target.exists() for _, target in targets):
                    raise ValueError("Smart resource output already exists; explicit overwrite required.")
                for source, target in targets:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if args.get("overwrite"):
                        changes.run("publish_smart_resource", lambda s=source, t=target: os.replace(s, t))
                    else:
                        # Same-volume link refuses a destination created concurrently.
                        changes.run("publish_smart_resource", lambda s=source, t=target: os.link(s, t))
                    outputs.append({"path": str(target), "bytes": target.stat().st_size})
        else:
            native = ls.create_smart_mask if mask else ls.create_smart_material
            created.append(changes.run("create_smart_resource", lambda: native(node, args["name"])))
    def result():
        data = {"node": _ref(ctx, node), "name": args["name"]}
        if export:
            data["directory"] = args["path"]
            data["files"] = outputs
        elif created:
            data["resource"] = _resource_read(ctx, created[0])
        return data
    return _write(ctx, operation, result)


def anchor_link(ctx, args):
    _ready(ctx)
    ls, _, _, _, levels, _ = _api()
    node = _node(ctx, args["node"], (ls.FillLayerNode, ls.FillEffectNode))
    anchor = _node(ctx, args["anchor"], ls.AnchorPointEffectNode)
    material = args["target"] == "material"
    if args["target"] not in ("material", "channel"):
        raise ValueError("Anchor target must be material or channel.")
    if material:
        if node.is_in_mask_stack() or "channel" in args or "referenced_channel" in args:
            raise ValueError("Material anchors require a multichannel fill without channel selectors.")
        channel = None
    else:
        channel = _blend_channel(ctx, node, args.get("channel"))
        if channel is not None and channel not in node.active_channels:
            raise ValueError("Enable the target fill channel before assigning an anchor source.")
        if "channel_mapping" in args:
            raise ValueError("channel_mapping is available on material references only.")
    referenced = _enum(ctx, "textureset.ChannelType", args["referenced_channel"]) if "referenced_channel" in args else None
    if referenced is not None and (anchor.is_in_mask_stack() or not anchor.get_stack().has_channel(referenced)):
        raise ValueError("referenced_channel requires a channel present in a content anchor's stack.")
    mapping = []
    for entry in args.get("channel_mapping", []):
        dest = _enum(ctx, "textureset.ChannelType", entry["channel"])
        source = _enum(ctx, "textureset.ChannelType", entry["referenced_channel"])
        if not node.get_stack().has_channel(dest) or not anchor.get_stack().has_channel(source):
            raise ValueError("Anchor channel mapping must use existing channels.")
        mapping.append((dest, source))
    if len({dest for dest, _ in mapping}) != len(mapping):
        raise ValueError("Anchor channel mapping contains repeated destination channels.")
    alpha = _enum(ctx, "source.AlphaMatte", args["alpha_matte"]) if "alpha_matte" in args else None
    level_params = _model(ctx, args["levels"], {"levels.LevelsParamsMono": levels.LevelsParamsMono,
                                              "levels.LevelsParamsRGB": levels.LevelsParamsRGB}) if "levels" in args else None
    references = []
    def operation(changes):
        source = changes.run("set_anchor_source", lambda: node.set_material_source(anchor) if material else node.set_source(channel, anchor))
        references.append(source)
        if referenced is not None:
            changes.run("referenced_channel", lambda: setattr(source, "referenced_channel", referenced))
        for dest, source_channel in mapping:
            changes.run("channel_mapping", lambda d=dest, s=source_channel: source.channel_mapping.__setitem__(d, s))
        if alpha is not None:
            changes.run("alpha_matte", lambda: setattr(source, "alpha_matte", alpha))
        if level_params is not None:
            changes.run("levels", lambda: source.set_levels(level_params))
    def result():
        data = {"node": _ref(ctx, node), "anchor": _ref(ctx, anchor)}
        if references:
            source = references[0]
            data["source"] = _source_read(ctx, source)
            if material:
                data["source"]["channel_mapping"] = [{"channel": _pack(ctx, channel_type),
                    "referenced_channel": _pack(ctx, source.channel_mapping[channel_type])} for channel_type in source.channel_mapping]
            elif not anchor.is_in_mask_stack():
                data["source"]["referenced_channel"] = _pack(ctx, source.referenced_channel)
        return data
    return _write(ctx, operation, result, "Painter MCP: anchor reference")


def layer_catalog(ctx, args):
    ls, ts, _, src, levels, _ = _api()
    types = {}
    for module, native in (("layerstack", ls), ("textureset", ts), ("source", src), ("levels", levels)):
        for name in dir(native):
            cls = getattr(native, name)
            if name.startswith("_") or not isinstance(cls, type):
                continue
            if module != "layerstack" and name not in ("ChannelType", "AlphaMatte", "SourceMode", "LevelsParamsMono", "LevelsParamsRGB"):
                continue
            data = {}
            members = getattr(cls, "__members__", None)
            if members is not None:
                data["members"] = list(members)
            elif not dataclasses.is_dataclass(cls):
                names = [member for member in dir(cls) if not member.startswith("_") and isinstance(getattr(cls, member), cls)]
                if names:
                    data["members"] = names
            if dataclasses.is_dataclass(cls):
                data["fields"] = [{"name": field.name, "type": str(field.type),
                                   "required": field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING}
                                  for field in dataclasses.fields(cls) if field.init and not field.name.startswith("_")]
            if data:
                types[module + "." + name] = data
    return {"types": types, "node_ref_kind": "node", "runtime_state": "implemented_unverified",
            "insertions": [name for name in ("insert_paint", "insert_fill", "insert_group", "instantiate", "insert_levels_effect",
                "insert_compare_mask_effect", "insert_filter_effect", "insert_generator_effect",
                "insert_color_selection_effect", "insert_anchor_point_effect", "insert_smart_material", "insert_smart_mask")
                if callable(getattr(ls, name, None))],
            "api_gaps": ["Python layerstack exposes no move or independent duplicate operation; UI route owns these.",
                         "Paint strokes are not exposed by the installed Python layerstack API."]}


def register(registry):
    handlers = {
        "painter_layer_catalog": layer_catalog,
        "painter_layer_tree": layer_tree,
        "painter_layer_get": layer_get,
        "painter_layer_create": layer_create,
        "painter_layer_update": layer_update,
        "painter_layer_instantiate": layer_instantiate,
        "painter_layer_delete": layer_delete,
        "painter_layer_selection_get": selection_get,
        "painter_layer_selection_set": selection_set,
        "painter_mask_add": lambda ctx, args: _mask(ctx, args, "add"),
        "painter_mask_update": lambda ctx, args: _mask(ctx, args, "update"),
        "painter_mask_remove": lambda ctx, args: _mask(ctx, args, "remove"),
        "painter_geometry_mask_set": geometry_mask_set,
        "painter_fill_settings_set": fill_settings_set,
        "painter_effect_create": effect_create,
        "painter_effect_update": effect_update,
        "painter_smart_material_insert": lambda ctx, args: _smart_insert(ctx, args, False),
        "painter_smart_material_create": lambda ctx, args: _smart_save(ctx, args, False, False),
        "painter_smart_material_export": lambda ctx, args: _smart_save(ctx, args, False, True),
        "painter_smart_mask_insert": lambda ctx, args: _smart_insert(ctx, args, True),
        "painter_smart_mask_create": lambda ctx, args: _smart_save(ctx, args, True, False),
        "painter_smart_mask_export": lambda ctx, args: _smart_save(ctx, args, True, True),
        "painter_anchor_link": anchor_link,
    }
    for descriptor in TOOLS:
        registry.add(descriptor, handlers[descriptor["name"]])
