from substance_mcp_common.errors import PreconditionError, HostError
from .base import handle, same, NATIVE_ERRORS, optional_native
from .codec import sdk, cls_name, vector, plain_vector


class Graphs:
    def op_graph_create(self, args):
        parent = self.resource_parent(args["parent"])
        if "graph_type" in args and args["kind"] != "compositing":
            raise PreconditionError("invalid_graph_type", "Only compositing graphs have a compositing graph type.")
        if "graph_type" in args:
            self.check_comp_type(args["graph_type"])
        factory = sdk("sbs.sdsbscompgraph", "SDSBSCompGraph") if args["kind"] == "compositing" else sdk("sbs.sdsbsfunctiongraph", "SDSBSFunctionGraph")
        graph = factory.sNew(parent)
        if graph is None:
            raise HostError("graph_creation_failed", "Native factory returned no graph.")
        try:
            graph.setIdentifier(args["identifier"])
            if "graph_type" in args:
                graph.setGraphType(args["graph_type"])
            return self.graph_info(graph)
        except NATIVE_ERRORS:
            graph.delete()
            raise

    @staticmethod
    def check_comp_type(value):
        comp = sdk("sbs.sdsbscompgraph", "SDSBSCompGraph")
        allowed = [comp.getSupportedGraphTypeAt(i) for i in range(comp.getSupportedGraphTypeCount())]
        if value not in allowed:
            raise PreconditionError("unknown_graph_type", "Graph type is not advertised by this host.", {"available": allowed})

    def op_graph_info(self, args):
        return self.graph_info(self.graph(args["graph"]))

    def op_graph_edit(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        if "graph_type" in args or "parent_size" in args:
            self.require_comp(graph)
        if "graph_type" in args:
            self.check_comp_type(args["graph_type"])
        size = vector(args["parent_size"], "int2") if "parent_size" in args else None
        if size is not None and (size.x <= 0 or size.y <= 0):
            raise PreconditionError("invalid_size", "Default parent size requires positive pixel dimensions.")
        if "identifier" in args:
            graph.setIdentifier(args["identifier"])
            self.graph_owners.pop(handle(graph), None)
        if "graph_type" in args:
            graph.setGraphType(args["graph_type"])
        if size is not None:
            graph.setDefaultParentSize(size)
        return self.graph_info(graph)

    def op_graph_delete(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        if self.graph_owners.get(handle(graph), {}).get("owner") is not None:
            raise PreconditionError("nested_graph", "Delete a property graph through its owner; an owned FX-Map graph cannot be deleted independently.")
        preflight = self.deletion_preflight(graph)
        if preflight["referenced"]:
            raise PreconditionError(
                "resource_referenced",
                "Refusing unattended deletion of a referenced graph; rebind or remove references first.",
                preflight,
            )
        if preflight["dependency_scope_incomplete"]:
            raise PreconditionError(
                "dependency_scope_incomplete",
                "Dependency scan scope is incomplete; refusing unattended graph deletion.",
                preflight,
            )
        url = graph.getUrl()
        pkg = self.package_of(graph)
        graph.delete()
        self.ctx.refs.remove(args["graph"])
        if hasattr(self, "invalidate_fingerprint"):
            self.invalidate_fingerprint(package=pkg)
        return {"deleted": url, "preflight": preflight}

    def op_graph_render_settings(self, args):
        graph = self.require_comp(self.graph(args["graph"]))
        methods = sdk("sdproperty", "SDPropertyInheritanceMethod")
        planned = []
        if "output_size" in args:
            size = args["output_size"]
            if (not isinstance(size, list) or len(size) != 2
                    or any(type(n) is not int or not 1 <= n <= 32768 or n & (n - 1) for n in size)):
                raise PreconditionError("render_size", "Output dimensions must be powers of two from 1 to 32768 pixels.")
            planned.append(("$outputsize", {"type": "int2", "value": [n.bit_length() - 1 for n in size]}))
        if "format" in args:
            prop = self.prop(graph, "$format", "Input")
            native = next((t for t in prop.getTypes() or [] if cls_name(t) == "SDTypeEnum"), None)
            if native is None:
                raise PreconditionError("render_format", "Host does not advertise a format enum on this graph.")
            planned.append(("$format", {"type": self.codec.describe_type(native), "value_id": args["format"]}))
        if "random_seed" in args:
            planned.append(("$randomseed", {"type": "int", "value": args["random_seed"]}))
        prepared = []
        for identifier, wire in planned:
            prop = self.prop(graph, identifier, "Input")
            self.writable_prop(graph, prop)
            value = self.decode_property(prop, wire)
            previous_method = graph.getPropertyInheritanceMethod(prop)
            previous_value = graph.getPropertyValue(prop)
            prepared.append((prop, value, previous_method, previous_value))
        changed = []
        try:
            for prop, value, old_method, old_value in prepared:
                changed.append((prop, old_method, old_value))
                graph.setPropertyInheritanceMethod(prop, methods.Absolute)
                graph.setPropertyValue(prop, value)
            settings = {}
            for identifier in ("$outputsize", "$format", "$randomseed"):
                prop = self.prop(graph, identifier, "Input")
                settings[identifier] = {"property": self.property_info(graph, prop),
                                        "inheritance": graph.getPropertyInheritanceMethod(prop).name}
            return {"settings": settings, "computed": False,
                    "requested_output_pixels": args.get("output_size"),
                    "size_encoding": "native_log2_exponents; requested settings use Absolute inheritance",
                    "native_texture_size": "read from compute/export; engine/device limits can change actual dimensions"}
        except NATIVE_ERRORS as exc:
            errors = []
            for prop, method, value in reversed(changed):
                try:
                    graph.setPropertyValue(prop, value)
                    graph.setPropertyInheritanceMethod(prop, method)
                except NATIVE_ERRORS as recovery:
                    errors.append(str(recovery))
            return self.failure(exc, errors)

    def op_graph_io(self, args):
        return self.io_info(self.graph(args["graph"]))

    def op_graph_io_reorder(self, args):
        graph = self.require_comp(self.graph(args["graph"]))
        self.editable(graph)
        identifiers = graph.getInputIdentifiers() if args["direction"] == "input" else graph.getOutputIdentifiers()
        identifiers = [v.get() for v in identifiers]
        if args["identifier"] not in identifiers or args["position"] >= len(identifiers):
            raise PreconditionError("invalid_io_order", "Identifier/position is absent from this graph's I/O.")
        method = graph.reorderGraphInput if args["direction"] == "input" else graph.reorderGraphOutput
        method(args["identifier"], args["position"])
        return self.io_info(graph)

    def op_graph_output(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        graph.setOutputNode(self.node(args["node"], graph), args["enabled"])
        return self.io_info(graph)

    def op_nodes(self, args):
        graph = self.graph(args["graph"])
        return [self.node_info(n, graph, args.get("details", False)) for n in self.nodes_native(graph)]

    def op_node_info(self, args):
        node = self.node(args["node"])
        return self.node_info(node, self.node_graphs[handle(node)], True)

    def create_node(self, graph, definition_id=None, resource=None, position=None):
        if bool(definition_id) == (resource is not None):
            raise PreconditionError("node_source", "Provide exactly one definition_id or resource.")
        point = vector(position, "float2") if position is not None else None
        if resource is None:
            if definition_id not in [d.getId() for d in graph.getNodeDefinitions() or []]:
                raise PreconditionError("definition_unavailable", "Definition is not advertised in this graph's context.", {"definition_id": definition_id})
            node = graph.newNode(definition_id)
        else:
            if not isinstance(resource, sdk("sdresource", "SDResource")):
                raise PreconditionError("resource_required", "Use a loaded resource reference for an instance.")
            if isinstance(resource, sdk("sbs.sdsbsfxmapgraph", "SDSBSFxMapGraph")):
                raise PreconditionError("owned_fxmap", "An owned FX-Map graph is not a library instance source.")
            node = graph.newInstanceNode(resource)
        if node is None:
            raise HostError("node_creation_failed", "Native graph rejected this node source/context.")
        self.bind_node(node, graph)
        try:
            if point is not None:
                node.setPosition(point)
        except NATIVE_ERRORS:
            graph.deleteNode(node)
            raise
        return node

    def op_node_create(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        resource = self.resolve(args["resource"]) if "resource" in args else None
        node = self.create_node(graph, args.get("definition_id"), resource, args.get("position"))
        return self.node_info(node, graph, True)

    def op_node_delete(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        node = self.node(args["node"], graph)
        identifier = node.getIdentifier()
        graph.deleteNode(node)
        self.ctx.refs.remove(args["node"])
        return {"deleted": identifier}

    def op_node_move(self, args):
        node = self.node(args["node"])
        self.editable(node)
        node.setPosition(vector(args["position"], "float2"))
        return self.node_info(node, self.node_graphs[handle(node)])

    def op_node_clone(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        nodes = [self.node(ref, graph) for ref in args["nodes"]]
        if not nodes or len({handle(n) for n in nodes}) != len(nodes):
            raise PreconditionError("clone_selection", "Use a nonempty distinct list of nodes.")
        return self.clone_nodes(graph, nodes, args.get("offset", [64, 64]), args.get("external_inputs", False))

    def op_properties(self, args):
        return self.properties_info(self.resolve(args["target"]), args.get("category"))

    def op_property_get(self, args):
        target = self.resolve(args["target"])
        prop = self.prop(target, args["property_id"], args["category"])
        return self.property_info(target, prop)

    def op_property_set(self, args):
        target = self.resolve(args["target"])
        prop = self.prop(target, args["property_id"], args["category"])
        self.writable_prop(target, prop)
        native = self.decode_property(prop, args["value"])
        target.setPropertyValue(prop, native)
        return self.property_info(target, prop)

    def op_property_create(self, args):
        target = self.resolve(args["target"])
        if not isinstance(target, (sdk("sdnode", "SDNode"), sdk("sdresource", "SDResource"))):
            raise PreconditionError("property_owner", "Dynamic properties require a native node or resource owner.")
        self.editable(target)
        category = sdk("sdproperty", "SDPropertyCategory")[args["category"]]
        if any(p.getId() == args["property_id"] for p in target.getProperties(category) or []):
            raise PreconditionError("property_exists", "Creation cannot overwrite an existing property.")
        native_type = self.codec.type_from(args["type"])
        value = self.codec.decode(args["value"], native_type) if "value" in args else None
        prop = target.newProperty(args["property_id"], native_type, category)
        if prop is None:
            raise HostError("property_creation_failed", "This native owner did not create the dynamic property.")
        try:
            if value is not None:
                self.writable_prop(target, prop)
                target.setPropertyValue(prop, value)
            result = self.property_info(target, prop)
            result.update(requested_id=args["property_id"], identifier_normalized=prop.getId() != args["property_id"])
            return result
        except NATIVE_ERRORS as exc:
            errors = []
            try:
                target.deleteProperty(prop)
            except NATIVE_ERRORS as recovery:
                errors.append(str(recovery))
            return self.failure(exc, errors)

    def op_property_delete(self, args):
        target = self.resolve(args["target"])
        if not isinstance(target, (sdk("sdnode", "SDNode"), sdk("sdresource", "SDResource"))):
            raise PreconditionError("property_owner", "Dynamic properties require a native node or resource owner.")
        self.editable(target)
        prop = self.prop(target, args["property_id"], args["category"])
        category = prop.getCategory()
        if isinstance(target, sdk("sdnode", "SDNode")):
            connected = prop.isConnectable() and bool(target.getPropertyConnections(prop))
            nested = self.property_graph(target, prop) if category.name == "Input" else None
            if connected or nested is not None:
                raise PreconditionError("property_in_use", "Disconnect ports and explicitly remove the property graph before deleting this property.")
            if prop.getId() in self.declared_node_property_ids(target, category):
                raise PreconditionError("definition_property", "Atomic definition properties cannot be removed through the dynamic property adapter.")
        elif prop.isReadOnly() and not isinstance(target, sdk("sbs.sdsbsfunctiongraph", "SDSBSFunctionGraph")):
            raise PreconditionError("read_only_property", "Cannot delete this native resource property.")
        target.deleteProperty(prop)
        if any(p.getId() == args["property_id"] for p in target.getProperties(category) or []):
            raise HostError("property_delete_readback", "Native property remained after deletion.")
        return {"deleted": args["property_id"], "category": args["category"]}

    def op_property_inheritance(self, args):
        target = self.resolve(args["target"])
        if not isinstance(target, (sdk("sbs.sdsbscompnode", "SDSBSCompNode"), sdk("sbs.sdsbscompgraph", "SDSBSCompGraph"))):
            raise PreconditionError("inheritance_unavailable", "Only compositing nodes/graphs expose inheritance methods.")
        prop = self.prop(target, args["property_id"], args["category"])
        current, state = optional_native(target.getPropertyInheritanceMethod, prop, absent=("ItemNotFound",))
        if "method" in args:
            self.writable_prop(target, prop)
            if current is None:
                raise PreconditionError("inheritance_unavailable", "This native property has no inheritance entry.", {"state": state, "property_id": prop.getId()})
            target.setPropertyInheritanceMethod(prop, sdk("sdproperty", "SDPropertyInheritanceMethod")[args["method"]])
            current = target.getPropertyInheritanceMethod(prop)
        return {"method": current.name if current is not None else None, "state": state or "available"}

    def input_annotations(self, graph, prop, values=None):
        annotations = {p.getId(): p for p in graph.getPropertyAnnotations(prop) or []}
        writes = []
        for key, value in (values or {}).items():
            if key not in annotations:
                raise PreconditionError("unknown_annotation", "Use an annotation ID advertised on this input.", {"id": key, "available": list(annotations)})
            if annotations[key].isReadOnly():
                raise PreconditionError("read_only_annotation", key)
            writes.append((key, self.decode_property(annotations[key], value)))
        for key, value in writes:
            graph.setPropertyAnnotationValueFromId(prop, key, value)
        return [{"id": key, "type": self.codec.describe_type(p.getType()),
                 "value": self.codec.encode(graph.getPropertyAnnotationValueFromId(prop, key))} for key, p in annotations.items()]

    def op_input_create(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        category = sdk("sdproperty", "SDPropertyCategory").Input
        if graph.getPropertyFromId(args["identifier"], category) is not None:
            raise PreconditionError("input_exists", "Input already exists.")
        native_type = self.codec.type_from(args["type"])
        native = self.codec.decode(args["value"], native_type) if "value" in args else None
        prop = graph.newProperty(args["identifier"], native_type, category)
        if prop is None:
            raise HostError("input_creation_failed", "Native graph did not create the input.")
        try:
            if native is not None:
                graph.setPropertyValue(prop, native)
            self.input_annotations(graph, prop, args.get("annotations"))
            return self.property_info(graph, prop)
        except NATIVE_ERRORS:
            graph.deleteProperty(prop)
            raise

    def op_input_delete(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        prop = self.prop(graph, args["identifier"], "Input")
        if prop.isReadOnly() and not isinstance(graph, sdk("sbs.sdsbsfunctiongraph", "SDSBSFunctionGraph")):
            raise PreconditionError("read_only_input", "Cannot delete this native input.")
        graph.deleteProperty(prop)
        return {"deleted": args["identifier"]}

    def op_input_annotations(self, args):
        graph = self.graph(args["graph"])
        if args.get("values"):
            self.editable(graph)
        return self.input_annotations(graph, self.prop(graph, args["identifier"], "Input"), args.get("values"))

    def property_graph_target(self, args):
        node = self.node(args["target"])
        prop = self.prop(node, args["property_id"], args["category"])
        return node, prop

    def op_property_graph_get(self, args):
        node, prop = self.property_graph_target(args)
        graph = self.property_graph(node, prop)
        if graph is None:
            return {"graph": None}
        self.nested_graph(graph, node, prop)
        return self.graph_info(graph)

    def op_property_graph_create(self, args):
        node, prop = self.property_graph_target(args)
        self.writable_prop(node, prop, function=True)
        if self.property_graph(node, prop) is not None:
            raise PreconditionError("property_graph_exists", "Creation would reset an existing graph; explicitly delete it first.")
        graph_type = args["graph_type_id"]
        manager = self.app.getSDGraphDefinitionMgr()
        if graph_type != "SDSBSFunctionGraph" and manager.getGraphDefinitionFromId(graph_type) is None:
            raise PreconditionError("unknown_graph_definition", "Use an installed graph definition ID.")
        graph = node.newPropertyGraph(prop, graph_type)
        if graph is None:
            raise HostError("property_graph_rejected", "Node/property does not support the requested graph type.")
        self.nested_graph(graph, node, prop)
        return self.graph_info(graph)

    def op_property_graph_delete(self, args):
        node, prop = self.property_graph_target(args)
        self.writable_prop(node, prop, function=True)
        if self.property_graph(node, prop) is None:
            raise PreconditionError("property_graph_missing", "There is no property graph to delete.")
        node.deletePropertyGraph(prop)
        return {"deleted_property_graph": prop.getId(), "constant": None if prop.isFunctionOnly() else self.codec.encode(node.getPropertyValue(prop))}

    def op_fxmap_graph(self, args):
        node = self.node(args["node"])
        graph = node.getReferencedResource()
        if not isinstance(graph, sdk("sbs.sdsbsfxmapgraph", "SDSBSFxMapGraph")):
            raise PreconditionError("fxmap_owner_required", "Node does not reference a native FX-Map graph.")
        self.nested_graph(graph, node, referenced=True)
        return self.graph_info(graph)

    def edges(self, graph):
        result = []
        for node in self.nodes_native(graph):
            for prop in node.getProperties(sdk("sdproperty", "SDPropertyCategory").Output) or []:
                for edge in node.getPropertyConnections(prop) or []:
                    result.append(edge)
        return result

    @staticmethod
    def edge_key(edge):
        return (edge.getOutputPropertyNode().getIdentifier(), edge.getOutputProperty().getId(),
                edge.getInputPropertyNode().getIdentifier(), edge.getInputProperty().getId())

    def op_connections(self, args):
        graph = self.graph(args["graph"])
        return [{"source": self.ref(self.bind_node(e.getOutputPropertyNode(), graph), "node"), "output": e.getOutputProperty().getId(),
                 "target": self.ref(self.bind_node(e.getInputPropertyNode(), graph), "node"), "input": e.getInputProperty().getId()} for e in self.edges(graph)]

    def check_connection(self, graph, source, output, target, input_id):
        outprop, inprop = self.prop(source, output, "Output"), self.prop(target, input_id, "Input")
        if not outprop.isConnectable() or not inprop.isConnectable():
            raise PreconditionError("not_connectable", "Both native ports must advertise connectability.")
        def types(prop):
            values = list(prop.getTypes() or [])
            if prop.getType() is not None:
                values.append(prop.getType())
            return values
        outs, ins = types(outprop), types(inprop)
        ids_out, ids_in = {t.getId() for t in outs}, {t.getId() for t in ins}
        dynamic = not outs or not ins or any(cls_name(t) == "SDTypeVoid" for t in outs + ins)
        if not dynamic and not ids_out & ids_in:
            raise PreconditionError("port_type_mismatch", "No common advertised port type.", {"source": sorted(ids_out), "target": sorted(ids_in)})
        if isinstance(graph, sdk("sbs.sdsbscompgraph", "SDSBSCompGraph")):
            adjacency = {}
            for edge in self.edges(graph):
                a, _, b, _ = self.edge_key(edge)
                adjacency.setdefault(a, set()).add(b)
            search, visited = [target.getIdentifier()], set()
            while search:
                current = search.pop()
                if current == source.getIdentifier():
                    raise PreconditionError("compositing_cycle", "Connection would create a compositing graph cycle.")
                if current not in visited:
                    visited.add(current)
                    search.extend(adjacency.get(current, ()))
        return outprop, inprop

    def connect(self, graph, source, output, target, input_id, replace=False):
        outprop, inprop = self.check_connection(graph, source, output, target, input_id)
        old = list(target.getPropertyConnections(inprop) or [])
        key = (source.getIdentifier(), output, target.getIdentifier(), input_id)
        if any(self.edge_key(e) == key for e in old):
            raise PreconditionError("connection_exists", "This exact connection already exists.")
        if old and not replace and not inprop.isVariadic():
            raise PreconditionError("input_connected", "Use replace=true to replace an occupied input.")
        restore = [(e.getOutputPropertyNode(), e.getOutputProperty(), e.getInputPropertyNode(), e.getInputProperty()) for e in old] if replace else []
        try:
            if replace and old:
                # Designer 16 can enumerate an input-side SDConnection whose
                # disconnect() returns ItemNotFound. The owning node's public
                # deletePropertyConnections API operates on that exact port.
                target.deletePropertyConnections(inprop)
            edge = source.newPropertyConnection(outprop, target, inprop)
            if edge is None:
                raise HostError("connection_rejected", "Native graph did not return a connection.")
            return edge
        except NATIVE_ERRORS as exc:
            errors = []
            if replace:
                try:
                    target.deletePropertyConnections(inprop)
                except NATIVE_ERRORS as recovery:
                    errors.append(str(recovery))
            for src, out, dst, inp in restore:
                try:
                    restored = src.newPropertyConnection(out, dst, inp)
                    if restored is None:
                        raise HostError("edge_restore_failed", "Native API returned no restored edge.")
                except NATIVE_ERRORS as recovery:
                    errors.append(str(recovery))
            if errors:
                raise HostError("connection_restore_failed", str(exc), {"recovery_errors": errors}) from exc
            raise

    def op_connection_create(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        src, dst = self.node(args["source"], graph), self.node(args["target"], graph)
        edge = self.connect(graph, src, args["output"], dst, args["input"], args.get("replace", False))
        return {"source_id": src.getIdentifier(), "output": edge.getOutputProperty().getId(),
                "target_id": dst.getIdentifier(), "input": edge.getInputProperty().getId()}

    def op_connection_remove(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        src, dst = self.node(args["source"], graph), self.node(args["target"], graph)
        key = (src.getIdentifier(), args["output"], dst.getIdentifier(), args["input"])
        matches = [e for e in self.edges(graph) if self.edge_key(e) == key]
        if not matches:
            raise PreconditionError("connection_missing", "Exact edge was not found.")
        for edge in matches:
            edge.disconnect()
        return {"removed": len(matches)}

    def preset_info(self, preset):
        return {"label": preset.getLabel(), "tags": preset.getUserTags(),
                "values": {v.getIdentifier(): self.codec.encode(v.getValue()) for v in preset.getInputs()}}

    def op_presets(self, args):
        graph = self.require_comp(self.graph(args["graph"]))
        return [self.preset_info(p) for p in graph.getPresets()]

    def preset_native_values(self, graph, values):
        return {key: self.decode_property(self.prop(graph, key, "Input"), value) for key, value in values.items()}

    def apply_input_values(self, graph, values):
        # Freeze props, check writability, and capture before values before any mutation (DS-01).
        props = {key: self.prop(graph, key, "Input") for key in values}
        for prop in props.values():
            self.writable_prop(graph, prop)
        before_native = {}
        before_encoded = {}
        for key, prop in props.items():
            val = graph.getPropertyValue(prop)
            before_native[key] = val
            before_encoded[key] = self.codec.encode(val)
        applied = []
        try:
            for key, value in values.items():
                applied.append(key)
                graph.setPropertyValue(props[key], value)
            return {key: self.codec.encode(graph.getPropertyValue(p)) for key, p in props.items()}
        except NATIVE_ERRORS as exc:
            errors = []
            unverified_keys = []
            remaining_inputs = {}
            for key in reversed(applied):
                try:
                    graph.setPropertyValue(props[key], before_native[key])
                except NATIVE_ERRORS as recovery:
                    errors.append(f"restore_input:{key}:{recovery}")
            for key in applied:
                try:
                    actual = self.codec.encode(graph.getPropertyValue(props[key]))
                    remaining_inputs[key] = actual
                    if actual != before_encoded[key]:
                        unverified_keys.append(key)
                        errors.append(f"verify_input_mismatch:{key}")
                except NATIVE_ERRORS as verify_exc:
                    unverified_keys.append(key)
                    remaining_inputs[key] = {"readback_error": str(verify_exc)}
                    errors.append(f"verify_input_readback:{key}:{verify_exc}")
            rolled_back = not errors and not unverified_keys
            result = self.failure(
                exc,
                errors,
                rolled_back=rolled_back,
                auto_retry_allowed=rolled_back,
                remaining_state={
                    "unverified_keys": unverified_keys,
                    "remaining_inputs": remaining_inputs,
                } if not rolled_back else None,
            )
            result["recovery"]["verified"] = rolled_back
            if not rolled_back:
                result["recovery"]["unverified_keys"] = unverified_keys
                result["recovery"]["remaining_inputs"] = remaining_inputs
            return result

    def op_preset_write(self, args):
        graph = self.require_comp(self.graph(args["graph"]))
        self.editable(graph)
        label = args["label"]
        replace = bool(args.get("replace", False))
        apply_flag = bool(args.get("apply", False))
        apply_scope = args.get("apply_scope", "merged")
        if apply_scope not in ("merged", "provided"):
            raise PreconditionError("invalid_apply_scope", "apply_scope must be 'merged' or 'provided'.")

        # 1. Validate inputs and freeze existing preset & target inputs BEFORE any mutation (DS-01).
        provided_native = self.preset_native_values(graph, args["values"])
        old = graph.getPreset(label)
        old_info = self.preset_info(old) if old is not None else None
        old_native = {v.getIdentifier(): v.getValue() for v in old.getInputs()} if old is not None else None

        final_wire = dict(old_info["values"]) if (old_info is not None and not replace) else {}
        final_wire.update(args["values"])
        final_native = self.preset_native_values(graph, final_wire)
        final_tags = args.get("tags", old_info["tags"] if old_info is not None else "")

        apply_targets = {}
        apply_props = {}
        before_inputs_native = {}
        before_inputs_encoded = {}
        if apply_flag:
            apply_targets = final_native if apply_scope == "merged" else provided_native
            for key in apply_targets:
                prop = self.prop(graph, key, "Input")
                self.writable_prop(graph, prop)
                apply_props[key] = prop
            for key, prop in apply_props.items():
                val = graph.getPropertyValue(prop)
                before_inputs_native[key] = val
                before_inputs_encoded[key] = self.codec.encode(val)

        # 2. Execute preset save + optional apply + final readback in ONE atomic recovery unit.
        preset_mutated = False
        applied_keys = []
        try:
            if old is not None:
                preset_mutated = True
                graph.deletePreset(label)
            preset_mutated = True
            preset = graph.newPreset(label)
            if preset is None:
                raise HostError("preset_creation_failed", "Native graph did not create preset: " + label)
            preset.setUserTags(final_tags)
            for key, value in final_native.items():
                preset.addInput(key, value)
            if apply_flag:
                for key, value in apply_targets.items():
                    applied_keys.append(key)
                    graph.setPropertyValue(apply_props[key], value)
                applied_readback = {
                    key: self.codec.encode(graph.getPropertyValue(apply_props[key]))
                    for key in apply_targets
                }
            else:
                applied_readback = None
            preset_readback = self.preset_info(preset)
            return {
                "preset": preset_readback,
                "applied": applied_readback,
                "apply_scope": apply_scope if apply_flag else None,
            }
        except NATIVE_ERRORS as exc:
            errors = []
            unverified_keys = []
            remaining_inputs = {}
            remaining_preset = None

            # Reverse-restore applied graph inputs first.
            for key in reversed(applied_keys):
                try:
                    graph.setPropertyValue(apply_props[key], before_inputs_native[key])
                except NATIVE_ERRORS as recovery:
                    errors.append(f"restore_input:{key}:{recovery}")

            # Restore prior preset (or delete newly created preset when none existed).
            if preset_mutated:
                try:
                    if graph.getPreset(label) is not None:
                        graph.deletePreset(label)
                    if old_info is not None:
                        restored_p = graph.newPreset(label)
                        if restored_p is None:
                            raise HostError("preset_restore_failed", "Native graph did not recreate original preset.")
                        restored_p.setUserTags(old_info["tags"])
                        for key, value in (old_native or {}).items():
                            restored_p.addInput(key, value)
                except NATIVE_ERRORS as recovery:
                    errors.append(f"restore_preset:{label}:{recovery}")

            # Verify input readbacks against frozen pre-mutation values.
            for key in applied_keys:
                try:
                    actual = self.codec.encode(graph.getPropertyValue(apply_props[key]))
                    remaining_inputs[key] = actual
                    if actual != before_inputs_encoded[key]:
                        unverified_keys.append(key)
                        errors.append(f"verify_input_mismatch:{key}")
                except NATIVE_ERRORS as verify_exc:
                    unverified_keys.append(key)
                    remaining_inputs[key] = {"readback_error": str(verify_exc)}
                    errors.append(f"verify_input_readback:{key}:{verify_exc}")

            # Verify preset readback against frozen pre-mutation preset.
            preset_verified = False
            try:
                observed_preset = graph.getPreset(label)
                if old_info is None:
                    if observed_preset is None:
                        preset_verified = True
                    else:
                        try:
                            remaining_preset = self.preset_info(observed_preset)
                        except NATIVE_ERRORS as read_exc:
                            remaining_preset = {"label": label, "readback_error": str(read_exc)}
                        errors.append(f"verify_preset_still_present:{label}")
                else:
                    if observed_preset is None:
                        remaining_preset = None
                        errors.append(f"verify_preset_missing:{label}")
                    else:
                        observed_info = self.preset_info(observed_preset)
                        if observed_info == old_info:
                            preset_verified = True
                        else:
                            remaining_preset = observed_info
                            errors.append(f"verify_preset_mismatch:{label}")
            except NATIVE_ERRORS as verify_exc:
                remaining_preset = {"label": label, "readback_error": str(verify_exc)}
                errors.append(f"verify_preset_readback:{label}:{verify_exc}")

            fully_rolled_back = (not errors) and (not unverified_keys) and preset_verified
            remaining_state = None
            if not fully_rolled_back:
                remaining_state = {
                    "remaining_preset": remaining_preset,
                    "unverified_keys": unverified_keys,
                    "remaining_inputs": remaining_inputs,
                }
            result = self.failure(
                exc,
                errors,
                rolled_back=fully_rolled_back,
                auto_retry_allowed=fully_rolled_back,
                remaining_state=remaining_state,
            )
            result["recovery"]["verified"] = fully_rolled_back
            result["recovery"]["preset_verified"] = preset_verified
            if not fully_rolled_back:
                result["recovery"]["remaining_preset"] = remaining_preset
                result["recovery"]["unverified_keys"] = unverified_keys
                result["recovery"]["remaining_inputs"] = remaining_inputs
            return result

    def op_preset_delete(self, args):
        graph = self.require_comp(self.graph(args["graph"]))
        self.editable(graph)
        if graph.getPreset(args["label"]) is None:
            raise PreconditionError("preset_missing", "No preset with this exact label.")
        graph.deletePreset(args["label"])
        return {"deleted": args["label"]}

    def op_preset_apply(self, args):
        graph = self.require_comp(self.graph(args["graph"]))
        self.editable(graph)
        preset = graph.getPreset(args["label"])
        if preset is None:
            raise PreconditionError("preset_missing", "No preset with this exact label.")
        values = {v.getIdentifier(): v.getValue() for v in preset.getInputs()}
        return self.apply_input_values(graph, values)

    def object_info(self, obj, graph):
        self.object_graphs[handle(obj)] = graph
        result = {"ref": self.ref(obj, "graph_object"), "class": cls_name(obj), "position": plain_vector(obj.getPosition()), "description": obj.getDescription()}
        if isinstance(obj, sdk("sdgraphobjectframe", "SDGraphObjectFrame")):
            result.update(title=obj.getTitle(), size=plain_vector(obj.getSize()), color=plain_vector(obj.getColor()))
        elif isinstance(obj, sdk("sdgraphobjectcomment", "SDGraphObjectComment")):
            parent = obj.getParent()
            if parent is not None:
                self.bind_node(parent, graph)
                result["parent_node"] = self.ref(parent, "node")
        return result

    def op_graph_objects(self, args):
        graph = self.graph(args["graph"])
        return [self.object_info(o, graph) for o in graph.getGraphObjects()]

    def object_edits(self, kind, args):
        if kind != "frame" and any(key in args for key in ("title", "size", "color")):
            raise PreconditionError("frame_only", "Only a frame has title, size or color.")
        result = {}
        for key, name in (("position", "float2"), ("size", "float2"), ("color", "ColorRGBA")):
            if key in args:
                result[key] = vector(args[key], name)
        if "size" in result and (result["size"].x < 0 or result["size"].y < 0):
            raise PreconditionError("invalid_size", "Frame dimensions must be nonnegative.")
        result.update({key: args[key] for key in ("title", "description") if key in args})
        return result

    @staticmethod
    def edit_object(obj, values):
        setters = {"position": obj.setPosition, "description": obj.setDescription}
        if isinstance(obj, sdk("sdgraphobjectframe", "SDGraphObjectFrame")):
            setters.update(title=obj.setTitle, size=obj.setSize, color=obj.setColor)
        for key, value in values.items():
            setters[key](value)

    def op_graph_object_create(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        values = self.object_edits(args["kind"], args)
        parent = self.node(args["parent_node"], graph) if "parent_node" in args else None
        if parent is not None and args["kind"] != "comment":
            raise PreconditionError("comment_only", "Only comments can be node children.")
        name = {"frame": "SDGraphObjectFrame", "comment": "SDGraphObjectComment", "pin": "SDGraphObjectPin"}[args["kind"]]
        factory = sdk(name.lower(), name)
        obj = factory.sNewAsChild(parent) if parent is not None else factory.sNew(graph)
        try:
            self.edit_object(obj, values)
            return self.object_info(obj, graph)
        except NATIVE_ERRORS:
            graph.deleteGraphObject(obj)
            raise

    def op_graph_object_edit(self, args):
        obj = self.resolve(args["object"], "graph_object")
        graph = self.object_graphs[handle(obj)]
        self.editable(graph)
        kind = "frame" if isinstance(obj, sdk("sdgraphobjectframe", "SDGraphObjectFrame")) else "other"
        self.edit_object(obj, self.object_edits(kind, args))
        return self.object_info(obj, graph)

    def op_graph_object_delete(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        obj = self.resolve(args["object"], "graph_object")
        if not same(self.object_graphs.get(handle(obj)), graph):
            raise PreconditionError("wrong_graph", "Layout object belongs to another graph.")
        graph.deleteGraphObject(obj)
        self.ctx.refs.remove(args["object"])
        return {"deleted": True}
