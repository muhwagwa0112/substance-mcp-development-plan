"""Precision-preserving stroke evidence, per-tile RasterTileSpec, memory budget preflight,
and canonical sample-byte comparison (P01 / P02).

Pure Python helpers (RasterTileSpec, memory budget preflight, canonical 8/16-bit PNG
decode without premultiplication, EXR header-only detection, compare_canonical_samples,
capture_tiles, open_pixel_reader, compare_tiles) work without Qt or substance_painter.
"""
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import struct
import zlib

from substance_mcp_common.output_spec import inspect_image_header
from ..errors import PainterError, PreconditionError
from . import layer_export_image_headers as image_headers

SAMPLE_TYPE_BYTES = {"uint8": 1, "uint16": 2, "float16": 2, "float32": 4}
SAMPLE_TYPE_BITS = {"uint8": 8, "uint16": 16, "float16": 16, "float32": 32}
VALID_ALPHA_MODES = frozenset({"none", "straight", "premultiplied", "unknown"})
VALID_COLOR_ROLES = frozenset({"color", "data", "normal", "height", "coverage-mask", "mask", "unknown"})
DEFAULT_RASTER_MEMORY_BUDGET_BYTES = 512 * 1024 * 1024  # 512 MiB conservative live-RAM budget

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PNG_COLOR_CHANNELS = {0: 1, 2: 3, 4: 2, 6: 4}
_CHANNELS_TO_PNG_COLOR = {1: 0, 2: 4, 3: 2, 4: 6}

_CHANNEL_FORMAT_MAP = {
    "L8": (8, "uint8", 1, "png", "none"),
    "sRGB8": (8, "uint8", 4, "png", "straight"),
    "RGB8": (8, "uint8", 4, "png", "straight"),
    "RGBA8": (8, "uint8", 4, "png", "straight"),
    "L16": (16, "uint16", 1, "png", "none"),
    "RGB16": (16, "uint16", 4, "png", "straight"),
    "RGBA16": (16, "uint16", 4, "png", "straight"),
    "L16F": (16, "float16", 1, "exr", "none"),
    "RGB16F": (16, "float16", 4, "exr", "straight"),
    "L32F": (32, "float32", 1, "exr", "none"),
    "RGB32F": (32, "float32", 4, "exr", "straight"),
}


def channel_format_to_export_spec(format_name: str):
    """Map a Painter ChannelFormat member name to native (bit_depth, sample_type, channels, file_format, alpha)."""
    name = str(format_name or "")
    if name in _CHANNEL_FORMAT_MAP:
        return _CHANNEL_FORMAT_MAP[name]
    upper = name.upper()
    if "32F" in upper:
        return (32, "float32", 1 if upper.startswith("L") else 4, "exr", "none" if upper.startswith("L") else "straight")
    if "16F" in upper:
        return (16, "float16", 1 if upper.startswith("L") else 4, "exr", "none" if upper.startswith("L") else "straight")
    if "16" in upper:
        return (16, "uint16", 1 if upper.startswith("L") else 4, "png", "none" if upper.startswith("L") else "straight")
    return (8, "uint8", 1 if upper.startswith("L") else 4, "png", "none" if upper.startswith("L") else "straight")


@dataclass(frozen=True)
class RasterTileSpec:
    tile_id: int | str
    width: int
    height: int
    sample_type: str = "uint8"
    channels: int = 4
    color_role: str = "unknown"
    alpha: str = "straight"
    uv_tile: tuple[int, int] | None = None
    native_channel_name: str | None = None

    def __post_init__(self):
        if type(self.width) is not int or self.width <= 0 or type(self.height) is not int or self.height <= 0:
            raise PreconditionError("raster_tile_spec_invalid", "RasterTileSpec width and height must be positive integers.")
        if self.sample_type not in SAMPLE_TYPE_BYTES:
            raise PreconditionError("raster_tile_spec_invalid", f"Unsupported sample_type: {self.sample_type}")
        if type(self.channels) is not int or self.channels not in (1, 2, 3, 4):
            raise PreconditionError("raster_tile_spec_invalid", f"Unsupported channel count: {self.channels}")
        if self.alpha not in VALID_ALPHA_MODES:
            raise PreconditionError("raster_tile_spec_invalid", f"Unsupported alpha mode: {self.alpha}")
        if self.color_role not in VALID_COLOR_ROLES:
            raise PreconditionError("raster_tile_spec_invalid", f"Unsupported color_role: {self.color_role}")

    @property
    def bytes_per_sample(self) -> int:
        return SAMPLE_TYPE_BYTES[self.sample_type]

    @property
    def bit_depth(self) -> int:
        return SAMPLE_TYPE_BITS[self.sample_type]

    @property
    def pixel_stride_bytes(self) -> int:
        return self.channels * self.bytes_per_sample

    @property
    def row_bytes(self) -> int:
        return self.width * self.pixel_stride_bytes

    @property
    def raw_byte_size(self) -> int:
        return self.height * self.row_bytes

    def to_dict(self) -> dict:
        return {
            "tile_id": self.tile_id,
            "width": self.width,
            "height": self.height,
            "sample_type": self.sample_type,
            "bit_depth": self.bit_depth,
            "channels": self.channels,
            "color_role": self.color_role,
            "alpha": self.alpha,
            "uv_tile": list(self.uv_tile) if self.uv_tile is not None else None,
            "native_channel_name": self.native_channel_name,
            "raw_byte_size": self.raw_byte_size,
        }


@dataclass(frozen=True)
class PixelReaderCapabilities:
    supported_sample_types: frozenset[str] = frozenset({"uint8", "uint16"})
    preserves_straight_alpha: bool = True
    preserves_zero_alpha_rgb: bool = True
    supports_scanline_streaming: bool = False
    reader_name: str = "builtin_png_canonical"
    custom_decoder: object = None  # Optional callable(path, tile_spec) -> CanonicalRasterBuffer


DEFAULT_READER_CAPABILITIES = PixelReaderCapabilities()


@dataclass(frozen=True)
class CanonicalRasterBuffer:
    tile_spec: RasterTileSpec
    sample_bytes: bytes
    width: int
    height: int
    channels: int
    sample_type: str
    alpha: str
    stride_bytes: int
    canonical_sha256: str
    file_sha256: str | None = None
    file_bytes: int | None = None
    header_verified: bool = True
    pixel_payload_verified: bool = True
    reader: str = "builtin_png_canonical"
    path: str | None = None

    def pixel_at(self, x: int, y: int) -> tuple:
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise IndexError(f"Pixel ({x}, {y}) out of bounds for {self.width}x{self.height}")
        bps = SAMPLE_TYPE_BYTES[self.sample_type]
        step = self.channels * bps
        offset = y * self.stride_bytes + x * step
        chunk = self.sample_bytes[offset:offset + step]
        if self.sample_type == "uint8":
            return tuple(chunk)
        if self.sample_type == "uint16":
            return struct.unpack(f">{self.channels}H", chunk)
        if self.sample_type == "float16":
            return struct.unpack(f"<{self.channels}e", chunk)
        return struct.unpack(f"<{self.channels}f", chunk)

    def info_dict(self) -> dict:
        return {
            "tile_id": self.tile_spec.tile_id,
            "sha256": self.canonical_sha256,
            "canonical_sha256": self.canonical_sha256,
            "file_sha256": self.file_sha256,
            "width": self.width,
            "height": self.height,
            "channels": self.channels,
            "sample_type": self.sample_type,
            "bit_depth": SAMPLE_TYPE_BITS[self.sample_type],
            "alpha": self.alpha,
            "stride_bytes": self.stride_bytes,
            "encoding": f"canonical_{self.sample_type}_ch{self.channels}_{self.alpha}",
            "file_bytes": self.file_bytes,
            "header_verified": self.header_verified,
            "pixel_payload_verified": self.pixel_payload_verified,
            "reader": self.reader,
        }


@dataclass
class RasterCapture:
    tiles: dict[int | str, CanonicalRasterBuffer]
    tile_specs: tuple[RasterTileSpec, ...]
    owned_dir: str
    aggregate_sha256: str
    precision_verified: bool = True
    memory_plan: dict = field(default_factory=dict)


@dataclass
class RasterComparison:
    identical: bool
    total_changed_pixels: int
    per_tile: dict
    quality_evaluation: dict | None = None


def estimate_raster_memory_bytes(tile_specs, *, concurrent_tiles=None, capabilities=None,
                                 buffers_per_tile=2, scratch_multiplier=1.0, stream_rows=64) -> dict:
    """Compute conservative peak RAM needed for before/after tiles + decode/compare scratch (P01).

    Qt and whole-tile PNG decoders decode an entire tile buffer before handing bytes out,
    so they are always billed as whole-tile allocation (never falsely claimed as streaming).
    """
    specs = list(tile_specs)
    if not specs:
        return {"estimated_bytes": 0, "peak_single_tile_bytes": 0, "total_raw_bytes": 0,
                "concurrent_tiles": 0, "streaming_used": False}
    caps = capabilities or DEFAULT_READER_CAPABILITIES
    n_conc = len(specs) if concurrent_tiles is None else max(1, min(len(specs), int(concurrent_tiles)))
    streaming = bool(caps.supports_scanline_streaming)
    # Sort descending by tile byte cost to compute conservative worst-case concurrency window.
    per_tile_raw = sorted((s.raw_byte_size for s in specs), reverse=True)
    if streaming:
        per_tile_live = sorted(
            (min(s.height, stream_rows) * s.row_bytes * (buffers_per_tile + scratch_multiplier) for s in specs),
            reverse=True,
        )
    else:
        # Whole-tile decode: before + after + conservative decode/unfilter/scratch copy.
        factor = buffers_per_tile + scratch_multiplier
        per_tile_live = [int(math.ceil(raw * factor)) for raw in per_tile_raw]
    estimated = sum(per_tile_live[:n_conc])
    return {
        "estimated_bytes": estimated,
        "peak_single_tile_bytes": per_tile_live[0],
        "total_raw_bytes": sum(per_tile_raw),
        "concurrent_tiles": n_conc,
        "streaming_used": streaming,
    }


def preflight_raster_memory_budget(tile_specs, *, budget_bytes=DEFAULT_RASTER_MEMORY_BUDGET_BYTES,
                                   capabilities=None, max_concurrent_tiles=None,
                                   buffers_per_tile=2, scratch_multiplier=1.0) -> dict:
    """Preflight tile memory cost before any native input; never silently downsample (P01)."""
    specs = list(tile_specs)
    if not specs:
        raise PreconditionError("raster_tiles_empty", "At least one RasterTileSpec is required.")
    if budget_bytes <= 0:
        raise PreconditionError("raster_memory_budget_invalid", "Memory budget must be positive.")
    initial_conc = min(len(specs), max_concurrent_tiles or len(specs))
    plan = estimate_raster_memory_bytes(
        specs, concurrent_tiles=initial_conc, capabilities=capabilities,
        buffers_per_tile=buffers_per_tile, scratch_multiplier=scratch_multiplier,
    )
    if plan["estimated_bytes"] > budget_bytes and initial_conc > 1:
        # Step down concurrency to 1 tile at a time (before snapshot stays on disk).
        plan = estimate_raster_memory_bytes(
            specs, concurrent_tiles=1, capabilities=capabilities,
            buffers_per_tile=buffers_per_tile, scratch_multiplier=scratch_multiplier,
        )
    if plan["estimated_bytes"] > budget_bytes:
        raise PreconditionError(
            "raster_memory_budget_exceeded",
            (f"Raster evidence requires ~{plan['estimated_bytes']:,} bytes (peak single tile "
             f"{plan['peak_single_tile_bytes']:,} bytes), exceeding budget {budget_bytes:,} bytes. "
             "Refusing to silently downsample native evidence."),
            {
                "estimated_bytes": plan["estimated_bytes"],
                "peak_single_tile_bytes": plan["peak_single_tile_bytes"],
                "budget_bytes": budget_bytes,
                "streaming_used": plan["streaming_used"],
                "downsample_forbidden": True,
                "tile_specs": [s.to_dict() for s in specs],
            },
        )
    return {**plan, "budget_bytes": budget_bytes}


def canonical_sample_bytes(raw_bytes: bytes, width: int, height: int, channels: int,
                           sample_type: str, *, stride_bytes: int | None = None) -> bytes:
    """Pack sample bytes into canonical tight layout excluding any row padding (P02)."""
    if sample_type not in SAMPLE_TYPE_BYTES:
        raise PreconditionError("raster_sample_type_invalid", f"Unsupported sample_type: {sample_type}")
    row_bytes = width * channels * SAMPLE_TYPE_BYTES[sample_type]
    stride = row_bytes if stride_bytes is None else int(stride_bytes)
    if stride < row_bytes:
        raise PreconditionError("raster_stride_invalid", f"stride_bytes ({stride}) < row_bytes ({row_bytes}).")
    expected_in = stride * height
    if len(raw_bytes) != expected_in:
        raise PainterError(
            "raster_byte_length_mismatch",
            f"Expected {expected_in} raw bytes for {width}x{height}x{channels} ({sample_type}, stride={stride}), got {len(raw_bytes)}.",
        )
    if stride == row_bytes:
        return bytes(raw_bytes)
    # Strip trailing padding bytes per row so padding never affects canonical hashes.
    out = bytearray(row_bytes * height)
    for y in range(height):
        src_start = y * stride
        dst_start = y * row_bytes
        out[dst_start:dst_start + row_bytes] = raw_bytes[src_start:src_start + row_bytes]
    return bytes(out)


def canonical_sample_digest(sample_bytes: bytes, tile_spec: RasterTileSpec) -> str:
    """Hash canonical sample bytes bound to dtype, dimensions, channels, and alpha mode (P02)."""
    header = (
        f"canonical:{tile_spec.width}x{tile_spec.height}:{tile_spec.channels}:"
        f"{tile_spec.sample_type}:{tile_spec.alpha}:"
    ).encode("ascii")
    h = hashlib.sha256()
    h.update(header)
    h.update(sample_bytes)
    return h.hexdigest()


def make_canonical_buffer(tile_spec: RasterTileSpec, raw_bytes: bytes, *,
                          stride_bytes: int | None = None, file_sha256: str | None = None,
                          file_bytes: int | None = None, reader: str = "canonical_memory",
                          path: str | None = None) -> CanonicalRasterBuffer:
    packed = canonical_sample_bytes(
        raw_bytes, tile_spec.width, tile_spec.height, tile_spec.channels,
        tile_spec.sample_type, stride_bytes=stride_bytes,
    )
    digest = canonical_sample_digest(packed, tile_spec)
    return CanonicalRasterBuffer(
        tile_spec=tile_spec,
        sample_bytes=packed,
        width=tile_spec.width,
        height=tile_spec.height,
        channels=tile_spec.channels,
        sample_type=tile_spec.sample_type,
        alpha=tile_spec.alpha,
        stride_bytes=tile_spec.row_bytes,
        canonical_sha256=digest,
        file_sha256=file_sha256,
        file_bytes=file_bytes,
        header_verified=True,
        pixel_payload_verified=True,
        reader=reader,
        path=path,
    )


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _unfilter_png_scanlines(raw: bytes, width: int, height: int, bpp: int) -> bytes:
    row_bytes = width * bpp
    expected = height * (1 + row_bytes)
    if len(raw) != expected:
        raise PainterError("raster_png_corrupt", f"Decompressed PNG payload length {len(raw)} != expected {expected}.")
    out = bytearray(height * row_bytes)
    mv = memoryview(raw)
    for y in range(height):
        src_off = y * (1 + row_bytes)
        ftype = mv[src_off]
        line = mv[src_off + 1:src_off + 1 + row_bytes]
        dst_off = y * row_bytes
        prev_off = (y - 1) * row_bytes
        if ftype == 0:  # None
            out[dst_off:dst_off + row_bytes] = line
        elif ftype == 1:  # Sub
            for x in range(row_bytes):
                left = out[dst_off + x - bpp] if x >= bpp else 0
                out[dst_off + x] = (line[x] + left) & 0xFF
        elif ftype == 2:  # Up
            if y == 0:
                out[dst_off:dst_off + row_bytes] = line
            else:
                for x in range(row_bytes):
                    out[dst_off + x] = (line[x] + out[prev_off + x]) & 0xFF
        elif ftype == 3:  # Average
            for x in range(row_bytes):
                left = out[dst_off + x - bpp] if x >= bpp else 0
                up = out[prev_off + x] if y > 0 else 0
                out[dst_off + x] = (line[x] + ((left + up) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for x in range(row_bytes):
                left = out[dst_off + x - bpp] if x >= bpp else 0
                up = out[prev_off + x] if y > 0 else 0
                up_left = out[prev_off + x - bpp] if (y > 0 and x >= bpp) else 0
                out[dst_off + x] = (line[x] + _paeth(left, up, up_left)) & 0xFF
        else:
            raise PainterError("raster_png_corrupt", f"Unsupported PNG scanline filter type: {ftype}")
    return bytes(out)


def encode_png_canonical(path, width: int, height: int, channels: int,
                         sample_type: str, sample_bytes: bytes) -> Path:
    """Write a lossless non-interlaced 8-bit or 16-bit PNG preserving straight alpha & exact LSBs."""
    if sample_type not in ("uint8", "uint16"):
        raise PreconditionError("png_sample_type_unsupported", f"PNG supports uint8/uint16, not {sample_type}.")
    if channels not in _CHANNELS_TO_PNG_COLOR:
        raise PreconditionError("png_channels_unsupported", f"Unsupported PNG channel count: {channels}")
    bit_depth = 8 if sample_type == "uint8" else 16
    color_type = _CHANNELS_TO_PNG_COLOR[channels]
    packed = canonical_sample_bytes(sample_bytes, width, height, channels, sample_type)
    row_bytes = width * channels * (bit_depth // 8)
    filtered = bytearray(height * (1 + row_bytes))
    for y in range(height):
        filtered[y * (1 + row_bytes)] = 0  # Filter None
        src_start = y * row_bytes
        dst_start = y * (1 + row_bytes) + 1
        filtered[dst_start:dst_start + row_bytes] = packed[src_start:src_start + row_bytes]

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    idat = zlib.compress(bytes(filtered), level=6)
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(_PNG_SIG + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b""))
    return file_path


def decode_png_canonical(path, *, expected_spec: RasterTileSpec | None = None,
                         tile_id: int | str = "default") -> CanonicalRasterBuffer:
    """Lossless pure-Python 8/16-bit PNG decoder preserving straight alpha and alpha=0 RGB (P02)."""
    file_path = Path(path)
    if not file_path.is_file():
        raise PainterError("raster_file_missing", f"PNG raster file missing: {file_path}")
    data = file_path.read_bytes()
    file_sha = hashlib.sha256(data).hexdigest()
    file_size = len(data)
    if file_size < 33 or data[:8] != _PNG_SIG:
        raise PainterError("raster_format_mismatch", f"File is not a valid PNG: {file_path}")

    pos = 8
    ihdr_info = None
    idat_chunks = []
    saw_iend = False
    while pos + 12 <= file_size:
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        payload_start = pos + 8
        payload_end = payload_start + length
        crc_end = payload_end + 4
        if crc_end > file_size:
            raise PainterError("raster_png_corrupt", f"Truncated PNG chunk {ctype!r} in {file_path}")
        payload = data[payload_start:payload_end]
        expected_crc = struct.unpack(">I", data[payload_end:crc_end])[0]
        actual_crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            raise PainterError("raster_png_corrupt", f"CRC mismatch in PNG chunk {ctype!r}")
        if ctype == b"IHDR":
            if length != 13:
                raise PainterError("raster_png_corrupt", "Invalid PNG IHDR length.")
            width, height, depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", payload)
            if comp != 0 or filt != 0 or interlace not in (0, 1):
                raise PainterError("raster_png_corrupt", "Invalid PNG compression/filter/interlace fields.")
            if interlace != 0:
                raise PainterError("pixel_precision_reader_unavailable", "Interlaced PNG is not supported by canonical lossless reader.")
            if color_type not in _PNG_COLOR_CHANNELS or depth not in (8, 16):
                raise PainterError("pixel_precision_reader_unavailable",
                                   f"Unsupported PNG color_type={color_type} bit_depth={depth} for canonical decode.")
            ihdr_info = (width, height, depth, color_type)
        elif ctype == b"IDAT":
            idat_chunks.append(payload)
        elif ctype == b"IEND":
            saw_iend = True
            break
        pos = crc_end

    if ihdr_info is None or not idat_chunks or not saw_iend:
        raise PainterError("raster_png_corrupt", f"Incomplete PNG structure in {file_path}")

    width, height, depth, color_type = ihdr_info
    channels = _PNG_COLOR_CHANNELS[color_type]
    sample_type = "uint8" if depth == 8 else "uint16"
    alpha_mode = "straight" if color_type in (4, 6) else "none"
    bpp = channels * (depth // 8)
    raw_scanlines = zlib.decompress(b"".join(idat_chunks))
    packed = _unfilter_png_scanlines(raw_scanlines, width, height, bpp)

    if expected_spec is not None:
        if (width != expected_spec.width or height != expected_spec.height
                or channels != expected_spec.channels or sample_type != expected_spec.sample_type):
            raise PainterError(
                "raster_spec_mismatch",
                (f"Decoded PNG ({width}x{height} ch={channels} {sample_type}) disagrees with "
                 f"expected RasterTileSpec ({expected_spec.width}x{expected_spec.height} "
                 f"ch={expected_spec.channels} {expected_spec.sample_type})."),
                {"expected": expected_spec.to_dict(),
                 "observed": {"width": width, "height": height, "channels": channels,
                              "sample_type": sample_type, "alpha": alpha_mode}},
            )
        spec = expected_spec
    else:
        spec = RasterTileSpec(
            tile_id=tile_id, width=width, height=height, sample_type=sample_type,
            channels=channels, color_role="unknown", alpha=alpha_mode,
        )

    digest = canonical_sample_digest(packed, spec)
    return CanonicalRasterBuffer(
        tile_spec=spec,
        sample_bytes=packed,
        width=width,
        height=height,
        channels=channels,
        sample_type=sample_type,
        alpha=spec.alpha,
        stride_bytes=width * bpp,
        canonical_sha256=digest,
        file_sha256=file_sha,
        file_bytes=file_size,
        header_verified=True,
        pixel_payload_verified=True,
        reader="builtin_png_canonical",
        path=str(file_path),
    )


class PixelReader:
    """Explicit precision-preserving tile pixel reader (P01 / P02)."""

    def __init__(self, path: Path, tile_spec: RasterTileSpec, capabilities: PixelReaderCapabilities, header_info: dict):
        self.path = Path(path)
        self.tile_spec = tile_spec
        self.capabilities = capabilities
        self.header_info = header_info

    def read_buffer(self) -> CanonicalRasterBuffer:
        if self.capabilities.custom_decoder is not None:
            return self.capabilities.custom_decoder(self.path, self.tile_spec)
        fmt = self.header_info.get("format") or self.header_info.get("file_format")
        if fmt == "png":
            return decode_png_canonical(self.path, expected_spec=self.tile_spec, tile_id=self.tile_spec.tile_id)
        raise PainterError(
            "pixel_precision_reader_unavailable",
            f"No lossless pixel reader available for format '{fmt}' and sample_type '{self.tile_spec.sample_type}'.",
            {"path": str(self.path), "format": fmt, "sample_type": self.tile_spec.sample_type,
             "header_verified": bool(self.header_info.get("header_verified", True)),
             "pixel_payload_verified": False},
        )


def open_pixel_reader(path, tile_spec: RasterTileSpec,
                      capabilities: PixelReaderCapabilities | None = None) -> PixelReader:
    """Open a verified precision-preserving PixelReader or fail honestly if unavailable (P02)."""
    file_path = Path(path)
    if not file_path.is_file():
        raise PainterError("missing_baseline_tile", f"Expected tile file does not exist: {file_path}",
                           {"tile_id": tile_spec.tile_id, "path": str(file_path)})
    caps = capabilities or DEFAULT_READER_CAPABILITIES
    ext = file_path.suffix.lower()
    file_size = file_path.stat().st_size
    if file_size <= 0:
        raise PainterError("missing_baseline_tile", f"Tile file is empty: {file_path}",
                           {"tile_id": tile_spec.tile_id, "path": str(file_path)})

    if ext == ".exr":
        try:
            header_info = image_headers.exr_header(file_path, file_size)
        except (ValueError, PainterError) as exc:
            raise PainterError("raster_header_invalid", str(exc), {"path": str(file_path)}) from exc
        header_info["header_verified"] = True
        header_info["pixel_payload_verified"] = False
        # Determine EXR channel pixel types from header
        exr_types = {c["pixel_type"] for c in header_info["exr"]["channels"]}
        inferred_sample = "float32" if "FLOAT" in exr_types else ("float16" if "HALF" in exr_types else "uint16")
        if (header_info["width"] != tile_spec.width or header_info["height"] != tile_spec.height):
            raise PainterError("raster_spec_mismatch", "EXR header dimensions disagree with RasterTileSpec.",
                               {"expected": tile_spec.to_dict(), "observed": header_info})
        if tile_spec.sample_type not in caps.supported_sample_types or inferred_sample not in caps.supported_sample_types:
            raise PainterError(
                "pixel_precision_reader_unavailable",
                (f"EXR header/chunk bounds verified ({inferred_sample}), but runtime reader '{caps.reader_name}' "
                 f"only supports {sorted(caps.supported_sample_types)}; refusing lossy downconversion."),
                {"path": str(file_path), "file_format": "exr", "sample_type": inferred_sample,
                 "expected_sample_type": tile_spec.sample_type, "header_verified": True,
                 "pixel_payload_verified": False, "reader": caps.reader_name},
            )
        return PixelReader(file_path, tile_spec, caps, header_info)

    if ext == ".png":
        try:
            header_info = image_headers.png_header(file_path)
        except (ValueError, PainterError) as exc:
            raise PainterError("raster_header_invalid", str(exc), {"path": str(file_path)}) from exc
        header_info["header_verified"] = True
        header_info["pixel_payload_verified"] = False
        depth = header_info["png"]["bit_depth"]
        color_type = header_info["png"]["color_type"]
        observed_sample = "uint8" if depth == 8 else ("uint16" if depth == 16 else "unknown")
        observed_channels = _PNG_COLOR_CHANNELS.get(color_type)
        if (header_info["width"] != tile_spec.width or header_info["height"] != tile_spec.height
                or observed_channels != tile_spec.channels or observed_sample != tile_spec.sample_type):
            raise PainterError(
                "raster_spec_mismatch",
                "PNG header dimensions/channels/bit-depth disagree with RasterTileSpec.",
                {"expected": tile_spec.to_dict(),
                 "observed": {"width": header_info["width"], "height": header_info["height"],
                              "channels": observed_channels, "sample_type": observed_sample}},
            )
    else:
        header_info = inspect_image_header(file_path)
        if not header_info.get("header_verified"):
            raise PainterError("raster_header_invalid", f"Unverified raster format: {file_path}", header_info)

    if tile_spec.sample_type not in caps.supported_sample_types:
        raise PainterError(
            "pixel_precision_reader_unavailable",
            f"Reader '{caps.reader_name}' cannot preserve sample_type '{tile_spec.sample_type}'.",
            {"path": str(file_path), "sample_type": tile_spec.sample_type,
             "supported_sample_types": sorted(caps.supported_sample_types),
             "header_verified": True, "pixel_payload_verified": False},
        )
    if tile_spec.alpha == "straight" and (not caps.preserves_straight_alpha or not caps.preserves_zero_alpha_rgb):
        raise PainterError(
            "pixel_precision_reader_unavailable",
            f"Reader '{caps.reader_name}' premultiplies or destroys straight-alpha/alpha=0 RGB samples.",
            {"path": str(file_path), "alpha": tile_spec.alpha, "reader": caps.reader_name},
        )
    return PixelReader(file_path, tile_spec, caps, header_info)


def compare_canonical_samples(before_buf: CanonicalRasterBuffer,
                              after_buf: CanonicalRasterBuffer,
                              *, max_diff_coords: int = 4096) -> dict:
    """Exact sample-byte comparison preserving 16-bit 1-LSB and alpha=0 RGB differences (P02)."""
    if (before_buf.width != after_buf.width or before_buf.height != after_buf.height
            or before_buf.channels != after_buf.channels
            or before_buf.sample_type != after_buf.sample_type
            or before_buf.alpha != after_buf.alpha):
        raise PainterError(
            "raster_spec_mismatch",
            "Cannot compare canonical buffers with different dimensions, channels, sample_type, or alpha mode.",
            {"before": before_buf.info_dict(), "after": after_buf.info_dict()},
        )
    bps = SAMPLE_TYPE_BYTES[before_buf.sample_type]
    step = before_buf.channels * bps
    b_bytes = before_buf.sample_bytes
    a_bytes = after_buf.sample_bytes
    total_pixels = before_buf.width * before_buf.height
    if b_bytes == a_bytes:
        return {
            "identical": True,
            "changed_pixels": 0,
            "total_pixels": total_pixels,
            "changed_coords": [],
            "changed_coords_truncated": False,
            "first_diff": None,
            "sample_type": before_buf.sample_type,
            "channels": before_buf.channels,
            "alpha": before_buf.alpha,
            "precision_preserved": True,
            "before_canonical_sha256": before_buf.canonical_sha256,
            "after_canonical_sha256": after_buf.canonical_sha256,
        }
    changed = 0
    coords = []
    truncated = False
    first_diff = None
    width = before_buf.width
    for idx in range(total_pixels):
        off = idx * step
        if b_bytes[off:off + step] != a_bytes[off:off + step]:
            changed += 1
            x = idx % width
            y = idx // width
            if first_diff is None:
                first_diff = {
                    "x": x, "y": y,
                    "before": list(before_buf.pixel_at(x, y)),
                    "after": list(after_buf.pixel_at(x, y)),
                }
            if len(coords) < max_diff_coords:
                coords.append((x, y))
            else:
                truncated = True
    return {
        "identical": False,
        "changed_pixels": changed,
        "total_pixels": total_pixels,
        "changed_coords": coords,
        "changed_coords_truncated": truncated,
        "first_diff": first_diff,
        "sample_type": before_buf.sample_type,
        "channels": before_buf.channels,
        "alpha": before_buf.alpha,
        "precision_preserved": True,
        "before_canonical_sha256": before_buf.canonical_sha256,
        "after_canonical_sha256": after_buf.canonical_sha256,
    }


def capture_tiles(target, tile_specs, owned_dir, *, exporter=None,
                  capabilities: PixelReaderCapabilities | None = None,
                  budget_bytes: int = DEFAULT_RASTER_MEMORY_BUDGET_BYTES,
                  cancel_check=None) -> RasterCapture:
    """Preflight memory budget, export/locate per-tile rasters, and decode tile-by-tile (P01/P02)."""
    specs = tuple(tile_specs)
    plan = preflight_raster_memory_budget(specs, budget_bytes=budget_bytes, capabilities=capabilities)
    out_dir = Path(owned_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if cancel_check is not None and cancel_check():
        raise PainterError("raster_capture_cancelled", "Raster capture cancelled before export.")
    tile_paths = exporter(target, specs, out_dir) if exporter is not None else {}
    tiles = {}
    identity = []
    for spec in specs:
        if cancel_check is not None and cancel_check():
            raise PainterError("raster_capture_cancelled", f"Raster capture cancelled before reading tile {spec.tile_id}.")
        tile_path = tile_paths.get(spec.tile_id) if isinstance(tile_paths, dict) else None
        if tile_path is None:
            ext = "exr" if spec.sample_type in ("float16", "float32") else "png"
            tile_path = out_dir / f"tile.{spec.tile_id}.{ext}"
        tile_path = Path(tile_path)
        if not tile_path.is_file():
            raise PainterError(
                "missing_baseline_tile",
                f"Expected tile {spec.tile_id} is missing; refusing to synthesize a blank buffer.",
                {"tile_id": spec.tile_id, "expected_path": str(tile_path)},
            )
        reader = open_pixel_reader(tile_path, spec, capabilities=capabilities)
        buf = reader.read_buffer()
        tiles[spec.tile_id] = buf
        identity.append({
            "tile_id": spec.tile_id, "width": buf.width, "height": buf.height,
            "channels": buf.channels, "sample_type": buf.sample_type, "alpha": buf.alpha,
            "canonical_sha256": buf.canonical_sha256,
        })
    agg = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return RasterCapture(
        tiles=tiles, tile_specs=specs, owned_dir=str(out_dir),
        aggregate_sha256=agg, precision_verified=True, memory_plan=plan,
    )


def compare_tiles(before, after, quality_contract=None, *,
                  budget_bytes: int = DEFAULT_RASTER_MEMORY_BUDGET_BYTES,
                  cancel_check=None) -> RasterComparison:
    """Compare per-tile before/after RasterCaptures with optional StrokeQualityContract (P01/P02/P03)."""
    before_map = before.tiles if isinstance(before, RasterCapture) else dict(before)
    after_map = after.tiles if isinstance(after, RasterCapture) else dict(after)
    if set(before_map.keys()) != set(after_map.keys()):
        raise PainterError(
            "raster_tile_set_mismatch",
            "Before and after tile sets do not match.",
            {"before_tiles": sorted(map(str, before_map.keys())),
             "after_tiles": sorted(map(str, after_map.keys()))},
        )
    specs = [buf.tile_spec for buf in before_map.values()]
    preflight_raster_memory_budget(specs, budget_bytes=budget_bytes)
    per_tile = {}
    total_changed = 0
    for tile_id in before_map:
        if cancel_check is not None and cancel_check():
            raise PainterError("raster_compare_cancelled", f"Comparison cancelled before tile {tile_id}.")
        diff = compare_canonical_samples(before_map[tile_id], after_map[tile_id])
        per_tile[tile_id] = diff
        total_changed += diff["changed_pixels"]
    quality = None
    if quality_contract is not None:
        from .paint_layer_raster import evaluate_stroke_quality
        quality = evaluate_stroke_quality(before_map, after_map, quality_contract)
    return RasterComparison(
        identical=(total_changed == 0),
        total_changed_pixels=total_changed,
        per_tile=per_tile,
        quality_evaluation=quality,
    )


# ---------------------------------------------------------------------------
# Painter-native integration helpers (preserve backwards-compatible signatures)
# ---------------------------------------------------------------------------

def tile_coordinates(stack):
    tiles = sorted((tile.u, tile.v) for tile in stack.material().all_uv_tiles())
    if (not tiles or len(set(tiles)) != len(tiles)
            or any(u < 0 or u > 9 or v < 0 for u, v in tiles)):
        raise PreconditionError("paint_udim_tiles_invalid", "UDIM evidence requires unique native tiles with U=0..9 and nonnegative V.")
    return tiles


def tile_specs_for_stack(stack, *, sample_type="uint8", channels=4, color_role="unknown",
                         alpha="straight", resolution_override=None) -> list[RasterTileSpec]:
    """Build per-tile RasterTileSpec list respecting individual UDIM tile resolutions (P01)."""
    material = stack.material()
    if material.has_uv_tiles():
        specs = []
        for tile in sorted(material.all_uv_tiles(), key=lambda t: (t.u, t.v)):
            udim = 1001 + tile.u + 10 * tile.v
            if resolution_override is not None:
                w = h = int(resolution_override)
            else:
                res = tile.get_resolution()
                w, h = int(res.width), int(res.height)
            specs.append(RasterTileSpec(
                tile_id=udim, width=w, height=h, sample_type=sample_type,
                channels=channels, color_role=color_role, alpha=alpha,
                uv_tile=(tile.u, tile.v),
            ))
        return specs
    if resolution_override is not None:
        w = h = int(resolution_override)
    else:
        res = material.get_resolution()
        w, h = int(res.width), int(res.height)
    return [RasterTileSpec(tile_id="default", width=w, height=h, sample_type=sample_type,
                           channels=channels, color_role=color_role, alpha=alpha, uv_tile=(0, 0))]


def paths(path, tiles, *, ext=".png"):
    return [path.with_name(path.stem + "." + str(1001 + u + 10 * v) + ext) for u, v in tiles]


def _decode(path, resolution, *, tile_spec: RasterTileSpec | None = None,
            capabilities: PixelReaderCapabilities | None = None):
    """Precision-preserving decode without forced RGBA8888 premultiplied downconversion (P02)."""
    file_path = Path(path)
    if tile_spec is not None:
        reader = open_pixel_reader(file_path, tile_spec, capabilities=capabilities)
        buf = reader.read_buffer()
        return buf.sample_bytes, buf.info_dict()

    if isinstance(resolution, (tuple, list)) and len(resolution) == 2:
        exp_w, exp_h = int(resolution[0]), int(resolution[1])
    else:
        exp_w = exp_h = int(resolution)

    ext = file_path.suffix.lower()
    if ext == ".png":
        buf = decode_png_canonical(file_path)
        if (buf.width, buf.height) != (exp_w, exp_h):
            raise PainterError("raster_read_failed",
                               f"Decoded PNG dimensions {buf.width}x{buf.height} != requested {exp_w}x{exp_h}.")
        return buf.sample_bytes, buf.info_dict()

    if ext == ".exr":
        # Open via open_pixel_reader so EXR reports pixel_precision_reader_unavailable honestly.
        hdr = image_headers.exr_header(file_path, file_path.stat().st_size)
        exr_types = {c["pixel_type"] for c in hdr["exr"]["channels"]}
        stype = "float32" if "FLOAT" in exr_types else "float16"
        spec = RasterTileSpec(tile_id="default", width=exp_w, height=exp_h,
                              sample_type=stype, channels=min(4, max(1, len(hdr["exr"]["channels"]))),
                              alpha="straight" if hdr["has_alpha"] else "none")
        reader = open_pixel_reader(file_path, spec, capabilities=capabilities)
        buf = reader.read_buffer()
        return buf.sample_bytes, buf.info_dict()

    raise PainterError("pixel_precision_reader_unavailable",
                       f"Unsupported image extension '{ext}' for precision-preserving raster decode.")


def _resolve_channel_export_depth(stack, channel, explicit_bit_depth=None):
    if explicit_bit_depth is not None:
        if explicit_bit_depth == 32:
            return (32, "float32", 4, "exr", "straight")
        if explicit_bit_depth == 16:
            return (16, "uint16", 4, "png", "straight")
        return (8, "uint8", 4, "png", "straight")
    if stack is not None:
        try:
            for ch_type, ch_obj in stack.all_channels().items():
                name = getattr(ch_type, "name", str(ch_type))
                if name.lower() == str(channel).lower():
                    fmt_name = getattr(ch_obj.format(), "name", str(ch_obj.format()))
                    return channel_format_to_export_spec(fmt_name)
        except Exception:
            pass
    return (8, "uint8", 4, "png", "straight")


def capture(uid, channel, resolution, path, *, stack=None, bit_depth=None,
            tile_specs=None, budget_bytes=DEFAULT_RASTER_MEMORY_BUDGET_BYTES,
            capabilities=None):
    from . import output
    depth, sample_type, channels, file_format, alpha = _resolve_channel_export_depth(stack, channel, bit_depth)
    if stack is None:
        spec = tile_specs[0] if tile_specs else RasterTileSpec(
            tile_id="default", width=int(resolution), height=int(resolution),
            sample_type=sample_type, channels=channels, alpha=alpha,
        )
        preflight_raster_memory_budget([spec], budget_bytes=budget_bytes, capabilities=capabilities)
        output._js("export_map", {"kind": "data", "data_path": [uid, channel], "path": str(path),
                   "map_info": {"resolution": [spec.width, spec.height], "keepAlpha": True,
                                "padding": "Transparent", "bitDepth": spec.bit_depth}})
        return _decode(path, (spec.width, spec.height), capabilities=capabilities)

    from substance_painter import export
    tiles = tile_coordinates(stack)
    specs = list(tile_specs) if tile_specs is not None else tile_specs_for_stack(
        stack, sample_type=sample_type, channels=channels, alpha=alpha,
        resolution_override=resolution,
    )
    preflight_raster_memory_budget(specs, budget_bytes=budget_bytes, capabilities=capabilities)
    path.parent.mkdir(parents=True, exist_ok=True)
    ext = "." + file_format
    expected = paths(path, tiles, ext=ext)
    if any(file.exists() for file in expected):
        raise PainterError("raster_path_not_private", "Native raster evidence must use fresh private files.")

    from ..codec import texture_set_name
    root = texture_set_name(stack.material()) + ("/" + stack.name() if stack.name() else "")
    # Group export presets by tile resolution so mixed UDIM resolutions (e.g. 4K + 2K) export cleanly at native resolution!
    export_presets = []
    export_list = []
    for idx, spec in enumerate(specs):
        if spec.width <= 0 or spec.width & (spec.width - 1) or spec.height <= 0 or spec.height & (spec.height - 1):
            raise PreconditionError("paint_udim_raster_limit", "UDIM evidence requires power-of-two tile dimensions.")
        preset_name = f"Painter MCP UDIM evidence {idx}"
        exp_w, exp_h = int(math.log2(spec.width)), int(math.log2(spec.height))
        depth_str = "32F" if spec.sample_type == "float32" else ("16F" if spec.sample_type == "float16" else str(spec.bit_depth))
        export_presets.append({
            "name": preset_name,
            "maps": [{
                "fileName": path.stem + ".$udim",
                "channels": [{"destChannel": component, "srcChannel": component,
                              "srcMapType": "documentMap", "srcMapName": channel} for component in "RGBA"],
                "parameters": {"fileFormat": file_format, "bitDepth": depth_str, "dithering": False,
                               "sizeLog2": [exp_w, exp_h], "paddingAlgorithm": "transparent", "dilationDistance": 0},
            }],
        })
        export_list.append({
            "rootPath": root,
            "exportPreset": preset_name,
            "filter": {"uvTiles": [list(spec.uv_tile)]},
        })
    config = {
        "exportShaderParams": False,
        "exportPath": str(path.parent),
        "defaultExportPreset": export_presets[0]["name"],
        "exportPresets": export_presets,
        "exportList": export_list,
    }
    result = export.export_project_textures(config)
    actual = {Path(file).resolve() for files in result.textures.values() for file in files}
    if result.status != export.ExportStatus.Success or actual != {file.resolve() for file in expected}:
        raise PainterError("paint_udim_export_failed", "The public texture exporter did not return every requested stack tile.",
                           {"native_status": result.status.name, "message": result.message})
    if tile_coordinates(stack) != tiles:
        raise PainterError("paint_udim_tiles_changed", "The native UV tile set changed during evidence export.")
    pixels, records = [], []
    for spec, file in zip(specs, expected):
        raster, info = _decode(file, (spec.width, spec.height), capabilities=capabilities)
        pixels.append(raster)
        u, v = spec.uv_tile
        records.append({"udim": 1001 + u + 10 * v, "uv_tile": [u, v], **info})
    identity = [{key: item[key] for key in ("udim", "uv_tile", "sha256", "width", "height", "sample_type", "channels", "alpha")}
                for item in records]
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    first = records[0]
    return b"".join(pixels), {
        "sha256": digest,
        "width": first["width"] if len({r["width"] for r in records}) == 1 else None,
        "height": first["height"] if len({r["height"] for r in records}) == 1 else None,
        "mixed_tile_resolutions": len({(r["width"], r["height"]) for r in records}) > 1,
        "encoding": first["encoding"],
        "sample_type": first["sample_type"],
        "channels": first["channels"],
        "alpha": first["alpha"],
        "raster_scope": "composed_stack_channel",
        "tiles": records,
        "file_bytes": sum(item["file_bytes"] for item in records),
    }
