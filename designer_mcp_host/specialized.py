"""Owner-aware entry points built on the public graph domain primitives."""
from pathlib import Path

from substance_mcp_common.errors import PreconditionError, HostError
from .base import handle, NATIVE_ERRORS
from .codec import sdk, cls_name


class Specialized:
    def op_function_context(self, args):
        graph = self.graph(args["graph"])
        if not isinstance(graph, sdk("sbs.sdsbsfunctiongraph", "SDSBSFunctionGraph")):
            raise PreconditionError("function_graph_required", "Reference must resolve to an actual native function graph.")
        info = self.graph_owners.get(handle(graph), {})
        owner, prop = info.get("owner"), info.get("property")
        result = {"graph": self.graph_info(graph), "standalone": owner is None,
                  "definitions": self.op_catalog({"graph": args["graph"], "section": "definitions", "limit": 500}),
                  "iteration_semantics": "native function graph rules; no compositing DAG cycle restriction is imposed"}
        if owner is not None:
            result["owner"] = self.node_info(owner, self.node_graphs[handle(owner)])
            result["expected_output"] = self.property_info(None, prop, False) if prop else None
            result["context_state"] = "owner_property_confirmed; result typing and sampling semantics enforced by native definitions"
        return result

    def create_owner_graph(self, args, pixel=False):
        graph = self.require_comp(self.graph(args["graph"]))
        self.editable(graph)
        definition = "sbs::compositing::pixelprocessor" if pixel else args["definition_id"]
        owner = self.create_node(graph, definition, position=args.get("position"))
        try:
            if pixel:
                prop = self.prop(owner, args["property_id"], "Input")
                self.writable_prop(owner, prop, function=True)
                nested = self.property_graph(owner, prop)
                if nested is None:
                    nested = owner.newPropertyGraph(prop, "SDSBSFunctionGraph")
                if not isinstance(nested, sdk("sbs.sdsbsfunctiongraph", "SDSBSFunctionGraph")):
                    raise HostError("pixel_function_unavailable", "The selected owner/property did not provide a function graph.")
                self.nested_graph(nested, owner, prop)
            else:
                nested = owner.getReferencedResource()
                if not isinstance(nested, sdk("sbs.sdsbsfxmapgraph", "SDSBSFxMapGraph")):
                    raise HostError("fxmap_owner_rejected", "Created node did not expose an owned native FX-Map graph.")
                self.nested_graph(nested, owner, referenced=True)
            applied = self.op_graph_patch_apply({"graph": self.ref(nested, "graph"), "patch": args["patch"]}) if "patch" in args else None
            if isinstance(applied, dict) and applied.get("status") == "partial_failure":
                # The outer owner is new, so deleting it also removes all its
                # nested effects regardless of inner compensation limits.
                graph.deleteNode(owner)
                applied["changes_applied"] = False
                applied["recovery"] = {"rolled_back": True, "owner_deleted": True, "inner_result": applied.get("recovery")}
                return applied
            return {"owner": self.node_info(owner, graph, True), "graph": self.graph_info(nested), "patch": applied,
                    "native_context_confirmed": True, "visual_output_verified": False}
        except NATIVE_ERRORS as exc:
            errors = []
            try:
                graph.deleteNode(owner)
            except NATIVE_ERRORS as recovery:
                errors.append(str(recovery))
            return self.failure(exc, errors)

    def op_fxmap_create(self, args):
        return self.create_owner_graph(args)

    def op_pixel_processor_create(self, args):
        return self.create_owner_graph(args, pixel=True)

    def op_sdf_catalog(self, args):
        query = args.get("query", "sdf").casefold()
        resources = []
        for package in self.app.getPackageMgr().getPackages():
            for resource in package.getChildrenResources(True):
                if query in (resource.getIdentifier() + " " + resource.getUrl()).casefold():
                    resources.append(self.resource_info(resource))
        root = Path(self.app.getPath(sdk("sdapplication", "SDApplicationPath").DefaultResourcesDir))
        definitions = self.op_catalog({"section": "definitions", "graph": args["graph"], "query": query, "limit": 500}) if "graph" in args else None
        if args.get("scan_contents", True):
            return self.queue_library_search(root, query, resources, definitions, args)
        files = [str(p) for p in root.rglob("*") if p.is_file() and p.suffix.lower() in (".sbs", ".sbsar") and query in str(p).casefold()]
        return {"loaded_resources": resources, "library_files": files, "definitions": definitions,
                "state": "filename_candidates_only; contents_not_scanned", "next_step": "Use scan_contents=true to discover functions inside generically named source libraries.",
                "preview_state": "3D viewer/SDF outcome is not established by graph connectivity"}

    def op_sdf_instantiate(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        if not isinstance(graph, sdk("sbs.sdsbsfunctiongraph", "SDSBSFunctionGraph")):
            raise PreconditionError("function_context_required", "SDF function resources require an explicit function graph context.")
        resource = self.resolve(args["resource"])
        node = self.create_node(graph, resource=resource, position=args.get("position"))
        return {"node": self.node_info(node, graph, True), "native_instance_created": True,
                "sdf_semantics": "selected library resource; no name-only SDF capability assertion", "visual_result_verified": False}

    def op_sdf_renderer_create(self, args):
        graph = self.require_comp(self.graph(args["graph"]))
        self.editable(graph)
        resource = self.resolve(args["resource"])
        if not isinstance(resource, sdk("sbs.sdsbscompgraph", "SDSBSCompGraph")):
            raise PreconditionError("sdf_renderer_resource", "Select an actual compositing library graph, such as the installed 3d_viewer resource.")
        owner = self.create_node(graph, resource=resource, position=args.get("position"))
        try:
            values = []
            for identifier, value in args.get("parameters", {}).items():
                prop = self.prop(owner, identifier, "Input")
                self.writable_prop(owner, prop)
                values.append((prop, self.decode_property(prop, value)))
            scene = self.prop(owner, args["property_id"], "Input")
            self.writable_prop(owner, scene, function=True)
            nested = self.property_graph(owner, scene)
            if nested is None:
                nested = owner.newPropertyGraph(scene, "SDSBSFunctionGraph")
            if not isinstance(nested, sdk("sbs.sdsbsfunctiongraph", "SDSBSFunctionGraph")):
                raise HostError("sdf_renderer_context", "Native renderer input did not expose a function graph.")
            self.nested_graph(nested, owner, scene)
            for prop, value in values:
                owner.setPropertyValue(prop, value)
            applied = self.op_graph_patch_apply({"graph": self.ref(nested, "graph"), "patch": args["patch"]}) if "patch" in args else None
            if applied and applied.get("status") == "partial_failure":
                graph.deleteNode(owner)
                return {**applied, "changes_applied": False,
                        "recovery": {"rolled_back": True, "new_owner_deleted": True, "inner_result": applied.get("recovery")}}
            return {"owner": self.node_info(owner, graph, True), "scene_graph": self.graph_info(nested), "patch": applied,
                    "parameters": {p.getId(): self.codec.encode(owner.getPropertyValue(p)) for p, _ in values},
                    "native_function_context_confirmed": True, "computed": False, "render_pixels_verified": False,
                    "route": "installed_compositing_library_renderer; independent_of_GPU_viewer_UI"}
        except NATIVE_ERRORS as exc:
            errors = []
            try:
                graph.deleteNode(owner)
            except NATIVE_ERRORS as recovery:
                errors.append(str(recovery))
            return self.failure(exc, errors)

    def op_recipe_apply(self, args):
        graph = self.graph(args["graph"])
        self.editable(graph)
        recipe = args["recipe"]
        if (not isinstance(recipe, dict) or recipe.get("version") != 1 or not isinstance(recipe.get("id"), str)
                or not isinstance(recipe.get("patch"), dict) or set(recipe) - {"id", "version", "requirements", "patch"}):
            raise PreconditionError("recipe_schema", "Recipe requires id, version=1, patch and optional requirements list.")
        definitions = {d.getId(): d for d in graph.getNodeDefinitions()}
        requirements = recipe.get("requirements", [])
        if not isinstance(requirements, list):
            raise PreconditionError("recipe_requirements", "requirements must be a list.")
        for requirement in requirements:
            if not isinstance(requirement, dict) or set(requirement) - {"definition_id", "inputs", "outputs"}:
                raise PreconditionError("recipe_requirement", "A requirement declares definition_id and optional input/output port-to-type-ID maps.")
            identifier = requirement.get("definition_id")
            if identifier not in definitions:
                query = str(identifier).split("::")[-1].casefold()
                alternatives = [{"id": d.getId(), "label": d.getLabel()} for d in definitions.values()
                                if query in (d.getId() + " " + d.getLabel()).casefold()]
                raise PreconditionError("recipe_definition_missing", "Recipe definition is unavailable; no substitution was made.", {"id": identifier, "candidates": alternatives})
            definition = definitions[identifier]
            for field, category in (("inputs", "Input"), ("outputs", "Output")):
                requested = requirement.get(field, {})
                if not isinstance(requested, dict):
                    raise PreconditionError("recipe_ports", "Input/output requirements must map exact port IDs to native type IDs (or null).")
                for prop_id, type_id in requested.items():
                    prop = definition.getPropertyFromId(prop_id, sdk("sdproperty", "SDPropertyCategory")[category])
                    if prop is None:
                        raise PreconditionError("recipe_port_missing", "Recipe port is absent from installed definition.", {"definition": identifier, "category": category, "port": prop_id})
                    types = {t.getId() for t in prop.getTypes() or []}
                    if prop.getType() is not None:
                        types.add(prop.getType().getId())
                    if type_id is not None and type_id not in types:
                        raise PreconditionError("recipe_port_type", "Recipe port type differs from the installed definition.", {"port": prop_id, "expected": type_id, "actual": sorted(types)})
        result = self.op_graph_patch_apply({"graph": args["graph"], "patch": recipe["patch"]})
        result["recipe"] = {"id": recipe["id"], "version": 1}
        return result
