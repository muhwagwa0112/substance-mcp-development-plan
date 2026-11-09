"""Bounded native image inspection; no pixel conversion or EXR decompression.

EXR layout, including little-endian attributes and chunk envelopes:
https://openexr.com/en/latest/OpenEXRFileLayout.html
Alpha channel naming convention (presence does not establish transparency):
https://openexr.com/en/latest/TechnicalIntroduction.html

Only regular single-part scanlines and single-level tiles are supported here.
Header/chunk-envelope checks cannot establish compressed pixel integrity.
Painter's native EXR support does not imply an installed Qt EXR decoder;
the caller reports the actual Qt decode result separately.
"""
import io
import math
import struct
import zlib

from ..errors import PainterError


MAX_FILE_BYTES = 1024 * 1024 * 1024
MAX_EXPORT_BYTES = 4 * MAX_FILE_BYTES
MAX_EXPORT_FILES = 4096
MAX_IMAGE_DIMENSION = 16384
MAX_IMAGE_PIXELS = 64 * 1024 * 1024
MAX_HEADER_BYTES = 1024 * 1024
MAX_EXR_CHANNELS = 64
MAX_EXR_CHUNKS = 65536

# Compression enum -> (name, scanlines per chunk), not a pixel codec.
_COMPRESSION = (
    ("NONE", 1), ("RLE", 1), ("ZIPS", 1), ("ZIP", 16), ("PIZ", 32),
    ("PXR24", 16), ("B44", 32), ("B44A", 32), ("DWAA", 32),
    ("DWAB", 256), ("HTJ2K256", 256), ("HTJ2K32", 32),
)
_PIXEL_TYPES = ("UINT", "HALF", "FLOAT")


def check_dimensions(width, height):
    if (width <= 0 or height <= 0 or max(width, height) > MAX_IMAGE_DIMENSION
            or width * height > MAX_IMAGE_PIXELS):
        raise PainterError("layer_export_size_limit", "Native image dimensions exceed the layer export limits.",
                           {"width": width, "height": height, "max_dimension": MAX_IMAGE_DIMENSION,
                            "max_pixels": MAX_IMAGE_PIXELS})


def _read(stream, size):
    value = stream.read(size)
    if len(value) != size:
        raise ValueError("Truncated image header or chunk envelope.")
    return value


def _name(stream, limit):
    value = bytearray()
    for _ in range(limit + 1):
        char = _read(stream, 1)
        if char == b"\0":
            return bytes(value)
        value.extend(char)
    raise ValueError("EXR name exceeds its version flag's length limit.")


def png_header(path):
    with path.open("rb") as stream:
        header = _read(stream, 33)
    if header[:8] != b"\x89PNG\r\n\x1a\n":
        raise PainterError("layer_export_format_mismatch", "Native .png output has no PNG signature.")
    if header[8:16] != b"\0\0\0\rIHDR":
        raise ValueError("Native .png output has no PNG IHDR.")
    if zlib.crc32(header[12:29]) != struct.unpack(">I", header[29:33])[0]:
        raise ValueError("PNG IHDR checksum differs.")
    width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", header[16:29])
    depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
    if depth not in depths.get(color, ()) or compression or filtering or interlace not in (0, 1):
        raise ValueError("Invalid PNG IHDR fields.")
    check_dimensions(width, height)
    return {"width": width, "height": height, "format": "png",
            "png": {"bit_depth": depth, "color_type": color}}


def _channels(value, name_limit):
    stream = io.BytesIO(value)
    result, seen = [], set()
    while True:
        name = _name(stream, name_limit)
        if not name:
            if stream.tell() != len(value) or not result:
                raise ValueError("Empty EXR channels or trailing channel-list bytes.")
            return result
        if name in seen or len(result) >= MAX_EXR_CHANNELS:
            raise ValueError("Duplicate EXR channel or channel count limit exceeded.")
        seen.add(name)
        pixel_type, linear, reserved, xs, ys = struct.unpack("<iB3sii", _read(stream, 16))
        if pixel_type not in range(3) or linear not in (0, 1) or reserved != b"\0\0\0" or min(xs, ys) <= 0:
            raise ValueError("Invalid EXR channel description.")
        # Preserve arbitrary single-byte names without inventing SDK aliases.
        try:
            text, encoding = name.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            text, encoding = name.decode("latin-1"), "latin-1"
        result.append({"name": text, "name_encoding": encoding, "pixel_type": _PIXEL_TYPES[pixel_type],
                       "p_linear": bool(linear), "x_sampling": xs, "y_sampling": ys})


def exr_header(path, file_size):
    """Check headers, complete chunk references and bounds; never unpack pixels."""
    with path.open("rb") as stream:
        magic, version = struct.unpack("<II", _read(stream, 8))
        if magic != 20000630:
            raise PainterError("layer_export_format_mismatch", "Native .exr output has no OpenEXR signature.")
        if (version & 255) != 2 or version & ~(255 | 0x1e00):
            raise ValueError("Unsupported OpenEXR version or unknown flags.")
        if version & 0x1800:
            raise PainterError("layer_export_exr_unsupported", "Multipart and deep EXR outputs are not supported.")
        tiled = bool(version & 0x200)
        name_limit = 255 if version & 0x400 else 31
        attributes = {}
        while True:
            name = _name(stream, name_limit)
            if not name:
                break
            kind = _name(stream, name_limit)
            length = struct.unpack("<i", _read(stream, 4))[0]
            if (not kind or name in attributes or len(attributes) >= 256 or length < 0
                    or stream.tell() + length + 1 > MAX_HEADER_BYTES):
                raise ValueError("Invalid, duplicate or oversized EXR header attribute.")
            attributes[name] = (kind, _read(stream, length))

        def attribute(name, kind, size=None):
            actual_kind, value = attributes.get(name, (None, b""))
            if actual_kind != kind or (size is not None and len(value) != size):
                raise ValueError("Missing or invalid EXR attribute: " + name.decode("ascii"))
            return value

        channels = _channels(attribute(b"channels", b"chlist"), name_limit)
        data = struct.unpack("<4i", attribute(b"dataWindow", b"box2i", 16))
        display = struct.unpack("<4i", attribute(b"displayWindow", b"box2i", 16))
        xmin, ymin, xmax, ymax = data
        width, height = xmax - xmin + 1, ymax - ymin + 1
        check_dimensions(width, height)
        if display[2] < display[0] or display[3] < display[1]:
            raise ValueError("Invalid EXR displayWindow.")
        check_dimensions(display[2] - display[0] + 1, display[3] - display[1] + 1)
        compression = attribute(b"compression", b"compression", 1)[0]
        if compression >= len(_COMPRESSION):
            raise PainterError("layer_export_exr_unsupported", "Unknown EXR compression; no chunk layout is assumed.")
        compression_name, lines = _COMPRESSION[compression]
        line_order = attribute(b"lineOrder", b"lineOrder", 1)[0]
        if line_order not in (0, 1, 2) or (not tiled and line_order == 2):
            raise ValueError("Invalid EXR line order.")
        aspect = struct.unpack("<f", attribute(b"pixelAspectRatio", b"float", 4))[0]
        center = struct.unpack("<2f", attribute(b"screenWindowCenter", b"v2f", 8))
        screen_width = struct.unpack("<f", attribute(b"screenWindowWidth", b"float", 4))[0]
        if not all(math.isfinite(v) for v in (aspect, *center, screen_width)) or aspect <= 0 or screen_width < 0:
            raise ValueError("Invalid EXR screen window or pixel aspect ratio.")
        if b"type" in attributes:
            expected_type = b"tiledimage" if tiled else b"scanlineimage"
            if attribute(b"type", b"string") != expected_type:
                raise ValueError("EXR type disagrees with its version flags.")
        decoded_bytes = sum(
            (xmax // c["x_sampling"] - (xmin - 1) // c["x_sampling"])
            * (ymax // c["y_sampling"] - (ymin - 1) // c["y_sampling"])
            * (2 if c["pixel_type"] == "HALF" else 4) for c in channels)
        if decoded_bytes > MAX_FILE_BYTES:
            raise PainterError("layer_export_size_limit", "EXR declared sample storage exceeds 1 GiB.")
        tile_description = None
        if tiled:
            tx, ty, mode = struct.unpack("<IIB", attribute(b"tiles", b"tiledesc", 9))
            if not tx or not ty or mode & ~0x10:
                raise PainterError("layer_export_exr_unsupported", "Only EXR tiles with one resolution level are supported.")
            nx, ny = (width + tx - 1) // tx, (height + ty - 1) // ty
            chunk_count = nx * ny
            tile_description = {"width": tx, "height": ty, "level_mode": "one_level", "round_up": bool(mode & 0x10)}
        else:
            chunk_count = (height + lines - 1) // lines
        if chunk_count > MAX_EXR_CHUNKS:
            raise PainterError("layer_export_size_limit", "EXR chunk count exceeds 65536.")
        if b"chunkCount" in attributes and struct.unpack("<i", attribute(b"chunkCount", b"int", 4))[0] != chunk_count:
            raise ValueError("EXR chunkCount disagrees with the image layout.")
        table_start = stream.tell()
        data_start = table_start + 8 * chunk_count
        envelope_size = 20 if tiled else 8
        if data_start + chunk_count * (envelope_size + 1) > file_size:
            raise ValueError("Truncated EXR offset table or missing pixel blocks.")
        offsets = struct.unpack("<" + str(chunk_count) + "Q", _read(stream, chunk_count * 8))
        spans = []
        for index, offset in enumerate(offsets):
            if offset < data_start or offset + envelope_size > file_size:
                raise ValueError("EXR chunk points outside its pixel data region.")
            stream.seek(offset)
            if tiled:
                x, y, lx, ly, size = struct.unpack("<5i", _read(stream, 20))
                if (x, y, lx, ly) != (index % nx, index // nx, 0, 0):
                    raise ValueError("EXR tile block is duplicate, missing or misplaced.")
            else:
                y, size = struct.unpack("<2i", _read(stream, 8))
                if y != ymin + index * lines:
                    raise ValueError("EXR scanline block is duplicate, missing or misplaced.")
            end = offset + envelope_size + size
            if size <= 0 or end > file_size:
                raise ValueError("EXR pixel block is empty or truncated.")
            spans.append((offset, end))
        spans.sort()
        if any(left[1] > right[0] for left, right in zip(spans, spans[1:])):
            raise ValueError("EXR chunk references overlap or are duplicated.")
    alpha = [c["name"] for c in channels if c["name"].rsplit(".", 1)[-1] in ("A", "AR", "AG", "AB")]
    return {"width": width, "height": height, "format": "exr", "has_alpha": bool(alpha),
            "alpha_source": "exr_header_channel_names", "exr": {
                "version": 2, "flags": version & ~255, "storage": "tiled" if tiled else "scanline",
                "data_window": {"min": list(data[:2]), "max": list(data[2:])},
                "display_window": {"min": list(display[:2]), "max": list(display[2:])},
                "channels": channels, "alpha_channels": alpha, "compression": compression_name,
                "compression_id": compression, "line_order": line_order,
                "tiles": tile_description, "chunk_count": chunk_count,
                "chunk_bounds_verified": True, "pixel_payload_verified": False}}
