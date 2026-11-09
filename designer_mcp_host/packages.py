from pathlib import Path

from substance_mcp_common.errors import PreconditionError, HostError
from .base import same, NATIVE_ERRORS
from .codec import sdk, cls_name, vector


class Packages:
    def package_info(self, package, details=False):
        result = {"ref": self.ref(package, "package"), "uid": package.getUID(),
                  "path": package.getFilePath(), "dirty": package.isModified(),
                  "user": self.unique_package(package, user=True) is not None,
                  "installed_library_read_only": self.installed_library_path(package.getFilePath()),
                  "compiled": Path(package.getFilePath() or "").suffix.lower() == ".sbsar"}
        if details:
            result.update(resources=[self.resource_info(r) for r in package.getChildrenResources(True)],
                          metadata=self.metadata_info(package.getMetadataDict()),
                          dependencies=[{"path": d.getFilePath(), "package": self.ref(d.getPackage(), "package")}
                                        for d in package.getDependencies()])
        return result

    def op_packages(self, args):
        return [self.package_info(p) for p in self.app.getPackageMgr().getPackages()]

    def op_package_create(self, args):
        package = self.app.getPackageMgr().newUserPackage()
        if package is None:
            raise HostError("package_creation_failed", "Native factory returned no package.")
        self.ctx.sync_document()
        return self.package_info(package)

    def op_package_load(self, args):
        path = self.file_path(args["path"], exists=True)
        if self.installed_library_path(path):
            return self.op_library_load({"path": path})
        if Path(path).suffix.lower() not in (".sbs", ".sbsar"):
            raise PreconditionError("invalid_package", "Load an SBS or SBSAR package.")
        manager = self.app.getPackageMgr()
        existing = manager.getUserPackageFromFilePath(path)
        if existing is not None and existing.isModified() and not args.get("discard_changes"):
            raise PreconditionError("unsaved_changes", "Refusing to reload a modified package.")
        package = manager.loadUserPackage(path, args.get("update_dependencies", True), args.get("reload_if_modified", True))
        if package is None:
            raise HostError("package_load_failed", "Native loader returned no package.")
        self.ctx.sync_document()
        return self.package_info(package, True)

    def op_package_info(self, args):
        return self.package_info(self.resolve(args["package"], "package"), True)

    def op_package_save(self, args):
        package = self.resolve(args["package"], "package")
        self.editable(package)
        mode = args.get("mode", "save")
        path = package.getFilePath()
        if mode == "save":
            if "path" in args or not path:
                raise PreconditionError("save_as_required", "Use mode=as and an explicit SBS path for Save As.")
            self.app.getPackageMgr().savePackage(package)
        else:
            if "path" not in args:
                raise PreconditionError("path_required", "Save As/copy requires a path.")
            path = self.file_path(args["path"], suffix=".sbs", overwrite=args.get("overwrite", False))
            if mode == "copy":
                self.app.getPackageMgr().saveCopyOfPackageAs(package, path)
            else:
                self.app.getPackageMgr().savePackageAs(package, path)
        if not Path(path).is_file():
            raise HostError("save_output_missing", "Native save returned without a file.")
        return {"package": self.package_info(package), "saved_path": path, "mode": mode, "bytes": Path(path).stat().st_size}

    def op_package_unload(self, args):
        package = self.resolve(args["package"], "package")
        if self.unique_package(package, user=True) is None:
            raise PreconditionError("user_package_required", "Only explicit user packages can be unloaded.")
        if package.isModified() and not args.get("discard_changes"):
            raise PreconditionError("unsaved_changes", "Package has unsaved changes.")
        uid = package.getUID()
        self.app.getPackageMgr().unloadUserPackage(package)
        self.ctx.sync_document()
        return {"unloaded_uid": uid}

    def op_catalog(self, args):
        section = args.get("section", "definitions")
        details = args.get("details", False)
        graph = self.graph(args["graph"]) if "graph" in args else None
        items = []
        if section == "definitions":
            sources = [("graph", graph.getNodeDefinitions())] if graph else [(m.getId(), m.getDefinitions()) for m in self.app.getModuleMgr().getModules()]
            for module, definitions in sources:
                for definition in definitions or []:
                    item = {"id": definition.getId(), "label": definition.getLabel(), "module": module,
                            "kind": "atomic_definition", "compatibility": "advertised_for_graph" if graph else "requires_graph_context"}
                    if details:
                        item.update(description=definition.getDescription(), properties=[self.property_info(None, p, False)
                            for cat in sdk("sdproperty", "SDPropertyCategory") for p in definition.getProperties(cat) or []])
                    items.append(item)
        elif section == "types":
            items = [{"module": m.getId(), "type": self.codec.describe_type(t)}
                     for m in self.app.getModuleMgr().getModules() for t in m.getTypes() or []]
        elif section == "resources":
            for package in self.app.getPackageMgr().getPackages():
                items.extend({**self.resource_info(r), "kind": "resource_instance_source"} for r in package.getChildrenResources(True))
        elif section == "graph_types":
            items = [{"id": d.getId(), "kind": "native_graph_definition", "property_compatibility": "native_owner_check_required"}
                     for d in self.app.getSDGraphDefinitionMgr().getGraphDefinitions()]
            comp = sdk("sbs.sdsbscompgraph", "SDSBSCompGraph")
            items += [{"id": comp.getSupportedGraphTypeAt(i), "kind": "compositing_graph_type"} for i in range(comp.getSupportedGraphTypeCount())]
        elif section == "scene_primitives":
            items = [{"id": d.getId(), "label": d.getLabel()} for d in sdk("sdresourcescene", "SDResourceScene").sGetAvailablePrimitiveDefinitions()]
        elif section == "library_files":
            root = Path(self.app.getPath(sdk("sdapplication", "SDApplicationPath").DefaultResourcesDir))
            items = [{"path": str(p), "state": "not_loaded_use_package_load", "kind": p.suffix.lower()[1:]}
                     for p in root.rglob("*") if p.is_file() and p.suffix.lower() in (".sbs", ".sbsar")]
        query = args.get("query", "").casefold()
        if query:
            import json
            items = [item for item in items if query in json.dumps(item, ensure_ascii=False).casefold()]
        offset, limit = args.get("offset", 0), args.get("limit", 100)
        return {"section": section, "total": len(items), "offset": offset, "items": items[offset:offset + limit],
                "next_offset": offset + limit if offset + limit < len(items) else None,
                "runtime_state": "catalog_observed_not_execution_validated"}

    def op_graphs(self, args):
        package = self.resolve(args["package"], "package")
        return [self.resource_info(r) for r in package.getChildrenResources(True) if isinstance(r, sdk("sdgraph", "SDGraph"))]

    def resource_parent(self, ref):
        parent = self.resolve(ref)
        if not isinstance(parent, (sdk("sdpackage", "SDPackage"), sdk("sdresourcefolder", "SDResourceFolder"))):
            raise PreconditionError("invalid_parent", "Parent must be a package or resource folder.")
        self.editable(parent)
        return parent

    def op_resources(self, args):
        parent = self.resolve(args["parent"])
        recursive = args.get("recursive", True)
        if isinstance(parent, sdk("sdpackage", "SDPackage")):
            resources = parent.getChildrenResources(recursive)
        elif isinstance(parent, sdk("sdresourcefolder", "SDResourceFolder")):
            resources = parent.getChildren(recursive)
        else:
            raise PreconditionError("invalid_parent", "Parent must be a package or folder.")
        return [self.resource_info(r) for r in resources]

    def op_resource_info(self, args):
        resource = self.resolve(args["resource"])
        if not isinstance(resource, sdk("sdresource", "SDResource")):
            raise PreconditionError("resource_required", "Expected a resource or graph reference.")
        return self.resource_info(resource, True)

    def op_resource_import(self, args):
        parent = self.resource_parent(args["parent"])
        path = self.file_path(args["path"], exists=True)
        name = {"auto": "SDResource", "bitmap": "SDResourceBitmap", "svg": "SDResourceSVG", "font": "SDResourceFont", "scene": "SDResourceScene"}[args.get("kind", "auto")]
        embed = sdk("sdresource", "EmbedMethod")[args["embed"]]
        resource = sdk(name.lower(), name).sNewFromFile(parent, path, embed)
        if resource is None:
            raise HostError("resource_import_failed", "No native resource was returned.")
        try:
            if "identifier" in args:
                resource.setIdentifier(args["identifier"])
            return self.resource_info(resource, True)
        except NATIVE_ERRORS:
            resource.delete()
            raise

    def op_resource_create(self, args):
        parent = self.resource_parent(args["parent"])
        kind = args["kind"]
        size = vector(args.get("size", [256, 256]), "int2")
        if size.x <= 0 or size.y <= 0:
            raise PreconditionError("invalid_size", "Resource pixel dimensions must be positive integers.")
        if kind == "folder":
            resource = sdk("sdresourcefolder", "SDResourceFolder").sNew(parent)
        elif kind == "bitmap":
            color = vector(args.get("color", [0, 0, 0, 1]), "ColorRGBA")
            resource = sdk("sdresourcebitmap", "SDResourceBitmap").sNew(parent, size, color)
        elif kind == "svg":
            resource = sdk("sdresourcesvg", "SDResourceSVG").sNew(parent, size)
        else:
            factory = sdk("sdresourcescene", "SDResourceScene")
            primitive = args.get("primitive_id")
            if primitive not in [d.getId() for d in factory.sGetAvailablePrimitiveDefinitions()]:
                raise PreconditionError("unknown_primitive", "Use an installed scene primitive definition.")
            resource = factory.sNewFromPrimitiveId(parent, primitive)
        if resource is None:
            raise HostError("resource_creation_failed", "Native resource factory returned no object.")
        try:
            resource.setIdentifier(args["identifier"])
            return self.resource_info(resource)
        except NATIVE_ERRORS:
            resource.delete()
            raise

    def op_resource_delete(self, args):
        resource = self.resolve(args["resource"], "resource")
        self.editable(resource)
        url = resource.getUrl()
        resource.delete()
        self.ctx.refs.remove(args["resource"])
        return {"deleted": url}

    def op_metadata(self, args):
        target = self.resolve(args["target"])
        if not isinstance(target, (sdk("sdpackage", "SDPackage"), sdk("sdresource", "SDResource"))):
            raise PreconditionError("metadata_owner", "Metadata belongs to a package/resource or resource property.")
        changing = any(args.get(k) for k in ("values", "resource_urls", "delete"))
        if changing:
            self.editable(target)
        if "property_id" in args:
            if not isinstance(target, sdk("sdresource", "SDResource")) or "category" not in args:
                raise PreconditionError("invalid_metadata_property", "Property metadata requires a resource and category.")
            self.prop(target, args["property_id"], args["category"])
            metadata = target.getPropertyMetadataDictFromId(args["property_id"], sdk("sdproperty", "SDPropertyCategory")[args["category"]])
        else:
            metadata = target.getMetadataDict()
        if metadata is None:
            raise PreconditionError("metadata_unavailable", "No metadata dictionary is exposed on this owner.")
        values = {key: self.codec.decode(value) for key, value in args.get("values", {}).items()}
        urls = {key: self.resolve(value) for key, value in args.get("resource_urls", {}).items()}
        if any(not isinstance(r, sdk("sdresource", "SDResource")) for r in urls.values()):
            raise PreconditionError("resource_required", "URL metadata requires resource refs.")
        deletes = list(args.get("delete", []))
        if set(values) & set(urls) or (set(values) | set(urls)) & set(deletes):
            raise PreconditionError("conflicting_metadata", "Metadata keys must have one action.")
        if len(deletes) != len(set(deletes)):
            raise PreconditionError("duplicate_metadata_delete", "Delete each metadata key only once.")
        for key in deletes:
            prop = metadata.getPropertyFromId(key)
            if prop is None:
                raise PreconditionError("unknown_metadata", "Cannot delete missing metadata: " + key)
        operations = [("value", key, value) for key, value in values.items()]
        operations += [("url", key, resource) for key, resource in urls.items()]
        operations += [("delete", key, None) for key in deletes]
        before = {}
        for _, key, _ in operations:
            prop = metadata.getPropertyFromId(key)
            before[key] = {"existed": prop is not None, "value": metadata.getPropertyValue(prop) if prop is not None else None}
        applied, current = [], None
        try:
            for operation, key, value in operations:
                current = {"operation": operation, "key": key}
                if operation == "value":
                    metadata.setPropertyValueFromId(key, value)
                elif operation == "url":
                    metadata.setPropertyURLFromResource(key, value)
                else:
                    metadata.deleteProperty(metadata.getPropertyFromId(key))
                applied.append(current)
            current = {"operation": "readback", "key": None}
            return self.metadata_info(metadata)
        except NATIVE_ERRORS as exc:
            errors = []
            for completed in reversed(applied):
                key, operation = completed["key"], completed["operation"]
                original = before[key]
                try:
                    if not original["existed"]:
                        prop = metadata.getPropertyFromId(key)
                        if prop is not None:
                            metadata.deleteProperty(prop)
                        continue
                    value = original["value"]
                    if value is None:
                        raise HostError("metadata_unset_restore", "No public setter recreates this existing unset metadata value.")
                    if operation == "url":
                        # SDK explicitly rejects URL writes to ordinary value
                        # keys. Its successful write therefore confirmed the
                        # existing key's URL kind; restore through that setter.
                        package = target if isinstance(target, sdk("sdpackage", "SDPackage")) else target.getPackage()
                        resource = package.findResourceFromUrl(value.get())
                        if resource is None:
                            raise HostError("metadata_url_restore", "The original URL no longer resolves to a resource.")
                        metadata.setPropertyURLFromResource(key, resource)
                    elif operation == "delete" and cls_name(value) == "SDValueString" and value.get().startswith("pkg:///"):
                        # A getter cannot distinguish a URL from an identical
                        # string. Do not silently recreate a deleted URL as a
                        # string (or the reverse) to claim full compensation.
                        raise HostError("metadata_kind_unobservable", "Deleted metadata's URL/string kind cannot be reconstructed through the installed public getters.")
                    else:
                        # Successful value writes reject existing URL keys.
                        metadata.setPropertyValueFromId(key, value)
                except NATIVE_ERRORS as recovery:
                    errors.append({"key": key, "operation": operation, "code": getattr(recovery, "code", "metadata_restore_failed"), "message": str(recovery)})
            result = self.failure(exc, errors)
            result["data"] = {"completed_operations": applied, "failed_or_readback_operation": current,
                              "recovery_scope": "reverse_compensation; native_URL_and_value_kinds_preserved_when_observable"}
            return result

    def op_value_types(self, args):
        return {"support": self.codec.support(), "type": self.codec.describe_type(self.codec.type_from(args["type"])) if "type" in args else None}

    def op_value_roundtrip(self, args):
        return self.codec.encode(self.codec.decode(args["value"]))
