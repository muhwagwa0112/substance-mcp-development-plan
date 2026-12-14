import dataclasses
from pathlib import Path
import time
import zipfile

from substance_mcp_common.errors import HostError, PreconditionError
from .native import file_path
from . import phases


@dataclasses.dataclass(frozen=True)
class SaveObservation:
    requested_path: str
    active_project_path: str | None
    create_vs_replace: str  # "create" | "replace"
    before_stat: dict | None
    after_stat: dict | None
    file_changed: bool
    file_stable_observed: bool
    native_save_completed: object  # True | False | "unknown"
    dirty_before: bool | None
    dirty_after: bool | None
    durability: str  # "unknown" | "reopen_verified"
    persistence_verified: bool
    production_persistence_verified: bool
    ssa_structure_checked: bool
    ssa_signature: dict | None
    no_op_save_observed: bool = False
    no_op_save_possible: bool = False
    completion: str = "unconfirmed"


def inspect_ssa_file(path):
    """Inspect real non-empty archive/file signature without fabricating undocumented SSA schema claims."""
    p = Path(path)
    if not p.is_file():
        return {
            "valid": False,
            "exists": False,
            "bytes": 0,
            "container": None,
            "internal_ssa_schema_verified": False,
            "error": "file_missing",
        }
    size = p.stat().st_size
    if size <= 0:
        return {
            "valid": False,
            "exists": True,
            "bytes": 0,
            "container": None,
            "internal_ssa_schema_verified": False,
            "error": "empty_file",
        }
    try:
        with p.open("rb") as stream:
            head = stream.read(32)
    except OSError as exc:
        return {
            "valid": False,
            "exists": True,
            "bytes": size,
            "container": None,
            "internal_ssa_schema_verified": False,
            "error": str(exc),
        }
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(p) as archive:
                members = archive.infolist()
                if not members:
                    return {
                        "valid": False,
                        "exists": True,
                        "bytes": size,
                        "container": "empty_zip",
                        "internal_ssa_schema_verified": False,
                        "error": "empty_zip_archive",
                    }
                return {
                    "valid": True,
                    "exists": True,
                    "bytes": size,
                    "container": "zip_archive",
                    "zip_members": len(members),
                    "internal_ssa_schema_verified": False,
                }
        except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
            return {
                "valid": False,
                "exists": True,
                "bytes": size,
                "container": "corrupt_zip",
                "internal_ssa_schema_verified": False,
                "error": str(exc),
            }
    if head.startswith(b"SQLite format 3\x00"):
        return {
            "valid": True,
            "exists": True,
            "bytes": size,
            "container": "sqlite",
            "internal_ssa_schema_verified": False,
        }
    return {
        "valid": True,
        "exists": True,
        "bytes": size,
        "container": "nonempty_binary",
        "internal_ssa_schema_verified": False,
    }


def verify_reopen_comparison(before_snapshot, after_snapshot):
    """Compare pre-save and post-reopen project snapshots before promoting persistence_verified."""
    diffs = []
    if not isinstance(before_snapshot, dict) or not isinstance(after_snapshot, dict):
        return {
            "persistence_verified": False,
            "production_persistence_verified": False,
            "durability": "unknown",
            "diffs": ["invalid_snapshot"],
        }
    before_assets = {a.get("name"): a for a in before_snapshot.get("assets", [])}
    after_assets = {a.get("name"): a for a in after_snapshot.get("assets", [])}
    if set(before_assets) != set(after_assets):
        diffs.append({
            "kind": "asset_set_mismatch",
            "missing": sorted(set(before_assets) - set(after_assets)),
            "extra": sorted(set(after_assets) - set(before_assets)),
        })
    for name in sorted(set(before_assets) & set(after_assets)):
        b_asset, a_asset = before_assets[name], after_assets[name]
        for field in ("material_model", "layers", "metadata", "parameters"):
            if b_asset.get(field) != a_asset.get(field):
                diffs.append({"kind": "asset_field_mismatch", "asset": name, "field": field})
    matched = not diffs
    return {
        "persistence_verified": matched,
        "production_persistence_verified": matched,
        "durability": "reopen_verified" if matched else "unknown",
        "diffs": diffs,
    }


class ProjectService:
    def __init__(self, adapter, *, timer_factory=None):
        self.a = adapter
        self._timer_factory = timer_factory
        self._save_fence = None
        self.save_timeout_seconds = 30.0

    def _create_timer(self):
        if self._timer_factory is not None:
            return self._timer_factory()
        from PySide6.QtCore import QTimer
        return QTimer(self.a.dispatcher)

    def has_uncertain_save_fence(self):
        return self._save_fence is not None

    def save_fence_status(self):
        return {
            "active": self._save_fence is not None,
            "fence": dict(self._save_fence) if self._save_fence is not None else None,
            "blocks_conflicting_project_mutations": self._save_fence is not None,
            "reads_allowed": True,
        }

    def _require_no_save_fence(self, operation):
        if self._save_fence is not None:
            raise PreconditionError(
                "save_outcome_fence_active",
                f"Cannot perform '{operation}' while a prior save operation has an unknown outcome. "
                "Read-only status and inspection remain available; reconcile the save fence before close, replace, or another save.",
                self.save_fence_status(),
            )

    def reconcile_save_fence(self, *, verified=False, reason=None):
        if not verified:
            raise PreconditionError(
                "save_fence_reconciliation_unverified",
                "Releasing the save outcome fence requires explicit verified reconciliation.",
                self.save_fence_status(),
            )
        previous = self._save_fence
        self._save_fence = None
        return {"released": True, "previous_fence": previous, "reason": reason or "verified_reconciliation"}

    def _read_dirty(self, ctx):
        try:
            state = self.a.ui.document_state(ctx, {})
            dirty = state.get("dirty")
            return dirty if isinstance(dirty, bool) else None
        except Exception:
            return None

    def get(self, ctx, args):
        status = self.a.status()
        if self.a.document_state.replacement_uncertain:
            assets, assets_state = None, "project_replacement_unconfirmed"
        elif ctx.jobs.active() or self.a.output.operations or self.a.output.has_active_fence() or self.a.workflows.busy():
            assets, assets_state = None, "unavailable_while_busy"
        else:
            ctx.sync_document()
            assets, assets_state = self.a.assets.list(ctx, {}), "observed"
        return {
            "path": status["path"],
            "dirty": status["dirty"],
            "dirty_state": status["dirty_state"],
            "document_state": self.a.document_state.snapshot(),
            "save_fence": self.save_fence_status(),
            "assets": assets,
            "assets_state": assets_state,
        }

    def preserve(self, ctx, args):
        self._require_no_save_fence("project_replace")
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
        self._require_no_save_fence(kind)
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
                raise PreconditionError(
                    "project_name_path_mismatch",
                    "An SSA filename must match name + .ssa. Use its stem as name, or supply an existing directory.",
                    {"name": name, "path_stem": candidate.stem},
                )
            folder = candidate.parent
        return name, folder, candidate

    @staticmethod
    def _check_public_creation_version():
        from PySide6.QtCore import QCoreApplication
        from .host_versions import UNSAFE_PUBLIC_CREATE_PROJECT_VERSIONS
        app = QCoreApplication.instance()
        version = app.applicationVersion() if app else None
        if version in UNSAFE_PUBLIC_CREATE_PROJECT_VERSIONS:
            raise PreconditionError(
                "native_project_create_unsafe",
                f"Sampler {version} public create_project does not produce a confirmed active saved document from Home "
                "(and crashed in 6.0.4). Creation and header-only recovery are refused before preservation or mutation. "
                "Use native File > New Project > Custom Project, then complete New Material > Adobe Standard Material > Create "
                "and confirm the saved SSA and active project path.",
                {
                    "host_version": version,
                    "native_api": "create_project(name, path)",
                    "replacement_started": False,
                    "automatic_retry": False,
                    "documentation": "Resources/pythonapi-doc/html/_generate/substance_sampler.create_project.html",
                },
            )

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
        return {
            "document_created": True,
            "saved": False,
            "path": None,
            "save_required": True,
            "native_mutation_retried": False,
            "witness": witness,
        }

    def create(self, ctx, args, _job=None):
        self._require_no_save_fence("project_create")
        self._check_public_creation_version()
        name, folder, candidate = self.destination(args)
        if candidate.exists():
            raise PreconditionError("output_exists", "Project creation would replace an existing SSA file.")
        if _job is None and (args.get("save_current") or args.get("save_current_as")):
            return self.preserve_then(ctx, args, self.create, "project_create")
        self.preserve(ctx, args)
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
                self.a.api.create_project(name, str(folder))
        except Exception as exc:
            job.finish("outcome_unknown", error={"code": "project_create_outcome_unknown", "message": str(exc)})
            return job.accepted({"automatic_retry": False})
        timer = self._create_timer()
        timer.setInterval(250)
        started = time.monotonic()

        def cleanup():
            timer.stop()
            delete_later = getattr(timer, "deleteLater", None)
            if callable(delete_later):
                delete_later()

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
                    ssa_sig = inspect_ssa_file(candidate)
                    self.a.document_state.confirm_created()
                    self.a._asset_read_requires_reopen = False
                    phases.record("project.create.confirmed", reason="saved_path_and_project_header")
                    job.succeed({
                        "document_created": True,
                        "saved": True,
                        "path": actual,
                        "expected_path": str(candidate),
                        "save_required": False,
                        "create_vs_replace": "create",
                        "ssa_structure_checked": True,
                        "ssa_signature": ssa_sig,
                        "persistence_verified": False,
                        "production_persistence_verified": False,
                        "witness": witness,
                        "automatic_retry": False,
                    })
                    if _job is not None:
                        import uuid
                        self.a.document_state.epoch = str(uuid.uuid4())
                        ctx.sync_document(fingerprint=False)
                elif time.monotonic() - started >= 8:
                    job.finish(
                        "outcome_unknown",
                        data={"expected_path": str(candidate), "observed_path": actual or None,
                              "witness": witness, "automatic_retry": False},
                        error={
                            "code": "project_create_unconfirmed",
                            "message": "The single native call did not yield both the expected active path with a nonempty SSA and the exact project header within eight seconds.",
                        },
                    )
            except Exception as exc:
                job.finish("outcome_unknown", error={"code": "project_create_observation_failed", "message": str(exc)})

        timer.timeout.connect(self.a.callback(poll))
        timer.start()
        return job.accepted({"expected_path": str(candidate), "completion": "bounded_path_and_owned_header_readback", "automatic_retry": False})

    def open(self, ctx, args, _job=None):
        self._require_no_save_fence("project_open")
        path = file_path(args["path"], suffix=".ssa")
        if _job is None and (args.get("save_current") or args.get("save_current_as")):
            return self.preserve_then(ctx, args, self.open, "project_open")
        self.preserve(ctx, args)
        previous_path = self.a.read_project_path()
        if previous_path and Path(previous_path).resolve() == path:
            raise PreconditionError(
                "project_already_open",
                "Sampler does not reload an already open path. Opening it again cannot discard edits or verify persistence; open another document first.",
            )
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
        timer = self._create_timer()
        timer.setInterval(250)
        started = time.monotonic()

        def cleanup():
            timer.stop()
            delete_later = getattr(timer, "deleteLater", None)
            if callable(delete_later):
                delete_later()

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
                    job.succeed({
                        "path": str(path),
                        "opened": True,
                        "witness": witness,
                        "completion": "event_loop_active_path_and_project_header",
                        "automatic_retry": False,
                    })
                    if _job is not None:
                        import uuid
                        self.a.document_state.epoch = str(uuid.uuid4())
                        ctx.sync_document(fingerprint=False)
                elif time.monotonic() - started >= 15:
                    job.finish(
                        "outcome_unknown",
                        data={"expected_path": str(path), "observed_path": observed or None, "witness": witness},
                        error={"code": "project_open_unconfirmed", "message": "The single open request was not confirmed within fifteen seconds."},
                    )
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

        self.a.defer(start_open)
        return job.accepted({"path": str(path), "automatic_retry": False})

    def confirm_open(self, ctx, args):
        """Finish observing a timed-out open after its native dialog is resolved."""
        import uuid
        ctx.require_idle()
        job = ctx.jobs.get(args["job_id"])
        data = job.data or {}
        state = self.a.document_state
        if (
            job.kind != "project_open"
            or job.state != "outcome_unknown"
            or (job.error or {}).get("code") != "project_open_unconfirmed"
            or job.document != ctx.document_id
            or not state.replacement_uncertain
            or not data.get("expected_path")
        ):
            raise PreconditionError(
                "owned_open_confirmation_required",
                "Use this document's timed-out native open job after resolving its dialog. No open is replayed.",
            )
        expected = Path(data["expected_path"]).resolve()
        actual = self.a.read_project_path()
        witness = self.a.ui.project_witness(expected.stem)
        if (
            not actual
            or Path(actual).resolve() != expected
            or not state.expected_path
            or Path(state.expected_path).resolve() != expected
            or not witness["confirmed"]
        ):
            raise PreconditionError(
                "project_open_still_unconfirmed",
                "The expected project path and unobstructed native header are not yet confirmed.",
                {"witness": witness},
            )
        state.replacement_uncertain = False
        state.pending_previous_path = None
        self.a._asset_read_requires_reopen = False
        state.epoch = str(uuid.uuid4())
        ctx.sync_document(fingerprint=False)
        return {
            "confirmed": True,
            "path": str(expected),
            "open_job_id": job.id,
            "witness": witness,
            "native_open_replayed": False,
            "references_invalidated": True,
            "prior_job_state": job.state,
        }

    def save(self, ctx, args):
        self._require_no_save_fence("project_save")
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
        self._require_no_save_fence("project_save_as")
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

    verify_reopen_comparison = staticmethod(verify_reopen_comparison)

    def save_observed(self, ctx, args, job, complete, current=False):
        """Observe save completion with explicit SaveObservation evidence levels (SAM-A01 / S05)."""
        self._require_no_save_fence("project_save" if current else "project_save_as")
        path = self.save_destination(args)
        create_vs_replace = "replace" if path.exists() else "create"

        def stamp():
            value = path.stat() if path.is_file() else None
            return (value.st_size, value.st_mtime_ns) if value else None

        def stat_dict(value):
            return {"bytes": value[0], "mtime_ns": value[1]} if value is not None else None

        before = stamp()
        dirty_before = self._read_dirty(ctx)
        self.a.document_state.expected_path = str(path)
        document = ctx.document_id
        try:
            with phases.native_call("save_project" if current else "save_project_as"):
                returned = self.a.api.save_project() if current else self.a.api.save_project_as(str(path))
        except Exception as exc:
            self._save_fence = {
                "path": str(path),
                "document": document,
                "create_vs_replace": create_vs_replace,
                "reason": "save_call_raised",
                "since": time.time(),
            }
            obs = SaveObservation(
                requested_path=str(path),
                active_project_path=self.a.document_state.path,
                create_vs_replace=create_vs_replace,
                before_stat=stat_dict(before),
                after_stat=stat_dict(stamp()),
                file_changed=False,
                file_stable_observed=False,
                native_save_completed="unknown",
                dirty_before=dirty_before,
                dirty_after=self._read_dirty(ctx),
                durability="unknown",
                persistence_verified=False,
                production_persistence_verified=False,
                ssa_structure_checked=False,
                ssa_signature=None,
                completion="call_raised_outcome_unknown",
            )
            complete(
                {"path": str(path), "saved": "unknown", "observation": dataclasses.asdict(obs), "save_fence_active": True, "automatic_retry": False},
                {"code": "project_save_outcome_unknown", "message": str(exc)},
            )
            return

        timer = self._create_timer()
        timer.setInterval(250)
        started, previous, stable, noop_stable = time.monotonic(), None, 0, 0

        def cleanup():
            timer.stop()
            delete_later = getattr(timer, "deleteLater", None)
            if callable(delete_later):
                delete_later()

        job.add_cleanup(cleanup)

        def poll():
            nonlocal previous, stable, noop_stable
            if job.state in {"succeeded", "failed", "cancelled", "outcome_unknown"}:
                cleanup()
                return
            try:
                ctx.sync_document(fingerprint=False)
                if ctx.document_id != document:
                    cleanup()
                    self._save_fence = {
                        "path": str(path),
                        "document": document,
                        "create_vs_replace": create_vs_replace,
                        "reason": "document_changed_during_save",
                        "since": time.time(),
                    }
                    obs = SaveObservation(
                        requested_path=str(path),
                        active_project_path=self.a.document_state.path,
                        create_vs_replace=create_vs_replace,
                        before_stat=stat_dict(before),
                        after_stat=stat_dict(stamp()),
                        file_changed=stamp() != before,
                        file_stable_observed=False,
                        native_save_completed="unknown",
                        dirty_before=dirty_before,
                        dirty_after=self._read_dirty(ctx),
                        durability="unknown",
                        persistence_verified=False,
                        production_persistence_verified=False,
                        ssa_structure_checked=False,
                        ssa_signature=None,
                        completion="document_changed_outcome_unknown",
                    )
                    complete(
                        {"path": str(path), "saved": "unknown", "observation": dataclasses.asdict(obs), "save_fence_active": True, "automatic_retry": False},
                        {"code": "project_save_document_changed", "message": "Active project changed while observing save."},
                    )
                    return

                actual = self.a.document_state.path
                now = stamp()
                dirty_after = self._read_dirty(ctx)
                path_matches = bool(actual and Path(actual).resolve() == path)

                # Normal no-op save: existing file on a clean document (dirty_before is False & dirty_after is False)
                # must NOT be treated as failure solely because mtime/size did not change.
                if (
                    current
                    and path_matches
                    and before is not None
                    and now == before
                    and now[0] > 0
                    and dirty_before is False
                    and dirty_after is False
                ):
                    noop_stable += 1
                    if noop_stable >= 2:
                        cleanup()
                        ssa_sig = inspect_ssa_file(path)
                        obs = SaveObservation(
                            requested_path=str(path),
                            active_project_path=actual,
                            create_vs_replace=create_vs_replace,
                            before_stat=stat_dict(before),
                            after_stat=stat_dict(now),
                            file_changed=False,
                            file_stable_observed=True,
                            native_save_completed=True,
                            dirty_before=dirty_before,
                            dirty_after=dirty_after,
                            durability="unknown",
                            persistence_verified=False,
                            production_persistence_verified=False,
                            ssa_structure_checked=True,
                            ssa_signature=ssa_sig,
                            no_op_save_observed=True,
                            no_op_save_possible=True,
                            completion="clean_noop_save_observed",
                        )
                        phases.record("project.save.noop_confirmed", main_thread=True)
                        complete({
                            "path": str(path),
                            "bytes": now[0],
                            "saved": True,
                            "dirty": dirty_after,
                            "active_path_changed": False,
                            "detached_backup": False,
                            "file_stable_observed": obs.file_stable_observed,
                            "native_save_completed": obs.native_save_completed,
                            "durability": obs.durability,
                            "persistence_verified": False,
                            "production_persistence_verified": False,
                            "create_vs_replace": obs.create_vs_replace,
                            "ssa_structure_checked": obs.ssa_structure_checked,
                            "ssa_signature": ssa_sig,
                            "no_op_save_observed": True,
                            "observation": dataclasses.asdict(obs),
                            "completion": obs.completion,
                        }, None)
                        return

                valid = bool(path_matches and now and now[0] > 0 and now != before)
                stable = stable + 1 if valid and now == previous else 0
                previous = now
                if stable >= 2:
                    cleanup()
                    ssa_sig = inspect_ssa_file(path)
                    if not ssa_sig["valid"]:
                        self._save_fence = {
                            "path": str(path),
                            "document": document,
                            "create_vs_replace": create_vs_replace,
                            "reason": "ssa_signature_invalid",
                            "since": time.time(),
                        }
                        obs = SaveObservation(
                            requested_path=str(path),
                            active_project_path=actual,
                            create_vs_replace=create_vs_replace,
                            before_stat=stat_dict(before),
                            after_stat=stat_dict(now),
                            file_changed=True,
                            file_stable_observed=True,
                            native_save_completed="unknown",
                            dirty_before=dirty_before,
                            dirty_after=dirty_after,
                            durability="unknown",
                            persistence_verified=False,
                            production_persistence_verified=False,
                            ssa_structure_checked=True,
                            ssa_signature=ssa_sig,
                            completion="invalid_ssa_signature",
                        )
                        complete(
                            {"path": str(path), "saved": "unknown", "observation": dataclasses.asdict(obs), "save_fence_active": True, "automatic_retry": False},
                            {"code": "project_save_invalid_ssa", "message": "Saved file failed non-empty archive/signature inspection."},
                        )
                        return

                    # Official dirty-cleared observation upgrades native_save_completed;
                    # otherwise stat stability alone leaves native_save_completed='unknown'.
                    dirty_cleared = dirty_before is True and dirty_after is False
                    native_done = True if dirty_cleared else "unknown"
                    obs = SaveObservation(
                        requested_path=str(path),
                        active_project_path=actual,
                        create_vs_replace=create_vs_replace,
                        before_stat=stat_dict(before),
                        after_stat=stat_dict(now),
                        file_changed=True,
                        file_stable_observed=True,
                        native_save_completed=native_done,
                        dirty_before=dirty_before,
                        dirty_after=dirty_after,
                        durability="unknown",
                        persistence_verified=False,
                        production_persistence_verified=False,
                        ssa_structure_checked=True,
                        ssa_signature=ssa_sig,
                        completion=(
                            "active_path_changed_file_stable_and_dirty_cleared"
                            if dirty_cleared
                            else "active_path_and_changed_file_stable_across_gui_ticks"
                        ),
                    )
                    phases.record("project.save.confirmed", main_thread=True)
                    complete({
                        "path": str(path),
                        "bytes": now[0],
                        "saved": True,
                        "dirty": dirty_after,
                        "active_path_changed": not current,
                        "detached_backup": False,
                        "file_stable_observed": obs.file_stable_observed,
                        "native_save_completed": obs.native_save_completed,
                        "durability": obs.durability,
                        "persistence_verified": False,
                        "production_persistence_verified": False,
                        "create_vs_replace": obs.create_vs_replace,
                        "ssa_structure_checked": obs.ssa_structure_checked,
                        "ssa_signature": ssa_sig,
                        "observation": dataclasses.asdict(obs),
                        "completion": obs.completion,
                    }, None)
                elif time.monotonic() - started >= self.save_timeout_seconds:
                    cleanup()
                    self._save_fence = {
                        "path": str(path),
                        "document": document,
                        "create_vs_replace": create_vs_replace,
                        "reason": "save_timeout",
                        "since": time.time(),
                    }
                    no_op_possible = bool(current and before is not None and now == before)
                    obs = SaveObservation(
                        requested_path=str(path),
                        active_project_path=actual or None,
                        create_vs_replace=create_vs_replace,
                        before_stat=stat_dict(before),
                        after_stat=stat_dict(now),
                        file_changed=bool(now is not None and now != before),
                        file_stable_observed=False,
                        native_save_completed="unknown",
                        dirty_before=dirty_before,
                        dirty_after=dirty_after,
                        durability="unknown",
                        persistence_verified=False,
                        production_persistence_verified=False,
                        ssa_structure_checked=False,
                        ssa_signature=None,
                        no_op_save_observed=False,
                        no_op_save_possible=no_op_possible,
                        completion="timeout_outcome_unknown",
                    )
                    complete(
                        {
                            "path": str(path),
                            "observed_path": actual or None,
                            "saved": "unknown",
                            "native_return_type": type(returned).__name__,
                            "file_stable_observed": False,
                            "native_save_completed": "unknown",
                            "durability": "unknown",
                            "persistence_verified": False,
                            "production_persistence_verified": False,
                            "create_vs_replace": create_vs_replace,
                            "ssa_structure_checked": False,
                            "no_op_save_possible": no_op_possible,
                            "save_fence_active": True,
                            "observation": dataclasses.asdict(obs),
                            "automatic_retry": False,
                        },
                        {
                            "code": "project_save_unconfirmed",
                            "message": "The queued save was not confirmed within the observation deadline; "
                            "timeout does not prove non-save. Outcome is unknown and conflicting project mutations are fenced.",
                        },
                    )
            except Exception as exc:
                cleanup()
                self._save_fence = {
                    "path": str(path),
                    "document": document,
                    "create_vs_replace": create_vs_replace,
                    "reason": "save_readback_failed",
                    "since": time.time(),
                }
                complete(
                    {"path": str(path), "saved": "unknown", "save_fence_active": True, "automatic_retry": False},
                    {"code": "project_save_readback_failed", "message": str(exc)},
                )

        timer.timeout.connect(self.a.callback(poll))
        timer.start()
