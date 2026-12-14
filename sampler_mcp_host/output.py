"""Native asynchronous exports with finite deadlines, native operation fence, and staged publication."""
import dataclasses
from pathlib import Path
import shutil
import tempfile
import time
import uuid

from substance_mcp_common.artifacts import (
    prepare_artifact_set,
    publish_artifact_set,
    verify_staged_set,
)
from substance_mcp_common.errors import HostError, PreconditionError
from substance_mcp_common.output_spec import (
    compare_output_set,
    inspect_image_header,
    normalize_output_spec,
    observe_artifact,
)
from .native import dimensions, enum, members, output_directory
from . import phases

TERMINAL = {"succeeded", "failed", "cancelled", "outcome_unknown"}
FILE_EXPORT_FORMATS = {"sbsar", "sbs", "exr", "png", "jpg", "tga", "tif"}
ARCHIVE_EXPORT_FORMATS = {"sbsar", "sbs"}
IMAGE_EXPORT_FORMATS = {"exr", "png", "jpg", "tga", "tif"}

DEFAULT_EXPORT_TIMEOUT_SECONDS = 1800.0
DEFAULT_COMPUTE_TIMEOUT_SECONDS = 600.0
DEFAULT_CANCEL_GRACE_SECONDS = 15.0

UNKNOWN_ERRORS = {
    "export_start_outcome_unknown",
    "export_cancel_outcome_unknown",
    "export_cancel_grace_expired",
    "export_timeout_outcome_unknown",
    "export_document_outcome_unknown",
    "export_manifest_unverified",
}


def files_at(root, extension):
    if not root.is_dir():
        return {}
    return {
        str(path.resolve()): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.glob("*." + extension)
        if path.is_file()
    }


def _usage_id(usage):
    return usage if isinstance(usage, str) else getattr(usage, "id", str(usage))


def _preset_disabled_channels(preset, requested_channels=()):
    disabled = set()
    if preset is None:
        return disabled
    raw_disabled = getattr(preset, "disabled_channels", None)
    if raw_disabled is not None:
        disabled.update(_usage_id(u) for u in raw_disabled)
    channel_states = getattr(preset, "channel_states", None)
    if isinstance(channel_states, dict):
        disabled.update(_usage_id(k) for k, enabled in channel_states.items() if not enabled)
    enabled = getattr(preset, "enabled_channels", None)
    if enabled is not None:
        enabled_set = {_usage_id(u) for u in enabled}
        for ch in requested_channels:
            if ch not in enabled_set:
                disabled.add(ch)
    return disabled


def _record_output_usages(record):
    if record is None or getattr(record, "native", None) is None:
        return []
    getter = getattr(record.native, "get_layers", None)
    if getter is None:
        return []
    try:
        layers = list(getter())
    except Exception:
        return []
    if not layers:
        return []
    top = max(layers, key=lambda layer: getattr(layer, "position", 0))
    raw = getattr(top, "output_usages", None) or []
    seen, ordered = set(), []
    for item in raw:
        uid = _usage_id(item)
        if uid and uid not in seen:
            seen.add(uid)
            ordered.append(uid)
    return ordered


def _record_disabled_channels(record):
    if record is None or getattr(record, "native", None) is None:
        return set()
    raw = getattr(record.native, "disabled_channels", None)
    if raw is None:
        return set()
    return {_usage_id(u) for u in raw}


def _stop_timer(timer):
    if timer is None:
        return
    try:
        timer.stop()
    finally:
        delete_later = getattr(timer, "deleteLater", None)
        if callable(delete_later):
            delete_later()


class ExportService:
    def __init__(self, adapter, *, timer_factory=None):
        self.a = adapter
        self.operations = {}
        self.fenced_operations = {}
        self.late_reconciliations = []
        self._generation = 0
        self._timer_factory = timer_factory
        self.default_export_timeout = DEFAULT_EXPORT_TIMEOUT_SECONDS
        self.default_compute_timeout = DEFAULT_COMPUTE_TIMEOUT_SECONDS
        self.default_cancel_grace = DEFAULT_CANCEL_GRACE_SECONDS
        # Verified native Asset.export_material terminal callback guarantees
        # graph computation completion for supported file-readback formats.
        self.final_export_guarantees_compute = True

    def _create_timer(self):
        if self._timer_factory is not None:
            return self._timer_factory()
        from PySide6.QtCore import QTimer
        return QTimer(self.a.dispatcher)

    def has_active_fence(self):
        return bool(self.fenced_operations)

    def fence_status(self):
        items = []
        for op_id, op in self.fenced_operations.items():
            items.append({
                "operation_id": op_id,
                "generation": op["generation"],
                "job_id": op["job"].id,
                "document": op["document"],
                "reason": op.get("fence_reason"),
                "cancel_reason": op.get("cancel_reason"),
                "fenced_at": op.get("fenced_at"),
                "native_controller_retained": op.get("controller") is not None,
            })
        return {
            "active": bool(items),
            "count": len(items),
            "operations": items,
            "blocks_mutations": bool(items),
            "read_only_diagnostics_allowed": True,
        }

    def _activate_fence(self, operation, reason):
        op_id = operation["operation_id"]
        if op_id not in self.fenced_operations:
            operation["fenced"] = True
            operation["fence_reason"] = reason
            operation["fenced_at"] = time.time()
            self.fenced_operations[op_id] = operation

    def reconcile_fence(self, operation_id, *, verified_host_recovery=False, reason=None):
        """Release a fenced native operation ONLY after verified host recovery.

        Never called automatically on timeout or client job completion.
        """
        if not verified_host_recovery:
            raise PreconditionError(
                "fence_recovery_unverified",
                "A fenced native operation cannot be released without a real native terminal callback or verified host recovery.",
                {"operation_id": operation_id, "fence": self.fence_status()},
            )
        operation = self.fenced_operations.get(operation_id)
        if operation is None:
            raise PreconditionError(
                "unknown_fenced_operation",
                "No active native operation fence matches this operation_id.",
                {"operation_id": operation_id},
            )
        operation["terminal"] = True
        operation["reconciled_by_recovery"] = True
        operation["recovery_reason"] = reason or "verified_host_recovery"
        key = operation["job"].id
        self.release(key, operation, force_cleanup=True)
        return {
            "released": True,
            "operation_id": operation_id,
            "generation": operation["generation"],
            "reason": operation["recovery_reason"],
            "remaining_fences": len(self.fenced_operations),
        }

    def export_guarantees_compute(self, options):
        if not self.final_export_guarantees_compute:
            return False
        if not isinstance(options, dict):
            return False
        fmt = options.get("format", "sbsar")
        if fmt not in FILE_EXPORT_FORMATS:
            return False
        if options.get("isolate_stage") is False:
            return False
        return True

    def capabilities(self):
        installed = set(members(self.a.api.MaterialExportFormat))
        return {
            "native_formats": sorted(installed),
            "file_readback_formats": sorted(installed & FILE_EXPORT_FORMATS),
            "formats_without_file_adapter": sorted(installed - FILE_EXPORT_FORMATS),
            "format_names_are_live_export_evidence": False,
            "isolated_staging_default": True,
            "atomic_no_clobber_publish": True,
            "default_export_timeout_seconds": self.default_export_timeout,
            "default_compute_timeout_seconds": self.default_compute_timeout,
            "default_cancel_grace_seconds": self.default_cancel_grace,
            "native_operation_fence": self.fence_status(),
            "final_export_guarantees_compute": self.final_export_guarantees_compute,
            "permanent_callback_loss_policy": "retain_fence_block_mutations_and_retries_until_verified_recovery",
        }

    def build_expected_spec(self, record, options, *, name, fmt, subfolder, resolution=None, preset=None,
                            _internal_barrier=False):
        """Construct the pre-launch MaterialOutputSpec manifest before native export."""
        prefix = f"{name}/" if subfolder else ""
        width, height = resolution if resolution is not None else (None, None)
        requested_channels = list(options.get("channels", []))

        if _internal_barrier:
            return None, "internal_compute_barrier", True, []

        # 1. Explicit caller-supplied MaterialOutputSpec
        if "output_spec" in options and options["output_spec"] is not None:
            spec = normalize_output_spec(options["output_spec"])
            req_usages = [e.usage for e in spec.required_entries if e.usage]
            disabled = _preset_disabled_channels(preset, req_usages) | _record_disabled_channels(record)
            blocked = sorted({u for u in req_usages if u in disabled})
            if blocked:
                raise PreconditionError(
                    "export_disabled_channel_requested",
                    "Requested required channel(s) are disabled by the selected preset or asset: " + ", ".join(blocked),
                    {"disabled_channels": blocked},
                )
            return spec, "explicit_output_spec", True, []

        # 2. Single-archive formats (sbsar / sbs)
        if fmt in ARCHIVE_EXPORT_FORMATS:
            rel = f"{prefix}{name}.{fmt}"
            spec = normalize_output_spec({
                "product": "sampler",
                "entries": [{
                    "key": fmt,
                    "relative_path": rel,
                    "file_format": fmt,
                    "required": True,
                }],
            })
            return spec, "archive_single_file", True, []

        # 3. Image-map formats (png, jpg, tga, tif, exr)
        if preset is not None:
            preset_expected = getattr(preset, "expected_files", None)
            if callable(preset_expected):
                preset_expected = preset_expected(name=name, fmt=fmt, subfolder=subfolder,
                                                  channels=requested_channels, resolution=resolution)
            if isinstance(preset_expected, list) and preset_expected:
                entries = []
                for idx, item in enumerate(preset_expected):
                    if isinstance(item, str):
                        rel = f"{prefix}{item}" if subfolder and not item.replace("\\", "/").startswith(prefix) else item
                        entries.append({
                            "key": f"preset_{idx}",
                            "relative_path": rel,
                            "file_format": fmt,
                            "width": width,
                            "height": height,
                            "required": True,
                        })
                    elif isinstance(item, dict):
                        entries.append(item)
                spec = normalize_output_spec({"product": "sampler", "entries": entries})
                req_usages = [e.usage for e in spec.required_entries if e.usage]
                disabled = _preset_disabled_channels(preset, req_usages) | _record_disabled_channels(record)
                blocked = sorted({u for u in req_usages if u in disabled})
                if blocked:
                    raise PreconditionError(
                        "export_disabled_channel_requested",
                        "Requested required channel(s) are disabled by the selected preset: " + ", ".join(blocked),
                        {"disabled_channels": blocked},
                    )
                return spec, "preset_declared_manifest", True, []

            disabled = _preset_disabled_channels(preset, requested_channels) | _record_disabled_channels(record)
            blocked = sorted({ch for ch in requested_channels if ch in disabled})
            if blocked:
                raise PreconditionError(
                    "export_disabled_channel_requested",
                    "Requested channel(s) are disabled by the selected preset: " + ", ".join(blocked),
                    {"disabled_channels": blocked},
                )
            # Opaque preset without declared naming/manifest rules: cannot resolve exact expected filenames.
            return None, "unverified_preset_isolated_stage", False, ["preset_naming_rule_unresolved"]

        # No custom preset: derive from explicit channels or asset's native output_usages.
        disabled = _record_disabled_channels(record)
        if requested_channels:
            blocked = sorted({ch for ch in requested_channels if ch in disabled})
            if blocked:
                raise PreconditionError(
                    "export_disabled_channel_requested",
                    "Requested channel(s) are disabled on this asset: " + ", ".join(blocked),
                    {"disabled_channels": blocked},
                )
            entries = [
                {
                    "key": ch,
                    "relative_path": f"{prefix}{name}_{ch}.{fmt}",
                    "usage": ch,
                    "file_format": fmt,
                    "width": width,
                    "height": height,
                    "required": True,
                }
                for ch in requested_channels
            ]
            return normalize_output_spec({"product": "sampler", "entries": entries}), "requested_channels", True, []

        usages = [u for u in _record_output_usages(record) if u not in disabled]
        if usages:
            entries = [
                {
                    "key": u,
                    "relative_path": f"{prefix}{name}_{u}.{fmt}",
                    "usage": u,
                    "file_format": fmt,
                    "width": width,
                    "height": height,
                    "required": True,
                }
                for u in usages
            ]
            return normalize_output_spec({"product": "sampler", "entries": entries}), "asset_output_usages", True, []

        # Neither explicit output_spec, channels, nor resolvable asset output_usages exists.
        return None, "unresolved_image_manifest", False, ["channels_and_layer_usages_unresolved"]

    def prepare_options(self, options, default_name, *, record=None, _internal_barrier=False):
        """Validate the same options before either standalone or recipe writes."""
        root = output_directory(options["path"])
        name = options.get("name", default_name) or default_name
        if (
            not name
            or name in (".", "..")
            or "\x00" in name
            or any(ch in name for ch in '<>:"/\\|?*')
        ):
            raise PreconditionError("invalid_export_name", "Export name must be a plain local filename stem.")
        fmt = options.get("format", "sbsar")
        native_format = enum(self.a.api, "MaterialExportFormat", fmt)
        if fmt not in FILE_EXPORT_FORMATS:
            raise PreconditionError(
                "export_format_readback_unavailable",
                "This installed format has no file-output adapter. No export was started.",
                self.capabilities(),
            )
        native_type = enum(self.a.api, "MaterialType", options.get("material_type", "standard"))
        if options.get("physical_ratio") and "resolution" not in options:
            raise PreconditionError(
                "physical_ratio_requires_resolution",
                "Sampler only uses physical_ratio when both export dimensions are set.",
            )
        subfolder = bool(options.get("subfolder", False))
        overwrite = bool(options.get("overwrite", False))
        isolate_stage = bool(options.get("isolate_stage", True))
        kwargs = {
            "path": str(root),
            "name": name,
            "subfolder": subfolder,
            "format": native_format,
            "material_type": native_type,
            "channels": list(options.get("channels", [])),
            "physical_ratio": bool(options.get("physical_ratio", False)),
            "overwrite": overwrite,
        }
        resolution = None
        if "resolution" in options:
            resolution = dimensions(options["resolution"])
            kwargs["w_resolution"], kwargs["h_resolution"] = resolution
        preset_native = None
        if "preset" in options:
            preset_native = self.a.refs.resolve_resource(self.a.ctx, options["preset"], "export_presets")
            kwargs["preset"] = preset_native

        spec, manifest_source, manifest_resolved, unresolved_items = self.build_expected_spec(
            record,
            options,
            name=name,
            fmt=fmt,
            subfolder=subfolder,
            resolution=resolution,
            preset=preset_native,
            _internal_barrier=_internal_barrier,
        )

        # Force isolated staging for unverified presets or disallow non-isolated shared folders.
        if not _internal_barrier:
            if not manifest_resolved and not isolate_stage:
                raise PreconditionError(
                    "isolated_stage_required",
                    "Unresolved export manifests or unverified presets cannot write to a shared folder; isolated staging is required.",
                    {"manifest_source": manifest_source, "unresolved_items": unresolved_items},
                )
            if not isolate_stage:
                target_check = root / name if subfolder else root
                if target_check.exists() and any(target_check.iterdir()):
                    raise PreconditionError(
                        "dedicated_empty_output_dir_required",
                        "Non-isolated export mode requires an empty dedicated output directory.",
                        {"target": str(target_check)},
                    )

        default_timeout = self.default_compute_timeout if _internal_barrier else self.default_export_timeout
        timeout = options.get("timeout_seconds")
        if timeout is None:
            timeout = default_timeout
        cancel_grace = options.get("cancel_grace_seconds")
        if cancel_grace is None:
            cancel_grace = self.default_cancel_grace
        if timeout <= 0 or cancel_grace <= 0:
            raise PreconditionError("invalid_timeout", "timeout_seconds and cancel_grace_seconds must be positive finite numbers.")

        target = root / name if subfolder else root
        return {
            "kwargs": kwargs,
            "root": root,
            "target": target,
            "name": name,
            "subfolder": subfolder,
            "overwrite": overwrite,
            "format": fmt,
            "resolution": resolution,
            "timeout": float(timeout),
            "cancel_grace": float(cancel_grace),
            "isolate_stage": isolate_stage,
            "spec": spec,
            "manifest_source": manifest_source,
            "manifest_resolved": manifest_resolved,
            "unresolved_items": unresolved_items,
            "internal_barrier": _internal_barrier,
        }

    def prepare(self, record, options, *, job_id=None, _internal_barrier=False):
        if self.has_active_fence():
            raise PreconditionError(
                "native_operation_fence_active",
                "A prior native export/compute controller has not yet reported terminal completion. "
                "Mutations and automatic retries are blocked until late callback arrival or verified host recovery.",
                self.fence_status(),
            )
        prepared = self.prepare_options(
            options,
            record.native.name,
            record=record,
            _internal_barrier=_internal_barrier,
        )
        if not _internal_barrier and not prepared["manifest_resolved"] and prepared["manifest_source"] == "unresolved_image_manifest":
            raise PreconditionError(
                "export_manifest_unresolved",
                "Cannot resolve expected image export filenames without explicit channels, output_spec, or resolvable layer output_usages.",
                {"unresolved_items": prepared["unresolved_items"]},
            )
        prepared["artifact_set"] = None
        prepared["unverified_stage_dir"] = None
        if not _internal_barrier and prepared["isolate_stage"]:
            if prepared["spec"] is not None:
                artifact_set = prepare_artifact_set(
                    prepared["root"],
                    prepared["spec"].entries,
                    overwrite=prepared["overwrite"],
                    job_id=job_id,
                    spec=prepared["spec"],
                )
                prepared["artifact_set"] = artifact_set
                prepared["native_kwargs"] = {
                    **prepared["kwargs"],
                    "path": str(artifact_set.stage_dir),
                    "overwrite": True,
                }
                prepared["native_root"] = artifact_set.stage_dir
            else:
                # Unverified preset forced into isolated stage; will NOT claim success or publish.
                stage_dir = Path(tempfile.mkdtemp(prefix=".substance-stage-unverified-", dir=prepared["root"]))
                prepared["unverified_stage_dir"] = stage_dir
                prepared["native_kwargs"] = {
                    **prepared["kwargs"],
                    "path": str(stage_dir),
                    "overwrite": True,
                }
                prepared["native_root"] = stage_dir
        else:
            prepared["native_kwargs"] = dict(prepared["kwargs"])
            prepared["native_root"] = prepared["root"]
        return prepared

    def _cleanup_prepared_stage(self, prepared):
        if not prepared:
            return
        artifact_set = prepared.get("artifact_set")
        if artifact_set is not None and artifact_set.stage_dir.exists():
            shutil.rmtree(artifact_set.stage_dir, ignore_errors=True)
        unverified_dir = prepared.get("unverified_stage_dir")
        if unverified_dir is not None and Path(unverified_dir).exists():
            shutil.rmtree(unverified_dir, ignore_errors=True)

    def launch(self, ctx, record, options, job, complete, prepared=None, temporary=None,
               cancel_callback=None, _internal_barrier=False):
        if self.has_active_fence():
            raise PreconditionError(
                "native_operation_fence_active",
                "A prior native export/compute operation is still fenced pending terminal callback or verified host recovery.",
                self.fence_status(),
            )
        prepared = prepared or self.prepare(record, options, job_id=job.id, _internal_barrier=_internal_barrier)
        key = job.id
        if key in self.operations:
            self._cleanup_prepared_stage(prepared)
            raise HostError("export_already_active", "This job already owns a native export controller.")

        self._generation += 1
        generation = self._generation
        operation_id = str(uuid.uuid4())
        operation = {
            "operation_id": operation_id,
            "generation": generation,
            "job": job,
            "record": record,
            "prepared": prepared,
            "complete": complete,
            "document": ctx.document_id,
            "controller": None,
            "timer": None,
            "grace_timer": None,
            "terminal": False,
            "cancel_reason": None,
            "cancel_state": None,
            "temporary": temporary,
            "returned_path": None,
            "delivered": False,
            "fenced": False,
            "fence_reason": None,
            "fenced_at": None,
            "late_terminal_state": None,
        }
        service = self

        class Controller(self.a.api.ExportController):
            def on_finished(self):
                phases.record("export.callback.finished")
                service.a.defer(lambda: service.finish(key, "finished", operation, operation_id, generation))

            def on_failed(self):
                phases.record("export.callback.failed")
                service.a.defer(lambda: service.finish(key, "failed", operation, operation_id, generation))

            def on_canceled(self):
                phases.record("export.callback.canceled")
                service.a.defer(lambda: service.finish(key, "canceled", operation, operation_id, generation))

        operation["controller"] = Controller()
        self.operations[key] = operation

        def arm_cancel_grace(reason):
            if operation["terminal"] or operation["delivered"] or operation["grace_timer"] is not None:
                return
            grace_seconds = prepared["cancel_grace"]

            def grace_expired():
                if operation["terminal"] or operation["delivered"]:
                    return
                self._activate_fence(operation, "cancel_grace_expired")
                self.deliver_unknown(
                    operation,
                    "export_cancel_grace_expired",
                    f"Native cancel ({reason}) received no terminal callback within {grace_seconds}s; "
                    "job terminated as outcome_unknown while native controller remains retained and fenced.",
                )

            grace_timer = self._create_timer()
            grace_timer.setSingleShot(True)
            grace_timer.timeout.connect(self.a.callback(grace_expired))
            operation["grace_timer"] = grace_timer
            grace_timer.start(max(1, int(grace_seconds * 1000)))

        def cancel(reason="requested"):
            if operation["terminal"]:
                return False
            if operation["cancel_reason"] is not None:
                arm_cancel_grace(operation["cancel_reason"])
                return True  # One native cancel request; never replay it.
            operation["cancel_reason"] = reason
            operation["cancel_state"] = "cancel_requested"
            arm_cancel_grace(reason)
            try:
                operation["controller"].cancel()
            except Exception as exc:
                operation["cancel_error"] = str(exc)
                self._activate_fence(operation, "cancel_raised")
                raise
            return True

        operation["cancel"] = cancel
        operation["arm_cancel_grace"] = arm_cancel_grace
        job.set_cancel(cancel_callback or cancel)

        def job_cleanup():
            if not operation["terminal"]:
                self._activate_fence(operation, "job_ended_before_native_terminal")
                try:
                    cancel("job_ended")
                except Exception as exc:
                    operation["cancel_error"] = str(exc)

        job.add_cleanup(job_cleanup)

        timeout = prepared["timeout"]
        if timeout is not None:
            def timed_out():
                if operation["terminal"] or operation["delivered"]:
                    return
                try:
                    cancel("timeout")
                except Exception as exc:
                    self._activate_fence(operation, "timeout_cancel_raised")
                    self.deliver_unknown(operation, "export_cancel_outcome_unknown", str(exc))

            timer = self._create_timer()
            timer.setSingleShot(True)
            timer.timeout.connect(self.a.callback(timed_out))
            operation["timer"] = timer
            timer.start(max(1, int(timeout * 1000)))

        try:
            with phases.native_call("export_material"):
                result = record.native.export_material(controller=operation["controller"], **prepared["native_kwargs"])
            operation["returned_path"] = result
            if not result:
                self.start_failed(key, "Sampler returned an empty export path.")
        except Exception as exc:
            self.start_failed(key, str(exc))
        return operation

    def start_failed(self, key, message):
        operation = self.operations.get(key)
        if operation is None:
            return
        operation["start_error"] = message
        self.a.last_error = message
        self._activate_fence(operation, "start_failed")
        try:
            operation["cancel"]("start_failed")
        except Exception as exc:
            operation["cancel_error"] = str(exc)
            self.a.last_error = message + "; cancellation: " + str(exc)

        def deliver():
            self.deliver_unknown(operation, "export_start_outcome_unknown", message)

        self.a.defer(deliver)

    def deliver_unknown(self, operation, code, message):
        """Transition client job to terminal outcome_unknown at most ONCE, preserving native fence."""
        if operation["delivered"] or operation["job"].state in TERMINAL:
            return
        if not operation["terminal"]:
            self._activate_fence(operation, code)
        _stop_timer(operation.get("timer"))
        operation["timer"] = None
        _stop_timer(operation.get("grace_timer"))
        operation["grace_timer"] = None
        operation["delivered"] = True
        operation["complete"](
            None,
            {
                "code": code,
                "message": message,
                "operation_id": operation["operation_id"],
                "generation": operation["generation"],
                "fence_active": not operation["terminal"],
                "native_controller_retained": not operation["terminal"],
                "automatic_retry": False,
            },
        )

    def release(self, key, operation, *, force_cleanup=True):
        if self.operations.get(key) is operation:
            self.operations.pop(key, None)
        self.fenced_operations.pop(operation["operation_id"], None)
        operation["fenced"] = False
        _stop_timer(operation.get("timer"))
        operation["timer"] = None
        _stop_timer(operation.get("grace_timer"))
        operation["grace_timer"] = None
        temporary = operation.get("temporary")
        try:
            if force_cleanup:
                self._cleanup_prepared_stage(operation.get("prepared"))
                if temporary is not None:
                    temporary.cleanup()
        finally:
            if self.a._closed and not self.operations and not self.fenced_operations:
                self.a.retained_after_stop.discard(self.a)
                self.a.release_native_references()

    def _verify_and_publish(self, operation):
        prepared = operation["prepared"]
        native_root = prepared["native_root"].resolve()
        returned = operation.get("returned_path")
        if returned:
            actual = Path(returned).resolve()
            if not actual.is_relative_to(native_root) and not actual.is_relative_to(prepared["root"]):
                raise HostError(
                    "export_path_mismatch",
                    "Native export returned a path outside the requested staging/output directory.",
                    {"returned_path": str(actual), "native_root": str(native_root)},
                )

        # Internal temporary PNG compute barrier: verify >= 1 valid PNG in its private temp dir.
        if prepared["internal_barrier"]:
            candidates = sorted(
                p for p in prepared["root"].rglob("*")
                if p.is_file() and p.suffix.lower() == ".png"
            )
            valid_pngs = []
            for path in candidates:
                info = inspect_image_header(path)
                if info["header_verified"] and info["file_format"] == "png":
                    valid_pngs.append({"path": str(path), "bytes": path.stat().st_size, "width": info["width"], "height": info["height"]})
            if not valid_pngs:
                raise HostError(
                    "compute_barrier_output_missing",
                    "Compute barrier reported finished, but no valid non-empty PNG was observed in its isolated temporary folder.",
                )
            return {
                "path": str(prepared["root"]),
                "format": "png",
                "files": valid_pngs,
                "completion": "native_on_finished",
                "operation_id": operation["operation_id"],
                "generation": operation["generation"],
                "file_existence_and_signature": True,
                "asset_handoff_verified": False,
                "asset": self.a.assets.describe(self.a.ctx, operation["record"]),
            }

        # Unresolved manifest (e.g. opaque preset): refuse to claim success or publish!
        if not prepared["manifest_resolved"]:
            stage_dir = prepared.get("unverified_stage_dir")
            staged_files = []
            if stage_dir is not None and Path(stage_dir).is_dir():
                for p in sorted(Path(stage_dir).rglob("*")):
                    if p.is_file():
                        hdr = inspect_image_header(p)
                        staged_files.append({
                            "relative_path": p.relative_to(stage_dir).as_posix(),
                            "bytes": p.stat().st_size,
                            "header_verified": hdr["header_verified"],
                            "file_format": hdr["file_format"],
                        })
            raise HostError(
                "export_manifest_unverified",
                "Export finished in isolated staging, but expected manifest/naming rules could not be resolved; "
                "refusing to claim success or publish unverified files.",
                {
                    "manifest_source": prepared["manifest_source"],
                    "unresolved_items": prepared["unresolved_items"],
                    "staged_files": staged_files,
                    "published": False,
                    "file_existence_and_signature": False,
                    "asset_handoff_verified": False,
                },
            )

        artifact_set = prepared["artifact_set"]
        spec = prepared["spec"]
        if artifact_set is not None:
            comparison = verify_staged_set(artifact_set, spec=spec)
        else:
            # Non-isolated dedicated empty folder mode: observe only files inside prepared["root"].
            observed = [
                observe_artifact(p, root=prepared["root"])
                for p in sorted(prepared["root"].rglob("*"))
                if p.is_file()
            ]
            comparison = compare_output_set(spec, observed)

        if not comparison.matched:
            raise HostError(
                "export_output_verification_failed",
                "Exported artifacts did not match the declared output manifest or format/dimension requirements.",
                {
                    "expected_count": comparison.expected_count,
                    "observed_count": comparison.observed_count,
                    "missing_required": list(comparison.missing_required),
                    "missing_optional": list(comparison.missing_optional),
                    "unexpected": list(comparison.unexpected),
                    "collisions": list(comparison.collisions),
                    "spec_mismatches": list(comparison.spec_mismatches),
                    "warnings": list(comparison.warnings),
                    "published": False,
                    "file_existence_and_signature": False,
                    "asset_handoff_verified": False,
                },
            )

        required_entries = spec.required_entries
        art_by_path = {a.relative_path.casefold(): a for a in comparison.artifacts}
        resolution_verified = all(
            (e.width is not None and e.height is not None
             and art_by_path[e.relative_path.casefold()].width == e.width
             and art_by_path[e.relative_path.casefold()].height == e.height)
            for e in required_entries
        ) if required_entries else False
        channels_verified = all(
            (e.channels is not None and art_by_path[e.relative_path.casefold()].channels == e.channels)
            for e in required_entries
        ) if required_entries and any(e.channels is not None for e in required_entries) else (
            bool(required_entries) and not comparison.missing_required and not comparison.unexpected
            and all(e.usage is not None for e in required_entries)
        )
        colorspace_verified = bool(required_entries) and all(
            art_by_path[e.relative_path.casefold()].color_space_observed is not None
            for e in required_entries
        )
        pixel_payload_verified = bool(comparison.artifacts) and all(
            a.pixel_payload_verified for a in comparison.artifacts
        )

        receipt = None
        if artifact_set is not None:
            receipt = publish_artifact_set(artifact_set, write_completion_manifest=False, rollback_on_failure=True)
            if receipt.status != "published":
                raise HostError(
                    "export_publish_failed",
                    "Staged outputs passed manifest verification but atomic publication failed.",
                    dataclasses.asdict(receipt),
                )
            written = [
                {
                    "path": item["destination"],
                    "relative_path": item["relative_path"],
                    "key": item["key"],
                    "bytes": item["bytes"],
                    "sha256": item["sha256"],
                }
                for item in receipt.published
            ]
        else:
            written = [
                {
                    "path": art.path,
                    "relative_path": art.relative_path,
                    "bytes": art.bytes,
                    "sha256": art.sha256,
                }
                for art in comparison.artifacts
            ]

        return {
            "path": str(prepared["target"]),
            "format": prepared["format"],
            "files": written,
            "completion": "native_on_finished_staged_verified_and_published" if artifact_set is not None else "native_on_finished_verified",
            "operation_id": operation["operation_id"],
            "generation": operation["generation"],
            "manifest_source": prepared["manifest_source"],
            "file_existence_and_signature": True,
            "resolution_channel_colorspace_verified": {
                "resolution_verified": resolution_verified,
                "channels_verified": channels_verified,
                "colorspace_verified": colorspace_verified,
                "pixel_payload_verified": pixel_payload_verified,
            },
            "asset_handoff_verified": False,
            "comparison": {
                "matched": comparison.matched,
                "expected_count": comparison.expected_count,
                "observed_count": comparison.observed_count,
                "missing_required": list(comparison.missing_required),
                "missing_optional": list(comparison.missing_optional),
                "unexpected": list(comparison.unexpected),
                "collisions": list(comparison.collisions),
                "spec_mismatches": list(comparison.spec_mismatches),
                "warnings": list(comparison.warnings),
            },
            "publish_receipt": dataclasses.asdict(receipt) if receipt is not None else None,
            "asset": self.a.assets.describe(self.a.ctx, operation["record"]),
        }

    def finish(self, key, state, expected, operation_id=None, generation=None):
        try:
            from PySide6.QtCore import QCoreApplication, QThread
            app = QCoreApplication.instance()
            main_thread = app is not None and QThread.currentThread() == app.thread()
        except Exception:
            main_thread = True
        phases.record("export.finish.main", main_thread=main_thread)

        # Verify exact (operation_id, generation) identity and ignore duplicate/stale callbacks.
        if operation_id is not None and operation_id != expected["operation_id"]:
            return
        if generation is not None and generation != expected["generation"]:
            return
        if expected["terminal"]:
            return

        active_op = self.operations.get(key)
        fenced_op = self.fenced_operations.get(expected["operation_id"])
        if active_op is not expected and fenced_op is not expected:
            return

        expected["terminal"] = True
        expected["late_terminal_state"] = state
        job = expected["job"]

        # Late terminal callback after grace expiry / document change / start_failed:
        # Reconcile and release controller + stage + fence cleanly WITHOUT publishing or re-delivering!
        if expected["delivered"] or job.state in TERMINAL:
            self.late_reconciliations.append({
                "operation_id": expected["operation_id"],
                "generation": expected["generation"],
                "job_id": job.id,
                "late_state": state,
                "job_state": job.state,
                "published": False,
                "reconciled_at": time.time(),
            })
            try:
                self.release(key, expected, force_cleanup=True)
            except Exception as exc:
                self.a.ctx.cleanup_errors.append(str(exc))
            return

        data, error = None, None
        try:
            _stop_timer(expected.get("timer"))
            expected["timer"] = None
            _stop_timer(expected.get("grace_timer"))
            expected["grace_timer"] = None
            try:
                self.a.ctx.sync_document(fingerprint=False)
            except Exception as exc:
                raise HostError(
                    "export_document_outcome_unknown",
                    "Native export reported " + state + ", but its document could not be confirmed: " + str(exc),
                ) from exc
            if job.state in TERMINAL or self.a.ctx.document_id != expected["document"]:
                # Document changed before terminal callback: never publish to old target.
                return
            reason = expected["cancel_reason"]
            if expected.get("start_error"):
                error = {"code": "export_start_outcome_unknown", "message": expected["start_error"]}
            elif reason == "timeout":
                error = {
                    "code": "export_timeout",
                    "message": "The export deadline elapsed; the native controller subsequently reported " + state + ".",
                }
            elif state == "canceled":
                error = {"code": "export_canceled", "message": "Native controller reported cancellation."}
            elif state != "finished":
                error = {
                    "code": "export_failed",
                    "message": expected.get("start_error", "Native export controller reported failure."),
                }
            else:
                data = self._verify_and_publish(expected)
        except Exception as exc:
            error = {
                "code": getattr(exc, "code", "export_readback_failed"),
                "message": str(exc),
                "data": getattr(exc, "data", None),
            }
        finally:
            try:
                self.release(key, expected, force_cleanup=True)
            except Exception as exc:
                self.a.ctx.cleanup_errors.append(str(exc))
                job.cleanup_errors.append({"code": type(exc).__name__, "message": str(exc)})
                if error is None:
                    data = None
                    error = {"code": "export_cleanup_failed", "message": str(exc)}
                else:
                    error = {**error, "cleanup_error": str(exc)}
        if job.state in TERMINAL or self.a.ctx.document_id != expected["document"]:
            return
        if not expected["delivered"]:
            expected["delivered"] = True
            expected["complete"](data, error)

    def export(self, ctx, args):
        record = self.a.assets.resolve(ctx, args["asset"])
        job = ctx.jobs.create("sampler_export")
        try:
            prepared = self.prepare(record, args["options"], job_id=job.id)
        except Exception:
            # Remove unused queued job so preflight failure does not leave an active job.
            ctx.jobs.items.pop(job.id, None)
            raise
        job.start()

        def done(data, error):
            if error and error["code"] == "export_canceled":
                job.finish("cancelled", data={"asset": self.a.assets.describe(ctx, record)}, error=error)
            elif error and error["code"] in UNKNOWN_ERRORS:
                job.finish("outcome_unknown", data=error.get("data"), error=error)
            elif error:
                job.fail(error["code"], error["message"], error.get("data"))
            else:
                job.succeed(data)

        self.launch(ctx, record, args["options"], job, done, prepared=prepared)
        return job.accepted({
            "asset": self.a.assets.describe(ctx, record),
            "completion": "controller_callbacks_with_isolated_stage_and_fence",
            "timeout_seconds": prepared["timeout"],
            "cancel_grace_seconds": prepared["cancel_grace"],
            "manifest_source": prepared["manifest_source"],
            "manifest_resolved": prepared["manifest_resolved"],
        })

    def barrier(self, ctx, record, job, complete, cancel_callback=None, *,
                timeout_seconds=None, cancel_grace_seconds=None):
        if self.has_active_fence():
            raise PreconditionError(
                "native_operation_fence_active",
                "A prior native export/compute controller is still fenced.",
                self.fence_status(),
            )
        temporary = tempfile.TemporaryDirectory(prefix="sampler-mcp-compute-")
        options = {
            "path": temporary.name,
            "name": "compute",
            "format": "png",
            "overwrite": True,
            "timeout_seconds": self.default_compute_timeout if timeout_seconds is None else timeout_seconds,
            "cancel_grace_seconds": self.default_cancel_grace if cancel_grace_seconds is None else cancel_grace_seconds,
        }

        def done(data, error):
            if data is not None:
                data = {
                    "asset": data["asset"],
                    "completion": "temporary_export_controller_barrier",
                    "temporary_outputs_removed": True,
                    "operation_id": data.get("operation_id"),
                    "generation": data.get("generation"),
                }
            complete(data, error)

        try:
            self.launch(
                ctx,
                record,
                options,
                job,
                done,
                temporary=temporary,
                cancel_callback=cancel_callback,
                _internal_barrier=True,
            )
        except Exception:
            temporary.cleanup()
            raise

    def compute(self, ctx, args):
        record = self.a.assets.resolve(ctx, args["asset"])
        if self.has_active_fence():
            raise PreconditionError(
                "native_operation_fence_active",
                "A prior native export/compute controller is still fenced.",
                self.fence_status(),
            )
        timeout = args.get("timeout_seconds", self.default_compute_timeout)
        cancel_grace = args.get("cancel_grace_seconds", self.default_cancel_grace)
        job = ctx.jobs.create("sampler_compute")
        job.start()

        def done(data, error):
            if error and error["code"] == "export_canceled":
                job.finish("cancelled", error=error)
            elif error and error["code"] in UNKNOWN_ERRORS:
                job.finish("outcome_unknown", error=error)
            elif error:
                job.fail(error["code"], error["message"], error.get("data"))
            else:
                job.succeed(data)

        self.barrier(ctx, record, job, done, timeout_seconds=timeout, cancel_grace_seconds=cancel_grace)
        return job.accepted({
            "method": "temporary_export_controller_barrier",
            "timeout_seconds": timeout,
            "cancel_grace_seconds": cancel_grace,
        })

    def clear_cache(self, ctx, args):
        self.a.api.clear_render_cache()
        return {"cache_clear_requested": True}

    def close(self):
        for operation in list(self.operations.values()):
            if not operation["terminal"]:
                try:
                    operation["cancel"]("bridge_stopped")
                except Exception as exc:
                    self.a.last_error = "Native cancellation during bridge stop failed: " + str(exc)
