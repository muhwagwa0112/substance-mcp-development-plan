"""Material handoff through the receiving product's real typed import API."""
import uuid
from .errors import PreconditionError
from .exchange import artifact, read_manifest, write_manifest, validate_manifest
from .protocol import spec, STRING, BOOL, REF
from .validation import validate


def tools(product):
    material = {"type": "object", "required": ["model", "channels", "physical_size", "normal_convention", "resolution", "uv_tiles"]}
    file = {"type": "object", "properties": {"path": STRING,
            "role": {"type": "string", "enum": ["editable_source", "material_archive", "texture", "mesh", "preview"]},
            "usage": STRING, "color_space": STRING, "bit_depth": {"type": "integer", "minimum": 1}, "texture_set": STRING,
            "uv_tile": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2}},
            "required": ["path", "role"], "additionalProperties": False}
    destination = ({"target": {"type": "string", "enum": ["project", "session"]}}
                   if product == "painter" else {"asset": REF, "channel_mapping": {"type": "object", "additionalProperties": STRING}} if product == "sampler" else
                   {"parent": REF, "embed": {"type": "string", "enum": ["Linked", "CopiedAndLinked", "BinaryEmbedded"]}})
    return [
        spec(product + "_exchange_write", "Write a material handoff for real files with SHA256 and the connected producing host identity. Unknown material metadata must be null. This does not claim export provenance or semantic equivalence.",
             {"path": STRING, "files": {"type": "array", "items": file, "minItems": 1, "maxItems": 256},
              "material": material, "overwrite": BOOL}, ["path", "files", "material"], mutates=True, requires_project=False),
        spec(product + "_exchange_import", "Verify a material handoff, then import each selected artifact into this connected product. Designer textures require explicit parent and embed mode. Returns native receiver readback, retaining partial imports on failure. No color/model/normal conversion is implied.",
             {"path": STRING, "indices": {"type": "array", "items": {"type": "integer", "minimum": 0}, "minItems": 1, "uniqueItems": True},
              **destination}, ["path"], mutates=True, requires_project=False),
    ]


def add_capabilities(product, result, observed=()):
    if result.get("status") != "success":
        return result
    data = result.setdefault("data", {})
    data.setdefault("operations", []).extend({"id": item["name"], "route": "external_native_import_or_file_handoff",
        "implementation_state": "implemented", "runtime_state": "observed_success" if item["name"] in observed else "unprobed",
        "mutates": item["mutates"], "input_schema": item["inputSchema"]} for item in tools(product))
    data["exchange"] = {"schema": "substance-material-exchange/1", "file_integrity": "size_and_sha256",
                        "receiver_readback": True, "implicit_semantic_conversion": False,
                        "runtime_evidence_scope": "this_external_process"}
    return result


def call(product, client, operation, args):
    response = {"request_id": str(uuid.uuid4()), "status": "success", "changes_applied": False, "warnings": []}
    completed = []
    mutation_started = False
    target_revision = None

    def native(name, values):
        nonlocal mutation_started, target_revision
        writing = name in {"textures_import", "resource_import", "resources_import", "package_load"}
        previous_mutation = mutation_started
        if writing:
            mutation_started = True
            values = {**values, "expected_revision": target_revision}
        result = client.call(product + "_" + name, values)
        if result.get("status") != "success":
            if writing and result.get("changes_applied") is False:
                mutation_started = previous_mutation
            raise PreconditionError("receiver_operation_failed", "The native operation did not succeed.", {"operation": name, "result": result})
        observed = result.get("observed_revision")
        if type(observed) is not int:
            raise PreconditionError("receiver_revision_missing", "The native response did not identify the observed document revision.")
        if target_revision is not None and not writing and observed != target_revision:
            raise PreconditionError("exchange_target_changed", "The receiving document changed during handoff; no further imports were submitted.",
                                    {"expected_revision": target_revision, "observed_revision": observed})
        if writing:
            target_revision = observed
        return result.get("data")

    try:
        descriptor = next(item for item in tools(product) if item["name"] == operation)
        validate(descriptor["inputSchema"], args)
        status = native("status", {})
        target_revision = status["revision"]
        if args.get("expected_revision", target_revision) != target_revision:
            raise PreconditionError("revision_conflict", "The receiving document revision differs from the requested handoff target.")
        # Pin all remaining calls to the initially selected process session.
        # An application restart must not retarget an in-progress handoff.
        if product == "painter":
            from painter_mcp.client import BridgeClient
            client = BridgeClient(status["session"])
        else:
            from .client import BridgeClient
            client = BridgeClient(product, status["session"])
        if operation.endswith("_exchange_write"):
            files = [artifact(item["path"], item["role"], **{k: v for k, v in item.items() if k not in ("path", "role")}) for item in args["files"]]
            source = {"product": product, "host_version": status["host_version"],
                      "session": status["session"], "document": status["document"], "revision": status["revision"],
                      "export_provenance": "caller_selected_existing_files"}
            mutation_started = True
            response["data"] = write_manifest(args["path"], source=source, material=args["material"], files=files,
                                              overwrite=args.get("overwrite", False))
        else:
            manifest = read_manifest(args["path"])
            indices = args.get("indices", list(range(len(manifest["files"]))))
            if not indices or any(i >= len(manifest["files"]) for i in indices):
                raise PreconditionError("exchange_selection_invalid", "Select existing manifest file indices.")
            selected = [manifest["files"][i] for i in indices]
            roles = {item["role"] for item in selected}
            if not roles <= {"texture", "material_archive"}:
                raise PreconditionError("exchange_role_unsupported", "Select texture or material archive artifacts explicitly.")
            if product == "sampler" and roles == {"texture"}:
                if "asset" not in args:
                    raise PreconditionError("asset_required", "Select an existing Sampler material asset for texture import.")
                mapping = args.get("channel_mapping", {})
                usages = {item.get("usage") for item in selected}
                if set(mapping) - usages:
                    raise PreconditionError("exchange_usage_mapping_invalid", "A channel mapping key does not name a selected producer usage.")
                target_usages = [mapping.get(item.get("usage"), item.get("usage")) for item in selected]
                if any(not usage for usage in target_usages) or len(set(target_usages)) != len(selected):
                    raise PreconditionError("exchange_usage_required", "Every Sampler texture needs a distinct native usage ID.")
                result = native("textures_import", {"asset": args["asset"], "textures": {usage: item["path"] for usage, item in zip(target_usages, selected)}})
                completed.append({"files": indices, "native_import": result})
                refreshed = native("reference_refresh", {"target": args["asset"]})
                readback = native("asset_get", {"asset": refreshed})
                completed[-1]["readback"] = readback
            else:
                if product == "sampler" and roles != {"material_archive"}:
                    raise PreconditionError("exchange_role_mix", "Import archives and textures separately in Sampler.")
                if product == "designer" and roles == {"texture"} and "parent" not in args:
                    raise PreconditionError("parent_required", "Select a Designer package/folder for texture resources.")
                if product == "designer" and roles == {"texture"} and "embed" not in args:
                    raise PreconditionError("embed_required", "Choose the texture's Linked, CopiedAndLinked or BinaryEmbedded storage explicitly.")
                if product == "designer" and len(roles) > 1:
                    raise PreconditionError("exchange_role_mix", "Load archives separately from texture resource imports.")
                for index, item in zip(indices, selected):
                    validate_manifest(manifest)  # Do not import a file changed since the initial check.
                    if product == "painter":
                        result = native("resource_import", {"file_path": item["path"],
                            "usage": "TEXTURE" if item["role"] == "texture" else "BASE_MATERIAL", "target": args.get("target", "project")})
                        completed.append({"file": index, "native_import": result})
                        readback = native("resource_get", {"resource": result["ref"], "include_internal_metadata": False})
                    elif product == "sampler":
                        result = native("resources_import", {"path": item["path"]})
                        if not result:
                            raise PreconditionError("receiver_import_empty", "Sampler returned no imported resources.")
                        completed.append({"file": index, "native_import": result})
                        readback = {"resources_returned_by_native_import": result}
                    elif item["role"] == "material_archive":
                        result = native("package_load", {"path": item["path"], "reload_if_modified": False})
                        completed.append({"file": index, "native_import": result})
                        readback = native("package_info", {"package": result["ref"]})
                    else:
                        parent = native("reference_refresh", {"target": args["parent"]})
                        result = native("resource_import", {"parent": parent, "path": item["path"],
                            "kind": "bitmap", "embed": args["embed"]})
                        completed.append({"file": index, "native_import": result})
                        readback = native("resource_info", {"resource": result["ref"]})
                    completed[-1]["readback"] = readback
            response["data"] = {"source": manifest["source"], "material": manifest["material"], "imports": completed,
                                "selected_files": [{"index": i, **item} for i, item in zip(indices, selected)],
                                "receiver_import_verified": True, "material_semantics_verified": False,
                                "channel_mapping": args.get("channel_mapping", {}),
                                "verification_scope": "native_resource_or_texture_layer_import_and_readback; no implicit material conversion"}
        response["changes_applied"] = True
    except Exception as exc:
        if operation == product + "_exchange_write" and getattr(exc, "changes_applied", None) is False:
            mutation_started = False
        response.update(status="partial_failure" if mutation_started else "error", changes_applied=True if completed else "unknown" if mutation_started else False,
                        error={"code": getattr(exc, "code", type(exc).__name__), "message": str(exc), "data": getattr(exc, "data", None)},
                        data={"imports_retained": completed, "receiver_import_verified": False,
                              "recovery": "Inspect the native operation result before retrying. Imports are never replayed automatically."})
    return response
