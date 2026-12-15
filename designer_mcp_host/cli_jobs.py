"""Typed bundled CLI operations, executed as cancellable Qt subprocess jobs.

Only fixed installed executables and documented argument builders are exposed.
No shell, executable path, Python expression, or free-form argv is accepted.

Implements:
- DS-03: Pre-computed expected outputs, collision/missing/extra/empty/format rejection
- DS-04: Lossless full-stream log collection & inventory completeness enforcement
- DS-05: Strict finite JSON & non-bool numeric option validation + pinned plan digests
- DS-06: Atomic no-clobber hardlink publish & external-change-safe rollback
- DS-09: Single overall deadline timer from acceptance & single terminal state guarantee
- D03: Isolated staged baker plan copy preserving relative input semantics
- D04: Per-entry/per-output sbsrender typed options wired to common build_sbsrender_argv
"""
import dataclasses
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile

from designer_mcp_contract.sat_plans import (
    BAKERS,
    BAKER_OPTIONS,
    FORMATS,
    basename_arg,
    build_baker_output_spec,
    build_designer_render_argv,
    parse_archive_inventory,
    resolve_designer_baker_plan,
    resolve_render_expected_outputs,
    sat_artifact_reader,
    text_arg,
    validate_baker_option,
)
from substance_mcp_common.artifacts import (
    atomic_publish_file,
    prepare_artifact_set,
    publish_artifact_set,
    verify_staged_set,
)
from substance_mcp_common.errors import HostError, PreconditionError
from substance_mcp_common.output_spec import MaterialOutputSpec, OutputEntry, observe_artifact
from substance_mcp_common.sat import format_numeric_option, strict_json_loads, validate_finite_tree
from .base import NATIVE_ERRORS
from .diagnostics import own_trace

MAX_CLI_LOG_BYTES = 32 * 1024 * 1024
INLINE_LOG_PREVIEW_CHARS = 131072


def text(value, name="value"):
    return text_arg(value, name)


def numeric(value, name="value"):
    """Strictly validate finite numeric CLI value, rejecting booleans (DS-05)."""
    return format_numeric_option(value, name)


def basename(value):
    return basename_arg(value)


def native_report(stdout, *, truncated: bool = False):
    """Parse complete final JSON document; refuse when stdout was truncated (DS-04)."""
    if truncated:
        return None
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?m)^[\[{]", stdout):
        try:
            value, end = decoder.raw_decode(stdout, match.start())
            if not stdout[end:].strip():
                validate_finite_tree(value, "native_report")
                return value
        except (ValueError, PreconditionError):
            continue
    return None


def file_digest(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def finite_json_number(value):
    raise ValueError("Non-finite JSON number: " + value)


def archive_info(stdout_or_bytes, *, truncated: bool = False):
    """Parse full `sbsrender info` inventory losslessly with completeness status (DS-04)."""
    return parse_archive_inventory(stdout_or_bytes, truncated=truncated)


class CLIJobs:
    def cli_binary(self, name):
        path = self.cli_paths().get(name)
        if path is None or not Path(path).is_file():
            raise PreconditionError("cli_unavailable", "Requested binary is absent from this Designer installation.", {"binary": name})
        return path

    def cli_directory(self, value):
        path = Path(text(value, "output_dir"))
        if not path.is_absolute() or not path.is_dir():
            raise PreconditionError("output_directory", "Use an existing absolute output directory.")
        return path.resolve()

    def cli_aliases(self, values):
        result = []
        if not isinstance(values, dict):
            raise PreconditionError("cli_aliases", "Aliases must map names to absolute directories.")
        for name, value in values.items():
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name):
                raise PreconditionError("cli_alias_name", "Invalid alias name.")
            path = self.cli_directory(value)
            result += ["--alias", name + "://" + str(path)]
        return result

    def cli_stage(
        self,
        directory,
        suffixes,
        *,
        filename=None,
        overwrite=False,
        expected_spec: MaterialOutputSpec | None = None,
        ambiguous_selection: bool = False,
        plan_temp_dir: Path | None = None,
    ):
        directory = Path(directory).resolve()
        if expected_spec is not None:
            artifact_set = prepare_artifact_set(
                directory,
                expected_spec.entries,
                overwrite=overwrite,
                spec=expected_spec,
            )
            return {
                "directory": directory,
                "stage": artifact_set.stage_dir,
                "suffixes": tuple(suffixes),
                "filename": filename,
                "overwrite": bool(overwrite),
                "artifact_set": artifact_set,
                "spec": expected_spec,
                "ambiguous_selection": bool(ambiguous_selection),
                "plan_temp_dir": plan_temp_dir,
                "published": [],
            }
        if filename is not None:
            fmt = Path(filename).suffix.lstrip(".").lower() or None
            single_spec = MaterialOutputSpec(
                entries=(OutputEntry(key=filename, relative_path=filename, required=True, file_format=fmt),),
                product="designer",
            )
            artifact_set = prepare_artifact_set(
                directory,
                single_spec.entries,
                overwrite=overwrite,
                spec=single_spec,
            )
            return {
                "directory": directory,
                "stage": artifact_set.stage_dir,
                "suffixes": tuple(suffixes),
                "filename": filename,
                "overwrite": bool(overwrite),
                "artifact_set": artifact_set,
                "spec": single_spec,
                "ambiguous_selection": bool(ambiguous_selection),
                "plan_temp_dir": plan_temp_dir,
                "published": [],
            }

        stage = Path(tempfile.mkdtemp(prefix=".designer-cli-", dir=str(directory))).resolve()
        if stage.parent != directory:
            raise HostError("staging_path", "CLI staging directory escaped its declared output directory.")
        return {
            "directory": directory,
            "stage": stage,
            "suffixes": tuple(suffixes),
            "filename": None,
            "overwrite": bool(overwrite),
            "artifact_set": None,
            "spec": None,
            "ambiguous_selection": bool(ambiguous_selection),
            "plan_temp_dir": plan_temp_dir,
            "published": [],
        }

    @staticmethod
    def staged_files(output):
        stage = output["stage"]
        result = []
        for path in stage.rglob("*"):
            if path.is_file() and ".previous" not in path.relative_to(stage).parts and ".backups" not in path.relative_to(stage).parts:
                if path.is_symlink() or not path.resolve().is_relative_to(stage):
                    raise HostError("cli_output_escape", "CLI output is a symlink or escapes its staging directory.")
                result.append(path)
        return sorted(result)

    def _cleanup_plan_temp_dir(self, output):
        pt = output.get("plan_temp_dir")
        if pt is not None and Path(pt).is_dir():
            shutil.rmtree(pt, ignore_errors=True)

    def cli_publish(self, output):
        """Verify complete staged outputs and publish atomically without clobbering (DS-03/DS-06)."""
        if output.get("ambiguous_selection"):
            raise HostError(
                "ambiguous_output_selection",
                "Requested output selection is ambiguous; staged files are retained and destination was not modified.",
                {
                    "staging_dir": str(output["stage"]),
                    "destination_modified": False,
                    "delivery_withheld": True,
                },
            )

        artifact_set = output.get("artifact_set")
        if artifact_set is not None:
            comparison = verify_staged_set(artifact_set, spec=output.get("spec"), reader=sat_artifact_reader)
            if not comparison.matched:
                raise HostError(
                    "cli_output_mismatch",
                    "Staged CLI outputs did not match expected specification; destination untouched.",
                    {
                        "staging_dir": str(artifact_set.stage_dir),
                        "destination_modified": False,
                        "expected_count": comparison.expected_count,
                        "observed_count": comparison.observed_count,
                        "missing_required": list(comparison.missing_required),
                        "missing_optional": list(comparison.missing_optional),
                        "unexpected": list(comparison.unexpected),
                        "collisions": list(comparison.collisions),
                        "spec_mismatches": list(comparison.spec_mismatches),
                        "warnings": list(comparison.warnings),
                    },
                )
            receipt = publish_artifact_set(artifact_set, rollback_on_failure=True)
            if receipt.status != "published":
                raise HostError(
                    "cli_publish_failed",
                    "Atomic publication failed; inspect conflicts and retained stage.",
                    {
                        "status": receipt.status,
                        "errors": receipt.errors,
                        "retained": receipt.retained,
                        "staged": receipt.staged,
                        "backups": receipt.backups,
                        "staging_dir": receipt.stage_dir,
                        "changes_applied": "unknown" if receipt.retained else False,
                    },
                )
            output["published"] = [
                {
                    "path": item["destination"],
                    "relative_path": item["relative_path"],
                    "bytes": item["bytes"],
                    "sha256": item["sha256"],
                    "method": item["method"],
                }
                for item in receipt.published
            ]
            output["publish_receipt"] = dataclasses.asdict(receipt)
            output["comparison"] = dataclasses.asdict(comparison)
            self._cleanup_plan_temp_dir(output)
            return output["published"]

        # Unspecified-set fallback: still validate all staged files, verify headers,
        # and publish atomically with no-clobber hardlink / preflight-digest replace (DS-06).
        files = self.staged_files(output)
        stage, directory = output["stage"], output["directory"]
        if not files or any(not p.stat().st_size for p in files):
            raise HostError("cli_outputs_missing", "CLI returned without nonempty expected output files.")
        unexpected_ext = [str(p.relative_to(stage)) for p in files if p.suffix.lower() not in output["suffixes"]]
        if unexpected_ext:
            raise HostError(
                "cli_output_mismatch",
                "CLI produced unexpected output file extensions; destination untouched.",
                {"unexpected": unexpected_ext, "staging_dir": str(stage), "destination_modified": False},
            )
        bad_headers = []
        for p in files:
            obs = observe_artifact(p, root=stage)
            if not obs.header_verified or obs.errors:
                bad_headers.append({"path": obs.relative_path, "reader": obs.reader, "errors": list(obs.errors)})
        if bad_headers:
            raise HostError(
                "cli_output_mismatch",
                "CLI produced corrupt or unverified output files; destination untouched.",
                {"spec_mismatches": bad_headers, "staging_dir": str(stage), "destination_modified": False},
            )

        targets = []
        for source in files:
            rel = source.relative_to(stage)
            target = (directory / rel).resolve()
            if not target.is_relative_to(directory):
                raise HostError("cli_output_escape", "CLI output target escapes the declared directory.")
            prior_exists = target.exists()
            prior_sha = None
            if prior_exists:
                if not output["overwrite"] or not target.is_file() or target.is_symlink():
                    raise HostError("overwrite_required", "An output exists; no staged files were published.", {"path": str(target)})
                prior_sha = file_digest(target)
            targets.append((source, target, rel, prior_exists, prior_sha))

        backup_dir = stage / ".backups"
        published_records = []
        try:
            for source, target, rel, prior_exists, prior_sha in targets:
                info = atomic_publish_file(
                    source,
                    target,
                    overwrite=output["overwrite"],
                    expected_existing_sha256=prior_sha if prior_exists else None,
                    backup_dir=backup_dir,
                )
                published_records.append({
                    "path": info["destination"],
                    "relative_path": rel.as_posix(),
                    "bytes": info["bytes"],
                    "sha256": info["sha256"],
                    "backup": info["backup"],
                    "prior_exists": prior_exists,
                    "method": info["method"],
                })
            output["published"] = [
                {"path": r["path"], "relative_path": r["relative_path"], "bytes": r["bytes"], "sha256": r["sha256"], "method": r["method"]}
                for r in published_records
            ]
        except Exception as exc:
            retained = []
            errors = [str(exc)]
            for rec in reversed(published_records):
                dst = Path(rec["path"])
                try:
                    if dst.is_file() and file_digest(dst) == rec["sha256"]:
                        if rec["backup"] and Path(rec["backup"]).is_file():
                            os.replace(rec["backup"], dst)
                        elif not rec["prior_exists"]:
                            dst.unlink(missing_ok=True)
                        else:
                            retained.append(rec)
                    else:
                        retained.append({**rec, "rollback_skipped": "modified_externally_or_missing"})
                except OSError as rb_exc:
                    retained.append({**rec, "rollback_error": str(rb_exc)})
            raise HostError(
                getattr(exc, "code", "cli_publish_failed"),
                str(exc),
                {
                    "changes_applied": "unknown" if retained else False,
                    "retained": retained,
                    "recovery_errors": errors,
                    "staging_dir": str(stage),
                },
            ) from exc

        if stage.parent != directory or not (stage.name.startswith(".designer-cli-") or stage.name.startswith(".substance-stage-")):
            raise HostError("staging_cleanup_path", "Refusing to remove an unexpected staging directory.")
        try:
            shutil.rmtree(stage)
        except OSError as exc:
            output["cleanup_warning"] = {"staging_dir": str(stage), "message": str(exc)}
        self._cleanup_plan_temp_dir(output)
        return output["published"]

    def queue_cli(self, binary, arguments, args, output=None, *, completed=None, cwd=None, details=None, info_source=None):
        from PySide6.QtCore import QProcess, QTimer
        program = self.cli_binary(binary)
        timeout = args.get("timeout_seconds", 1800)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 1 <= timeout <= 86400:
            raise PreconditionError("cli_timeout", "timeout_seconds must be between 1 and 86400.")
        max_log_bytes = int(args.get("max_log_bytes", getattr(self, "_max_cli_log_bytes", MAX_CLI_LOG_BYTES)))

        job = self.ctx.jobs.create("designer_cli_" + binary)
        process = QProcess(self.qt_window())
        deadline_timer = QTimer()
        cancel_grace_timer = QTimer()
        launch = QTimer()
        for t in (deadline_timer, cancel_grace_timer, launch):
            t.setSingleShot(True)
        self._timers.extend((deadline_timer, cancel_grace_timer, launch))
        self._processes.append(process)

        # DS-04: Collect full stdout/stderr into dedicated temp files outside staging dir.
        log_dir = Path(tempfile.mkdtemp(prefix=".designer-cli-log-"))
        stdout_path = log_dir / "stdout.bin"
        stderr_path = log_dir / "stderr.bin"
        stdout_file = stdout_path.open("wb")
        stderr_file = stderr_path.open("wb")

        state = {
            "stdout_bytes": 0,
            "stderr_bytes": 0,
            "stdout_truncated": False,
            "stderr_truncated": False,
            "cancelled": False,
            "timeout": False,
            "started": False,
            "terminal_recorded": False,
            "logs_closed": False,
        }
        argv = [program] + list(arguments)

        def close_logs():
            if not state["logs_closed"]:
                state["logs_closed"] = True
                for fh in (stdout_file, stderr_file):
                    try:
                        fh.flush()
                        fh.close()
                    except OSError:
                        pass

        def write_stream(fh, key, data):
            if not data:
                return
            state[key + "_bytes"] += len(data)
            if state["logs_closed"]:
                return
            current_written = fh.tell()
            remaining = max_log_bytes - current_written
            if remaining <= 0:
                state[key + "_truncated"] = True
                return
            if len(data) > remaining:
                fh.write(data[:remaining])
                state[key + "_truncated"] = True
            else:
                fh.write(data)

        def drain():
            if process.state() != QProcess.ProcessState.NotRunning or not state["logs_closed"]:
                write_stream(stdout_file, "stdout", bytes(process.readAllStandardOutput()))
                write_stream(stderr_file, "stderr", bytes(process.readAllStandardError()))

        def read_log_bytes(path: Path) -> bytes:
            close_logs()
            return path.read_bytes() if path.is_file() else b""

        def result_data(code=None):
            drain()
            raw_out = read_log_bytes(stdout_path)
            raw_err = read_log_bytes(stderr_path)
            full_stdout = raw_out.decode("utf-8", errors="replace")
            full_stderr = raw_err.decode("utf-8", errors="replace")
            result = {
                "binary": binary,
                "argv": argv,
                "exit_code": code,
                "stdout": full_stdout[:INLINE_LOG_PREVIEW_CHARS],
                "stderr": full_stderr[:INLINE_LOG_PREVIEW_CHARS],
                "stdout_bytes": state["stdout_bytes"],
                "stderr_bytes": state["stderr_bytes"],
                "stdout_truncated": state["stdout_truncated"],
                "stderr_truncated": state["stderr_truncated"],
                "files": output["published"] if output else [],
                "cancel_requested": state["cancelled"],
                "timeout": state["timeout"],
                "material_content_verified": False,
            }
            if details is not None:
                result["execution_plan"] = details
            if output and output["stage"].is_dir():
                result["recovery"] = {"staging_dir": str(output["stage"]), "partial_outputs_retained": True}
            if output and output.get("cleanup_warning"):
                result["cleanup_warning"] = output["cleanup_warning"]
            report = native_report(full_stdout, truncated=state["stdout_truncated"])
            if report is not None:
                result["native_report"] = report
            if binary == "sbsrender" and arguments[:1] == ["info"]:
                inventory = parse_archive_inventory(raw_out, truncated=state["stdout_truncated"])
                result["archive_inventory"] = inventory
                # DS-04: Only update verified inventory cache when complete; never overwrite with incomplete!
                if info_source is not None:
                    inv_store = getattr(self, "_verified_inventories", None)
                    if inv_store is None:
                        inv_store = {}
                        self._verified_inventories = inv_store
                    if inventory["inventory_complete"]:
                        inv_store[info_source] = inventory
                    elif info_source in inv_store:
                        result["prior_verified_inventory_preserved"] = True
            return result

        def release_process():
            if process in self._processes:
                self._processes.remove(process)
            process.deleteLater()

        def cleanup():
            deadline_timer.stop()
            cancel_grace_timer.stop()
            launch.stop()
            close_logs()
            # DS-09: Only kill/clean up THIS job's owned subprocess & timers; never stop Designer host.
            if process.state() != QProcess.ProcessState.NotRunning:
                process.kill()
            else:
                release_process()
            for item in (deadline_timer, cancel_grace_timer, launch):
                if item in self._timers:
                    self._timers.remove(item)
                item.deleteLater()
            shutil.rmtree(log_dir, ignore_errors=True)

        job.add_cleanup(cleanup)

        def record_terminal_once(kind, *args_t):
            # DS-09: Guarantee terminal state is recorded at most once across all signals/timers.
            if state["terminal_recorded"] or job.state in ("succeeded", "failed", "cancelled", "outcome_unknown"):
                return False
            state["terminal_recorded"] = True
            deadline_timer.stop()
            cancel_grace_timer.stop()
            launch.stop()
            if kind == "succeed":
                job.succeed(*args_t)
            elif kind == "fail":
                job.fail(*args_t)
            else:
                job.finish(kind, *args_t)
            return True

        def cancel_grace_expired():
            if process.state() != QProcess.ProcessState.NotRunning:
                process.kill()
            record_terminal_once("cancelled", result_data())
            release_process()

        cancel_grace_timer.timeout.connect(cancel_grace_expired)

        def cancel():
            state["cancelled"] = True
            if not state["started"]:
                if process.state() != QProcess.ProcessState.NotRunning:
                    process.kill()
                record_terminal_once("cancelled", result_data())
                release_process()
            else:
                process.terminate()
                cancel_grace_timer.start(1500)
            return True

        job.set_cancel(cancel)

        def timed_out():
            if state["terminal_recorded"]:
                return
            if not state["cancelled"]:
                state["timeout"] = True
            if process.state() != QProcess.ProcessState.NotRunning:
                process.kill()
            # DS-09: Handle missing started/finished signal deterministically from a single deadline.
            if state["cancelled"]:
                record_terminal_once("cancelled", result_data())
            else:
                record_terminal_once("fail", "cli_timeout", "Native CLI exceeded its overall request deadline.", result_data())
            release_process()

        deadline_timer.timeout.connect(timed_out)

        def started():
            self.ctx.sync_document(fingerprint=False)
            if state["terminal_recorded"] or job.state != "queued":
                if process.state() != QProcess.ProcessState.NotRunning:
                    process.kill()
                return
            state["started"] = True
            job.start()
            process.closeWriteChannel()
            job.update(data={"binary": binary, "pid": int(process.processId()), "argv": argv})

        def finished(code, exit_status):
            deadline_timer.stop()
            cancel_grace_timer.stop()
            self.ctx.sync_document(fingerprint=False)
            if state["terminal_recorded"] or job.state in ("succeeded", "failed", "cancelled", "outcome_unknown"):
                release_process()
                return
            data = result_data(code)
            if state["cancelled"]:
                record_terminal_once("cancelled", data)
            elif state["timeout"]:
                record_terminal_once("fail", "cli_timeout", "Native CLI exceeded its requested timeout.", data)
            elif code != 0 or exit_status != QProcess.ExitStatus.NormalExit:
                record_terminal_once("fail", "cli_process_failed", "Native CLI did not exit successfully; inspect exit code and stderr.", data)
            else:
                try:
                    if output:
                        data["files"] = self.cli_publish(output)
                        data.pop("recovery", None)
                        if output.get("cleanup_warning"):
                            data["cleanup_warning"] = output["cleanup_warning"]
                        if output.get("comparison"):
                            data["output_comparison"] = output["comparison"]
                        if output.get("publish_receipt"):
                            data["publish_receipt"] = output["publish_receipt"]
                    if completed is not None:
                        sig = inspect.signature(completed)
                        if len(sig.parameters) >= 3:
                            extra = completed(data["stdout"], data["stderr"], code)
                        else:
                            extra = completed()
                        if isinstance(extra, dict):
                            data.update(extra)
                    elif "native_report" not in data:
                        data["native_report_format"] = "text"
                    record_terminal_once("succeed", data)
                except Exception as exc:
                    failed_data = result_data(code)
                    failed_data["publish_error"] = getattr(exc, "data", None)
                    record_terminal_once("fail", getattr(exc, "code", "cli_publish_failed"), str(exc), failed_data)
            release_process()

        def failed(error):
            if error == QProcess.ProcessError.FailedToStart and not state["terminal_recorded"]:
                record_terminal_once("fail", "cli_start_failed", process.errorString(), result_data())
                release_process()

        def guarded(callback):
            def invoke(*values):
                try:
                    callback(*values)
                except NATIVE_ERRORS as exc:
                    code = getattr(exc, "mErrorCode", None)
                    data = result_data()
                    data["diagnostic"] = {"native_code": code.name if code else None, "trace": own_trace(exc)}
                    record_terminal_once("fail", getattr(exc, "code", "cli_callback_failed"), str(exc), data)
                    release_process()
            return invoke

        process.readyReadStandardOutput.connect(drain)
        process.readyReadStandardError.connect(drain)
        process.started.connect(guarded(started))
        process.finished.connect(guarded(finished))
        process.errorOccurred.connect(guarded(failed))

        def begin():
            try:
                self.ctx.sync_document(fingerprint=False)
                if state["terminal_recorded"] or job.state != "queued" or job.document != self.ctx.document_id:
                    return
                process.setProgram(program)
                process.setArguments(list(arguments))
                process.setWorkingDirectory(str(cwd if cwd is not None else output["stage"] if output else Path(program).parent))
                process.start()
            except NATIVE_ERRORS as exc:
                record_terminal_once("fail", getattr(exc, "code", "cli_start_failed"), str(exc), result_data())
                release_process()

        # DS-09: Start the SINGLE overall deadline timer immediately upon request acceptance!
        deadline_timer.start(int(timeout * 1000))
        launch.timeout.connect(begin)
        launch.start(0)
        return job.accepted({
            "binary": binary,
            "argv": argv,
            "cancellable": True,
            "deadline_seconds": timeout,
            "deadline_started_at_acceptance": True,
            "cancellation_scope": "owned CLI subprocess; no host compute cancellation",
            "staging_dir": str(output["stage"]) if output else None,
        })

    def op_cli_cook(self, args):
        self.cli_binary("sbscooker")
        source = self.file_path(args["input"], exists=True, suffix=".sbs")
        destination = Path(self.file_path(args["output"], suffix=".sbsar", overwrite=args.get("overwrite", False)))
        aliases = self.cli_aliases(args.get("aliases", {}))
        output = self.cli_stage(destination.parent.resolve(), (".sbsar",), filename=destination.name, overwrite=args.get("overwrite", False))
        argv = ["--inputs", source, "--output-path", str(output["stage"]), "--output-name", destination.stem] + aliases
        if "compression" in args:
            argv += ["--compression-mode", {"Auto": "0", "Best": "1", "NoCompression": "2"}[args["compression"]]]
        if args.get("icon"):
            argv.append("--enable-icons")
        return self.queue_cli("sbscooker", argv, args, output)

    def _resolve_render_spec(self, source: str, args: dict):
        """Pre-compute deterministic MaterialOutputSpec for `cli_render` (DS-03/D04)."""
        image_format = args.get("format", "png")
        output_name = basename(args.get("output_name", "{inputName}_{inputGraphUrl}_{outputNodeName}"))
        graph_url = args.get("graph") or ""
        per_formats = args.get("set_output_formats")
        per_bit_depths = args.get("set_output_bit_depths")
        per_colorspaces = args.get("set_output_colorspaces")

        # Explicit caller-declared expected_outputs spec entries take precedence.
        if args.get("expected_outputs"):
            entries = []
            seen = set()
            for idx, raw in enumerate(args["expected_outputs"]):
                if not isinstance(raw, dict) or not raw.get("relative_path"):
                    raise PreconditionError("invalid_expected_outputs", "Each expected_outputs entry requires relative_path.")
                rel = str(raw["relative_path"]).replace("\\", "/").lstrip("/")
                fold = rel.casefold()
                if fold in seen:
                    raise PreconditionError("render_output_name_collision", "Duplicate expected output filename: " + rel)
                seen.add(fold)
                entries.append(OutputEntry(
                    key=str(raw.get("key") or f"out_{idx}"),
                    relative_path=rel,
                    required=bool(raw.get("required", True)),
                    width=raw.get("width"),
                    height=raw.get("height"),
                    bit_depth=raw.get("bit_depth"),
                    channels=raw.get("channels"),
                    usage=raw.get("usage"),
                    color_space=raw.get("color_space"),
                    file_format=raw.get("file_format") or Path(rel).suffix.lstrip(".").lower() or image_format,
                ))
            return MaterialOutputSpec(entries=tuple(entries), product="designer"), False

        # Explicit output IDs -> deterministic expansion via common sat.resolve_render_expected_outputs.
        if args.get("outputs"):
            spec = resolve_render_expected_outputs(
                input_sbsar=source,
                graph_url=graph_url,
                outputs=args["outputs"],
                output_name=output_name,
                default_format=image_format,
                per_output_formats=per_formats,
                per_output_bit_depths=per_bit_depths,
                per_output_colorspaces=per_colorspaces,
                default_colorspace=args.get("color_space"),
            )
            return spec, False

        # Usage-only selection: try resolving against verified cli_info inventory for this archive.
        if args.get("usages"):
            inv_store = getattr(self, "_verified_inventories", {})
            source_key = (str(Path(source).resolve()), file_digest(source))
            inv = inv_store.get(source_key)
            if not inv or not inv.get("inventory_complete"):
                # Selection cannot be resolved unambiguously without verified archive inventory -> withhold delivery.
                return None, True
            graphs = inv.get("graphs", [])
            if graph_url:
                graphs = [g for g in graphs if g.get("url") == graph_url or g.get("graph_url") == graph_url]
            if len(graphs) != 1:
                return None, True
            g = graphs[0]
            resolved_outs = []
            for usage in args["usages"]:
                matches = [
                    o for o in g.get("outputs", [])
                    if o.get("usage_text") and usage.casefold() in o["usage_text"].casefold()
                ]
                if len(matches) != 1:
                    return None, True
                resolved_outs.append({"id": matches[0]["identifier"], "usage": usage})
            spec = resolve_render_expected_outputs(
                input_sbsar=source,
                graph_url=g.get("url") or graph_url,
                outputs=resolved_outs,
                output_name=output_name,
                default_format=image_format,
                per_output_formats=per_formats,
                per_output_bit_depths=per_bit_depths,
                per_output_colorspaces=per_colorspaces,
                default_colorspace=args.get("color_space"),
            )
            return spec, False

        # Fallback: if verified inventory exists for a single graph, use all its outputs.
        inv_store = getattr(self, "_verified_inventories", {})
        source_key = (str(Path(source).resolve()), file_digest(source))
        inv = inv_store.get(source_key)
        if inv and inv.get("inventory_complete"):
            graphs = inv.get("graphs", [])
            if graph_url:
                graphs = [g for g in graphs if g.get("url") == graph_url or g.get("graph_url") == graph_url]
            if len(graphs) == 1 and graphs[0].get("outputs"):
                outs = [{"id": o["identifier"], "usage": o.get("usage_text")} for o in graphs[0]["outputs"]]
                spec = resolve_render_expected_outputs(
                    input_sbsar=source,
                    graph_url=graphs[0].get("url") or graph_url,
                    outputs=outs,
                    output_name=output_name,
                    default_format=image_format,
                    per_output_formats=per_formats,
                    per_output_bit_depths=per_bit_depths,
                    per_output_colorspaces=per_colorspaces,
                    default_colorspace=args.get("color_space"),
                )
                return spec, False
        return None, False

    def op_cli_render(self, args):
        program = self.cli_binary("sbsrender")
        source = self.file_path(args["input"], exists=True, suffix=".sbsar")
        directory = self.cli_directory(args["output_dir"])
        image_format = args.get("format", "png")
        if image_format not in FORMATS:
            raise PreconditionError("cli_format", "Image format is not in the documented adapter profile.")

        # Pre-compute expected outputs & reject template collisions before staging/execution (DS-03).
        expected_spec, ambiguous_selection = self._resolve_render_spec(source, args)

        allowed_suffixes = {"." + image_format}
        for fmt in (args.get("set_output_formats") or {}).values():
            allowed_suffixes.add("." + str(fmt).lower())

        probe = self._cached_cli_probe("sbsrender") if hasattr(self, "_cached_cli_probe") else None
        supported_flags = probe.get("supported_flags") if isinstance(probe, dict) else None

        output = self.cli_stage(
            directory,
            tuple(sorted(allowed_suffixes)),
            overwrite=args.get("overwrite", False),
            expected_spec=expected_spec,
            ambiguous_selection=ambiguous_selection,
        )
        full_argv = build_designer_render_argv(
            program,
            input_sbsar=source,
            output_path=str(output["stage"]),
            output_name=args.get("output_name"),
            graph=args.get("graph"),
            outputs=args.get("outputs"),
            usages=args.get("usages"),
            preset=args.get("preset"),
            image_format=image_format,
            bit_depth=args.get("bit_depth"),
            color_space=args.get("color_space"),
            engine=args.get("engine"),
            values=args.get("values"),
            textures=args.get("textures"),
            set_entry_colorspaces=args.get("set_entry_colorspaces"),
            set_output_bit_depths=args.get("set_output_bit_depths"),
            set_output_colorspaces=args.get("set_output_colorspaces"),
            set_output_formats=args.get("set_output_formats"),
            supported_flags=supported_flags,
            path_validator=lambda p: self.file_path(p, exists=True),
        )
        # queue_cli prepends program, so pass arguments after program.
        return self.queue_cli("sbsrender", full_argv[1:], args, output)

    def op_cli_update(self, args):
        self.cli_binary("sbsupdater")
        source = self.file_path(args["input"], exists=True, suffix=".sbs")
        destination = Path(self.file_path(args["output"], suffix=".sbs", overwrite=args.get("overwrite", False)))
        if Path(source).resolve() == destination.resolve():
            raise PreconditionError("in_place_update", "Use a distinct output SBS to preserve the input.")
        aliases = self.cli_aliases(args.get("aliases", {}))
        output = self.cli_stage(destination.parent.resolve(), (".sbs",), filename=destination.name, overwrite=args.get("overwrite", False))
        argv = ["--inputs", source, "--output-path", str(output["stage"]), "--output-name", destination.stem] + aliases
        if args.get("no_dependencies"):
            argv.append("--no-dependency")
        return self.queue_cli("sbsupdater", argv, args, output)

    def op_cli_info(self, args):
        binary = args.get("binary", "sbsrender")
        self.cli_binary(binary)
        source = self.file_path(args["input"], exists=True)
        option = "--input" if binary == "sbsrender" else "--inputs"
        info_source = (str(Path(source).resolve()), file_digest(source)) if binary == "sbsrender" else None
        return self.queue_cli(binary, ["info", option, source], args, info_source=info_source)

    def op_cli_bake(self, args):
        self.cli_binary("substance3d_baker")
        baker = args["baker"]
        if baker not in BAKERS:
            raise PreconditionError("baker_unavailable", "Choose a baker from the documented adapter profile.")
        meshes = [self.file_path(p, exists=True) for p in args["meshes"]]
        if not meshes or any(";" in p for p in meshes):
            raise PreconditionError("baker_meshes", "Use nonempty mesh paths without the CLI's semicolon delimiter.")
        high = [self.file_path(p, exists=True) for p in args.get("high_meshes", [])]
        if any(";" in p for p in high):
            raise PreconditionError("baker_meshes", "Mesh paths cannot contain semicolons.")
        directory = self.cli_directory(args["output_dir"])
        size = args.get("size", [2048, 2048])
        if not isinstance(size, list) or len(size) != 2 or any(type(v) is not int or not 1 <= v <= 32768 for v in size):
            raise PreconditionError("baker_size", "Use two positive pixel dimensions up to 32768.")
        image_format = args.get("format", "png")
        if image_format not in FORMATS:
            raise PreconditionError("cli_format", "Unsupported image format.")
        out_name = basename(args.get("output_name", "{scenename}_{bakername}_{udim}"))
        argv = [
            baker, "--inputs", ";".join(meshes), "--output_format", image_format,
            "--output_size", ",".join(str(v) for v in size), "--output_name", out_name,
        ]
        if high:
            argv += ["--high_scene_paths", ";".join(high)]
        if args.get("cpu"):
            argv.append("--cpu")
        options = args.get("options", {})
        for key, value in options.items():
            # DS-05: Strict typed option validation rejecting bool-as-numeric and non-finite numbers.
            encoded = validate_baker_option(key, value, path_validator=lambda p: self.file_path(p, exists=True))
            argv += ["--" + key, encoded]

        # Pre-compute deterministic MaterialOutputSpec when single-mesh + concrete udim/template.
        expected_spec = None
        if len(meshes) == 1:
            udim_opt = options.get("udim")
            has_udim_token = "{udim}" in out_name.lower()
            if (not has_udim_token) or (udim_opt is not None):
                scene_name = Path(meshes[0]).stem
                expanded = (
                    out_name
                    .replace("{scenename}", scene_name)
                    .replace("{bakername}", baker)
                    .replace("{udim}", str(udim_opt) if udim_opt is not None else "")
                )
                if not re.search(r"\{[^}]+\}", expanded):
                    if not expanded.lower().endswith("." + image_format):
                        expanded = f"{expanded}.{image_format}"
                    expected_spec = MaterialOutputSpec(
                        entries=(OutputEntry(
                            key=f"{baker}:{expanded}",
                            relative_path=expanded,
                            required=True,
                            width=size[0],
                            height=size[1],
                            file_format=image_format,
                            udim=udim_opt,
                        ),),
                        product="designer",
                    )

        output = self.cli_stage(
            directory,
            ("." + image_format,),
            overwrite=args.get("overwrite", False),
            expected_spec=expected_spec,
        )
        argv += ["--output_path", str(output["stage"])]
        return self.queue_cli("substance3d_baker", argv, args, output)

    def op_cli_baker_plan_update(self, args):
        self.cli_binary("substance3d_baker")
        source = self.file_path(args["input"], exists=True, suffix=".json")
        destination = Path(self.file_path(args["output"], suffix=".json", overwrite=args.get("overwrite", False)))
        if Path(source).resolve() == destination.resolve():
            raise PreconditionError("in_place_update", "Preserve the old plan with a distinct output path.")
        output = self.cli_stage(destination.parent.resolve(), (".json",), filename=destination.name, overwrite=args.get("overwrite", False))
        return self.queue_cli("substance3d_baker", ["update", "--input", source, "--output", str(output["stage"] / destination.name)], args, output)

    def op_cli_baker_run(self, args):
        """Execute a native baker plan on an isolated staged copy, verifying full write set (D03/DS-05/DS-06)."""
        self.cli_binary("substance3d_baker")
        source = self.file_path(args["input"], exists=True, suffix=".json")

        # 1. Pre-execution write-set resolution & strict finite JSON validation (NEVER mutates caller's plan).
        preflight_plan = resolve_designer_baker_plan(source, stage_dir=None)
        output_root = Path(preflight_plan["output_root"]).resolve()
        if not output_root.is_dir():
            raise PreconditionError("output_directory", "Resolved baker output directory does not exist.", {"output_root": str(output_root)})

        # 2. Validate caller's expected_outputs against the FULL resolved write set before execution.
        expected = args["expected_outputs"]
        if not isinstance(expected, list) or not 1 <= len(expected) <= 2048:
            raise PreconditionError("baker_expected_outputs", "Declare 1 to 2048 exact absolute output images from the native plan.")
        caller_paths = []
        seen_caller = set()
        for value in expected:
            path = Path(self.file_path(value, overwrite=args.get("overwrite", False))).resolve()
            if path.suffix.lower().lstrip(".") not in FORMATS or path.is_symlink():
                raise PreconditionError("baker_expected_output", "Expected outputs must be regular image paths in the adapter's supported formats.")
            fold = os.path.normcase(str(path))
            if fold in seen_caller:
                raise PreconditionError("duplicate_output_path", "An expected output appears more than once.")
            seen_caller.add(fold)
            caller_paths.append(path)

        plan_dest_by_fold = {
            os.path.normcase(str(Path(item["destination"]).resolve())): str(Path(item["destination"]).resolve())
            for item in preflight_plan["expected_outputs"]
        }
        caller_by_fold = {os.path.normcase(str(p)): str(p) for p in caller_paths}
        missing_from_caller = [plan_dest_by_fold[k] for k in sorted(set(plan_dest_by_fold) - set(caller_by_fold))]
        extra_in_caller = [caller_by_fold[k] for k in sorted(set(caller_by_fold) - set(plan_dest_by_fold))]
        if missing_from_caller or extra_in_caller:
            raise PreconditionError(
                "baker_expected_outputs_mismatch",
                "Caller expected_outputs does not match the plan's complete resolved write set; refusing execution with 0 destination changes.",
                {
                    "missing_from_caller": missing_from_caller,
                    "extra_in_caller": extra_in_caller,
                    "plan_write_set": [item["destination"] for item in preflight_plan["expected_outputs"]],
                    "destination_modified": False,
                },
            )

        # 3. Validate CLI execution flags before creating any staging files.
        extra_flags = []
        if args.get("cpu"):
            extra_flags.append("--cpu")
        if "backends" in args:
            backends = args["backends"]
            if not isinstance(backends, list) or not backends or len(set(backends)) != len(backends) or any(b not in ("SAL", "Embree", "SoRa") for b in backends):
                raise PreconditionError("baker_backends", "Choose a distinct ordered list from SAL, Embree and SoRa.")
            if args.get("cpu") and "SAL" in backends:
                raise PreconditionError("baker_backends", "The GPU SAL backend conflicts with cpu=true.")
            extra_flags += ["--backends", ",".join(backends)]
        if "keep_meshes_in_cache" in args:
            if type(args["keep_meshes_in_cache"]) is not bool:
                raise PreconditionError("baker_cache", "keep_meshes_in_cache requires a boolean.")
            extra_flags += ["--keep_meshes_in_cache", "true" if args["keep_meshes_in_cache"] else "false"]
        if "texture_cache_size" in args:
            cache_size = args["texture_cache_size"]
            if type(cache_size) is not int or not 1 <= cache_size <= 1048576:
                raise PreconditionError("baker_cache", "texture_cache_size must be 1 to 1048576 MiB.")
            extra_flags += ["--texture_cache_size", str(cache_size)]

        # 4. Stage outputs and write the isolated rewritten plan copy outside stage_dir.
        spec = build_baker_output_spec(preflight_plan)
        plan_temp_dir = Path(tempfile.mkdtemp(prefix=".designer-baker-plan-"))
        try:
            suffixes = tuple(sorted({"." + item["file_format"] for item in preflight_plan["expected_outputs"]}))
            output = self.cli_stage(
                output_root,
                suffixes,
                overwrite=args.get("overwrite", False),
                expected_spec=spec,
                plan_temp_dir=plan_temp_dir,
            )
            staged_plan = resolve_designer_baker_plan(
                source,
                stage_dir=output["stage"],
                output_root=output_root,
            )
            staged_plan_file = plan_temp_dir / "staged_plan.json"
            staged_plan_bytes = json.dumps(staged_plan["rewritten_plan"], ensure_ascii=False, indent=2).encode("utf-8")
            staged_plan_file.write_bytes(staged_plan_bytes)
            executed_plan_sha256 = hashlib.sha256(staged_plan_bytes).hexdigest()
        except Exception:
            shutil.rmtree(plan_temp_dir, ignore_errors=True)
            raise

        argv = ["run", "--json", str(staged_plan_file)] + extra_flags
        details = {
            "source_plan_path": source,
            "source_plan_sha256": preflight_plan["source_plan_sha256"],
            "executed_plan_path": str(staged_plan_file),
            "executed_plan_sha256": executed_plan_sha256,
            "schema_kind": staged_plan["schema_kind"],
            "working_directory": str(Path(source).parent),
            "output_policy": "isolated_staged_plan_copy; atomic_publish_on_full_write_set_match; original_plan_unmodified",
            "expected_outputs": [item["destination"] for item in preflight_plan["expected_outputs"]],
        }
        return self.queue_cli(
            "substance3d_baker",
            argv,
            args,
            output=output,
            cwd=Path(source).parent,
            details=details,
        )
