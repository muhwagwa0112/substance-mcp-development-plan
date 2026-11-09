"""Recipes compose the same public primitives as the individual domain tools."""
from pathlib import Path
from copy import deepcopy
import uuid
from substance_mcp_common.errors import PreconditionError
from .native import creation, dimensions, file_path
from .output import TERMINAL, UNKNOWN_ERRORS


class WorkflowService:
    def __init__(self, adapter):
        self.a = adapter
        self.batches = {}
        self.batch_inputs = {}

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
        prepared_import = self.a.assets.prepare_import(args, textures)
        self.a.assets.validate_metadata(item.get("metadata", {}))
        activate, deactivate = item.get("activate_channels", []), item.get("deactivate_channels", [])
        if set(activate) & set(deactivate):
            raise PreconditionError("conflicting_channels", "A channel cannot be activated and deactivated together.")
        steps = []
        for step in item.get("recipe", []):
            if ("resource" in step) == ("name" in step):
                raise PreconditionError("exclusive_recipe_resource", "Each recipe step needs exactly one resource handle or exact name.")
            resource = (self.a.refs.resolve_resource(ctx, step["resource"], step["kind"] + "s") if "resource" in step
                        else self.a.catalog.exact(ctx, step["kind"], step["name"]))
            blend = self.a.layers.blend(step)
            if step["kind"] != "material" and "blend_channels" in step:
                raise PreconditionError("not_material_layer", "Filter recipe steps cannot have blend channels.")
            steps.append((step, resource, blend))
        if "save_path" in item:
            destination = file_path(item["save_path"], exists=False, suffix=".ssa")
            current = self.a.api.get_project_path()
            if destination.exists() and (not current or destination != Path(current).resolve()):
                raise PreconditionError("output_exists", "Workflow refuses to overwrite an unrelated SSA file.")
        # Resolve every export enum/path/resource before creating the new asset.
        for output in item.get("exports", []):
            self.a.output.prepare_options(output, item.get("metadata", {}).get("name", item["asset_name"]))
        return {"item": item, "creation": options, "import_args": args, "import": prepared_import,
                "textures": textures, "steps": steps}

    def launch(self, ctx, prepared, on_terminal=None):
        item = prepared["item"]
        job = ctx.jobs.create("sampler_material_from_images")
        state = {"asset": None, "import_layer": None, "recipe_layers": [], "exports": [],
                 "save": None, "cancel": False, "phase": "queued", "document": ctx.document_id}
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
            return {"asset": self.a.assets.describe(ctx, asset) if asset is not None else None,
                    "phase": state["phase"], "exports": state["exports"], "save": state["save"],
                    "channels": self.a.encode(top.output_usages) if top is not None else [],
                    "cancel_requested": state["cancel"], "applied_changes_retained": True}

        def finish(error=None):
            if job.state in TERMINAL:
                return
            uncertain = bool(error and (error["code"] in UNKNOWN_ERRORS or error["code"] in {
                "project_save_outcome_unknown", "project_save_unconfirmed", "project_save_readback_failed"}))
            try:
                # A failed start/cancel/document read does not make native
                # getters safe. Return only the already observed state then.
                data = ({"phase": state["phase"], "exports": state["exports"], "save": state["save"],
                         "last_observed": job.data, "cancel_requested": state["cancel"],
                         "applied_changes_retained": True, "native_result_readback": "not_attempted"}
                        if uncertain else result())
            except Exception as exc:
                data = {"phase": state["phase"], "exports": state["exports"], "save": state["save"],
                        "cancel_requested": state["cancel"], "applied_changes_retained": True,
                        "result_readback_error": str(exc)}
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
            # Official scheduler always enters on Qt main. Refresh before any
            # deferred mutation so a UI project replacement cannot retarget work.
            try:
                ctx.sync_document(fingerprint=False)
            except Exception as exc:
                job.finish("outcome_unknown", data={"phase": state["phase"], "exports": state["exports"],
                    "applied_changes_retained": True}, error={"code": "workflow_document_unconfirmed", "message": str(exc)})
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
                finish({"code": getattr(exc, "code", "workflow_failed"), "message": str(exc)})

        def save_and_finish():
            state["phase"] = "save"
            if "save_path" in item:
                destination = file_path(item["save_path"], exists=False, suffix=".ssa")
                current = self.a.read_project_path()
                # The destination may have appeared since recipe preflight.
                # Never silently overwrite a newly created, unrelated SSA.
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
            options = item["exports"][index]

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
                self.a.parameters.assign(ctx, imported.native, edit)
            for step, resource, blend in prepared["steps"]:
                current = list(asset.native.get_layers())
                position = max((layer.position for layer in current), default=0)
                layer = self.a.layers.insert_native(asset, step["kind"], resource, position, True, blend)
                state["recipe_layers"].append(layer.native)
                for edit in step.get("parameters", []):
                    self.a.parameters.assign(ctx, layer.native, edit)
                if "channels" in step:
                    self.a.layers.channels_native(layer.native, step["channels"])
                if "blend_channels" in step:
                    self.a.layers.channels_native(layer.native, step["blend_channels"], "blend")
            self.a.assets.set_metadata(asset.native, item.get("metadata", {}))
            if item.get("activate_channels"):
                asset.native.activate_channels(item["activate_channels"])
            if item.get("deactivate_channels"):
                asset.native.deactivate_channels(item["deactivate_channels"])
            state["phase"] = "compute"
            ctx.bump()
            job.update(data={"phase": state["phase"], "asset": self.a.assets.describe(ctx, asset)})
            self.a.output.barrier(ctx, asset, job, computed, cancel_callback=cancel)

        self.a.defer(lambda: guarded(build))
        return job

    def material(self, ctx, args):
        prepared = self.prepare(ctx, args)
        job = self.launch(ctx, prepared)
        return job.accepted({"asset_name": args["asset_name"], "completion": "native_export_barrier_then_requested_exports"})

    def batch(self, ctx, args):
        prepared = [self.prepare(ctx, item) for item in args["items"]]
        batch_id = str(uuid.uuid4())
        batch = {"batch_id": batch_id, "state": "running", "on_error": args.get("on_error", "stop"),
                 "document": ctx.document_id, "cancel_requested": False, "items": [
                     {"index": i, "asset_name": value["item"]["asset_name"], "state": "queued", "job_id": None}
                     for i, value in enumerate(prepared)], "current": None}
        self.batches[batch_id] = batch
        self.batch_inputs[batch_id] = deepcopy(args["items"])

        def completed(job):
            index = batch["current"]
            batch["items"][index].update(state=job.state, result=job.snapshot())
            stop = (bool(job.cleanup_errors) or batch["cancel_requested"]
                    or job.state in ("cancelled", "outcome_unknown")
                    or (job.state == "failed" and batch["on_error"] == "stop"))
            if stop or index + 1 >= len(prepared):
                if stop:
                    for entry in batch["items"][index + 1:]:
                        entry["state"] = "not_started"
                batch["state"] = ("outcome_unknown" if job.state == "outcome_unknown" else
                                  "cancelled" if job.state == "cancelled" or (batch["cancel_requested"] and job.state == "succeeded") else
                                  "partial_failure" if any(x["state"] != "succeeded" for x in batch["items"]) else "succeeded")
                return
            self.a.defer(lambda: begin(index + 1))

        def begin(index):
            if batch["cancel_requested"]:
                batch["state"] = "cancelled"
                for entry in batch["items"][index:]:
                    entry["state"] = "not_started"
                return None
            try:
                ctx.sync_document(fingerprint=False)
            except Exception as exc:
                batch["state"] = "outcome_unknown"
                batch["error"] = {"code": "batch_document_unconfirmed", "message": str(exc)}
                for entry in batch["items"][index:]:
                    entry["state"] = "not_started"
                return None
            if ctx.document_id != batch["document"]:
                batch["state"] = "outcome_unknown"
                for entry in batch["items"][index:]:
                    entry["state"] = "not_started"
                return None
            try:
                job = self.launch(ctx, prepared[index], completed)
            except Exception as exc:
                batch["state"] = "partial_failure"
                batch["items"][index].update(state="not_started",
                    error={"code": getattr(exc, "code", "batch_item_start_failed"), "message": str(exc)})
                for entry in batch["items"][index + 1:]:
                    entry["state"] = "not_started"
                return None
            batch["current"] = index
            batch["items"][index].update(state="running", job_id=job.id)
            return job

        job = begin(0)
        if job is None:
            return {"status": "outcome_unknown" if batch["state"] == "outcome_unknown" else "partial_failure",
                    "data": batch, "changes_applied": False}
        return job.accepted({"batch_id": batch_id, "scope": "first_item_job", "track_batch_with": "sampler_batch_get",
                             "item_count": len(prepared)})

    def folder(self, ctx, args):
        from .folder_inputs import expand
        items = expand(args)
        result = self.batch(ctx, {"items": items, "on_error": args.get("on_error", "stop")})
        batch = self.batches[result["data"]["batch_id"]]
        batch["source"] = {"kind": "photo_directory", "recursive": False,
                           "directory": str(Path(args["directory"]).expanduser().resolve())}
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

    def batch_resume(self, ctx, args):
        parent = self.batch_get(ctx, args)
        if parent["state"] == "running":
            raise PreconditionError("batch_still_running", "Wait for the original batch to stop before resuming unstarted items.")
        if parent["state"] == "outcome_unknown" or any(
                entry.get("result", {}).get("cleanup_errors") for entry in parent["items"]):
            raise PreconditionError("batch_recovery_required", "The original batch has an unknown native outcome or failed cleanup. Resolve its native state before submitting fresh explicit work; this resume route cannot establish recovery.")
        if parent["document"] != ctx.document_id:
            raise PreconditionError("batch_document_changed", "Resume requires the original document in this host session. Submit fresh explicit inputs after reopening or replacing it.")
        indices = args.get("indices")
        if indices is None:
            indices = [entry["index"] for entry in parent["items"]
                       if entry["state"] == "not_started" and "resumed_batch_id" not in entry]
        if not indices or len(set(indices)) != len(indices):
            raise PreconditionError("batch_resume_selection", "Select distinct, unstarted item indices; no eligible items were selected.")
        for index in indices:
            if type(index) is not int or not 0 <= index < len(parent["items"]):
                raise PreconditionError("batch_resume_selection", "An item index is outside the original batch.")
            entry = parent["items"][index]
            if entry["state"] != "not_started" or "resumed_batch_id" in entry:
                raise PreconditionError("batch_resume_item_ineligible", "Only never-started items without a previous resume are eligible. Completed, failed, cancelled and unknown jobs are never replayed.", {"index": index, "state": entry["state"]})
        # Re-run ordinary preflight against the current files, resources and
        # destinations. Retain no prepared native handles across batches.
        source = self.batch_inputs[parent["batch_id"]]
        result = self.batch(ctx, {"items": [deepcopy(source[index]) for index in indices],
                                  "on_error": args.get("on_error", parent["on_error"])})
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
