"""Recipes compose the same public primitives as the individual domain tools."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import uuid

from substance_mcp_common.errors import PreconditionError
from substance_mcp_common.request_ledger import request_digest
from substance_mcp_common.workflow_store import WorkflowStore
from .native import creation, dimensions, file_path
from .output import TERMINAL, UNKNOWN_ERRORS


SAVE_UNCERTAIN_ERRORS = {
    "project_save_outcome_unknown",
    "project_save_unconfirmed",
    "project_save_readback_failed",
    "project_save_document_changed",
    "project_save_invalid_ssa",
}


def _sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_durable_item(item):
    """Build a JSON-only, native-handle-free durable representation with input file hashes (S04)."""
    normalized = {
        "asset_name": item["asset_name"],
        "metadata_name": item.get("metadata", {}).get("name"),
        "save_path": str(Path(item["save_path"]).expanduser().resolve()) if item.get("save_path") else None,
        "source_files": [],
    }
    if "images" in item:
        for raw in item["images"]:
            resolved = Path(raw).expanduser().resolve()
            normalized["source_files"].append({
                "kind": "image",
                "path": str(resolved),
                "sha256": _sha256_file(resolved) if resolved.is_file() else None,
            })
    elif "textures" in item:
        for usage, raw in sorted(item["textures"].items()):
            resolved = Path(raw).expanduser().resolve()
            normalized["source_files"].append({
                "kind": "texture",
                "usage": usage,
                "path": str(resolved),
                "sha256": _sha256_file(resolved) if resolved.is_file() else None,
            })
    return normalized


def _rehash_durable_inputs(stored_inputs):
    """Recompute SHA-256 hashes of every recorded source file on disk to detect input mutation."""
    rehashed = {"items": [], "raw_items": stored_inputs.get("raw_items", [])}
    for entry in stored_inputs.get("items", []):
        files = []
        for f in entry.get("source_files", []):
            p = Path(f["path"])
            files.append({
                **f,
                "sha256": _sha256_file(p) if p.is_file() else None,
            })
        rehashed["items"].append({**entry, "source_files": files})
    return rehashed


def _item_spec_payload(item):
    """Canonical recipe/output spec subset (excluding native handles) for spec digest comparison."""
    keys = (
        "asset_name", "creation", "model", "import_mode", "physical_size",
        "automatic_physical_size", "resolution", "resolution_options",
        "recipe", "parameters", "metadata", "activate_channels",
        "deactivate_channels", "exports", "save_path", "force_compute_barrier",
    )
    return {k: item[k] for k in keys if k in item}


def _compute_spec_digest(items):
    raw = json.dumps([_item_spec_payload(i) for i in items], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class WorkflowService:
    def __init__(self, adapter, *, store=None):
        self.a = adapter
        self.batches = {}
        self.batch_inputs = {}
        self._store = store

    def _open_store(self, journal_path=None):
        if journal_path:
            return WorkflowStore(journal_path), True
        if self._store is not None:
            return self._store, False
        return None, False

    def prepare(self, ctx, item):
        textures = "textures" in item
        if textures == ("images" in item):
            raise PreconditionError("exclusive_import_source", "Supply images or textures, not both.")
        if "creation" in item and "model" in item:
            raise PreconditionError("conflicting_creation_options", "Use creation or the model shorthand, not both.")
        options = item.get("creation", {"mode": "predefined", "model": item.get("model", "openpbr"), "predefined": "base_material"})
        creation(self.a.api, options)
        if not item["asset_name"].strip():
            raise PreconditionError("invalid_asset_name", "Asset name must be nonempty.")
        args = {key: item[key] for key in ("images", "textures", "physical_size", "automatic_physical_size", "resolution_options") if key in item}
        args["import_mode"] = item.get("import_mode", "image_to_material_AI_powered")
        if textures and "import_mode" in item:
            raise PreconditionError("irrelevant_import_mode", "Texture maps use import_textures, which has no ImageImportOption.")
        if "resolution" in item:
            dimensions(item["resolution"])
            if "resolution_options" in item and "document_resolution" in item["resolution_options"]:
                raise PreconditionError("conflicting_resolution", "Supply resolution once.")
            args["resolution_options"] = {**item.get("resolution_options", {}), "document_resolution": item["resolution"]}
        first_export_spec = None
        for out in item.get("exports", []):
            if out.get("output_spec"):
                first_export_spec = out["output_spec"]
                break
        prepared_import = self.a.assets.prepare_import(args, textures, output_spec=first_export_spec)
        self.a.assets.validate_metadata(item.get("metadata", {}))
        activate, deactivate = item.get("activate_channels", []), item.get("deactivate_channels", [])
        if set(activate) & set(deactivate):
            raise PreconditionError("conflicting_channels", "A channel cannot be activated and deactivated together.")
        steps = []
        for step in item.get("recipe", []):
            if ("resource" in step) == ("name" in step):
                raise PreconditionError("exclusive_recipe_resource", "Each recipe step needs exactly one resource handle or exact name.")
            resource = (
                self.a.refs.resolve_resource(ctx, step["resource"], step["kind"] + "s")
                if "resource" in step
                else self.a.catalog.exact(ctx, step["kind"], step["name"])
            )
            blend = self.a.layers.blend(step)
            if step["kind"] != "material" and "blend_channels" in step:
                raise PreconditionError("not_material_layer", "Filter recipe steps cannot have blend channels.")
            steps.append((step, resource, blend))
        save_dest = None
        if "save_path" in item:
            save_dest = file_path(item["save_path"], exists=False, suffix=".ssa")
            current = self.a.api.get_project_path()
            if save_dest.exists() and (not current or save_dest != Path(current).resolve()):
                raise PreconditionError("output_exists", "Workflow refuses to overwrite an unrelated SSA file.")
        # Resolve every export enum/path/resource/manifest before creating the new asset.
        effective_name = item.get("metadata", {}).get("name") or item["asset_name"]
        prepared_exports = []
        for output in item.get("exports", []):
            prepared_exports.append(self.a.output.prepare_options(output, effective_name))
        return {
            "item": item,
            "creation": options,
            "import_args": args,
            "import": prepared_import,
            "textures": textures,
            "steps": steps,
            "save_destination": save_dest,
            "prepared_exports": prepared_exports,
            "effective_name": effective_name,
        }

    def preflight_batch_collisions(self, prepared_items):
        """Inspect ALL items in a batch BEFORE starting item 0 (SAM-A02)."""
        collisions = []
        existing_assets = {native.name.casefold(): native.name for native in self.a.project_assets()}
        seen_asset_names = {}
        seen_final_names = {}
        seen_save_paths = {}
        seen_export_files = {}
        seen_unverified_footprints = {}

        for idx, prep in enumerate(prepared_items):
            item = prep["item"]
            asset_name = item["asset_name"]
            asset_key = asset_name.casefold()
            meta_name = item.get("metadata", {}).get("name")
            final_name = meta_name or asset_name
            final_key = final_name.casefold()

            if asset_key in existing_assets:
                collisions.append({
                    "kind": "existing_asset_name",
                    "item_index": idx,
                    "asset_name": asset_name,
                    "existing_name": existing_assets[asset_key],
                })
            if asset_key in seen_asset_names:
                collisions.append({
                    "kind": "batch_asset_name",
                    "item_index": idx,
                    "other_index": seen_asset_names[asset_key],
                    "asset_name": asset_name,
                })
            else:
                seen_asset_names[asset_key] = idx

            if meta_name:
                if final_key in existing_assets and final_key != asset_key:
                    collisions.append({
                        "kind": "metadata_rename_existing_asset",
                        "item_index": idx,
                        "metadata_name": meta_name,
                    })
                if final_key in seen_asset_names and seen_asset_names[final_key] != idx:
                    collisions.append({
                        "kind": "metadata_rename_asset_collision",
                        "item_index": idx,
                        "other_index": seen_asset_names[final_key],
                        "metadata_name": meta_name,
                    })
            if final_key in seen_final_names:
                collisions.append({
                    "kind": "metadata_rename_collision",
                    "item_index": idx,
                    "other_index": seen_final_names[final_key],
                    "effective_name": final_name,
                })
            else:
                seen_final_names[final_key] = idx

            save_dest = prep.get("save_destination")
            if save_dest is not None:
                save_key = str(save_dest.resolve()).casefold()
                if save_key in seen_save_paths:
                    collisions.append({
                        "kind": "save_path_collision",
                        "item_index": idx,
                        "other_index": seen_save_paths[save_key],
                        "save_path": str(save_dest),
                    })
                else:
                    seen_save_paths[save_key] = idx

            for exp_idx, exp in enumerate(prep.get("prepared_exports", [])):
                spec = exp.get("spec")
                if spec is not None:
                    for entry in spec.entries:
                        dst = (exp["root"] / entry.relative_path).resolve()
                        dst_key = str(dst).casefold()
                        if dst_key in seen_export_files:
                            other_item, other_exp = seen_export_files[dst_key]
                            collisions.append({
                                "kind": "export_file_collision",
                                "item_index": idx,
                                "export_index": exp_idx,
                                "other_item_index": other_item,
                                "other_export_index": other_exp,
                                "path": str(dst),
                            })
                        else:
                            seen_export_files[dst_key] = (idx, exp_idx)
                        if dst.exists() and not exp.get("overwrite", False):
                            collisions.append({
                                "kind": "export_overwrite_required",
                                "item_index": idx,
                                "export_index": exp_idx,
                                "path": str(dst),
                            })
                else:
                    # Unverified preset or unresolved image manifest: force isolated stage
                    # and check footprint collision across target + name + format + subfolder.
                    footprint = (
                        str(exp["target"].resolve()).casefold(),
                        exp["name"].casefold(),
                        exp["format"],
                        bool(exp["subfolder"]),
                    )
                    if footprint in seen_unverified_footprints:
                        other_item, other_exp = seen_unverified_footprints[footprint]
                        collisions.append({
                            "kind": "export_footprint_collision",
                            "item_index": idx,
                            "export_index": exp_idx,
                            "other_item_index": other_item,
                            "other_export_index": other_exp,
                            "target": str(exp["target"]),
                            "name": exp["name"],
                            "format": exp["format"],
                            "subfolder": bool(exp["subfolder"]),
                        })
                    else:
                        seen_unverified_footprints[footprint] = (idx, exp_idx)

        if collisions:
            raise PreconditionError(
                "batch_preflight_collision",
                f"Batch preflight detected {len(collisions)} collision(s) across items; no item was started.",
                {"collisions": collisions, "items_started": 0},
            )
        return {"collisions": [], "checked_items": len(prepared_items)}

    def launch(self, ctx, prepared, on_terminal=None):
        item = prepared["item"]
        job = ctx.jobs.create("sampler_material_from_images")
        state = {
            "asset": None,
            "import_layer": None,
            "recipe_layers": [],
            "parameter_confirmations": [],
            "exports": [],
            "save": None,
            "cancel": False,
            "phase": "queued",
            "document": ctx.document_id,
            "compute_barrier_mode": None,
            "intermediate_png_barrier_skipped": False,
        }
        job.start()

        def cancel():
            state["cancel"] = True
            operation = self.a.output.operations.get(job.id)
            return operation["cancel"]() if operation is not None else True

        job.set_cancel(cancel)

        def result():
            asset = state["asset"]
            layers = list(asset.native.get_layers()) if asset is not None else []
            top = max(layers, key=lambda layer: layer.position) if layers else None
            return {
                "asset": self.a.assets.describe(ctx, asset) if asset is not None else None,
                "phase": state["phase"],
                "exports": state["exports"],
                "save": state["save"],
                "parameter_confirmations": state["parameter_confirmations"],
                "compute_barrier_mode": state["compute_barrier_mode"],
                "intermediate_png_barrier_skipped": state["intermediate_png_barrier_skipped"],
                "channels": self.a.encode(top.output_usages) if top is not None else [],
                "cancel_requested": state["cancel"],
                "applied_changes_retained": True,
            }

        def finish(error=None):
            if job.state in TERMINAL:
                return
            uncertain = bool(error and (error["code"] in UNKNOWN_ERRORS or error["code"] in SAVE_UNCERTAIN_ERRORS))
            try:
                data = (
                    {
                        "phase": state["phase"],
                        "exports": state["exports"],
                        "save": state["save"],
                        "compute_barrier_mode": state["compute_barrier_mode"],
                        "intermediate_png_barrier_skipped": state["intermediate_png_barrier_skipped"],
                        "last_observed": job.data,
                        "cancel_requested": state["cancel"],
                        "applied_changes_retained": True,
                        "native_result_readback": "not_attempted",
                    }
                    if uncertain
                    else result()
                )
            except Exception as exc:
                data = {
                    "phase": state["phase"],
                    "exports": state["exports"],
                    "save": state["save"],
                    "cancel_requested": state["cancel"],
                    "applied_changes_retained": True,
                    "result_readback_error": str(exc),
                }
                if error is None:
                    error = {"code": "workflow_result_readback_failed", "message": str(exc)}
            if uncertain:
                job.finish("outcome_unknown", data=data, error=error)
            elif error and error["code"] == "export_canceled":
                job.finish("cancelled", data=data, error=error)
            elif error:
                job.fail(error["code"], error["message"], data)
            elif state["cancel"]:
                job.finish("cancelled", data=data)
            else:
                job.succeed(data)
            if on_terminal is not None:
                on_terminal(job)

        def guarded(callback):
            if job.state in TERMINAL:
                return
            try:
                ctx.sync_document(fingerprint=False)
            except Exception as exc:
                job.finish(
                    "outcome_unknown",
                    data={"phase": state["phase"], "exports": state["exports"], "applied_changes_retained": True},
                    error={"code": "workflow_document_unconfirmed", "message": str(exc)},
                )
                if on_terminal is not None:
                    on_terminal(job)
                return
            if job.state in TERMINAL or ctx.document_id != state["document"]:
                if on_terminal is not None:
                    on_terminal(job)
                return
            if state["cancel"]:
                finish()
                return
            try:
                callback()
            except Exception as exc:
                finish({
                    "code": getattr(exc, "code", "workflow_failed"),
                    "message": str(exc),
                    "data": getattr(exc, "data", None),
                })

        def save_and_finish():
            state["phase"] = "save"
            if "save_path" in item:
                destination = file_path(item["save_path"], exists=False, suffix=".ssa")
                current = self.a.read_project_path()
                if destination.exists() and (not current or destination != Path(current).resolve()):
                    raise PreconditionError("output_exists", "Workflow refuses to overwrite an unrelated SSA file.")

                def saved(data, error):
                    state["save"] = data
                    state["phase"] = "save_failed" if error else "complete"
                    finish(error)

                self.a.project.save_observed(ctx, {"path": str(destination), "overwrite": destination.exists()}, job, saved)
            else:
                state["phase"] = "complete"
                finish()

        def export_next(index=0):
            if index >= len(item.get("exports", [])):
                save_and_finish()
                return
            state["phase"] = "export"
            options = dict(item["exports"][index])
            if "cancel_grace_seconds" not in options and "cancel_grace_seconds" in item:
                options["cancel_grace_seconds"] = item["cancel_grace_seconds"]

            def exported(data, error):
                if error:
                    finish(error)
                else:
                    state["exports"].append(data)
                    self.a.defer(lambda: guarded(lambda: export_next(index + 1)))

            self.a.output.launch(ctx, state["asset"], options, job, exported, cancel_callback=cancel)

        def computed(data, error):
            if error:
                finish(error)
            else:
                self.a.defer(lambda: guarded(export_next))

        def build():
            state["phase"] = "create_import_recipe"
            asset = self.a.assets.create_native(item["asset_name"], prepared["creation"])
            state["asset"] = asset
            imported = self.a.assets.import_native(asset, prepared["import_args"], prepared["textures"], prepared["import"])
            state["import_layer"] = imported.native
            for edit in item.get("parameters", []):
                confirmation = self.a.parameters.assign_verified(ctx, imported.native, edit)
                state["parameter_confirmations"].append({k: v for k, v in confirmation.items() if k != "parameter"})
            for step, resource, blend in prepared["steps"]:
                current = list(asset.native.get_layers())
                position = max((layer.position for layer in current), default=0)
                layer = self.a.layers.insert_native(asset, step["kind"], resource, position, True, blend)
                state["recipe_layers"].append(layer.native)
                for edit in step.get("parameters", []):
                    confirmation = self.a.parameters.assign_verified(ctx, layer.native, edit)
                    state["parameter_confirmations"].append({k: v for k, v in confirmation.items() if k != "parameter"})
                if "channels" in step:
                    self.a.layers.channels_native(layer.native, step["channels"])
                if "blend_channels" in step:
                    self.a.layers.channels_native(layer.native, step["blend_channels"], "blend")
            self.a.assets.set_metadata(asset.native, item.get("metadata", {}))
            if item.get("activate_channels"):
                asset.native.activate_channels(item["activate_channels"])
            if item.get("deactivate_channels"):
                asset.native.deactivate_channels(item["deactivate_channels"])
            ctx.bump()

            # S07: Skip redundant intermediate PNG compute barrier ONLY when
            # final export route guarantees graph compute completion.
            exports = item.get("exports", [])
            force_barrier = bool(item.get("force_compute_barrier", False))
            subsume_barrier = bool(exports) and not force_barrier and self.a.output.export_guarantees_compute(exports[0])
            if subsume_barrier:
                state["compute_barrier_mode"] = "subsumed_by_verified_native_export"
                state["intermediate_png_barrier_skipped"] = True
                state["phase"] = "export"
                job.update(data={
                    "phase": state["phase"],
                    "asset": self.a.assets.describe(ctx, asset),
                    "compute_barrier_mode": state["compute_barrier_mode"],
                    "intermediate_png_barrier_skipped": True,
                })
                export_next(0)
            else:
                state["compute_barrier_mode"] = "temporary_png_export_barrier"
                state["intermediate_png_barrier_skipped"] = False
                state["phase"] = "compute"
                job.update(data={
                    "phase": state["phase"],
                    "asset": self.a.assets.describe(ctx, asset),
                    "compute_barrier_mode": state["compute_barrier_mode"],
                    "intermediate_png_barrier_skipped": False,
                })
                self.a.output.barrier(
                    ctx,
                    asset,
                    job,
                    computed,
                    cancel_callback=cancel,
                    timeout_seconds=item.get("compute_timeout_seconds"),
                    cancel_grace_seconds=item.get("cancel_grace_seconds"),
                )

        self.a.defer(lambda: guarded(build))
        return job

    def material(self, ctx, args):
        prepared = self.prepare(ctx, args)
        job = self.launch(ctx, prepared)
        exports = args.get("exports", [])
        subsume = bool(exports) and not args.get("force_compute_barrier", False) and self.a.output.export_guarantees_compute(exports[0])
        return job.accepted({
            "asset_name": args["asset_name"],
            "completion": (
                "verified_final_export_subsuming_barrier"
                if subsume
                else "native_export_barrier_then_requested_exports"
            ),
            "intermediate_png_barrier_skipped": subsume,
        })

    def batch(self, ctx, args):
        prepared = [self.prepare(ctx, item) for item in args["items"]]
        # SAM-A02: Check batch-wide collisions across ALL items before starting item 0.
        self.preflight_batch_collisions(prepared)
        batch_id = str(uuid.uuid4())

        # S04: Optional durable SQLite WAL persistence via WorkflowStore (JSON-only, no native objects).
        store, owned_store = self._open_store(args.get("journal_path"))
        durable_run_id = None
        if store is not None:
            normalized_inputs = {
                "items": [_normalize_durable_item(item) for item in args["items"]],
                "raw_items": deepcopy(args["items"]),
            }
            spec_digest = _compute_spec_digest(args["items"])
            plan = [
                {
                    "stage_id": f"item_{i}",
                    "kind": "material_item",
                    "asset_name": value["item"]["asset_name"],
                    "semantic_asset_locator": {
                        "asset_name": value["item"]["asset_name"],
                        "metadata_name": value["item"].get("metadata", {}).get("name"),
                        "save_path": str(value["save_destination"]) if value["save_destination"] else None,
                    },
                }
                for i, value in enumerate(prepared)
            ]
            store.prepare_run("sampler", normalized_inputs, spec_digest, plan, run_id=batch_id)
            durable_run_id = batch_id

        batch = {
            "batch_id": batch_id,
            "state": "running",
            "on_error": args.get("on_error", "stop"),
            "document": ctx.document_id,
            "cancel_requested": False,
            "journal_path": str(store.db_path) if store is not None else None,
            "run_id": durable_run_id,
            "items": [
                {
                    "index": i,
                    "asset_name": value["item"]["asset_name"],
                    "state": "queued",
                    "job_id": None,
                    "attempt_id": None,
                }
                for i, value in enumerate(prepared)
            ],
            "current": None,
        }
        self.batches[batch_id] = batch
        self.batch_inputs[batch_id] = deepcopy(args["items"])

        def _close_store_if_owned():
            if owned_store and store is not None:
                store.close()

        def _record_durable_terminal(index, job_snap, job_state):
            if store is None or durable_run_id is None:
                return
            attempt_id = batch["items"][index].get("attempt_id")
            if not attempt_id:
                return
            status = (
                "success" if job_state == "succeeded" else
                "outcome_unknown" if job_state == "outcome_unknown" else
                "error"
            )
            receipt = {
                "status": status,
                "job_id": job_snap.get("job_id"),
                "job_state": job_state,
                "changes_applied": True if job_state == "succeeded" else "unknown",
                "semantic_asset_locator": {
                    "asset_name": prepared[index]["item"]["asset_name"],
                    "metadata_name": prepared[index]["item"].get("metadata", {}).get("name"),
                    "save_path": str(prepared[index]["save_destination"]) if prepared[index]["save_destination"] else None,
                },
                "exports": (job_snap.get("data") or {}).get("exports") if isinstance(job_snap.get("data"), dict) else None,
                "save": (job_snap.get("data") or {}).get("save") if isinstance(job_snap.get("data"), dict) else None,
                "error": job_snap.get("error"),
            }
            target_state = (
                "succeeded" if job_state == "succeeded" else
                "blocked_unknown" if job_state == "outcome_unknown" else
                "failed"
            )
            store.record_receipt(attempt_id, receipt, terminal=True, state=target_state)

        def completed(job):
            index = batch["current"]
            snap = job.snapshot()
            batch["items"][index].update(state=job.state, result=snap)
            _record_durable_terminal(index, snap, job.state)
            stop = (
                bool(job.cleanup_errors)
                or batch["cancel_requested"]
                or job.state in ("cancelled", "outcome_unknown")
                or (job.state == "failed" and batch["on_error"] == "stop")
            )
            if stop or index + 1 >= len(prepared):
                if stop:
                    for entry in batch["items"][index + 1:]:
                        entry["state"] = "not_started"
                batch["state"] = (
                    "outcome_unknown" if job.state == "outcome_unknown" else
                    "cancelled" if job.state == "cancelled" or (batch["cancel_requested"] and job.state == "succeeded") else
                    "partial_failure" if any(x["state"] != "succeeded" for x in batch["items"]) else
                    "succeeded"
                )
                _close_store_if_owned()
                return
            self.a.defer(lambda: begin(index + 1))

        def begin(index):
            if batch["cancel_requested"]:
                batch["state"] = "cancelled"
                for entry in batch["items"][index:]:
                    entry["state"] = "not_started"
                _close_store_if_owned()
                return None
            try:
                ctx.sync_document(fingerprint=False)
            except Exception as exc:
                batch["state"] = "outcome_unknown"
                batch["error"] = {"code": "batch_document_unconfirmed", "message": str(exc)}
                for entry in batch["items"][index:]:
                    entry["state"] = "not_started"
                _close_store_if_owned()
                return None
            if ctx.document_id != batch["document"]:
                batch["state"] = "outcome_unknown"
                for entry in batch["items"][index:]:
                    entry["state"] = "not_started"
                _close_store_if_owned()
                return None

            attempt_id = None
            if store is not None and durable_run_id is not None:
                stage_id = f"item_{index}"
                att = store.claim_stage(durable_run_id, stage_id, "sampler_batch")
                attempt_id = att["attempt_id"]
                item_payload = _item_spec_payload(prepared[index]["item"])
                store.record_intent(
                    attempt_id,
                    request_id=f"{batch_id}:{stage_id}",
                    payload_digest=request_digest("sampler_material_from_images", item_payload),
                    target={"asset_name": prepared[index]["item"]["asset_name"]},
                    native_session=ctx.session_id,
                )
                batch["items"][index]["attempt_id"] = attempt_id

            try:
                job = self.launch(ctx, prepared[index], completed)
            except Exception as exc:
                batch["state"] = "partial_failure"
                batch["items"][index].update(
                    state="not_started",
                    error={"code": getattr(exc, "code", "batch_item_start_failed"), "message": str(exc)},
                )
                if store is not None and attempt_id is not None:
                    store.record_receipt(
                        attempt_id,
                        {"status": "error", "changes_applied": False, "error": {"code": getattr(exc, "code", "batch_item_start_failed"), "message": str(exc)}},
                        terminal=True,
                        state="failed_no_effect",
                    )
                for entry in batch["items"][index + 1:]:
                    entry["state"] = "not_started"
                _close_store_if_owned()
                return None
            if store is not None and attempt_id is not None:
                store.record_receipt(
                    attempt_id,
                    {"status": "accepted", "job_id": job.id, "session": ctx.session_id},
                    terminal=False,
                )
            batch["current"] = index
            batch["items"][index].update(state="running", job_id=job.id)
            return job

        job = begin(0)
        if job is None:
            return {
                "status": "outcome_unknown" if batch["state"] == "outcome_unknown" else "partial_failure",
                "data": batch,
                "changes_applied": False,
            }
        return job.accepted({
            "batch_id": batch_id,
            "scope": "first_item_job",
            "track_batch_with": "sampler_batch_get",
            "item_count": len(prepared),
            "journal_path": batch["journal_path"],
            "run_id": durable_run_id,
        })

    def folder(self, ctx, args):
        from .folder_inputs import expand
        items = expand(args)
        result = self.batch(ctx, {"items": items, "on_error": args.get("on_error", "stop")})
        batch = self.batches[result["data"]["batch_id"]]
        batch["source"] = {
            "kind": "photo_directory",
            "recursive": False,
            "directory": str(Path(args["directory"]).expanduser().resolve()),
        }
        for entry, item in zip(batch["items"], items):
            entry["source_image"] = item["images"][0]
        result["data"]["source"] = deepcopy(batch["source"])
        return result

    def batch_get(self, ctx, args):
        batch = self.batches.get(args["batch_id"])
        if batch is None:
            raise PreconditionError("unknown_batch", "Batch does not belong to this host session.")
        if batch["state"] == "running" and batch["document"] != ctx.document_id:
            batch["state"] = "outcome_unknown"
        return batch

    def batch_cancel(self, ctx, args):
        batch = self.batch_get(ctx, args)
        if batch["state"] == "running":
            batch["cancel_requested"] = True
            current = batch["items"][batch["current"]]
            job = ctx.jobs.get(current["job_id"])
            if job.state not in TERMINAL:
                job.cancel()
        return batch

    def _resume_from_durable_journal(self, ctx, args):
        """Resume ONLY never-started stages from a durable WorkflowStore journal after restart (S04)."""
        store, owned = self._open_store(args.get("journal_path"))
        if store is None:
            raise PreconditionError("unknown_batch", "Batch does not belong to this host session.")
        try:
            run_id = args.get("run_id") or args["batch_id"]
            run = store.get_run(run_id)
            stored_inputs = run["inputs"]
            raw_items = stored_inputs.get("raw_items") or []
            rehashed = _rehash_durable_inputs(stored_inputs)
            current_spec_digest = _compute_spec_digest(raw_items)
            # Refuse stage reuse if any source image file or spec changed on disk!
            store.check_inputs_unchanged(run_id, rehashed, current_spec_digest)

            stages = run["stages"]
            unresolved = [s for s in stages if s["state"] in ("possibly_submitted", "blocked_unknown", "claimed")]
            if unresolved:
                raise PreconditionError(
                    "batch_recovery_required",
                    "Durable batch has unresolved/unknown stages; reconcile them before resuming. Unknown stages are never reset to not_started.",
                    {"run_id": run_id, "unresolved_stages": [{"stage_id": s["stage_id"], "state": s["state"]} for s in unresolved]},
                )

            eligible = [s["ordinal"] for s in stages if s["state"] == "not_started"]
            indices = args.get("indices")
            if indices is None:
                indices = eligible
            if not indices or len(set(indices)) != len(indices):
                raise PreconditionError("batch_resume_selection", "Select distinct, unstarted item indices; no eligible items were selected.")
            stage_by_ord = {s["ordinal"]: s for s in stages}
            for index in indices:
                if type(index) is not int or index not in stage_by_ord:
                    raise PreconditionError("batch_resume_selection", "An item index is outside the durable batch.")
                st = stage_by_ord[index]["state"]
                if st != "not_started":
                    raise PreconditionError(
                        "batch_resume_item_ineligible",
                        "Only never-started stages are eligible for durable resume. Completed, failed, cancelled and unknown stages are never replayed.",
                        {"index": index, "state": st},
                    )
            selected_items = [deepcopy(raw_items[index]) for index in indices]
        finally:
            if owned:
                store.close()

        result = self.batch(ctx, {
            "items": selected_items,
            "on_error": args.get("on_error", "stop"),
        })
        child_id = result["data"]["batch_id"]
        child = self.batches[child_id]
        child["resumed_from"] = {"run_id": run_id, "journal_path": args.get("journal_path"), "indices": list(indices), "mode": "durable_journal"}
        for child_index, parent_index in enumerate(indices):
            child["items"][child_index]["source_index"] = parent_index
        result["data"]["resumed_from"] = deepcopy(child["resumed_from"])
        return result

    def batch_resume(self, ctx, args):
        if args["batch_id"] not in self.batches and (args.get("journal_path") or self._store is not None):
            return self._resume_from_durable_journal(ctx, args)
        parent = self.batch_get(ctx, args)
        if parent["state"] == "running":
            raise PreconditionError("batch_still_running", "Wait for the original batch to stop before resuming unstarted items.")
        if parent["state"] == "outcome_unknown" or any(
            entry.get("result", {}).get("cleanup_errors") for entry in parent["items"]
        ):
            raise PreconditionError(
                "batch_recovery_required",
                "The original batch has an unknown native outcome or failed cleanup. Resolve its native state before submitting fresh explicit work; this resume route cannot establish recovery.",
            )
        if parent["document"] != ctx.document_id:
            raise PreconditionError("batch_document_changed", "Resume requires the original document in this host session. Submit fresh explicit inputs after reopening or replacing it.")
        indices = args.get("indices")
        if indices is None:
            indices = [
                entry["index"] for entry in parent["items"]
                if entry["state"] == "not_started" and "resumed_batch_id" not in entry
            ]
        if not indices or len(set(indices)) != len(indices):
            raise PreconditionError("batch_resume_selection", "Select distinct, unstarted item indices; no eligible items were selected.")
        for index in indices:
            if type(index) is not int or not 0 <= index < len(parent["items"]):
                raise PreconditionError("batch_resume_selection", "An item index is outside the original batch.")
            entry = parent["items"][index]
            if entry["state"] != "not_started" or "resumed_batch_id" in entry:
                raise PreconditionError(
                    "batch_resume_item_ineligible",
                    "Only never-started items without a previous resume are eligible. Completed, failed, cancelled and unknown jobs are never replayed.",
                    {"index": index, "state": entry["state"]},
                )
        source = self.batch_inputs[parent["batch_id"]]
        result = self.batch(ctx, {
            "items": [deepcopy(source[index]) for index in indices],
            "on_error": args.get("on_error", parent["on_error"]),
        })
        child_id = result["data"]["batch_id"]
        child = self.batches[child_id]
        child["resumed_from"] = {"batch_id": parent["batch_id"], "indices": list(indices)}
        for child_index, parent_index in enumerate(indices):
            child["items"][child_index]["source_index"] = parent_index
            parent["items"][parent_index]["resumed_batch_id"] = child_id
        result["data"]["resumed_from"] = deepcopy(child["resumed_from"])
        return result

    def busy(self):
        return any(batch["state"] == "running" for batch in self.batches.values())

    def document_changed(self):
        for batch in self.batches.values():
            if batch["state"] == "running":
                batch["state"] = "outcome_unknown"
                for item in batch["items"]:
                    if item["state"] == "queued":
                        item["state"] = "not_started"
