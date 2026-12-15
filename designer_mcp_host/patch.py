"""Versioned declarative graph state and compensating edits, never Python code."""
import copy
import dataclasses
import json
from pathlib import Path

from substance_mcp_common.errors import PreconditionError, HostError
from .base import handle, same, NATIVE_ERRORS, optional_native
from .codec import sdk, cls_name, plain_vector, vector


def _strip_transient(value):
    if isinstance(value, dict):
        if value.get("storage") == "session_handle":
            return {"type": value.get("type"), "storage": "session_handle"}
        return {k: _strip_transient(v) for k, v in value.items() if k not in ("context", "ref")}
    if isinstance(value, list):
        return [_strip_transient(v) for v in value]
    return value


def canonicalize_graph_state(state: dict, id_remap: dict | None = None) -> dict:
    """Canonicalize a graph snapshot for exact semantic equality comparison (D01).

    Remaps recreated native node IDs back to logical snapshot aliases when `id_remap`
    is supplied, strips transient wrapper metadata (`context`, `ref`, `session_handle`),
    and normalizes ordering of nodes, properties, connections, outputs, presets, layout.
    """
    remap = id_remap or {}

    def map_id(nid):
        return remap.get(nid, nid)

    def canon_prop(item):
        out = {
            "id": item.get("id"),
            "category": item.get("category"),
            "type": _strip_transient(item.get("type")),
            "read_only": bool(item.get("read_only", False)),
            "function_only": bool(item.get("function_only", False)),
        }
        if item.get("dynamic"):
            out["dynamic"] = True
        if "graph" in item and isinstance(item["graph"], dict):
            out["graph"] = canonicalize_graph_state(item["graph"])
        elif "value" in item:
            out["value"] = _strip_transient(item["value"])
        if "value_state" in item:
            out["value_state"] = item["value_state"]
        if "inheritance" in item:
            out["inheritance"] = item["inheritance"]
        if "annotations" in item:
            out["annotations"] = _strip_transient(item["annotations"])
        return out

    nodes = {}
    for node in state.get("nodes", []):
        alias = map_id(node.get("alias"))
        n_entry = {
            "definition_id": node.get("definition_id"),
            "class": node.get("class"),
            "position": _strip_transient(node.get("position")),
            "properties": {
                f"{p.get('category')}:{p.get('id')}": canon_prop(p)
                for p in node.get("properties", [])
            },
        }
        if "resource" in node:
            n_entry["resource"] = _strip_transient(node["resource"])
        if "fxmap" in node and isinstance(node["fxmap"], dict):
            n_entry["fxmap"] = canonicalize_graph_state(node["fxmap"])
        nodes[alias] = n_entry

    connections = sorted(
        (
            map_id(e.get("source")),
            e.get("output"),
            map_id(e.get("target")),
            e.get("input"),
        )
        for e in state.get("connections", [])
    )
    outputs = sorted(map_id(o) for o in state.get("outputs", []))
    properties = {
        f"{p.get('category')}:{p.get('id')}": canon_prop(p)
        for p in state.get("properties", [])
    }
    layout_items = []
    for obj in state.get("layout", []):
        cleaned = _strip_transient(obj)
        if "parent_node" in cleaned and cleaned["parent_node"] is not None:
            cleaned["parent_node"] = map_id(cleaned["parent_node"])
        layout_items.append(cleaned)
    layout_items.sort(key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False))

    result = {
        "version": state.get("version", 1),
        "class": state.get("class"),
        "properties": properties,
        "nodes": nodes,
        "connections": [list(c) for c in connections],
        "outputs": outputs,
        "layout": layout_items,
        "metadata": _strip_transient(state.get("metadata") or {}),
    }
    if "graph_type" in state:
        result["graph_type"] = state["graph_type"]
    if "parent_size" in state:
        result["parent_size"] = _strip_transient(state["parent_size"])
    if "input_order" in state:
        result["input_order"] = list(state["input_order"])
    if "output_order" in state:
        result["output_order"] = list(state["output_order"])
    if "presets" in state:
        result["presets"] = {
            p["label"]: {"tags": p.get("tags", ""), "values": _strip_transient(p.get("values") or {})}
            for p in state["presets"]
        }
    return result


def diff_canonical_states(expected: dict, actual: dict) -> list[dict]:
    differences = []

    def walk(a, b, path):
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(set(a) | set(b)):
                if key not in a:
                    differences.append({"path": path + [key], "kind": "added", "after": b[key]})
                elif key not in b:
                    differences.append({"path": path + [key], "kind": "removed", "before": a[key]})
                else:
                    walk(a[key], b[key], path + [key])
        elif a != b:
            differences.append({"path": path, "kind": "changed", "before": a, "after": b})

    walk(expected, actual, [])
    return differences


@dataclasses.dataclass
class ShadowPort:
    id: str
    category: str
    connectable: bool = True
    variadic: bool = False
    types: tuple[str, ...] = ()
    dynamic_type: bool = False
    read_only: bool = False
    function_only: bool = False


@dataclasses.dataclass
class ShadowNode:
    alias: str
    definition_id: str | None = None
    resource: object = None
    is_new: bool = False
    native_node: object = None
    ports: dict = dataclasses.field(default_factory=dict)  # (category, id) -> ShadowPort


@dataclasses.dataclass
class ShadowGraph:
    graph_class: str
    nodes: dict  # alias -> ShadowNode
    edges: set  # set of (source_alias, output_id, target_alias, input_id)
    user_inputs: dict  # identifier -> dict descriptor
    graph_properties: dict  # (category, id) -> dict descriptor
    outputs: set  # set of node aliases


@dataclasses.dataclass
class ValidatedPatch:
    valid: bool
    version: int
    deferred: list[dict]
    destructive: bool
    recovery: str
    shadow: ShadowGraph | None = None

    def to_dict(self) -> dict:
        return {
            "valid": self.valid,
            "version": self.version,
            "deferred": list(self.deferred),
            "destructive": self.destructive,
            "recovery": self.recovery,
        }


PATCH_SCHEMAS = {
    "create": ({"op", "alias", "definition_id", "resource", "position"}, {"op", "alias"}),
    "set": ({"op", "node", "property_id", "category", "value"}, {"op", "property_id", "category", "value"}),
    "connect": ({"op", "source", "output", "target", "input", "replace"}, {"op", "source", "output", "target", "input"}),
    "disconnect": ({"op", "source", "output", "target", "input"}, {"op", "source", "output", "target", "input"}),
    "move": ({"op", "node", "position"}, {"op", "node", "position"}),
    "output": ({"op", "node", "enabled"}, {"op", "node", "enabled"}),
    "input": ({"op", "identifier", "type", "value", "annotations"}, {"op", "identifier", "type"}),
    "delete": ({"op", "node"}, {"op", "node"}),
}


def _check_float2(position):
    if isinstance(position, dict):
        if set(position) != {"x", "y"}:
            raise PreconditionError("invalid_vector", "Position dict requires exact fields x and y.")
        coords = [position["x"], position["y"]]
    elif isinstance(position, list) and len(position) == 2:
        coords = position
    else:
        raise PreconditionError("invalid_vector", "Position requires 2 numeric components.")
    import math
    for c in coords:
        if type(c) not in (int, float) or not math.isfinite(c):
            raise PreconditionError("invalid_value", "Position coordinates must be finite numbers.")


def _ports_from_descriptor_list(props_list) -> dict:
    ports = {}
    for p in props_list or ():
        if isinstance(p, ShadowPort):
            ports[(p.category, p.id)] = p
        elif isinstance(p, dict):
            cat = p.get("category", "Input")
            pid = p.get("id")
            if not pid:
                continue
            raw_types = []
            if p.get("type"):
                t = p["type"]
                raw_types.append(t["id"] if isinstance(t, dict) else str(t))
            for t in p.get("types") or ():
                tid = t["id"] if isinstance(t, dict) else str(t)
                if tid not in raw_types:
                    raw_types.append(tid)
            dyn = (not raw_types) or any(
                (t.get("class") == "SDTypeVoid" if isinstance(t, dict) else False)
                for t in ([p.get("type")] if p.get("type") else []) + list(p.get("types") or [])
            ) or ("void" in raw_types)
            ports[(cat, pid)] = ShadowPort(
                id=pid,
                category=cat,
                connectable=bool(p.get("connectable", True)),
                variadic=bool(p.get("variadic", False)),
                types=tuple(raw_types),
                dynamic_type=dyn,
                read_only=bool(p.get("read_only", False)),
                function_only=bool(p.get("function_only", False)),
            )
    return ports


def compile_patch(
    snapshot: dict,
    operations: list,
    descriptors: dict | None = None,
    *,
    codec=None,
    resolve_resource=None,
    validate_live_set=None,
    validate_position=None,
    is_resource_valid=None,
) -> ValidatedPatch:
    """Sequentially compile and validate patch operations against a ShadowGraph (D02).

    Applies every op to `ShadowGraph` in order so:
    - `disconnect(A->B)` followed by `connect(B->A)` succeeds without a stale cycle error;
    - `input(id)` followed by `set(property_id=id)` succeeds;
    - duplicate `input` IDs, occupied single-input ports (without replace=True),
      compositing cycles, and connections to deleted nodes or absent ports are
      rejected BEFORE any native mutation runs.
    """
    if not isinstance(operations, list):
        raise PreconditionError("patch_version", "Patch operations must be a list.")
    if len(operations) > 2048:
        raise PreconditionError("patch_too_large", "A patch may have at most 2048 operations.")

    graph_class = snapshot.get("class", "SDSBSCompGraph")
    nodes = {}
    for n in snapshot.get("nodes", []):
        alias = n["alias"]
        nodes[alias] = ShadowNode(
            alias=alias,
            definition_id=n.get("definition_id"),
            resource=n.get("resource"),
            is_new=False,
            native_node=n.get("_native"),
            ports=_ports_from_descriptor_list(n.get("ports") or n.get("properties")),
        )
    edges = {
        (e["source"], e["output"], e["target"], e["input"])
        for e in snapshot.get("connections", [])
    }
    graph_props = {}
    user_inputs = {}
    for p in snapshot.get("properties", []):
        cat = p.get("category", "Input")
        pid = p.get("id")
        if not pid:
            continue
        desc = {
            "id": pid,
            "category": cat,
            "type": p.get("type"),
            "read_only": bool(p.get("read_only", False)),
            "function_only": bool(p.get("function_only", False)),
            "created_in_patch": False,
        }
        graph_props[(cat, pid)] = desc
        if cat == "Input":
            user_inputs[pid] = desc

    shadow = ShadowGraph(
        graph_class=graph_class,
        nodes=nodes,
        edges=edges,
        user_inputs=user_inputs,
        graph_properties=graph_props,
        outputs=set(snapshot.get("outputs", [])),
    )

    desc_map = descriptors if descriptors is not None else {}
    pos_check = validate_position or _check_float2
    deferred = []
    destructive = False

    def _would_cycle(src_alias, dst_alias):
        if src_alias == dst_alias:
            return True
        adj = {}
        for a, _, b, _ in shadow.edges:
            adj.setdefault(a, set()).add(b)
        stack, visited = [dst_alias], set()
        while stack:
            cur = stack.pop()
            if cur == src_alias:
                return True
            if cur not in visited:
                visited.add(cur)
                stack.extend(adj.get(cur, ()))
        return False

    for index, item in enumerate(operations):
        if not isinstance(item, dict) or item.get("op") not in PATCH_SCHEMAS:
            raise PreconditionError("patch_operation", "Unsupported patch operation.", {"index": index})
        op = item["op"]
        allowed, required = PATCH_SCHEMAS[op]
        if set(item) - allowed or required - set(item):
            raise PreconditionError("patch_fields", "Missing/unknown patch fields.", {"index": index})

        if op == "create":
            alias = item["alias"]
            if not isinstance(alias, str) or not alias or alias in shadow.nodes:
                raise PreconditionError("invalid_alias", "Create needs an unused nonempty alias.", {"index": index, "alias": alias})
            if ("definition_id" in item) == ("resource" in item):
                raise PreconditionError("node_source", "Create needs exactly one definition_id/resource.", {"index": index})
            if "position" in item:
                pos_check(item["position"])
            node_ports = {}
            res_obj = None
            def_id = item.get("definition_id")
            if def_id is not None:
                if descriptors is not None and def_id not in desc_map:
                    raise PreconditionError("definition_unavailable", "Atomic definition is absent from this graph.", {"id": def_id, "index": index})
                def_info = desc_map.get(def_id)
                if isinstance(def_info, dict):
                    node_ports = _ports_from_descriptor_list(def_info.get("ports") or def_info.get("properties"))
            else:
                res_obj = resolve_resource(item["resource"]) if resolve_resource is not None else item["resource"]
                if is_resource_valid is not None and not is_resource_valid(res_obj):
                    raise PreconditionError("resource_required", "Instance requires a resource.", {"index": index})
                if isinstance(res_obj, dict):
                    node_ports = _ports_from_descriptor_list(res_obj.get("ports") or res_obj.get("properties"))
            shadow.nodes[alias] = ShadowNode(
                alias=alias,
                definition_id=def_id,
                resource=res_obj,
                is_new=True,
                native_node=None,
                ports=node_ports,
            )

        elif op == "delete":
            alias = item["node"]
            if alias not in shadow.nodes:
                raise PreconditionError("unknown_alias", "Alias is not available at this operation.", {"index": index, "alias": alias})
            destructive = True
            del shadow.nodes[alias]
            shadow.edges = {e for e in shadow.edges if e[0] != alias and e[2] != alias}
            shadow.outputs.discard(alias)

        elif op == "move":
            alias = item["node"]
            if alias not in shadow.nodes:
                raise PreconditionError("unknown_alias", "Alias is not available at this operation.", {"index": index, "alias": alias})
            pos_check(item["position"])

        elif op == "output":
            alias = item["node"]
            if alias not in shadow.nodes:
                raise PreconditionError("unknown_alias", "Alias is not available at this operation.", {"index": index, "alias": alias})
            if type(item["enabled"]) is not bool:
                raise PreconditionError("invalid_output", "enabled must be a boolean.", {"index": index})
            if item["enabled"]:
                shadow.outputs.add(alias)
            else:
                shadow.outputs.discard(alias)

        elif op == "input":
            identifier = item["identifier"]
            if not isinstance(identifier, str) or not identifier:
                raise PreconditionError("invalid_input", "Input identifier must be a nonempty string.", {"index": index})
            if identifier in shadow.user_inputs or ("Input", identifier) in shadow.graph_properties:
                raise PreconditionError("input_exists", "Patch would overwrite or duplicate an exposed input.", {"index": index, "identifier": identifier})
            native_type = None
            if codec is not None:
                native_type = codec.type_from(item["type"])
                if "value" in item:
                    codec.decode(item["value"], native_type)
            entry = {
                "id": identifier,
                "category": "Input",
                "type": item["type"],
                "native_type": native_type,
                "read_only": False,
                "function_only": False,
                "created_in_patch": True,
            }
            shadow.user_inputs[identifier] = entry
            shadow.graph_properties[("Input", identifier)] = entry

        elif op == "set":
            cat = item["category"]
            pid = item["property_id"]
            if cat not in ("Input", "Output", "Annotation"):
                raise PreconditionError("invalid_category", "Use Input, Output or Annotation.", {"index": index})
            if "node" in item:
                alias = item["node"]
                if alias not in shadow.nodes:
                    raise PreconditionError("unknown_alias", "Alias is not available at this operation.", {"index": index, "alias": alias})
                snode = shadow.nodes[alias]
                if not snode.is_new:
                    if validate_live_set is not None and snode.native_node is not None:
                        validate_live_set(snode.native_node, pid, cat, item["value"])
                    else:
                        port = snode.ports.get((cat, pid))
                        if port is None:
                            raise PreconditionError("unknown_property", "Property is absent on node.", {"index": index, "node": alias, "id": pid, "category": cat})
                        if port.read_only or cat == "Output":
                            raise PreconditionError("read_only_property", "Cannot write this property.", {"index": index, "id": pid})
                        if port.function_only:
                            raise PreconditionError("function_only", "Use the native property graph for this property.", {"index": index, "id": pid})
                else:
                    port = snode.ports.get((cat, pid))
                    if port is not None:
                        if port.read_only or cat == "Output":
                            raise PreconditionError("read_only_property", "Cannot write this property.", {"index": index, "id": pid})
                        if port.function_only:
                            raise PreconditionError("function_only", "Use the native property graph for this property.", {"index": index, "id": pid})
                    if codec is not None:
                        codec.decode(item["value"])
                    deferred.append({"index": index, "check": "new node dynamic property descriptor"})
            else:
                gprop = shadow.graph_properties.get((cat, pid))
                if gprop is None:
                    raise PreconditionError("unknown_property", "Property is absent on graph.", {"index": index, "id": pid, "category": cat})
                if gprop.get("read_only") or cat == "Output":
                    raise PreconditionError("read_only_property", "Cannot write this graph property.", {"index": index, "id": pid})
                if gprop.get("function_only"):
                    raise PreconditionError("function_only", "Use the native property graph for this property.", {"index": index, "id": pid})
                if gprop.get("created_in_patch"):
                    if codec is not None:
                        codec.decode(item["value"], gprop.get("native_type"))
                elif validate_live_set is not None:
                    validate_live_set(None, pid, cat, item["value"])
                elif codec is not None:
                    codec.decode(item["value"])

        elif op == "disconnect":
            src_alias, dst_alias = item["source"], item["target"]
            if src_alias not in shadow.nodes:
                raise PreconditionError("unknown_alias", "Source alias is not available at this operation.", {"index": index, "alias": src_alias})
            if dst_alias not in shadow.nodes:
                raise PreconditionError("unknown_alias", "Target alias is not available at this operation.", {"index": index, "alias": dst_alias})
            if not isinstance(item["output"], str) or not isinstance(item["input"], str):
                raise PreconditionError("invalid_port", "Exact port IDs must be strings.", {"index": index})
            edge_key = (src_alias, item["output"], dst_alias, item["input"])
            if edge_key not in shadow.edges:
                raise PreconditionError("connection_missing", "Exact patch edge is absent at this point in the patch.", {"index": index, "edge": list(edge_key)})
            shadow.edges.remove(edge_key)

        elif op == "connect":
            src_alias, dst_alias = item["source"], item["target"]
            if src_alias not in shadow.nodes:
                raise PreconditionError("unknown_alias", "Source alias is not available at this operation.", {"index": index, "alias": src_alias})
            if dst_alias not in shadow.nodes:
                raise PreconditionError("unknown_alias", "Target alias is not available at this operation.", {"index": index, "alias": dst_alias})
            out_id, in_id = item["output"], item["input"]
            if not isinstance(out_id, str) or not isinstance(in_id, str):
                raise PreconditionError("invalid_port", "Exact port IDs must be strings.", {"index": index})
            if "replace" in item and type(item["replace"]) is not bool:
                raise PreconditionError("invalid_replace", "replace must be a boolean.", {"index": index})
            replace = bool(item.get("replace", False))

            snode = shadow.nodes[src_alias]
            tnode = shadow.nodes[dst_alias]
            out_port = snode.ports.get(("Output", out_id))
            in_port = tnode.ports.get(("Input", in_id))

            port_deferred = False
            if out_port is None:
                if not snode.is_new:
                    raise PreconditionError("unknown_property", "Output port is absent on source node.", {"index": index, "node": src_alias, "port": out_id})
                port_deferred = True
            if in_port is None:
                if not tnode.is_new:
                    raise PreconditionError("unknown_property", "Input port is absent on target node.", {"index": index, "node": dst_alias, "port": in_id})
                port_deferred = True

            if out_port is not None and not out_port.connectable:
                raise PreconditionError("not_connectable", "Source port is not connectable.", {"index": index, "node": src_alias, "port": out_id})
            if in_port is not None and not in_port.connectable:
                raise PreconditionError("not_connectable", "Target port is not connectable.", {"index": index, "node": dst_alias, "port": in_id})

            if out_port is not None and in_port is not None:
                if not out_port.dynamic_type and not in_port.dynamic_type:
                    if not (set(out_port.types) & set(in_port.types)):
                        raise PreconditionError(
                            "port_type_mismatch",
                            "No common advertised port type.",
                            {"index": index, "source": sorted(out_port.types), "target": sorted(in_port.types)},
                        )

            edge_key = (src_alias, out_id, dst_alias, in_id)
            if edge_key in shadow.edges:
                raise PreconditionError("connection_exists", "This exact connection already exists at this point in the patch.", {"index": index})

            existing_in = [e for e in shadow.edges if e[2] == dst_alias and e[3] == in_id]
            if existing_in and not replace:
                is_variadic = bool(in_port.variadic) if in_port is not None else False
                if not is_variadic:
                    raise PreconditionError(
                        "input_connected",
                        "Target single-input port is already occupied; disconnect first or pass replace=true.",
                        {"index": index, "target": dst_alias, "input": in_id},
                    )
            if replace and existing_in:
                shadow.edges.difference_update(existing_in)

            if shadow.graph_class == "SDSBSCompGraph" and _would_cycle(src_alias, dst_alias):
                raise PreconditionError("compositing_cycle", "Connection would create a compositing graph cycle.", {"index": index})

            if port_deferred:
                deferred.append({"index": index, "check": "runtime port/category/type"})
            shadow.edges.add(edge_key)

    return ValidatedPatch(
        valid=True,
        version=1,
        deferred=deferred,
        destructive=destructive,
        recovery="before-state exact reconstruction; native IDs may change" if destructive else "reverse compensations",
        shadow=shadow,
    )


class Patches:
    def state_properties(self, owner, with_graphs=False, depth=0):
        result = []
        categories = sdk("sdproperty", "SDPropertyCategory")
        node_owner = isinstance(owner, sdk("sdnode", "SDNode"))
        for category in ((categories.Input, categories.Annotation, categories.Output) if node_owner else (categories.Input, categories.Annotation)):
            declared = set()
            if node_owner:
                declared = self.declared_node_property_ids(owner, category)
            for prop in owner.getProperties(category) or []:
                if category.name == "Output" and prop.getId() in declared:
                    continue  # ordinary computed outputs are not authored state
                item = {"id": prop.getId(), "category": category.name, "type": self.codec.describe_type(prop.getType()),
                        "read_only": prop.isReadOnly(), "function_only": prop.isFunctionOnly()}
                if node_owner and prop.getId() not in declared or category.name == "Input" and isinstance(owner, sdk("sbs.sdsbsfunctiongraph", "SDSBSFunctionGraph")):
                    item["dynamic"] = True
                nested = self.property_graph(owner, prop) if with_graphs and category.name == "Input" else None
                if nested is not None:
                    self.nested_graph(nested, owner, prop)
                    item["graph"] = self.capture_graph(nested, depth + 1)
                elif category.name != "Output" and not prop.isFunctionOnly():
                    value, error = optional_native(owner.getPropertyValue, prop)
                    item["value"] = self.codec.encode_property(prop, value)
                    if error:
                        item["value_state"] = error
                if isinstance(owner, sdk("sdresource", "SDResource")):
                    item["annotations"] = {p.getId(): self.codec.encode(owner.getPropertyAnnotationValueFromId(prop, p.getId()))
                                           for p in owner.getPropertyAnnotations(prop) or [] if not p.isReadOnly()}
                if category.name == "Input" and isinstance(owner, (sdk("sbs.sdsbscompgraph", "SDSBSCompGraph"), sdk("sbs.sdsbscompnode", "SDSBSCompNode"))):
                    # The property was enumerated on this owner. ItemNotFound
                    # here means it has no inheritance entry, not that its
                    # ordinary value/default or the owner should be ignored.
                    inheritance, error = optional_native(owner.getPropertyInheritanceMethod, prop, absent=("ItemNotFound",))
                    if inheritance is not None:
                        item["inheritance"] = inheritance.name
                    elif error:
                        item["inheritance_state"] = error
                result.append(item)
        return result

    def capture_node(self, node, graph, depth=0):
        self.bind_node(node, graph)
        definition = node.getDefinition()
        item = {"alias": node.getIdentifier(), "definition_id": definition.getId() if definition else None,
                "class": cls_name(node), "position": plain_vector(node.getPosition()),
                "properties": self.state_properties(node, True, depth)}
        resource = node.getReferencedResource()
        if resource is not None:
            if isinstance(resource, sdk("sbs.sdsbsfxmapgraph", "SDSBSFxMapGraph")):
                self.nested_graph(resource, node, referenced=True)
                item["fxmap"] = self.capture_graph(resource, depth + 1)
            else:
                item["resource"] = {"package_uid": resource.getPackage().getUID(), "package_path": resource.getPackage().getFilePath(), "url": resource.getUrl()}
        return item

    def capture_graph(self, graph, depth=0):
        if depth > 32:
            raise PreconditionError("graph_depth", "Nested graph state exceeds supported depth.")
        nodes = self.nodes_native(graph)
        result = {"version": 1, "class": cls_name(graph), "context": self.graph_context(graph),
                  "properties": self.state_properties(graph),
                  "nodes": [self.capture_node(n, graph, depth) for n in nodes],
                  "connections": [dict(zip(("source", "output", "target", "input"), self.edge_key(e))) for e in self.edges(graph)],
                  "outputs": [n.getIdentifier() for n in graph.getOutputNodes()], "layout": [],
                  "metadata": self.codec.encode(self.metadata_info(graph.getMetadataDict()))}
        for obj in graph.getGraphObjects():
            info = self.object_info(obj, graph)
            info.pop("ref", None)
            if "parent_node" in info:
                info["parent_node"] = obj.getParent().getIdentifier()
            result["layout"].append(info)
        if isinstance(graph, sdk("sbs.sdsbscompgraph", "SDSBSCompGraph")):
            result.update(graph_type=graph.getGraphType(), parent_size=plain_vector(graph.getDefaultParentSize()),
                          input_order=[v.get() for v in graph.getInputIdentifiers()], output_order=[v.get() for v in graph.getOutputIdentifiers()],
                          presets=[self.preset_info(p) for p in graph.getPresets()])
        return result

    def op_graph_snapshot(self, args):
        return self.capture_graph(self.graph(args["graph"]))

    def document_fingerprint(self, *, force_full: bool = False):
        """Build document fingerprint with optional event-invalidated selective caching (D07)."""
        stats = getattr(self, "_fp_stats", None)
        if stats is None:
            stats = {"cache_hits": 0, "cache_misses": 0, "full_scans": 0, "selective_scans": 0, "sdk_graph_captures": 0}
            self._fp_stats = stats
        cache = getattr(self, "_fp_cache", None)
        if cache is None:
            cache = {}
            self._fp_cache = cache
        dirty_packages = getattr(self, "_fp_dirty_packages", None)
        if dirty_packages is None:
            dirty_packages = set()
            self._fp_dirty_packages = dirty_packages
        dirty_graphs = getattr(self, "_fp_dirty_graphs", None)
        if dirty_graphs is None:
            dirty_graphs = set()
            self._fp_dirty_graphs = dirty_graphs

        # Fall back to full scan whenever invalidation events are absent or force_full is requested.
        events_trusted = bool(getattr(self, "_fp_events_trusted", False)) and bool(getattr(self, "_callbacks", None))
        use_cache = events_trusted and not force_full
        if use_cache:
            stats["selective_scans"] += 1
        else:
            stats["full_scans"] += 1

        def strip(value):
            if isinstance(value, dict):
                if value.get("storage") == "session_handle":
                    return {"type": value["type"], "storage": "session_handle"}
                return {k: strip(v) for k, v in value.items() if k != "context"}
            return [strip(v) for v in value] if isinstance(value, list) else value

        items = []
        active_pkg_keys = set()
        for package in self.app.getPackageMgr().getUserPackages():
            pkg_uid = package.getUID()
            pkg_path = package.getFilePath()
            pkg_dirty = package.isModified()
            compiled = Path(pkg_path or "").suffix.lower() == ".sbsar"
            installed_library = self.installed_library_path(pkg_path)
            children = list(package.getChildrenResources(True))
            resource_sig = tuple((r.getUrl(), r.getFilePath()) for r in children)
            pkg_cache_key = (pkg_uid, pkg_path)
            active_pkg_keys.add(pkg_cache_key)

            pkg_cached = cache.get(pkg_cache_key)
            pkg_meta_changed = (
                pkg_cached is None
                or pkg_cached["dirty"] != pkg_dirty
                or pkg_cached["resource_sig"] != resource_sig
                or pkg_cache_key in dirty_packages
                or pkg_uid in dirty_packages
            )

            graphs = []
            graph_cache = {} if (not use_cache or pkg_meta_changed) else dict(pkg_cached["graphs"])
            new_graph_cache = {}
            for resource in children:
                if not compiled and not installed_library and isinstance(resource, sdk("sdgraph", "SDGraph")):
                    g_url = resource.getUrl()
                    g_key = (pkg_uid, g_url)
                    # Quick structural check (node count + identifiers) to catch un-evented manual UI edits.
                    node_ids = tuple(n.getIdentifier() for n in resource.getNodes() or [])
                    cached_entry = graph_cache.get(g_url) if use_cache else None
                    if (
                        use_cache
                        and cached_entry is not None
                        and not pkg_meta_changed
                        and g_key not in dirty_graphs
                        and g_url not in dirty_graphs
                        and cached_entry["node_ids"] == node_ids
                    ):
                        stats["cache_hits"] += 1
                        stripped = cached_entry["state"]
                    else:
                        stats["cache_misses"] += 1
                        stats["sdk_graph_captures"] += 1
                        stripped = strip(self.capture_graph(resource))
                    new_graph_cache[g_url] = {"node_ids": node_ids, "state": stripped}
                    graphs.append(stripped)

            cache[pkg_cache_key] = {
                "dirty": pkg_dirty,
                "resource_sig": resource_sig,
                "graphs": new_graph_cache,
            }
            items.append({
                "uid": pkg_uid,
                "path": pkg_path,
                "dirty": pkg_dirty,
                "compiled": compiled,
                "installed_library_read_only": installed_library,
                "graphs": graphs,
                "resources": list(resource_sig),
            })

        for stale in set(cache) - active_pkg_keys:
            del cache[stale]
        dirty_packages.clear()
        dirty_graphs.clear()
        return items

    def op_graph_diff(self, args):
        before, after = args["before"], args["after"]
        if before.get("version") != 1 or after.get("version") != 1:
            raise PreconditionError("snapshot_version", "Both snapshots must use version 1.")
        differences = []
        def walk(a, b, path):
            if isinstance(a, dict) and isinstance(b, dict):
                for key in sorted(set(a) | set(b)):
                    if key == "context":
                        continue
                    if key not in a:
                        differences.append({"path": path + [key], "kind": "added", "after": b[key]})
                    elif key not in b:
                        differences.append({"path": path + [key], "kind": "removed", "before": a[key]})
                    else:
                        walk(a[key], b[key], path + [key])
            elif a != b:
                differences.append({"path": path, "kind": "changed", "before": a, "after": b})
        a, b = copy.deepcopy(before), copy.deepcopy(after)
        a["nodes"] = {n["alias"]: n for n in a.get("nodes", [])}
        b["nodes"] = {n["alias"]: n for n in b.get("nodes", [])}
        walk(a, b, [])
        return {"equal": not differences, "changes": differences}

    def find_instance_resource(self, item):
        packages = [p for p in self.app.getPackageMgr().getPackages() if p.getUID() == item.get("package_uid")]
        if item.get("package_path"):
            exact = [p for p in packages if p.getFilePath() == item["package_path"]]
            packages = exact or packages
        resources = [p.findResourceFromUrl(item["url"]) for p in packages]
        resources = [r for r in resources if r is not None]
        if len(resources) != 1:
            raise PreconditionError("resource_not_unique", "Snapshot instance source must resolve uniquely in loaded packages.", item)
        return resources[0]

    def preflight_state(self, state, graph=None, depth=0):
        if depth > 32 or not isinstance(state, dict) or state.get("version") != 1:
            raise PreconditionError("snapshot_version", "Use a bounded version 1 graph snapshot.")
        if state.get("class") not in ("SDSBSCompGraph", "SDSBSFunctionGraph", "SDSBSFxMapGraph"):
            raise PreconditionError("snapshot_graph_class", "Snapshot must name a supported native graph family.")
        if graph is not None and state.get("class") != cls_name(graph):
            raise PreconditionError("graph_class_mismatch", "Snapshot belongs to another native graph family.")
        aliases = [n.get("alias") for n in state.get("nodes", [])]
        if any(not isinstance(n, str) or not n for n in aliases) or len(set(aliases)) != len(aliases):
            raise PreconditionError("invalid_alias", "Snapshot node aliases must be unique nonempty strings.")
        definitions = {d.getId() for d in graph.getNodeDefinitions()} if graph is not None else None
        for node in state.get("nodes", []):
            if "resource" in node:
                self.find_instance_resource(node["resource"])
            elif not node.get("definition_id") or (definitions is not None and node["definition_id"] not in definitions):
                raise PreconditionError("definition_unavailable", "Snapshot atomic definition is unavailable in this graph.", {"definition_id": node.get("definition_id")})
            vector(node.get("position", {"x": 0, "y": 0}), "float2")
            self.preflight_properties(node.get("properties", []), depth)
            if "fxmap" in node:
                self.preflight_state(node["fxmap"], depth=depth + 1)
        for edge in state.get("connections", []):
            if any(edge.get(k) not in aliases for k in ("source", "target")) or any(not isinstance(edge.get(k), str) for k in ("input", "output")):
                raise PreconditionError("invalid_edge", "Snapshot edge refers to missing aliases/port IDs.")
        if any(output not in aliases for output in state.get("outputs", [])):
            raise PreconditionError("invalid_output", "Snapshot output refers to a missing node alias.")
        self.preflight_properties(state.get("properties", []), depth)
        for obj in state.get("layout", []):
            kind = {"SDGraphObjectFrame": "frame", "SDGraphObjectComment": "comment", "SDGraphObjectPin": "pin"}.get(obj.get("class"))
            if kind is None or obj.get("parent_node") is not None and obj["parent_node"] not in aliases:
                raise PreconditionError("unsupported_layout", "Snapshot contains unknown layout or parent alias.")
            self.object_edits(kind, obj)
        for value in (state.get("metadata") or {}).values():
            self.codec.decode(value)
        return {"valid": True, "deferred": ["New node dynamic ports/types and property graph ownership are validated by the native API during apply."], "version": 1}

    def preflight_properties(self, properties, depth):
        for prop in properties:
            if (prop.get("category") not in ("Input", "Annotation", "Output") or not isinstance(prop.get("id"), str)
                    or prop.get("category") == "Output" and not prop.get("dynamic")):
                raise PreconditionError("invalid_property", "Snapshot properties require category and identifier.")
            if prop.get("read_only") and not prop.get("dynamic"):
                continue
            if prop.get("dynamic"):
                self.codec.type_from(prop["type"])
                if prop.get("read_only") and "graph" not in prop:
                    for value in prop.get("annotations", {}).values():
                        if value is not None:
                            self.codec.decode(value)
                    continue
            if prop.get("value_state"):
                raise PreconditionError("uncaptured_property", "Writable native state cannot be reconstructed.", {"property": prop["id"], "state": prop["value_state"]})
            if "graph" in prop:
                self.preflight_state(prop["graph"], depth=depth + 1)
            elif "value" in prop and prop["value"] is not None:
                wire = prop["value"]
                if isinstance(wire, dict) and wire.get("storage") == "property_enum_integer":
                    wire = self.codec.property_enum_wire(wire, prop["type"])
                self.codec.decode(wire)
            elif prop.get("function_only"):
                raise PreconditionError("uncaptured_function", "Function-only property has no reconstructible graph.")
            for value in prop.get("annotations", {}).values():
                if value is not None:
                    self.codec.decode(value)

    def restore_properties(self, owner, properties):
        for item in properties:
            if item.get("read_only") and not item.get("dynamic"):
                continue
            cat = sdk("sdproperty", "SDPropertyCategory")[item["category"]]
            prop = owner.getPropertyFromId(item["id"], cat)
            if prop is None:
                prop = owner.newProperty(item["id"], self.codec.type_from(item["type"]), cat)
                if prop is None:
                    raise HostError("property_restore_failed", "Native property could not be reconstructed: " + item["id"])
                if prop.getId() != item["id"]:
                    raise HostError("property_restore_identifier", "Native property creation changed the captured identifier.",
                                    {"requested_id": item["id"], "actual_id": prop.getId()})
            if "graph" in item:
                nested = self.property_graph(owner, prop)
                graph_type = item["graph"]["class"]
                if nested is None:
                    nested = owner.newPropertyGraph(prop, graph_type)
                if nested is None:
                    raise HostError("nested_restore_failed", "Native owner rejected a captured property graph.")
                self.nested_graph(nested, owner, prop)
                self.clear_graph(nested)
                self.restore_graph(nested, item["graph"])
            elif not item.get("read_only") and item.get("value") is not None:
                owner.setPropertyValue(prop, self.decode_property(prop, item["value"]))
            if "inheritance" in item:
                owner.setPropertyInheritanceMethod(prop, sdk("sdproperty", "SDPropertyInheritanceMethod")[item["inheritance"]])
            if item.get("annotations"):
                self.input_annotations(owner, prop, {k: v for k, v in item["annotations"].items() if v is not None})

    def restore_nodes(self, graph, entries):
        mapping = {}
        for item in entries:
            resource = self.find_instance_resource(item["resource"]) if "resource" in item else None
            point = vector(item.get("position", [0, 0]), "float2")
            node = self.create_node(graph, None if resource is not None else item["definition_id"], resource,
                                    [point.x, point.y])
            mapping[item["alias"]] = node
        for item in entries:
            node = mapping[item["alias"]]
            self.restore_properties(node, item.get("properties", []))
            if "fxmap" in item:
                fxmap = node.getReferencedResource()
                if not isinstance(fxmap, sdk("sbs.sdsbsfxmapgraph", "SDSBSFxMapGraph")):
                    raise HostError("fxmap_restore_failed", "Created owner did not provide its captured FX-Map graph.")
                self.nested_graph(fxmap, node, referenced=True)
                self.clear_graph(fxmap)
                self.restore_graph(fxmap, item["fxmap"])
        return mapping

    def restore_layout(self, graph, layout, mapping, created=None):
        for item in layout:
            kind = {"SDGraphObjectFrame": "frame", "SDGraphObjectComment": "comment", "SDGraphObjectPin": "pin"}[item["class"]]
            factory = sdk(item["class"].lower(), item["class"])
            obj = factory.sNewAsChild(mapping[item["parent_node"]]) if "parent_node" in item else factory.sNew(graph)
            if created is not None:
                created.append(obj)
            self.object_graphs[handle(obj)] = graph
            self.edit_object(obj, self.object_edits(kind, item))

    def restore_graph(self, graph, state, *, mode="exact"):
        if mode not in ("exact", "merge"):
            raise PreconditionError("invalid_restore_mode", "restore_graph mode must be 'exact' or 'merge'.")
        if mode == "exact":
            # Diff current user-defined inputs and remove extras created after snapshot
            # while strictly preserving built-in ($-prefixed) and read-only system properties (D01).
            cat_in = sdk("sdproperty", "SDPropertyCategory").Input
            snapshot_inputs = {p["id"] for p in state.get("properties", []) if p.get("category") == "Input"}
            is_func = isinstance(graph, sdk("sbs.sdsbsfunctiongraph", "SDSBSFunctionGraph"))
            for prop in list(graph.getProperties(cat_in) or []):
                pid = prop.getId()
                if pid in snapshot_inputs or pid.startswith("$"):
                    continue
                if prop.isReadOnly() and not is_func:
                    continue
                graph.deleteProperty(prop)
            # Diff metadata and delete newly added keys not present in snapshot.
            metadata = graph.getMetadataDict()
            if metadata is not None:
                desired_meta = state.get("metadata") or {}
                for prop in list(metadata.getProperties() or []):
                    if prop.getId() not in desired_meta:
                        metadata.deleteProperty(prop)

        if "graph_type" in state:
            graph.setGraphType(state["graph_type"])
            graph.setDefaultParentSize(vector(state["parent_size"], "int2"))
        self.restore_properties(graph, state.get("properties", []))
        mapping = self.restore_nodes(graph, state.get("nodes", []))
        for edge in state.get("connections", []):
            self.connect(graph, mapping[edge["source"]], edge["output"], mapping[edge["target"]], edge["input"])
        for node in graph.getOutputNodes():
            graph.setOutputNode(node, False)
        for alias in state.get("outputs", []):
            graph.setOutputNode(mapping[alias], True)
        self.restore_layout(graph, state.get("layout", []), mapping)
        if "presets" in state:
            for preset in list(graph.getPresets()):
                graph.deletePreset(preset.getLabel())
            for item in state["presets"]:
                preset = graph.newPreset(item["label"])
                preset.setUserTags(item["tags"])
                for key, value in self.preset_native_values(graph, item["values"]).items():
                    preset.addInput(key, value)
            for index, key in enumerate(state.get("input_order", [])):
                graph.reorderGraphInput(key, index)
            for index, key in enumerate(state.get("output_order", [])):
                graph.reorderGraphOutput(key, index)
        metadata = graph.getMetadataDict()
        if metadata is not None:
            current_metadata = self.codec.encode(self.metadata_info(metadata)) or {}
            for key, value in (state.get("metadata") or {}).items():
                if current_metadata.get(key) != value:
                    metadata.setPropertyValueFromId(key, self.codec.decode(value))
        return mapping

    def exact_restore_and_verify(self, graph, before_state):
        """Restore graph with mode='exact', remap opaque IDs, and verify canonical equality (D01)."""
        errors = []
        mapping = {}
        new_references = {}
        id_remap = {}
        remaining_diff = None
        rolled_back = "unknown"
        canonical_match = False

        # Invalidate old node refs belonging to this graph before recreating.
        if getattr(self, "ctx", None) is not None and getattr(self.ctx, "refs", None) is not None:
            stale_handles = [
                h for h, (kind, obj) in list(self.ctx.refs.objects.items())
                if kind == "node" and same(self.node_graphs.get(handle(obj)), graph)
            ]
            for h in stale_handles:
                self.ctx.refs.remove({"handle": h})
        try:
            self.clear_graph(graph)
            mapping = self.restore_graph(graph, before_state, mode="exact")
            id_remap = {node.getIdentifier(): alias for alias, node in mapping.items()}
            if getattr(self, "ctx", None) is not None and getattr(self.ctx, "refs", None) is not None:
                new_references = {alias: self.ref(node, "node") for alias, node in mapping.items()}
            else:
                new_references = {alias: node.getIdentifier() for alias, node in mapping.items()}
        except NATIVE_ERRORS as exc:
            errors.append(f"restore_failed:{exc}")
            return {
                "rolled_back": False,
                "canonical_match": False,
                "remaining_diff": None,
                "errors": errors,
                "new_references": new_references,
                "id_remap": id_remap,
                "previous_refs_invalidated": True,
                "native_ids_preserved": False,
            }

        try:
            restored = self.capture_graph(graph)
            expected_canon = canonicalize_graph_state(before_state)
            actual_canon = canonicalize_graph_state(restored, id_remap=id_remap)
            remaining_diff = diff_canonical_states(expected_canon, actual_canon)
            canonical_match = not remaining_diff
            rolled_back = True if canonical_match else False
        except NATIVE_ERRORS as exc:
            errors.append(f"verify_capture_failed:{exc}")
            rolled_back = "unknown"
            canonical_match = False

        return {
            "rolled_back": rolled_back,
            "canonical_match": canonical_match,
            "remaining_diff": remaining_diff,
            "errors": errors,
            "new_references": new_references,
            "id_remap": id_remap,
            "previous_refs_invalidated": True,
            "native_ids_preserved": False,
        }

    def clear_graph(self, graph):
        for obj in list(graph.getGraphObjects()):
            graph.deleteGraphObject(obj)
        for node in list(graph.getNodes()):
            graph.deleteNode(node)
        # Graph parameters are retained here so built-in/native properties are
        # never mistaken for removable user inputs. graph_replace handles extras.

    def clone_nodes(self, graph, nodes, offset, external_inputs):
        delta = vector(offset, "float2")
        state = self.capture_graph(graph)
        selected = {node.getIdentifier() for node in nodes}
        subset = {**state, "nodes": [copy.deepcopy(n) for n in state["nodes"] if n["alias"] in selected],
                  "connections": [e for e in state["connections"] if e["source"] in selected and e["target"] in selected],
                  "outputs": [], "properties": [], "presets": [], "metadata": {}, "layout": []}
        for node in subset["nodes"]:
            node["position"]["x"] += delta.x
            node["position"]["y"] += delta.y
        child_layout = [copy.deepcopy(o) for o in state["layout"] if o.get("parent_node") in selected]
        subset["layout"] = child_layout
        self.preflight_state(subset, graph)
        existing = {n.getIdentifier() for n in graph.getNodes()}
        created_objects = []
        try:
            mapping = self.restore_nodes(graph, subset["nodes"])
            for edge in subset["connections"]:
                self.connect(graph, mapping[edge["source"]], edge["output"], mapping[edge["target"]], edge["input"])
            if external_inputs:
                for edge in state["connections"]:
                    if edge["source"] not in selected and edge["target"] in selected:
                        self.connect(graph, graph.getNodeFromId(edge["source"]), edge["output"], mapping[edge["target"]], edge["input"])
            self.restore_layout(graph, child_layout, mapping, created_objects)
            return {"nodes": {alias: self.node_info(n, graph) for alias, n in mapping.items()},
                    "scope": "selected nodes, nested graphs, child comments and internal edges; graph output membership is unchanged"}
        except NATIVE_ERRORS as exc:
            errors = []
            for obj in reversed(created_objects):
                try:
                    graph.deleteGraphObject(obj)
                except NATIVE_ERRORS as recovery:
                    errors.append(str(recovery))
            for node in list(graph.getNodes()):
                if node.getIdentifier() not in existing:
                    try:
                        graph.deleteNode(node)
                    except NATIVE_ERRORS as recovery:
                        errors.append(str(recovery))
            return self.failure(exc, errors)

    def _shadow_snapshot_from_graph(self, graph):
        categories = sdk("sdproperty", "SDPropertyCategory")

        def describe_ports(owner):
            ports = []
            for cat in categories:
                for p in owner.getProperties(cat) or []:
                    types = list(p.getTypes() or [])
                    if p.getType() is not None and not any(t.getId() == p.getType().getId() for t in types):
                        types.insert(0, p.getType())
                    type_ids = tuple(t.getId() for t in types)
                    dyn = (not types) or any(cls_name(t) == "SDTypeVoid" for t in types)
                    ports.append(ShadowPort(
                        id=p.getId(),
                        category=cat.name,
                        connectable=bool(p.isConnectable()),
                        variadic=bool(p.isVariadic()),
                        types=type_ids,
                        dynamic_type=dyn,
                        read_only=bool(p.isReadOnly()),
                        function_only=bool(p.isFunctionOnly()),
                    ))
            return ports

        nodes = []
        for n in self.nodes_native(graph):
            defn = n.getDefinition()
            nodes.append({
                "alias": n.getIdentifier(),
                "definition_id": defn.getId() if defn else None,
                "_native": n,
                "ports": describe_ports(n),
            })

        graph_props = []
        for cat in categories:
            for p in graph.getProperties(cat) or []:
                graph_props.append({
                    "id": p.getId(),
                    "category": cat.name,
                    "read_only": bool(p.isReadOnly()),
                    "function_only": bool(p.isFunctionOnly()),
                })

        connections = [
            dict(zip(("source", "output", "target", "input"), self.edge_key(e)))
            for e in self.edges(graph)
        ]
        outputs = [n.getIdentifier() for n in graph.getOutputNodes() or []]

        descriptors = {}
        for d in graph.getNodeDefinitions() or []:
            d_ports = []
            for cat in categories:
                for p in d.getProperties(cat) or []:
                    types = list(p.getTypes() or [])
                    if p.getType() is not None and not any(t.getId() == p.getType().getId() for t in types):
                        types.insert(0, p.getType())
                    type_ids = tuple(t.getId() for t in types)
                    dyn = (not types) or any(cls_name(t) == "SDTypeVoid" for t in types)
                    d_ports.append(ShadowPort(
                        id=p.getId(),
                        category=cat.name,
                        connectable=bool(p.isConnectable()),
                        variadic=bool(p.isVariadic()),
                        types=type_ids,
                        dynamic_type=dyn,
                        read_only=bool(p.isReadOnly()),
                        function_only=bool(p.isFunctionOnly()),
                    ))
            descriptors[d.getId()] = {"ports": d_ports}

        snapshot = {
            "class": cls_name(graph),
            "nodes": nodes,
            "connections": connections,
            "properties": graph_props,
            "outputs": outputs,
        }
        return snapshot, descriptors

    def validate_patch(self, graph, patch):
        if not isinstance(patch, dict) or patch.get("version") != 1 or not isinstance(patch.get("operations"), list):
            raise PreconditionError("patch_version", "Patch requires version=1 and operations=[...].")
        snapshot, descriptors = self._shadow_snapshot_from_graph(graph)

        def validate_live_set(native_owner, pid, category, wire_value):
            owner = native_owner if native_owner is not None else graph
            prop = self.prop(owner, pid, category)
            self.writable_prop(owner, prop)
            self.decode_property(prop, wire_value)

        def is_resource_valid(obj):
            return isinstance(obj, sdk("sdresource", "SDResource"))

        compiled = compile_patch(
            snapshot,
            patch["operations"],
            descriptors,
            codec=self.codec,
            resolve_resource=self.resolve,
            validate_live_set=validate_live_set,
            validate_position=lambda pos: vector(pos, "float2"),
            is_resource_valid=is_resource_valid,
        )
        return compiled.to_dict()

    def op_graph_patch_validate(self, args):
        return self.validate_patch(self.graph(args["graph"]), args["patch"])

    def op_graph_patch_apply(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        plan = self.validate_patch(graph, args["patch"])
        # Capture exact before-state whenever destructive OR deferred dynamic checks exist
        # so exact restoration is available if reverse compensation cannot complete (D01/D02).
        capture_before = bool(plan["destructive"] or plan["deferred"])
        before = self.capture_graph(graph) if capture_before else None
        if before is not None and plan["destructive"]:
            self.preflight_state(before, graph)
        mapping = {n.getIdentifier(): n for n in self.nodes_native(graph)}
        compensation = []
        history = sdk("sdhistoryutils", "SDHistoryUtils")
        history.newTransaction("Designer MCP graph patch")
        try:
            for item in args["patch"]["operations"]:
                op = item["op"]
                if op == "create":
                    resource = self.resolve(item["resource"]) if "resource" in item else None
                    node = self.create_node(graph, item.get("definition_id"), resource, item.get("position"))
                    mapping[item["alias"]] = node
                    compensation.append(lambda n=node: graph.deleteNode(n))
                elif op == "set":
                    owner = mapping[item["node"]] if "node" in item else graph
                    prop = self.prop(owner, item["property_id"], item["category"])
                    self.writable_prop(owner, prop)
                    value, old = self.decode_property(prop, item["value"]), owner.getPropertyValue(prop)
                    compensation.append(lambda o=owner, p=prop, v=old: o.setPropertyValue(p, v))
                    owner.setPropertyValue(prop, value)
                elif op == "move":
                    node = mapping[item["node"]]
                    old = node.getPosition()
                    compensation.append(lambda n=node, p=old: n.setPosition(p))
                    node.setPosition(vector(item["position"], "float2"))
                elif op == "output":
                    node = mapping[item["node"]]
                    old = any(same(node, n) for n in graph.getOutputNodes())
                    compensation.append(lambda n=node, v=old: graph.setOutputNode(n, v))
                    graph.setOutputNode(node, item["enabled"])
                elif op == "input":
                    prop = graph.newProperty(item["identifier"], self.codec.type_from(item["type"]), sdk("sdproperty", "SDPropertyCategory").Input)
                    if prop is None:
                        raise HostError("input_creation_failed", item["identifier"])
                    compensation.append(lambda p=prop: graph.deleteProperty(p))
                    if "value" in item:
                        graph.setPropertyValue(prop, self.decode_property(prop, item["value"]))
                    self.input_annotations(graph, prop, item.get("annotations"))
                elif op == "delete":
                    graph.deleteNode(mapping.pop(item["node"]))
                else:
                    src, dst = mapping[item["source"]], mapping[item["target"]]
                    if op == "connect":
                        old = list(dst.getPropertyConnections(self.prop(dst, item["input"], "Input"))) if item.get("replace") else []
                        old = [(e.getOutputPropertyNode(), e.getOutputProperty(), e.getInputPropertyNode(), e.getInputProperty()) for e in old]
                        edge = self.connect(graph, src, item["output"], dst, item["input"], item.get("replace", False))
                        def undo(e=edge, previous=old):
                            e.disconnect()
                            for a, b, c, d in previous:
                                a.newPropertyConnection(b, c, d)
                        compensation.append(undo)
                    else:
                        matches = [e for e in self.edges(graph) if self.edge_key(e) == (src.getIdentifier(), item["output"], dst.getIdentifier(), item["input"])]
                        if not matches:
                            raise PreconditionError("connection_missing", "Exact patch edge is absent.")
                        outp, inp = self.prop(src, item["output"], "Output"), self.prop(dst, item["input"], "Input")
                        for edge in matches:
                            compensation.append(lambda a=src, b=outp, c=dst, d=inp: a.newPropertyConnection(b, c, d))
                            edge.disconnect()
            if hasattr(self, "invalidate_fingerprint"):
                self.invalidate_fingerprint(graph=graph)
            return {"aliases": {key: self.ref(n, "node") for key, n in mapping.items()}, "operations_applied": len(args["patch"]["operations"])}
        except NATIVE_ERRORS as exc:
            if plan["destructive"] and before is not None:
                verification = self.exact_restore_and_verify(graph, before)
                result = self.failure(
                    exc,
                    verification["errors"],
                    before,
                    rolled_back=verification["rolled_back"],
                    remaining_diff=verification["remaining_diff"],
                    new_references=verification["new_references"],
                    auto_retry_allowed=verification["rolled_back"] is True,
                )
                result["recovery"]["canonical_match"] = verification["canonical_match"]
                result["recovery"]["native_ids_preserved"] = False
                if verification["rolled_back"] is True:
                    result["changes_applied"] = True  # Native node IDs changed upon reconstruction
                else:
                    result["changes_applied"] = "unknown"
                if hasattr(self, "invalidate_fingerprint"):
                    self.invalidate_fingerprint(graph=graph)
                return result

            errors = []
            for undo in reversed(compensation):
                try:
                    undo()
                except NATIVE_ERRORS as recovery:
                    errors.append(str(recovery))
            if errors and before is not None:
                # Reverse compensation failed on a deferred patch; fall back to exact D01 restore.
                verification = self.exact_restore_and_verify(graph, before)
                all_errors = errors + verification["errors"]
                result = self.failure(
                    exc,
                    all_errors,
                    before,
                    rolled_back=verification["rolled_back"],
                    remaining_diff=verification["remaining_diff"],
                    new_references=verification["new_references"],
                    auto_retry_allowed=verification["rolled_back"] is True,
                )
                result["recovery"]["canonical_match"] = verification["canonical_match"]
                result["recovery"]["native_ids_preserved"] = False
                if hasattr(self, "invalidate_fingerprint"):
                    self.invalidate_fingerprint(graph=graph)
                return result

            # For non-destructive rollback with captured before-state, verify canonical equivalence!
            rolled_back = not errors
            remaining_diff = None
            if not errors and before is not None:
                try:
                    restored = self.capture_graph(graph)
                    remaining_diff = diff_canonical_states(
                        canonicalize_graph_state(before),
                        canonicalize_graph_state(restored),
                    )
                    if remaining_diff:
                        rolled_back = False
                except NATIVE_ERRORS as verify_exc:
                    errors.append(f"verify_capture_failed:{verify_exc}")
                    rolled_back = "unknown"
            result = self.failure(
                exc,
                errors,
                rolled_back=rolled_back,
                remaining_diff=remaining_diff,
                auto_retry_allowed=rolled_back is True,
            )
            if hasattr(self, "invalidate_fingerprint"):
                self.invalidate_fingerprint(graph=graph)
            return result
        finally:
            history.commitTransaction()

    def op_graph_replace(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        desired = args["snapshot"]
        self.preflight_state(desired, graph)
        before = self.capture_graph(graph)
        self.preflight_state(before, graph)
        history = sdk("sdhistoryutils", "SDHistoryUtils")
        history.newTransaction("Designer MCP replace graph")
        try:
            self.clear_graph(graph)
            mapping = self.restore_graph(graph, desired, mode="exact")
            if hasattr(self, "invalidate_fingerprint"):
                self.invalidate_fingerprint(graph=graph)
            return {"aliases": {k: self.ref(n, "node") for k, n in mapping.items()}, "native_ids_preserved": False}
        except NATIVE_ERRORS as exc:
            verification = self.exact_restore_and_verify(graph, before)
            result = self.failure(
                exc,
                verification["errors"],
                before,
                rolled_back=verification["rolled_back"],
                remaining_diff=verification["remaining_diff"],
                new_references=verification["new_references"],
                auto_retry_allowed=verification["rolled_back"] is True,
            )
            result["recovery"]["canonical_match"] = verification["canonical_match"]
            result["recovery"]["native_ids_preserved"] = False
            if verification["rolled_back"] is True:
                result["changes_applied"] = True  # Native IDs recreated; canonical content matches before
            else:
                result["changes_applied"] = "unknown"
            if hasattr(self, "invalidate_fingerprint"):
                self.invalidate_fingerprint(graph=graph)
            return result
        finally:
            history.commitTransaction()
