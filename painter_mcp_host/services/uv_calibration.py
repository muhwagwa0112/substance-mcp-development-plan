"""Native isolated-dot measurement, owned undo, then affine approval."""
from pathlib import Path
import tempfile
import time
import uuid

import shiboken6
from PySide6.QtCore import QEvent, QPointF, QTimer, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication
from substance_painter import layerstack, project, textureset, ui as painter_ui

from ..errors import PainterError, PreconditionError
from . import effect_move, history, layer_ui, layers, mesh_coordinates, paint_controls, paint_raster, uv_affine, uv_coordinates, ui


def calibrate(ctx, args, viewport):
    uv_affine.require_platform()
    if (painter_ui.get_current_mode() != painter_ui.UIMode.Edition
            or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
        raise PreconditionError("uv_affine_context_required", "Native affine calibration requires Edition mode without a modal/popup.")
    if not uv_coordinates._foreground(ui._root()):
        raise PreconditionError("uv_viewport_not_foreground", "Activate Painter before native calibration; no input or temporary layer was created.")
    if viewport.property("hasPendingAnimation") is not False:
        raise PreconditionError("uv_affine_view_animating", "Wait for the native view animation to finish before calibration.")
    stack = textureset.get_active_stack()
    tiles = [list(tile) for tile in paint_raster.tile_coordinates(stack)] if stack.material().has_uv_tiles() else None
    if not tiles:
        raise PreconditionError("uv_affine_udim_required", "Native affine calibration currently requires a UV-tile Content stack.")
    points = args["screen_points"]
    uv_affine.screen_points(points, viewport)
    selected = layerstack.get_selected_nodes(stack)
    if len(selected) != 1 or not isinstance(selected[0], layerstack.LayerNode):
        raise PreconditionError("uv_affine_selection_required", "Select one native layer before calibration so its exact UID and selection part can be restored.")
    original_uid, original_part = selected[0].uid(), layerstack.get_selection_type(selected[0])
    tools = paint_controls.tools()
    selected_tools = [key for key, value in tools.items() if value.get("selected")]
    if len(selected_tools) != 1 or selected_tools[0].startswith("path_"):
        raise PreconditionError("uv_affine_tool_required", "Select one ordinary painting tool before calibration.")
    original_tool = selected_tools[0]
    if paint_controls.read()["size"]["value"] > 1:
        raise PreconditionError("uv_affine_brush_too_large", "The existing native brush must have size at most 1; calibration does not change brush/material settings.")
    _, mesh = mesh_coordinates.document_mesh()
    native_binding = uv_affine.binding(ctx, viewport, stack, mesh["sha256"])
    before_tree = effect_move._tree(stack)
    before_roots = [node.uid() for node in layerstack.get_root_layer_nodes(stack)]
    before_sources = {uid: layer_ui._source_uids([layerstack.get_node_by_uid(uid)]) for uid in before_tree}
    uv_affine.invalidate(ctx)
    watch = history.Watch("uv_affine_input", group=False)
    try:
        lifetime = uv_affine.InputLifetime(ctx, viewport)
    except Exception:
        watch.close()
        raise
    try:
        job = ctx.jobs.create("uv_affine_calibration", operation="painter_uv_calibrate")
    except Exception:
        watch.close()
        lifetime.close()
        raise
    job.start()
    private = tempfile.TemporaryDirectory(prefix="painter-mcp-affine-")
    timer = QTimer()
    timer.setSingleShot(True)
    state = {"phase": "prepare", "uid": None, "name": "MCP UV calibration "+str(uuid.uuid4()), "input_events": 0, "index": 0, "samples": [],
             "history_watch": None, "owned": None, "undo_triggered": False, "undo_verified": False,
             "deleted": False, "restored": False, "cancelled": False, "failure": None, "mapping": None,
             "baseline": None, "baseline_info": None, "current": None, "current_info": None,
             "captures": 0, "deadline": time.monotonic()+45}

    def running():
        return job.state in {"running", "cancelling"}

    def document_guard():
        if ctx.document_id != job.document or not project.is_open():
            raise PainterError("uv_affine_document_changed", "The calibration document changed; no operation will target another document.")

    def guard():
        document_guard()
        lifetime.check_native_stack()
        if watch.user_input or lifetime.reason:
            raise PainterError("uv_affine_input_interrupted", "Native user input, view action or viewport geometry interrupted calibration.", {"reason": lifetime.reason})
        if (not shiboken6.isValid(viewport) or not viewport.isVisible() or not viewport.isEnabled()
                or uv_affine.binding(ctx, viewport, stack, mesh["sha256"]) != native_binding
                or textureset.get_active_stack().stack_id != stack.stack_id
                or viewport.property("hasPendingAnimation") is not False
                or painter_ui.get_current_mode() != painter_ui.UIMode.Edition
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
            raise PainterError("uv_affine_context_changed", "Native stack, tiles, viewport or input context changed.")
        if not uv_coordinates._foreground(ui._root()):
            raise PainterError("uv_viewport_not_foreground", "Painter lost the actual foreground during native calibration.")
        if state["uid"] is not None:
            node = layerstack.get_node_by_uid(state["uid"])
            if ([x.uid() for x in layerstack.get_selected_nodes(stack)] != [node.uid()]
                    or layerstack.get_selection_type(node) != layerstack.SelectionType.Content
                    or not paint_controls.action("paint").isChecked()
                    or layerstack.get_root_layer_nodes(stack)[0].uid() != node.uid()):
                raise PainterError("uv_affine_target_changed", "The exclusive topmost temporary Paint Content target changed.")

    def capture():
        state["captures"] += 1
        return paint_raster.capture(state["uid"] or original_uid, "baseColor", uv_affine.RESOLUTION,
                                    Path(private.name)/("capture-"+str(state["captures"])+".png"), stack=stack)

    def details():
        return {"profile": uv_affine.PROFILE, "temporary_layer_uid": state["uid"], "phase": state["phase"],
                "coordinate_mapping_authorized": False,
                "native_history_modified": state["uid"] is not None,
                "input_events_sent": state["input_events"], "samples": list(state["samples"]),
                "owned_undo_triggered": state["undo_triggered"], "owned_undo_verified": state["undo_verified"],
                "temporary_layer_deleted": state["deleted"],
                "changes_may_remain": state["uid"] is not None and not state["restored"]}

    def schedule(phase, delay=100):
        state["phase"] = phase
        if running():
            job.update(data=details())
            timer.start(delay)

    def failed(exc):
        if state["failure"] is None:
            state["failure"] = {"code": getattr(exc, "code", type(exc).__name__), "message": str(exc),
                                "diagnostic": getattr(exc, "data", None)}
        if state["phase"] in {"cleanup", "final_read"}:
            # Never retry a native undo or destructive cleanup after uncertainty.
            job.fail(state["failure"]["code"], state["failure"]["message"], {**details(), "failure": state["failure"]})
        elif state["phase"] in {"close_stroke", "verify_undo"}:
            schedule("cleanup", 0)
        else:
            schedule("close_stroke", 0)

    def emit_dot(point):
        local = QPointF(*point)
        global_point = viewport.mapToGlobal(local)
        for kind, buttons in ((QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
                              (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
            event = QMouseEvent(kind, local, global_point, Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier)
            event.setTimestamp(int(time.monotonic()*1000))
            QApplication.sendEvent(viewport, event)
            state["input_events"] += 1

    def remove_temporary():
        if state["uid"] is None:
            return
        document_guard()
        if watch.user_input or lifetime.reason == "native_user_input":
            raise PainterError("uv_affine_temporary_user_intervention", "User input occurred while the temporary layer existed; its UID was preserved for inspection.")
        node = layerstack.get_node_by_uid(state["uid"])
        if (not isinstance(node, layerstack.PaintLayerNode) or node.get_parent() is not None
                or node.get_name() != state["name"] or node.get_stack().stack_id != stack.stack_id
                or node.has_mask() or node.content_effects() or node.instances()):
            raise PainterError("uv_affine_temporary_layer_changed", "The temporary layer gained dependencies/children or changed parent; it was preserved.")
        changes = layers._Changes()
        layers._release_removed_selection(changes, stack, {node.uid()})
        with layerstack.ScopedModification("Painter MCP: remove UV calibration layer"):
            layerstack.delete_node(node)
        try:
            layerstack.get_node_by_uid(state["uid"])
        except ValueError:
            state["deleted"] = True
        else:
            raise PainterError("uv_affine_temporary_delete_unconfirmed", "The exact temporary UID survived native deletion.")
        ctx.bump()

    def step():
        if not running():
            return
        try:
            document_guard()
            if project.is_busy():
                if time.monotonic() >= state["deadline"]:
                    raise PainterError("uv_affine_native_busy", "Native Painter work did not settle within the calibration deadline.")
                timer.start(100)
                return
            phase = state["phase"]
            if phase == "prepare":
                guard()
                state["baseline"], state["baseline_info"] = capture()
                guard()
                with layerstack.ScopedModification("Painter MCP: temporary UV calibration layer"):
                    node = layerstack.insert_paint(layerstack.InsertPosition.from_textureset_stack(stack))
                    state["uid"] = node.uid()
                    node.set_name(state["name"])
                if state["uid"] in before_tree:
                    raise PainterError("uv_affine_temporary_layer_invalid", "Native insertion reused an existing node UID.")
                ctx.bump()
                layerstack.set_selected_nodes([node])
                layerstack.set_selection_type(node, layerstack.SelectionType.Content)
                paint_controls.select("paint")
                viewport.setFocus(Qt.FocusReason.OtherFocusReason)
                schedule("baseline")
            elif phase == "baseline":
                guard()
                state["current"], state["current_info"] = capture()
                guard()
                if state["current_info"]["sha256"] != state["baseline_info"]["sha256"]:
                    raise PainterError("uv_affine_empty_layer_changed_pixels", "The empty temporary Paint layer changed the native stack output.")
                if paint_controls.read()["size"]["value"] > 1:
                    raise PainterError("uv_affine_brush_too_large", "The native brush size changed before the first probe.")
                state["history_watch"] = history.Watch("uv_affine_calibration", group=True)
                schedule("dot", 0)
            elif phase == "dot":
                guard()
                emit_dot(points[state["index"]])
                schedule("read_dot", 200)
            elif phase == "read_dot":
                guard()
                after, info = capture()
                guard()
                dot = uv_affine.changed_dot(state["current"], after, info, tiles, before_info=state["current_info"])
                if state["samples"] and any(math_distance(dot["uv"], old["uv"]) < 4/uv_affine.RESOLUTION for old in state["samples"]):
                    raise PainterError("uv_affine_probe_overlap", "Distinct native screen probes did not produce separated native UV observations.")
                state["samples"].append({"screen_pixel": list(points[state["index"]]), **dot,
                                         "before_sha256": state["current_info"]["sha256"], "after_sha256": info["sha256"]})
                state["current"], state["current_info"] = after, info
                state["index"] += 1
                if state["index"] < 4:
                    schedule("dot", 0)
                else:
                    state["mapping"] = uv_affine.fit(state["samples"])
                    schedule("close_stroke", 0)
            elif phase == "close_stroke":
                hw = state["history_watch"]
                if hw is not None:
                    hw.close()
                    after, info = capture()
                    owned = hw.own(ctx, state["uid"], "baseColor", uv_affine.RESOLUTION, state["baseline_info"], info, raster_stack=stack)
                    if owned.get("available"):
                        state["owned"] = ctx.refs.resolve(owned["ref"], "history")
                        if watch.user_input or lifetime.reason == "native_user_input":
                            raise PainterError("uv_affine_input_interrupted", "User input occurred before owned undo; no history action was triggered.")
                        history._guard(ctx, state["owned"], "undo")
                        history._action("UNDO").trigger()
                        state["owned"].state = "pending"
                        state["undo_triggered"] = True
                        schedule("verify_undo", 150)
                        return
                    if state["failure"] is None:
                        state["failure"] = {"code": "uv_affine_owned_undo_unavailable", "message": owned.get("reason", "Owned undo was not established.")}
                schedule("cleanup", 0)
            elif phase == "verify_undo":
                owned = state["owned"]
                if (watch.user_input or history._stack() is not owned.stack or owned.stack.index() != owned.index
                        or owned.stack.count() != owned.count or not owned.command_tree.matches(owned.stack.command(owned.index))):
                    owned.state = "unknown"
                    raise PainterError("uv_affine_owned_undo_mismatch", "Native undo did not restore the exclusively identified probe macro position/tree.")
                _, info = capture()
                if info["sha256"] != state["baseline_info"]["sha256"]:
                    owned.state = "unknown"
                    raise PainterError("uv_affine_undo_pixels_mismatch", "Native undo did not restore every original decoded tile hash.")
                owned.state = "undone"
                state["undo_verified"] = True
                schedule("cleanup", 0)
            elif phase == "cleanup":
                remove_temporary()
                if not watch.user_input and lifetime.reason is None:
                    layerstack.set_selected_nodes([layerstack.get_node_by_uid(original_uid)])
                    layerstack.set_selection_type(layerstack.get_node_by_uid(original_uid), original_part)
                    paint_controls.select(original_tool)
                schedule("final_read")
            elif phase == "final_read":
                _, restored = capture()
                if (state["baseline_info"] is None or restored["sha256"] != state["baseline_info"]["sha256"]
                        or [n.uid() for n in layerstack.get_root_layer_nodes(stack)] != before_roots
                        or effect_move._tree(stack) != before_tree
                        or any(layer_ui._source_uids([layerstack.get_node_by_uid(uid)]) != source_uids for uid, source_uids in before_sources.items())):
                    raise PainterError("uv_affine_cleanup_mismatch", "Original native rasters, node tree or editable sources were not restored exactly.")
                restoration = {"owned_undo_verified": state["undo_verified"], "exact_before_hash_restored": True,
                               "temporary_layer_deleted": state["deleted"], "before_sha256": restored["sha256"],
                               "tiles": restored["tiles"]}
                state["restored"] = True
                if state["failure"] or state["cancelled"]:
                    problem = state["failure"] or {"code": "cancelled", "message": "Calibration was cancelled and its temporary layer was cleaned up."}
                    job.finish("cancelled" if state["cancelled"] else "failed", {**details(), "restoration": restoration, "failure": problem},
                               None if state["cancelled"] else {"code": problem["code"], "message": problem["message"]})
                    return
                if watch.user_input or lifetime.reason or state["mapping"] is None:
                    raise PainterError("uv_affine_input_interrupted", "The native calibration view/input lifetime changed before approval.")
                if ([node.uid() for node in layerstack.get_selected_nodes(stack)] != [original_uid]
                        or layerstack.get_selection_type(layerstack.get_node_by_uid(original_uid)) != original_part
                        or not paint_controls.action(original_tool).isChecked()):
                    raise PainterError("uv_affine_selection_restore_mismatch", "The original native selection part/tool was not restored.")
                _, current_mesh = mesh_coordinates.document_mesh()
                if current_mesh["sha256"] != mesh["sha256"] or uv_affine.binding(ctx, viewport, stack, mesh["sha256"]) != native_binding:
                    raise PainterError("uv_affine_mesh_changed", "The native mesh or viewport binding changed before approval.")
                mapping = uv_affine.approve(ctx, viewport, stack, mesh["sha256"], state["mapping"], restoration)
                job.succeed({**details(), "mapping": mapping, "restoration": restoration, "coordinate_mapping_authorized": True})
        except Exception as exc:
            failed(exc)

    def cancel():
        state["cancelled"] = True
        if state["phase"] not in {"verify_undo", "cleanup", "final_read"}:
            schedule("close_stroke", 0)
        return True

    def close():
        timer.stop()
        if state["history_watch"] is not None:
            state["history_watch"].close()
        watch.close()
        lifetime.close()
        timer.deleteLater()
        private.cleanup()

    timer.timeout.connect(step)
    job.add_cleanup(close)
    job.set_cancel(cancel)
    timer.start(0)
    return job.accepted({"profile": uv_affine.PROFILE, "screen_points": points, "channel_identifier": "baseColor",
                         "frame_view": False, "coordinate_mapping_authorized": False})


def math_distance(a, b):
    return ((a[0]-b[0])**2+(a[1]-b[1])**2)**.5
