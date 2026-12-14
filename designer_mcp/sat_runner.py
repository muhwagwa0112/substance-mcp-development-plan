"""Standalone Qt-free, Designer-free Substance Automation Toolkit (SAT) runner (D08).

Shares `substance_mcp_common.sat`, `substance_mcp_common.artifacts`, and
`designer_mcp_contract.sat_plans` with the Designer host bridge so command argv,
strict option validation, baker write-set isolation, lossless info collection,
and atomic no-clobber publication behave identically without importing Qt or `sd`.
"""
import dataclasses
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading

from designer_mcp_contract.sat_plans import (
    BAKERS,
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
    ArtifactSet,
    prepare_artifact_set,
    publish_artifact_set,
    verify_staged_set,
)
from substance_mcp_common.errors import PreconditionError
from substance_mcp_common.output_spec import MaterialOutputSpec, OutputEntry
from substance_mcp_common.sat import (
    SatCommand,
    SatReceipt,
    discover_sat_tools,
    probe_sat_capabilities,
    run_sat as _common_run_sat,
)

_PROBE_CACHE: dict[tuple[str, int, int], dict] = {}


def resolve_executable(binary: str, *, executable: str | None = None, search_dirs=None) -> str:
    """Resolve an installed SAT executable without guessing or inventing licenses."""
    if executable is not None:
        p = Path(executable).expanduser().resolve()
        if not p.is_file():
            raise PreconditionError("sat_executable_missing", f"SAT executable not found: {p}")
        return str(p)
    found = discover_sat_tools(search_dirs=search_dirs)
    entry = found.get(binary)
    if entry is None:
        raise PreconditionError(
            "sat_executable_missing",
            f"SAT executable '{binary}' was not found; fall back to Designer host path if available.",
            {"binary": binary},
        )
    return entry["path"]


def probe_tool(binary: str, *, executable: str | None = None, search_dirs=None, timeout: float = 10.0) -> dict:
    """Fingerprint-cached capability probe for a SAT binary (DS-09/D08)."""
    exe = Path(resolve_executable(binary, executable=executable, search_dirs=search_dirs))
    st = exe.stat()
    cache_key = (str(exe), st.st_size, st.st_mtime_ns)
    if cache_key in _PROBE_CACHE:
        return dict(_PROBE_CACHE[cache_key])
    caps = probe_sat_capabilities(exe, timeout=timeout)
    _PROBE_CACHE[cache_key] = caps
    return dict(caps)


def _format_aliases(aliases: dict | None) -> list[str]:
    result = []
    if aliases is None:
        return result
    if not isinstance(aliases, dict):
        raise PreconditionError("cli_aliases", "Aliases must map names to absolute directories.")
    for name, value in aliases.items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name):
            raise PreconditionError("cli_alias_name", "Invalid alias name.")
        p = Path(text_arg(value, f"aliases.{name}"))
        if not p.is_absolute() or not p.is_dir():
            raise PreconditionError("output_directory", f"Alias '{name}' must point to an existing absolute directory.")
        result.extend(["--alias", f"{name}://{p.resolve()}"])
    return result


def build_sat_command(kind: str, resolved_spec: dict, capabilities: dict | None = None) -> SatCommand:
    """Build a typed, shell-free `SatCommand` matching host CLIJobs semantics (D08).

    Supported kinds:
    - "render": sbsrender render
    - "cook": sbscooker
    - "update": sbsupdater
    - "info": sbsrender info / substance3d_baker info
    - "bake": substance3d_baker <baker>
    - "baker_run": substance3d_baker run --json <staged_plan>
    - "baker_plan_update": substance3d_baker update
    """
    supported_flags = None
    if isinstance(capabilities, dict) and "supported_flags" in capabilities:
        supported_flags = capabilities["supported_flags"]
    executable = resolved_spec.get("executable") or (capabilities.get("executable") if isinstance(capabilities, dict) else None)
    if not executable:
        binary_for_kind = {
            "render": "sbsrender",
            "cook": "sbscooker",
            "update": "sbsupdater",
            "info": resolved_spec.get("binary", "sbsrender"),
            "bake": "substance3d_baker",
            "baker_run": "substance3d_baker",
            "baker_plan_update": "substance3d_baker",
        }.get(kind)
        if binary_for_kind is None:
            raise PreconditionError("sat_command_kind", f"Unsupported SAT command kind: {kind}")
        executable = resolve_executable(binary_for_kind, search_dirs=resolved_spec.get("search_dirs"))

    if kind == "render":
        argv = build_designer_render_argv(
            executable,
            input_sbsar=str(Path(resolved_spec["input"]).resolve()),
            output_path=str(Path(resolved_spec["output_path"]).resolve()),
            output_name=resolved_spec.get("output_name"),
            graph=resolved_spec.get("graph"),
            outputs=resolved_spec.get("outputs"),
            usages=resolved_spec.get("usages"),
            preset=resolved_spec.get("preset"),
            image_format=resolved_spec.get("format", "png"),
            bit_depth=resolved_spec.get("bit_depth"),
            color_space=resolved_spec.get("color_space"),
            engine=resolved_spec.get("engine"),
            values=resolved_spec.get("values"),
            textures=resolved_spec.get("textures"),
            set_entry_colorspaces=resolved_spec.get("set_entry_colorspaces"),
            set_output_bit_depths=resolved_spec.get("set_output_bit_depths"),
            set_output_colorspaces=resolved_spec.get("set_output_colorspaces"),
            set_output_formats=resolved_spec.get("set_output_formats"),
            supported_flags=supported_flags,
        )
        return SatCommand(kind="render", executable=executable, argv=argv, cwd=resolved_spec.get("cwd"))

    if kind == "cook":
        argv = [
            executable,
            "--inputs", str(Path(resolved_spec["input"]).resolve()),
            "--output-path", str(Path(resolved_spec["output_path"]).resolve()),
            "--output-name", basename_arg(resolved_spec["output_name"]),
        ] + _format_aliases(resolved_spec.get("aliases"))
        if "compression" in resolved_spec and resolved_spec["compression"] is not None:
            comp = resolved_spec["compression"]
            if comp not in ("Auto", "Best", "NoCompression"):
                raise PreconditionError("cli_compression", f"Unsupported compression mode: {comp}")
            argv.extend(["--compression-mode", {"Auto": "0", "Best": "1", "NoCompression": "2"}[comp]])
        if resolved_spec.get("icon"):
            argv.append("--enable-icons")
        return SatCommand(kind="cook", executable=executable, argv=argv, cwd=resolved_spec.get("cwd"))

    if kind == "update":
        argv = [
            executable,
            "--inputs", str(Path(resolved_spec["input"]).resolve()),
            "--output-path", str(Path(resolved_spec["output_path"]).resolve()),
            "--output-name", basename_arg(resolved_spec["output_name"]),
        ] + _format_aliases(resolved_spec.get("aliases"))
        if resolved_spec.get("no_dependencies"):
            argv.append("--no-dependency")
        return SatCommand(kind="update", executable=executable, argv=argv, cwd=resolved_spec.get("cwd"))

    if kind == "info":
        binary = resolved_spec.get("binary", "sbsrender")
        if binary not in ("sbsrender", "substance3d_baker"):
            raise PreconditionError("cli_binary", "info supports only sbsrender or substance3d_baker.")
        option = "--input" if binary == "sbsrender" else "--inputs"
        argv = [executable, "info", option, str(Path(resolved_spec["input"]).resolve())]
        return SatCommand(kind="info", executable=executable, argv=argv, cwd=resolved_spec.get("cwd"))

    if kind == "bake":
        baker = resolved_spec["baker"]
        if baker not in BAKERS:
            raise PreconditionError("baker_unavailable", "Choose a baker from the documented adapter profile.")
        meshes = [str(Path(m).resolve()) for m in resolved_spec["meshes"]]
        if not meshes or any(";" in m for m in meshes):
            raise PreconditionError("baker_meshes", "Use nonempty mesh paths without semicolons.")
        high = [str(Path(m).resolve()) for m in resolved_spec.get("high_meshes", ())]
        if any(";" in m for m in high):
            raise PreconditionError("baker_meshes", "High mesh paths cannot contain semicolons.")
        size = resolved_spec.get("size", [2048, 2048])
        if not isinstance(size, list) or len(size) != 2 or any(type(v) is not int or not 1 <= v <= 32768 for v in size):
            raise PreconditionError("baker_size", "Use two positive pixel dimensions up to 32768.")
        image_format = resolved_spec.get("format", "png")
        if image_format not in FORMATS:
            raise PreconditionError("cli_format", "Unsupported image format.")
        argv = [
            executable, baker,
            "--inputs", ";".join(meshes),
            "--output_format", image_format,
            "--output_size", ",".join(str(v) for v in size),
            "--output_name", basename_arg(resolved_spec.get("output_name", "{scenename}_{bakername}_{udim}")),
            "--output_path", str(Path(resolved_spec["output_path"]).resolve()),
        ]
        if high:
            argv.extend(["--high_scene_paths", ";".join(high)])
        if resolved_spec.get("cpu"):
            argv.append("--cpu")
        for key, value in (resolved_spec.get("options") or {}).items():
            encoded = validate_baker_option(key, value)
            argv.extend(["--" + key, encoded])
        return SatCommand(kind="bake", executable=executable, argv=argv, cwd=resolved_spec.get("cwd"))

    if kind == "baker_run":
        plan_json = str(Path(resolved_spec["staged_plan_path"]).resolve())
        argv = [executable, "run", "--json", plan_json]
        if resolved_spec.get("cpu"):
            argv.append("--cpu")
        if resolved_spec.get("backends") is not None:
            backends = resolved_spec["backends"]
            if not isinstance(backends, list) or not backends or len(set(backends)) != len(backends) or any(b not in ("SAL", "Embree", "SoRa") for b in backends):
                raise PreconditionError("baker_backends", "Choose a distinct ordered list from SAL, Embree and SoRa.")
            if resolved_spec.get("cpu") and "SAL" in backends:
                raise PreconditionError("baker_backends", "The GPU SAL backend conflicts with cpu=true.")
            argv.extend(["--backends", ",".join(backends)])
        if resolved_spec.get("keep_meshes_in_cache") is not None:
            if type(resolved_spec["keep_meshes_in_cache"]) is not bool:
                raise PreconditionError("baker_cache", "keep_meshes_in_cache requires a boolean.")
            argv.extend(["--keep_meshes_in_cache", "true" if resolved_spec["keep_meshes_in_cache"] else "false"])
        if resolved_spec.get("texture_cache_size") is not None:
            cs = resolved_spec["texture_cache_size"]
            if type(cs) is not int or not 1 <= cs <= 1048576:
                raise PreconditionError("baker_cache", "texture_cache_size must be 1 to 1048576 MiB.")
            argv.extend(["--texture_cache_size", str(cs)])
        return SatCommand(
            kind="baker_run",
            executable=executable,
            argv=argv,
            cwd=resolved_spec.get("cwd"),
            plan_digest=resolved_spec.get("plan_digest"),
        )

    if kind == "baker_plan_update":
        argv = [
            executable, "update",
            "--input", str(Path(resolved_spec["input"]).resolve()),
            "--output", str(Path(resolved_spec["output"]).resolve()),
        ]
        return SatCommand(kind="baker_plan_update", executable=executable, argv=argv, cwd=resolved_spec.get("cwd"))

    raise PreconditionError("sat_command_kind", f"Unsupported SAT command kind: {kind}")


def run_sat(
    command: SatCommand,
    *,
    cancellation: threading.Event | None = None,
    deadline_seconds: float = 300.0,
    cancel_grace_seconds: float = 5.0,
    artifact_set: ArtifactSet | None = None,
    spec: MaterialOutputSpec | None = None,
    max_log_bytes: int = 32 * 1024 * 1024,
) -> SatReceipt:
    """Execute a `SatCommand` with isolated log files, strict stage verification, and atomic publish (D08)."""
    # Pass artifact_set=None to common run_sat so .sat-stdout.log/.sat-stderr.log live
    # in a separate temp log dir and never contaminate stage_dir during verify_staged_set.
    receipt = _common_run_sat(
        command,
        cancellation=cancellation,
        deadline_seconds=deadline_seconds,
        cancel_grace_seconds=cancel_grace_seconds,
        artifact_set=None,
        spec=None,
        max_log_bytes=max_log_bytes,
    )
    if receipt.status == "succeeded" and artifact_set is not None:
        comp = verify_staged_set(artifact_set, spec=spec, reader=sat_artifact_reader)
        receipt.comparison = dataclasses.asdict(comp)
        if not comp.matched:
            receipt.status = "failed"
            receipt.error = {
                "code": "sat_output_mismatch",
                "message": "Staged SAT outputs did not match expected specification; destination untouched.",
                "data": {
                    "missing_required": list(comp.missing_required),
                    "unexpected": list(comp.unexpected),
                    "collisions": list(comp.collisions),
                    "spec_mismatches": list(comp.spec_mismatches),
                    "staging_dir": str(artifact_set.stage_dir),
                },
            }
        else:
            pub = publish_artifact_set(artifact_set, rollback_on_failure=True)
            receipt.publish_receipt = dataclasses.asdict(pub)
            if pub.status != "published":
                receipt.status = "failed"
                receipt.error = {
                    "code": "sat_publish_failed",
                    "message": "Failed to atomically publish verified SAT outputs.",
                    "data": {"errors": pub.errors, "retained": pub.retained, "staged": pub.staged},
                }
    return receipt


def run_render(
    *,
    input_sbsar,
    output_dir,
    outputs,
    graph: str = "",
    output_name: str | None = None,
    image_format: str = "png",
    bit_depth: str | None = None,
    color_space: str | None = None,
    engine: str | None = None,
    values: dict | None = None,
    textures: dict | None = None,
    set_entry_colorspaces: dict | None = None,
    set_output_bit_depths: dict | None = None,
    set_output_colorspaces: dict | None = None,
    set_output_formats: dict | None = None,
    preset: str | None = None,
    overwrite: bool = False,
    executable: str | None = None,
    capabilities: dict | None = None,
    search_dirs=None,
    cancellation: threading.Event | None = None,
    deadline_seconds: float = 300.0,
) -> SatReceipt:
    """Standalone Qt-free `sbsrender render` with pre-computed spec verification and atomic publish."""
    src = Path(input_sbsar).expanduser().resolve()
    if not src.is_file() or src.suffix.lower() != ".sbsar":
        raise PreconditionError("file_missing", "input_sbsar must be an existing .sbsar file: " + str(src))
    out_dir = Path(output_dir).expanduser().resolve()
    if not out_dir.is_dir():
        raise PreconditionError("output_directory", "output_dir must be an existing directory: " + str(out_dir))

    spec = resolve_render_expected_outputs(
        input_sbsar=str(src),
        graph_url=graph,
        outputs=outputs,
        output_name=output_name,
        default_format=image_format,
        per_output_formats=set_output_formats,
        per_output_bit_depths=set_output_bit_depths,
        per_output_colorspaces=set_output_colorspaces,
        default_colorspace=color_space,
    )
    artifact_set = prepare_artifact_set(out_dir, spec.entries, overwrite=overwrite, spec=spec)
    cmd = build_sat_command(
        "render",
        {
            "executable": executable,
            "search_dirs": search_dirs,
            "input": str(src),
            "output_path": str(artifact_set.stage_dir),
            "output_name": output_name,
            "graph": graph or None,
            "outputs": [o["id"] if isinstance(o, dict) else o for o in outputs],
            "format": image_format,
            "bit_depth": bit_depth,
            "color_space": color_space,
            "engine": engine,
            "values": values,
            "textures": textures,
            "set_entry_colorspaces": set_entry_colorspaces,
            "set_output_bit_depths": set_output_bit_depths,
            "set_output_colorspaces": set_output_colorspaces,
            "set_output_formats": set_output_formats,
            "preset": preset,
            "cwd": str(artifact_set.stage_dir),
        },
        capabilities=capabilities,
    )
    return run_sat(
        cmd,
        cancellation=cancellation,
        deadline_seconds=deadline_seconds,
        artifact_set=artifact_set,
        spec=spec,
    )


def run_cook(
    *,
    input_sbs,
    output_sbsar,
    aliases: dict | None = None,
    compression: str | None = None,
    icon: bool = False,
    overwrite: bool = False,
    executable: str | None = None,
    capabilities: dict | None = None,
    search_dirs=None,
    cancellation: threading.Event | None = None,
    deadline_seconds: float = 300.0,
) -> SatReceipt:
    """Standalone Qt-free `sbscooker` with staged verification and atomic publish."""
    src = Path(input_sbs).expanduser().resolve()
    if not src.is_file() or src.suffix.lower() != ".sbs":
        raise PreconditionError("file_missing", "input_sbs must be an existing .sbs file: " + str(src))
    dst = Path(output_sbsar).expanduser().resolve()
    if dst.suffix.lower() != ".sbsar":
        raise PreconditionError("invalid_extension", "output_sbsar must end with .sbsar")
    if not dst.parent.is_dir():
        raise PreconditionError("directory_missing", "Parent directory of output_sbsar must exist.")

    spec = MaterialOutputSpec(
        entries=(OutputEntry(key=dst.name, relative_path=dst.name, required=True, file_format="sbsar"),),
        product="designer",
    )
    artifact_set = prepare_artifact_set(dst.parent, spec.entries, overwrite=overwrite, spec=spec)
    cmd = build_sat_command(
        "cook",
        {
            "executable": executable,
            "search_dirs": search_dirs,
            "input": str(src),
            "output_path": str(artifact_set.stage_dir),
            "output_name": dst.stem,
            "aliases": aliases,
            "compression": compression,
            "icon": icon,
            "cwd": str(artifact_set.stage_dir),
        },
        capabilities=capabilities,
    )
    return run_sat(
        cmd,
        cancellation=cancellation,
        deadline_seconds=deadline_seconds,
        artifact_set=artifact_set,
        spec=spec,
    )


def run_baker(
    *,
    plan_path=None,
    expected_outputs: list[str] | None = None,
    baker: str | None = None,
    meshes: list[str] | None = None,
    high_meshes: list[str] | None = None,
    output_dir=None,
    output_name: str | None = None,
    image_format: str = "png",
    size: list[int] | None = None,
    cpu: bool = False,
    backends: list[str] | None = None,
    keep_meshes_in_cache: bool | None = None,
    texture_cache_size: int | None = None,
    options: dict | None = None,
    overwrite: bool = False,
    executable: str | None = None,
    capabilities: dict | None = None,
    search_dirs=None,
    cancellation: threading.Event | None = None,
    deadline_seconds: float = 600.0,
) -> SatReceipt:
    """Standalone Qt-free `substance3d_baker` supporting isolated JSON plans (D03) or direct bakes."""
    if plan_path is not None:
        src = Path(plan_path).expanduser().resolve()
        preflight = resolve_designer_baker_plan(src, stage_dir=None, output_root=output_dir)
        out_root = Path(preflight["output_root"]).resolve()
        if not out_root.is_dir():
            raise PreconditionError("output_directory", "Resolved baker output root does not exist: " + str(out_root))
        if expected_outputs is not None:
            plan_set = {os.path.normcase(str(Path(i["destination"]).resolve())) for i in preflight["expected_outputs"]}
            caller_set = {os.path.normcase(str(Path(p).resolve())) for p in expected_outputs}
            if plan_set != caller_set:
                raise PreconditionError(
                    "baker_expected_outputs_mismatch",
                    "expected_outputs does not match resolved baker plan write set.",
                    {
                        "plan_write_set": [i["destination"] for i in preflight["expected_outputs"]],
                        "caller_expected": [str(Path(p).resolve()) for p in expected_outputs],
                    },
                )
        spec = build_baker_output_spec(preflight)
        artifact_set = prepare_artifact_set(out_root, spec.entries, overwrite=overwrite, spec=spec)
        plan_temp_dir = Path(tempfile.mkdtemp(prefix=".sat-baker-plan-"))
        try:
            staged = resolve_designer_baker_plan(src, stage_dir=artifact_set.stage_dir, output_root=out_root)
            staged_file = plan_temp_dir / "staged_plan.json"
            staged_bytes = json.dumps(staged["rewritten_plan"], ensure_ascii=False, indent=2).encode("utf-8")
            staged_file.write_bytes(staged_bytes)
            cmd = build_sat_command(
                "baker_run",
                {
                    "executable": executable,
                    "search_dirs": search_dirs,
                    "staged_plan_path": str(staged_file),
                    "cpu": cpu,
                    "backends": backends,
                    "keep_meshes_in_cache": keep_meshes_in_cache,
                    "texture_cache_size": texture_cache_size,
                    "cwd": str(src.parent),
                    "plan_digest": hashlib.sha256(staged_bytes).hexdigest(),
                },
                capabilities=capabilities,
            )
            return run_sat(
                cmd,
                cancellation=cancellation,
                deadline_seconds=deadline_seconds,
                artifact_set=artifact_set,
                spec=spec,
            )
        finally:
            shutil.rmtree(plan_temp_dir, ignore_errors=True)

    # Direct single-baker invocation
    if not baker or not meshes or not output_dir:
        raise PreconditionError("baker_arguments", "Supply either plan_path, or baker + meshes + output_dir.")
    out_dir = Path(output_dir).expanduser().resolve()
    if not out_dir.is_dir():
        raise PreconditionError("output_directory", "output_dir must exist: " + str(out_dir))
    resolved_size = size or [2048, 2048]
    out_template = output_name or "{scenename}_{bakername}_{udim}"
    expected_entries = []
    if len(meshes) == 1:
        udim_val = (options or {}).get("udim")
        if "{udim}" not in out_template.lower() or udim_val is not None:
            scene = Path(meshes[0]).stem
            expanded = (
                out_template
                .replace("{scenename}", scene)
                .replace("{bakername}", baker)
                .replace("{udim}", str(udim_val) if udim_val is not None else "")
            )
            if not re.search(r"\{[^}]+\}", expanded):
                if not expanded.lower().endswith("." + image_format):
                    expanded = f"{expanded}.{image_format}"
                expected_entries.append(OutputEntry(
                    key=f"{baker}:{expanded}",
                    relative_path=expanded,
                    required=True,
                    width=resolved_size[0],
                    height=resolved_size[1],
                    file_format=image_format,
                    udim=udim_val,
                ))
    spec = MaterialOutputSpec(entries=tuple(expected_entries), product="designer") if expected_entries else None
    artifact_set = prepare_artifact_set(out_dir, spec.entries if spec else [], overwrite=overwrite, spec=spec) if spec else None
    stage_dir = artifact_set.stage_dir if artifact_set is not None else Path(tempfile.mkdtemp(prefix=".sat-bake-", dir=out_dir))
    cmd = build_sat_command(
        "bake",
        {
            "executable": executable,
            "search_dirs": search_dirs,
            "baker": baker,
            "meshes": meshes,
            "high_meshes": high_meshes or [],
            "output_path": str(stage_dir),
            "output_name": out_template,
            "format": image_format,
            "size": resolved_size,
            "cpu": cpu,
            "options": options or {},
            "cwd": str(stage_dir),
        },
        capabilities=capabilities,
    )
    return run_sat(
        cmd,
        cancellation=cancellation,
        deadline_seconds=deadline_seconds,
        artifact_set=artifact_set,
        spec=spec,
    )


def run_info(
    *,
    input_path,
    binary: str = "sbsrender",
    executable: str | None = None,
    capabilities: dict | None = None,
    search_dirs=None,
    cancellation: threading.Event | None = None,
    deadline_seconds: float = 60.0,
    max_log_bytes: int = 32 * 1024 * 1024,
) -> dict:
    """Standalone Qt-free `sbsrender info` / `substance3d_baker info` with lossless full-stream inventory (DS-04/D08)."""
    src = Path(input_path).expanduser().resolve()
    if not src.is_file():
        raise PreconditionError("file_missing", "input_path does not exist: " + str(src))
    cmd = build_sat_command(
        "info",
        {
            "executable": executable,
            "search_dirs": search_dirs,
            "binary": binary,
            "input": str(src),
        },
        capabilities=capabilities,
    )
    receipt = run_sat(
        cmd,
        cancellation=cancellation,
        deadline_seconds=deadline_seconds,
        artifact_set=None,
        max_log_bytes=max_log_bytes,
    )
    inventory = None
    if binary == "sbsrender" and receipt.stdout_path and Path(receipt.stdout_path).is_file():
        with Path(receipt.stdout_path).open("rb") as fh:
            inventory = parse_archive_inventory(fh, truncated=receipt.stdout_truncated)
    return {
        "receipt": receipt,
        "archive_inventory": inventory,
        "status": receipt.status,
    }


__all__ = [
    "SatCommand",
    "SatReceipt",
    "build_sat_command",
    "discover_sat_tools",
    "probe_tool",
    "resolve_executable",
    "run_baker",
    "run_cook",
    "run_info",
    "run_render",
    "run_sat",
]
