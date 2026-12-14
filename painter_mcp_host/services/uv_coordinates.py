"""Native fit action and an observed, pixel-guarded 2D UV frame profile.

Arbitrary pan/zoom has no established public transform reader. The opt-in fit
profile uses measured native grid/axis landmarks, never widget geometry alone.
"""
import math
import re
import base64
import itertools
import os
import time
import uuid
import weakref

import shiboken6
from PySide6.QtCore import QMetaMethod, QBuffer, QByteArray, QIODevice, QPoint, QTimer, Qt
from PySide6.QtWidgets import QAbstractItemView, QScrollArea, QWidget
from substance_painter import application, display, js

from ..errors import PainterError, PreconditionError
from ..host_versions import require_supported


_VIEW_CLASS = "Alg::PaintViewer"
_MAX_OBJECTS = 128
_COORDINATE_NAME = re.compile(r"camera|transform|matrix|zoom|pan|\buv|screen|position|offset|scale", re.I)
_FIT_ID = "painter_12_1_5_F_505x914_dpr1"
_FIT_SIZE = [505, 914]
# Native screen observation after TextureViewer's F: U=0 axis x=11, material
# starts x=12, V=0 axis y=697, V=1 grid y=216. The 481-pixel unit square was
# checked against a native 512px tile: requested UV [.35,.60], output mark at
# pixel [179,204]. No general fit/zoom formula is assumed for other sizes/DPI.
_FIT_ORIGIN = [12, 697]
_FIT_SCALE = 481
_CALIBRATIONS = weakref.WeakKeyDictionary()


class _FrameAttempt:
    """An internal action observation, never accepted from client arguments."""
    def __init__(self, ctx, viewport, action):
        self.context = ctx
        self.session = ctx.session_id
        self.document = ctx.document_id
        self.viewport = viewport
        self.action = action
        self.token = str(uuid.uuid4())
        self.size = [viewport.width(), viewport.height()]
        self.dpr = viewport.devicePixelRatioF()
        self.trigger_count = 0
        self.first_samples = None
        self.first_time = None
        self.settled = False
        self.closed = False
        action.triggered.connect(self._triggered)

    def _triggered(self, _checked=False):
        self.trigger_count += 1

    def close(self):
        if not self.closed:
            self.closed = True
            if shiboken6.isValid(self.action):
                self.action.triggered.disconnect(self._triggered)

    def require_current(self, ctx, viewport):
        if (self.closed or self.context is not ctx or self.session != ctx.session_id
                or self.document != ctx.document_id or self.viewport is not viewport
                or not shiboken6.isValid(self.action) or frame_action(viewport) is not self.action
                or self.trigger_count != 1 or self.size != [viewport.width(), viewport.height()]
                or self.dpr != viewport.devicePixelRatioF()):
            raise PreconditionError("uv_frame_action_unconfirmed", "A fresh, exclusive native F action observation for this document and viewport is required.")


def begin_frame(ctx, viewport):
    from . import ui
    root = ui._root()
    if os.name == "nt" and not _foreground(root):
        raise PreconditionError("uv_viewport_not_foreground", "Activate Painter's window before framing. No frame or paint input was sent; no Windows activation workaround was attempted.")
    attempt = _FrameAttempt(ctx, viewport, frame_action(viewport))
    try:
        attempt.action.trigger()
        attempt.require_current(ctx, viewport)
    except Exception:
        attempt.close()
        raise
    return attempt


def _window_api():
    import ctypes
    from ctypes import wintypes
    native = ctypes.WinDLL("user32", use_last_error=True)
    native.GetForegroundWindow.restype = wintypes.HWND
    native.WindowFromPoint.argtypes = [wintypes.POINT]
    native.WindowFromPoint.restype = wintypes.HWND
    native.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    native.GetAncestor.restype = wintypes.HWND
    return native


def _foreground(root):
    return os.name == "nt" and _window_api().GetForegroundWindow() == int(root.winId())


def legacy_display():
    # Fixed read-only expression. No user code, getter names, or settings keys
    # are accepted. In particular, the presence of set never causes a write.
    return js.evaluate(r'''(function () {
        var d = alg.display, result = {members: Object.keys(d).slice(0, 128), types: {}};
        ["state", "get", "set", "getState", "setState", "getEnvironmentResource", "setEnvironmentResource",
         "getColorLutResource", "setColorLutResource"].forEach(function (name) {
            result.types[name] = typeof d[name];
        });
        function summary(value, depth) {
            if (value === null || typeof value === "string" || typeof value === "number" || typeof value === "boolean") return value;
            if (typeof value === "undefined") return {type: "undefined"};
            if (depth === 0 || typeof value === "function") return {type: typeof value};
            var r = {};
            Object.keys(value).slice(0, 128).forEach(function (key) { r[key] = summary(value[key], depth - 1); });
            return r;
        }
        if (typeof d.state !== "undefined") {
            try { result.state = summary(typeof d.state === "function" ? d.state() : d.state, 3); }
            catch (e) { result.state_error = String(e); }
        }
        if (typeof d.get === "function") {
            try { result.get_without_key = summary(d.get(), 3); }
            catch (e) { result.get_error = String(e); }
        }
        return result;
    })()''')


def require_unoccluded(viewport):
    """Read-only native rectangle/z-order guard; never changes a window."""
    from substance_mcp_common import windows_capture
    from substance_mcp_common.errors import PreconditionError as CapturePreconditionError
    from . import ui
    if os.name != "nt":
        raise PreconditionError("uv_capture_platform_unprobed", "Native UV visibility guards require Windows.")
    root = ui._root()
    try:
        user, _ = windows_capture._api()
        rectangle = windows_capture._rectangle(user, root, viewport)
        windows_capture._visible(user, root, viewport, rectangle)
    except CapturePreconditionError as exc:
        raise PreconditionError(exc.code, str(exc), exc.data) from exc
    return rectangle


def viewport_image(viewport):
    """Read the native window's pixels, including the Vulkan presentation."""
    from . import ui
    root = ui._root()
    from PySide6.QtWidgets import QApplication
    if (not root.isActiveWindow() or QApplication.activeModalWidget() or QApplication.activePopupWidget()
            or not viewport.isVisible() or not viewport.isEnabled()):
        raise PreconditionError("uv_viewport_not_foreground", "Native viewport pixel observation requires Painter to be the foreground window.")
    rectangle = require_unoccluded(viewport)
    origin = viewport.mapToGlobal(QPoint(0, 0))
    pixmap = root.screen().grabWindow(0, origin.x(), origin.y(), viewport.width(), viewport.height())
    if pixmap.isNull():
        raise PreconditionError("uv_screen_capture_unavailable", "Qt could not capture the native Painter window.")
    if require_unoccluded(viewport) != rectangle:
        raise PreconditionError("uv_capture_geometry_changed", "The native viewport rectangle changed during capture; no UV pixels were accepted.")
    return pixmap.toImage()


def _image_data(viewport):
    image = viewport_image(viewport)
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise PreconditionError("uv_screen_capture_unavailable", "Qt could not encode the viewport capture.")
    return {"width": image.width(), "height": image.height(),
            "png_base64": base64.b64encode(bytes(data)).decode("ascii")}


def frame_action(viewport):
    actions = [action for action in viewport.actions()
               if action.objectName() == "SHOW_ENTIRE_MESH" and action.shortcut().toString() == "F"]
    require_supported(application.version(), "painter_uv_frame", current_os=os.name)
    if (viewport.objectName() != "TextureViewer"
            or viewport.metaObject().className() != _VIEW_CLASS or len(actions) != 1
            or not actions[0].isEnabled()):
        raise PreconditionError("uv_frame_action_unavailable", "Expected Painter 12.1.5 TextureViewer's enabled SHOW_ENTIRE_MESH/F action.")
    return actions[0]


def require_fit_profile(viewport):
    frame_action(viewport)
    observed = {"viewport_size": [viewport.width(), viewport.height()],
                "device_pixel_ratio": viewport.devicePixelRatioF()}
    if os.name != "nt" or observed["viewport_size"] != _FIT_SIZE or observed["device_pixel_ratio"] != 1:
        raise PreconditionError("uv_frame_profile_unprobed",
                                "The native fit mapping is observed only at 505x914 logical pixels and device pixel ratio 1.", observed)


def fit_mapping(ctx, viewport, attempt, *, _settling=False):
    """Verify visible native landmarks before returning the measured profile."""
    if not isinstance(attempt, _FrameAttempt):
        raise PreconditionError("uv_frame_action_required", "Invoke the native frame action within this job before observing a UV frame.")
    attempt.require_current(ctx, viewport)
    require_fit_profile(viewport)
    if not _settling and not attempt.settled:
        raise PreconditionError("uv_frame_not_settled", "Two stable native frame observations are required after F.")
    if viewport.property("hasPendingAnimation") is not False:
        raise PreconditionError("uv_frame_not_settled", "Wait for the native fit animation to finish before mapping.")
    image = viewport_image(viewport)
    if [image.width(), image.height()] != _FIT_SIZE:
        raise PreconditionError("uv_frame_capture_size_changed", "The native screen capture does not match the observed fit profile.")
    samples = []

    def pixel(x, y, kind):
        color = image.pixelColor(x, y)
        rgb = [color.red(), color.green(), color.blue()]
        samples.append({"pixel": [x, y], "rgb": rgb, "landmark": kind})
        return rgb

    green = [pixel(11, y, "U0_axis") for y in (120, 350, 600, 800)]
    red = [pixel(x, 697, "V0_axis") for x in (80, 160, 240, 320, 400)]
    top = [pixel(x, 216, "V1_grid") for x in (80, 160, 240, 320, 400)]
    outside = [pixel(x, 215, "outside_V1_grid") for x in (80, 160, 240, 320, 400)]
    if (not all(g > 70 and g > 2 * r and g > 2 * b for r, g, b in green)
            or not all(r > 200 and g < 35 and b < 35 for r, g, b in red)
            or not all(max(rgb) - min(rgb) <= 3 and all(60 <= value <= 68 for value in rgb) for rgb in top)
            or not all(max(rgb) <= 55 for rgb in outside)):
        raise PreconditionError("uv_frame_landmarks_unconfirmed",
                                "Native fit axes/grid do not match the observed unrotated UV frame; no mesh input was sent.",
                                {"profile": _FIT_ID, "samples": samples})
    signature = tuple(tuple(sample["rgb"]) for sample in samples)
    # Settling still requires two identical RGB captures. Subsequent native
    # mesh/texture exports can refresh presentation RGB without moving an axis
    # or grid. At this boundary every landmark above has already passed the
    # same fixed-position color classification; exact RGB equality would reject
    # that valid geometry before native raster/UV calibration can even run.
    return {"profile": _FIT_ID, "viewport_size": list(_FIT_SIZE), "device_pixel_ratio": 1,
            "origin_pixel": list(_FIT_ORIGIN), "pixels_per_uv": _FIT_SCALE,
            "frame_action": "TextureViewer/SHOW_ENTIRE_MESH/F", "landmark_samples": samples,
            "settled_landmark_rgb": [list(rgb) for rgb in attempt.first_samples] if attempt.first_samples else None,
            "landmark_rgb_changed_since_settle": bool(attempt.settled and signature != attempt.first_samples),
            "coordinate_precision": "Observed native pixel landmarks; approximately one viewport pixel.",
            "arbitrary_pan_zoom_supported": False,
            "action_observation": {"token": attempt.token, "session": attempt.session, "document": attempt.document,
                                   "triggered_signal_count": attempt.trigger_count, "settled": attempt.settled}}


def settle_frame(ctx, viewport, attempt):
    mapping = fit_mapping(ctx, viewport, attempt, _settling=True)
    signature = tuple(tuple(sample["rgb"]) for sample in mapping["landmark_samples"])
    if attempt.first_samples is None:
        attempt.first_samples, attempt.first_time = signature, time.monotonic()
        return False
    if signature != attempt.first_samples:
        raise PreconditionError("uv_frame_unstable", "Native fit landmark samples did not remain stable between observations.")
    if time.monotonic() - attempt.first_time < .1:
        return False
    attempt.settled = True
    return True


def _calibration_key(ctx, viewport, stack, mesh_sha256):
    if not stack.material().has_uv_tiles():
        raise PreconditionError("uv_frame_tiles_unprobed", "Frame calibration requires a UV-tile stack.")
    tiles = tuple(sorted((tile.u, tile.v) for tile in stack.material().all_uv_tiles()))
    if (0, 0) not in tiles:
        raise PreconditionError("uv_frame_tiles_unprobed", "Frame calibration requires declared tile 1001.")
    return (ctx.session_id, ctx.document_id, stack.stack_id, stack.material().original_name, tiles, mesh_sha256)


def calibration_status(ctx):
    proof = _CALIBRATIONS.get(ctx)
    current = proof is not None and proof["key"][:2] == (ctx.session_id, ctx.document_id)
    return {"available": bool(current and proof["ready"]), "samples": len(proof["samples"]) if current else 0,
            "required": "Three separated, noncollinear native raster/UV observations in this session/document/viewport/stack/mesh/tile set.",
            "scope": "Further stack, mesh hash, viewport and frame checks are required by each mesh stroke.",
            "persists_across_reload": False}


def invalidate_calibration(ctx):
    _CALIBRATIONS.pop(ctx, None)


def require_calibration(ctx, viewport, stack, mesh_sha256=None):
    proof = _CALIBRATIONS.get(ctx)
    key = _calibration_key(ctx, viewport, stack, mesh_sha256)
    if (proof is None or proof["viewport"] is not viewport or not proof["ready"]
            or proof["key"][:5] != key[:5] or (mesh_sha256 is not None and proof["key"][5] != mesh_sha256)):
        raise PreconditionError("uv_frame_session_calibration_required",
                                "This session/document/stack/mesh has no native raster-to-UV calibration. A matching viewport size alone cannot enable mapping.",
                                {**calibration_status(ctx), "requested_binding_matches": False})
    return {"source": "current_session_native_raster_deltas", "session": ctx.session_id, "document": ctx.document_id,
            "stack_id": stack.stack_id, "mesh_sha256": proof["key"][5],
            "uv_tiles": [list(tile) for tile in proof["key"][4]], "observations": list(proof["samples"]),
            "maximum_uv_error": 2 / 512}


def require_calibration_points(points):
    if not 3 <= len(points) <= 8 or any(len(point) != 2 or not all(.1 <= value <= .9 for value in point) for point in points):
        raise PreconditionError("uv_frame_calibration_points_required", "Calibration requires 3..8 UV points inside [0.1,0.9] of tile 1001.")
    if any(math.dist(a, b) < .1 for a, b in itertools.combinations(points, 2)):
        raise PreconditionError("uv_frame_calibration_points_too_close", "Calibration points must be separated by at least 0.1 UV.")
    if not any(abs((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])) >= .02
               for a, b, c in itertools.combinations(points, 3)):
        raise PreconditionError("uv_frame_calibration_points_collinear", "Calibration points must span two UV axes with triangle double-area at least 0.02.")


def record_calibration(ctx, viewport, stack, mesh_sha256, mapping, before, after, before_info, after_info, points, job_id):
    """Consume native decoded pixels only; no supplied calibration data is trusted."""
    key = _calibration_key(ctx, viewport, stack, mesh_sha256)
    if (before_info.get("width") != 512 or after_info.get("width") != 512
            or before_info.get("height") != 512 or after_info.get("height") != 512
            or before_info.get("raster_scope") != "composed_stack_channel"
            or after_info.get("raster_scope") != "composed_stack_channel"):
        raise PainterError("uv_frame_calibration_raster_invalid", "Calibration requires native 512px composed-stack tile rasters.")
    expected_tiles = [list(tile) for tile in key[4]]
    if any([item["uv_tile"] for item in info.get("tiles", [])] != expected_tiles for info in (before_info, after_info)):
        raise PainterError("uv_frame_calibration_tiles_changed", "Calibration raster tiles do not match the native stack tile identities.")
    stride = 512 * 512 * 4
    if len(before) != stride * len(expected_tiles) or len(after) != len(before):
        raise PainterError("uv_frame_calibration_raster_invalid", "Decoded tile byte counts do not match the calibration layout.")
    changed = [i // 4 for i in range(0, len(before), 4) if before[i:i + 4] != after[i:i + 4]]
    require_calibration_points([point["uv"] for point in points])
    if not 3 * len(points) <= len(changed) <= 128 * len(points):
        raise PainterError("uv_frame_calibration_dot_required", "Calibration requires one small native changed dot for every requested UV point.")
    remaining = {(pixel // (512 * 512), pixel % 512, (pixel // 512) % 512) for pixel in changed}
    components = []
    while remaining:
        first = remaining.pop()
        component, pending = [first], [first]
        while pending:
            tile_index, x, y = pending.pop()
            for dx, dy in itertools.product((-1, 0, 1), repeat=2):
                adjacent = (tile_index, x + dx, y + dy)
                if adjacent in remaining:
                    remaining.remove(adjacent)
                    pending.append(adjacent)
                    component.append(adjacent)
        components.append(component)
    if len(components) != len(points):
        raise PainterError("uv_frame_calibration_dot_required", "Native changed components do not identify exactly one dot per UV point.")
    samples, unmatched = [], list(points)
    for component in components:
        tile = expected_tiles[component[0][0]]
        xs, ys = [p[1] for p in component], [p[2] for p in component]
        if not 3 <= len(component) <= 128 or max(xs) - min(xs) > 12 or max(ys) - min(ys) > 12:
            raise PainterError("uv_frame_calibration_dot_required", "A native changed component is not a compact calibration dot.")
        actual_uv = [tile[0] + (sum(xs) / len(xs) + .5) / 512,
                     tile[1] + 1 - (sum(ys) / len(ys) + .5) / 512]
        matches = [point for point in unmatched if point["uv_tile"] == tile and math.dist(point["uv"], actual_uv) <= 2 / 512]
        if len(matches) != 1:
            raise PainterError("uv_frame_calibration_uv_mismatch", "A native raster dot does not uniquely match the requested UV/tile.",
                               {"actual_uv": actual_uv, "uv_tile": tile})
        point = matches[0]
        unmatched.remove(point)
        samples.append({"job_id": job_id, "viewport_point": point["viewport_point"], "native_uv": actual_uv,
                        "expected_uv": point["uv"], "uv_tile": tile, "udim": 1001 + tile[0] + 10 * tile[1],
                        "changed_pixels": len(component), "uv_error": math.dist(point["uv"], actual_uv),
                        "before_sha256": before_info["sha256"], "after_sha256": after_info["sha256"],
                        "frame_action_token": mapping["action_observation"]["token"]})
    _CALIBRATIONS[ctx] = {"key": key, "viewport": viewport, "samples": samples, "ready": True}
    return {**calibration_status(ctx), "observations": samples}


def map_uv(mapping, uv):
    x = mapping["origin_pixel"][0] + uv[0] * mapping["pixels_per_uv"]
    y = mapping["origin_pixel"][1] - uv[1] * mapping["pixels_per_uv"]
    width, height = mapping["viewport_size"]
    if not (1 <= x < width - 2 and 51 <= y < height - 2):
        raise PreconditionError("mesh_uv_target_offscreen", "UV input lies outside the framed 2D canvas or under its controls.",
                                {"uv": list(uv), "pixel": [x, y], "profile": mapping["profile"]})
    return [x / (width - 1), y / (height - 1)]


def require_unchanged(ctx, viewport, attempt, mapping):
    current = fit_mapping(ctx, viewport, attempt)
    if any(current[key] != mapping[key] for key in ("profile", "viewport_size", "origin_pixel", "pixels_per_uv")):
        raise PainterError("uv_frame_changed", "The observed UV fit profile changed before input.")


def frame(ctx, args, viewport):
    """Invoke the exactly identified native fit action; observe after settling."""
    from . import ui, history, paint_controls
    from substance_painter import project, ui as painter_ui
    if painter_ui.get_current_mode() != painter_ui.UIMode.Edition:
        raise PreconditionError("paint_mode_required", "UV framing requires Edition mode.")
    if any(value.get("selected") for key, value in paint_controls.tools().items() if key.startswith("path_")):
        raise PreconditionError("uv_frame_path_tool_unsupported", "Native F can frame a path while a path tool is selected; select an ordinary brush first.")
    from PySide6.QtWidgets import QApplication
    if QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PreconditionError("modal_dialog", "Resolve the native modal/popup before UV framing.")
    require_fit_profile(viewport)
    watch = history.Watch("uv_frame", group=False)
    try:
        job = ctx.jobs.create("uv_frame", operation="painter_uv_frame")
    except Exception:
        watch.close()
        raise
    job.start()
    attempt = None
    activation_requested = False
    timer = QTimer()
    timer.setSingleShot(True)
    job.add_cleanup(watch.close)
    job.add_cleanup(timer.stop)
    job.add_cleanup(timer.deleteLater)
    job.set_cancel(lambda: job.finish("cancelled", {"view_changes_may_remain": True}))

    def finish():
        try:
            if job.state != "running":
                return
            if ctx.document_id != job.document or not project.is_open() or watch.user_input:
                raise PainterError("uv_frame_interrupted", "Document or user input changed during native UV framing.")
            if not shiboken6.isValid(viewport) or not viewport.isVisible():
                raise PainterError("viewport_unavailable", "The framed native viewport disappeared.")
            if not settle_frame(ctx, viewport, attempt):
                timer.start(150)
                return
            result = observe(viewport, include_image=args.get("include_image", False))
            result["frame"] = {"action": attempt.action.objectName(), "shortcut": "F",
                               "result_state": "native_fit_action_and_stable_landmarks_observed",
                               "fit_observation": fit_mapping(ctx, viewport, attempt),
                               "coordinate_mapping_authorized": False,
                               "reason": "Each mesh stroke also requires current-session native raster/UV calibration bound to its stack, mesh hash and tile set."}
            result["session_calibration"] = calibration_status(ctx)
            result["focus"] = {"qt_request_activate_count": int(activation_requested),
                               "actual_windows_foreground_confirmed": os.name == "nt"}
            job.succeed(result)
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), {"view_changes_may_remain": True})

    def start_frame():
        nonlocal attempt
        if job.state != "running":
            return
        try:
            if ctx.document_id != job.document or not project.is_open() or watch.user_input:
                raise PainterError("uv_frame_interrupted", "Document or user input changed before native UV framing.")
            viewport.setFocus(Qt.FocusReason.OtherFocusReason)
            attempt = begin_frame(ctx, viewport)
            job.add_cleanup(attempt.close)
            timer.timeout.disconnect(start_frame)
            timer.timeout.connect(finish)
            timer.start(500)
        except Exception as exc:
            denied_focus = getattr(exc, "code", None) == "uv_viewport_not_foreground"
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                     {"activation_requested": activation_requested, "frame_triggered": True if attempt is not None else False if denied_focus else None,
                      "paint_input_sent": 0, "manual_activation_required": denied_focus,
                      "view_changes_may_remain": not denied_focus})

    try:
        if args.get("request_activate", False):
            window = ui._root().windowHandle()
            if window is None or not shiboken6.isValid(window) or not window.isVisible():
                raise PreconditionError("uv_window_unavailable", "Painter has no visible native QWindow for normal Qt activation.")
            window.requestActivate()
            activation_requested = True
        timer.timeout.connect(start_frame)
        timer.start(250 if activation_requested else 0)
    except Exception as exc:
        job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                 {"activation_requested": activation_requested, "frame_triggered": False, "paint_input_sent": 0})
    return job.accepted({"viewport": "2d", "action": "SHOW_ENTIRE_MESH", "activation_requested": activation_requested})


def _identity(obj):
    return {"class": obj.metaObject().className(), "object_name": obj.objectName()}


def _scalar(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value[:256] if isinstance(value, str) else value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return {"native_type": type(value).__name__}


def _metadata(obj):
    meta = obj.metaObject()
    methods, properties = [], []
    # Read declared Adobe metadata, excluding inherited QWidget setters and
    # private/protected methods. No QMetaMethod is invoked, even if named get*.
    current = meta
    while current is not None and current.className().startswith("Alg::"):
        for index in range(current.methodOffset(), current.methodCount()):
            method = current.method(index)
            if method.access() == QMetaMethod.Access.Public:
                methods.append({"signature": bytes(method.methodSignature()).decode(),
                                "kind": str(method.methodType()), "return_type": method.typeName(),
                                "declared_by": current.className()})
        for index in range(current.propertyOffset(), current.propertyCount()):
            prop = current.property(index)
            entry = {"name": prop.name(), "type": prop.typeName(), "readable": prop.isReadable(),
                     "declared_by": current.className()}
            if prop.isReadable():
                try:
                    entry["value"] = _scalar(prop.read(obj))
                except (RuntimeError, TypeError) as exc:
                    entry["read_error"] = str(exc)[:256]
            properties.append(entry)
        current = current.superClass()
    return {**_identity(obj), "public_methods": methods, "properties": properties}


def observe(viewport, *, include_image=False):
    """Return bounded live evidence; this does not infer a transform from it."""
    if (not shiboken6.isValid(viewport) or viewport.objectName() != "TextureViewer"
            or viewport.metaObject().className() != _VIEW_CLASS):
        raise PreconditionError("uv_viewport_required", "Expected the observed native TextureViewer.")
    pending, records, model_views = [viewport], [], []
    examined = 0
    while pending and examined < _MAX_OBJECTS:
        obj = pending.pop(0)
        if not shiboken6.isValid(obj):
            continue
        examined += 1
        pending.extend(obj.children())
        meta = obj.metaObject()
        if obj is viewport or meta.className() == "Alg::ViewerScrollArea":
            entry = _metadata(obj)
            if isinstance(obj, QWidget):
                entry.update(size=[obj.width(), obj.height()], visible=obj.isVisible())
            if isinstance(obj, QScrollArea):
                content = obj.widget()
                entry["scroll_content"] = _identity(content) if content is not None else None
                entry["scroll_bars"] = {
                    axis: {"minimum": bar.minimum(), "maximum": bar.maximum(),
                           "value": bar.value(), "page_step": bar.pageStep()}
                    for axis, bar in (("horizontal", obj.horizontalScrollBar()), ("vertical", obj.verticalScrollBar()))}
                entry["coordinate_scope"] = "Qt scroll area; not an established UV camera contract"
            records.append(entry)
        else:
            # Discover only coordinate-related names on this viewport's objects.
            # Do not read arbitrary dynamic properties or invoke discovered slots.
            names = [meta.property(i).name() for i in range(meta.propertyOffset(), meta.propertyCount())]
            signatures = [bytes(meta.method(i).methodSignature()).decode()
                          for i in range(meta.methodOffset(), meta.methodCount())
                          if meta.method(i).access() == QMetaMethod.Access.Public]
            candidates = [name for name in names + signatures if _COORDINATE_NAME.search(name)]
            if candidates:
                records.append({**_identity(obj), "coordinate_member_candidates": candidates[:32],
                                "transform_semantics_established": False})
        if isinstance(obj, QAbstractItemView):
            model = obj.model()
            model_views.append({**_identity(obj), "model": _identity(model) if model is not None else None,
                                "rows": model.rowCount() if model is not None else None})
    result = {"available": False, "read_only": True, "state": "native_transform_reader_unavailable",
            "host_version": application.version(), "viewport": "2d", "coordinate_space": "mesh_uv",
            "reason": "No native UV-to-2D-screen transform reader is established for the live viewport's zoom, pan and rotation.",
            "sdk": {"module": "substance_painter.display", "source": display.__file__,
                    "camera_members": sorted(name for name in vars(display.Camera) if not name.startswith("_")),
                    "camera_scope": "The installed Camera API documents scene-space coordinates; it is not the 2D UV camera."},
            "qt": {"objects_examined": examined, "truncated": bool(pending), "objects": records,
                   "item_views": model_views, "scope": "TextureViewer QObject subtree"},
            "required": "A native getter/model with established UV origin, axes, scale, pan, rotation and viewport units.",
            "normalized_viewport_input_available": True,
            "framed_profile": {"id": _FIT_ID, "requires_frame_view": True, "viewport_size": list(_FIT_SIZE),
                               "platform": "windows", "device_pixel_ratio": 1, "supported_uv_tiles": [[0, 0]],
                               "requires_visible_native_axes_and_grid": True,
                               "requires_current_session_raster_uv_calibration": True,
                               "mapping_available_from_profile_dimensions": False,
                               "runtime_state": "requires_current_session_calibration",
                               "arbitrary_pan_zoom_supported": False}}
    try:
        result["legacy_display"] = legacy_display()
    except RuntimeError as exc:
        result["legacy_display"] = {"read_error": str(exc)[:512]}
    if include_image:
        result["viewport_image"] = _image_data(viewport)
    return result


def require_mapping(viewport):
    """Reject unavailable mapping before the caller starts a mutating job."""
    raise PreconditionError("mesh_uv_2d_transform_unavailable",
                            "2D mesh UV/position input requires a readable native UV viewport transform; "
                            "no coordinates were inferred and no input was sent.", observe(viewport))
