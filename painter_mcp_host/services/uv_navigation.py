"""Scoped documented 2D Alt+mouse navigation, with native pixel readback."""
import hashlib
import math
from pathlib import Path
import tempfile
import time

import shiboken6
from PySide6.QtCore import QEvent, QPointF, QTimer, Qt
from PySide6.QtGui import QImage, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication
from substance_painter import layerstack, project, textureset, ui as painter_ui

from ..errors import PainterError, PreconditionError
from . import history, paint_controls, paint_raster, paint_resources, uv_affine, uv_coordinates, ui


def _axes(image):
    width, height = image.width(), image.height()
    columns, rows = [0]*width, [0]*height
    raw = bytes(image.constBits())
    for y in range(52, height-2):
        for x in range(2, width-2):
            i = y*image.bytesPerLine()+x*4
            r, g, b = raw[i:i+3]
            if g > 70 and g > 2*r and g > 2*b:
                columns[x] += 1
            if r > 200 and g < 35 and b < 35:
                rows[y] += 1
    result = {"u0_columns": [x for x, count in enumerate(columns) if count >= (height-54)*.25],
              "v0_rows": [y for y, count in enumerate(rows) if count >= (width-4)*.25]}
    if any(len(values) > 4 for values in result.values()):
        raise PreconditionError("uv_navigation_axes_ambiguous", "Native axis-colored pixels do not identify narrow screen lines.")
    return result


def navigate(ctx, args, viewport):
    uv_affine.require_platform()
    if not uv_coordinates._foreground(ui._root()):
        raise PreconditionError("uv_viewport_not_foreground", "Painter must already be the actual foreground window; navigation never requests activation.")
    if (painter_ui.get_current_mode() != painter_ui.UIMode.Edition
            or QApplication.activeModalWidget() or QApplication.activePopupWidget()
            or viewport.property("hasPendingAnimation") is not False):
        raise PreconditionError("uv_navigation_context_required", "2D navigation requires a settled Edition viewport without a modal/popup.")
    points = args["points"]
    width, height, dpr = viewport.width(), viewport.height(), viewport.devicePixelRatioF()
    if (not 2 <= len(points) <= 16 or any(len(p) != 2 or any(isinstance(v, bool) or not isinstance(v, (int, float))
            or not math.isfinite(v) for v in p) or not 2 <= p[0] < width-2 or not 51 <= p[1] < height-2 for p in points)):
        raise ValueError("Navigation requires 2..16 finite observed logical-pixel points inside the current 2D canvas.")
    if dpr != 1:
        raise PreconditionError("uv_navigation_dpr_unprobed", "Navigation pixel-change observation currently requires DPR 1; affine calibration itself has no fixed viewport dimensions.")
    if paint_controls.read()["size"]["value"] > 1:
        raise PreconditionError("uv_navigation_cursor_unbounded", "Use the existing size-at-most-1 calibration brush so excluded cursor regions remain bounded; navigation does not change it.")
    stack = textureset.get_active_stack()
    if not stack.material().has_uv_tiles():
        raise PreconditionError("uv_navigation_udim_required", "This guarded navigation route currently requires a UV-tile Content stack.")
    selected = layerstack.get_selected_nodes(stack)
    if len(selected) != 1 or not isinstance(selected[0], layerstack.PaintLayerNode) or layerstack.get_selection_type(selected[0]) != layerstack.SelectionType.Content:
        raise PreconditionError("uv_navigation_selection_required", "Select one Paint layer Content; its selection is preserved throughout navigation.")
    uid = selected[0].uid()
    before_settings = {"brush": paint_resources.state(), "material": paint_resources.material_observation()}
    image = uv_coordinates.viewport_image(viewport).convertToFormat(QImage.Format.Format_RGBA8888)
    if [image.width(), image.height()] != [width, height]:
        raise PreconditionError("uv_navigation_capture_mismatch", "Observed native pixels do not match the logical DPR-1 canvas.")
    watch = history.Watch("uv_navigation", group=False)
    try:
        job = ctx.jobs.create("uv_navigation")
    except Exception:
        watch.close()
        raise
    job.start()
    private = tempfile.TemporaryDirectory(prefix="painter-mcp-uv-navigation-")
    timer = QTimer()
    timer.setSingleShot(True)
    button = Qt.MouseButton.MiddleButton if args["operation"] == "pan" else Qt.MouseButton.RightButton
    state = {"phase": "prepare", "alt": False, "pressed": False, "index": 0, "sent": 0, "before": None,
             "settle_deadline": None, "before_axes": None}
    size = [width, height, dpr]

    def guard():
        if ctx.document_id != job.document or not project.is_open() or watch.user_input:
            raise PainterError("uv_navigation_interrupted", "Document/user input changed during the scoped navigation.")
        if (not shiboken6.isValid(viewport) or not viewport.isVisible() or not viewport.isEnabled()
                or [viewport.width(), viewport.height(), viewport.devicePixelRatioF()] != size
                or textureset.get_active_stack().stack_id != stack.stack_id
                or [n.uid() for n in layerstack.get_selected_nodes(stack)] != [uid]
                or layerstack.get_selection_type(layerstack.get_node_by_uid(uid)) != layerstack.SelectionType.Content
                or painter_ui.get_current_mode() != painter_ui.UIMode.Edition
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()
                or not uv_coordinates._foreground(ui._root())):
            raise PainterError("uv_navigation_context_changed", "Native viewport/selection/foreground context changed; no further navigation input is allowed.")

    def key(pressed):
        event = QKeyEvent(QEvent.Type.KeyPress if pressed else QEvent.Type.KeyRelease, Qt.Key.Key_Alt,
                          Qt.KeyboardModifier.AltModifier if pressed else Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(viewport, event)
        state["sent"] += 1
        state["alt"] = pressed

    def mouse(kind, point):
        local = QPointF(*point)
        event = QMouseEvent(kind, local, viewport.mapToGlobal(local),
                           Qt.MouseButton.NoButton if kind == QEvent.Type.MouseMove else button,
                           Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else button,
                           Qt.KeyboardModifier.AltModifier)
        event.setTimestamp(int(time.monotonic()*1000))
        QApplication.sendEvent(viewport, event)
        state["sent"] += 1

    def release():
        if shiboken6.isValid(viewport):
            if state["pressed"]:
                state["pressed"] = False
                mouse(QEvent.Type.MouseButtonRelease, points[min(state["index"], len(points)-1)])
            if state["alt"]:
                key(False)

    def raster(name):
        return paint_raster.capture(uid, "baseColor", 512, Path(private.name)/(name+".png"), stack=stack)[1]

    def finish():
        guard()
        if viewport.property("hasPendingAnimation") is not False:
            raise PainterError("uv_navigation_animation_unsettled", "The native view did not settle after navigation; no mapping is approved.")
        after_raster = raster("after")
        guard()
        if after_raster["sha256"] != state["before"]["sha256"]:
            raise PainterError("uv_navigation_changed_texture_pixels", "Navigation changed native texture pixels; no navigation completion or mapping is approved.", {"before": state["before"], "after": after_raster})
        if before_settings != {"brush": paint_resources.state(), "material": paint_resources.material_observation()}:
            raise PainterError("uv_navigation_changed_settings", "Observed paint/material settings changed during navigation.")
        after = uv_coordinates.viewport_image(viewport).convertToFormat(QImage.Format.Format_RGBA8888)
        if [after.width(), after.height()] != [width, height]:
            raise PainterError("uv_navigation_capture_mismatch", "The observed canvas dimensions changed.")
        after_axes = _axes(after)
        if state["before_axes"] == after_axes:
            raise PainterError("uv_navigation_axes_unchanged", "Native U0/V0 line positions/visibility did not change; presentation RGB differences alone do not establish navigation.", {"before_axes": state["before_axes"], "after_axes": after_axes})
        changed = 0
        before_bytes, after_bytes = bytes(image.constBits()), bytes(after.constBits())
        for y in range(52, height-2):
            for x in range(2, width-2):
                if any((x-p[0])**2+(y-p[1])**2 <= 32**2 for p in points):
                    continue
                i = y * image.bytesPerLine() + x * 4
                changed += before_bytes[i:i+4] != after_bytes[i:i+4]
        if changed < max(64, (width-4)*(height-54)//1000):
            raise PainterError("uv_navigation_view_change_unconfirmed", "No sufficiently broad native canvas change was observed outside the toolbar and cursor regions.", {"changed_canvas_pixels": changed, "input_events_sent": state["sent"]})
        ctx.registry.evidence.add("painter_uv_navigate")
        job.succeed({"operation": args["operation"], "points": points, "input_events_sent": state["sent"],
                     "native_canvas_pixels_changed": changed, "before_canvas_sha256": hashlib.sha256(before_bytes).hexdigest(),
                     "before_axes": state["before_axes"], "after_axes": after_axes,
                     "after_canvas_sha256": hashlib.sha256(after_bytes).hexdigest(), "before": state["before"], "after": after_raster,
                     "all_texture_pixels_unchanged": True, "observed_paint_settings_unchanged": True,
                     "frame_action_sent": False, "coordinate_mapping_authorized": False,
                     "result_state": "documented_navigation_input_and_native_canvas_change_observed",
                     "requires_fresh_affine_calibration": True, "view_changes_may_remain": True})

    def tick():
        nonlocal image
        if job.state != "running":
            return
        try:
            guard()
            if state["phase"] == "prepare":
                state["before"] = raster("before")
                guard()
                image = uv_coordinates.viewport_image(viewport).convertToFormat(QImage.Format.Format_RGBA8888)
                state["phase"] = "settle_before"
                state["settle_deadline"] = time.monotonic()+3
                timer.start(150)
            elif state["phase"] == "settle_before":
                current = uv_coordinates.viewport_image(viewport).convertToFormat(QImage.Format.Format_RGBA8888)
                if bytes(current.constBits()) != bytes(image.constBits()):
                    if time.monotonic() >= state["settle_deadline"]:
                        raise PainterError("uv_navigation_before_unsettled", "Native presentation did not settle after the read-only texture export; no navigation input was sent.")
                    image = current
                    timer.start(150)
                    return
                state["before_axes"] = _axes(image)
                if not any(state["before_axes"].values()):
                    raise PreconditionError("uv_navigation_axes_required", "At least one observed native U0/V0 axis must be visible to distinguish navigation from presentation RGB changes.")
                uv_affine.invalidate(ctx)
                uv_coordinates.invalidate_calibration(ctx)
                viewport.setFocus(Qt.FocusReason.OtherFocusReason)
                key(True)
                state["phase"] = "press"
                timer.start(75)
            elif state["phase"] == "press":
                state["pressed"] = True
                mouse(QEvent.Type.MouseButtonPress, points[0])
                state["phase"] = "move"
                timer.start(20)
            elif state["phase"] == "move":
                state["index"] += 1
                if state["index"] < len(points):
                    mouse(QEvent.Type.MouseMove, points[state["index"]])
                    timer.start(20)
                else:
                    release()
                    state["phase"] = "observe"
                    timer.start(300)
            else:
                project.execute_when_not_busy(completed)
            if job.state == "running":
                job.update(data={"phase": state["phase"], "input_events_sent": state["sent"],
                                 "before_axes": state["before_axes"], "coordinate_mapping_authorized": False})
        except Exception as exc:
            release()
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), {"input_events_sent": state["sent"],
                     "coordinate_mapping_authorized": False, "view_changes_may_remain": state["sent"] > 0,
                     "diagnostic": getattr(exc, "data", None)})

    def completed():
        if job.state != "running":
            return
        try:
            finish()
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), {"input_events_sent": state["sent"],
                     "coordinate_mapping_authorized": False, "view_changes_may_remain": state["sent"] > 0,
                     "diagnostic": getattr(exc, "data", None)})

    def cleanup():
        timer.stop()
        release()
        watch.close()
        timer.deleteLater()
        private.cleanup()

    job.add_cleanup(cleanup)
    job.set_cancel(lambda: job.finish("cancelled", {"input_events_sent": state["sent"], "view_changes_may_remain": state["sent"] > 0}))
    timer.timeout.connect(tick)
    timer.start(0)
    return job.accepted({"operation": args["operation"], "points": points, "frame_action_sent": False,
                         "coordinate_mapping_authorized": False})
