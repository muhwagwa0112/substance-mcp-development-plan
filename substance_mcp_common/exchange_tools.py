"""Material handoff through the receiving product's real typed import API (R03/R10/R11/C04/C05)."""
import os
from pathlib import Path
import uuid
from .errors import PreconditionError
from .exchange import artifact, read_manifest, verify_single_artifact, write_manifest
from .protocol import spec, STRING, BOOL, REF
from .request_ledger import request_digest
from .validation import validate


def tools(product):
    material = {"type": "object", "required": ["model", "channels", "physical_size", "normal_convention", "resolution", "uv_tiles"]}
    file = {
        "type": "object",
        "properties": {
            "path": STRING,
            "role": {"type": "string", "enum": ["editable_source", "material_archive", "texture", "mesh", "preview"]},
            "usage": STRING,
            "color_space": STRING,
            "bit_depth": {"type": "integer", "minimum": 1},
            "texture_set": STRING,
            "uv_tile": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
            "packing": {"type": "object"},
            "normal_convention": STRING,
        },
        "required": ["path", "role"],
        "additionalProperties": False,
    }
    destination = (
        {"target": {"type": "string", "enum": ["project", "session"]}}
        if product == "painter" else
        {"asset": REF, "channel_mapping": {"type": "object", "additionalProperties": STRING}}
        if product == "sampler" else
        {"parent": REF, "embed": {"type": "string", "enum": ["Linked", "CopiedAndLinked", "BinaryEmbedded"]}}
    )
    return [
        spec(product + "_exchange_write",
             "Write a material handoff for real files with SHA256 and the connected producing host identity. Unknown material metadata must be null. Supports v1 (default) and v2 semantic metadata.",
             {"path": STRING, "files": {"type": "array", "items": file, "minItems": 1, "maxItems": 256},
              "material": material, "overwrite": BOOL,
              "schema": {"type": "string", "enum": ["substance-material-exchange/1", "substance-material-exchange/2"]},
              "output_spec": {"type": ["object", "null"]},
              "export_receipt": {"type": ["object", "null"]},
              "dependencies": {"type": ["array", "null"]},
              "conversions": {"type": ["array", "null"]}},
             ["path", "files", "material"], mutates=True, requires_project=False),
        spec(product + "_exchange_import",
             "Verify a material handoff, then import each selected artifact into this connected product. Separates native call success, independent readback, source/target match, material assignment, and visual approval.",
             {"path": STRING, "indices": {"type": "array", "items": {"type": "integer", "minimum": 0}, "minItems": 1, "uniqueItems": True},
              **destination},
             ["path"], mutates=True, requires_project=False),
    ]


def add_capabilities(product, result, observed=()):
    if result.get("status") != "success":
        return result
    data = result.setdefault("data", {})
    data.setdefault("operations", []).extend({
        "id": item["name"],
        "route": "external_native_import_or_file_handoff",
        "implementation_state": "implemented",
        "runtime_state": "observed_success" if item["name"] in observed else "unprobed",
        "mutates": item["mutates"],
        "input_schema": item["inputSchema"],
    } for item in tools(product))
    data["exchange"] = {
        "schemas": ["substance-material-exchange/1", "substance-material-exchange/2"],
        "schema": "substance-material-exchange/1",
        "file_integrity": "size_and_sha256",
        "receiver_readback": True,
        "independent_readback_separated": True,
        "implicit_semantic_conversion": False,
        "runtime_evidence_scope": "this_external_process",
    }
    return result


def _verification_state(*, native_ok, readback_ok, match_ok, material_applied=False, visual_approved=False, gap=None):
    state = {
        "native_call_succeeded": bool(native_ok),
        "independent_readback_verified": bool(readback_ok),
        "source_target_matched": bool(match_ok),
        "material_applied": bool(material_applied),
        "visual_approved": bool(visual_approved),
    }
    if gap is not None:
        state["verification_gap"] = gap
    return state


def _match_path(candidate, expected_path):
    if not isinstance(candidate, str) or not candidate:
        return False
    return os.path.normcase(str(Path(candidate).resolve())) == os.path.normcase(str(Path(expected_path).resolve()))


def call(product, client, operation, args):
    intent_id = str(uuid.uuid4())
    response = {"request_id": intent_id, "status": "success", "changes_applied": False, "warnings": []}
    completed = []
    sub_requests = []
    mutation_started = False
    target_revision = None
    pinned_session = None
    failed_item = None
    verification_stats = {"initial_files_hashed": 0, "initial_bytes_hashed": 0, "pre_import_files_hashed": 0, "pre_import_bytes_hashed": 0}

    def native(name, values):
        nonlocal mutation_started, target_revision
        writing = name in {"textures_import", "resource_import", "resources_import", "package_load"}
        previous_mutation = mutation_started
        if writing:
            mutation_started = True
            values = {**values, "expected_revision": target_revision}
        sub_req_id = str(uuid.uuid4())
        sub_digest = request_digest(product + "_" + name, values)
        result = client.call(product + "_" + name, values, request_id=sub_req_id, intent_id=intent_id)
        sub_requests.append({
            "request_id": sub_req_id,
            "operation": product + "_" + name,
            "digest": sub_digest,
            "status": result.get("status"),
            "changes_applied": result.get("changes_applied"),
            "observed_revision": result.get("observed_revision"),
        })
        if result.get("status") != "success":
            if writing and result.get("changes_applied") is False:
                mutation_started = previous_mutation
            raise PreconditionError(
                "receiver_operation_failed",
                "The native operation did not succeed.",
                {"operation": name, "sub_request_id": sub_req_id, "session": pinned_session, "result": result},
            )
        observed = result.get("observed_revision")
        if type(observed) is not int:
            raise PreconditionError("receiver_revision_missing", "The native response did not identify the observed document revision.")
        if target_revision is not None and not writing and observed != target_revision:
            raise PreconditionError(
                "exchange_target_changed",
                "The receiving document changed during handoff; no further imports were submitted.",
                {"expected_revision": target_revision, "observed_revision": observed, "session": pinned_session},
            )
        if writing:
            target_revision = observed
        return result.get("data"), sub_req_id

    try:
        descriptor = next(item for item in tools(product) if item["name"] == operation)
        validate(descriptor["inputSchema"], args)
        status, _ = native("status", {})
        target_revision = status["revision"]
        pinned_session = status["session"]
        if args.get("expected_revision", target_revision) != target_revision:
            raise PreconditionError("revision_conflict", "The receiving document revision differs from the requested handoff target.")
        # Pin all remaining calls to the initially selected process session (R10).
        if not getattr(client, "_pinned_mock", False):
            if product == "painter":
                from painter_mcp.client import BridgeClient
                client = BridgeClient(pinned_session)
            else:
                from .client import BridgeClient
                client = BridgeClient(product, pinned_session)

        if operation.endswith("_exchange_write"):
            files = [artifact(item["path"], item["role"], **{k: v for k, v in item.items() if k not in ("path", "role")}) for item in args["files"]]
            source = {
                "product": product,
                "host_version": status["host_version"],
                "session": pinned_session,
                "document": status["document"],
                "revision": status["revision"],
                "export_provenance": "caller_selected_existing_files",
            }
            mutation_started = True
            response["data"] = write_manifest(
                args["path"],
                source=source,
                material=args["material"],
                files=files,
                overwrite=args.get("overwrite", False),
                schema=args.get("schema", "substance-material-exchange/1"),
                output_spec=args.get("output_spec"),
                export_receipt=args.get("export_receipt"),
                dependencies=args.get("dependencies"),
                conversions=args.get("conversions"),
            )
            response["data"]["intent_id"] = intent_id
            response["data"]["sub_requests"] = sub_requests
            response["changes_applied"] = True
            response["effect_scope"] = "file"
        else:
            init_stats = {}
            manifest = read_manifest(args["path"], stats=init_stats)
            verification_stats["initial_files_hashed"] = init_stats.get("files_hashed", 0)
            verification_stats["initial_bytes_hashed"] = init_stats.get("bytes_hashed", 0)

            indices = args.get("indices", list(range(len(manifest["files"]))))
            if not indices or any(i >= len(manifest["files"]) for i in indices):
                raise PreconditionError("exchange_selection_invalid", "Select existing manifest file indices.")
            selected = [manifest["files"][i] for i in indices]
            roles = {item["role"] for item in selected}
            allowed_roles = {"texture", "material_archive", "editable_source"} if product == "designer" else {"texture", "material_archive"}
            if not roles <= allowed_roles:
                raise PreconditionError("exchange_role_unsupported", "Select supported artifact roles explicitly.")

            all_readback_verified = True
            all_source_target_matched = True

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
                # Re-verify only the selected files immediately before import (R11/C05).
                for item in selected:
                    single = verify_single_artifact(item)
                    verification_stats["pre_import_files_hashed"] += single["files_hashed"]
                    verification_stats["pre_import_bytes_hashed"] += single["bytes_hashed"]
                result, sub_id = native("textures_import", {"asset": args["asset"], "textures": {usage: item["path"] for usage, item in zip(target_usages, selected)}})
                entry = {"files": indices, "sub_request_id": sub_id, "session": pinned_session, "native_import": result}
                completed.append(entry)
                refreshed, _ = native("reference_refresh", {"target": args["asset"]})
                readback, _ = native("asset_get", {"asset": refreshed})
                entry["readback"] = readback
                readback_ok = isinstance(readback, dict) and bool(readback.get("ref") or readback.get("name") or readback.get("id"))
                # Check if requested usages appear in readback/import output.
                returned_usages = set()
                if isinstance(result, dict):
                    returned_usages.update(result.get("applied_usages") or result.get("usages") or ())
                if isinstance(readback, dict):
                    returned_usages.update(readback.get("channels") or readback.get("usages") or ())
                match_ok = readback_ok and (not returned_usages or set(target_usages) <= returned_usages)
                entry["verification"] = _verification_state(
                    native_ok=True, readback_ok=readback_ok, match_ok=match_ok,
                    gap=None if match_ok else "target_usage_match_unconfirmed",
                )
                all_readback_verified = all_readback_verified and readback_ok
                all_source_target_matched = all_source_target_matched and match_ok
            else:
                if product == "sampler" and roles != {"material_archive"}:
                    raise PreconditionError("exchange_role_mix", "Import archives and textures separately in Sampler.")
                if product == "designer" and roles == {"texture"} and "parent" not in args:
                    raise PreconditionError("parent_required", "Select a Designer package/folder for texture resources.")
                if product == "designer" and roles == {"texture"} and "embed" not in args:
                    raise PreconditionError("embed_required", "Choose the texture's Linked, CopiedAndLinked or BinaryEmbedded storage explicitly.")
                if product == "designer" and len(roles) > 1:
                    raise PreconditionError("exchange_role_mix", "Load archives/editable sources separately from texture resource imports.")
                for index, item in zip(indices, selected):
                    failed_item = {"index": index, "path": item["path"], "role": item["role"], "session": pinned_session}
                    # R11/C05: Verify ONLY this file and its declared dependencies (eliminates O(N*K) full manifest re-hash).
                    single = verify_single_artifact(item)
                    verification_stats["pre_import_files_hashed"] += single["files_hashed"]
                    verification_stats["pre_import_bytes_hashed"] += single["bytes_hashed"]

                    if product == "painter":
                        expected_usage = "TEXTURE" if item["role"] == "texture" else "BASE_MATERIAL"
                        result, sub_id = native("resource_import", {"file_path": item["path"], "usage": expected_usage, "target": args.get("target", "project")})
                        if not isinstance(result, dict) or not result.get("ref"):
                            raise PreconditionError("receiver_import_empty", "Painter returned no resource reference.", {"index": index})
                        entry = {"file": index, "sub_request_id": sub_id, "session": pinned_session, "native_import": result}
                        completed.append(entry)
                        readback, _ = native("resource_get", {"resource": result["ref"], "include_internal_metadata": False})
                        entry["readback"] = readback
                        readback_ok = isinstance(readback, dict) and bool(readback.get("ref") or readback.get("url") or readback.get("identifier"))
                        id_match = (
                            (not result.get("url") or not readback.get("url") or result["url"] == readback["url"])
                            and (not result.get("ref") or not readback.get("ref") or result["ref"].get("handle") == readback["ref"].get("handle"))
                        )
                        usage_actual = readback.get("usage") if isinstance(readback, dict) else None
                        usage_match = usage_actual is None or str(usage_actual).upper() == expected_usage
                        match_ok = readback_ok and id_match and usage_match
                        if not match_ok:
                            raise PreconditionError(
                                "receiver_readback_mismatch",
                                "Independent Painter resource readback did not match the imported resource or usage.",
                                {"index": index, "expected_usage": expected_usage, "readback": readback},
                            )
                        entry["verification"] = _verification_state(native_ok=True, readback_ok=True, match_ok=True)
                    elif product == "sampler":
                        # R10: Never echo returned resources as independent readback!
                        result, sub_id = native("resources_import", {"path": item["path"]})
                        if not result:
                            raise PreconditionError("receiver_import_empty", "Sampler returned no imported resources.", {"index": index})
                        entry = {"file": index, "sub_request_id": sub_id, "session": pinned_session, "native_import": result}
                        completed.append(entry)
                        imported_items = result if isinstance(result, list) else (result.get("resources") if isinstance(result, dict) else [])
                        imported_ids = {
                            r.get("id") or r.get("identifier") or r.get("name")
                            for r in (imported_items or []) if isinstance(r, dict)
                        }
                        imported_ids.discard(None)
                        readback = None
                        readback_ok = False
                        match_ok = False
                        gap = "independent_catalog_readback_unavailable"
                        try:
                            catalog_data, _ = native("catalog", {})
                            readback = catalog_data
                            catalog_entries = []
                            if isinstance(catalog_data, list):
                                catalog_entries = catalog_data
                            elif isinstance(catalog_data, dict):
                                for key in ("resources", "materials", "filters", "items"):
                                    if isinstance(catalog_data.get(key), list):
                                        catalog_entries.extend(catalog_data[key])
                            catalog_ids = {
                                c.get("id") or c.get("identifier") or c.get("name")
                                for c in catalog_entries if isinstance(c, dict)
                            }
                            catalog_ids.discard(None)
                            readback_ok = bool(catalog_entries)
                            if imported_ids and imported_ids <= catalog_ids:
                                match_ok = True
                                gap = None
                            elif readback_ok:
                                gap = "imported_resource_id_not_found_in_catalog"
                        except PreconditionError:
                            # Catalog lookup unavailable/failed: stay honest, never claim verified=True!
                            readback = None
                            readback_ok = False
                            match_ok = False
                        entry["readback"] = readback
                        entry["verification"] = _verification_state(
                            native_ok=True, readback_ok=readback_ok, match_ok=match_ok, gap=gap,
                        )
                        all_readback_verified = all_readback_verified and readback_ok
                        all_source_target_matched = all_source_target_matched and match_ok
                    elif item["role"] in {"material_archive", "editable_source"}:
                        result, sub_id = native("package_load", {"path": item["path"], "reload_if_modified": False})
                        if not isinstance(result, dict) or not result.get("ref"):
                            raise PreconditionError("receiver_import_empty", "Designer returned no package reference.", {"index": index})
                        entry = {"file": index, "sub_request_id": sub_id, "session": pinned_session, "native_import": result}
                        completed.append(entry)
                        readback, _ = native("package_info", {"package": result["ref"]})
                        entry["readback"] = readback
                        readback_ok = isinstance(readback, dict) and bool(readback.get("ref") or readback.get("file_path") or readback.get("path"))
                        path_actual = readback.get("file_path") or readback.get("path") if isinstance(readback, dict) else None
                        id_match = (not result.get("ref") or not readback.get("ref") or result["ref"].get("handle") == readback["ref"].get("handle"))
                        path_match = path_actual is None or _match_path(path_actual, item["path"])
                        match_ok = readback_ok and id_match and path_match
                        if not match_ok:
                            raise PreconditionError(
                                "receiver_readback_mismatch",
                                "Independent Designer package readback did not match the loaded package.",
                                {"index": index, "expected_path": item["path"], "readback": readback},
                            )
                        entry["verification"] = _verification_state(native_ok=True, readback_ok=True, match_ok=True)
                    else:
                        parent, _ = native("reference_refresh", {"target": args["parent"]})
                        result, sub_id = native("resource_import", {
                            "parent": parent, "path": item["path"], "kind": "bitmap", "embed": args["embed"],
                        })
                        if not isinstance(result, dict) or not result.get("ref"):
                            raise PreconditionError("receiver_import_empty", "Designer returned no resource reference.", {"index": index})
                        entry = {"file": index, "sub_request_id": sub_id, "session": pinned_session, "native_import": result}
                        completed.append(entry)
                        readback, _ = native("resource_info", {"resource": result["ref"]})
                        entry["readback"] = readback
                        readback_ok = isinstance(readback, dict) and bool(readback.get("ref") or readback.get("identifier") or readback.get("embed_method"))
                        id_match = (not result.get("ref") or not readback.get("ref") or result["ref"].get("handle") == readback["ref"].get("handle"))
                        embed_actual = readback.get("embed_method") or readback.get("embed") if isinstance(readback, dict) else None
                        embed_match = embed_actual is None or str(embed_actual) == args["embed"]
                        match_ok = readback_ok and id_match and embed_match
                        if not match_ok:
                            raise PreconditionError(
                                "receiver_readback_mismatch",
                                "Independent Designer resource readback did not match resource ID or embed mode.",
                                {"index": index, "expected_embed": args["embed"], "readback": readback},
                            )
                        entry["verification"] = _verification_state(native_ok=True, readback_ok=True, match_ok=True)
                    failed_item = None

            verified_all = bool(completed) and all_readback_verified and all_source_target_matched
            response["data"] = {
                "intent_id": intent_id,
                "session": pinned_session,
                "source": manifest["source"],
                "material": manifest["material"],
                "schema": manifest.get("schema"),
                "imports": completed,
                "selected_files": [{"index": i, **item} for i, item in zip(indices, selected)],
                "verification": _verification_state(
                    native_ok=True,
                    readback_ok=all_readback_verified,
                    match_ok=all_source_target_matched,
                    material_applied=False,
                    visual_approved=False,
                    gap=None if verified_all else "independent_readback_or_match_incomplete",
                ),
                "receiver_import_verified": verified_all,
                "material_semantics_verified": False,
                "channel_mapping": args.get("channel_mapping", {}),
                "verification_stats": verification_stats,
                "sub_requests": sub_requests,
                "verification_scope": "native_resource_or_texture_layer_import_with_independent_readback; no implicit material conversion",
            }
            response["changes_applied"] = True
            response["effect_scope"] = "document"
    except Exception as exc:
        if operation == product + "_exchange_write" and getattr(exc, "changes_applied", None) is False:
            mutation_started = False
        response.update(
            status="partial_failure" if mutation_started else "error",
            changes_applied=True if completed else ("unknown" if mutation_started else False),
            effect_scope="document" if completed else ("unknown" if mutation_started else "none"),
            error={"code": getattr(exc, "code", type(exc).__name__), "message": str(exc), "data": getattr(exc, "data", None)},
            data={
                "intent_id": intent_id,
                "session": pinned_session,
                "imports_retained": completed,
                "failed_item": failed_item,
                "sub_requests": sub_requests,
                "verification_stats": verification_stats,
                "receiver_import_verified": False,
                "material_semantics_verified": False,
                "recovery": "Inspect the native operation result before retrying. Retained imports are never replayed automatically.",
            },
        )
    return response
