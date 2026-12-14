"""Isolated Mask dots, native PNG reads and owned undo before UV approval."""
import hashlib
import math
import time
import uuid

import shiboken6
from PySide6.QtCore import QEvent, QPointF, QTimer, Qt
from PySide6.QtGui import QCursor, QImage, QMouseEvent
from PySide6.QtWidgets import QApplication, QWidget
from substance_painter import colormanagement, layerstack, project, ui as painter_ui

from ..errors import PainterError, PreconditionError
from . import effect_move, history, layers, mesh_coordinates, paint_controls, paint_layer_history, recipe_cleanup
from . import paint_layer_raster, paint_resources, paint_targets, uv_affine, uv_coordinates, uv_navigation, ui


def calibrate(ctx, args, viewport):
    uv_affine.require_platform("painter_uv_mask_calibrate")
    original = paint_targets.from_args(ctx, {"node": args["node"], "target": "mask"})
    if not original.matches():
        raise PreconditionError("uv_mask_selection_required", "Select the exact requested native Mask/Mask Paint effect before calibration.")
    original.require_visible()
    if (painter_ui.get_current_mode() != painter_ui.UIMode.Edition
            or QApplication.activeModalWidget() or QApplication.activePopupWidget()
            or viewport.property("hasPendingAnimation") is not False
            or not uv_coordinates._foreground(ui._root())):
        raise PreconditionError("uv_mask_context_required", "Calibration requires an already foreground, settled Edition Mask viewport without a modal/popup; no activation or F is requested.")
    if viewport.devicePixelRatioF() != 1:
        raise PreconditionError("uv_mask_dpr_unprobed", "Mask view-restoration pixels currently require DPR 1, without fixed viewport dimensions.")
    points = args["screen_points"]
    uv_affine.screen_points(points, viewport)
    uv_coordinates.require_unoccluded(viewport)
    stack = original.stack
    native_tiles = paint_layer_raster.prerequisites(original, uv_affine.RESOLUTION, require_uniform_resolution=True)
    tiles = [[t["u"], t["v"]] for t in sorted(native_tiles.values(), key=lambda t: (t["u"], t["v"]))]
    selected_tools = [key for key, value in paint_controls.tools().items() if value.get("selected")]
    if len(selected_tools) != 1 or selected_tools[0].startswith("path_"):
        raise PreconditionError("uv_mask_tool_required", "Select one ordinary painting tool before Mask calibration.")
    original_tool = selected_tools[0]
    if paint_controls.read()["size"]["value"] > 1:
        raise PreconditionError("uv_mask_brush_too_large", "The existing native Mask brush must have size at most 1; no brush setting is changed by calibration.")
    from .layer_clipboard_move import _portable
    before_tree = effect_move._tree(stack)
    if len(before_tree) > 256:
        raise PreconditionError("uv_mask_stack_too_large", "Full native restoration comparison is bounded to 256 nodes in this stack.")
    roots = [n.uid() for n in layerstack.get_root_layer_nodes(stack)]
    document_uids = set(recipe_cleanup.document_nodes())
    values = _portable(ctx, [layerstack.get_node_by_uid(uid) for uid in before_tree])
    original_settings = settings()
    project_uuid = str(project.get_uuid())
    _, mesh = mesh_coordinates.document_mesh()
    binding = uv_affine.binding(ctx, viewport, stack, mesh["sha256"])
    uv_affine.invalidate(ctx)
    watch = paint_layer_raster._InputWatch(ui._root())
    try:
        lifetime = uv_affine.InputLifetime(ctx, viewport)
    except Exception:
        watch.close()
        raise
    try:
        job = ctx.jobs.create("uv_mask_affine_calibration", operation="painter_uv_mask_calibrate")
    except Exception:
        watch.close()
        lifetime.close()
        raise
    try:
        private = paint_layer_raster.PrivateStage("painter-mcp-mask-affine-")
    except Exception as exc:
        watch.close()
        lifetime.close()
        job.fail(type(exc).__name__, str(exc))
        return job.accepted()
    job.start()
    timer = QTimer()
    timer.setSingleShot(True)
    state = {"phase": "original_before", "uid": None, "fill_uid": None, "paint_uid": None,
             "name": "MCP Mask UV calibration " + str(uuid.uuid4()), "target": None,
             "input_events": 0, "pressed": False, "index": 0, "samples": [], "capture_count": 0,
             "press_point": None, "press_target": None, "owned_grab_observed": False,
             "release_attempted": False, "mouse_cleanup_unknown": False, "mouse_cleanup": None,
             "original_before": None, "original_info": None, "baseline": None, "baseline_info": None,
             "current": None, "current_info": None, "stroke_watch": None, "undo": None,
             "undo_result": None, "deleted": False, "original_verified": False,
             "mapping": None, "failure": None, "cancelled": False, "closed": False,
             "original_view": None, "first_view": None, "settings": None, "temporary_image": None,
             "view_landmarks": None, "owned_ref": None, "cleanup_error": None,
             "deadline": time.monotonic() + 240}
    captures = []
    cursor = viewport.mapFromGlobal(QCursor.pos())
    excluded = [*points, [cursor.x(), cursor.y()]]

    def details():
        undo = state["undo_result"] or {}
        return {"profile": uv_affine.MASK_PROFILE, "mask_target": uv_affine.mask_key(original),
                "phase": state["phase"], "coordinate_mapping_authorized": False,
                "temporary_layer_uid": state["uid"], "temporary_fill_uid": state["fill_uid"],
                "temporary_paint_uid": state["paint_uid"], "samples": list(state["samples"]),
                "input_events_sent": state["input_events"], "temporary_layer_deleted": state["deleted"],
                "owned_mouse_press_pending": state["pressed"], "mouse_cleanup": state["mouse_cleanup"],
                "mouse_cleanup_unknown": state["mouse_cleanup_unknown"],
                "owned_undo_verified": undo.get("exact_all_tile_hashes_restored", False),
                "original_mask_all_tile_hashes_restored": state["original_verified"],
                "cleanup_error": state["cleanup_error"],
                "retained_stage_directory": str(private.path) if state["failure"] and native_export_unsettled() else None,
                "changes_may_remain": state["uid"] is not None and not state["deleted"]}

    def native_export_unsettled():
        return any(paint_layer_raster.native_return_unconfirmed(child) for child in captures)

    def document_guard():
        if (ctx.document_id != job.document or not project.is_open()
                or str(project.get_uuid()) != project_uuid):
            raise PainterError("uv_mask_document_changed", "The original native project changed; no cleanup/input will target another document.")

    def guard(target=None):
        document_guard()
        lifetime.check_native_stack()
        if watch.user_input or lifetime.reason:
            raise PainterError("uv_mask_input_interrupted", "Native input, view or texture-set context changed.", {"reason": lifetime.reason})
        if (not shiboken6.isValid(viewport) or not viewport.isVisible() or not viewport.isEnabled()
                or uv_affine.binding(ctx, viewport, stack, mesh["sha256"]) != binding
                or viewport.property("hasPendingAnimation") is not False
                or painter_ui.get_current_mode() != painter_ui.UIMode.Edition
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()
                or not uv_coordinates._foreground(ui._root())):
            raise PainterError("uv_mask_view_changed", "The exact Mask view, stack, tiles, geometry or foreground changed.")
        if target is not None and not target.matches():
            raise PainterError("uv_mask_target_changed", "The exact native Mask/effect selection changed.")
        uv_coordinates.require_unoccluded(viewport)

    def schedule(phase, delay=0):
        state["phase"] = phase
        if job.state in {"running", "cancelling"}:
            job.update(data=details())
            timer.start(delay)

    def failed(exc):
        if state["failure"] is None:
            state["failure"] = {"code": getattr(exc, "code", type(exc).__name__), "message": str(exc),
                                "diagnostic": getattr(exc, "data", None)}
        if state["pressed"] or state["mouse_cleanup_unknown"]:
            try:
                release()
            except Exception as cleanup:
                state["cleanup_error"] = {"code": getattr(cleanup, "code", type(cleanup).__name__),
                                          "message": str(cleanup), "diagnostic": getattr(cleanup, "data", None)}
                job.finish("outcome_unknown", {**details(), "failure": state["failure"]},
                           {"code": "uv_mask_mouse_cleanup_unknown", "message": str(cleanup)})
                return
        diagnostic = getattr(exc, "data", None)
        if native_export_unsettled() or isinstance(diagnostic, dict) and diagnostic.get("native_export_return_unconfirmed"):
            job.finish("outcome_unknown", {**details(), "failure": state["failure"]},
                       {"code": state["failure"]["code"], "message": state["failure"]["message"]})
            return
        if state["phase"] in {"cleanup", "original_after", "view_after_one", "view_after_two", "approve"}:
            state["cleanup_error"] = {"code": getattr(exc, "code", type(exc).__name__), "message": str(exc),
                                      "diagnostic": getattr(exc, "data", None)}
            job.fail(state["failure"]["code"], state["failure"]["message"], {**details(), "failure": state["failure"]})
        else:
            schedule("cleanup")

    def read(target, callback):
        state["capture_count"] += 1
        def complete(raw, info):
            try:
                guard(target)
                if state["cancelled"] and state["phase"] not in {"original_before", "original_after"}:
                    schedule("cleanup")
                else:
                    callback(raw, info)
            except Exception as exc:
                failed(exc)
        child = paint_layer_raster.Capture(ctx, job, target, uv_affine.RESOLUTION,
                    private.path/(str(state["capture_count"])+".png"), complete, failed,
                    interrupted=lambda: watch.user_input, allow_cancelling=True)
        captures.append(child)
        child.start()

    def original_before(raw, info):
        state["original_before"], state["original_info"] = raw, info
        if state["cancelled"]:
            schedule("cleanup")
            return
        leave_cursor()
        schedule("view_before_one", 150)

    def baseline(raw, info):
        state.update(baseline=raw, baseline_info=info, current=raw, current_info=info)
        state["temporary_image"] = image(state["target"])
        if uv_navigation._axes(state["original_image"]) != uv_navigation._axes(state["temporary_image"]):
            raise PainterError("uv_mask_view_changed", "Selecting the isolated Mask moved the observed native U0/V0 axes; no probe input was sent.")
        state["stroke_watch"] = history.Watch("uv_mask_affine_calibration", group=True)
        schedule("dot")

    def read_dot(raw, info):
        paint_layer_raster.require_same_maps(state["current"], state["current_info"], raw, info)
        dot = uv_affine.changed_dot(state["current"], raw, info, tiles, raster_scope="composed_layer_mask", before_info=state["current_info"])
        state["current"], state["current_info"] = raw, info
        if any(math.dist(dot["uv"], old["uv"]) < 4/uv_affine.RESOLUTION for old in state["samples"]):
            raise PainterError("uv_mask_probe_overlap", "The native Mask dots do not identify separate UV observations.")
        state["samples"].append({"screen_pixel": list(points[state["index"]]), **dot})
        state["index"] += 1
        if state["index"] < 4:
            schedule("dot")
            return
        state["mapping"] = uv_affine.fit(state["samples"])
        state["view_landmarks"] = verify_landmarks(state["original_image"], state["mapping"])
        if verify_landmarks(state["temporary_image"], state["mapping"]) != state["view_landmarks"]:
            raise PainterError("uv_mask_view_changed", "The original and isolated Mask views do not share the same observed native UV grid positions.")
        owned = paint_layer_history.own(ctx, state["stroke_watch"], state["target"], uv_affine.RESOLUTION,
                                        state["baseline_info"], state["current_info"], None)
        if not owned.get("available"):
            raise PainterError("uv_mask_owned_undo_unavailable", owned.get("reason", "No exclusive Mask probe macro was established."))
        state["owned_ref"] = owned["ref"]
        record = ctx.refs.resolve(owned["ref"], paint_layer_history.KIND)
        state["phase"] = "owned_undo"
        state["undo"] = paint_layer_history.begin(ctx, job, record, "undo", undone, failed,
                                allow_cancelling=True, interrupted=lambda: watch.user_input)

    def undone(result):
        try:
            guard(state["target"])
            if (result.get("exact_all_tile_hashes_restored") is not True
                    or result.get("tile_hashes_individually_matched") is not True
                    or result["raster"]["sha256"] != state["baseline_info"]["sha256"]
                    or paint_layer_history._raster_tiles(result["raster"]) != paint_layer_history._raster_tiles(state["baseline_info"])
                    or paint_layer_raster.map_identity(result["raster"]) != paint_layer_raster.map_identity(state["baseline_info"])):
                raise PainterError("uv_mask_undo_mismatch", "The same native Mask exporter did not restore the complete probe baseline.")
            state["undo_result"] = result
            state["undo"].close()
            schedule("cleanup")
        except Exception as exc:
            failed(exc)

    def original_after(raw, info):
        paint_layer_raster.require_same_maps(state["original_before"], state["original_info"], raw, info)
        if raw != state["original_before"] or info["sha256"] != state["original_info"]["sha256"]:
            raise PainterError("uv_mask_original_changed", "The original native Mask did not retain every decoded tile byte/hash.")
        state["original_verified"] = True
        leave_cursor()
        schedule("view_after_one", 150)

    def leave_cursor():
        # Public non-painting Qt event, with no coordinate or transform write.
        QApplication.sendEvent(viewport, QEvent(QEvent.Type.Leave))

    def image(target=original):
        guard(target)
        result = uv_coordinates.viewport_image(viewport).convertToFormat(QImage.Format.Format_RGBA8888)
        if [result.width(), result.height()] != [viewport.width(), viewport.height()]:
            raise PainterError("uv_mask_canvas_size_changed", "The native DPR-1 canvas capture has different dimensions.")
        return result

    def digest(canvas):
        raw = bytes(canvas.constBits())
        result = hashlib.sha256()
        for y in range(52, canvas.height()-2):
            for x in range(2, canvas.width()-2):
                if not any((x-p[0])**2+(y-p[1])**2 <= 32**2 for p in excluded):
                    i = y*canvas.bytesPerLine()+4*x
                    result.update(raw[i:i+4])
        return result.hexdigest()

    def verify_landmarks(canvas, mapping):
        axes = uv_navigation._axes(canvas)
        origin = uv_affine._apply(mapping["uv_to_screen"], [0, 0])
        matrix = mapping["uv_to_screen"]
        if (abs(matrix[0][1]) > 2 or abs(matrix[1][0]) > 2
                or not axes["u0_columns"] or not axes["v0_rows"]
                or min(abs(x-origin[0]) for x in axes["u0_columns"]) > 2
                or min(abs(y-origin[1]) for y in axes["v0_rows"]) > 2):
            raise PainterError("uv_mask_view_landmarks_unavailable", "The measured Mask origin must match visible native U0/V0 axes; no fixed viewport profile is inferred.")
        # Reuse the V1/grid RGB classification already observed in 12.1.5's
        # native fit profile, at positions derived ONLY from the four raster
        # dots. This is an extra rejection guard, not a camera/zoom formula.
        # Missing landmarks never authorize transfer to the original Mask.
        matches = []
        for u in (.25, .5, .75):
            p = uv_affine._apply(mapping["uv_to_screen"], [u, 1])
            x, y = round(p[0]), round(p[1])
            if not (4 <= x < canvas.width()-4 and 56 <= y < canvas.height()-5):
                continue
            for offset in range(-2, 3):
                color = canvas.pixelColor(x, y+offset)
                rgb = color.getRgb()[:3]
                outside = canvas.pixelColor(x, y+offset-1).getRgb()[:3]
                if (max(rgb)-min(rgb) <= 3 and all(60 <= value <= 68 for value in rgb)
                        and max(outside) <= 55):
                    matches.append([x, y+offset])
                    break
        if len(matches) < 2:
            raise PainterError("uv_mask_view_landmarks_unavailable", "Two visible native V1 grid landmarks are required to verify restoration of the measured Mask view.")
        return {**axes, "v1_grid_pixels": matches}

    def create_temporary():
        guard(original)
        with layerstack.ScopedModification("Painter MCP: isolated Mask UV fixture"):
            node = layerstack.insert_paint(layerstack.InsertPosition.from_textureset_stack(stack))
            state["uid"] = node.uid()
            node.set_name(state["name"])
            node.add_mask(layerstack.MaskBackground.Black)
            fill = layerstack.insert_fill(layerstack.InsertPosition.inside_node(node, layerstack.NodeStack.Mask))
            state["fill_uid"] = fill.uid()
            fill.set_name(state["name"]+" Fill")
            paint = layerstack.insert_paint(layerstack.InsertPosition.above_node(fill))
            state["paint_uid"] = paint.uid()
            paint.set_name(state["name"]+" Paint")
        ctx.bump()
        target = paint_targets._make(paint, "mask")
        state["target"] = target
        target.select()
        paint_controls.select("paint")
        if paint_controls.read()["size"]["value"] > 1:
            raise PainterError("uv_mask_brush_too_large", "The actual Paint tool's Mask brush exceeds size 1; its setting was not changed.")
        gray = paint_controls.mask_value()["value"]
        value = .25 if abs(gray-.25) >= .25 else .75
        with layerstack.ScopedModification("Painter MCP: explicit native Mask baseline"):
            fill.set_source(None, colormanagement.Color(value, value, value, colormanagement.GenericColorSpace.Raw))
        source = fill.get_source(None)
        color = source.get_color()
        if color.value_raw != (value, value, value) or color.color_space != colormanagement.GenericColorSpace.Raw:
            raise PainterError("uv_mask_fill_unconfirmed", "The isolated Fill Mask baseline did not read back its exact native Raw value.")
        state["settings"] = settings()
        viewport.setFocus(Qt.FocusReason.OtherFocusReason)

    def remove_temporary():
        # End our stream before changing selection or deleting its UID. This
        # cleanup deliberately does not depend on foreground/occlusion guards.
        release()
        document_guard()
        if project.is_busy() or QApplication.activeModalWidget() or QApplication.activePopupWidget() or native_export_unsettled():
            raise PainterError("uv_mask_cleanup_context_unknown", "Native export/modal context has not settled; the temporary fixture is preserved without another SDK write.")
        if watch.user_input or lifetime.reason == "native_user_input":
            raise PainterError("uv_mask_temporary_user_intervention", "Native user input occurred; the temporary UID was preserved for inspection.")
        if state["stroke_watch"] is not None:
            state["stroke_watch"].close()
        if state["uid"] is not None and not state["deleted"]:
            node = layerstack.get_node_by_uid(state["uid"])
            expected = {state[key] for key in ("fill_uid", "paint_uid") if state[key] is not None}
            actual = {n.uid() for n in node.mask_effects()} if node.has_mask() else set()
            if (not isinstance(node, layerstack.PaintLayerNode) or node.get_parent() is not None
                    or node.get_stack().stack_id != stack.stack_id or node.get_name() != state["name"]
                    or node.uid() in before_tree or actual != expected or node.content_effects() or node.instances()
                    or recipe_cleanup._protected_dependencies(document_uids, {node.uid(), *expected})):
                raise PainterError("uv_mask_temporary_changed", "Temporary identity/children or incoming dependencies changed; it was not deleted.")
            changes = layers._Changes()
            layers._release_removed_selection(changes, stack, {node.uid(), *expected})
            with layerstack.ScopedModification("Painter MCP: remove isolated Mask UV fixture"):
                layerstack.delete_node(node)
            for uid in (state["uid"], *expected):
                try:
                    layerstack.get_node_by_uid(uid)
                except ValueError:
                    continue
                raise PainterError("uv_mask_delete_unconfirmed", "An owned temporary native UID survived deletion.")
            state["deleted"] = True
            if state["owned_ref"] is not None:
                ctx.refs.remove(state["owned_ref"])
            ctx.bump()
        if not watch.user_input and lifetime.reason is None:
            original.select()
            paint_controls.select(original_tool)

    def step():
        if job.state not in {"running", "cancelling"}:
            return
        try:
            if time.monotonic() >= state["deadline"]:
                raise PainterError("uv_mask_calibration_timeout", "The bounded Mask calibration did not finish; no action is repeated.")
            if project.is_busy():
                timer.start(100)
                return
            phase = state["phase"]
            if state["cancelled"] and phase not in {"cleanup", "original_after", "view_after_one", "view_after_two", "approve"}:
                schedule("cleanup")
                return
            if phase == "original_before":
                guard(original)
                read(original, original_before)
            elif phase in {"view_before_one", "view_before_two"}:
                canvas = image()
                current = digest(canvas)
                if phase == "view_before_one":
                    state["first_view"] = current
                    schedule("view_before_two", 150)
                elif current != state["first_view"]:
                    raise PainterError("uv_mask_view_unsettled", "The original native Mask canvas did not remain identical across two observations.")
                else:
                    state["original_view"], state["original_image"] = current, canvas
                    axes = uv_navigation._axes(canvas)
                    if not axes["u0_columns"] or not axes["v0_rows"]:
                        raise PainterError("uv_mask_view_landmarks_unavailable", "The original Mask must show both native U0/V0 axes before creating the isolated fixture.")
                    create_temporary()
                    schedule("baseline", 150)
            elif phase == "baseline":
                guard(state["target"])
                read(state["target"], baseline)
            elif phase == "dot":
                guard(state["target"])
                if settings() != state["settings"] or not paint_controls.action("paint").isChecked():
                    raise PainterError("uv_mask_settings_changed", "The actual Mask brush/resource/material controls changed before a probe.")
                local = QPointF(*points[state["index"]])
                grab_before = QWidget.mouseGrabber()
                event = QMouseEvent(QEvent.Type.MouseButtonPress, local, viewport.mapToGlobal(local), Qt.MouseButton.LeftButton,
                                    Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
                event.setTimestamp(int(time.monotonic()*1000))
                state.update(pressed=True, press_point=list(points[state["index"]]),
                             press_target=uv_affine.mask_key(state["target"]), owned_grab_observed=False,
                             release_attempted=False, mouse_cleanup_unknown=False, mouse_cleanup=None)
                try:
                    QApplication.sendEvent(viewport, event)
                    state["input_events"] += 1
                finally:
                    # Never infer a grab merely from a sent press. Only an
                    # observed new grab of this exact widget can be released.
                    state["owned_grab_observed"] = (shiboken6.isValid(viewport)
                        and grab_before is None
                        and not watch.user_input and lifetime.reason != "native_user_input"
                        and QWidget.mouseGrabber() is viewport)
                release()
                schedule("read_dot", 200)
            elif phase == "read_dot":
                guard(state["target"])
                read(state["target"], read_dot)
            elif phase == "cleanup":
                if state["undo"] is not None:
                    state["undo"].close()
                remove_temporary()
                if state["uid"] is None:
                    # No temporary mutation or probe was attempted. Preserve
                    # the original failure/cancellation without inventing a
                    # raster/view restoration claim for an absent baseline.
                    finish_problem()
                    return
                if state["original_info"] is None:
                    raise PainterError("uv_mask_original_baseline_unavailable", "No complete original Mask baseline was read; no mapping can be approved.")
                guard(original)
                schedule("original_after")
            elif phase == "original_after":
                guard(original)
                read(original, original_after)
            elif phase in {"view_after_one", "view_after_two"}:
                canvas = image()
                current = digest(canvas)
                if phase == "view_after_one":
                    state["first_view"] = current
                    schedule("view_after_two", 150)
                elif current != state["first_view"] or current != state["original_view"]:
                    raise PainterError("uv_mask_view_restore_mismatch", "The original Mask view pixels were not restored exactly outside the bounded cursor regions.")
                else:
                    if state["view_landmarks"] is not None:
                        if verify_landmarks(canvas, state["mapping"]) != state["view_landmarks"]:
                            raise PainterError("uv_mask_view_restore_mismatch", "The restored Mask's native UV grid no longer agrees with the isolated probe view.")
                    schedule("approve")
            elif phase == "approve":
                guard(original)
                if ([n.uid() for n in layerstack.get_root_layer_nodes(stack)] != roots
                        or effect_move._tree(stack) != before_tree
                        or _portable(ctx, [layerstack.get_node_by_uid(uid) for uid in before_tree]) != values
                        or settings() != original_settings):
                    raise PainterError("uv_mask_original_restore_mismatch", "Original native tree, source values, settings or brush/material state changed.")
                if state["failure"] or state["cancelled"]:
                    finish_problem()
                    return
                _, current_mesh = mesh_coordinates.document_mesh()
                if current_mesh["sha256"] != mesh["sha256"] or state["undo_result"] is None or not state["deleted"]:
                    raise PainterError("uv_mask_restoration_incomplete", "The same mesh, verified native undo and completed temporary deletion are required.")
                restoration = {"owned_undo_verified": True, "exact_before_hash_restored": True,
                               "temporary_layer_deleted": True, "original_mask_all_tile_hashes_restored": state["original_verified"],
                               "selection_restored": original.matches(), "original_tree_sources_settings_restored": True,
                               "mask_view_pixels_restored": True, "before_sha256": state["baseline_info"]["sha256"],
                               "native_view_landmarks": state["view_landmarks"],
                               "tiles": state["baseline_info"]["tiles"], "original_mask_sha256": state["original_info"]["sha256"],
                               "native_mask_undo": {key: value for key, value in state["undo_result"].items() if key != "target"},
                               "probe_history_reference_retained": False}
                close()
                restoration["cleanup_complete"] = True
                mapping = uv_affine.approve_mask(ctx, viewport, stack, mesh["sha256"], state["mapping"], restoration, original)
                job.succeed({**details(), "mapping": mapping, "restoration": restoration, "coordinate_mapping_authorized": True})
        except Exception as exc:
            failed(exc)

    def cancel():
        state["cancelled"] = True
        try:
            release()
        except Exception as exc:
            failed(exc)
            return True
        for child in captures:
            if not child.closed and not child.file_chosen:
                try:
                    child.close()
                except Exception as exc:
                    failed(exc)
                    return True
        if any(child.closed and paint_layer_raster.native_return_unconfirmed(child) for child in captures):
            failed(PainterError("uv_mask_export_cancel_unconfirmed", "Cancellation closed the owned export observer/dialog, but native slot return is unconfirmed; no further SDK write was attempted."))
            return True
        if state["phase"] not in {"owned_undo", "cleanup", "original_after", "view_after_one", "view_after_two", "approve"} and all(child.closed for child in captures):
            schedule("cleanup")
        return True

    def finish_problem():
        problem = state["failure"]
        job.finish("failed" if problem else "cancelled", {**details(), "failure": problem},
                   None if problem is None else {"code": problem["code"], "message": problem["message"]})

    def close():
        if state["closed"]:
            return
        state["closed"] = True
        callbacks = [timer.stop, release, *(child.close for child in captures)]
        if state["undo"] is not None:
            callbacks.append(state["undo"].close)
        if state["stroke_watch"] is not None:
            callbacks.append(state["stroke_watch"].close)
        callbacks.extend((watch.close, lifetime.close, timer.deleteLater, lambda: private.close(captures)))
        failures = []
        for callback in callbacks:
            try:
                callback()
            except Exception as exc:
                failures.append(str(exc))
        if failures:
            if state["mouse_cleanup_unknown"]:
                raise PainterError("uv_mask_mouse_cleanup_unknown", "Own mouse cleanup is unconfirmed; temporary layer UID " + str(state["uid"]) + " was preserved.",
                                   {"mouse_cleanup": state["mouse_cleanup"], "errors": failures})
            raise PainterError("uv_mask_cleanup_failed", "Owned Mask calibration cleanup did not fully complete.", {"errors": failures})

    def release():
        if state["mouse_cleanup_unknown"]:
            raise PainterError("uv_mask_mouse_cleanup_unknown", "Own mouse cleanup is unconfirmed; temporary layer UID " + str(state["uid"]) + " was preserved.", state["mouse_cleanup"])
        if not state["pressed"]:
            return
        result = {"last_press_point": state["press_point"], "owned_target": state["press_target"],
                  "release_sent": False, "owned_grab_observed": state["owned_grab_observed"],
                  "owned_grab_released": False, "release_error": None, "grab_cleanup_error": None,
                  "grab_cleanup_skipped_reason": None}
        state["mouse_cleanup"] = result
        try:
            # These are identity/readability checks for cleanup, NOT checks
            # for starting painting. Losing foreground, occlusion, user input
            # or an expired mapping must not strand our already sent press.
            if (ctx.document_id != job.document or not project.is_open()
                    or str(project.get_uuid()) != project_uuid
                    or not shiboken6.isValid(viewport) or not shiboken6.isValid(watch.root)
                    or not paint_layer_raster._parented_to(viewport, watch.root)):
                raise PainterError("uv_mask_release_context_changed", "The original document or owned native viewport is no longer readable.")
            target = state["target"]
            if (target is None or state["press_target"] != uv_affine.mask_key(target)
                    or target.uid != state["paint_uid"] or target.owner_uid != state["uid"]
                    or not target.matches()):
                raise PainterError("uv_mask_release_target_changed", "The exact owned Mask/effect is no longer selected; no release was sent to another target.")
            if state["release_attempted"]:
                raise PainterError("uv_mask_release_already_attempted", "A release with an unconfirmed outcome must not be repeated.")
            local = QPointF(*state["press_point"])
            event = QMouseEvent(QEvent.Type.MouseButtonRelease, local, viewport.mapToGlobal(local),
                                Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
            event.setTimestamp(int(time.monotonic()*1000))
            state["release_attempted"] = True
            QApplication.sendEvent(viewport, event)
            state["input_events"] += 1
            state["pressed"] = False
            result["release_sent"] = True
        except Exception as exc:
            result["release_error"] = {"code": getattr(exc, "code", type(exc).__name__), "message": str(exc)}
        try:
            # Releasing a QWidget grab is not a drawing event. It is allowed
            # only for a grab observed after our press, still on this exact
            # widget, with no intervening native user input. Never release a
            # foreign/new grab, activate a window or send an OS mouse event.
            if (state["owned_grab_observed"] and not watch.user_input
                    and lifetime.reason != "native_user_input" and shiboken6.isValid(viewport)
                    and QWidget.mouseGrabber() is viewport):
                viewport.releaseMouse()
                result["owned_grab_released"] = QWidget.mouseGrabber() is not viewport
                if not result["owned_grab_released"]:
                    raise PainterError("uv_mask_owned_grab_release_unconfirmed", "The same observed owned mouse grab remains active.")
            elif state["owned_grab_observed"] and shiboken6.isValid(viewport):
                result["owned_grab_released"] = QWidget.mouseGrabber() is not viewport
                if not result["owned_grab_released"]:
                    result["grab_cleanup_skipped_reason"] = "native_user_input_changed_grab_ownership"
            else:
                result["grab_cleanup_skipped_reason"] = "no_exclusive_owned_grab_or_original_viewport_destroyed"
        except Exception as exc:
            result["grab_cleanup_error"] = {"code": getattr(exc, "code", type(exc).__name__), "message": str(exc)}
        if result["release_error"] is not None or result["grab_cleanup_error"] is not None:
            state["mouse_cleanup_unknown"] = True
            raise PainterError("uv_mask_mouse_cleanup_unknown", "Own mouse cleanup is unconfirmed; temporary layer UID " + str(state["uid"]) + " was preserved without further painting/SDK deletion.", result)

    timer.timeout.connect(step)
    job.set_cancel(cancel)
    job.add_cleanup(close)
    timer.start(0)
    return job.accepted({"profile": uv_affine.MASK_PROFILE, "screen_points": points,
                         "mask_target": uv_affine.mask_key(original), "coordinate_mapping_authorized": False})


def settings():
    return {"brush": paint_resources.state(), "material": paint_resources.material_observation()}
