from pathlib import Path
from PySide6.QtCore import QTimer
from substance_painter import project, textureset, event, resource, ui
from painter_mcp_contract.project import TOOLS
from ..errors import PainterError


def _path(value, suffix=None, exists=False):
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise PainterError("invalid_path", "Use an absolute path.")
    if suffix and path.suffix.lower() != suffix:
        raise PainterError("invalid_path", "Expected " + suffix + " path.")
    if exists and not path.is_file():
        raise PainterError("file_not_found", str(path))
    return path


def _settings(ctx, kind, value):
    if "$type" in value:
        obj = ctx.decode(value)
    else:
        obj = ctx.decode({"$type": "project." + kind, "fields": value})
    if not isinstance(obj, getattr(project, kind)):
        raise PainterError("invalid_settings", "Expected native " + kind)
    return obj


def _opening(ctx, kind, action):
    if project.is_open():
        raise PainterError("project_already_open", "Close the current project explicitly first.")
    job = ctx.jobs.create(kind)
    job.start()
    timer = QTimer()
    timer.setInterval(150)
    job.add_cleanup(timer.stop)
    elapsed = [0]
    def poll():
        elapsed[0] += 150
        if project.is_open() and project.is_in_edition_state() and not project.is_busy():
            ctx.sync_document()
            job.document = ctx.document_id
            job.succeed(ctx.status())
        elif elapsed[0] > 120000:
            job.finish("outcome_unknown", error={"code": "edition_timeout", "message": "Host has not entered edition state; inspect Painter for an import dialog/error."})
    timer.timeout.connect(poll)
    # Keep the timer alive until completion.
    job._poll_timer = timer
    try:
        action()
        timer.start()
    except Exception as exc:
        job.fail(type(exc).__name__, str(exc))
        raise
    return job.accepted()


def create(ctx, args):
    path = _path(args["mesh_path"], exists=True)
    maps = [str(_path(p, exists=True)) for p in args.get("mesh_maps", [])]
    template = str(_path(args["template_path"], exists=True)) if args.get("template_path") else None
    settings = _settings(ctx, "Settings", args.get("settings", {}))
    return _opening(ctx, "project_create", lambda: project.create(str(path), maps or None, template, settings))


def open_project(ctx, args):
    path = _path(args["path"], ".spp", True)
    return _opening(ctx, "project_open", lambda: project.open(str(path)))


def close(ctx, args):
    if project.needs_saving() and not args.get("discard_changes", False):
        raise PainterError("unsaved_changes", "Save or explicitly request discard_changes.")
    project.close()
    return {"closed": not project.is_open()}


def info(ctx, args):
    return {**ctx.status(), "uuid": str(project.get_uuid()),
            "mesh_path": project.last_imported_mesh_path(),
            "last_saved_version": ctx.encode(project.last_saved_substance_painter_version()),
            "bounds": ctx.encode(project.get_scene_bounding_box())}


def save(ctx, args):
    kind = args.get("kind", "save")
    target = _path(args["path"], ".spt" if kind == "template" else ".spp") if args.get("path") else None
    if kind != "save" and target is None:
        raise PainterError("path_required", "This save mode requires a path.")
    existing = project.file_path()
    if target and target.exists() and not args.get("overwrite", False):
        raise PainterError("file_exists", "Set overwrite=true to replace the destination.")
    if kind == "save" and existing and not args.get("overwrite", False):
        raise PainterError("overwrite_required", "Saving the current SPP requires overwrite=true.")
    mode = ctx.enum("project.ProjectSaveMode", args.get("mode", "Full"))
    job = ctx.jobs.create("project_save")
    job.start()
    def perform():
        try:
            if kind == "save":
                if not existing:
                    raise PainterError("path_required", "First save requires kind=as and a path.")
                project.save(mode)
            elif kind == "as":
                project.save_as(str(target), mode)
            elif kind == "copy":
                project.save_as_copy(str(target), mode)
            else:
                ts = ctx.refs.resolve(args["texture_set"], "texture_set")
                project.save_as_template(str(target), ts.name())
            output = target or Path(existing)
            if not output.is_file() or output.stat().st_size == 0:
                job.fail("save_output_missing", "Native save returned but no nonempty output file exists.")
            else:
                job.succeed({"path": str(output), "bytes": output.stat().st_size,
                             "project_path": project.file_path(), "dirty": project.needs_saving()})
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc))
    QTimer.singleShot(0, perform)
    return job.accepted({"path": str(target) if target else existing})


def reload_mesh(ctx, args):
    path = _path(args["mesh_path"], exists=True)
    settings = _settings(ctx, "MeshReloadingSettings", args.get("settings", {}))
    job = ctx.jobs.create("mesh_reload")
    job.start()
    def completed(status):
        if status == project.ReloadMeshStatus.SUCCESS:
            ctx.refs.clear()
            job.succeed({"mesh_path": project.last_imported_mesh_path()})
        else:
            job.fail("mesh_reload_failed", "Painter rejected the mesh reload.")
    try:
        project.reload_mesh(str(path), settings, completed)
    except Exception as exc:
        job.fail(type(exc).__name__, str(exc))
        raise
    return job.accepted()


def channel_data(ctx, channel):
    return {"type": ctx.encode(channel.type()), "format": ctx.encode(channel.format()),
            "label": channel.label(), "color": channel.is_color(), "bits": channel.bit_depth()}


def stack_data(ctx, stack):
    return {"ref": ctx.refs.put(stack, "stack", stack.stack_id), "name": stack.name(),
            "channels": [channel_data(ctx, c) for c in stack.all_channels().values()]}


def texture_data(ctx, ts):
    return {"ref": ctx.refs.put(ts, "texture_set", ts.material_id), "name": ts.name(),
            "original_name": ts.original_name, "description": ts.description,
            "resolution": ctx.encode(ts.get_resolution()), "mesh_names": ts.all_mesh_names(),
            "stacks": [stack_data(ctx, s) for s in ts.all_stacks()],
            "tiles": [{"ref": ctx.refs.put(t, "uv_tile", (ts.material_id, t.u, t.v)), "u": t.u, "v": t.v,
                       "name": t.name, "description": t.description, "resolution": ctx.encode(t.get_resolution())}
                      for t in ts.all_uv_tiles()] if ts.has_uv_tiles() else []}


def texture_sets(ctx, args):
    try:
        active = textureset.get_active_stack()
    except RuntimeError as exc:
        # Baking has no paintable stack until skew painting is entered.
        if ui.get_current_mode() != ui.UIMode.Baking or str(exc) != "No active stack":
            raise
        active = None
    return {"texture_sets": [texture_data(ctx, ts) for ts in textureset.all_texture_sets()],
            "active_stack": stack_data(ctx, active) if active is not None else None}


def texture_edit(ctx, args):
    ts = ctx.refs.resolve(args["target"], "texture_set")
    for key in ("name", "description"):
        if key in args:
            setattr(ts, key, args[key])
    if "resolution" in args:
        ts.set_resolution(textureset.Resolution(*args["resolution"]))
    return texture_data(ctx, ts)


def tile_edit(ctx, args):
    tile = ctx.refs.resolve(args["target"], "uv_tile")
    for key in ("name", "description"):
        if key in args:
            setattr(tile, key, args[key])
    if "resolution" in args:
        tile.set_resolution(textureset.Resolution(*args["resolution"]))
    if args.get("reset_resolution"):
        tile.reset_resolution()
    return {"ref": args["target"], "resolution": ctx.encode(tile.get_resolution())}


def channel_edit(ctx, args):
    stack = ctx.refs.resolve(args["target"], "stack")
    channel = ctx.enum("textureset.ChannelType", args["channel"])
    action = args["action"]
    if action == "remove":
        stack.remove_channel(channel)
    else:
        fmt = ctx.enum("textureset.ChannelFormat", args["format"])
        getattr(stack, action + "_channel")(channel, fmt, args.get("label"))
    return stack_data(ctx, stack)


def stack_activate(ctx, args):
    stack = ctx.refs.resolve(args["target"], "stack")
    textureset.set_active_stack(stack)
    return stack_data(ctx, textureset.get_active_stack())


def metadata(ctx, args):
    meta = project.Metadata(args["context"])
    for key, value in args.get("values", {}).items():
        meta.set(key, value)
    return {key: ctx.encode(meta.get(key)) for key in meta.list()}


def mesh_map(ctx, args):
    ts = ctx.refs.resolve(args["target"], "texture_set")
    usage = ctx.enum("textureset.MeshMapUsage", args["usage"])
    if "resource" in args:
        ts.set_mesh_map_resource(usage, resource.ResourceID.from_url(args["resource"]["url"]))
    rid = ts.get_mesh_map_resource(usage)
    return {"resource": rid.url() if rid else None}


def register(registry):
    handlers = [create, open_project, close, save, info, metadata, reload_mesh, texture_sets,
                texture_edit, tile_edit, stack_activate, channel_edit, mesh_map]
    for descriptor, handler in zip(TOOLS, handlers):
        registry.add(descriptor, handler)
