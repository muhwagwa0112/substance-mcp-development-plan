"""Resource reimport and explicit instance rebinding through public factories.

The SDK's file_path annotation is read-only. Relinking creates a real new
resource and remaps native instances; it does not pretend to set that field.
"""
import copy
from pathlib import Path

from substance_mcp_common.errors import HostError, PreconditionError
from .base import handle, package_key, NATIVE_ERRORS
from .codec import sdk, cls_name


class Resources:
    @staticmethod
    def resource_key(resource):
        return (package_key(resource.getPackage()), resource.getUrl())

    def resource_uses(self, resource):
        key = self.resource_key(resource)
        uses, visited, unavailable = [], set(), []
        def scan(graph, depth=0):
            if depth > 32:
                raise PreconditionError("graph_depth", "Resource dependency traversal exceeded nested graph depth.")
            graph_key = handle(graph)
            if graph_key in visited:
                return
            visited.add(graph_key)
            for node in self.nodes_native(graph):
                referenced = node.getReferencedResource()
                if referenced is not None:
                    if isinstance(referenced, sdk("sbs.sdsbsfxmapgraph", "SDSBSFxMapGraph")):
                        self.nested_graph(referenced, node, referenced=True)
                        scan(referenced, depth + 1)
                    elif self.resource_key(referenced) == key:
                        uses.append({"node": node, "graph": graph, "ref": self.ref(node, "node")})
                for prop in node.getProperties(sdk("sdproperty", "SDPropertyCategory").Input) or []:
                    nested = self.property_graph(node, prop)
                    if nested is not None:
                        self.nested_graph(nested, node, prop)
                        scan(nested, depth + 1)
        for package in self.app.getPackageMgr().getUserPackages():
            if self.installed_library_path(package.getFilePath()):
                unavailable.append({"uid": package.getUID(), "reason": "installed_library_read_only"})
                continue
            if Path(package.getFilePath() or "").suffix.lower() == ".sbsar":
                unavailable.append({"uid": package.getUID(), "reason": "compiled_package_internals"})
                continue
            for graph in package.getChildrenResources(True):
                if isinstance(graph, sdk("sdgraph", "SDGraph")):
                    scan(graph)
        return uses, unavailable

    def op_resource_dependents(self, args):
        resource = self.resource(args["resource"])
        uses, unavailable = self.resource_uses(resource)
        metadata = self.resource_metadata_candidates(resource)
        return {"resource": self.resource_info(resource), "instances": [self.node_info(u["node"], u["graph"]) for u in uses],
                "unavailable": unavailable, "scope": "loaded editable native graph instances, including nested function/FX graphs",
                "metadata_candidates": metadata, "metadata_url_kind_observable": False,
                "metadata_scope": "loaded editable package/resource/property dictionaries; URL-looking strings are candidates, not confirmed URL properties"}

    def metadata_locations(self):
        for package in self.app.getPackageMgr().getUserPackages():
            if self.installed_library_path(package.getFilePath()) or Path(package.getFilePath() or "").suffix.lower() == ".sbsar":
                continue
            for target in [package] + list(package.getChildrenResources(True)):
                kind = "package" if isinstance(target, sdk("sdpackage", "SDPackage")) else "resource"
                yield target, {"target": self.ref(target, kind)}, target.getMetadataDict()
                if kind == "package":
                    continue
                for category in sdk("sdproperty", "SDPropertyCategory"):
                    for prop in target.getProperties(category) or []:
                        yield target, {"target": self.ref(target, kind), "property_id": prop.getId(), "category": category.name}, target.getPropertyMetadataDictFromId(prop.getId(), category)

    def metadata_resource(self, target, metadata, prop):
        value = metadata.getPropertyValue(prop)
        if value is None or cls_name(value) != "SDValueString" or not value.get().startswith("pkg:///"):
            return None
        package = target if isinstance(target, sdk("sdpackage", "SDPackage")) else target.getPackage()
        # A null lookup is absence. Other native errors are not hidden as an
        # empty dependency list, and string-vs-URL kind remains ambiguous.
        return package.findResourceFromUrl(value.get())

    def resource_metadata_candidates(self, resource):
        result, key = [], self.resource_key(resource)
        for target, location, metadata in self.metadata_locations():
            if metadata is None:
                continue
            for prop in metadata.getProperties() or []:
                resolved = self.metadata_resource(target, metadata, prop)
                if resolved is not None and self.resource_key(resolved) == key:
                    result.append({**location, "key": prop.getId(), "value": self.codec.encode(metadata.getPropertyValue(prop)),
                                   "kind": "URL_or_literal_string; native_getter_does_not_distinguish"})
        return result

    def deletion_preflight(self, target_resource):
        """Comprehensive dependency preflight before deleting a resource, graph, or folder (DS-07).

        Scans nested function graphs, owned FX-Map graphs, metadata URL candidates,
        folder sub-resources, and unreadable/compiled packages. Blocks unattended
        deletion whenever referenced OR whenever scan scope is incomplete.
        """
        targets = [target_resource]
        scan_errors = []
        if isinstance(target_resource, sdk("sdresourcefolder", "SDResourceFolder")):
            try:
                targets.extend(list(target_resource.getChildren(True) or []))
            except NATIVE_ERRORS as exc:
                scan_errors.append({"scope": "folder_children", "message": str(exc)})

        target_keys = set()
        target_urls = []
        for item in targets:
            try:
                target_keys.add(self.resource_key(item))
                target_urls.append(item.getUrl())
            except NATIVE_ERRORS as exc:
                scan_errors.append({"scope": "target_identity", "message": str(exc)})

        instances = []
        metadata_candidates = []
        unreadable_packages = []
        unavailable = []
        visited_graphs = set()

        def scan_graph(graph, pkg_uid, depth=0):
            if depth > 32:
                scan_errors.append({"scope": "graph_depth", "package_uid": pkg_uid, "message": "Nested graph depth exceeded 32."})
                return
            g_handle = handle(graph)
            if g_handle in visited_graphs:
                return
            visited_graphs.add(g_handle)
            # If the graph itself is one of the deletion targets, skip scanning its own internal nodes.
            try:
                if isinstance(graph, sdk("sdresource", "SDResource")) and self.resource_key(graph) in target_keys:
                    return
            except NATIVE_ERRORS:
                pass
            try:
                nodes = self.nodes_native(graph)
            except NATIVE_ERRORS as exc:
                scan_errors.append({"scope": "graph_nodes", "package_uid": pkg_uid, "message": str(exc)})
                return
            for node in nodes:
                try:
                    referenced = node.getReferencedResource()
                except NATIVE_ERRORS as exc:
                    scan_errors.append({"scope": "node_referenced_resource", "package_uid": pkg_uid, "message": str(exc)})
                    referenced = None
                if referenced is not None:
                    if isinstance(referenced, sdk("sbs.sdsbsfxmapgraph", "SDSBSFxMapGraph")):
                        self.nested_graph(referenced, node, referenced=True)
                        scan_graph(referenced, pkg_uid, depth + 1)
                    else:
                        try:
                            ref_key = self.resource_key(referenced)
                        except NATIVE_ERRORS as exc:
                            scan_errors.append({"scope": "referenced_key", "package_uid": pkg_uid, "message": str(exc)})
                            ref_key = None
                        if ref_key in target_keys:
                            instances.append({
                                "node_id": node.getIdentifier(),
                                "graph_url": graph.getUrl() if hasattr(graph, "getUrl") else None,
                                "referenced_url": referenced.getUrl(),
                                "package_uid": pkg_uid,
                            })
                try:
                    in_props = list(node.getProperties(sdk("sdproperty", "SDPropertyCategory").Input) or [])
                except NATIVE_ERRORS as exc:
                    scan_errors.append({"scope": "node_properties", "package_uid": pkg_uid, "message": str(exc)})
                    in_props = []
                for prop in in_props:
                    try:
                        nested = self.property_graph(node, prop)
                    except NATIVE_ERRORS as exc:
                        scan_errors.append({"scope": "property_graph", "package_uid": pkg_uid, "message": str(exc)})
                        nested = None
                    if nested is not None:
                        self.nested_graph(nested, node, prop)
                        scan_graph(nested, pkg_uid, depth + 1)

        def scan_metadata(owner, location, metadata, pkg_uid):
            if metadata is None:
                return
            try:
                props = list(metadata.getProperties() or [])
            except NATIVE_ERRORS as exc:
                scan_errors.append({"scope": "metadata_properties", "package_uid": pkg_uid, "message": str(exc)})
                return
            for prop in props:
                try:
                    resolved = self.metadata_resource(owner, metadata, prop)
                    if resolved is not None and self.resource_key(resolved) in target_keys:
                        metadata_candidates.append({
                            **location,
                            "key": prop.getId(),
                            "referenced_url": resolved.getUrl(),
                            "package_uid": pkg_uid,
                        })
                except NATIVE_ERRORS as exc:
                    scan_errors.append({"scope": "metadata_resolve", "package_uid": pkg_uid, "key": prop.getId(), "message": str(exc)})

        try:
            packages = list(self.app.getPackageMgr().getUserPackages())
        except NATIVE_ERRORS as exc:
            packages = []
            unreadable_packages.append({"uid": None, "reason": "package_list_failed", "message": str(exc)})

        for package in packages:
            try:
                pkg_uid = package.getUID()
                pkg_path = package.getFilePath()
            except NATIVE_ERRORS as exc:
                unreadable_packages.append({"uid": None, "reason": "package_identity_unreadable", "message": str(exc)})
                continue
            if self.installed_library_path(pkg_path):
                unavailable.append({"uid": pkg_uid, "path": pkg_path, "reason": "installed_library_read_only"})
                continue
            if Path(pkg_path or "").suffix.lower() == ".sbsar":
                entry = {"uid": pkg_uid, "path": pkg_path, "reason": "compiled_package_internals_unreadable"}
                unreadable_packages.append(entry)
                unavailable.append(entry)
                continue
            try:
                children = list(package.getChildrenResources(True) or [])
            except NATIVE_ERRORS as exc:
                unreadable_packages.append({"uid": pkg_uid, "path": pkg_path, "reason": "package_children_unreadable", "message": str(exc)})
                continue

            # Scan package metadata.
            try:
                scan_metadata(package, {"owner": "package", "package_uid": pkg_uid}, package.getMetadataDict(), pkg_uid)
            except NATIVE_ERRORS as exc:
                unreadable_packages.append({"uid": pkg_uid, "path": pkg_path, "reason": "package_metadata_unreadable", "message": str(exc)})

            for res in children:
                if isinstance(res, sdk("sdgraph", "SDGraph")):
                    scan_graph(res, pkg_uid, 0)
                # Skip self-metadata on deletion targets themselves.
                try:
                    if self.resource_key(res) in target_keys:
                        continue
                except NATIVE_ERRORS:
                    pass
                try:
                    scan_metadata(res, {"owner": "resource", "url": res.getUrl()}, res.getMetadataDict(), pkg_uid)
                    for cat in sdk("sdproperty", "SDPropertyCategory"):
                        for prop in res.getProperties(cat) or []:
                            pmeta = res.getPropertyMetadataDictFromId(prop.getId(), cat)
                            scan_metadata(res, {"owner": "property", "url": res.getUrl(), "property_id": prop.getId(), "category": cat.name}, pmeta, pkg_uid)
                except NATIVE_ERRORS as exc:
                    scan_errors.append({"scope": "resource_metadata", "package_uid": pkg_uid, "message": str(exc)})

        referenced = bool(instances or metadata_candidates)
        incomplete = bool(unreadable_packages or scan_errors)
        return {
            "targets": target_urls,
            "instances": instances,
            "metadata_candidates": metadata_candidates,
            "unreadable_packages": unreadable_packages,
            "scan_errors": scan_errors,
            "unavailable": unavailable,
            "referenced": referenced,
            "dependency_scope_incomplete": incomplete,
            "safe_to_delete": (not referenced) and (not incomplete),
        }

    def op_resource_metadata_rebind(self, args):
        original = self.resource(args["resource"])
        replacement = self.resource(args["replacement"])
        if self.resource_key(original) == self.resource_key(replacement):
            raise PreconditionError("same_resource", "Select a distinct replacement resource.")
        bindings, seen = [], set()
        if not isinstance(args["bindings"], list) or not 1 <= len(args["bindings"]) <= 2048:
            raise PreconditionError("metadata_bindings", "Supply 1 to 2048 explicit metadata locations from resource_dependents.")
        for location in args["bindings"]:
            if not isinstance(location, dict) or set(location) - {"target", "key", "property_id", "category"} or {"target", "key"} - set(location):
                raise PreconditionError("metadata_binding_schema", "Each binding requires target/key and optional property_id/category together.")
            target = self.resolve(location["target"])
            if not isinstance(target, (sdk("sdpackage", "SDPackage"), sdk("sdresource", "SDResource"))):
                raise PreconditionError("metadata_owner", "Metadata location must belong to a package or resource.")
            self.editable(target)
            if ("property_id" in location) != ("category" in location):
                raise PreconditionError("metadata_property", "Supply property_id and category together.")
            if "property_id" in location:
                if not isinstance(target, sdk("sdresource", "SDResource")):
                    raise PreconditionError("metadata_owner", "Only resource properties expose property metadata.")
                prop = self.prop(target, location["property_id"], location["category"])
                metadata = target.getPropertyMetadataDictFromId(prop.getId(), prop.getCategory())
            else:
                metadata = target.getMetadataDict()
            if metadata is None:
                raise PreconditionError("metadata_unavailable", "Selected metadata dictionary is absent.")
            props = {p.getId(): p for p in metadata.getProperties() or []}
            prop = props.get(location["key"])
            resolved = self.metadata_resource(target, metadata, prop) if prop is not None else None
            if resolved is None or self.resource_key(resolved) != self.resource_key(original):
                raise PreconditionError("metadata_binding_changed", "Selected metadata no longer resolves to the original resource.", {"key": location["key"]})
            identity = (handle(target), location.get("property_id"), location.get("category"), location["key"])
            if identity in seen:
                raise PreconditionError("duplicate_metadata_binding", "A metadata location appears more than once.")
            seen.add(identity)
            bindings.append((target, metadata, location))
        changed, observed = [], []
        history = sdk("sdhistoryutils", "SDHistoryUtils")
        history.newTransaction("Designer MCP metadata resource rebind")
        try:
            for target, metadata, location in bindings:
                # Ordinary strings are rejected by this native setter with
                # NotSupported. Never delete/recreate a key to bypass its kind.
                metadata.setPropertyURLFromResource(location["key"], replacement)
                changed.append((metadata, location["key"]))
                prop = metadata.getPropertyFromId(location["key"])
                resolved = self.metadata_resource(target, metadata, prop)
                if resolved is None or self.resource_key(resolved) != self.resource_key(replacement):
                    raise HostError("metadata_rebind_readback", "Native metadata did not resolve to the replacement resource.")
                observed.append({**location, "value": self.codec.encode(metadata.getPropertyValue(prop)), "native_URL_setter_accepted": True})
            return {"bindings": observed, "rebound": len(observed), "original_retained": self.resource_info(original),
                    "replacement": self.resource_info(replacement), "verification_scope": "native_URL_setter_and_resource_resolution"}
        except NATIVE_ERRORS as exc:
            errors = []
            for metadata, key in reversed(changed):
                try:
                    metadata.setPropertyURLFromResource(key, original)
                except NATIVE_ERRORS as recovery:
                    errors.append(str(recovery))
            return self.failure(exc, errors)
        finally:
            history.commitTransaction()

    def resource_container(self, resource):
        package = resource.getPackage()
        wanted = self.resource_key(resource)
        def search(parent):
            children = parent.getChildrenResources(False) if isinstance(parent, sdk("sdpackage", "SDPackage")) else parent.getChildren(False)
            for child in children:
                if self.resource_key(child) == wanted:
                    return parent
                if isinstance(child, sdk("sdresourcefolder", "SDResourceFolder")):
                    result = search(child)
                    if result is not None:
                        return result
            return None
        parent = search(package)
        if parent is None:
            raise PreconditionError("resource_parent_missing", "Resource was not found in its package's public resource tree.")
        return parent

    def op_resource_reload(self, args):
        resource = self.resolve(args["resource"], "resource")
        path = args.get("path") or resource.getFilePath()
        if path and not Path(path).is_absolute() and resource.getPackage().getFilePath():
            path = str(Path(resource.getPackage().getFilePath()).parent / path)
        if not path:
            raise PreconditionError("source_path_required", "Reload requires an existing original source file or explicit path.")
        return self.op_resource_relink({**args, "path": path})

    def op_resource_relink(self, args):
        original = self.resolve(args["resource"], "resource")
        self.editable(original)
        source = self.file_path(args["path"], exists=True)
        supported = {"SDResourceBitmap": "SDResourceBitmap", "SDResourceSVG": "SDResourceSVG",
                     "SDResourceFont": "SDResourceFont", "SDResourceScene": "SDResourceScene", "SDResourceCustom": "SDResource"}
        factory_name = supported.get(cls_name(original))
        if factory_name is None:
            raise PreconditionError("relink_resource_kind", "Relink supports imported bitmap/SVG/font/scene/custom resources.")
        uses, unavailable = self.resource_uses(original)
        if "nodes" in args:
            requested = [self.node(ref) for ref in args["nodes"]]
            keys = {handle(n) for n in requested}
            actual = {handle(u["node"]) for u in uses}
            if len(keys) != len(requested) or not keys <= actual:
                raise PreconditionError("relink_instances", "Each distinct selected node must reference the explicit original resource.")
            selected = [u for u in uses if handle(u["node"]) in keys]
        else:
            selected = uses
        parent = self.resource_parent(args["parent"]) if "parent" in args else self.resource_container(original)
        identifier = args.get("identifier", original.getIdentifier() + "_relinked")
        if not identifier or identifier == original.getIdentifier():
            raise PreconditionError("relink_identifier", "Use a distinct identifier; the original resource is retained for recovery and other references.")
        snapshots, groups = [], {}
        for use in selected:
            self.editable(use["graph"])
            state = self.capture_node(use["node"], use["graph"])
            self.preflight_properties(state["properties"], 0)
            record = {**use, "state": state}
            snapshots.append(record)
            group = groups.setdefault(handle(use["graph"]), {"graph": use["graph"], "records": []})
            group["records"].append(record)
        for group in groups.values():
            graph = group["graph"]
            selected_ids = {r["node"].getIdentifier() for r in group["records"]}
            group["edges"] = [self.edge_key(e) for e in self.edges(graph) if e.getOutputPropertyNode().getIdentifier() in selected_ids or e.getInputPropertyNode().getIdentifier() in selected_ids]
            group["outputs"] = {n.getIdentifier() for n in graph.getOutputNodes()}
            group["comments"] = [copy.deepcopy(o) for o in self.capture_graph(graph)["layout"] if o.get("parent_node") in selected_ids]
        embed = sdk("sdresource", "EmbedMethod")[args["embed"]]
        replacement = None
        created, comments, reconnected, deleted = [], [], [], []
        deleting = False
        history = sdk("sdhistoryutils", "SDHistoryUtils")
        history.newTransaction("Designer MCP resource relink")
        try:
            replacement = sdk(factory_name.lower(), factory_name).sNewFromFile(parent, source, embed)
            if replacement is None or cls_name(replacement) != cls_name(original):
                raise HostError("relink_import_type", "Native import did not return the original resource family.")
            replacement.setIdentifier(identifier)
            # Native resource annotations are copied; path/identifier have
            # explicit new semantics and are never overwritten from old state.
            for prop in original.getProperties(sdk("sdproperty", "SDPropertyCategory").Annotation) or []:
                if prop.getId() in ("identifier", "file_path") or prop.isReadOnly() or prop.isFunctionOnly():
                    continue
                target_prop = replacement.getPropertyFromId(prop.getId(), prop.getCategory())
                value = original.getPropertyValue(prop)
                if target_prop is not None and not target_prop.isReadOnly() and value is not None:
                    replacement.setPropertyValue(target_prop, value)
            source_ref = {"package_uid": replacement.getPackage().getUID(), "package_path": replacement.getPackage().getFilePath(), "url": replacement.getUrl()}
            for group in groups.values():
                mapping = {}
                group["mapping"] = mapping
                graph = group["graph"]
                for record in group["records"]:
                    state = copy.deepcopy(record["state"])
                    state["resource"] = source_ref
                    # These installed atomic properties hold the actual source
                    # resource URL. Restoring the old URL would silently undo
                    # newInstanceNode(replacement)'s native binding.
                    binding_ids = {"SDResourceBitmap": {"bitmapresourcepath"},
                                   "SDResourceSVG": {"vectorresourcepath"}}.get(cls_name(original), set())
                    for prop in state["properties"]:
                        if prop["category"] == "Input" and prop["id"] in binding_ids:
                            value = prop.get("value")
                            if not value or value.get("value") != original.getUrl():
                                raise PreconditionError("relink_binding_state", "Captured native binding does not match its referenced resource.", {"property_id": prop["id"]})
                            value["value"] = replacement.getUrl()
                    point = record["node"].getPosition()
                    node = self.create_node(graph, resource=replacement, position=[point.x, point.y])
                    created.append((graph, node))
                    mapping[state["alias"]] = node
                    self.restore_properties(node, state["properties"])
                    observed = node.getReferencedResource()
                    if observed is None or self.resource_key(observed) != self.resource_key(replacement):
                        raise HostError("relink_binding_failed", "Native instance readback does not reference the replacement resource.")
                for src_id, output, dst_id, input_id in group["edges"]:
                    old_src, old_dst = graph.getNodeFromId(src_id), graph.getNodeFromId(dst_id)
                    src = mapping.get(src_id, old_src)
                    dst = mapping.get(dst_id, old_dst)
                    replacing_old_input = dst_id not in mapping
                    edge = self.connect(graph, src, output, dst, input_id, replace=replacing_old_input)
                    reconnected.append((edge, old_src, output, old_dst, input_id, replacing_old_input))
                new_comments = []
                try:
                    self.restore_layout(graph, group["comments"], mapping, new_comments)
                finally:
                    comments.extend((graph, obj) for obj in new_comments)
                for old_id, new_node in mapping.items():
                    if old_id in group["outputs"]:
                        graph.setOutputNode(new_node, True)
            # All reconstructed values and ports exist before originals are
            # deleted. Native IDs change; no rollback of IDs is claimed.
            deleting = True
            for record in snapshots:
                record["graph"].deleteNode(record["node"])
                self.ctx.refs.remove(record["ref"])
                deleted.append(record["state"]["alias"])
            return {"resource": self.resource_info(replacement, True), "original_retained": self.resource_info(original),
                    "nodes": {str(key): {alias: self.node_info(node, group["graph"]) for alias, node in group["mapping"].items()} for key, group in groups.items()},
                    "native_ids_preserved": False, "rebound_instances": len(snapshots), "untargeted_instances": len(uses) - len(snapshots),
                    "metadata_url_bindings": "retained on original resource; no unsupported URL-kind conversion",
                    "unavailable": unavailable, "reloaded_from": source}
        except NATIVE_ERRORS as exc:
            if deleting:
                return {"status": "partial_failure", "changes_applied": True,
                        "error": {"code": getattr(exc, "code", "relink_commit_failed"), "message": str(exc)},
                        "recovery": {"original_resource_retained": self.resource_info(original), "deleted_node_ids": deleted,
                                     "before_nodes": [r["state"] for r in snapshots], "replacement": self.resource_info(replacement) if replacement else None,
                                     "message": "Some originals may have been deleted; replacement nodes are retained. Inspect affected graphs before recovery."}}
            errors = []
            for edge, old_src, output, old_dst, input_id, replaced in reversed(reconnected):
                try:
                    edge.disconnect()
                    if replaced:
                        restored = old_src.newPropertyConnection(self.prop(old_src, output, "Output"), old_dst, self.prop(old_dst, input_id, "Input"))
                        if restored is None:
                            raise HostError("edge_restore_failed", "Native API returned no restored edge.")
                except NATIVE_ERRORS as recovery:
                    errors.append(str(recovery))
            for graph, obj in reversed(comments):
                try:
                    graph.deleteGraphObject(obj)
                except NATIVE_ERRORS as recovery:
                    errors.append(str(recovery))
            for graph, node in reversed(created):
                try:
                    graph.deleteNode(node)
                except NATIVE_ERRORS as recovery:
                    errors.append(str(recovery))
            if replacement is not None and not errors:
                try:
                    replacement.delete()
                except NATIVE_ERRORS as recovery:
                    errors.append(str(recovery))
            return self.failure(exc, errors)
        finally:
            history.commitTransaction()
