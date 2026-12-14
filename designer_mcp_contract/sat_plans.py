"""Qt-free, SDK-free SAT command, baker plan resolution, and inventory parsing helpers.

Shared between `designer_mcp_host/cli_jobs.py` and standalone `designer_mcp/sat_runner.py`
so host QProcess execution and headless subprocess execution enforce identical validation,
argv construction, write-set resolution, and archive inventory completeness rules
(DS-03, DS-04, DS-05, D03, D04, D08).
"""
import codecs
import copy
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re

from substance_mcp_common.errors import PreconditionError
from substance_mcp_common.output_spec import MaterialOutputSpec, OutputEntry, inspect_image_header
import xml.etree.ElementTree as ET
from substance_mcp_common.sat import (
    VALID_BIT_DEPTHS,
    VALID_RENDER_FORMATS,
    build_sbsrender_argv,
    format_bool_option,
    format_numeric_option,
    parse_sbsrender_info_stream,
    resolve_baker_write_set,
    resolve_render_expected_outputs,
    strict_json_loads,
    validate_finite_tree,
)

BAKERS = (
    "AmbientOcclusion.Raytraced",
    "Color.Raytraced",
    "Curvature.Raytraced",
    "Height.Raytraced",
    "Normal.BentNormals",
    "Normal.Raytraced",
    "Normal.TangentToWorld",
    "Normal.WorldToTangent",
    "Opacity.Raytraced",
    "Position.Rasterised",
    "Position.Raytraced",
    "TextureTransfer.Raytraced",
    "Thickness.Raytraced",
)
FORMATS = (
    "png", "tif", "tiff", "exr", "tga", "jpg", "jpeg", "bmp", "hdr", "dds", "webp", "surface",
)
RENDER_ENGINES = ("sse2", "vk", "d3d11", "ogl3", "mtl", "neon")

# Typed option specifications (kind, minimum, maximum, allow_zero) per Adobe Baker CLI docs.
BAKER_OPTION_SPECS = {
    "projection.max_depth": {"kind": "number", "minimum": 0.0, "allow_zero": True},
    "projection.max_height": {"kind": "number", "minimum": 0.0, "allow_zero": True},
    "projection.normalized_distance": {"kind": "bool"},
    "projection.cull_backfaces": {"kind": "bool"},
    "projection.mesh_match_mode": {"kind": "string"},
    "projection.hit_strategy": {"kind": "string"},
    "projection.sampling_rate": {"kind": "string"},
    "projection.smooth_normals": {"kind": "bool"},
    "projection.offset_map_path": {"kind": "path"},
    "projection.skew_map_path": {"kind": "path"},
    "projection.skew_map_invert": {"kind": "bool"},
    "use_cage": {"kind": "bool"},
    "cage_scene_path": {"kind": "path"},
    "use_lowdef_as_highdef": {"kind": "bool"},
    "skew_correction": {"kind": "bool"},
    "padding_radius": {"kind": "uint", "minimum": 0, "allow_zero": True},
    "udim": {"kind": "uint", "minimum": 1001, "allow_zero": False},
    "base.uv_set": {"kind": "uint", "minimum": 0, "allow_zero": True},
    "recompute_tangents": {"kind": "bool"},
    "per_fragment_binormal": {"kind": "bool"},
    "enable_mip_diffusion": {"kind": "bool"},
    "name_filtering_mode": {"kind": "string"},
    "name_suffix_high": {"kind": "string"},
    "name_suffix_low": {"kind": "string"},
    "normal_map_orientation": {"kind": "string"},
    "normal_map_space": {"kind": "string"},
    "normal_map_path": {"kind": "path"},
    "output_texture_orientation": {"kind": "string"},
    "source_texture_path": {"kind": "path"},
    "source_texture_isnormal": {"kind": "bool"},
    "source_texture_space": {"kind": "string"},
    "attenuation": {"kind": "string"},
    "culling_mode": {"kind": "string"},
    "enable_ground_plane": {"kind": "bool"},
    "ground_offset": {"kind": "number", "minimum": None, "allow_zero": True},
    "color_source": {"kind": "string"},
    "color_generator": {"kind": "string"},
    "maximize_range": {"kind": "string"},
    "secondary.max_distance": {"kind": "number", "minimum": 0.0, "allow_zero": True},
    "secondary.min_distance": {"kind": "number", "minimum": 0.0, "allow_zero": True},
    "secondary.normalized_distance": {"kind": "bool"},
    "secondary.mesh_match_mode": {"kind": "string"},
    "secondary.sample_count": {"kind": "uint", "minimum": 1, "allow_zero": False},
    "secondary.sample_distribution": {"kind": "string"},
    "secondary.spread_angle": {"kind": "number", "minimum": 0.0, "maximum": 180.0, "allow_zero": True},
    "texture_cache_size": {"kind": "uint", "minimum": 1, "allow_zero": False},
    "mode": {"kind": "string"},
    "axis": {"kind": "string"},
    "normalization": {"kind": "string"},
    "normalization_scale": {"kind": "string"},
}
BAKER_OPTIONS = {k: v["kind"] for k, v in BAKER_OPTION_SPECS.items()}

_DESIGNER_BAKER_INPUT_KEYS = (
    "low_scene_path",
    "high_scene_paths",
    "cage_scene_path",
    "offset_map_path",
    "skew_map_path",
    "normal_map_path",
    "source_texture_path",
)
_VALUE_FROM_PREFIX = "Value from "
_KNOWN_DESIGNER_PLACEHOLDERS = frozenset({
    "{scenename}",
    "{meshname}",
    "{bakername}",
    "{udim}",
})


def text_arg(value, name="value") -> str:
    if not isinstance(value, str) or not value or "\0" in value:
        raise PreconditionError("invalid_cli_argument", name + " must be a nonempty string without NUL.")
    return value


def basename_arg(value) -> str:
    value = text_arg(value, "output_name")
    if any(c in value for c in "/\\:\0") or value in (".", ".."):
        raise PreconditionError("invalid_output_name", "Output name must not contain a path.")
    return value


def strict_numeric_arg(value, name="value", *, allow_zero=True, minimum=None, maximum=None, integer_only=False) -> str:
    """Strictly validate numeric CLI option via common sat.format_numeric_option (DS-05)."""
    return format_numeric_option(
        value,
        name,
        allow_zero=allow_zero,
        minimum=minimum,
        maximum=maximum,
        integer_only=integer_only,
    )


def validate_baker_option(key: str, value, *, path_validator=None) -> str:
    spec = BAKER_OPTION_SPECS.get(key)
    if spec is None:
        raise PreconditionError(
            "unknown_baker_option",
            "Option is outside the documented typed profile.",
            {"option": key, "available": list(BAKER_OPTION_SPECS)},
        )
    kind = spec["kind"]
    if kind == "path":
        if path_validator is not None:
            return path_validator(value)
        p = Path(text_arg(value, key))
        if not p.is_absolute() or not p.is_file():
            raise PreconditionError("file_missing", f"Option {key} requires an existing absolute file path.", {"path": value})
        return str(p)
    if kind == "string":
        return text_arg(value, key)
    if kind == "bool":
        return format_bool_option(value, key)
    if kind == "uint":
        return format_numeric_option(
            value,
            key,
            allow_zero=spec.get("allow_zero", True),
            minimum=spec.get("minimum", 0),
            maximum=spec.get("maximum"),
            integer_only=True,
        )
    return format_numeric_option(
        value,
        key,
        allow_zero=spec.get("allow_zero", True),
        minimum=spec.get("minimum"),
        maximum=spec.get("maximum"),
        integer_only=False,
    )


def encode_render_set_values(values: dict | None) -> list[tuple[str, str]]:
    """Validate and format `--set-value` pairs strictly rejecting bool-as-numeric (DS-05)."""
    encoded = []
    for identifier, value in (values or {}).items():
        identifier = text_arg(identifier, "parameter identifier")
        if "@" in identifier:
            raise PreconditionError("cli_parameter", "Parameter identifier cannot contain @.")
        if isinstance(value, dict):
            if set(value) != {"type", "value"}:
                raise PreconditionError("cli_parameter_schema", "Typed numeric input requires exactly type and value.")
            native_kind = value.get("type")
            valid_kinds = (
                "bool", "int", "float", "double",
                "int2", "int3", "int4",
                "float2", "float3", "float4",
                "double2", "double3", "double4",
            )
            if native_kind not in valid_kinds:
                raise PreconditionError("cli_parameter_type", "CLI set-value accepts numeric scalar/vector typed values.")
            raw = value["value"]
            count = int(native_kind[-1]) if native_kind[-1:].isdigit() else 1
            components = raw if isinstance(raw, list) else [raw]
            if (len(components) != count or (count > 1 and not isinstance(raw, list))
                    or (count == 1 and isinstance(raw, list))):
                raise PreconditionError("cli_parameter_size", "Typed numeric scalar/vector shape does not match its declared type.")
            if native_kind == "bool":
                formatted = "1" if (format_bool_option(components[0], f"values.{identifier}") == "true") else "0"
            elif native_kind.startswith("int"):
                formatted = ",".join(
                    format_numeric_option(v, f"values.{identifier}[{i}]", integer_only=True)
                    for i, v in enumerate(components)
                )
            else:
                formatted = ",".join(
                    format_numeric_option(v, f"values.{identifier}[{i}]", integer_only=False)
                    for i, v in enumerate(components)
                )
            encoded.append((identifier, formatted))
            continue
        items = value if isinstance(value, list) else [value]
        if not 1 <= len(items) <= 4:
            raise PreconditionError("cli_parameter_size", "Numerical inputs require 1 to 4 components.")
        formatted = ",".join(
            format_numeric_option(v, f"values.{identifier}[{i}]", integer_only=False)
            for i, v in enumerate(items)
        )
        encoded.append((identifier, formatted))
    return encoded


def build_designer_render_argv(
    executable: str,
    *,
    input_sbsar: str,
    output_path: str,
    output_name: str | None = None,
    graph: str | None = None,
    outputs: list[str] | None = None,
    usages: list[str] | None = None,
    preset: str | None = None,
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
    supported_flags=None,
    path_validator=None,
) -> list[str]:
    """Build complete `sbsrender render` argv using common `build_sbsrender_argv` (D04/DS-05)."""
    if image_format not in FORMATS:
        raise PreconditionError("cli_format", "Image format is not in the documented adapter profile.")
    resolved_output_name = basename_arg(output_name) if output_name is not None else "{inputName}_{inputGraphUrl}_{outputNodeName}"
    if engine is not None:
        engine = text_arg(engine, "engine")
        if engine not in RENDER_ENGINES:
            raise PreconditionError("cli_engine", "Choose a known engine name; dynamic library paths are not accepted.")
    validated_textures = {}
    for identifier, path in (textures or {}).items():
        if not isinstance(identifier, str) or not identifier or "@" in identifier:
            raise PreconditionError("cli_parameter", "Image input requires an exact identifier without @.")
        if path_validator is not None:
            validated_textures[identifier] = path_validator(path)
        else:
            p = Path(text_arg(path, f"textures.{identifier}"))
            if not p.is_absolute() or not p.is_file():
                raise PreconditionError("file_missing", f"Texture input does not exist: {path}")
            validated_textures[identifier] = str(p)

    for map_name, mapping in (
        ("set_entry_colorspaces", set_entry_colorspaces),
        ("set_output_bit_depths", set_output_bit_depths),
        ("set_output_colorspaces", set_output_colorspaces),
        ("set_output_formats", set_output_formats),
    ):
        if mapping is None:
            continue
        if not isinstance(mapping, dict):
            raise PreconditionError("cli_parameter", f"{map_name} must be an object mapping identifiers to strings.")
        for key, val in mapping.items():
            if not isinstance(key, str) or not key or "@" in key:
                raise PreconditionError("cli_parameter", f"{map_name} keys must be non-empty strings without @.")
            text_arg(val, f"{map_name}.{key}")

    # Validate values strictly (including typed bool/int/float/double dicts).
    encoded_values = encode_render_set_values(values)

    argv = build_sbsrender_argv(
        executable,
        input_sbsar=input_sbsar,
        output_path=output_path,
        output_name=resolved_output_name,
        input_graph=text_arg(graph, "graph") if graph is not None else None,
        input_graph_outputs=[text_arg(v, "outputs") for v in (outputs or ())],
        input_graph_output_usages=[text_arg(v, "usages") for v in (usages or ())],
        output_format=image_format,
        output_bit_depth=text_arg(bit_depth, "bit_depth") if bit_depth is not None else None,
        output_colorspace=text_arg(color_space, "color_space") if color_space is not None else None,
        set_values=None,  # Appended from encoded_values below so typed bools work identically
        set_entries=validated_textures,
        set_entry_colorspaces=set_entry_colorspaces,
        set_output_bit_depths=set_output_bit_depths,
        set_output_colorspaces=set_output_colorspaces,
        set_output_formats=set_output_formats,
        use_preset=text_arg(preset, "preset") if preset is not None else None,
        supported_flags=supported_flags,
    )
    if engine is not None:
        argv.extend(["--engine", engine])
    for identifier, formatted in encoded_values:
        argv.extend(["--set-value", f"{identifier}@{formatted}"])
    return argv


def _decode_stream_lossless(chunks_or_bytes) -> tuple[str, int, bool]:
    """Decode raw bytes or chunks with an incremental UTF-8 decoder (DS-04).

    Properly handles multi-byte UTF-8 sequences split across arbitrary chunk
    boundaries without false errors, while flagging genuine invalid UTF-8 bytes.
    """
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    out_parts = []
    total_bytes = 0
    encoding_errors = False

    if isinstance(chunks_or_bytes, str):
        encoded = chunks_or_bytes.encode("utf-8")
        return chunks_or_bytes, len(encoded), False
    if isinstance(chunks_or_bytes, (bytes, bytearray, memoryview)):
        iterable = [bytes(chunks_or_bytes)]
    elif hasattr(chunks_or_bytes, "read"):
        def _iter_file(f):
            while True:
                buf = f.read(65536)
                if not buf:
                    break
                yield buf
        iterable = _iter_file(chunks_or_bytes)
    else:
        iterable = chunks_or_bytes

    for chunk in iterable:
        if isinstance(chunk, str):
            out_parts.append(chunk)
            total_bytes += len(chunk.encode("utf-8"))
            continue
        raw = bytes(chunk)
        total_bytes += len(raw)
        try:
            out_parts.append(decoder.decode(raw, final=False))
        except UnicodeDecodeError:
            encoding_errors = True
            # Reset incremental state and recover lossily for diagnostic visibility.
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            out_parts.append(decoder.decode(raw, final=False))
    try:
        tail = decoder.decode(b"", final=True)
        if tail:
            out_parts.append(tail)
    except UnicodeDecodeError:
        encoding_errors = True
        out_parts.append("\ufffd")
    return "".join(out_parts), total_bytes, encoding_errors


def parse_archive_inventory(stream_or_bytes, *, truncated: bool = False) -> dict:
    """Losslessly parse full `sbsrender info` output and compute completeness (DS-04)."""
    decoded_text, total_bytes, encoding_errors = _decode_stream_lossless(stream_or_bytes)
    raw = parse_sbsrender_info_stream(io.StringIO(decoded_text), encoding_errors=encoding_errors)

    enriched_graphs = []
    extra_unparsed = []
    for g in raw["graphs"]:
        parsed_inputs = []
        for line in g.get("inputs", []):
            parts = line.split(None, 1)
            if len(parts) == 2:
                parsed_inputs.append({"identifier": parts[0], "native_type": parts[1], "raw": line})
            else:
                extra_unparsed.append("INPUT " + line)
        parsed_outputs = []
        for line in g.get("outputs", []):
            parts = line.split(None, 1)
            if parts:
                parsed_outputs.append({
                    "identifier": parts[0],
                    "usage_text": parts[1] if len(parts) > 1 else None,
                    "raw": line,
                })
            else:
                extra_unparsed.append("OUTPUT " + line)
        enriched_graphs.append({
            "url": g["graph_url"],
            "graph_url": g["graph_url"],
            "inputs": parsed_inputs,
            "outputs": parsed_outputs,
            "presets": list(g.get("presets", [])),
            "metadata": list(g.get("metadata", [])),
        })

    unparsed = list(raw.get("unparsed_lines", [])) + extra_unparsed
    complete = (
        not truncated
        and not encoding_errors
        and bool(raw.get("inventory_complete"))
        and bool(enriched_graphs)
    )
    return {
        "graphs": enriched_graphs,
        "graph_count": len(enriched_graphs),
        "total_bytes_parsed": total_bytes,
        "truncated": bool(truncated),
        "encoding_errors": bool(encoding_errors),
        "unparsed_lines": unparsed,
        "unparsed_count": len(unparsed),
        "inventory_complete": complete,
        "comparison_allowed": complete,
        "scope": "native_renderer_text_inventory; defaults_ranges_and_parameter_values_not_reported",
    }


def _resolve_designer_param(params: dict, common: dict, common_proj: dict, key: str):
    val = params.get(key)
    if isinstance(val, str) and val.startswith(_VALUE_FROM_PREFIX):
        ref = val[len(_VALUE_FROM_PREFIX):]
        if ref.startswith("Common/"):
            return common.get(ref[len("Common/"):])
        if ref.startswith("CommonProjection/"):
            return common_proj.get(ref[len("CommonProjection/"):])
        raise PreconditionError(
            "unresolved_baker_write_set",
            f"Unsupported baker parameter indirection: {val}",
            {"key": key, "reference": val},
        )
    if val is not None:
        return val
    if key in common:
        return common[key]
    return None


def _absolutize_input_value(value, plan_dir: Path):
    if isinstance(value, str):
        if not value or value.startswith(_VALUE_FROM_PREFIX):
            return value
        p = Path(value)
        if not p.is_absolute():
            return str((plan_dir / p).resolve())
        return value
    if isinstance(value, list):
        return [_absolutize_input_value(item, plan_dir) for item in value]
    return value


def _expand_designer_template(template: str, *, scene_name: str, baker_id: str, udim: str | None) -> str:
    replacements = {
        "{scenename}": scene_name,
        "{meshname}": scene_name,
        "{bakername}": str(baker_id),
        "{udim}": str(udim) if udim is not None else "",
    }
    def _sub(match):
        token = match.group(0)
        return replacements[token.lower()]
    return re.sub(r"\{[^}]+\}", _sub, template)


def resolve_designer_baker_plan(
    plan_path,
    *,
    stage_dir=None,
    output_root=None,
    max_bytes: int = 8 * 1024 * 1024,
) -> dict:
    """Resolve complete baker write set for Designer v2 or SAT-global plans (D03/DS-05).

    Never mutates the caller's original plan JSON. Preserves relative input paths by
    absolutizing them against the original plan directory in the rewritten copy, and
    rewrites ONLY output paths to `stage_dir`.
    """
    plan_file = Path(plan_path).expanduser().resolve()
    if not plan_file.is_file() or plan_file.is_symlink():
        raise PreconditionError("baker_plan_missing", "Baker plan JSON does not exist or is not a regular file: " + str(plan_file))
    size = plan_file.stat().st_size
    if size > max_bytes:
        raise PreconditionError("baker_plan_size", f"Native execution plan exceeds {max_bytes} bytes.")
    raw_bytes = plan_file.read_bytes()
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    try:
        plan = strict_json_loads(raw_bytes.decode("utf-8-sig"))
    except PreconditionError:
        raise
    except (ValueError, UnicodeError) as exc:
        raise PreconditionError("baker_plan_json", "Native execution plan is not valid finite UTF-8 JSON.") from exc
    validate_finite_tree(plan, "plan")
    if not isinstance(plan, dict):
        raise PreconditionError("unresolved_baker_write_set", "Baker plan must be a JSON object.")

    # SAT "global" plan schema -> delegate directly to substance_mcp_common.sat.resolve_baker_write_set
    if "global" in plan and "Common" not in plan:
        resolved = resolve_baker_write_set(plan_file, stage_dir=stage_dir, output_root=output_root)
        resolved["schema_kind"] = "sat_global"
        return resolved

    # Designer v2 plan schema ("Common", "CommonProjection", "bakers")
    if (
        not isinstance(plan.get("Common"), dict)
        or not isinstance(plan.get("CommonProjection"), dict)
        or not isinstance(plan.get("bakers"), list)
        or not plan["bakers"]
    ):
        raise PreconditionError(
            "unresolved_baker_write_set",
            "Unsupported baker plan schema; requires Common, CommonProjection and a nonempty bakers list (or SAT global schema).",
        )

    settings_info = plan.get("settingsInfo")
    if settings_info is not None:
        if not isinstance(settings_info, dict) or settings_info.get("version") not in (1, 2):
            raise PreconditionError(
                "unresolved_baker_write_set",
                f"Unsupported baker plan settingsInfo version: {settings_info!r}",
            )

    plan_dir = plan_file.parent
    common = plan["Common"]
    common_proj = plan["CommonProjection"]
    rewritten = copy.deepcopy(plan)

    # Preserve relative input path semantics in the isolated rewritten copy.
    if "low_scene_path" in rewritten:
        rewritten["low_scene_path"] = _absolutize_input_value(rewritten["low_scene_path"], plan_dir)
    for key in _DESIGNER_BAKER_INPUT_KEYS:
        if key in rewritten["CommonProjection"]:
            rewritten["CommonProjection"][key] = _absolutize_input_value(rewritten["CommonProjection"][key], plan_dir)
        if key in rewritten["Common"]:
            rewritten["Common"][key] = _absolutize_input_value(rewritten["Common"][key], plan_dir)

    raw_base_out = str(output_root) if isinstance(output_root, Path) else (output_root or plan.get("output_path") or common.get("output_path"))
    if not isinstance(raw_base_out, str) or not raw_base_out.strip():
        raise PreconditionError(
            "unresolved_baker_write_set",
            "Baker plan does not declare a concrete output_path; refusing blind execution.",
        )
    base_out_candidate = Path(raw_base_out)
    base_out_dir = base_out_candidate.resolve() if base_out_candidate.is_absolute() else (plan_dir / base_out_candidate).resolve()

    low_scene = rewritten.get("low_scene_path") or ""
    scene_name = Path(low_scene).stem if isinstance(low_scene, str) and low_scene else "scene"

    resolved_outputs = []
    seen_targets = set()
    for idx, baker in enumerate(rewritten["bakers"]):
        if not isinstance(baker, dict):
            raise PreconditionError("unresolved_baker_write_set", f"Baker entry {idx} is not an object.")
        params = baker.get("parameters")
        if not isinstance(params, dict):
            raise PreconditionError("unresolved_baker_write_set", f"Baker entry {idx} is missing a parameters object.")
        # Absolutize any per-baker relative input paths.
        for key in _DESIGNER_BAKER_INPUT_KEYS:
            if key in params:
                params[key] = _absolutize_input_value(params[key], plan_dir)

        selected = _resolve_designer_param(params, common, common_proj, "is_selected")
        if selected is False:
            continue

        baker_id = baker.get("identifier") or baker.get("baker") or f"baker_{idx}"
        out_name = _resolve_designer_param(params, common, common_proj, "output_name")
        if not isinstance(out_name, str) or not out_name.strip():
            raise PreconditionError(
                "unresolved_baker_write_set",
                f"Baker {baker_id} does not declare a concrete output_name; refusing blind execution.",
            )
        raw_fmt = _resolve_designer_param(params, common, common_proj, "output_format") or "png"
        if not isinstance(raw_fmt, str) or not raw_fmt.strip():
            raise PreconditionError("unresolved_baker_write_set", f"Baker {baker_id} has invalid output_format.")
        out_fmt = raw_fmt.lstrip(".").lower()
        if out_fmt not in VALID_RENDER_FORMATS:
            raise PreconditionError(
                "unresolved_baker_write_set",
                f"Baker {baker_id} uses unsupported output_format: {out_fmt}",
            )

        tokens = {t.lower() for t in re.findall(r"\{[^}]+\}", out_name)}
        unknown_tokens = tokens - _KNOWN_DESIGNER_PLACEHOLDERS
        if unknown_tokens:
            raise PreconditionError(
                "unresolved_baker_write_set",
                f"Baker {baker_id} uses unresolvable output template placeholders: {sorted(unknown_tokens)}",
                {"baker": baker_id, "unknown_placeholders": sorted(unknown_tokens)},
            )

        # Resolve UDIM / UV tile expansion.
        udims_val = _resolve_designer_param(params, common, common_proj, "udims")
        uv_tiles_val = _resolve_designer_param(params, common, common_proj, "uv_tiles")
        if isinstance(udims_val, list) and udims_val:
            udims = [str(u) for u in udims_val]
        elif isinstance(uv_tiles_val, list) and uv_tiles_val:
            udims = []
            for tile in uv_tiles_val:
                if not isinstance(tile, list) or len(tile) != 2 or any(type(v) is not int or v < 0 for v in tile):
                    raise PreconditionError("unresolved_baker_write_set", f"Baker {baker_id} has invalid uv_tiles entry: {tile!r}")
                udims.append(str(1001 + tile[0] + tile[1] * 10))
        else:
            udims = [None]

        has_udim_token = "{udim}" in tokens
        if has_udim_token and udims == [None]:
            raise PreconditionError(
                "unresolved_baker_write_set",
                f"Baker {baker_id} uses {{udim}} without explicit uv_tiles or udims.",
            )
        if len(udims) > 1 and not has_udim_token:
            raise PreconditionError(
                "unresolved_baker_write_set",
                f"Baker {baker_id} targets multiple UV tiles ({len(udims)}) without an explicit {{udim}} placeholder in output_name.",
                {"baker": baker_id, "tiles": udims},
            )

        raw_baker_out = _resolve_designer_param(params, common, common_proj, "output_path")
        if raw_baker_out is not None and isinstance(raw_baker_out, str) and raw_baker_out.strip():
            cand = Path(raw_baker_out)
            dest_dir = cand.resolve() if cand.is_absolute() else (plan_dir / cand).resolve()
        else:
            dest_dir = base_out_dir
        if not dest_dir.is_relative_to(base_out_dir):
            raise PreconditionError(
                "baker_output_path_escape",
                f"Baker {baker_id} output_path escapes allowed output root: {dest_dir}",
            )

        for udim in udims:
            expanded = _expand_designer_template(out_name, scene_name=scene_name, baker_id=baker_id, udim=udim)
            if any(c in expanded for c in "/\\:\0") or expanded in (".", ".."):
                raise PreconditionError("baker_output_path_escape", f"Baker {baker_id} expanded output_name contains path separators: {expanded}")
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
                    f"Multiple baker entries write to the same destination file: {dest_file}",
                    {"destination": str(dest_file), "baker": baker_id},
                )
            seen_targets.add(key)
            resolved_outputs.append({
                "baker": baker_id,
                "relative_path": dest_file.relative_to(base_out_dir).as_posix(),
                "destination": str(dest_file),
                "file_format": out_fmt,
                "udim": int(udim) if (udim is not None and udim.isdigit()) else udim,
            })

        if stage_dir is not None:
            rel_sub = dest_dir.relative_to(base_out_dir)
            staged_target = (Path(stage_dir).resolve() / rel_sub).resolve()
            staged_target.mkdir(parents=True, exist_ok=True)
            if "output_path" in params and isinstance(params["output_path"], str) and not params["output_path"].startswith(_VALUE_FROM_PREFIX):
                params["output_path"] = str(staged_target)

    if not resolved_outputs:
        raise PreconditionError("unresolved_baker_write_set", "No enabled bakers with resolvable outputs in plan.")

    if stage_dir is not None:
        resolved_stage = str(Path(stage_dir).resolve())
        rewritten["output_path"] = resolved_stage
        if "output_path" in rewritten["Common"]:
            rewritten["Common"]["output_path"] = resolved_stage

    rewritten_bytes = json.dumps(rewritten, ensure_ascii=False, indent=2).encode("utf-8")
    return {
        "schema_kind": "designer_v2",
        "source_plan_path": str(plan_file),
        "source_plan_sha256": source_sha256,
        "output_root": str(base_out_dir),
        "expected_outputs": resolved_outputs,
        "rewritten_plan": rewritten,
        "rewritten_plan_sha256": hashlib.sha256(rewritten_bytes).hexdigest(),
    }


def build_baker_output_spec(resolved_plan: dict) -> MaterialOutputSpec:
    """Convert resolved baker plan write-set into a strict MaterialOutputSpec."""
    entries = []
    for item in resolved_plan["expected_outputs"]:
        udim_val = item.get("udim")
        entries.append(OutputEntry(
            key=f"{item['baker']}:{item['relative_path']}",
            relative_path=item["relative_path"],
            required=True,
            file_format=item.get("file_format"),
            udim=udim_val if isinstance(udim_val, int) else None,
        ))
    return MaterialOutputSpec(entries=tuple(entries), product="designer")


def sat_artifact_reader(path):
    """Domain-aware artifact reader supporting images, SBSAR, SBS XML, and baker JSON."""
    file_path = Path(path)
    ext = file_path.suffix.lstrip(".").lower()
    if ext == "json":
        if not file_path.is_file() or file_path.stat().st_size <= 0:
            return {"header_verified": False, "pixel_payload_verified": False, "reader": "strict_json_reader",
                    "file_format": None, "width": None, "height": None, "bit_depth": None,
                    "channels": None, "sample_type": "unknown", "errors": ("empty_or_missing",)}
        try:
            parsed = strict_json_loads(file_path.read_text(encoding="utf-8-sig"))
            validate_finite_tree(parsed, "json_artifact")
            return {"header_verified": True, "pixel_payload_verified": False, "reader": "strict_json_reader",
                    "file_format": "json", "width": None, "height": None, "bit_depth": None,
                    "channels": None, "sample_type": "unknown", "errors": ()}
        except (PreconditionError, ValueError, UnicodeError, OSError) as exc:
            return {"header_verified": False, "pixel_payload_verified": False, "reader": "strict_json_reader",
                    "file_format": None, "width": None, "height": None, "bit_depth": None,
                    "channels": None, "sample_type": "unknown", "errors": (f"invalid_json:{exc}",)}
    if ext == "sbs":
        if not file_path.is_file() or file_path.stat().st_size <= 0:
            return {"header_verified": False, "pixel_payload_verified": False, "reader": "sbs_xml_reader",
                    "file_format": None, "width": None, "height": None, "bit_depth": None,
                    "channels": None, "sample_type": "unknown", "errors": ("empty_or_missing",)}
        try:
            raw = file_path.read_bytes()
            root = ET.fromstring(raw)
            ok = root.tag == "package"
            return {"header_verified": ok, "pixel_payload_verified": False, "reader": "sbs_xml_reader",
                    "file_format": "sbs" if ok else None, "width": None, "height": None, "bit_depth": None,
                    "channels": None, "sample_type": "unknown",
                    "errors": () if ok else (f"unexpected_sbs_root:{root.tag}",)}
        except (ET.ParseError, ValueError, OSError) as exc:
            return {"header_verified": False, "pixel_payload_verified": False, "reader": "sbs_xml_reader",
                    "file_format": None, "width": None, "height": None, "bit_depth": None,
                    "channels": None, "sample_type": "unknown", "errors": (f"invalid_sbs_xml:{exc}",)}
    return inspect_image_header(file_path)


__all__ = [
    "BAKERS",
    "BAKER_OPTIONS",
    "BAKER_OPTION_SPECS",
    "FORMATS",
    "RENDER_ENGINES",
    "basename_arg",
    "build_baker_output_spec",
    "build_designer_render_argv",
    "encode_render_set_values",
    "parse_archive_inventory",
    "resolve_designer_baker_plan",
    "resolve_render_expected_outputs",
    "sat_artifact_reader",
    "strict_numeric_arg",
    "text_arg",
    "validate_baker_option",
]
