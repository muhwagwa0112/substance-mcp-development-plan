"""Versioned declarative graph state and compensating edits, never Python code."""
import copy
import json
from pathlib import Path

from substance_mcp_common.errors import PreconditionError, HostError
from .base import handle, same, NATIVE_ERRORS, optional_native
from .codec import sdk, cls_name, plain_vector, vector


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

    def document_fingerprint(self):
        items = []
        for package in self.app.getPackageMgr().getUserPackages():
            graphs = []
            compiled = Path(package.getFilePath() or "").suffix.lower() == ".sbsar"
            installed_library = self.installed_library_path(package.getFilePath())
            for resource in package.getChildrenResources(True):
                # Archives expose a resource interface, not editable source
                # internals. Their presence must not make every next request
                # inspect unsupported internal nodes in the global fingerprint.
                if not compiled and not installed_library and isinstance(resource, sdk("sdgraph", "SDGraph")):
                    state = self.capture_graph(resource)
                    # Session texture handles must not manufacture revisions.
                    def strip(value):
                        if isinstance(value, dict):
                            if value.get("storage") == "session_handle":
                                return {"type": value["type"], "storage": "session_handle"}
                            return {k: strip(v) for k, v in value.items() if k != "context"}
                        return [strip(v) for v in value] if isinstance(value, list) else value
                    graphs.append(strip(state))
            items.append({"uid": package.getUID(), "path": package.getFilePath(), "dirty": package.isModified(), "compiled": compiled,
                          "installed_library_read_only": installed_library, "graphs": graphs,
                          "resources": [(r.getUrl(), r.getFilePath()) for r in package.getChildrenResources(True)]})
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

    def restore_graph(self, graph, state):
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
        current_metadata = self.codec.encode(self.metadata_info(metadata)) or {}
        for key, value in (state.get("metadata") or {}).items():
            if current_metadata.get(key) != value:
                metadata.setPropertyValueFromId(key, self.codec.decode(value))
        return mapping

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

    def validate_patch(self, graph, patch):
        if not isinstance(patch, dict) or patch.get("version") != 1 or not isinstance(patch.get("operations"), list):
            raise PreconditionError("patch_version", "Patch requires version=1 and operations=[...].")
        if len(patch["operations"]) > 2048:
            raise PreconditionError("patch_too_large", "A patch may have at most 2048 operations.")
        aliases = {n.getIdentifier(): n for n in self.nodes_native(graph)}
        definitions = {d.getId(): d for d in graph.getNodeDefinitions()}
        schemas = {
            "create": ({"op", "alias", "definition_id", "resource", "position"}, {"op", "alias"}),
            "set": ({"op", "node", "property_id", "category", "value"}, {"op", "property_id", "category", "value"}),
            "connect": ({"op", "source", "output", "target", "input", "replace"}, {"op", "source", "output", "target", "input"}),
            "disconnect": ({"op", "source", "output", "target", "input"}, {"op", "source", "output", "target", "input"}),
            "move": ({"op", "node", "position"}, {"op", "node", "position"}),
            "output": ({"op", "node", "enabled"}, {"op", "node", "enabled"}),
            "input": ({"op", "identifier", "type", "value", "annotations"}, {"op", "identifier", "type"}),
            "delete": ({"op", "node"}, {"op", "node"}),
        }
        deferred, destructive = [], False
        for index, item in enumerate(patch["operations"]):
            if not isinstance(item, dict) or item.get("op") not in schemas:
                raise PreconditionError("patch_operation", "Unsupported patch operation.", {"index": index})
            allowed, required = schemas[item["op"]]
            if set(item) - allowed or required - set(item):
                raise PreconditionError("patch_fields", "Missing/unknown patch fields.", {"index": index})
            op = item["op"]
            if op == "create":
                alias = item["alias"]
                if not isinstance(alias, str) or not alias or alias in aliases:
                    raise PreconditionError("invalid_alias", "Create needs an unused nonempty alias.")
                if ("definition_id" in item) == ("resource" in item):
                    raise PreconditionError("node_source", "Create needs exactly one definition_id/resource.")
                if "definition_id" in item and item["definition_id"] not in definitions:
                    raise PreconditionError("definition_unavailable", "Atomic definition is absent from this graph.", {"id": item["definition_id"]})
                if "resource" in item:
                    resource = self.resolve(item["resource"])
                    if not isinstance(resource, sdk("sdresource", "SDResource")):
                        raise PreconditionError("resource_required", "Instance requires a resource.")
                aliases[alias] = None
            for key in ("node", "source", "target"):
                if key in item and item[key] not in aliases:
                    raise PreconditionError("unknown_alias", "Alias is not available at this operation.", {"index": index, "alias": item[key]})
            if "position" in item:
                vector(item["position"], "float2")
            if op == "set":
                owner = aliases[item["node"]] if "node" in item else graph
                if owner is not None:
                    prop = self.prop(owner, item["property_id"], item["category"])
                    self.writable_prop(owner, prop)
                    self.decode_property(prop, item["value"])
                else:
                    self.codec.decode(item["value"])
                    deferred.append({"index": index, "check": "new node dynamic property descriptor"})
            if op in ("connect", "disconnect"):
                if not all(isinstance(item[k], str) for k in ("input", "output")):
                    raise PreconditionError("invalid_port", "Exact port IDs must be strings.")
                src, dst = aliases[item["source"]], aliases[item["target"]]
                if src is not None and dst is not None and op == "connect":
                    self.check_connection(graph, src, item["output"], dst, item["input"])
                else:
                    deferred.append({"index": index, "check": "runtime port/category/type and graph cycle"})
            if op == "input":
                native = self.codec.type_from(item["type"])
                if "value" in item:
                    self.codec.decode(item["value"], native)
                if graph.getPropertyFromId(item["identifier"], sdk("sdproperty", "SDPropertyCategory").Input) is not None:
                    raise PreconditionError("input_exists", "Patch would overwrite an existing exposed input.")
            if op == "output" and type(item["enabled"]) is not bool:
                raise PreconditionError("invalid_output", "enabled must be a boolean.")
            if op == "delete":
                destructive = True
                del aliases[item["node"]]
        return {"valid": True, "version": 1, "deferred": deferred, "destructive": destructive,
                "recovery": "before-state reconstruction; native IDs may change" if destructive else "reverse compensations"}

    def op_graph_patch_validate(self, args):
        return self.validate_patch(self.graph(args["graph"]), args["patch"])

    def op_graph_patch_apply(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        plan = self.validate_patch(graph, args["patch"])
        before = self.capture_graph(graph) if plan["destructive"] else None
        if before:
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
            return {"aliases": {key: self.ref(n, "node") for key, n in mapping.items()}, "operations_applied": len(args["patch"]["operations"])}
        except NATIVE_ERRORS as exc:
            errors = []
            if before is not None:
                try:
                    self.clear_graph(graph)
                    self.restore_graph(graph, before)
                except NATIVE_ERRORS as recovery:
                    errors.append(str(recovery))
            else:
                for undo in reversed(compensation):
                    try:
                        undo()
                    except NATIVE_ERRORS as recovery:
                        errors.append(str(recovery))
            result = self.failure(exc, errors, before)
            if before is not None:
                result["changes_applied"] = True
                result["recovery"]["native_ids_preserved"] = False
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
            desired_inputs = {p["id"] for p in desired.get("properties", []) if p["category"] == "Input"}
            # Only inputs captured as writable are candidates for removal.
            for item in before.get("properties", []):
                if item["category"] == "Input" and not item["read_only"] and item["id"] not in desired_inputs:
                    graph.deleteProperty(self.prop(graph, item["id"], "Input"))
            metadata = graph.getMetadataDict()
            for prop in list(metadata.getProperties() or []):
                if prop.getId() not in (desired.get("metadata") or {}):
                    metadata.deleteProperty(prop)
            mapping = self.restore_graph(graph, desired)
            return {"aliases": {k: self.ref(n, "node") for k, n in mapping.items()}, "native_ids_preserved": False}
        except NATIVE_ERRORS as exc:
            errors = []
            try:
                self.clear_graph(graph)
                self.restore_graph(graph, before)
            except NATIVE_ERRORS as recovery:
                errors.append(str(recovery))
            result = self.failure(exc, errors, before)
            result["changes_applied"] = True
            result["recovery"]["native_ids_preserved"] = False
            return result
        finally:
            history.commitTransaction()
