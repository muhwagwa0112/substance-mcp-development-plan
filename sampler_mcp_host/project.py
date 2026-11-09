from pathlib import Path
from substance_mcp_common.errors import HostError, PreconditionError
from .native import file_path
from . import phases


class ProjectService:
    def __init__(self, adapter):
        self.a = adapter

    def get(self, ctx, args):
        status = self.a.status()
        if self.a.document_state.replacement_uncertain:
            assets, assets_state = None, "project_replacement_unconfirmed"
        elif ctx.jobs.active() or self.a.output.operations or self.a.workflows.busy():
            assets, assets_state = None, "unavailable_while_busy"
        else:
            ctx.sync_document()
            assets, assets_state = self.a.assets.list(ctx, {}), "observed"
        return {"path": status["path"], "dirty": status["dirty"],
                "dirty_state": status["dirty_state"], "document_state": self.a.document_state.snapshot(),
                "assets": assets, "assets_state": assets_state}

    def preserve(self, ctx, args):
        choices = sum(bool(args.get(k)) for k in ("save_current", "save_current_as", "discard_current"))
        if choices > 1:
            raise PreconditionError("conflicting_preservation", "Choose exactly one preservation policy.")
        current = self.a.status()
        uncertain = self.a.document_state.replacement_uncertain
        if uncertain and not choices:
            raise PreconditionError("prior_replacement_unconfirmed", "A prior project mutation has an unconfirmed outcome. Read its state and explicitly preserve or discard it before another replacement.")
        if uncertain and not current["project_open"] and not args.get("discard_current"):
            raise PreconditionError("unconfirmed_document", "No native project was confirmed; do not call native save or enumerate assets. Explicit discard_current is required for a new replacement.")
        if current["project_open"]:
            if not choices:
                raise PreconditionError("preservation_required", "Dirty state is unavailable. Save the current document or explicitly discard it before replacement.")
            if args.get("save_current_as"):
                raise PreconditionError("preservation_sequence_required", "Preservation must complete its save job before document replacement.")
            elif args.get("save_current"):
                raise PreconditionError("preservation_sequence_required", "Preservation must complete its save job before document replacement.")

    def preserve_then(self, ctx, args, callback, kind):
        """One accepted job includes preservation before a single replacement."""
        choices = sum(bool(args.get(k)) for k in ("save_current", "save_current_as", "discard_current"))
        if choices != 1:
            raise PreconditionError("conflicting_preservation", "Choose exactly one preservation policy.")
        ctx.require_project()
        current = self.a.read_project_path()
        target = args.get("save_current_as") or current
        if not target:
            raise PreconditionError("save_as_required", "Preserving this unsaved document requires save_current_as.")
        save_args = {"path": target, "overwrite": not bool(args.get("save_current_as"))}
        self.save_destination(save_args)
        job = ctx.jobs.create(kind)
        job.start()
        def saved(data, error):
            if error:
                job.finish("outcome_unknown", data={"preservation": data, "replacement_started": False}, error=error)
                return
            values = {key: value for key, value in args.items() if key not in ("save_current", "save_current_as")}
            values["discard_current"] = True  # Only after our observed successful save.
            try:
                callback(ctx, values, _job=job)
            except Exception as exc:
                job.fail(getattr(exc, "code", "project_replacement_failed"), str(exc), {"preservation": data})
        self.save_observed(ctx, save_args, job, saved, current=bool(args.get("save_current")))
        return job.accepted({"phase": "preserving_current_document", "replacement_started": False})

    @staticmethod
    def destination(args):
        name = args["name"]
        if not name.strip() or Path(name).name != name or any(c in name for c in '<>:"/\\|?*'):
            raise PreconditionError("invalid_project_name", "Use a plain project name.")
        path = Path(args["path"])
        if not path.is_absolute():
            raise PreconditionError("absolute_path_required", "Use an absolute project destination.")
        if path.is_dir():
            folder, candidate = path.resolve(), path.resolve() / (name + ".ssa")
        else:
            candidate = file_path(str(path), exists=False, suffix=".ssa")
            if candidate.stem.casefold() != name.casefold():
                raise PreconditionError("project_name_path_mismatch", "An SSA filename must match name + .ssa. Use its stem as name, or supply an existing directory.",
                    {"name": name, "path_stem": candidate.stem})
            folder = candidate.parent
        return name, folder, candidate

    @staticmethod
    def _check_public_creation_version():
        from PySide6.QtCore import QCoreApplication
        app = QCoreApplication.instance()
        version = app.applicationVersion() if app else None
        if version in ("6.0.4", "6.0.4.0"):
            # Installed create_project(name, path) promises creation AND save,
            # but exposes no initial-material argument or completion callback.
            # From Home in 6.0.4 it returned before saveProjectAs reported an
            # invalid document asset and native autosave/render crashed. A
            # matching header cannot make that empty document safe to access.
            raise PreconditionError("native_project_create_unsafe",
                "Sampler 6.0.4 public create_project produced an invalid empty document from Home and later crashed. "
                "Creation and header-only recovery are refused before preservation or mutation. "
                "Use native File > New Project > Custom Project, then complete New Material > Adobe Standard Material > Create "
                "and confirm the saved SSA and active project path.",
                {"host_version": version, "native_api": "create_project(name, path)",
                 "replacement_started": False, "automatic_retry": False,
                 "documentation": "Resources/pythonapi-doc/html/_generate/substance_sampler.create_project.html"})

    def recover_created(self, ctx, args):
        self._check_public_creation_version()
        name, _, candidate = self.destination(args)
        if not args["confirm_owned_creation"] or not self.a.document_state.replacement_uncertain:
            raise PreconditionError("owned_creation_required", "Recovery requires an earlier unconfirmed replacement and explicit confirmation that this is your created document.")
        if self.a.read_project_path():
            raise PreconditionError("saved_document_present", "Recovery is only for the prior created, unsaved document.")
        witness = self.a.ui.project_witness(name)
        if not witness["confirmed"]:
            raise PreconditionError("project_header_unconfirmed", "The exact created project header was not observed; native asset access remains disabled.", witness)
        self.a.document_state.record_creation(name, candidate)
        self.a.invalidate_project_assets("confirm_owned_document")
        self.a.document_state.confirm_created()
        phases.record("project.created_unsaved.confirmed", reason="owned_recovery_and_qt_header")
        return {"document_created": True, "saved": False, "path": None, "save_required": True,
                "native_mutation_retried": False, "witness": witness}

    def create(self, ctx, args, _job=None):
        self._check_public_creation_version()
        import time
        from PySide6.QtCore import QTimer
        name, folder, candidate = self.destination(args)
        if candidate.exists():
            raise PreconditionError("output_exists", "Project creation would replace an existing SSA file.")
        if _job is None and (args.get("save_current") or args.get("save_current_as")):
            return self.preserve_then(ctx, args, self.create, "project_create")
        self.preserve(ctx, args)
        # Invalidate the old epoch before creating the job. A later expected
        # saved path is adopted in this epoch, so polling cannot invalidate it.
        previous_path = self.a.read_project_path()
        prior_epoch = self.a.document_state.epoch
        self.a.replace_document(path="", uncertain=True)
        if _job is not None:
            self.a.document_state.epoch = prior_epoch
        self.a.document_state.record_creation(name, candidate)
        self.a.document_state.pending_previous_path = previous_path
        ctx.sync_document(fingerprint=False)
        epoch = self.a.document_state.epoch
        job = _job or ctx.jobs.create("project_create")
        if _job is None:
            job.start()
        self.a.invalidate_project_assets("project_create")
        try:
            with phases.native_call("create_project"):
                # Public signature: name and destination folder. Its return
                # does not establish creation or persistence; observe both.
                self.a.api.create_project(name, str(folder))
        except Exception as exc:
            job.finish("outcome_unknown", error={"code": "project_create_outcome_unknown", "message": str(exc)})
            return job.accepted({"automatic_retry": False})
        timer = QTimer(self.a.dispatcher)
        timer.setInterval(250)
        started = time.monotonic()

        def cleanup():
            timer.stop()
            timer.deleteLater()

        job.add_cleanup(cleanup)

        def poll():
            try:
                actual = self.a.read_project_path()
                if self.a.document_state.epoch != epoch:
                    ctx.sync_document(fingerprint=False)
                    return
                saved = bool(actual and Path(actual).resolve() == candidate and candidate.is_file() and candidate.stat().st_size > 0)
                witness = self.a.ui.project_witness(name)
                if saved and witness["confirmed"]:
                    self.a.document_state.confirm_created()
                    self.a._asset_read_requires_reopen = False
                    phases.record("project.create.confirmed", reason="saved_path_and_project_header")
                    job.succeed({"document_created": True, "saved": True, "path": actual,
                        "expected_path": str(candidate), "save_required": False,
                        "witness": witness, "automatic_retry": False})
                    if _job is not None:
                        import uuid
                        self.a.document_state.epoch = str(uuid.uuid4())
                        ctx.sync_document(fingerprint=False)
                elif time.monotonic() - started >= 8:
                    job.finish("outcome_unknown", data={"expected_path": str(candidate), "observed_path": actual or None,
                        "witness": witness, "automatic_retry": False}, error={"code": "project_create_unconfirmed",
                        "message": "The single native call did not yield both the expected active path with a nonempty SSA and the exact project header within eight seconds."})
            except Exception as exc:
                job.finish("outcome_unknown", error={"code": "project_create_observation_failed", "message": str(exc)})

        timer.timeout.connect(self.a.callback(poll))
        timer.start()
        return job.accepted({"expected_path": str(candidate), "completion": "bounded_path_and_owned_header_readback", "automatic_retry": False})

    def open(self, ctx, args, _job=None):
        import time
        from PySide6.QtCore import QTimer
        path = file_path(args["path"], suffix=".ssa")
        if _job is None and (args.get("save_current") or args.get("save_current_as")):
            return self.preserve_then(ctx, args, self.open, "project_open")
        self.preserve(ctx, args)
        previous_path = self.a.read_project_path()
        if previous_path and Path(previous_path).resolve() == path:
            raise PreconditionError("project_already_open",
                "Sampler does not reload an already open path. Opening it again cannot discard edits or verify persistence; open another document first.")
        prior_epoch = self.a.document_state.epoch
        self.a.replace_document(path="", uncertain=True)
        if _job is not None:
            self.a.document_state.epoch = prior_epoch
        self.a.document_state.expected_path = str(path)
        self.a.document_state.pending_previous_path = previous_path
        ctx.sync_document(fingerprint=False)
        job = _job or ctx.jobs.create("project_open")
        if _job is None:
            job.start()
        document = ctx.document_id
        self.a.invalidate_project_assets("project_open")
        timer = QTimer(self.a.dispatcher)
        timer.setInterval(250)
        started = time.monotonic()
        def cleanup():
            timer.stop()
            timer.deleteLater()
        job.add_cleanup(cleanup)
        def poll():
            try:
                ctx.sync_document(fingerprint=False)
                if ctx.document_id != document or job.state in {"succeeded", "failed", "outcome_unknown", "cancelled"}:
                    return
                observed = self.a.document_state.path
                witness = self.a.ui.project_witness(path.stem)
                if observed and Path(observed).resolve() == path and witness["confirmed"]:
                    self.a.document_state.replacement_uncertain = False
                    self.a.document_state.pending_previous_path = None
                    self.a._asset_read_requires_reopen = False
                    job.succeed({"path": str(path), "opened": True, "witness": witness,
                        "completion": "event_loop_active_path_and_project_header", "automatic_retry": False})
                    if _job is not None:
                        import uuid
                        self.a.document_state.epoch = str(uuid.uuid4())
                        ctx.sync_document(fingerprint=False)
                elif time.monotonic() - started >= 15:
                    job.finish("outcome_unknown", data={"expected_path": str(path), "observed_path": observed or None,
                        "witness": witness}, error={"code": "project_open_unconfirmed", "message": "The single open request was not confirmed within fifteen seconds."})
            except Exception as exc:
                job.finish("outcome_unknown", error={"code": "project_open_readback_failed", "message": str(exc)})
        timer.timeout.connect(self.a.callback(poll))
        def start_open():
            nonlocal started
            if self.a._closed or job.state not in {"queued", "running"}:
                return
            try:
                ctx.sync_document(fingerprint=False)
                if ctx.document_id != document:
                    return
                with phases.native_call("open_project"):
                    self.a.api.open_project(str(path))
                if self.a._closed or job.state not in {"queued", "running"}:
                    return
                started = time.monotonic()
                timer.start()
            except Exception as exc:
                job.finish("outcome_unknown", error={"code": "project_open_outcome_unknown", "message": str(exc)})
        # Return the job handle before entering the SDK. Native open can stall
        # during replacement; the client must retain a specific operation to
        # inspect after recovery instead of losing the job in a timed-out call.
        self.a.defer(start_open)
        return job.accepted({"path": str(path), "automatic_retry": False})

    def confirm_open(self, ctx, args):
        """Finish observing a timed-out open after its native dialog is resolved."""
        import uuid
        ctx.require_idle()
        job = ctx.jobs.get(args["job_id"])
        data = job.data or {}
        state = self.a.document_state
        if (job.kind != "project_open" or job.state != "outcome_unknown"
                or (job.error or {}).get("code") != "project_open_unconfirmed"
                or job.document != ctx.document_id or not state.replacement_uncertain
                or not data.get("expected_path")):
            raise PreconditionError("owned_open_confirmation_required",
                "Use this document's timed-out native open job after resolving its dialog. No open is replayed.")
        expected = Path(data["expected_path"]).resolve()
        actual = self.a.read_project_path()
        witness = self.a.ui.project_witness(expected.stem)
        if (not actual or Path(actual).resolve() != expected or not state.expected_path
                or Path(state.expected_path).resolve() != expected or not witness["confirmed"]):
            raise PreconditionError("project_open_still_unconfirmed",
                "The expected project path and unobstructed native header are not yet confirmed.", {"witness": witness})
        state.replacement_uncertain = False
        state.pending_previous_path = None
        self.a._asset_read_requires_reopen = False
        state.epoch = str(uuid.uuid4())
        ctx.sync_document(fingerprint=False)
        return {"confirmed": True, "path": str(expected), "open_job_id": job.id,
                "witness": witness, "native_open_replayed": False,
                "references_invalidated": True, "prior_job_state": job.state}

    def save(self, ctx, args):
        path = self.a.read_project_path()
        if not path:
            raise PreconditionError("save_as_required", "The confirmed document has no saved path. Use save_as.")
        job = ctx.jobs.create("project_save")
        job.start()
        self.save_observed(ctx, {"path": path, "overwrite": True}, job, self._save_complete(job), current=True)
        return job.accepted({"path": path, "completion": "event_loop_path_and_file_readback"})

    @staticmethod
    def _save_complete(job):
        def complete(data, error):
            if error:
                job.finish("outcome_unknown", data=data, error=error)
            else:
                job.succeed(data)
        return complete

    def save_as(self, ctx, args):
        path = self.save_destination(args)
        job = ctx.jobs.create("project_save_as")
        job.start()
        self.save_observed(ctx, {**args, "path": str(path)}, job, self._save_complete(job))
        return job.accepted({"path": str(path), "completion": "event_loop_path_and_file_readback"})

    @staticmethod
    def save_destination(args):
        path = file_path(args["path"], exists=False, suffix=".ssa")
        if path.exists() and not args.get("overwrite", False):
            raise PreconditionError("output_exists", "Set overwrite explicitly to replace the SSA file.")
        return path

    def save_observed(self, ctx, args, job, complete, current=False):
        """Compose the same asynchronous primitive into workflows, one job.

        Installed save_as queues work: its immediate return/path is insufficient.
        Wait for the requested active path and a changed, nonempty file stable
        over two GUI event-loop ticks. No save retry and no processEvents loop.
        """
        import time
        from PySide6.QtCore import QTimer
        path = self.save_destination(args)
        def stamp():
            value = path.stat() if path.is_file() else None
            return (value.st_size, value.st_mtime_ns) if value else None
        before = stamp()
        self.a.document_state.expected_path = str(path)
        document = ctx.document_id
        try:
            with phases.native_call("save_project" if current else "save_project_as"):
                returned = self.a.api.save_project() if current else self.a.api.save_project_as(str(path))
        except Exception as exc:
            complete(None, {"code": "project_save_outcome_unknown", "message": str(exc)})
            return
        timer = QTimer(self.a.dispatcher)
        timer.setInterval(250)
        started, previous, stable = time.monotonic(), None, 0
        def cleanup():
            timer.stop()
            timer.deleteLater()
        job.add_cleanup(cleanup)
        def poll():
            nonlocal previous, stable
            if job.state in {"succeeded", "failed", "cancelled", "outcome_unknown"}:
                cleanup()
                return
            try:
                ctx.sync_document(fingerprint=False)
                if ctx.document_id != document:
                    cleanup()
                    return
                actual = self.a.document_state.path
                now = stamp()
                valid = bool(actual and Path(actual).resolve() == path and now and now[0] > 0 and now != before)
                stable = stable + 1 if valid and now == previous else 0
                previous = now
                if stable >= 2:
                    cleanup()
                    phases.record("project.save.confirmed", main_thread=True)
                    complete({"path": str(path), "bytes": now[0], "saved": True, "dirty": None,
                        "active_path_changed": not current, "detached_backup": False,
                        "completion": "active_path_and_changed_file_stable_across_gui_ticks"}, None)
                elif time.monotonic() - started >= 30:
                    cleanup()
                    complete({"path": str(path), "observed_path": actual or None, "saved": False,
                        "native_return_type": type(returned).__name__, "automatic_retry": False},
                        {"code": "project_save_unconfirmed", "message": "The queued save was not confirmed by active path and changed, stable file within thirty seconds."})
            except Exception as exc:
                cleanup()
                complete(None, {"code": "project_save_readback_failed", "message": str(exc)})
        timer.timeout.connect(self.a.callback(poll))
        timer.start()
