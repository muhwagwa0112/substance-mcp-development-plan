import hashlib
import os
from pathlib import Path
from PySide6.QtCore import QTimer
from substance_painter import project, textureset, event, resource, ui
from painter_mcp_contract.project import TOOLS
from substance_mcp_common.jobs import TERMINAL
from substance_mcp_common.request_ledger import Envelope
from ..errors import PainterError, PreconditionError


def _path(value, suffix=None, exists=False):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise PreconditionError("invalid_path", "Use a non-empty absolute path.")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise PreconditionError("invalid_path", "Use an absolute path.")
    if suffix and path.suffix.lower() != suffix:
        raise PreconditionError("invalid_path", "Expected " + suffix + " path.")
    if exists and not path.is_file():
        raise PreconditionError("file_not_found", str(path))
    return path


def _canonical_path(value):
    if not value:
        return None
    try:
        resolved = Path(str(value)).expanduser().resolve()
    except OSError:
        resolved = Path(str(value)).expanduser()
    return os.path.normcase(os.path.normpath(str(resolved)))


def _file_digest_snapshot(path):
    target = Path(path)
    result = {"path": str(target), "exists": False, "is_file": False,
              "size": None, "mtime_ns": None, "sha256": None}
    try:
        st = target.stat()
        is_file = target.is_file()
        result.update(exists=True, is_file=is_file, size=st.st_size, mtime_ns=st.st_mtime_ns)
        if is_file:
            digest = hashlib.sha256()
            with target.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            result["sha256"] = digest.hexdigest()
    except FileNotFoundError:
        pass
    except OSError as exc:
        result["error"] = {"code": type(exc).__name__, "message": str(exc)}
    return result


def _settings(ctx, kind, value):
    if "$type" in value:
        obj = ctx.decode(value)
    else:
        obj = ctx.decode({"$type": "project." + kind, "fields": value})
    if not isinstance(obj, getattr(project, kind)):
        raise PreconditionError("invalid_settings", "Expected native " + kind)
    return obj


def _opening(ctx, kind, action, *, operation, expected_path=None, expected_mesh_path=None):
    if project.is_open():
        raise PreconditionError("project_already_open", "Close the current project explicitly first.")
    expected_session = ctx.session_id
    expected_canonical_path = _canonical_path(expected_path) if expected_path is not None else None
    expected_canonical_mesh = _canonical_path(expected_mesh_path) if expected_mesh_path is not None else None
    job = ctx.jobs.create(kind, operation=operation)
    job.start()
    timer = QTimer()
    timer.setInterval(150)
    job.add_cleanup(timer.stop)
    job.add_cleanup(timer.deleteLater)
    elapsed = [0]

    def poll():
        if job.state in TERMINAL or ctx.session_id != expected_session:
            timer.stop()
            return
        elapsed[0] += 150
        if project.is_open() and project.is_in_edition_state() and not project.is_busy():
            if expected_canonical_path is not None:
                actual_path = project.file_path()
                if _canonical_path(actual_path) != expected_canonical_path:
                    job.fail(
                        "project_path_mismatch",
                        "Opened editable project does not match the requested canonical path.",
                        {"expected_path": str(expected_path), "actual_path": actual_path},
                    )
                    return
            if expected_canonical_mesh is not None:
                actual_mesh = project.last_imported_mesh_path()
                if _canonical_path(actual_mesh) != expected_canonical_mesh:
                    job.fail(
                        "project_mesh_mismatch",
                        "Created project mesh does not match the requested mesh identifier.",
                        {"expected_mesh_path": str(expected_mesh_path), "actual_mesh_path": actual_mesh},
                    )
                    return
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
        job.fail(getattr(exc, "code", type(exc).__name__), str(exc))
        raise
    return job.accepted()


def create(ctx, args):
    path = _path(args["mesh_path"], exists=True)
    maps = [str(_path(p, exists=True)) for p in args.get("mesh_maps", [])]
    template = str(_path(args["template_path"], exists=True)) if args.get("template_path") else None
    settings = _settings(ctx, "Settings", args.get("settings", {}))
    return _opening(
        ctx, "project_create",
        lambda: project.create(str(path), maps or None, template, settings),
        operation="painter_project_create",
        expected_mesh_path=path,
    )


def open_project(ctx, args):
    path = _path(args["path"], ".spp", True)
    return _opening(
        ctx, "project_open",
        lambda: project.open(str(path)),
        operation="painter_project_open",
        expected_path=path,
    )


def close(ctx, args):
    if project.needs_saving() and not args.get("discard_changes", False):
        raise PreconditionError("unsaved_changes", "Save or explicitly request discard_changes.")
    project.close()
    return {"closed": not project.is_open()}


def info(ctx, args):
    return {**ctx.status(), "uuid": str(project.get_uuid()),
            "mesh_path": project.last_imported_mesh_path(),
            "last_saved_version": ctx.encode(project.last_saved_substance_painter_version()),
            "bounds": ctx.encode(project.get_scene_bounding_box())}


def save(ctx, args):
    kind = args.get("kind", "save")
    raw_path = args.get("path")
    # PNT-01: General save (kind omitted or 'save') cannot accept an explicit path.
    if kind == "save" and "path" in args and raw_path is not None:
        raise PreconditionError(
            "path_not_allowed",
            "General save (kind omitted or 'save') writes to the current project path; omit path or use kind='as', 'copy', or 'template'.",
            {"kind": kind, "path": raw_path},
        )
    target = None
    if kind != "save":
        if not raw_path:
            raise PreconditionError("path_required", "Save kind '" + kind + "' requires an explicit absolute target path.")
        target = _path(raw_path, ".spt" if kind == "template" else ".spp")
    existing = project.file_path()
    if kind == "save" and not existing:
        raise PreconditionError(
            "initial_save_requires_as",
            "Current project has never been saved; use kind='as' with an explicit .spp path for the initial save.",
        )
    template_ts_name = None
    if kind == "template":
        if "texture_set" not in args or args["texture_set"] is None:
            raise PreconditionError("texture_set_required", "Save kind='template' requires a texture_set reference.")
        ts = ctx.refs.resolve(args["texture_set"], "texture_set")
        from ..codec import texture_set_name
        template_ts_name = texture_set_name(ts)

    accepted_target = target.resolve() if target is not None else Path(existing).expanduser().resolve()
    overwrite = bool(args.get("overwrite", False))
    if kind != "save" and accepted_target.exists() and not overwrite:
        raise PreconditionError("file_exists", "Set overwrite=true to replace the destination.", {"path": str(accepted_target)})
    if kind == "save" and accepted_target.exists() and not overwrite:
        raise PreconditionError("overwrite_required", "Saving the current SPP requires overwrite=true.", {"path": str(accepted_target)})

    mode = ctx.enum("project.ProjectSaveMode", args.get("mode", "Full"))
    pre_save = _file_digest_snapshot(accepted_target)
    expected_session = ctx.session_id
    expected_document = ctx.document_id
    expected_uuid = str(project.get_uuid())
    expected_current_path = _canonical_path(existing)
    initial_project_path = existing
    initial_dirty = bool(project.needs_saving())

    job = ctx.jobs.create("project_save", operation="painter_project_save")
    job.start()

    def perform():
        if job.state in TERMINAL or job.state not in {"queued", "running"}:
            return
        try:
            # PNT-02: Re-verify session, document ownership, current path, and busy state right before saving.
            if ctx.session_id != expected_session or ctx.document_id != expected_document:
                job.fail("document_changed", "Session or document changed before native save executed; no save was invoked.")
                return
            if not project.is_open() or not project.is_in_edition_state():
                job.fail("no_editable_project", "Project is no longer open/editable before native save executed.")
                return
            if project.is_busy():
                job.fail("busy", "Painter became busy before native save executed; no save was invoked.")
                return
            current_uuid = str(project.get_uuid())
            current_path = project.file_path()
            if current_uuid != expected_uuid or _canonical_path(current_path) != expected_current_path:
                job.fail(
                    "document_changed",
                    "Active project identity or path changed before native save executed; no save was invoked.",
                    {"expected_uuid": expected_uuid, "actual_uuid": current_uuid,
                     "expected_path": initial_project_path, "actual_path": current_path},
                )
                return

            executed_target = accepted_target
            if kind == "save":
                project.save(mode)
            elif kind == "as":
                project.save_as(str(executed_target), mode)
            elif kind == "copy":
                project.save_as_copy(str(executed_target), mode)
            else:
                project.save_as_template(str(executed_target), template_ts_name)

            completed_target = executed_target
            post_save = _file_digest_snapshot(completed_target)
            native_project_path = project.file_path()
            native_dirty = bool(project.needs_saving())
            accepted_canon = _canonical_path(accepted_target)
            executed_canon = _canonical_path(executed_target)
            completed_canon = _canonical_path(completed_target)
            target_path_matched = (accepted_canon == executed_canon == completed_canon)

            if not post_save["is_file"] or (post_save["size"] or 0) == 0:
                job.fail(
                    "save_output_missing",
                    "Native save returned but no nonempty output file exists.",
                    {"kind": kind, "path": str(completed_target), "pre_save": pre_save, "post_save": post_save,
                     "project_path": native_project_path, "dirty": native_dirty},
                )
                return

            if not pre_save["exists"]:
                changed = True
                write_evidence = "created_new"
            else:
                digest_changed = post_save["sha256"] != pre_save["sha256"]
                mtime_changed = post_save["mtime_ns"] != pre_save["mtime_ns"]
                size_changed = post_save["size"] != pre_save["size"]
                changed = bool(digest_changed or mtime_changed or size_changed)
                if changed:
                    write_evidence = "modified"
                elif kind == "save" and not initial_dirty and not native_dirty:
                    write_evidence = "no_op"
                else:
                    write_evidence = "unconfirmed"

            result = {
                "kind": kind,
                "path": str(completed_target),
                "accepted_path": str(accepted_target),
                "executed_path": str(executed_target),
                "completed_path": str(completed_target),
                "target_path_matched": target_path_matched,
                "bytes": post_save["size"],
                "sha256": post_save["sha256"],
                "pre_save": pre_save,
                "post_save": post_save,
                "changed": changed,
                "write_evidence": write_evidence,
                "project_path": native_project_path,
                "initial_project_path": initial_project_path,
                "dirty": native_dirty,
                "initial_dirty": initial_dirty,
            }
            if kind == "as":
                switched = _canonical_path(native_project_path) == completed_canon
                result["project_path_switched"] = switched
                if not switched:
                    job.fail(
                        "save_as_path_mismatch",
                        "Native save_as completed, but active project path did not switch to the requested target.",
                        result,
                    )
                    return
            elif kind in {"copy", "template"}:
                result["source_project_preserved"] = (_canonical_path(native_project_path) == expected_current_path)
            else:
                result["project_path_matches_target"] = (_canonical_path(native_project_path) == completed_canon)

            job.succeed(result)
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc))

    # PNT-02: Job-owned QTimer stopped and deleted on job completion/invalidation.
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(perform)
    job._save_timer = timer
    job.add_cleanup(timer.stop)
    job.add_cleanup(timer.deleteLater)
    try:
        timer.start(0)
    except Exception as exc:
        job.fail(type(exc).__name__, str(exc))
        raise
    return job.accepted({"kind": kind, "path": str(accepted_target), "accepted_path": str(accepted_target)})


def reload_mesh(ctx, args):
    path = _path(args["mesh_path"], exists=True)
    settings = _settings(ctx, "MeshReloadingSettings", args.get("settings", {}))
    expected_session = ctx.session_id
    expected_document = ctx.document_id
    expected_uuid = str(project.get_uuid())
    job = ctx.jobs.create("mesh_reload", operation="painter_mesh_reload")
    job.start()

    def completed(status):
        # PNT-02: Check terminal state and document ownership BEFORE clearing any references.
        if job.state in TERMINAL:
            return
        if (ctx.session_id != expected_session or ctx.document_id != expected_document
                or not project.is_open() or str(project.get_uuid()) != expected_uuid):
            job.fail(
                "document_changed",
                "Document changed before mesh reload completed; references of the current document were preserved.",
                {"expected_document": expected_document, "current_document": ctx.document_id},
            )
            return
        if status == project.ReloadMeshStatus.SUCCESS:
            ctx.refs.clear()
            job.succeed({"mesh_path": project.last_imported_mesh_path(), "document": expected_document})
        else:
            job.fail("mesh_reload_failed", "Painter rejected the mesh reload.")

    try:
        project.reload_mesh(str(path), settings, completed)
    except Exception as exc:
        job.fail(getattr(exc, "code", type(exc).__name__), str(exc))
        raise
    return job.accepted()


def channel_data(ctx, channel):
    return {"type": ctx.encode(channel.type()), "format": ctx.encode(channel.format()),
            "label": channel.label(), "color": channel.is_color(), "bits": channel.bit_depth()}


def stack_data(ctx, stack):
    return {"ref": ctx.refs.put(stack, "stack", stack.stack_id), "name": stack.name(),
            "channels": [channel_data(ctx, c) for c in stack.all_channels().values()]}


def texture_data(ctx, ts):
    from ..codec import texture_set_name
    return {"ref": ctx.refs.put(ts, "texture_set", ts.material_id), "name": texture_set_name(ts),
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
    # PNT-07: Omitting values or setting identical values is a read/no-op (no revision bump).
    meta = project.Metadata(args["context"])
    existing_keys = list(meta.list())
    before = {key: ctx.encode(meta.get(key)) for key in existing_keys}
    if "values" not in args or args["values"] is None:
        return Envelope("success", changes_applied=False, effect_scope="none", data=before)
    values = args["values"]
    if not isinstance(values, dict):
        raise PreconditionError("invalid_metadata_values", "values must be a JSON object.")
    if not values:
        return Envelope("success", changes_applied=False, effect_scope="none", data=before)
    to_write = []
    for key, value in values.items():
        encoded = ctx.encode(value)
        if key not in before or before[key] != encoded:
            to_write.append((key, value))
    if not to_write:
        return Envelope("success", changes_applied=False, effect_scope="none", data=before)
    for key, value in to_write:
        meta.set(key, value)
    after = {key: ctx.encode(meta.get(key)) for key in meta.list()}
    return Envelope("success", changes_applied=True, effect_scope="document", data=after)


def mesh_map(ctx, args):
    # PNT-07: Omitting resource or assigning the identical URL is a read/no-op (no revision bump).
    ts = ctx.refs.resolve(args["target"], "texture_set")
    usage = ctx.enum("textureset.MeshMapUsage", args["usage"])
    current_rid = ts.get_mesh_map_resource(usage)
    current_url = current_rid.url() if current_rid else None
    if "resource" not in args or args["resource"] is None:
        return Envelope("success", changes_applied=False, effect_scope="none", data={"resource": current_url})
    res = args["resource"]
    if not isinstance(res, dict) or not isinstance(res.get("url"), str) or not res["url"].strip():
        raise PreconditionError("invalid_resource", "resource must be an object containing a non-empty url string.")
    target_rid = resource.ResourceID.from_url(res["url"])
    target_url = target_rid.url()
    if target_url == current_url:
        return Envelope("success", changes_applied=False, effect_scope="none",
                        data={"resource": current_url, "unchanged": True})
    ts.set_mesh_map_resource(usage, target_rid)
    rid = ts.get_mesh_map_resource(usage)
    return Envelope("success", changes_applied=True, effect_scope="document",
                    data={"resource": rid.url() if rid else None})


def register(registry):
    handler_map = {
        "painter_project_create": create,
        "painter_project_open": open_project,
        "painter_project_close": close,
        "painter_project_save": save,
        "painter_project_info": info,
        "painter_project_metadata": metadata,
        "painter_mesh_reload": reload_mesh,
        "painter_texture_sets": texture_sets,
        "painter_texture_set_edit": texture_edit,
        "painter_uv_tile_edit": tile_edit,
        "painter_stack_activate": stack_activate,
        "painter_channel_edit": channel_edit,
        "painter_mesh_map": mesh_map,
    }
    descriptor_names = [d["name"] for d in TOOLS]
    if len(descriptor_names) != len(set(descriptor_names)) or set(descriptor_names) != set(handler_map):
        raise ValueError("Painter project tool/handler mismatch.")
    for descriptor in TOOLS:
        registry.add(descriptor, handler_map[descriptor["name"]])
