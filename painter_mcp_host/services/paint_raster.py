"""Decoded stroke evidence through documented layer or UDIM stack exports."""
import hashlib
import json
import math
from pathlib import Path

from PySide6.QtGui import QImage, QImageReader
from substance_painter import export
from ..errors import PainterError, PreconditionError
from . import output


def tile_coordinates(stack):
    tiles = sorted((tile.u, tile.v) for tile in stack.material().all_uv_tiles())
    if (not tiles or len(set(tiles)) != len(tiles)
            or any(u < 0 or u > 9 or v < 0 for u, v in tiles)):
        raise PreconditionError("paint_udim_tiles_invalid", "UDIM evidence requires unique native tiles with U=0..9 and nonnegative V.")
    return tiles


def paths(path, tiles):
    return [path.with_name(path.stem + "." + str(1001 + u + 10 * v) + ".png") for u, v in tiles]


def _decode(path, resolution):
    image = QImageReader(str(path)).read()
    if image.isNull() or [image.width(), image.height()] != [resolution, resolution]:
        raise PainterError("raster_read_failed", "The native export did not produce a decodable raster of the requested dimensions.")
    image = image.convertToFormat(QImage.Format.Format_RGBA8888_Premultiplied)
    pixels = bytes(image.constBits())
    return pixels, {"sha256": hashlib.sha256(pixels).hexdigest(), "width": image.width(),
                    "height": image.height(), "encoding": "decoded_RGBA8888_Premultiplied",
                    "file_bytes": path.stat().st_size}


def capture(uid, channel, resolution, path, *, stack=None):
    if stack is None:
        output._js("export_map", {"kind": "data", "data_path": [uid, channel], "path": str(path),
                   "map_info": {"resolution": [resolution, resolution], "keepAlpha": True,
                                "padding": "Transparent", "bitDepth": 8}})
        return _decode(path, resolution)
    tiles = tile_coordinates(stack)
    if resolution <= 0 or resolution & (resolution - 1) or resolution * resolution * len(tiles) > 16_777_216:
        raise PreconditionError("paint_udim_raster_limit", "UDIM evidence requires power-of-two resolution and at most 16 million total texels.")
    path.parent.mkdir(parents=True, exist_ok=True)
    expected = paths(path, tiles)
    if any(file.exists() for file in expected):
        raise PainterError("raster_path_not_private", "Native raster evidence must use fresh private files.")
    exponent = int(math.log2(resolution))
    preset = "Painter MCP UDIM evidence"
    root = stack.material().name + ("/" + stack.name() if stack.name() else "")
    config = {"exportShaderParams": False, "exportPath": str(path.parent),
              "defaultExportPreset": preset,
              "exportPresets": [{"name": preset, "maps": [{
                  "fileName": path.stem + ".$udim",
                  "channels": [{"destChannel": component, "srcChannel": component,
                                "srcMapType": "documentMap", "srcMapName": channel} for component in "RGBA"],
                  "parameters": {"fileFormat": "png", "bitDepth": "8", "dithering": False,
                                 "sizeLog2": [exponent, exponent], "paddingAlgorithm": "transparent", "dilationDistance": 0}}]}],
              "exportList": [{"rootPath": root, "filter": {"uvTiles": [list(tile) for tile in tiles]}}]}
    # This public native call is synchronous. It changes neither selection nor
    # visibility and works even when the selected Paint layer is still empty.
    result = export.export_project_textures(config)
    actual = {Path(file).resolve() for files in result.textures.values() for file in files}
    if result.status != export.ExportStatus.Success or actual != {file.resolve() for file in expected}:
        raise PainterError("paint_udim_export_failed", "The public texture exporter did not return every requested stack tile.",
                           {"native_status": result.status.name, "message": result.message})
    if tile_coordinates(stack) != tiles:
        raise PainterError("paint_udim_tiles_changed", "The native UV tile set changed during evidence export.")
    pixels, records = [], []
    for (u, v), file in zip(tiles, expected):
        raster, info = _decode(file, resolution)
        pixels.append(raster)
        records.append({"udim": 1001 + u + 10 * v, "uv_tile": [u, v], **info})
    # Bind both tile identity and decoded pixels; exchanging identical rasters
    # between different tile sets must not produce the same history identity.
    identity = [{key: item[key] for key in ("udim", "uv_tile", "sha256", "width", "height")} for item in records]
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return b"".join(pixels), {"sha256": digest, "width": resolution, "height": resolution,
                            "encoding": "decoded_RGBA8888_Premultiplied",
                            "raster_scope": "composed_stack_channel", "tiles": records,
                            "file_bytes": sum(item["file_bytes"] for item in records)}
