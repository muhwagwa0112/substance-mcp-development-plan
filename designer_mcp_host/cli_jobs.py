"""Typed bundled CLI operations, executed as cancellable Qt subprocess jobs.

Only fixed installed executables and documented argument builders are exposed.
No shell, executable path, Python expression, or free-form argv is accepted.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile

from substance_mcp_common.errors import HostError, PreconditionError
from .base import NATIVE_ERRORS
from .diagnostics import own_trace


BAKERS = ("AmbientOcclusion.Raytraced", "Color.Raytraced", "Curvature.Raytraced", "Height.Raytraced",
          "Normal.BentNormals", "Normal.Raytraced", "Normal.TangentToWorld", "Normal.WorldToTangent",
          "Opacity.Raytraced", "Position.Rasterised", "Position.Raytraced", "TextureTransfer.Raytraced", "Thickness.Raytraced")
FORMATS = ("png", "tif", "tiff", "exr", "tga", "jpg", "jpeg", "bmp", "hdr", "dds", "webp", "surface")
BAKER_OPTIONS = {
    "projection.max_depth": "number", "projection.max_height": "number", "projection.normalized_distance": "bool",
    "projection.cull_backfaces": "bool", "projection.mesh_match_mode": "string", "projection.hit_strategy": "string",
    "projection.sampling_rate": "string", "projection.smooth_normals": "bool", "projection.offset_map_path": "path",
    "projection.skew_map_path": "path", "projection.skew_map_invert": "bool", "use_cage": "bool", "cage_scene_path": "path",
    "use_lowdef_as_highdef": "bool", "skew_correction": "bool", "padding_radius": "uint", "udim": "uint",
    "base.uv_set": "uint", "recompute_tangents": "bool", "per_fragment_binormal": "bool", "enable_mip_diffusion": "bool",
    "name_filtering_mode": "string", "name_suffix_high": "string", "name_suffix_low": "string",
    "normal_map_orientation": "string", "normal_map_space": "string", "normal_map_path": "path",
    "output_texture_orientation": "string", "source_texture_path": "path", "source_texture_isnormal": "bool",
    "source_texture_space": "string", "attenuation": "string", "culling_mode": "string", "enable_ground_plane": "bool",
    "ground_offset": "number", "color_source": "string", "color_generator": "string", "maximize_range": "string",
    "secondary.max_distance": "number", "secondary.min_distance": "number", "secondary.normalized_distance": "bool",
    "secondary.mesh_match_mode": "string", "secondary.sample_count": "uint", "secondary.sample_distribution": "string",
    "secondary.spread_angle": "number", "texture_cache_size": "uint",
    "mode": "string", "axis": "string", "normalization": "string", "normalization_scale": "string",
}


def text(value, name="value"):
    if not isinstance(value, str) or not value or "\0" in value:
        raise PreconditionError("invalid_cli_argument", name + " must be a nonempty string without NUL.")
    return value


def numeric(value):
    if type(value) is bool:
        return "1" if value else "0"
    if type(value) not in (int, float) or not math.isfinite(value):
        raise PreconditionError("invalid_cli_number", "CLI numeric values must be finite numbers or booleans.")
    return str(value)


def basename(value):
    value = text(value, "output_name")
    if any(c in value for c in '/\\:\0') or value in (".", ".."):
        raise PreconditionError("invalid_output_name", "Output name must not contain a path.")
    return value


def native_report(stdout):
    # CLI logging may precede its JSON report. Only accept a complete final
    # JSON document, retaining the untouched stdout alongside it.
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?m)^[\[{]", stdout):
        try:
            value, end = decoder.raw_decode(stdout, match.start())
            if not stdout[end:].strip():
                return value
        except ValueError:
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


def archive_info(stdout):
    """Parse the installed renderer's text inventory without inventing defaults."""
    graphs, unknown, graph = [], [], None
    for line in stdout.splitlines():
        text_line = line.strip()
        if not text_line:
            continue
        if text_line.startswith("GRAPH-URL "):
            graph = {"url": text_line[10:], "inputs": [], "outputs": [], "presets": []}
            graphs.append(graph)
        elif graph is not None and text_line.startswith("INPUT "):
            parts = text_line[6:].split(None, 1)
            if len(parts) == 2:
                graph["inputs"].append({"identifier": parts[0], "native_type": parts[1]})
            else:
                unknown.append(line)
        elif graph is not None and text_line.startswith("OUTPUT "):
            parts = text_line[7:].split(None, 1)
            if parts:
                graph["outputs"].append({"identifier": parts[0], "usage_text": parts[1] if len(parts) > 1 else None})
            else:
                unknown.append(line)
        elif graph is not None and text_line.startswith("PRESET "):
            graph["presets"].append(text_line[7:])
        else:
            unknown.append(line)
    return {"graphs": graphs, "unparsed_lines": unknown,
            "scope": "native_renderer_text_inventory; defaults_ranges_and_parameter_values_not_reported"}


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

    def cli_stage(self, directory, suffixes, *, filename=None, overwrite=False):
        if filename is not None:
            self.file_path(str(directory / filename), overwrite=overwrite)
        stage = Path(tempfile.mkdtemp(prefix=".designer-cli-", dir=str(directory))).resolve()
        if stage.parent != directory.resolve():
            raise HostError("staging_path", "CLI staging directory escaped its declared output directory.")
        return {"directory": directory, "stage": stage, "suffixes": tuple(suffixes),
                "filename": filename, "overwrite": overwrite, "published": []}

    @staticmethod
    def staged_files(output):
        stage = output["stage"]
        result = []
        for path in stage.rglob("*"):
            if path.is_file() and path.suffix.lower() in output["suffixes"] and ".previous" not in path.relative_to(stage).parts:
                if path.is_symlink() or not path.resolve().is_relative_to(stage):
                    raise HostError("cli_output_escape", "CLI output is a symlink or escapes its staging directory.")
                result.append(path)
        return sorted(result)

    def cli_publish(self, output):
        files = self.staged_files(output)
        stage, directory = output["stage"], output["directory"]
        if not files or any(not p.stat().st_size for p in files):
            raise HostError("cli_outputs_missing", "CLI returned without nonempty expected output files.")
        if output["filename"] is not None and [p.relative_to(stage).as_posix() for p in files] != [output["filename"]]:
            raise HostError("cli_output_names", "Native output names differ from the requested explicit filename.",
                            {"expected": output["filename"], "actual": [str(p.relative_to(stage)) for p in files]})
        targets = [(source, directory / source.relative_to(stage)) for source in files]
        for source, target in targets:
            if not target.resolve().is_relative_to(directory):
                raise HostError("cli_output_escape", "CLI output target escapes the declared directory.")
            if target.exists() and (not output["overwrite"] or not target.is_file() or target.is_symlink()):
                raise HostError("overwrite_required", "An output exists; no staged files were published.", {"path": str(target)})
        moved, backups = [], []
        try:
            for source, target in targets:
                relative = source.relative_to(stage)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    backup = stage / ".previous" / relative
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(target, backup)
                    backups.append((backup, target))
                os.replace(source, target)
                moved.append((source, target))
            output["published"] = [{"path": str(target), "bytes": target.stat().st_size} for _, target in moved]
        except Exception as exc:
            errors = []
            for source, target in reversed(moved):
                try:
                    source.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(target, source)
                except OSError as recovery:
                    errors.append(str(recovery))
            for backup, target in reversed(backups):
                try:
                    os.replace(backup, target)
                except OSError as recovery:
                    errors.append(str(recovery))
            raise HostError("cli_publish_failed", str(exc), {"changes_applied": "unknown" if errors else False,
                            "recovery_errors": errors, "staging_dir": str(stage)}) from exc
        # Only the exact task-created staging directory can be removed.
        if stage.parent != directory or not stage.name.startswith(".designer-cli-"):
            raise HostError("staging_cleanup_path", "Refusing to remove an unexpected staging directory.")
        try:
            shutil.rmtree(stage)
        except OSError as exc:
            output["cleanup_warning"] = {"staging_dir": str(stage), "message": str(exc)}
        return output["published"]

    def queue_cli(self, binary, arguments, args, output=None, *, completed=None, cwd=None, details=None):
        from PySide6.QtCore import QProcess, QTimer
        program = self.cli_binary(binary)
        timeout = args.get("timeout_seconds", 1800)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 1 <= timeout <= 86400:
            raise PreconditionError("cli_timeout", "timeout_seconds must be between 1 and 86400.")
        job = self.ctx.jobs.create("designer_cli_" + binary)
        process, timer, launch = QProcess(self.qt_window()), QTimer(), QTimer()
        launch.setSingleShot(True)
        timer.setSingleShot(True)
        self._timers.extend((timer, launch))
        self._processes.append(process)
        state = {"stdout": bytearray(), "stderr": bytearray(), "stdout_truncated": False,
                 "stderr_truncated": False, "cancelled": False, "timeout": False, "started": False}
        argv = [program] + list(arguments)
        def drain():
            for key, data in (("stdout", bytes(process.readAllStandardOutput())), ("stderr", bytes(process.readAllStandardError()))):
                state[key].extend(data)
                if len(state[key]) > 1024 * 1024:
                    del state[key][:-1024 * 1024]
                    state[key + "_truncated"] = True
        def result_data(code=None):
            drain()
            result = {"binary": binary, "argv": argv, "exit_code": code,
                      "stdout": state["stdout"].decode("utf-8", errors="replace"),
                      "stderr": state["stderr"].decode("utf-8", errors="replace"),
                      "stdout_truncated": state["stdout_truncated"], "stderr_truncated": state["stderr_truncated"],
                      "files": output["published"] if output else [], "cancel_requested": state["cancelled"],
                      "timeout": state["timeout"], "material_content_verified": False}
            if details is not None:
                result["execution_plan"] = details
            if output and output["stage"].is_dir():
                result["recovery"] = {"staging_dir": str(output["stage"]), "partial_outputs_retained": True}
            if output and output.get("cleanup_warning"):
                result["cleanup_warning"] = output["cleanup_warning"]
            report = native_report(result["stdout"])
            if report is not None:
                result["native_report"] = report
            if binary == "sbsrender" and arguments[:1] == ["info"]:
                result["archive_inventory"] = archive_info(result["stdout"])
            return result
        def release_process():
            if process in self._processes:
                self._processes.remove(process)
            process.deleteLater()
        def cleanup():
            timer.stop()
            launch.stop()
            # On document invalidation/reload, terminate the owned subprocess.
            if process.state() != QProcess.ProcessState.NotRunning:
                process.kill()
            else:
                release_process()
            for item in (timer, launch):
                if item in self._timers:
                    self._timers.remove(item)
                item.deleteLater()
        job.add_cleanup(cleanup)
        def cancel():
            state["cancelled"] = True
            if not state["started"]:
                job.finish("cancelled", result_data())
            else:
                process.terminate()
                # Keep event loop responsive while allowing orderly native exit.
                timer.start(1500)
            return True
        job.set_cancel(cancel)
        def timed_out():
            if not state["cancelled"]:
                state["timeout"] = True
            process.kill()
        timer.timeout.connect(timed_out)
        def started():
            self.ctx.sync_document(fingerprint=False)
            if job.state != "queued":
                return
            state["started"] = True
            job.start()
            process.closeWriteChannel()
            timer.start(int(timeout * 1000))
            job.update(data={"binary": binary, "pid": int(process.processId()), "argv": argv})
        def finished(code, exit_status):
            timer.stop()
            self.ctx.sync_document(fingerprint=False)
            if job.state in ("succeeded", "failed", "cancelled", "outcome_unknown"):
                release_process()
                return
            data = result_data(code)
            if state["cancelled"]:
                job.finish("cancelled", data)
            elif state["timeout"]:
                job.fail("cli_timeout", "Native CLI exceeded its requested timeout.", data)
            elif code != 0 or exit_status != QProcess.ExitStatus.NormalExit:
                job.fail("cli_process_failed", "Native CLI did not exit successfully; inspect exit code and stderr.", data)
            else:
                try:
                    if output:
                        data["files"] = self.cli_publish(output)
                        data.pop("recovery", None)
                        if output.get("cleanup_warning"):
                            data["cleanup_warning"] = output["cleanup_warning"]
                    if completed is not None:
                        data.update(completed())
                    elif "native_report" not in data:
                        data["native_report_format"] = "text"
                    job.succeed(data)
                except Exception as exc:
                    failed = result_data(code)
                    failed["publish_error"] = getattr(exc, "data", None)
                    job.fail(getattr(exc, "code", "cli_publish_failed"), str(exc), failed)
            release_process()
        def failed(error):
            if error == QProcess.ProcessError.FailedToStart and job.state not in ("failed", "cancelled", "outcome_unknown"):
                job.fail("cli_start_failed", process.errorString(), result_data())
        def guarded(callback):
            def invoke(*values):
                try:
                    callback(*values)
                except NATIVE_ERRORS as exc:
                    code = getattr(exc, "mErrorCode", None)
                    data = result_data()
                    data["diagnostic"] = {"native_code": code.name if code else None, "trace": own_trace(exc)}
                    job.fail(getattr(exc, "code", "cli_callback_failed"), str(exc), data)
            return invoke
        process.readyReadStandardOutput.connect(drain)
        process.readyReadStandardError.connect(drain)
        process.started.connect(guarded(started))
        process.finished.connect(guarded(finished))
        process.errorOccurred.connect(guarded(failed))
        def begin():
            try:
                self.ctx.sync_document(fingerprint=False)
                if job.state != "queued" or job.document != self.ctx.document_id:
                    return
                process.setProgram(program)
                process.setArguments(list(arguments))
                process.setWorkingDirectory(str(cwd if cwd is not None else output["stage"] if output else Path(program).parent))
                process.start()
            except NATIVE_ERRORS as exc:
                job.fail(getattr(exc, "code", "cli_start_failed"), str(exc), result_data())
        launch.timeout.connect(begin)
        launch.start(0)
        return job.accepted({"binary": binary, "argv": argv, "cancellable": True,
                             "cancellation_scope": "owned CLI subprocess; no host compute cancellation",
                             "staging_dir": str(output["stage"]) if output else None})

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

    def op_cli_render(self, args):
        self.cli_binary("sbsrender")
        source = self.file_path(args["input"], exists=True, suffix=".sbsar")
        directory = self.cli_directory(args["output_dir"])
        image_format = args.get("format", "png")
        if image_format not in FORMATS:
            raise PreconditionError("cli_format", "Image format is not in the documented adapter profile.")
        output_name = basename(args.get("output_name", "{inputName}_{inputGraphUrl}_{outputNodeName}"))
        argv = ["render", "--input", source, "--output-format", image_format, "--output-name", output_name]
        for key, option in (("graph", "--input-graph"), ("preset", "--use-preset"), ("bit_depth", "--output-bit-depth"),
                            ("color_space", "--output-colorspace"), ("engine", "--engine")):
            if key in args:
                value = text(args[key], key)
                if key == "engine" and value not in ("sse2", "vk", "d3d11", "ogl3", "mtl", "neon"):
                    raise PreconditionError("cli_engine", "Choose a known engine name; dynamic library paths are not accepted.")
                argv += [option, value]
        for key, option in (("outputs", "--input-graph-output"), ("usages", "--input-graph-output-usage")):
            for value in args.get(key, []):
                argv += [option, text(value, key)]
        for identifier, value in args.get("values", {}).items():
            identifier = text(identifier, "parameter identifier")
            if "@" in identifier:
                raise PreconditionError("cli_parameter", "Parameter identifier cannot contain @.")
            if isinstance(value, dict):
                if set(value) != {"type", "value"}:
                    raise PreconditionError("cli_parameter_schema", "Typed numeric input requires exactly type and value.")
                native_kind = value.get("type")
                if native_kind not in ("bool", "int", "float", "double", "int2", "int3", "int4", "float2", "float3", "float4", "double2", "double3", "double4"):
                    raise PreconditionError("cli_parameter_type", "CLI set-value accepts numeric scalar/vector typed values.")
                value = value["value"]
                count = int(native_kind[-1]) if native_kind[-1:].isdigit() else 1
                components = value if isinstance(value, list) else [value]
                if (len(components) != count or (count > 1 and not isinstance(value, list))
                        or (count == 1 and isinstance(value, list))):
                    raise PreconditionError("cli_parameter_size", "Typed numeric scalar/vector shape does not match its declared type.")
                expected = bool if native_kind == "bool" else int if native_kind.startswith("int") else None
                if any(type(v) is not expected if expected else type(v) not in (int, float) for v in components):
                    raise PreconditionError("cli_parameter_type", "Numeric input components do not match the declared bool/int/float/double type.")
            items = value if isinstance(value, list) else [value]
            if not 1 <= len(items) <= 4:
                raise PreconditionError("cli_parameter_size", "Numerical inputs require 1 to 4 components.")
            argv += ["--set-value", identifier + "@" + ",".join(numeric(v) for v in items)]
        for identifier, path in args.get("textures", {}).items():
            if not isinstance(identifier, str) or not identifier or "@" in identifier:
                raise PreconditionError("cli_parameter", "Image input requires an exact identifier without @.")
            argv += ["--set-entry", identifier + "@" + self.file_path(path, exists=True)]
        output = self.cli_stage(directory, ("." + image_format,), overwrite=args.get("overwrite", False))
        argv += ["--output-path", str(output["stage"])]
        return self.queue_cli("sbsrender", argv, args, output)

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
        return self.queue_cli(binary, ["info", option, source], args)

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
        argv = [baker, "--inputs", ";".join(meshes), "--output_format", image_format,
                "--output_size", ",".join(str(v) for v in size), "--output_name", basename(args.get("output_name", "{scenename}_{bakername}_{udim}"))]
        if high:
            argv += ["--high_scene_paths", ";".join(high)]
        if args.get("cpu"):
            argv.append("--cpu")
        for key, value in args.get("options", {}).items():
            kind = BAKER_OPTIONS.get(key)
            if kind is None:
                raise PreconditionError("unknown_baker_option", "Option is outside the documented typed profile.", {"option": key, "available": list(BAKER_OPTIONS)})
            if kind == "path":
                encoded = self.file_path(value, exists=True)
            elif kind == "string":
                encoded = text(value, key)
            elif kind == "bool":
                if type(value) is not bool:
                    raise PreconditionError("baker_option_type", key + " requires a boolean.")
                encoded = "true" if value else "false"
            else:
                if kind == "uint" and (type(value) is not int or value < 0):
                    raise PreconditionError("baker_option_type", key + " requires a nonnegative integer.")
                encoded = numeric(value)
            argv += ["--" + key, encoded]
        output = self.cli_stage(directory, ("." + image_format,), overwrite=args.get("overwrite", False))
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
        """Run the vendor's native JSON format, preserving its path semantics."""
        self.cli_binary("substance3d_baker")
        source = self.file_path(args["input"], exists=True, suffix=".json")
        if Path(source).stat().st_size > 8 * 1024 * 1024:
            raise PreconditionError("baker_plan_size", "Native execution plan exceeds 8 MiB.")
        try:
            with Path(source).open(encoding="utf-8-sig") as stream:
                plan = json.load(stream, parse_constant=finite_json_number)
        except (ValueError, UnicodeError) as exc:
            raise PreconditionError("baker_plan_json", "Native execution plan is not valid finite UTF-8 JSON.") from exc
        if (not isinstance(plan, dict) or not isinstance(plan.get("Common"), dict)
                or not isinstance(plan.get("CommonProjection"), dict) or not isinstance(plan.get("bakers"), list) or not plan["bakers"]):
            raise PreconditionError("baker_plan_schema", "Native execution plans require Common, CommonProjection and a nonempty bakers list; use cli_baker_plan_update for older plans.")
        expected = args["expected_outputs"]
        if not isinstance(expected, list) or not 1 <= len(expected) <= 2048:
            raise PreconditionError("baker_expected_outputs", "Declare 1 to 2048 exact absolute output images from the native plan.")
        paths, before = [], {}
        for value in expected:
            path = Path(self.file_path(value, overwrite=args.get("overwrite", False))).resolve()
            if path.suffix.lower().lstrip(".") not in FORMATS or path.is_symlink():
                raise PreconditionError("baker_expected_output", "Expected outputs must be regular image paths in the adapter's supported formats.")
            if path in paths:
                raise PreconditionError("duplicate_output_path", "An expected output appears more than once.")
            paths.append(path)
            if path.exists():
                stat = path.stat()
                before[path] = (stat.st_size, stat.st_mtime_ns, file_digest(path))
        argv = ["run", "--json", source]
        if args.get("cpu"):
            argv.append("--cpu")
        if "backends" in args:
            backends = args["backends"]
            if not isinstance(backends, list) or not backends or len(set(backends)) != len(backends) or any(b not in ("SAL", "Embree", "SoRa") for b in backends):
                raise PreconditionError("baker_backends", "Choose a distinct ordered list from SAL, Embree and SoRa.")
            if args.get("cpu") and "SAL" in backends:
                raise PreconditionError("baker_backends", "The GPU SAL backend conflicts with cpu=true.")
            argv += ["--backends", ",".join(backends)]
        if "keep_meshes_in_cache" in args:
            if type(args["keep_meshes_in_cache"]) is not bool:
                raise PreconditionError("baker_cache", "keep_meshes_in_cache requires a boolean.")
            argv += ["--keep_meshes_in_cache", "true" if args["keep_meshes_in_cache"] else "false"]
        if "texture_cache_size" in args:
            size = args["texture_cache_size"]
            if type(size) is not int or not 1 <= size <= 1048576:
                raise PreconditionError("baker_cache", "texture_cache_size must be 1 to 1048576 MiB.")
            argv += ["--texture_cache_size", str(size)]
        def completed():
            files, missing, unchanged = [], [], []
            for path in paths:
                if not path.is_file() or path.is_symlink() or not path.stat().st_size:
                    missing.append(str(path))
                    continue
                stat, digest = path.stat(), file_digest(path)
                if before.get(path) == (stat.st_size, stat.st_mtime_ns, digest):
                    unchanged.append(str(path))
                files.append({"path": str(path), "bytes": stat.st_size, "sha256": digest})
            if missing or unchanged:
                raise HostError("baker_plan_outputs_unverified", "Native exit 0 did not establish every declared output as newly written.",
                                {"files_retained": files, "missing": missing, "unchanged": unchanged})
            return {"files": files, "declared_outputs_verified": True, "output_scope": "explicit_expected_outputs; native_plan_may_declare_additional_outputs"}
        details = {"path": source, "sha256": file_digest(source), "working_directory": str(Path(source).parent),
                   "output_policy": "native_plan_paths; no_rewriting_or_staging; partial_files_retained_on_failure",
                   "expected_outputs": [str(p) for p in paths]}
        return self.queue_cli("substance3d_baker", argv, args, completed=completed, cwd=Path(source).parent, details=details)
