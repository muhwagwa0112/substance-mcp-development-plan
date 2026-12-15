"""Owned stroke history read through the same asynchronous native raster.

These references deliberately use a separate kind. The synchronous composed
stack reader in the ordinary history tools must never stand in for a mask.
"""
from dataclasses import dataclass
import time

import shiboken6
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from substance_painter import exception, project

from ..errors import PainterError, PreconditionError
from . import history, paint_layer_raster, ui, uv_coordinates


KIND = "native_raster_history"


@dataclass
class OwnedRaster:
    native: history.OwnedStroke
    target: object
    project_uuid: str
    native_channel: object
    tiles: dict
    map_identity: tuple
    before_tiles: tuple
    after_tiles: tuple


def _raster_tiles(info):
    return tuple((tile["udim"], tuple(tile["uv_tile"]), tile["native_channel_name"],
                  tile["sha256"], tile["width"], tile["height"],
                  tile.get("sample_type", "uint8"), tile.get("channels", 4),
                  tile.get("alpha", "straight")) for tile in info["tiles"])


def own(ctx, watch, target, resolution, before, after, native_channel):
    watch.close()
    stack = watch.stack
    if (watch.user_input or history._stack() is not stack or stack.index() != watch.index + 1
            or stack.count() != stack.index()):
        return {"available": False, "reason": "No exclusive native stroke macro survived raster export."}
    command = stack.command(watch.index)
    if command is None or command.id() != -1 or command.text() != watch.macro_label or command.childCount() < 1:
        return {"available": False, "reason": "The native command is not the complete nonempty bridge stroke macro."}
    tree = history.CommandTree.capture(command)
    if not tree.matches(command):
        return {"available": False, "reason": "The complete native command tree could not be captured."}
    tiles = paint_layer_raster.prerequisites(target, resolution, native_channel)
    before_tiles, after_tiles = _raster_tiles(before), _raster_tiles(after)
    map_identity = paint_layer_raster.map_identity(before)
    if map_identity != paint_layer_raster.map_identity(after):
        raise PainterError("history_raster_identity_mismatch", "Native export identity or encoding changed during the stroke.")
    expected_tiles = sorted((udim, (tile["u"], tile["v"]), tuple(tile["resolution"])) for udim, tile in tiles.items())
    for info, records in ((before, before_tiles), (after, after_tiles)):
        if (info["raster_scope"] != target.raster_scope or info["raster_uid"] != target.owner_uid
                or info["native_export_action"] != paint_layer_raster._ACTIONS[target.part]
                or info["blank_tiles_inferred"] is not False
                or sorted((r[0], r[1], (r[4], r[5])) for r in records) != expected_tiles):
            raise PainterError("history_raster_identity_mismatch", "The native raster does not identify this exact target, export action and complete native tile set.")
    if [r[:3] + r[4:] for r in before_tiles] != [r[:3] + r[4:] for r in after_tiles]:
        raise PainterError("history_raster_identity_mismatch", "The native map names, tile order, sample precision or dimensions changed during the owned stroke.")
    native = history.OwnedStroke(ctx.document_id, stack, command, watch.index, stack.count(), target.owner_uid,
                                 "mask" if target.part == "mask" else native_channel, resolution,
                                 before["sha256"], after["sha256"], tree)
    owned = OwnedRaster(native, target, str(project.get_uuid()), native_channel, tiles,
                        map_identity, before_tiles, after_tiles)
    return {"available": True, "ref": ctx.refs.put(owned, KIND), "native_index": watch.index,
            "native_text": command.text(), "command_merge_id": command.id(),
            "native_child_count": command.childCount(), "native_command_count": tree.count(),
            "scope": "complete_owned_stroke_macro", "raster_scope": before["raster_scope"],
            "operation": "painter_paint_raster_history", "same_native_export_required": True}


def _context(ctx, owned, *, foreground=True):
    if (not isinstance(owned, OwnedRaster) or ctx.document_id != owned.native.document or not project.is_open()
            or str(project.get_uuid()) != owned.project_uuid):
        raise PainterError("history_changed", "Native raster history belongs to another document/session.")
    if not owned.target.matches():
        raise PainterError("history_selection_changed", "Select the exact owned stroke target and Content/Mask part first.")
    if paint_layer_raster.prerequisites(owned.target, owned.native.resolution, owned.native_channel) != owned.tiles:
        raise PainterError("history_raster_tiles_changed", "Native tile identities or resolutions changed since the owned stroke.")
    if QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PainterError("history_context_changed", "Resolve the current modal/popup before native raster history.")
    if foreground and not uv_coordinates._foreground(ui._root()):
        raise PainterError("history_foreground_required", "Painter must already be the actual foreground; history never activates it.")


def status(ctx, args):
    records = [obj for kind, obj in ctx.refs.objects.values() if kind == KIND and isinstance(obj, OwnedRaster)]
    result = []
    for owned in records[-args.get("limit", 20):]:
        eligible, reasons = [], {}
        for action in ("undo", "redo"):
            try:
                _context(ctx, owned, foreground=False)
                history._guard(ctx, owned.native, action)
                eligible.append(action)
            except Exception as exc:
                reasons[action] = {"code": getattr(exc, "code", type(exc).__name__), "message": str(exc)}
        result.append({"ref": ctx.refs.put(owned, KIND), "uid": owned.target.uid,
                       "raster_uid": owned.target.owner_uid, "target": owned.target.part,
                       "state": owned.native.state, "eligible_actions": eligible,
                       "ineligible_reasons": reasons, "foreground_required_for_execution": True,
                       "same_native_export_required": True})
    return {"owned": result, "scope": "native_per_layer_or_mask_stroke_history"}


@dataclass
class PendingAction:
    close: object
    cancel: object
    outcome: object


def begin(ctx, job, owned, action, complete, failure, *, allow_cancelling=False, interrupted=None):
    """Run the same exact native raster action inside an existing owning job."""
    if action not in {"undo", "redo"}:
        raise ValueError("Expected undo or redo.")
    native = owned.native
    try:
        _context(ctx, owned)
        stack = history._guard(ctx, native, action)
        history._action("UNDO" if action == "undo" else "REDO")
    except Exception as exc:
        raise PreconditionError(getattr(exc, "code", type(exc).__name__), str(exc), getattr(exc, "data", None)) from exc
    private = paint_layer_raster.PrivateStage("painter-mcp-native-history-")
    try:
        watch = paint_layer_raster._InputWatch(ui._root())
    except Exception:
        private.close([])
        raise
    timer = QTimer()
    timer.setSingleShot(True)
    state = {"phase": "reading_current", "action_triggered": False, "current": None, "deadline": None}
    captures = []

    def outcome():
        selection_restored, read_error = False, None
        try:
            selection_restored = ctx.document_id == native.document and project.is_open() and owned.target.matches()
        except Exception as exc:
            read_error = str(exc)
        return {"uid": owned.target.uid, "action": action, "phase": state["phase"],
                "native_action_triggered": state["action_triggered"],
                "texture_changes_may_remain": state["action_triggered"],
                "selection_restored": selection_restored, "selection_readback_error": read_error,
                "native_export_return_unconfirmed": any(paint_layer_raster.native_return_unconfirmed(child) for child in captures),
                "retained_stage_directory": str(private.path) if not private.closed and any(paint_layer_raster.native_return_unconfirmed(child) for child in captures) else None,
                "changes_may_remain": state["action_triggered"] or not selection_restored,
                "history_state": native.state, "same_native_export_required": True}

    def failed(exc):
        if closed:
            return
        if state["action_triggered"]:
            native.state = "unknown"
        cleanup_error = None
        try:
            close()
        except Exception as cleanup:
            cleanup_error = str(cleanup)
        failure(PainterError(getattr(exc, "code", type(exc).__name__), str(exc),
                             {**outcome(), "diagnostic": getattr(exc, "data", None), "cleanup_error": cleanup_error}))

    def context_guard():
        if (closed or job.state not in ({"running", "cancelling"} if allow_cancelling else {"running"})
                or watch.user_input or interrupted is not None and interrupted()):
            raise PainterError("history_input_interrupted", "Native user input interrupted the owned raster history job.")
        _context(ctx, owned)

    def result_guard():
        context_guard()
        expected_index = native.index if action == "undo" else native.index + 1
        if (not shiboken6.isValid(stack) or history._stack() is not stack or stack.count() != native.count
                or stack.index() != expected_index or not native.command_tree.matches(stack.command(native.index))):
            raise PainterError("history_result_mismatch", "Native history did not preserve the exact complete owned command tree and expected index.")

    def captured_result(_pixels, info):
        try:
            result_guard()
            expected = native.before if action == "undo" else native.after
            expected_tiles = owned.before_tiles if action == "undo" else owned.after_tiles
            if (paint_layer_raster.map_identity(info) != owned.map_identity
                    or info["sha256"] != expected or _raster_tiles(info) != expected_tiles):
                raise PainterError("history_pixels_mismatch", "The exact native layer/mask tile hashes did not return to the owned state.",
                                   {"expected_sha256": expected, "actual": info})
            native.state = "undone" if action == "undo" else "applied"
            complete({"uid": owned.target.uid, "raster_uid": owned.target.owner_uid, "action": action,
                         "native_index": stack.index(), "native_action_triggered": True,
                         "raster_scope": info["raster_scope"], "before_action": state["current"], "raster": info,
                         "exact_all_tile_hashes_restored": True, "same_native_export_required": True,
                         "tile_hashes_individually_matched": True, "tile_count": len(expected_tiles),
                         "native_command_count": native.command_tree.count(),
                         "target": ctx.refs.put(owned, KIND), "history_state": native.state})
        except Exception as exc:
            failed(exc)

    def capture(name, complete):
        child = paint_layer_raster.Capture(ctx, job, owned.target, native.resolution,
                    private.path/(name+".png"), complete, failed,
                    native_channel=owned.native_channel,
                    interrupted=lambda: watch.user_input or bool(interrupted and interrupted()),
                    allow_cancelling=allow_cancelling)
        captures.append(child)
        child.start()

    def captured_current(_pixels, info):
        try:
            context_guard()
            history._guard(ctx, native, action)
            expected = native.after if action == "undo" else native.before
            expected_tiles = owned.after_tiles if action == "undo" else owned.before_tiles
            if (paint_layer_raster.map_identity(info) != owned.map_identity
                    or info["sha256"] != expected or _raster_tiles(info) != expected_tiles):
                raise PainterError("history_raster_changed", "The exact native layer/mask pixels changed since the owned stroke; no history action was sent.",
                                   {"expected_sha256": expected, "actual": info})
            state.update(current=info, phase="apply")
            timer.start(0)
        except Exception as exc:
            failed(exc)

    def tick():
        if closed or job.state not in ({"running", "cancelling"} if allow_cancelling else {"running"}):
            return
        try:
            if state["phase"] == "await_native_idle":
                # Native history/export can transiently lock public project
                # getters. Check passive context first, then wait only within
                # the original deadline; never repeat the undo/redo action.
                if (ctx.document_id != job.document or not project.is_open() or watch.user_input
                        or interrupted is not None and interrupted()):
                    raise PainterError("history_context_changed", "Document or native input changed while history was settling.")
                if time.monotonic() >= state["deadline"]:
                    raise PainterError("history_native_busy", "Native history did not settle within 30 seconds; no action was repeated.")
                if project.is_busy():
                    timer.start(100)
                    return
                try:
                    context_guard()
                except exception.ProjectError as exc:
                    if str(exc) != "The project is locked.":
                        raise
                    timer.start(100)
                    return
            else:
                context_guard()
            if state["phase"] == "apply":
                history._guard(ctx, native, action)
                native_action = history._action("UNDO" if action == "undo" else "REDO")
                state["action_triggered"] = True
                native.state = "pending"
                native_action.trigger()
                state.update(phase="await_native_idle", deadline=time.monotonic()+30)
                timer.start(100)
            else:
                result_guard()
                state["phase"] = "reading_result"
                capture("result", captured_result)
            job.update(data={"uid": owned.target.uid, "action": action, "phase": state["phase"],
                             "native_action_triggered": state["action_triggered"]})
        except Exception as exc:
            failed(exc)

    def cancel():
        # There is no established native cancellation after save acceptance.
        # Do not delete its staging directory or call the action again.
        if any(not child.closed and (child.file_chosen or paint_layer_raster.native_return_unconfirmed(child)) for child in captures):
            return False
        if state["action_triggered"]:
            native.state = "unknown"
        close()
        return True

    def close_captures():
        failures = []
        for child in captures:
            try:
                child.close()
            except Exception as exc:
                failures.append(str(exc))
        if failures:
            raise PainterError("history_raster_cleanup_failed", "An owned native raster capture could not be fully closed.", {"errors": failures})

    closed = False

    def close():
        nonlocal closed
        if closed:
            return
        closed = True
        failures = []
        for callback in (timer.stop, close_captures, watch.close, timer.deleteLater, lambda: private.close(captures)):
            try:
                callback()
            except Exception as exc:
                failures.append(str(exc))
        if failures:
            raise PainterError("history_raster_cleanup_failed", "Native raster action cleanup did not fully complete.", {"errors": failures})

    timer.timeout.connect(tick)
    job.add_cleanup(close)
    try:
        capture("current", captured_current)
    except Exception as exc:
        failed(exc)
    return PendingAction(close, cancel, outcome)


def perform(ctx, args):
    action = args["action"]
    owned = ctx.refs.resolve(args["target"], KIND)
    try:
        _context(ctx, owned)
        history._guard(ctx, owned.native, action)
        history._action("UNDO" if action == "undo" else "REDO")
    except Exception as exc:
        raise PreconditionError(getattr(exc, "code", type(exc).__name__), str(exc), getattr(exc, "data", None)) from exc
    job = ctx.jobs.create("paint_raster_history_" + action, operation="painter_paint_raster_history")
    job.start()
    try:
        operation = begin(ctx, job, owned, action, job.succeed,
                          lambda exc: job.fail(getattr(exc, "code", type(exc).__name__), str(exc), getattr(exc, "data", None)))

        def cancel():
            try:
                if operation.cancel() is False:
                    return False
            except Exception as exc:
                job.fail(getattr(exc, "code", type(exc).__name__), str(exc), operation.outcome())
                return True
            job.finish("cancelled", operation.outcome())
            return True

        job.set_cancel(cancel)
    except Exception as exc:
        job.fail(getattr(exc, "code", type(exc).__name__), str(exc), getattr(exc, "data", None))
    return job.accepted({"uid": owned.target.uid, "action": action, "same_native_export_required": True})
