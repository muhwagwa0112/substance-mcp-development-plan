"""Original adapters around Painter's documented export and display APIs.

The registry dispatches handlers on Painter's main thread. Long exports are
scheduled there through Qt, and jobs finish at native completion with file evidence.
JavaScript is limited to the fixed dispatcher below with JSON-only arguments.
"""

from __future__ import annotations

import hashlib
import importlib
import math
import os
from pathlib import Path

from painter_mcp_contract.output import TOOLS
from substance_mcp_common.jobs import TERMINAL
from substance_mcp_common.output_spec import inspect_image_header
from ..errors import PainterError, PreconditionError


_CAMERA_FIELDS = (
    "position", "rotation", "projection_type", "field_of_view", "focal_length",
    "focus_distance", "aperture", "orthographic_height",
)
_JS = r"""(function (payload) {
    var a = payload.args;
    function parameter(p) {
        return {identifier: p.identifier, index_in_shader: p.indexInShader,
                shader_id: p.shaderId, value: p.value, description: p.description};
    }
    function parameters(ps) {
        var result = {};
        Object.keys(ps).forEach(function (key) { result[key] = parameter(ps[key]); });
        return result;
    }
    function shaderParameters() {
        var ps = a.group === undefined ? alg.shaders.parameters(a.shader_id) :
                 alg.shaders.parameters(a.shader_id, a.group);
        return {parameters: parameters(ps), groups: alg.shaders.groups(a.shader_id),
                materials: parameters(alg.shaders.materials(a.shader_id))};
    }
    function exportOptions() {
        return {options: alg.mapexport.getProjectExportOptions(),
                preset: alg.mapexport.getProjectExportPreset(), path: alg.mapexport.exportPath()};
    }
    function settings() {
        if (a.scope === "project") { return alg.project.settings; }
        if (a.scope === "general") { return alg.settings; }
        throw new Error("Unsupported settings scope");
    }
    function available(namespace, names) {
        if (!namespace) { return []; }
        return names.filter(function (key) { return typeof namespace[key] === "function"; });
    }
    switch (payload.operation) {
    case "catalog":
        return {mapexport: available(alg.mapexport, ["channelIdentifiers", "convertedMapIdentifiers", "meshMapIdentifiers",
                 "channelFormat", "textureSetResolution", "save", "saveChannelMap", "saveConvertedMap",
                 "saveMeshMap", "exportDocumentMaps", "getPathsExportDocumentMaps",
                 "getProjectExportOptions", "setProjectExportOptions", "getProjectExportPreset",
                 "setProjectExportPreset", "exportPath"]),
                shaders: available(alg.shaders, ["instances", "groups", "materials", "parameters", "parameter",
                 "setParameters", "updateShaderInstance", "shaderInstancesToObject",
                 "shaderInstancesFromObject"]),
                settings: available(alg.settings, ["keys", "contains", "value", "setValue", "remove", "clear"]),
                project_settings: available(alg.project && alg.project.settings,
                    ["keys", "contains", "value", "setValue", "remove", "clear"])};
    case "map_catalog":
        // Qt 6 requires an explicit empty StackPath for the global channel list.
        var maps = {channels: a.stack_path === undefined ? alg.mapexport.channelIdentifiers([]) :
                             alg.mapexport.channelIdentifiers(a.stack_path),
                    converted_maps: alg.mapexport.convertedMapIdentifiers(),
                    mesh_maps: a.texture_set === undefined ? alg.mapexport.meshMapIdentifiers() :
                               alg.mapexport.meshMapIdentifiers(a.texture_set)};
        if (a.channel !== undefined) { maps.channel_format = alg.mapexport.channelFormat(a.stack_path, a.channel); }
        if (a.texture_set !== undefined) { maps.resolution = alg.mapexport.textureSetResolution(a.texture_set); }
        if (a.include_document_structure) { maps.document_structure = alg.mapexport.documentStructure(); }
        return maps;
    case "export_map":
        switch (a.kind) {
        case "channel": alg.mapexport.saveChannelMap(a.stack_path, a.map, a.path, a.map_info); break;
        case "converted": alg.mapexport.saveConvertedMap(a.stack_path, a.map, a.path, a.map_info); break;
        case "mesh": alg.mapexport.saveMeshMap(a.texture_set, a.map, a.path, a.map_info); break;
        case "data": alg.mapexport.save(a.data_path, a.path, a.map_info); break;
        default: throw new Error("Unsupported map kind");
        }
        return {completed: true};
    case "document_maps_preview":
        return alg.mapexport.getPathsExportDocumentMaps(a.preset, a.path, a.format, a.stack_paths);
    case "document_maps_export":
        return alg.mapexport.exportDocumentMaps(a.preset, a.path, a.format, a.map_info,
                    a.stack_paths, a.export_shader_params, a.export_usd);
    case "export_options_get": return exportOptions();
    case "export_options_set":
        if (a.options !== undefined) { alg.mapexport.setProjectExportOptions(a.options); }
        if (a.preset !== undefined) { alg.mapexport.setProjectExportPreset(a.preset); }
        return exportOptions();
    case "shader_instances": return alg.shaders.instances();
    case "shader_parameters": return shaderParameters();
    case "shader_parameter": return parameter(alg.shaders.parameter(a.shader_id, a.identifier));
    case "shader_set_parameters":
        alg.shaders.setParameters(a.shader_id, a.parameters, {undoable: a.undoable !== false});
        return shaderParameters();
    case "shader_update":
        alg.shaders.updateShaderInstance(a.shader_id, a.url);
        return alg.shaders.instances();
    case "shader_state_get": return alg.shaders.shaderInstancesToObject();
    case "shader_state_set":
        alg.shaders.shaderInstancesFromObject(a.state);
        return alg.shaders.shaderInstancesToObject();
    case "settings_keys": return {scope: a.scope, keys: settings().keys()};
    case "settings_get":
        var s = settings();
        var value = a.has_default ? s.value(a.key, a.default_value) : s.value(a.key);
        return {scope: a.scope, key: a.key, exists: s.contains(a.key),
                value: value === undefined ? null : value};
    case "settings_set":
        var ss = settings();
        ss.setValue(a.key, a.value);
        return {scope: a.scope, key: a.key, exists: ss.contains(a.key), value: ss.value(a.key)};
    case "settings_remove":
        var sr = settings();
        sr.remove(a.key);
        return {scope: a.scope, key: a.key, exists: sr.contains(a.key), keys: sr.keys()};
    case "settings_clear":
        var sc = settings();
        sc.clear();
        return {scope: a.scope, keys: sc.keys()};
    default: throw new Error("Unsupported Painter MCP operation");
    }
})"""


def _native(module):
    return importlib.import_module("substance_painter." + module)


def _ready(ctx, *, project=True):
    if project:
        ctx.require_project()
    ctx.require_idle()


def _json(value):
    # Round-trip JSON validates all data, rejects NaN and removes Python aliases.
    import json
    return json.loads(json.dumps(value, ensure_ascii=True, allow_nan=False))


def _js(operation, args):
    import json
    payload = json.dumps({"operation": operation, "args": args}, ensure_ascii=True, allow_nan=False)
    # Only a JSON string literal crosses into the immutable expression. Quotes,
    # newlines, backslashes and Unicode separators cannot become executable code.
    expression = _JS + "(JSON.parse(" + json.dumps(payload, ensure_ascii=True) + "));"
    return _native("js").evaluate(expression)


def _path(value):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError("Output path must be a nonempty string without NUL characters")
    result = Path(value)
    if not result.is_absolute():
        raise ValueError("Output path must be absolute: " + value)
    return str(result)


_MESH_EXTENSIONS = frozenset({".usd", ".obj", ".fbx", ".dae", ".ply", ".gltf", ".glb"})


def _norm_path(value):
    try:
        resolved = Path(str(value)).expanduser().resolve()
    except OSError:
        resolved = Path(str(value)).expanduser()
    return os.path.normcase(os.path.normpath(str(resolved)))


def _file(path, *, sha256=False, inspect_header=False):
    result = {"path": str(path), "exists": False, "is_file": False}
    try:
        file_path = Path(path)
        stat = file_path.stat()
        result.update(exists=True, is_file=file_path.is_file(), size=stat.st_size,
                      mtime_ns=stat.st_mtime_ns)
        if sha256 and result["is_file"]:
            digest = hashlib.sha256()
            with file_path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            result["sha256"] = digest.hexdigest()
    except FileNotFoundError:
        pass
    except OSError as exc:
        result["error"] = {"code": type(exc).__name__, "message": str(exc)}
    result["file_existence_verified"] = _usable(result)
    if inspect_header:
        ext = Path(str(path)).suffix.lower()
        if not result["file_existence_verified"]:
            result["header_verified"] = False
            result["pixel_payload_verified"] = False
        elif ext in _MESH_EXTENSIONS:
            result["header_verified"] = False
            result["pixel_payload_verified"] = False
            result["header"] = {"reader": "mesh_not_image", "header_verified": False, "pixel_payload_verified": False}
        else:
            header = inspect_image_header(path)
            result["header_verified"] = bool(header.get("header_verified", False))
            result["pixel_payload_verified"] = False
            result["header"] = {**header, "errors": list(header.get("errors") or ())}
    return result


def _files(paths, before=None, *, sha256=False, inspect_headers=False):
    result = []
    before_by_norm = {_norm_path(k): v for k, v in before.items()} if before is not None else None
    for path in dict.fromkeys(paths):
        item = _file(path, sha256=sha256, inspect_header=inspect_headers)
        if before is not None:
            old = before.get(path)
            if old is None and before_by_norm is not None:
                old = before_by_norm.get(_norm_path(path))
            if old is not None:
                item["existed_before"] = bool(old.get("exists"))
                if old.get("exists"):
                    digest_changed = (
                        item.get("sha256") != old.get("sha256")
                        if ("sha256" in item and "sha256" in old) else False
                    )
                    mtime_changed = item.get("mtime_ns") != old.get("mtime_ns")
                    size_changed = item.get("size") != old.get("size")
                    item["digest_changed"] = bool(digest_changed)
                    item["mtime_changed"] = bool(mtime_changed)
                    item["changed"] = bool(
                        item.get("is_file") != old.get("is_file")
                        or size_changed or mtime_changed or digest_changed
                    )
                    item["freshness"] = (
                        "fresh" if (item["file_existence_verified"] and item["changed"])
                        else ("unchanged_unconfirmed" if item["file_existence_verified"] else "missing")
                    )
                else:
                    item["digest_changed"] = bool(item["file_existence_verified"])
                    item["mtime_changed"] = bool(item["file_existence_verified"])
                    item["changed"] = bool(item["file_existence_verified"])
                    item["freshness"] = "fresh" if item["file_existence_verified"] else "missing"
        result.append(item)
    return result


def _usable(item):
    return item["is_file"] and item.get("size", 0) > 0 and "error" not in item


def _groups(textures):
    return [{"texture_set": key[0], "stack": key[1], "paths": list(paths)}
            for key, paths in textures.items()]


def _texture_paths(textures):
    return [str(path) for paths in textures.values() for path in paths]


def _map_paths(maps):
    # Empty strings in the native result are intentionally skipped channels.
    if not isinstance(maps, dict):
        raise TypeError("Native document map result is not an object")
    return [path for stack in maps.values() for path in stack.values() if isinstance(path, str) and path]


def _partial(data, code, message):
    return {"status": "partial_failure", "data": data, "error": {"code": code, "message": message}}


def _export_outcome(data, *, native_ok, expected, reported, before=None, error=None,
                    require_change=False, inspect_headers=True):
    expected_list = list(dict.fromkeys(expected or []))
    reported_list = list(dict.fromkeys(reported or []))
    if not expected_list:
        data["files"] = _files(reported_list, before, sha256=True, inspect_headers=inspect_headers)
        data["missing_outputs"] = []
        data["unexpected_outputs"] = reported_list
        data["fresh_outputs"] = []
        data["unchanged_unconfirmed_outputs"] = []
        data["exported_file_count"] = 0
        data["verification"] = {
            "file_existence_verified": False,
            "header_verified": False,
            "pixel_payload_verified": False,
            "all_outputs_fresh": False,
            "output_freshness": "none",
        }
        return _partial(data, "no_outputs", "Export configuration resolved to zero expected output files.")

    paths = list(dict.fromkeys([*expected_list, *reported_list]))
    data["files"] = _files(paths, before, sha256=True, inspect_headers=inspect_headers)
    expected_norm = {_norm_path(p) for p in expected_list}
    reported_norm = {_norm_path(p) for p in reported_list}

    expected_items = [item for item in data["files"] if _norm_path(item["path"]) in expected_norm]
    data["missing_outputs"] = [
        item["path"] for item in expected_items
        if not _usable(item) or _norm_path(item["path"]) not in reported_norm
    ]
    data["unexpected_outputs"] = [
        p for p in reported_list if _norm_path(p) not in expected_norm
    ]
    data["fresh_outputs"] = [
        item["path"] for item in expected_items if item.get("freshness") == "fresh"
    ]
    data["unchanged_unconfirmed_outputs"] = [
        item["path"] for item in expected_items if item.get("freshness") == "unchanged_unconfirmed"
    ]
    data["exported_file_count"] = sum(
        _usable(item) and _norm_path(item["path"]) in reported_norm for item in expected_items
    )
    all_exist = bool(expected_items) and all(item.get("file_existence_verified") for item in expected_items)
    all_headers = bool(expected_items) and all(item.get("header_verified") for item in expected_items)
    all_fresh = (
        bool(expected_items)
        and not data["unchanged_unconfirmed_outputs"]
        and len(data["fresh_outputs"]) == len(expected_items)
    )
    data["verification"] = {
        "file_existence_verified": all_exist,
        "header_verified": all_headers,
        "pixel_payload_verified": False,
        "all_outputs_fresh": all_fresh,
        "output_freshness": (
            "fresh" if all_fresh else ("unchanged_unconfirmed" if data["unchanged_unconfirmed_outputs"] else "incomplete")
        ),
    }
    if error:
        return _partial(data, "export_failed", str(error))
    if not native_ok:
        return _partial(data, "export_incomplete", data.get("message") or "Painter did not report export success")
    if not reported_list:
        return _partial(data, "output_mismatch", "Native export reported zero output files for expected outputs.")
    if data["missing_outputs"]:
        return _partial(data, "output_files_missing", "Some expected files were not reported as exported or are missing/empty/unreadable")
    if data["unexpected_outputs"]:
        return _partial(data, "output_files_mismatch", "Native export reported unexpected output files that do not match the expected output list.")
    if require_change and data["unchanged_unconfirmed_outputs"]:
        data["unconfirmed_outputs"] = list(data["unchanged_unconfirmed_outputs"])
        return _partial(data, "output_write_unconfirmed", "Native void operation returned but some existing files have no observed change")
    return data


def _enum_members(cls):
    names = getattr(cls, "__members__", None)
    if names is None:
        names = [name for name in dir(cls) if not name.startswith("_") and isinstance(getattr(cls, name), cls)]
    return [{"name": name} for name in names]


def _export_job(ctx, args, kind, perform, accepted, *, operation=None):
    if not args.get("async", True):
        return perform(None)
    from PySide6.QtCore import QTimer
    document = ctx.document_id
    job = ctx.jobs.create(kind, operation=operation or getattr(ctx, "current_operation", None))
    job.start()
    job.update(data=accepted)

    def run():
        if job.state in TERMINAL:
            return
        try:
            if ctx.document_id != document:
                job.fail("document_changed", "Document changed before export started")
                return
            ctx.require_project()
            if _native("project").is_busy():
                job.fail("busy", "Painter became busy before export started")
                return
            outcome = perform(job)
            if isinstance(outcome, dict) and outcome.get("status") == "partial_failure":
                error = outcome["error"]
                if outcome["data"].get("native_status") == "Cancelled":
                    job.finish("cancelled", data=outcome["data"], error=error)
                else:
                    job.fail(error["code"], error["message"], data=outcome["data"])
            else:
                job.succeed(outcome)
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc))

    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(run)
    job._export_timer = timer
    # Bound cleanup callbacks retain the timer and prevent queued export after
    # bridge shutdown or document invalidation.
    job.add_cleanup(timer.stop)
    job.add_cleanup(timer.deleteLater)
    try:
        timer.start(0)
    except Exception as exc:
        job.fail(type(exc).__name__, str(exc))
        raise
    return job.accepted(accepted)


def output_catalog(ctx, args):
    _ready(ctx, project=False)
    export, display = _native("export"), _native("display")
    return ctx.encode({
        "enums": {"export.ExportStatus": _enum_members(export.ExportStatus),
                  "export.MeshExportOption": _enum_members(export.MeshExportOption),
                  "display.CameraProjectionType": _enum_members(display.CameraProjectionType),
                  "display.ToneMappingFunction": _enum_members(display.ToneMappingFunction)},
        "camera_properties": [name for name in _CAMERA_FIELDS if isinstance(getattr(display.Camera, name, None), property)],
        "javascript": _js("catalog", {}),
        "export_completion": "native completion on main thread; accepted jobs by default",
    })


def export_default_path(ctx, args):
    _ready(ctx, project=False)
    return {"path": _native("export").get_default_export_path()}


def export_presets(ctx, args):
    _ready(ctx, project=False)
    export = _native("export")
    result = []
    for preset in export.list_predefined_export_presets():
        result.append({"kind": "predefined", "name": preset.name, "url": preset.url,
                       "ref": ctx.refs.put(preset, "export_preset", key=preset.url)})
    for preset in export.list_resource_export_presets():
        rid = preset.resource_id
        result.append({"kind": "resource", "name": rid.name, "url": rid.url(),
                       "resource_id": {"$type": "resource.ResourceID", "fields": ctx.encode(rid)},
                       "ref": ctx.refs.put(preset, "export_preset", key=rid.url())})
    return {"presets": result}


def export_preset_maps(ctx, args):
    _ready(ctx)
    preset = ctx.refs.resolve(args["preset"], "export_preset")
    export = _native("export")
    if isinstance(preset, export.PredefinedExportPreset):
        if "stack" not in args:
            raise ValueError("A predefined preset requires a stack reference")
        maps = preset.list_output_maps(ctx.refs.resolve(args["stack"], "stack"))
    elif isinstance(preset, export.ResourceExportPreset):
        maps = preset.list_output_maps()
    else:
        raise TypeError("Reference does not identify a native export preset")
    return {"maps": ctx.encode(maps)}


def _texture_config(args):
    config = _json(args["config"])
    if not isinstance(config, dict):
        raise ValueError("config must be a JSON object")
    if "exportPath" in config:
        config["exportPath"] = _path(config["exportPath"])
    return config


def _guarded_write(args, paths, perform):
    expected = list(paths())
    if not expected:
        raise PreconditionError("no_outputs", "Export configuration resolves to zero expected output files.")
    if not args.get("overwrite", False):
        existing = [str(path) for path in expected if Path(path).exists()]
        if existing:
            raise PreconditionError("file_exists", "Set overwrite=true to replace output files.", {"paths": existing})
    return perform()


def export_textures_preview(ctx, args):
    _ready(ctx)
    textures = _native("export").list_project_textures(_texture_config(args))
    return {"textures": _groups(textures), "files": _files(_texture_paths(textures)), "writes_files": False}


def export_textures(ctx, args):
    _ready(ctx)
    config = _texture_config(args)
    export = _native("export")
    # PNT-06: Reject empty expected output sets and overwrite violations BEFORE starting native export.
    initial_expected = _texture_paths(export.list_project_textures(config))
    if not initial_expected:
        raise PreconditionError("no_outputs", "Texture export configuration resolves to zero expected output files.")
    if not args.get("overwrite", False):
        existing = [str(path) for path in initial_expected if Path(path).exists()]
        if existing:
            raise PreconditionError("file_exists", "Set overwrite=true to replace output files.", {"paths": existing})
    return _export_job(ctx, args, "texture_export", lambda job: _guarded_write(args,
                       lambda: _texture_paths(export.list_project_textures(config)),
                       lambda: _export_textures(ctx, export, config, job)),
                       {"export_path": config.get("exportPath"), "expected_count": len(initial_expected),
                        "native_cancellation": False},
                       operation="painter_export_textures")


def _export_textures(ctx, export, config, job):
    expected = export.list_project_textures(config)
    expected_paths = _texture_paths(expected)
    if not expected_paths:
        raise PreconditionError("no_outputs", "Texture export configuration resolves to zero expected output files.")
    before = {path: _file(path, sha256=True) for path in expected_paths}
    observed = {}
    event = _native("event")

    def about_to_start(value):
        observed["expected"] = value.textures
        if job is not None:
            job.update(data={"phase": "exporting", "textures": _groups(value.textures)})

    def ended(value):
        observed["result"] = value

    unbind_start = ctx.events.bind(event.ExportTexturesAboutToStart, about_to_start)
    try:
        unbind_end = ctx.events.bind(event.ExportTexturesEnded, ended)
        try:
            result = export.export_project_textures(config)
        except Exception as exc:
            result = observed.get("result")
            paths = _texture_paths(observed.get("expected", expected))
            written = _texture_paths(result.textures) if result is not None else []
            data = {"native_status": ctx.encode(result.status) if result is not None else "Error",
                    "message": str(exc), "textures": _groups(result.textures) if result is not None else [],
                    "expected_textures": _groups(expected)}
            return _export_outcome(data, native_ok=False, expected=paths, reported=written, before=before, error=exc)
        finally:
            unbind_end()
    finally:
        unbind_start()
    data = {"native_status": ctx.encode(result.status), "message": result.message,
            "textures": _groups(result.textures), "expected_textures": _groups(expected)}
    return _export_outcome(data, native_ok=result.status == export.ExportStatus.Success,
                           expected=expected_paths, reported=_texture_paths(result.textures), before=before)


def export_mesh_info(ctx, args):
    _ready(ctx)
    export = _native("export")
    return {"triangulated": export.scene_is_triangulated(), "has_tessellation": export.scene_has_tessellation(),
            "options": _enum_members(export.MeshExportOption), "extensions": [".usd", ".obj", ".fbx", ".dae", ".ply", ".gltf"]}


def _enum(ctx, value, module, cls):
    native_type = getattr(_native(module), cls)
    decoded = ctx.enum(module + "." + cls, value) if isinstance(value, str) else ctx.decode(value)
    if not isinstance(decoded, native_type):
        raise TypeError("Expected " + module + "." + cls)
    return decoded


def export_mesh(ctx, args):
    _ready(ctx)
    path = _path(args["path"])
    if Path(path).suffix.lower() not in {".usd", ".obj", ".fbx", ".dae", ".ply", ".gltf"}:
        raise PreconditionError("invalid_mesh_extension", "Mesh output extension is not supported by the documented export API")
    option = _enum(ctx, args.get("option", "BaseMesh"), "export", "MeshExportOption")
    if not args.get("overwrite", False) and Path(path).exists():
        raise PreconditionError("file_exists", "Set overwrite=true to replace output files.", {"paths": [path]})
    export = _native("export")
    return _export_job(ctx, args, "mesh_export", lambda job: _guarded_write(args, lambda: [path],
                       lambda: _export_mesh(ctx, export, path, option)),
                       {"path": path, "option": ctx.encode(option), "native_cancellation": False},
                       operation="painter_export_mesh")


def _export_mesh(ctx, export, path, option):
    before = {path: _file(path, sha256=True)}
    try:
        result = export.export_mesh(path, option)
    except Exception as exc:
        return _export_outcome({"native_status": "Error", "message": str(exc), "option": ctx.encode(option)},
                               native_ok=False, expected=[path], reported=[], before=before, error=exc, inspect_headers=False)
    return _export_outcome({"native_status": ctx.encode(result.status), "message": result.message, "option": ctx.encode(option)},
                           native_ok=result.status == export.ExportStatus.Success, expected=[path],
                           reported=[path] if result.status == export.ExportStatus.Success else [],
                           before=before, inspect_headers=False)


def output_files(ctx, args):
    paths = args["paths"]
    if not isinstance(paths, list) or not paths:
        raise ValueError("paths must be a nonempty array")
    return {"files": [_file(_path(path), sha256=args.get("sha256", False)) for path in dict.fromkeys(paths)]}


def _map_args(args):
    result = {key: value for key, value in _json(args).items() if key not in ("expected_revision", "async", "overwrite")}
    if "path" in result:
        result["path"] = _path(result["path"])
    if "map_info" in result and "resolution" in result["map_info"]:
        resolution = result["map_info"]["resolution"]
        if len(resolution) != 2 or any(not isinstance(v, int) or isinstance(v, bool) or v <= 0 or v & (v - 1) for v in resolution):
            raise ValueError("map_info.resolution must contain two positive powers of two")
    return result


def map_catalog(ctx, args):
    _ready(ctx)
    if "channel" in args and "stack_path" not in args:
        raise ValueError("channel format requires stack_path")
    return _js("map_catalog", _map_args(args))


def export_map(ctx, args):
    _ready(ctx)
    payload = _map_args(args)
    needed = {"channel": ("stack_path", "map"), "converted": ("stack_path", "map"),
              "mesh": ("texture_set", "map"), "data": ("data_path",)}
    if payload["kind"] not in needed:
        raise ValueError("Unknown map export kind")
    for field in needed[payload["kind"]]:
        if field not in payload:
            raise ValueError(payload["kind"] + " export requires " + field)
    if payload["kind"] == "data" and any(isinstance(v, bool) or not isinstance(v, (str, int)) for v in payload["data_path"]):
        raise ValueError("data_path entries must be texture/layer/map names or a native integer layer UID")
    return _export_job(ctx, args, "map_export", lambda job: _guarded_write(args, lambda: [payload["path"]],
                       lambda: _export_map(payload)),
                       {"path": payload["path"], "kind": payload["kind"], "native_cancellation": False},
                       operation="painter_export_map")


def _export_map(payload):
    path = payload["path"]
    before = {path: _file(path, sha256=True)}
    try:
        result = _js("export_map", payload)
    except Exception as exc:
        return _export_outcome({"native_status": "Error", "message": str(exc)}, native_ok=False,
                               expected=[path], reported=[], before=before, error=exc)
    return _export_outcome({"native_status": "Completed", "native_result": result},
                           native_ok=bool(result.get("completed")), expected=[path], reported=[path], before=before, require_change=True)


def export_document_maps_preview(ctx, args):
    _ready(ctx)
    maps = _js("document_maps_preview", _map_args(args))
    return {"maps": maps, "files": _files(_map_paths(maps)), "writes_files": False}


def export_document_maps(ctx, args):
    _ready(ctx)
    payload = _map_args(args)
    initial_expected = _map_paths(_js("document_maps_preview", payload))
    if not initial_expected:
        raise PreconditionError("no_outputs", "Document maps export configuration resolves to zero expected output files.")
    if not args.get("overwrite", False):
        existing = [str(path) for path in initial_expected if Path(path).exists()]
        if existing:
            raise PreconditionError("file_exists", "Set overwrite=true to replace output files.", {"paths": existing})
    return _export_job(ctx, args, "document_maps_export", lambda job: _guarded_write(args,
                       lambda: _map_paths(_js("document_maps_preview", payload)),
                       lambda: _export_document_maps(payload)),
                       {"path": payload["path"], "preset": payload["preset"], "expected_count": len(initial_expected),
                        "native_cancellation": False},
                       operation="painter_export_document_maps")


def _export_document_maps(payload):
    expected = _js("document_maps_preview", payload)
    expected_paths = _map_paths(expected)
    if not expected_paths:
        raise PreconditionError("no_outputs", "Document maps export configuration resolves to zero expected output files.")
    before = {path: _file(path, sha256=True) for path in expected_paths}
    try:
        result = _js("document_maps_export", payload)
    except Exception as exc:
        return _export_outcome({"native_status": "Error", "message": str(exc), "expected_maps": expected},
                               native_ok=False, expected=expected_paths, reported=[], before=before, error=exc)
    return _export_outcome({"native_status": "Completed", "maps": result, "expected_maps": expected},
                           native_ok=True, expected=expected_paths, reported=_map_paths(result), before=before)


def _write_js(ctx, operation, payload, read_operation=None):
    try:
        result = _js(operation, payload)
    except Exception as exc:
        # Multi-field native setters may have already changed some values.
        data = {"operation": operation}
        if read_operation:
            try:
                data["current"] = _js(read_operation, payload)
            except Exception as read_error:
                data["readback_error"] = str(read_error)
        return _partial(data, "native_write_failed", str(exc))
    return result


def export_options_get(ctx, args):
    _ready(ctx)
    return _js("export_options_get", {})


def export_options_set(ctx, args):
    _ready(ctx)
    if "preset" not in args and not args.get("options"):
        raise ValueError("Supply a preset or nonempty options")
    return _write_js(ctx, "export_options_set", _map_args(args), "export_options_get")


def _resource(ctx, value):
    resource = _native("resource")
    if isinstance(value, str):
        return resource.ResourceID.from_url(value)
    if isinstance(value, dict) and "handle" in value:
        decoded = ctx.refs.resolve(value)
    else:
        decoded = ctx.decode(value)
    if isinstance(decoded, resource.Resource):
        decoded = decoded.identifier()
    if not isinstance(decoded, resource.ResourceID):
        raise TypeError("Expected a resource URL, reference or encoded ResourceID")
    return decoded


def _resource_data(ctx, value):
    if value is None:
        return None
    return {"url": value.url(), "resource_id": {"$type": "resource.ResourceID", "fields": ctx.encode(value)},
            "ref": ctx.refs.put(value, "resource_id", key=value.url())}


def display_get(ctx, args):
    _ready(ctx)
    display = _native("display")
    result = {"environment": _resource_data(ctx, display.get_environment_resource()),
              "color_lut": _resource_data(ctx, display.get_color_lut_resource())}
    try:
        result["tone_mapping"] = ctx.encode(display.get_tone_mapping())
        result["tone_mapping_available"] = True
    except RuntimeError as exc:
        result.update(tone_mapping=None, tone_mapping_available=False, tone_mapping_reason=str(exc))
    return result


def display_set(ctx, args):
    _ready(ctx)
    display = _native("display")
    setters = {"environment": display.set_environment_resource, "color_lut": display.set_color_lut_resource,
               "tone_mapping": display.set_tone_mapping}
    changes = [(field, _enum(ctx, args[field], "display", "ToneMappingFunction") if field == "tone_mapping" else _resource(ctx, args[field]))
               for field in setters if field in args]
    if not changes:
        raise ValueError("Supply environment, color_lut or tone_mapping")
    applied = []
    try:
        for field, value in changes:
            setters[field](value)
            applied.append(field)
    except Exception as exc:
        return _partial({"applied": applied, "current": display_get(ctx, {})}, "display_write_failed", str(exc))
    return display_get(ctx, {})


def _camera_data(ctx, camera):
    return {field: ctx.encode(getattr(camera, field)) for field in _CAMERA_FIELDS}


def camera_get(ctx, args):
    _ready(ctx)
    return _camera_data(ctx, _native("display").Camera.get_default_camera())


def camera_set(ctx, args):
    _ready(ctx)
    properties = args["properties"]
    if not isinstance(properties, dict) or not properties:
        raise ValueError("Supply nonempty camera properties")
    if set(properties) - set(_CAMERA_FIELDS):
        raise ValueError("Unknown camera properties: " + ", ".join(sorted(set(properties) - set(_CAMERA_FIELDS))))
    if "field_of_view" in properties and "focal_length" in properties:
        raise ValueError("Supply either field_of_view or focal_length; Painter links their values")
    values = {}
    for field, value in properties.items():
        if field == "projection_type":
            values[field] = _enum(ctx, value, "display", "CameraProjectionType")
        elif field in ("position", "rotation"):
            if not isinstance(value, list) or len(value) != 3 or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in value):
                raise ValueError(field + " must contain three finite numbers")
            values[field] = list(value)
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(field + " must be a finite number")
            values[field] = value
    camera = _native("display").Camera.get_default_camera()
    applied = []
    try:
        for field in _CAMERA_FIELDS:
            if field in values:
                setattr(camera, field, values[field])
                applied.append(field)
    except Exception as exc:
        return _partial({"applied": applied, "current": _camera_data(ctx, camera)}, "camera_write_failed", str(exc))
    return _camera_data(ctx, camera)


def shader_instances(ctx, args):
    _ready(ctx)
    return {"instances": _js("shader_instances", {})}


def shader_parameters(ctx, args):
    _ready(ctx)
    return _js("shader_parameters", _map_args(args))


def shader_parameter(ctx, args):
    _ready(ctx)
    return _js("shader_parameter", _map_args(args))


def shader_set_parameters(ctx, args):
    _ready(ctx)
    if not args["parameters"]:
        raise ValueError("Supply a nonempty shader parameter object")
    return _write_js(ctx, "shader_set_parameters", _map_args(args), "shader_parameters")


def shader_update(ctx, args):
    _ready(ctx)
    return _write_js(ctx, "shader_update", _map_args(args), "shader_instances")


def shader_state_get(ctx, args):
    _ready(ctx)
    return {"state": _js("shader_state_get", {})}


def shader_state_set(ctx, args):
    _ready(ctx)
    result = _write_js(ctx, "shader_state_set", _map_args(args), "shader_state_get")
    return result if isinstance(result, dict) and result.get("status") == "partial_failure" else {"state": result}


def _settings_args(ctx, args):
    payload = _map_args(args)
    payload["scope"] = args.get("scope", "project")
    if payload["scope"] not in ("project", "general"):
        raise ValueError("Settings scope must be project or general")
    _ready(ctx, project=payload["scope"] == "project")
    if "key" in payload and (not isinstance(payload["key"], str) or not payload["key"]):
        raise ValueError("Settings key must be a nonempty string")
    return payload


def settings_keys(ctx, args):
    return _js("settings_keys", _settings_args(ctx, args))


def settings_get(ctx, args):
    payload = _settings_args(ctx, args)
    payload["has_default"] = "default" in payload
    if "default" in payload:
        payload["default_value"] = payload.pop("default")
    return _js("settings_get", payload)


def settings_set(ctx, args):
    return _write_js(ctx, "settings_set", _settings_args(ctx, args), "settings_get")


def settings_remove(ctx, args):
    return _write_js(ctx, "settings_remove", _settings_args(ctx, args), "settings_keys")


def settings_clear(ctx, args):
    return _write_js(ctx, "settings_clear", _settings_args(ctx, args), "settings_keys")


def register(registry):
    for descriptor in TOOLS:
        handler_name = descriptor["name"].removeprefix("painter_")
        registry.add(descriptor, globals()[handler_name])
