"""Pure MaterialOutputSpec, artifact header observation, and output comparison (R11/C03)."""
import dataclasses
import hashlib
import os
from pathlib import Path
import struct
from .errors import PreconditionError

VALID_COLOR_ROLES = frozenset({"color", "data", "normal", "height", "coverage-mask", "mask", "unknown"})
VALID_ALPHA_MODES = frozenset({"none", "straight", "premultiplied", "unknown"})
VALID_SAMPLE_TYPES = frozenset({"uint8", "uint16", "float16", "float32", "unknown"})
SUPPORTED_HEADER_FORMATS = frozenset({"png", "jpg", "jpeg", "tga", "bmp", "tif", "tiff", "exr", "hdr", "dds", "webp"})


@dataclasses.dataclass(frozen=True)
class OutputEntry:
    key: str
    relative_path: str
    required: bool = True
    width: int | None = None
    height: int | None = None
    sample_type: str = "unknown"
    bit_depth: int | None = None
    channels: int | None = None
    usage: str | None = None
    color_role: str = "unknown"
    color_space: dict | str | None = None
    normal: dict | None = None
    height_meta: dict | None = None
    packing: dict | None = None
    alpha: str = "unknown"
    physical_size: dict | None = None
    file_format: str | None = None
    texture_set: str | None = None
    udim: int | None = None


@dataclasses.dataclass(frozen=True)
class MaterialOutputSpec:
    entries: tuple[OutputEntry, ...]
    product: str | None = None
    material_model: str | None = None
    metadata: dict = dataclasses.field(default_factory=dict)

    @property
    def required_entries(self):
        return tuple(e for e in self.entries if e.required)


@dataclasses.dataclass(frozen=True)
class ObservedArtifact:
    path: str
    relative_path: str
    exists: bool
    bytes: int
    sha256: str | None
    file_format: str | None
    width: int | None
    height: int | None
    bit_depth: int | None
    channels: int | None
    sample_type: str
    reader: str
    header_verified: bool
    pixel_payload_verified: bool
    color_space_observed: str | None = None
    metadata_state: str = "unknown"  # declared | observed | converted | unknown
    errors: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class OutputComparison:
    matched: bool
    expected_count: int
    observed_count: int
    missing_required: tuple[str, ...]
    missing_optional: tuple[str, ...]
    unexpected: tuple[str, ...]
    collisions: tuple[str, ...]
    spec_mismatches: tuple[dict, ...]
    warnings: tuple[str, ...]
    artifacts: tuple[ObservedArtifact, ...]


def _normalize_relative_path(value):
    if not isinstance(value, str) or not value.strip():
        raise PreconditionError("output_spec_invalid", "Output relative_path must be a non-empty string.")
    normalized = value.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise PreconditionError("output_spec_invalid", "Output relative_path must be relative, not absolute: " + value)
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise PreconditionError("output_spec_invalid", "Output relative_path escapes the output root: " + value)
    return "/".join(parts)


def normalize_output_spec(value, catalog=None) -> MaterialOutputSpec:
    if isinstance(value, MaterialOutputSpec):
        if not value.required_entries:
            raise PreconditionError("output_spec_empty", "MaterialOutputSpec requires at least one required output entry.")
        return value
    if not isinstance(value, dict) or not isinstance(value.get("entries"), list) or not value["entries"]:
        raise PreconditionError("output_spec_invalid", "Output spec requires a non-empty entries list.")
    entries = []
    seen_keys = set()
    seen_paths = set()
    for index, raw in enumerate(value["entries"]):
        if not isinstance(raw, dict):
            raise PreconditionError("output_spec_invalid", f"Entry {index} must be an object.")
        key = raw.get("key")
        if not isinstance(key, str) or not key:
            raise PreconditionError("output_spec_invalid", f"Entry {index} requires a non-empty string key.")
        if key in seen_keys:
            raise PreconditionError("output_spec_collision", "Duplicate output entry key: " + key)
        seen_keys.add(key)
        rel = _normalize_relative_path(raw.get("relative_path", ""))
        fold = rel.casefold()
        if fold in seen_paths:
            raise PreconditionError("output_spec_collision", "Case-insensitive relative_path collision: " + rel)
        seen_paths.add(fold)
        required = bool(raw.get("required", True))
        for dim in ("width", "height", "bit_depth", "channels"):
            v = raw.get(dim)
            if v is not None and (type(v) is not int or v <= 0):
                raise PreconditionError("output_spec_invalid", f"Entry {key} field {dim} must be a positive integer.")
        sample_type = raw.get("sample_type", "unknown")
        if sample_type not in VALID_SAMPLE_TYPES:
            raise PreconditionError("output_spec_invalid", f"Entry {key} has invalid sample_type: {sample_type}")
        color_role = raw.get("color_role", "unknown")
        if color_role not in VALID_COLOR_ROLES:
            raise PreconditionError("output_spec_invalid", f"Entry {key} has invalid color_role: {color_role}")
        alpha = raw.get("alpha", "unknown")
        if alpha not in VALID_ALPHA_MODES:
            raise PreconditionError("output_spec_invalid", f"Entry {key} has invalid alpha mode: {alpha}")
        usage = raw.get("usage")
        if catalog is not None and usage is not None and usage not in catalog:
            raise PreconditionError("unsupported_semantics", f"Usage '{usage}' is not in the runtime catalog.")
        if required and raw.get("require_known_color_space") and raw.get("color_space") in (None, "unknown"):
            raise PreconditionError("output_spec_unresolved", f"Required entry {key} has unresolved color_space.")
        entries.append(OutputEntry(
            key=key,
            relative_path=rel,
            required=required,
            width=raw.get("width"),
            height=raw.get("height"),
            sample_type=sample_type,
            bit_depth=raw.get("bit_depth"),
            channels=raw.get("channels"),
            usage=usage,
            color_role=color_role,
            color_space=raw.get("color_space"),
            normal=raw.get("normal"),
            height_meta=raw.get("height"),
            packing=raw.get("packing"),
            alpha=alpha,
            physical_size=raw.get("physical_size"),
            file_format=(raw.get("file_format") or Path(rel).suffix.lstrip(".")).lower() or None,
            texture_set=raw.get("texture_set"),
            udim=raw.get("udim"),
        ))
    spec = MaterialOutputSpec(
        entries=tuple(entries),
        product=value.get("product"),
        material_model=value.get("material_model"),
        metadata=dict(value.get("metadata") or {}),
    )
    if not spec.required_entries:
        raise PreconditionError("output_spec_empty", "MaterialOutputSpec requires at least one required output entry.")
    return spec


def resolve_output_inventory(spec: MaterialOutputSpec, native_inventory) -> tuple[OutputEntry, ...]:
    """Match normalized OutputEntries against native inventory metadata."""
    spec = normalize_output_spec(spec)
    if not native_inventory:
        return spec.entries
    by_usage = {}
    for item in native_inventory:
        if isinstance(item, dict) and item.get("usage"):
            by_usage.setdefault(item["usage"], []).append(item)
    resolved = []
    for entry in spec.entries:
        matches = by_usage.get(entry.usage, []) if entry.usage else []
        if len(matches) == 1:
            info = matches[0]
            resolved.append(dataclasses.replace(
                entry,
                width=entry.width or info.get("width"),
                height=entry.height or info.get("height"),
                bit_depth=entry.bit_depth or info.get("bit_depth"),
                channels=entry.channels or info.get("channels"),
            ))
        else:
            resolved.append(entry)
    return tuple(resolved)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_image_header(path):
    """Pure Python header inspector for common Substance texture formats.

    Strictly separates header verification from pixel payload verification.
    """
    file_path = Path(path)
    if not file_path.is_file():
        return {"header_verified": False, "pixel_payload_verified": False, "reader": "builtin_header",
                "file_format": None, "width": None, "height": None, "bit_depth": None,
                "channels": None, "sample_type": "unknown", "errors": ("file_missing",)}
    size = file_path.stat().st_size
    if size <= 0:
        return {"header_verified": False, "pixel_payload_verified": False, "reader": "builtin_header",
                "file_format": None, "width": None, "height": None, "bit_depth": None,
                "channels": None, "sample_type": "unknown", "errors": ("empty_file",)}
    with file_path.open("rb") as stream:
        head = stream.read(4096)
    # PNG
    if head.startswith(b"\x89PNG\r\n\x1a\n") and len(head) >= 33 and head[12:16] == b"IHDR":
        width, height, bit_depth, color_type = struct.unpack(">IIBB", head[16:26])
        channels_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
        channels = channels_map.get(color_type)
        sample_type = "uint8" if bit_depth <= 8 else "uint16" if bit_depth == 16 else "unknown"
        return {"header_verified": width > 0 and height > 0 and channels is not None,
                "pixel_payload_verified": False, "reader": "builtin_png_header",
                "file_format": "png", "width": width, "height": height, "bit_depth": bit_depth,
                "channels": channels, "sample_type": sample_type, "errors": ()}
    # EXR (OpenEXR magic 0x01312f76 little endian)
    if head.startswith(b"\x76\x2f\x31\x01") and len(head) >= 8:
        return {"header_verified": True, "pixel_payload_verified": False, "reader": "builtin_exr_magic",
                "file_format": "exr", "width": None, "height": None, "bit_depth": None,
                "channels": None, "sample_type": "unknown", "errors": ()}
    # JPEG
    if head.startswith(b"\xff\xd8"):
        pos = 2
        while pos + 4 <= len(head):
            if head[pos] != 0xFF:
                break
            while pos < len(head) and head[pos] == 0xFF:
                pos += 1
            if pos >= len(head):
                break
            marker = head[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if pos + 2 > len(head):
                break
            seg_len = struct.unpack(">H", head[pos:pos + 2])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3) and pos + 7 <= len(head):
                precision, height, width, components = struct.unpack(">BHHB", head[pos + 2:pos + 8])
                return {"header_verified": width > 0 and height > 0, "pixel_payload_verified": False,
                        "reader": "builtin_jpeg_header", "file_format": "jpeg",
                        "width": width, "height": height, "bit_depth": precision,
                        "channels": components, "sample_type": "uint8" if precision <= 8 else "uint16",
                        "errors": ()}
            pos += seg_len
        return {"header_verified": True, "pixel_payload_verified": False, "reader": "builtin_jpeg_magic",
                "file_format": "jpeg", "width": None, "height": None, "bit_depth": 8,
                "channels": None, "sample_type": "uint8", "errors": ()}
    # BMP
    if head.startswith(b"BM") and len(head) >= 30:
        width, height, _, bpp = struct.unpack("<iiHH", head[18:30])
        channels = 4 if bpp == 32 else 3 if bpp == 24 else 1 if bpp == 8 else None
        return {"header_verified": width > 0 and abs(height) > 0, "pixel_payload_verified": False,
                "reader": "builtin_bmp_header", "file_format": "bmp",
                "width": width, "height": abs(height), "bit_depth": 8 if bpp in (8, 24, 32) else None,
                "channels": channels, "sample_type": "uint8" if bpp in (8, 24, 32) else "unknown",
                "errors": ()}
    # TIFF
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return {"header_verified": True, "pixel_payload_verified": False, "reader": "builtin_tiff_magic",
                "file_format": "tiff", "width": None, "height": None, "bit_depth": None,
                "channels": None, "sample_type": "unknown", "errors": ()}
    # DDS
    if head.startswith(b"DDS ") and len(head) >= 20:
        height, width = struct.unpack("<II", head[12:20])
        return {"header_verified": width > 0 and height > 0, "pixel_payload_verified": False,
                "reader": "builtin_dds_header", "file_format": "dds",
                "width": width, "height": height, "bit_depth": None,
                "channels": None, "sample_type": "unknown", "errors": ()}
    # Radiance HDR
    if head.startswith((b"#?RADIANCE", b"#?RGBE")):
        return {"header_verified": True, "pixel_payload_verified": False, "reader": "builtin_hdr_magic",
                "file_format": "hdr", "width": None, "height": None, "bit_depth": 32,
                "channels": 3, "sample_type": "float32", "errors": ()}
    # WebP
    if len(head) >= 12 and head[0:4] == b"RIFF" and head[8:12] == b"WEBP":
        return {"header_verified": True, "pixel_payload_verified": False, "reader": "builtin_webp_magic",
                "file_format": "webp", "width": None, "height": None, "bit_depth": 8,
                "channels": None, "sample_type": "uint8", "errors": ()}
    # TGA (weak magic; only when extension is .tga/.targa and header fields sane)
    ext = file_path.suffix.lstrip(".").lower()
    if ext in ("tga", "targa") and len(head) >= 18:
        image_type = head[2]
        width, height, bpp = struct.unpack("<HHB", head[12:17])
        if image_type in (1, 2, 3, 9, 10, 11) and width > 0 and height > 0 and bpp in (8, 16, 24, 32):
            channels = {8: 1, 16: 2, 24: 3, 32: 4}.get(bpp)
            return {"header_verified": True, "pixel_payload_verified": False, "reader": "builtin_tga_header",
                    "file_format": "tga", "width": width, "height": height, "bit_depth": 8,
                    "channels": channels, "sample_type": "uint8", "errors": ()}
    # SBSAR (ZIP/archive or Substance archive magic)
    if ext == "sbsar":
        return {"header_verified": size > 16, "pixel_payload_verified": False, "reader": "builtin_sbsar_size_only",
                "file_format": "sbsar", "width": None, "height": None, "bit_depth": None,
                "channels": None, "sample_type": "unknown", "errors": ()}
    return {"header_verified": False, "pixel_payload_verified": False, "reader": "unsupported_reader",
            "file_format": None, "width": None, "height": None, "bit_depth": None,
            "channels": None, "sample_type": "unknown", "errors": ("unsupported_or_corrupt_format",)}


def observe_artifact(path, expected: OutputEntry | None = None, reader=None, *, root=None) -> ObservedArtifact:
    file_path = Path(path)
    if root is not None:
        try:
            rel = file_path.resolve().relative_to(Path(root).resolve()).as_posix()
        except ValueError:
            rel = file_path.name
    elif expected is not None:
        rel = expected.relative_path
    else:
        rel = file_path.name
    if not file_path.is_file():
        return ObservedArtifact(
            path=str(file_path), relative_path=rel, exists=False, bytes=0, sha256=None,
            file_format=None, width=None, height=None, bit_depth=None, channels=None,
            sample_type="unknown", reader="none", header_verified=False,
            pixel_payload_verified=False, errors=("file_missing",),
        )
    size = file_path.stat().st_size
    digest = _sha256_file(file_path) if size > 0 else None
    info = reader(file_path) if reader is not None else inspect_image_header(file_path)
    return ObservedArtifact(
        path=str(file_path),
        relative_path=rel,
        exists=True,
        bytes=size,
        sha256=digest,
        file_format=info.get("file_format"),
        width=info.get("width"),
        height=info.get("height"),
        bit_depth=info.get("bit_depth"),
        channels=info.get("channels"),
        sample_type=info.get("sample_type", "unknown"),
        reader=info.get("reader", "unknown"),
        header_verified=bool(info.get("header_verified", False)),
        pixel_payload_verified=bool(info.get("pixel_payload_verified", False)),
        color_space_observed=info.get("color_space_observed"),
        metadata_state="observed" if info.get("header_verified") else "unknown",
        errors=tuple(info.get("errors") or ()),
    )


def _format_alias(fmt):
    if fmt is None:
        return None
    f = fmt.lower().lstrip(".")
    return {"jpg": "jpeg", "jif": "jpeg", "jpe": "jpeg", "tif": "tiff", "targa": "tga"}.get(f, f)


def compare_output_set(spec: MaterialOutputSpec, observed) -> OutputComparison:
    spec = normalize_output_spec(spec)
    expected_by_path = {e.relative_path.casefold(): e for e in spec.entries}
    observed_by_path = {}
    collisions = []
    for item in observed:
        fold = _normalize_relative_path(item.relative_path).casefold()
        if fold in observed_by_path:
            collisions.append(item.relative_path)
        observed_by_path[fold] = item

    missing_required = []
    missing_optional = []
    spec_mismatches = []
    warnings = []
    for fold, entry in expected_by_path.items():
        art = observed_by_path.get(fold)
        if art is None or not art.exists or art.bytes <= 0:
            if entry.required:
                missing_required.append(entry.relative_path)
            else:
                missing_optional.append(entry.relative_path)
            continue
        if art.errors:
            spec_mismatches.append({"key": entry.key, "path": entry.relative_path,
                                    "reason": "artifact_errors", "errors": list(art.errors)})
        if not art.header_verified:
            spec_mismatches.append({"key": entry.key, "path": entry.relative_path,
                                    "reason": "header_unverified", "reader": art.reader})
        exp_fmt = _format_alias(entry.file_format)
        obs_fmt = _format_alias(art.file_format)
        if exp_fmt and obs_fmt and exp_fmt != obs_fmt:
            spec_mismatches.append({"key": entry.key, "path": entry.relative_path,
                                    "reason": "format_mismatch", "expected": exp_fmt, "observed": obs_fmt})
        for field in ("width", "height", "bit_depth", "channels"):
            exp_val = getattr(entry, field)
            obs_val = getattr(art, field)
            if exp_val is not None:
                if obs_val is None:
                    warnings.append(f"{entry.key}:{field}_unverified_by_{art.reader}")
                elif obs_val != exp_val:
                    spec_mismatches.append({"key": entry.key, "path": entry.relative_path,
                                            "reason": field + "_mismatch", "expected": exp_val, "observed": obs_val})
        if entry.sample_type != "unknown" and art.sample_type != "unknown" and entry.sample_type != art.sample_type:
            spec_mismatches.append({"key": entry.key, "path": entry.relative_path,
                                    "reason": "sample_type_mismatch", "expected": entry.sample_type,
                                    "observed": art.sample_type})

    unexpected = [
        item.relative_path for fold, item in observed_by_path.items()
        if fold not in expected_by_path
    ]
    matched = (
        not missing_required
        and not unexpected
        and not collisions
        and not spec_mismatches
    )
    return OutputComparison(
        matched=matched,
        expected_count=len(spec.entries),
        observed_count=len(observed),
        missing_required=tuple(sorted(missing_required)),
        missing_optional=tuple(sorted(missing_optional)),
        unexpected=tuple(sorted(unexpected)),
        collisions=tuple(sorted(collisions)),
        spec_mismatches=tuple(spec_mismatches),
        warnings=tuple(warnings),
        artifacts=tuple(observed),
    )
