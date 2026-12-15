import json
import functools
from pathlib import Path

from sd.api.apiexception import APIException

from substance_mcp_common.errors import HostError, PreconditionError
from .codec import Codec, sdk, cls_name, vector, plain_vector
from .diagnostics import own_trace

NATIVE_ERRORS = (Exception, APIException)


def native_boundary(function):
    @functools.wraps(function)
    def call(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except HostError:
            raise
        except APIException as exc:
            code = getattr(exc, "mErrorCode", None)
            raise HostError("designer_native_error", str(exc),
                            {"native_code": code.name if code else None, "trace": own_trace(exc)}) from exc
        except Exception as exc:
            raise HostError("designer_adapter_error", str(exc),
                            {"python_exception": type(exc).__name__, "trace": own_trace(exc)}) from exc
    return call


def optional_native(function, *args, absent=()):
    """Only documented absence/unsupported reads become a capability result."""
    try:
        return function(*args), None
    except APIException as exc:
        code = getattr(exc, "mErrorCode", None)
        if code is not None and code.name in ("NotSupported", "DataIsFunctionOnly", "NotImplemented", *absent):
            return None, code.name
        raise


def package_key(package):
    uid = package.getUID()
    # Designer's compiled archives actually return the zero GUID. It cannot
    # identify two distinct archives. Source package UIDs stay path-independent.
    if uid and uid.strip("{}").replace("-", "").strip("0"):
        return ("uid", uid)
    path = package.getFilePath()
    if path:
        return ("path_without_uid", str(Path(path).resolve()).casefold())
    raise PreconditionError("package_identity_missing", "Native package has neither a usable UID nor a file path.")


def handle(obj):
    """Logical object key, never the SDK's transient wrapper mHandle.

    Nodes/nested graphs receive an owner-scoped key when enumerated. Objects
    without a public identity keep only their retained Python wrapper identity.
    """
    key = getattr(obj, "_mcp_identity", None)
    if key is not None:
        return key
    if isinstance(obj, sdk("sdpackage", "SDPackage")):
        return ("package", package_key(obj))
    if isinstance(obj, sdk("sdresource", "SDResource")):
        return ("resource", package_key(obj.getPackage()), obj.getUrl())
    return ("retained_wrapper", id(obj))


def same(a, b):
    if a is None or b is None:
        return False
    if isinstance(a, sdk("sdpackage", "SDPackage")) and isinstance(b, sdk("sdpackage", "SDPackage")):
        return package_key(a) == package_key(b)
    if isinstance(a, sdk("sdnode", "SDNode")) and isinstance(b, sdk("sdnode", "SDNode")):
        # Used only for membership/output queries inside one explicit graph.
        # Cross-graph comparisons use the graph owner keys in Base.node.
        return a.getIdentifier() == b.getIdentifier() and cls_name(a) == cls_name(b)
    return handle(a) == handle(b)


class Base:
    def bind_node(self, node, graph):
        node._mcp_identity = ("node", handle(graph), node.getIdentifier())
        self.node_graphs[handle(node)] = graph
        return node

    def unique_package(self, package, user=False):
        packages = self.app.getPackageMgr().getUserPackages() if user else self.app.getPackageMgr().getPackages()
        key = package_key(package)
        matches = [p for p in packages if package_key(p) == key]
        if len(matches) > 1:
            raise PreconditionError("ambiguous_package_identity", "More than one loaded package has this public identity; refusing to conflate them.", {"uid": package.getUID(), "paths": [p.getFilePath() for p in matches]})
        return matches[0] if matches else None

    def ref(self, obj, kind):
        if obj is None:
            return None
        if kind == "package":
            key = package_key(obj)
        elif kind in ("graph", "resource"):
            if kind == "graph":
                context = self.graph_context(obj)
                key = [package_key(self.package_of(obj)), context["root_graph"], context["path"]]
            else:
                key = [package_key(obj.getPackage()), obj.getUrl()]
        elif kind == "node":
            graph = self.node_graphs.get(handle(obj))
            if graph is None:
                raise HostError("missing_owner", "Node has no registered graph owner.")
            context = self.graph_context(graph)
            key = [package_key(self.package_of(graph)), context["root_graph"], context["path"], obj.getIdentifier()]
        else:
            key = handle(obj)
        return self.ctx.refs.put(obj, kind, key=json.dumps(key, sort_keys=True))

    def resolve(self, ref, kind=None):
        if not isinstance(ref, dict):
            raise PreconditionError("invalid_reference", "An opaque session reference is required.")
        return self.ctx.refs.resolve(ref, kind)

    def resource(self, ref):
        # Catalog graph references are also SDResources. Keep their graph
        # identity/owner validation instead of requiring another opaque kind.
        resource = self.resolve(ref)
        if not isinstance(resource, sdk("sdresource", "SDResource")):
            raise PreconditionError("resource_required", "Reference must resolve to a native SDResource, including graph resources.")
        return resource

    def declared_node_property_ids(self, node, category):
        # node.getDefinition() includes properties dynamically added to that
        # instance. Compare with the owning graph's advertised definitions,
        # not that already-expanded per-node descriptor.
        graph = self.node_graphs.get(handle(node))
        if graph is None:
            raise HostError("missing_owner", "Node has no registered graph owner.")
        key = handle(graph)
        cache = self._graph_definition_properties
        if key not in cache:
            cache[key] = {d.getId(): {c.name: {p.getId() for p in d.getProperties(c) or []}
                                     for c in sdk("sdproperty", "SDPropertyCategory")}
                          for d in graph.getNodeDefinitions() or []}
        definition = node.getDefinition()
        declared = cache[key].get(definition.getId(), {}).get(category.name) if definition is not None else None
        if declared is None:
            declared = {p.getId() for p in definition.getProperties(category) or []} if definition is not None else set()
        else:
            declared = set(declared)
        source = node.getReferencedResource()
        if source is not None:
            declared.update(p.getId() for p in source.getProperties(category) or [])
        return declared

    def validate_reference(self, obj, kind):
        if kind in ("qt_action", "qt_dock", "qt_viewer", "qt_viewer_control", "qt_viewer_dialog", "qt_viewer_menu",
                    "qt_property_panel", "qt_property_control", "qt_property_button", "qt_viewer_button", "qt_viewer_tree", "qt_library_view", "qt_viewer_drop_target"):
            import shiboken6
            if not shiboken6.isValid(obj):
                raise PreconditionError("stale_reference", "Qt object was destroyed.")
            return
        try:
            obj.getClassName()
            if kind == "package":
                self.live_package(obj)
            elif kind == "node":
                graph = self.node_graphs.get(handle(obj))
                if graph is None:
                    raise PreconditionError("stale_reference", "Node owner is unknown.")
                self.validate_reference(graph, "graph")
                current = graph.getNodeFromId(obj.getIdentifier())
                if current is None or cls_name(current) != cls_name(obj):
                    raise PreconditionError("stale_reference", "Node was deleted or replaced.")
            elif kind == "graph":
                info = self.graph_owners.get(handle(obj))
                if info and info.get("owner") is not None:
                    owner = info["owner"]
                    self.validate_reference(owner, "node")
                    current = owner.getReferencedResource() if info.get("referenced") else owner.getPropertyGraph(info["property"])
                    # The owner/property path is the SDK's public identity.
                    if current is None or cls_name(current) != cls_name(obj):
                        raise PreconditionError("stale_reference", "Nested graph was removed or replaced.")
                else:
                    package = obj.getPackage()
                    self.live_package(package)
                    if not same(package.findResourceFromUrl(obj.getUrl()), obj):
                        raise PreconditionError("stale_reference", "Graph was deleted or replaced.")
            elif kind == "resource":
                package = obj.getPackage()
                self.live_package(package)
                if not same(package.findResourceFromUrl(obj.getUrl()), obj):
                    raise PreconditionError("stale_reference", "Resource was deleted or replaced.")
            elif kind == "graph_object":
                graph = self.object_graphs.get(handle(obj))
                if graph is None:
                    raise PreconditionError("stale_reference", "Graph object owner is unknown.")
                self.validate_reference(graph, "graph")
                # SDGraphObject has no UID/equality API. Validate the retained
                # native wrapper, not fresh wrappers returned by enumeration.
                obj.getPosition()
        except PreconditionError:
            raise
        except NATIVE_ERRORS as exc:
            raise PreconditionError("stale_reference", "Native object is no longer accessible.", {"reason": str(exc)}) from exc

    def live_package(self, package):
        if self.unique_package(package) is None:
            raise PreconditionError("stale_reference", "Package is no longer loaded.")

    def editable(self, obj):
        package = obj if isinstance(obj, sdk("sdpackage", "SDPackage")) else self.package_of(obj)
        if self.installed_library_path(package.getFilePath()):
            raise PreconditionError("installed_library_read_only", "Installed library packages may be referenced, but not edited or saved by this adapter.")
        if self.unique_package(package, user=True) is None:
            raise PreconditionError("library_read_only", "Library packages cannot be edited; instantiate their resources in a user graph.")
        if Path(package.getFilePath() or "").suffix.lower() == ".sbsar":
            raise PreconditionError("compiled_package", "SBSAR resources can be instantiated, not edited as source graphs.")
        return package

    def installed_library_path(self, path):
        if not path:
            return False
        root = Path(self.app.getPath(sdk("sdapplication", "SDApplicationPath").DefaultResourcesDir)).resolve()
        return Path(path).resolve().is_relative_to(root)

    def package_of(self, obj):
        if isinstance(obj, sdk("sdnode", "SDNode")):
            return self.package_of(self.node_graphs[handle(obj)])
        info = self.graph_owners.get(handle(obj))
        if info and info.get("owner") is not None:
            return self.package_of(info["owner"])
        return obj.getPackage()

    def graph_context(self, graph):
        info = self.graph_owners.get(handle(graph))
        if info is not None:
            return info["context"]
        package = graph.getPackage()
        context = {"package": {"uid": package.getUID(), "path": package.getFilePath()},
                   "root_graph": graph.getUrl(), "path": []}
        self.graph_owners[handle(graph)] = {"context": context}
        return context

    def nested_graph(self, graph, owner, prop=None, referenced=False):
        parent = self.node_graphs[handle(owner)]
        context = self.graph_context(parent)
        step = {"owner_node": owner.getIdentifier(), "property_id": prop.getId() if prop else None,
                "category": prop.getCategory().name if prop else None,
                "kind": "referenced_fxmap" if referenced else "property_graph"}
        child_context = {**context, "path": context["path"] + [step]}
        graph._mcp_identity = ("nested_graph", package_key(self.package_of(parent)), context["root_graph"],
                               json.dumps(child_context["path"], sort_keys=True))
        self.graph_owners[handle(graph)] = {"owner": owner, "property": prop,
            "referenced": referenced, "context": child_context}
        return graph

    def graph(self, ref):
        return self.resolve(ref, "graph")

    def node(self, ref, graph=None):
        node = self.resolve(ref, "node")
        if graph is not None and not same(self.node_graphs.get(handle(node)), graph):
            raise PreconditionError("wrong_graph", "Node does not belong to the explicit graph.")
        return node

    def nodes_native(self, graph):
        result = list(graph.getNodes())
        for node in result:
            self.bind_node(node, graph)
        return result

    def prop(self, target, identifier, category):
        categories = sdk("sdproperty", "SDPropertyCategory")
        if category not in categories.__members__:
            raise PreconditionError("invalid_category", "Use Input, Output or Annotation.")
        prop = target.getPropertyFromId(identifier, categories[category])
        if prop is None:
            raise PreconditionError("unknown_property", "Property is absent in this owner/category.", {"id": identifier, "category": category})
        return prop

    def writable_prop(self, target, prop, function=False):
        self.editable(target)
        if prop.isReadOnly() or prop.getCategory().name == "Output":
            raise PreconditionError("read_only_property", "Cannot write this native property.")
        if prop.isFunctionOnly() and not function:
            raise PreconditionError("function_only", "Use the native property graph for this property.")

    def decode_property(self, prop, value):
        types = list(prop.getTypes() or [])
        primary = prop.getType()
        if primary is not None and not any(t.getId() == primary.getId() for t in types):
            types.insert(0, primary)
        if not types:
            raise PreconditionError("unknown_property_type", "Host did not advertise a writable type.")
        if isinstance(value, dict) and value.get("storage") == "property_enum_integer":
            descriptor = value.get("type")
            integer = next((t for t in types if cls_name(t) == "SDTypeInt"), None)
            enum = next((t for t in types if cls_name(t) == "SDTypeEnum"
                         and isinstance(descriptor, dict) and t.getId() == descriptor.get("id")), None)
            if integer is None or enum is None:
                raise PreconditionError("property_type_mismatch", "Property does not advertise this enum and integer write route.")
            return self.codec.decode(self.codec.property_enum_wire(value, self.codec.describe_type(enum)), integer)
        errors = []
        for native_type in types:
            try:
                return self.codec.decode(value, native_type)
            except PreconditionError as exc:
                errors.append(str(exc))
        raise PreconditionError("property_type_mismatch", "Value does not match the advertised property types.", {"reasons": errors})

    @staticmethod
    def property_graph(node, prop):
        graph, _ = optional_native(node.getPropertyGraph, prop)
        return graph

    def property_info(self, target, prop, include_value=True):
        result = {"id": prop.getId(), "category": prop.getCategory().name,
                  "label": prop.getLabel(), "description": prop.getDescription(),
                  "type": self.codec.describe_type(prop.getType()),
                  "types": [self.codec.describe_type(t) for t in prop.getTypes() or []],
                  "read_only": prop.isReadOnly(), "connectable": prop.isConnectable(),
                  "variadic": prop.isVariadic(), "primary": prop.isPrimary(), "function_only": prop.isFunctionOnly(),
                  "default": None}
        default, default_error = optional_native(prop.getDefaultValue)
        result["default"] = self.codec.encode_property(prop, default)
        if default_error:
            result["default_state"] = default_error
        if target is not None and include_value and not prop.isFunctionOnly():
            value, error = optional_native(target.getPropertyValue, prop)
            result["value"] = self.codec.encode_property(prop, value)
            if error:
                result["value_state"] = error
        if target is not None and isinstance(target, sdk("sdresource", "SDResource")):
            result["annotations"] = [{"id": p.getId(), "type": self.codec.describe_type(p.getType()),
                "value": self.codec.encode(target.getPropertyAnnotationValueFromId(prop, p.getId()))}
                for p in target.getPropertyAnnotations(prop) or []]
        return result

    def properties_info(self, target, category=None):
        categories = sdk("sdproperty", "SDPropertyCategory")
        return [self.property_info(target, p) for cat in ([categories[category]] if category else categories)
                for p in target.getProperties(cat) or []]

    def resource_info(self, resource, details=False):
        package = resource.getPackage()
        is_graph = isinstance(resource, sdk("sdgraph", "SDGraph"))
        result = {"ref": self.ref(resource, "graph" if is_graph else "resource"), "class": cls_name(resource),
                  "identifier": resource.getIdentifier(), "url": resource.getUrl(), "path": resource.getFilePath(),
                  "embed": resource.getEmbedMethod().name, "package": {"uid": package.getUID(), "path": package.getFilePath()},
                  "compiled": Path(package.getFilePath() or "").suffix.lower() == ".sbsar"}
        if details:
            result.update(properties=self.properties_info(resource), metadata=self.metadata_info(resource.getMetadataDict()))
        return result

    def graph_info(self, graph):
        result = {"ref": self.ref(graph, "graph"), "class": cls_name(graph), "identifier": graph.getIdentifier(),
                  "context": self.graph_context(graph), "properties": self.properties_info(graph),
                  "nodes": len(graph.getNodes()), "io": self.io_info(graph)}
        if isinstance(graph, sdk("sbs.sdsbscompgraph", "SDSBSCompGraph")):
            result.update(graph_type=graph.getGraphType(), parent_size=plain_vector(graph.getDefaultParentSize()), exposed_in_sbsar=graph.getExposedInSBSAR())
        return result

    def node_info(self, node, graph, details=False):
        self.bind_node(node, graph)
        definition = node.getDefinition()
        result = {"ref": self.ref(node, "node"), "identifier": node.getIdentifier(), "class": cls_name(node),
                  "definition_id": definition.getId() if definition else None, "position": plain_vector(node.getPosition())}
        referenced = node.getReferencedResource()
        if referenced is not None:
            if isinstance(referenced, sdk("sbs.sdsbsfxmapgraph", "SDSBSFxMapGraph")):
                self.nested_graph(referenced, node, referenced=True)
                result["owned_fxmap"] = self.ref(referenced, "graph")
            else:
                result["resource"] = self.resource_info(referenced)
        if details:
            result["properties"] = self.properties_info(node)
            nested = []
            for cat in (sdk("sdproperty", "SDPropertyCategory").Input,):
                for prop in node.getProperties(cat) or []:
                    g = self.property_graph(node, prop)
                    if g is not None:
                        self.nested_graph(g, node, prop)
                        nested.append({"property_id": prop.getId(), "category": cat.name,
                                       "graph": self.ref(g, "graph"), "context": self.graph_context(g), "class": cls_name(g)})
            result["property_graphs"] = nested
        return result

    def io_info(self, graph):
        outputs = [self.node_info(node, graph) for node in graph.getOutputNodes() or []]
        result = {"output_nodes": outputs}
        if isinstance(graph, sdk("sbs.sdsbscompgraph", "SDSBSCompGraph")):
            result.update(inputs=[v.get() for v in graph.getInputIdentifiers()], outputs=[v.get() for v in graph.getOutputIdentifiers()])
        return result

    @staticmethod
    def metadata_info(metadata):
        # Values are encoded at the common boundary by Adapter.encode.
        return None if metadata is None else {p.getId(): metadata.getPropertyValue(p) for p in metadata.getProperties() or []}

    def require_comp(self, graph):
        if not isinstance(graph, sdk("sbs.sdsbscompgraph", "SDSBSCompGraph")):
            raise PreconditionError("compositing_required", "This operation requires an actual SDSBSCompGraph.")
        return graph

    @staticmethod
    def file_path(value, exists=False, suffix=None, overwrite=False):
        path = Path(value)
        if not path.is_absolute():
            raise PreconditionError("absolute_path_required", "Use an absolute filesystem path.")
        if suffix and path.suffix.lower() != suffix:
            raise PreconditionError("invalid_extension", "Expected " + suffix)
        if exists:
            if not path.is_file():
                raise PreconditionError("file_missing", "Input file does not exist.", {"path": str(path)})
        elif not path.parent.is_dir():
            raise PreconditionError("directory_missing", "Output parent directory must already exist.")
        elif path.exists() and (not overwrite or not path.is_file()):
            raise PreconditionError("overwrite_required", "Output exists; explicit overwrite is required.")
        return str(path)

    def failure(self, exc, rollback_errors, before=None, *, rolled_back=None, remaining_diff=None,
                new_references=None, auto_retry_allowed=None, remaining_state=None):
        code = getattr(exc, "mErrorCode", None)
        rb = (not rollback_errors) if rolled_back is None else rolled_back
        changes_applied = False if (rb is True and not rollback_errors) else "unknown"
        recovery = {
            "rolled_back": rb,
            "errors": list(rollback_errors),
            "before": before,
            "native_ids_preserved": False if before else None,
        }
        if remaining_diff is not None:
            recovery["remaining_diff"] = remaining_diff
        if new_references is not None:
            recovery["new_references"] = new_references
            recovery["previous_refs_invalidated"] = True
        if auto_retry_allowed is not None:
            recovery["auto_retry_allowed"] = auto_retry_allowed
        elif rb is not True or rollback_errors:
            recovery["auto_retry_allowed"] = False
        if remaining_state is not None:
            recovery["remaining_state"] = remaining_state
        return {
            "status": "partial_failure",
            "changes_applied": changes_applied,
            "error": {
                "code": getattr(exc, "code", "native_failure"),
                "message": str(exc),
                "data": {
                    "native_code": code.name if code else None,
                    "trace": own_trace(exc),
                    "context": getattr(exc, "data", None),
                },
            },
            "recovery": recovery,
        }
