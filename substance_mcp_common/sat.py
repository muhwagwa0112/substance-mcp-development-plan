"""Qt-free Substance Automation Toolkit (SAT) command, validation, and runner utilities.

Covers DS-03 (expected output resolution), DS-04 (lossless streaming/file collection),
DS-05 (strict finite-number & non-bool validation), DS-06 (atomic no-clobber publish),
D03 (baker plan write-set resolution & isolated rewrite), D04 (per-entry/per-output
sbsrender typed options), and D08 (host-independent SAT subprocess runner).
"""
import copy
import dataclasses
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from .artifacts import ArtifactSet, prepare_artifact_set, publish_artifact_set, verify_staged_set
from .errors import PreconditionError
from .output_spec import MaterialOutputSpec, OutputEntry

SAT_EXECUTABLES = ("sbscooker", "sbsrender", "sbsupdater", "substance3d_baker")
VALID_BIT_DEPTHS = frozenset({"8", "int8", "16", "int16", "16f", "float16", "32f", "float32"})
VALID_RENDER_FORMATS = frozenset({
    "surface", "dds", "bmp", "jpg", "jif", "jpeg", "jpe", "png", "tga", "targa",
    "tif", "tiff", "wap", "wbmp", "wbm", "psd", "psb", "hdr", "exr", "webp",
})


def strict_finite_float(raw: str) -> float:
    val = float(raw)
    if not math.isfinite(val):
        raise PreconditionError("nonfinite_json_number", f"JSON float overflowed to non-finite value: {raw}")
    return val


def strict_json_loads(text: str):
    """Parse JSON rejecting NaN/Infinity AND overflowed floats such as 1e999 (DS-05)."""
    def bad_constant(token):
        raise PreconditionError("nonfinite_json_number", f"Non-finite JSON constant rejected: {token}")
    return json.loads(text, parse_constant=bad_constant, parse_float=strict_finite_float)


def validate_finite_tree(value, path="value"):
    """Recursively ensure no NaN/Inf floats exist anywhere in a nested Python structure."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise PreconditionError("nonfinite_number", f"{path} must be a finite number.")
    elif isinstance(value, dict):
        for k, v in value.items():
            validate_finite_tree(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            validate_finite_tree(item, f"{path}[{i}]")


def format_numeric_option(value, name, *, allow_zero=True, minimum=None, maximum=None, integer_only=False) -> str:
    """Strictly validate numeric CLI options, rejecting bools and non-finite values (DS-05)."""
    if isinstance(value, bool):
        raise PreconditionError("invalid_numeric_option", f"Option {name} expects a number, not boolean {value!r}.")
    if integer_only:
        if not isinstance(value, int):
            raise PreconditionError("invalid_numeric_option", f"Option {name} expects an integer.")
    else:
        if not isinstance(value, (int, float)):
            raise PreconditionError("invalid_numeric_option", f"Option {name} expects a number.")
    if isinstance(value, float) and not math.isfinite(value):
        raise PreconditionError("nonfinite_number", f"Option {name} must be finite.")
    if not allow_zero and value == 0:
        raise PreconditionError("invalid_numeric_option", f"Option {name} must be non-zero.")
    if minimum is not None and value < minimum:
        raise PreconditionError("invalid_numeric_option", f"Option {name} must be >= {minimum}.")
    if maximum is not None and value > maximum:
        raise PreconditionError("invalid_numeric_option", f"Option {name} must be <= {maximum}.")
    return str(value)


def format_bool_option(value, name) -> str:
    if not isinstance(value, bool):
        raise PreconditionError("invalid_boolean_option", f"Option {name} expects an explicit boolean.")
    return "true" if value else "false"


def _file_fingerprint(path: Path) -> dict:
    st = path.stat()
    return {"path": str(path.resolve()), "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def discover_sat_tools(search_dirs=None) -> dict:
    """Locate installed SAT / Designer CLI binaries with binary fingerprint (DS-09/D08)."""
    candidates = []
    if search_dirs:
        candidates.extend(Path(d) for d in search_dirs if d)
    env_dir = os.environ.get("SUBSTANCE_SAT_DIR") or os.environ.get("SUBSTANCE_DESIGNER_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    if os.name == "nt":
        candidates.extend([
            Path(r"C:\Program Files\Adobe\Adobe Substance 3D Designer"),
            Path(r"C:\Program Files\Adobe\Adobe Substance 3D Automation Toolkit"),
        ])
    suffix = ".exe" if os.name == "nt" else ""
    found = {}
    for name in SAT_EXECUTABLES:
        for base in candidates:
            exe = base / (name + suffix)
            if exe.is_file():
                found[name] = _file_fingerprint(exe)
                break
    return found


def probe_sat_capabilities(executable_path, *, timeout=10.0) -> dict:
    """Probe one SAT binary's version and supported flags keyed by binary fingerprint."""
    exe = Path(executable_path).resolve()
    if not exe.is_file():
        raise PreconditionError("sat_executable_missing", "SAT executable not found: " + str(exe))
    fp = _file_fingerprint(exe)
    flags = set()
    version_text = None
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        ver = subprocess.run([str(exe), "--version"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=timeout, creationflags=creationflags)
        version_text = (ver.stdout or ver.stderr or "").strip() or None
        help_args = [str(exe), "render", "--help"] if exe.stem.lower() == "sbsrender" else [str(exe), "--help"]
        hlp = subprocess.run(help_args, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=timeout, creationflags=creationflags)
        combined = (hlp.stdout or "") + "\n" + (hlp.stderr or "")
        flags = set(re.findall(r"--[a-zA-Z0-9][a-zA-Z0-9_-]*", combined))
    except subprocess.TimeoutExpired as exc:
        raise PreconditionError("sat_probe_timeout", f"Timed out probing {exe.name}.") from exc
    return {
        "executable": str(exe),
        "fingerprint": fp,
        "version": version_text,
        "supported_flags": sorted(flags),
        "license_verified": False,
    }


def parse_sbsrender_info_stream(stream_or_text, *, encoding_errors=False) -> dict:
    """Incrementally parse full `sbsrender info` output without 1 MiB tail truncation (DS-04)."""
    if hasattr(stream_or_text, "read"):
        lines = stream_or_text
    else:
        lines = str(stream_or_text).splitlines()
    graphs = []
    current = None
    unparsed = []
    total_bytes = 0
    for raw_line in lines:
        if isinstance(raw_line, bytes):
            total_bytes += len(raw_line)
            try:
                line = raw_line.decode("utf-8")
            except UnicodeDecodeError:
                encoding_errors = True
                line = raw_line.decode("utf-8", errors="replace")
        else:
            line = raw_line
            total_bytes += len(line.encode("utf-8"))
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("GRAPH-URL "):
            current = {"graph_url": stripped[len("GRAPH-URL "):].strip(), "inputs": [], "outputs": [], "presets": []}
            graphs.append(current)
        elif stripped.startswith("INPUT ") and current is not None:
            current["inputs"].append(stripped[len("INPUT "):].strip())
        elif stripped.startswith("OUTPUT ") and current is not None:
            current["outputs"].append(stripped[len("OUTPUT "):].strip())
        elif stripped.startswith("PRESET ") and current is not None:
            current["presets"].append(stripped[len("PRESET "):].strip())
        elif stripped.startswith(("PACKAGE", "LABEL", "DESCRIPTION", "AUTHOR", "TAGS", "PHYSICAL-SIZE")):
            if current is not None:
                current.setdefault("metadata", []).append(stripped)
        else:
            unparsed.append(stripped)
    complete = (not encoding_errors) and (not unparsed or bool(graphs))
    if encoding_errors:
        complete = False
    return {
        "graphs": graphs,
        "graph_count": len(graphs),
        "total_bytes_parsed": total_bytes,
        "encoding_errors": encoding_errors,
        "unparsed_lines": unparsed[:200],
        "unparsed_count": len(unparsed),
        "inventory_complete": complete,
    }


def build_sbsrender_argv(executable, *, input_sbsar, output_path, output_name=None,
                         input_graph=None, input_graph_outputs=None, input_graph_output_usages=None,
                         output_format=None, output_bit_depth=None, output_colorspace=None,
                         set_values=None, set_entries=None, set_entry_colorspaces=None,
                         set_output_bit_depths=None, set_output_colorspaces=None,
                         set_output_formats=None, use_preset=None,
                         supported_flags=None) -> list[str]:
    """Build typed argv for `sbsrender render` with per-entry/per-output options (D04/DS-05)."""
    argv = [str(executable), "render", "--input", str(input_sbsar), "--output-path", str(output_path)]
    allowed = set(supported_flags) if supported_flags is not None else None

    def require_flag(flag):
        if allowed is not None and flag not in allowed:
            raise PreconditionError("sat_flag_unsupported", f"Installed sbsrender does not support {flag}.")

    if output_name is not None:
        argv.extend(["--output-name", str(output_name)])
    if input_graph is not None:
        argv.extend(["--input-graph", str(input_graph)])
    for out_id in (input_graph_outputs or ()):
        argv.extend(["--input-graph-output", str(out_id)])
    for usage in (input_graph_output_usages or ()):
        argv.extend(["--input-graph-output-usage", str(usage)])
    if output_format is not None:
        fmt = str(output_format).lower()
        if fmt not in VALID_RENDER_FORMATS:
            raise PreconditionError("invalid_output_format", f"Unsupported sbsrender output format: {fmt}")
        argv.extend(["--output-format", fmt])
    if output_bit_depth is not None:
        bd = str(output_bit_depth).lower()
        if bd not in VALID_BIT_DEPTHS:
            raise PreconditionError("invalid_bit_depth", f"Unsupported sbsrender bit depth: {bd}")
        argv.extend(["--output-bit-depth", bd])
    if output_colorspace is not None:
        argv.extend(["--output-colorspace", str(output_colorspace)])
    if use_preset is not None:
        argv.extend(["--use-preset", str(use_preset)])
    for key, val in (set_values or {}).items():
        if isinstance(val, (list, tuple)):
            formatted = ",".join(format_numeric_option(v, f"set_values.{key}[{i}]") for i, v in enumerate(val))
        else:
            formatted = format_numeric_option(val, f"set_values.{key}")
        argv.extend(["--set-value", f"{key}@{formatted}"])
    for key, path in (set_entries or {}).items():
        argv.extend(["--set-entry", f"{key}@{path}"])
    for key, cs in (set_entry_colorspaces or {}).items():
        require_flag("--set-entry-colorspace")
        argv.extend(["--set-entry-colorspace", f"{key}@{cs}"])
    for key, bd in (set_output_bit_depths or {}).items():
        require_flag("--set-output-bit-depth")
        norm = str(bd).lower()
        if norm not in VALID_BIT_DEPTHS:
            raise PreconditionError("invalid_bit_depth", f"Unsupported output bit depth for {key}: {bd}")
        argv.extend(["--set-output-bit-depth", f"{key}@{norm}"])
    for key, cs in (set_output_colorspaces or {}).items():
        require_flag("--set-output-colorspace")
        argv.extend(["--set-output-colorspace", f"{key}@{cs}"])
    for key, fmt in (set_output_formats or {}).items():
        require_flag("--set-output-format")
        norm = str(fmt).lower()
        if norm not in VALID_RENDER_FORMATS:
            raise PreconditionError("invalid_output_format", f"Unsupported output format for {key}: {fmt}")
        argv.extend(["--set-output-format", f"{key}@{norm}"])
    return argv


def resolve_render_expected_outputs(*, input_sbsar, graph_url, outputs, output_name=None,
                                    default_format="png", per_output_formats=None,
                                    per_output_bit_depths=None, per_output_colorspaces=None,
                                    default_colorspace=None) -> MaterialOutputSpec:
    """Resolve deterministic expected render outputs and detect template collisions (DS-03)."""
    input_stem = Path(input_sbsar).stem
    template = output_name or "{inputName}_{inputGraphUrl}_{outputNodeName}"
    clean_graph = str(graph_url).replace("pkg://", "").strip("/").replace("/", "_")
    per_fmt = {k: str(v).lower() for k, v in (per_output_formats or {}).items()}
    per_bd = {k: str(v).lower() for k, v in (per_output_bit_depths or {}).items()}
    per_cs = dict(per_output_colorspaces or {})

    entries = []
    seen_names = set()
    for out in outputs:
        if isinstance(out, str):
            out_id, usage = out, None
        else:
            out_id = out["id"]
            usage = out.get("usage")
        fmt = per_fmt.get(out_id, str(default_format).lower())
        cs = per_cs.get(out_id, default_colorspace or "")
        rendered = (
            template
            .replace("{inputName}", input_stem)
            .replace("{inputGraphUrl}", clean_graph)
            .replace("{outputNodeName}", out_id)
            .replace("{colorspace}", cs)
        )
        if not rendered.lower().endswith("." + fmt):
            rendered = f"{rendered}.{fmt}"
        fold = rendered.casefold()
        if fold in seen_names:
            raise PreconditionError(
                "render_output_name_collision",
                f"Render template produces duplicate filename '{rendered}' across outputs.",
                {"filename": rendered, "output_id": out_id},
            )
        seen_names.add(fold)
        bd_raw = per_bd.get(out_id)
        bit_depth = {"8": 8, "int8": 8, "16": 16, "int16": 16, "16f": 16, "float16": 16, "32f": 32, "float32": 32}.get(bd_raw)
        entries.append(OutputEntry(
            key=f"{clean_graph}:{out_id}",
            relative_path=rendered,
            required=True,
            bit_depth=bit_depth,
            usage=usage,
            color_space=cs or None,
            file_format=fmt,
        ))
    if not entries:
        raise PreconditionError("no_expected_outputs", "Resolved expected render output set is empty.")
    return MaterialOutputSpec(entries=tuple(entries), product="designer")


def resolve_baker_write_set(plan_path, *, stage_dir=None, output_root=None) -> dict:
    """Resolve every file written by a Substance Baker JSON plan and produce an isolated staged copy (D03/DS-05).

    Never mutates the caller's original plan file. Rejects unresolvable templates or
    unsupported schema structures rather than executing blindly.
    """
    plan_file = Path(plan_path).expanduser().resolve()
    if not plan_file.is_file():
        raise PreconditionError("baker_plan_missing", "Baker plan JSON does not exist: " + str(plan_file))
    raw_bytes = plan_file.read_bytes()
    plan_digest = hashlib.sha256(raw_bytes).hexdigest()
    plan = strict_json_loads(raw_bytes.decode("utf-8"))
    validate_finite_tree(plan, "plan")
    if not isinstance(plan, dict) or not isinstance(plan.get("bakers"), list) or not plan["bakers"]:
        raise PreconditionError("unresolved_baker_write_set", "Baker plan must be an object with a non-empty 'bakers' list.")

    plan_dir = plan_file.parent
    global_params = dict(plan.get("global") or {})
    rewritten = copy.deepcopy(plan)

    def _absolutize_input(value):
        if isinstance(value, str) and value:
            p = Path(value)
            if not p.is_absolute():
                return str((plan_dir / p).resolve())
        return value

    # Preserve relative input mesh / cage / map semantics when running from staged copy.
    for key in ("inputs", "highdef-mesh", "highdef_mesh", "cage-mesh", "cage_mesh", "input"):
        if key in rewritten.get("global", {}):
            val = rewritten["global"][key]
            if isinstance(val, list):
                rewritten["global"][key] = [_absolutize_input(v) for v in val]
            else:
                rewritten["global"][key] = _absolutize_input(val)
    if isinstance(rewritten.get("inputs"), list):
        rewritten["inputs"] = [_absolutize_input(v) for v in rewritten["inputs"]]

    base_out_dir = Path(output_root).resolve() if output_root else (
        Path(global_params["output-path"]).resolve() if isinstance(global_params.get("output-path"), str)
        and Path(global_params["output-path"]).is_absolute() else (plan_dir / str(global_params.get("output-path", "."))).resolve()
    )
    resolved_outputs = []
    seen_targets = set()
    for idx, baker in enumerate(rewritten["bakers"]):
        if not isinstance(baker, dict):
            raise PreconditionError("unresolved_baker_write_set", f"Baker entry {idx} is not an object.")
        params = baker.get("parameters") if isinstance(baker.get("parameters"), dict) else baker
        baker_id = baker.get("identifier") or baker.get("name") or f"baker_{idx}"
        out_name = params.get("output-name") or global_params.get("output-name")
        out_fmt = (params.get("output-format") or global_params.get("output-format") or "png").lstrip(".").lower()
        out_path_raw = params.get("output-path") or global_params.get("output-path")
        if not isinstance(out_name, str) or not out_name.strip():
            raise PreconditionError(
                "unresolved_baker_write_set",
                f"Baker {baker_id} does not declare a concrete output-name; refusing blind execution.",
            )
        # Reject unknown dynamic template placeholders that cannot be deterministically expanded.
        tokens = set(re.findall(r"\{[^}]+\}", out_name))
        known_tokens = {"{bakerName}", "{meshName}", "{udim}"}
        unknown_tokens = tokens - known_tokens
        if unknown_tokens:
            raise PreconditionError(
                "unresolved_baker_write_set",
                f"Baker {baker_id} uses unresolvable output template placeholders: {sorted(unknown_tokens)}",
                {"baker": baker_id, "unknown_placeholders": sorted(unknown_tokens)},
            )
        udims = params.get("udims") or global_params.get("udims") or [None]
        if "{udim}" in out_name and udims == [None]:
            raise PreconditionError(
                "unresolved_baker_write_set",
                f"Baker {baker_id} uses {{udim}} without explicit udims list.",
            )
        mesh_ref = params.get("inputs") or global_params.get("inputs") or rewritten.get("inputs")
        mesh_name = Path(mesh_ref[0]).stem if isinstance(mesh_ref, list) and mesh_ref else (
            Path(mesh_ref).stem if isinstance(mesh_ref, str) else "mesh"
        )
        if out_path_raw is not None:
            cand_dir = Path(out_path_raw)
            dest_dir = cand_dir.resolve() if cand_dir.is_absolute() else (plan_dir / cand_dir).resolve()
        else:
            dest_dir = base_out_dir
        for udim in udims:
            expanded = (
                out_name
                .replace("{bakerName}", str(baker_id))
                .replace("{meshName}", mesh_name)
                .replace("{udim}", str(udim) if udim is not None else "")
            )
            if not expanded.lower().endswith("." + out_fmt):
                expanded = f"{expanded}.{out_fmt}"
            dest_file = (dest_dir / expanded).resolve()
            if not dest_file.is_relative_to(base_out_dir):
                raise PreconditionError(
                    "baker_output_path_escape",
                    f"Baker {baker_id} writes outside allowed output root: {dest_file}",
                )
            key = os.path.normcase(str(dest_file))
            if key in seen_targets:
                raise PreconditionError(
                    "baker_output_collision",
                    f"Multiple baker entries write to the same file: {dest_file}",
                )
            seen_targets.add(key)
            resolved_outputs.append({
                "baker": baker_id,
                "relative_path": dest_file.relative_to(base_out_dir).as_posix(),
                "destination": str(dest_file),
                "file_format": out_fmt,
                "udim": udim,
            })
        if stage_dir is not None:
            rel_sub = dest_dir.relative_to(base_out_dir)
            staged_target_dir = (Path(stage_dir).resolve() / rel_sub).resolve()
            staged_target_dir.mkdir(parents=True, exist_ok=True)
            params["output-path"] = str(staged_target_dir)

    if stage_dir is not None and "global" in rewritten:
        rewritten["global"]["output-path"] = str(Path(stage_dir).resolve())

    rewritten_bytes = json.dumps(rewritten, ensure_ascii=False, indent=2).encode("utf-8")
    return {
        "source_plan_path": str(plan_file),
        "source_plan_sha256": plan_digest,
        "output_root": str(base_out_dir),
        "expected_outputs": resolved_outputs,
        "rewritten_plan": rewritten,
        "rewritten_plan_sha256": hashlib.sha256(rewritten_bytes).hexdigest(),
    }


@dataclasses.dataclass
class SatCommand:
    kind: str
    executable: str
    argv: list[str]
    cwd: str | None = None
    plan_digest: str | None = None


@dataclasses.dataclass
class SatReceipt:
    kind: str
    status: str  # succeeded | failed | cancelled | timeout | outcome_unknown
    exit_code: int | None
    argv: list[str]
    stdout_path: str | None
    stderr_path: str | None
    stdout_bytes: int
    stderr_bytes: int
    stdout_truncated: bool
    duration_seconds: float
    comparison: dict | None = None
    publish_receipt: dict | None = None
    error: dict | None = None


def run_sat(command: SatCommand, *, cancellation: threading.Event | None = None,
            deadline_seconds: float = 300.0, cancel_grace_seconds: float = 5.0,
            artifact_set: ArtifactSet | None = None, spec: MaterialOutputSpec | None = None,
            max_log_bytes: int = 32 * 1024 * 1024) -> SatReceipt:
    """Execute a SAT subprocess directly without Qt/Designer, collecting lossless logs (D08/DS-04/DS-09)."""
    started = time.monotonic()
    deadline = started + deadline_seconds
    # Keep SAT log files OUTSIDE artifact_set.stage_dir so verify_staged_set never sees logs as unexpected outputs.
    log_dir = Path(tempfile.mkdtemp(prefix="substance-sat-log-"))
    log_dir.mkdir(parents=True, exist_ok=True)
    stdout_path = log_dir / ".sat-stdout.log"
    stderr_path = log_dir / ".sat-stderr.log"

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with stdout_path.open("wb") as out_f, stderr_path.open("wb") as err_f:
        proc = subprocess.Popen(
            command.argv,
            cwd=command.cwd,
            stdout=out_f,
            stderr=err_f,
            creationflags=creationflags,
        )
        status = "succeeded"
        error = None
        while proc.poll() is None:
            now = time.monotonic()
            if cancellation is not None and cancellation.is_set():
                status = "cancelled"
                error = {"code": "sat_cancelled", "message": "SAT child process was cancelled."}
                proc.terminate()
                try:
                    proc.wait(timeout=cancel_grace_seconds)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                break
            if now >= deadline:
                status = "timeout"
                error = {"code": "sat_timeout", "message": f"SAT process exceeded {deadline_seconds}s deadline."}
                proc.terminate()
                try:
                    proc.wait(timeout=cancel_grace_seconds)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                break
            time.sleep(0.05)
        exit_code = proc.returncode

    duration = time.monotonic() - started
    out_bytes = stdout_path.stat().st_size if stdout_path.is_file() else 0
    err_bytes = stderr_path.stat().st_size if stderr_path.is_file() else 0
    truncated = out_bytes > max_log_bytes

    if status == "succeeded" and exit_code != 0:
        status = "failed"
        error = {"code": "sat_nonzero_exit", "message": f"SAT exited with code {exit_code}."}

    comparison_dict = None
    publish_dict = None
    if status == "succeeded" and artifact_set is not None:
        comp = verify_staged_set(artifact_set, spec=spec)
        comparison_dict = dataclasses.asdict(comp)
        if not comp.matched:
            status = "failed"
            error = {
                "code": "sat_output_mismatch",
                "message": "Staged SAT outputs did not match expected specification; destination untouched.",
                "data": {
                    "missing_required": list(comp.missing_required),
                    "unexpected": list(comp.unexpected),
                    "spec_mismatches": list(comp.spec_mismatches),
                },
            }
        else:
            pub = publish_artifact_set(artifact_set)
            publish_dict = dataclasses.asdict(pub)
            if pub.status != "published":
                status = "failed"
                error = {"code": "sat_publish_failed", "message": "Failed to publish verified SAT outputs.", "data": pub.errors}

    return SatReceipt(
        kind=command.kind,
        status=status,
        exit_code=exit_code,
        argv=list(command.argv),
        stdout_path=str(stdout_path) if stdout_path.is_file() else None,
        stderr_path=str(stderr_path) if stderr_path.is_file() else None,
        stdout_bytes=out_bytes,
        stderr_bytes=err_bytes,
        stdout_truncated=truncated,
        duration_seconds=duration,
        comparison=comparison_dict,
        publish_receipt=publish_dict,
        error=error,
    )
