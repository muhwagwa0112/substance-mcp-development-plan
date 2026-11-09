"""Native asynchronous exports, retained until a real terminal callback."""
from pathlib import Path
import tempfile
from PySide6.QtCore import QTimer
from substance_mcp_common.errors import HostError, PreconditionError
from .native import dimensions, enum, members, output_directory
from . import phases

TERMINAL = {"succeeded", "failed", "cancelled", "outcome_unknown"}
FILE_EXPORT_FORMATS = {"sbsar", "sbs", "exr", "png", "jpg", "tga", "tif"}
UNKNOWN_ERRORS = {"export_start_outcome_unknown", "export_cancel_outcome_unknown",
                  "export_document_outcome_unknown"}


def files_at(root, extension):
    if not root.is_dir():
        return {}
    return {str(path.resolve()): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in root.glob("*." + extension) if path.is_file()}


class ExportService:
    def __init__(self, adapter):
        self.a = adapter
        self.operations = {}

    def capabilities(self):
        installed = set(members(self.a.api.MaterialExportFormat))
        return {"native_formats": sorted(installed),
                "file_readback_formats": sorted(installed & FILE_EXPORT_FORMATS),
                "formats_without_file_adapter": sorted(installed - FILE_EXPORT_FORMATS),
                "format_names_are_live_export_evidence": False}

    def prepare_options(self, options, default_name):
        """Validate the same options before either standalone or recipe writes."""
        root = output_directory(options["path"])
        name = options.get("name", default_name) or default_name
        if (not name or name in (".", "..") or "\x00" in name
                or any(ch in name for ch in '<>:"/\\|?*')):
            raise PreconditionError("invalid_export_name", "Export name must be a plain local filename stem.")
        fmt = options.get("format", "sbsar")
        native_format = enum(self.a.api, "MaterialExportFormat", fmt)
        if fmt not in FILE_EXPORT_FORMATS:
            raise PreconditionError("export_format_readback_unavailable",
                "This installed format has no file-output adapter. No export was started.", self.capabilities())
        native_type = enum(self.a.api, "MaterialType", options.get("material_type", "standard"))
        if options.get("physical_ratio") and "resolution" not in options:
            raise PreconditionError("physical_ratio_requires_resolution", "Sampler only uses physical_ratio when both export dimensions are set.")
        kwargs = {"path": str(root), "name": name, "subfolder": options.get("subfolder", False),
                  "format": native_format, "material_type": native_type, "channels": options.get("channels", []),
                  "physical_ratio": options.get("physical_ratio", False), "overwrite": options.get("overwrite", False)}
        if "resolution" in options:
            kwargs["w_resolution"], kwargs["h_resolution"] = dimensions(options["resolution"])
        if "preset" in options:
            kwargs["preset"] = self.a.refs.resolve_resource(self.a.ctx, options["preset"], "export_presets")
        target = root / name if kwargs["subfolder"] else root
        return {"kwargs": kwargs, "root": root, "target": target, "format": fmt,
                "timeout": options.get("timeout_seconds")}

    def prepare(self, record, options):
        prepared = self.prepare_options(options, record.native.name)
        # Capture only relevant output folders, not an unrelated recursive filesystem tree.
        prepared["before"] = files_at(prepared["target"], prepared["format"])
        return prepared

    def launch(self, ctx, record, options, job, complete, prepared=None, temporary=None, cancel_callback=None):
        prepared = prepared or self.prepare(record, options)
        operation = {"job": job, "record": record, "prepared": prepared, "complete": complete,
                     "document": ctx.document_id, "controller": None, "timer": None,
                     "terminal": False, "cancel_reason": None, "temporary": temporary,
                     "returned_path": None, "delivered": False}
        key = job.id
        if key in self.operations:
            raise HostError("export_already_active", "This job already owns a native export controller.")
        service = self

        class Controller(self.a.api.ExportController):
            def on_finished(self):
                phases.record("export.callback.finished")
                service.a.defer(lambda: service.finish(key, "finished", operation))

            def on_failed(self):
                phases.record("export.callback.failed")
                service.a.defer(lambda: service.finish(key, "failed", operation))

            def on_canceled(self):
                phases.record("export.callback.canceled")
                service.a.defer(lambda: service.finish(key, "canceled", operation))

        operation["controller"] = Controller()
        self.operations[key] = operation

        def cancel(reason="requested"):
            if operation["terminal"]:
                return False
            if operation["cancel_reason"] is not None:
                return True  # One native cancel request; never replay it from cleanup.
            operation["cancel_reason"] = reason
            operation["controller"].cancel()
            return True

        operation["cancel"] = cancel
        # A recipe's callback records its stop-scheduling flag as well as
        # cancelling this controller. Install it before native export can pump Qt.
        job.set_cancel(cancel_callback or cancel)

        def job_cleanup():
            if not operation["terminal"]:
                cancel("job_ended")

        job.add_cleanup(job_cleanup)
        timeout = prepared["timeout"]
        if timeout is not None:
            def timed_out():
                try:
                    cancel("timeout")
                except Exception as exc:
                    self.deliver_unknown(operation, "export_cancel_outcome_unknown", str(exc))
            timer = QTimer(self.a.dispatcher)
            timer.setSingleShot(True)
            timer.timeout.connect(self.a.callback(timed_out))
            operation["timer"] = timer
            timer.start(max(1, int(timeout * 1000)))
        try:
            with phases.native_call("export_material"):
                result = record.native.export_material(controller=operation["controller"], **prepared["kwargs"])
            operation["returned_path"] = result
            if not result:
                self.start_failed(key, "Sampler returned an empty export path.")
        except Exception as exc:
            self.start_failed(key, str(exc))

    def start_failed(self, key, message):
        operation = self.operations[key]
        operation["start_error"] = message
        self.a.last_error = message
        try:
            operation["cancel"]("start_failed")
        except Exception as exc:
            operation["cancel_error"] = str(exc)
            self.a.last_error = message + "; cancellation: " + str(exc)
        # A Python call failure does not prove that no native work started.
        # Retain the controller until an actual terminal callback; stop the
        # recipe/batch without advancing it into another export.
        def deliver():
            self.deliver_unknown(operation, "export_start_outcome_unknown", message)
        self.a.defer(deliver)

    def deliver_unknown(self, operation, code, message):
        # The native controller stays retained until its real terminal callback.
        if operation["delivered"] or operation["job"].state in TERMINAL:
            return
        operation["delivered"] = True
        operation["complete"](None, {"code": code, "message": message})

    def release(self, key, operation):
        self.operations.pop(key, None)
        temporary = operation["temporary"]
        try:
            if temporary is not None:
                temporary.cleanup()
        finally:
            if self.a._closed and not self.operations:
                self.a.retained_after_stop.discard(self.a)
                self.a.release_native_references()

    def finish(self, key, state, expected):
        from PySide6.QtCore import QCoreApplication, QThread
        phases.record("export.finish.main", main_thread=QThread.currentThread() == QCoreApplication.instance().thread())
        operation = self.operations.get(key)
        # One recipe job reuses its ID for its barrier and successive exports.
        # A delayed duplicate callback from an old controller cannot finish the
        # next controller belonging to that same job.
        if operation is not expected or operation["terminal"]:
            return
        operation["terminal"] = True
        job = operation["job"]
        data, error = None, None
        prepared = operation["prepared"]
        try:
            timer = operation["timer"]
            if timer is not None:
                timer.stop()
                timer.deleteLater()
            try:
                self.a.ctx.sync_document(fingerprint=False)
            except Exception as exc:
                raise HostError("export_document_outcome_unknown",
                    "Native export reported " + state + ", but its document could not be confirmed: " + str(exc)) from exc
            if job.state in TERMINAL or self.a.ctx.document_id != operation["document"]:
                return
            reason = operation["cancel_reason"]
            if operation.get("start_error"):
                error = {"code": "export_start_outcome_unknown", "message": operation["start_error"]}
            elif reason == "timeout":
                error = {"code": "export_timeout", "message": "The export deadline elapsed; the native controller subsequently reported " + state + "."}
            elif state == "canceled":
                error = {"code": "export_canceled", "message": "Native controller reported cancellation."}
            elif state != "finished":
                error = {"code": "export_failed", "message": operation.get("start_error", "Native export controller reported failure.")}
            else:
                actual = Path(operation["returned_path"] or prepared["target"]).resolve()
                if not actual.is_relative_to(prepared["root"]):
                    raise HostError("export_path_mismatch", "Native export returned a path outside the requested directory.")
                after = files_at(prepared["target"], prepared["format"])
                # 6.0.4 returns the parent path even with subfolder=True.
                # Only the requested target was snapshotted. Scanning the
                # returned parent here falsely attributes unrelated files.
                written = [{"path": path, "bytes": info[0]} for path, info in after.items()
                           if info != prepared["before"].get(path) and info[0] > 0]
                if not written:
                    raise HostError("export_output_missing", "Controller finished, but no new or modified nonempty output file was observed.")
                data = {"path": str(actual), "format": prepared["format"], "files": written,
                        "completion": "native_on_finished", "asset": self.a.assets.describe(self.a.ctx, operation["record"])}
        except Exception as exc:
            error = {"code": getattr(exc, "code", "export_readback_failed"), "message": str(exc)}
        finally:
            try:
                self.release(key, operation)
            except Exception as exc:
                self.a.ctx.cleanup_errors.append(str(exc))
                job.cleanup_errors.append({"code": type(exc).__name__, "message": str(exc)})
                if error is None:
                    data = None
                    error = {"code": "export_cleanup_failed", "message": str(exc)}
                else:
                    error = {**error, "cleanup_error": str(exc)}
        if job.state in TERMINAL or self.a.ctx.document_id != operation["document"]:
            return
        if not operation["delivered"]:
            operation["delivered"] = True
            operation["complete"](data, error)

    def export(self, ctx, args):
        record = self.a.assets.resolve(ctx, args["asset"])
        prepared = self.prepare(record, args["options"])
        job = ctx.jobs.create("sampler_export")
        job.start()

        def done(data, error):
            if error and error["code"] == "export_canceled":
                job.finish("cancelled", data={"asset": self.a.assets.describe(ctx, record)}, error=error)
            elif error and error["code"] in UNKNOWN_ERRORS:
                job.finish("outcome_unknown", error=error)
            elif error:
                job.fail(error["code"], error["message"])
            else:
                job.succeed(data)

        self.launch(ctx, record, args["options"], job, done, prepared=prepared)
        return job.accepted({"asset": self.a.assets.describe(ctx, record), "completion": "controller_callbacks"})

    def barrier(self, ctx, record, job, complete, cancel_callback=None):
        temporary = tempfile.TemporaryDirectory(prefix="sampler-mcp-compute-")
        options = {"path": temporary.name, "name": "compute", "format": "png", "overwrite": True}

        def done(data, error):
            if data is not None:
                data = {"asset": data["asset"], "completion": "temporary_export_controller_barrier",
                        "temporary_outputs_removed": True}
            complete(data, error)

        try:
            self.launch(ctx, record, options, job, done, temporary=temporary, cancel_callback=cancel_callback)
        except Exception:
            temporary.cleanup()
            raise

    def compute(self, ctx, args):
        record = self.a.assets.resolve(ctx, args["asset"])
        job = ctx.jobs.create("sampler_compute")
        job.start()

        def done(data, error):
            if error and error["code"] == "export_canceled":
                job.finish("cancelled", error=error)
            elif error and error["code"] in UNKNOWN_ERRORS:
                job.finish("outcome_unknown", error=error)
            elif error:
                job.fail(error["code"], error["message"])
            else:
                job.succeed(data)

        self.barrier(ctx, record, job, done)
        return job.accepted({"method": "temporary_export_controller_barrier"})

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
