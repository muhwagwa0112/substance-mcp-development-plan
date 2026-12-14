"""Native viewport input with per-layer raster completion evidence."""
import math
import shutil
import tempfile
import time
from pathlib import Path
import shiboken6
from PySide6.QtCore import QEvent, QPointF, QTimer, Qt
from PySide6.QtGui import QMouseEvent, QTabletEvent, QPointingDevice, QInputDevice, QKeyEvent
from PySide6.QtWidgets import QApplication, QWidget
from substance_painter import application, layerstack, textureset, project, ui as painter_ui
from painter_mcp_contract.paint import TOOLS
from ..errors import PainterError, PreconditionError
from ..host_versions import require_supported
from . import ui, layers, output, paint_controls, paint_targets, history, paint_resources, skew, stencil, mesh_coordinates, paint_raster, paint_layer_raster, paint_layer_history, uv_coordinates, uv_affine, uv_calibration, uv_navigation, uv_mask_calibration
from .paint_quality import StrokeQualityContract, evaluate_stroke_quality
from .paint_raster import (
    RasterTileSpec,
    SAMPLE_TYPE_BYTES,
    capture as _raster,
    make_canonical_buffer,
)


def _viewport(name, operation="painter_paint_stroke"):
    require_supported(application.version(), operation)
    matches = [w for w in ui._root().findChildren(QWidget)
               if w.objectName() == name and w.metaObject().className() == "Alg::PaintViewer"]
    if len(matches) != 1 or not matches[0].isVisible() or not matches[0].isEnabled():
        raise PainterError("viewport_unavailable", "Expected one visible enabled native paint viewport: " + name)
    if matches[0].width() < 32 or matches[0].height() < 32:
        raise PainterError("viewport_unavailable", "Native paint viewport is too small.")
    return matches[0]


def _canonical_buffers_from_packed(raw_bytes, info, default_channel):
    """Reconstruct per-tile CanonicalRasterBuffer dict from packed bytes + raster info."""
    tiles_meta = info.get("tiles")
    if tiles_meta:
        buffers = {}
        offset = 0
        for tile in tiles_meta:
            w, h = int(tile["width"]), int(tile["height"])
            stype = tile.get("sample_type", info.get("sample_type", "uint8"))
            ch = int(tile.get("channels", info.get("channels", 4)))
            alpha = tile.get("alpha", info.get("alpha", "straight"))
            byte_len = w * h * ch * SAMPLE_TYPE_BYTES.get(stype, 1)
            spec = RasterTileSpec(
                tile_id=tile["udim"], width=w, height=h, sample_type=stype,
                channels=ch, alpha=alpha, uv_tile=tuple(tile["uv_tile"]),
                native_channel_name=tile.get("native_channel_name"),
            )
            buffers[tile["udim"]] = make_canonical_buffer(spec, raw_bytes[offset:offset + byte_len])
            offset += byte_len
        return {default_channel: buffers}
    w, h = int(info["width"]), int(info["height"])
    stype = info.get("sample_type", "uint8")
    ch = int(info.get("channels", 4))
    alpha = info.get("alpha", "straight")
    spec = RasterTileSpec(tile_id="default", width=w, height=h, sample_type=stype, channels=ch, alpha=alpha)
    return {default_channel: {"default": make_canonical_buffer(spec, raw_bytes)}}


def _count_pixel_diffs(before_bytes, after_bytes, info):
    """Exact per-pixel byte comparison honoring per-tile dimensions and sample_type (P01/P02)."""
    tiles_meta = info.get("tiles")
    if tiles_meta:
        total = 0
        per_tile = []
        offset = 0
        for tile in tiles_meta:
            w, h = int(tile["width"]), int(tile["height"])
            stype = tile.get("sample_type", info.get("sample_type", "uint8"))
            ch = int(tile.get("channels", info.get("channels", 4)))
            step = ch * SAMPLE_TYPE_BYTES.get(stype, 1)
            byte_len = w * h * step
            end = offset + byte_len
            tile_changed = sum(
                before_bytes[j:j + step] != after_bytes[j:j + step]
                for j in range(offset, end, step)
            )
            total += tile_changed
            per_tile.append({
                "udim": tile["udim"],
                "uv_tile": list(tile["uv_tile"]),
                "changed_pixels": tile_changed,
                "width": w,
                "height": h,
                "sample_type": stype,
                "channels": ch,
            })
            offset = end
        return total, per_tile
    stype = info.get("sample_type", "uint8")
    ch = int(info.get("channels", 4))
    step = ch * SAMPLE_TYPE_BYTES.get(stype, 1)
    total = sum(before_bytes[i:i + step] != after_bytes[i:i + step] for i in range(0, len(before_bytes), step))
    return total, None


def stroke(ctx, args, _skew=None, _stencil_only=False):
    paint_target = paint_targets.from_args(ctx, args)
    paint_target.require_visible()
    node, target = paint_target.node(), paint_target.part
    required_mode = painter_ui.UIMode.Baking if _skew is not None else painter_ui.UIMode.Edition
    if painter_ui.get_current_mode() != required_mode:
        raise PainterError("paint_mode_required", "The stroke requires " + required_mode.name + " mode.")
    if QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PainterError("modal_dialog", "Resolve the host modal/popup before drawing.")
    coordinate_space = args.get("coordinate_space", "normalized_viewport")
    mesh_input = coordinate_space in {"mesh_uv", "mesh_position"}
    dimensions = 3 if coordinate_space == "mesh_position" else 2

    def require_point(point):
        if (not isinstance(point, list) or len(point) != dimensions
                or any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in point)):
            raise ValueError(coordinate_space + " points must contain " + str(dimensions) + " finite numbers.")
        if coordinate_space == "normalized_viewport" and any(not 0 <= value <= 1 for value in point):
            raise ValueError(coordinate_space + " points must lie in the 0-1 range.")

    points = args["points"]
    for point in points:
        require_point(point)
    pressures = args.get("pressures")
    if pressures is not None and (len(pressures) != len(points) or any(not math.isfinite(v) for v in pressures)):
        raise ValueError("pressures must contain one finite pressure for every point.")
    tool = args.get("tool", "paint")
    if "mesh_face_indices" in args and not mesh_input:
        raise ValueError("mesh_face_indices requires mesh_uv or mesh_position input.")
    if "mesh_face_indices" in args and len(args["mesh_face_indices"]) != len(points):
        raise ValueError("mesh_face_indices must contain one native face index for every stroke point.")
    if mesh_input and (_skew is not None or _stencil_only or args.get("stencil_gestures")):
        raise ValueError("Mesh strokes cannot transform stencils or paint skew corrections.")
    path_input = tool.startswith("path_")
    viewport_name = args.get("viewport", "3d" if path_input or mesh_input else "2d")
    uv_calibration = args.get("calibrate_uv_frame", False)
    uv_2d_input = mesh_input and viewport_name == "2d"
    uv_fit_input = uv_2d_input and args.get("frame_view", False)
    mask_mapping_target = uv_affine.mask_key(paint_target) if uv_2d_input and target == "mask" else None
    if mask_mapping_target is not None:
        if (coordinate_space != "mesh_uv" or uv_fit_input or uv_calibration
                or args.get("raster_evidence") != "native_layer_export"):
            raise PreconditionError("uv_mask_mapping_context_unsupported", "2D Mask requires mesh_uv, frame_view:false, explicit native_layer_export and a separate restored painter_uv_mask_calibrate result for this exact target. Content and fixed-frame proofs are not accepted.")
    if uv_calibration:
        if (not uv_fit_input or coordinate_space != "mesh_uv" or not args.get("frame_view")
                or tool != "paint" or pressures is not None or args.get("evidence_resolution", 512) != 512):
            raise PreconditionError("uv_frame_calibration_input_required",
                                    "Calibration requires frame_view:true, 2D mesh_uv, ordinary mouse paint and 512px evidence.")
        uv_coordinates.require_calibration_points(points)
    if path_input and (viewport_name != "3d" or len(points) < 2):
        raise ValueError("Native path input requires at least two points in the 3D viewport.")
    if mesh_input and viewport_name == "2d":
        if args.get("frame_view"):
            uv_coordinates.require_fit_profile(_viewport("TextureViewer"))
        else:
            uv_affine.require(ctx, _viewport("TextureViewer"), mask_target=mask_mapping_target)
    if mesh_input and viewport_name == "3d" and args.get("frame_view"):
        raise ValueError("3D mesh input cannot reframe the mapped camera.")
    polygon_mode = args.get("polygon_mode")
    if polygon_mode is not None and tool != "polygon_fill":
        raise ValueError("polygon_mode is available only for the Polygon Fill tool.")
    clone_source = args.get("clone_source")
    if tool.startswith("clone_") and clone_source is None:
        raise ValueError("A clone stroke requires an explicit clone_source point in the stroke coordinate space.")
    if clone_source is not None:
        if not tool.startswith("clone_"):
            raise ValueError("clone_source is available only for a clone tool.")
        require_point(clone_source)
    if "clone_face_index" in args and (not mesh_input or not tool.startswith("clone_")):
        raise ValueError("clone_face_index requires a clone tool with mesh_uv or mesh_position input.")
    stencil_gestures = args.get("stencil_gestures", [])
    if stencil_gestures:
        if path_input or tool == "polygon_fill" or _skew is not None:
            raise ValueError("Stencil gestures are available for ordinary brush tools in Edition mode.")
        stencil.validate(stencil_gestures)
    channel = args.get("channel_identifier", "mask" if target == "mask" else "baseColor")
    stack = paint_target.stack
    udim_stack = stack if stack.material().has_uv_tiles() else None
    native_layer_evidence = args.get("raster_evidence") == "native_layer_export"
    dedicated_skew_evidence = args.get("raster_evidence") == "dedicated_skew_stack"
    if dedicated_skew_evidence and (_skew is None or udim_stack is None):
        raise PreconditionError("skew_evidence_context_required", "Dedicated skew evidence requires the native Baking skew-paint stack in a UV-tile project.")
    if "native_channel_name" in args and not native_layer_evidence:
        raise ValueError("native_channel_name requires raster_evidence:native_layer_export.")
    if native_layer_evidence:
        if not uv_coordinates._foreground(ui._root()):
            raise PreconditionError("uv_viewport_not_foreground", "Native layer/mask export requires Painter already in the actual foreground; no export dialog or paint input was opened.")
        if _skew is not None or stencil_gestures or uv_calibration:
            raise PreconditionError("paint_layer_export_context_unsupported", "Per-layer/mask native export is not yet connected to Baking skew, stencil gestures or fixed-frame calibration.")
        paint_layer_raster.prerequisites(paint_target, args.get("evidence_resolution", 512), args.get("native_channel_name"))
        if target == "content" and "channel_identifier" in args:
            raise ValueError("Native layer evidence uses explicit native_channel_name, not an inferred SDK channel_identifier alias.")
    raster_scope = "composed_stack_channel" if udim_stack is not None and not native_layer_evidence else paint_target.raster_scope
    if dedicated_skew_evidence:
        roots = layerstack.get_root_layer_nodes(stack)
        extra = [r for r in roots if r.uid() != node.uid() and not (isinstance(r, layerstack.FillLayerNode) and r.get_name() == "")]
        unexpected_mask = node.has_mask() and any(e.get_name() != "skew_protection_mask" for e in node.mask_effects())
        if target != "content" or channel != "blendingMask" or unexpected_mask or node.content_effects() or extra:
            raise PreconditionError("skew_evidence_stack_unsupported", "Dedicated skew evidence requires the native skew Paint layer and its blendingMask channel.")
        raster_scope = "dedicated_skew_stack_channel"
    if udim_stack is not None and ((_skew is not None and not dedicated_skew_evidence)
                                  or (target != "content" and not native_layer_evidence)):
        raise PreconditionError("paint_udim_target_unsupported", "UDIM Mask requires explicit native_layer_export evidence. Composed-stack Content output is not Mask/skew evidence.")
    if udim_stack is not None and stencil_gestures and not uv_coordinates._foreground(ui._root()):
        raise PreconditionError("uv_viewport_not_foreground", "UDIM Content stencil input requires Painter's actual foreground; no view or stencil input was sent.")
    evidence_tiles = paint_raster.tile_coordinates(stack) if udim_stack is not None else None
    if uv_fit_input:
        if udim_stack is None or (0, 0) not in evidence_tiles:
            raise PreconditionError("uv_frame_tiles_unprobed", "Framed 2D mesh input requires a UV-tile stack containing tile 1001.")
        if uv_calibration:
            if target != "content" or not isinstance(node, layerstack.PaintLayerNode):
                raise PreconditionError("uv_frame_calibration_target_required", "Calibration requires an explicit Paint layer's Content.")
        else:
            uv_coordinates.require_calibration(ctx, _viewport("TextureViewer"), stack)
    elif uv_2d_input:
        uv_affine.require(ctx, _viewport("TextureViewer"), stack, mask_target=mask_mapping_target)
    if target == "content" and not native_layer_evidence:
        from ..codec import texture_set_name
        catalog = output._js("map_catalog", {"stack_path": [texture_set_name(stack.material()), stack.name()]})
        if channel not in catalog["channels"]:
            raise PainterError("channel_unavailable", "Use a native channel identifier from painter_map_catalog.")
    path = Path(output._path(args["result_path"])) if "result_path" in args else None
    if path and (path.suffix.lower() != ".png" or path.is_dir()):
        raise ValueError("result_path must be an absolute PNG file path.")
    result_paths = paint_raster.paths(path, evidence_tiles) if path and evidence_tiles else [path] if path else []
    if any(item.is_dir() for item in result_paths):
        raise ValueError("Generated result paths must name files.")
    if any(item.exists() for item in result_paths) and not args.get("overwrite", False):
        raise PainterError("file_exists", "Explicit overwrite is required for result_path.")
    viewport = _viewport("TextureViewer" if viewport_name == "2d" else "Viewer3D")
    uid, raster_uid, size = node.uid(), paint_target.owner_uid, (viewport.width(), viewport.height())
    project_uuid = str(project.get_uuid())
    interval = args.get("interval_ms", 16)
    resolution = args.get("evidence_resolution", 512)
    device = None
    if pressures is not None:
        # The device describes the explicitly supplied virtual stylus stream;
        # it does not impersonate or register a physical tablet driver.
        device = QPointingDevice("Painter MCP stroke", -1, QInputDevice.DeviceType.Stylus,
                                 QPointingDevice.PointerType.Pen,
                                 QInputDevice.Capability.Position | QInputDevice.Capability.Pressure,
                                 1, 1, parent=viewport)
    quality_contract = None
    if "quality_contract" in args and args["quality_contract"] is not None:
        quality_contract = (
            args["quality_contract"]
            if isinstance(args["quality_contract"], StrokeQualityContract)
            else StrokeQualityContract.from_dict(args["quality_contract"])
        )
    job_operation = (
        "painter_stencil_input" if _stencil_only
        else ("painter_skew_stroke" if _skew is not None else "painter_paint_stroke")
    )
    job = ctx.jobs.create(
        "uv_frame_calibration" if uv_calibration else "stencil_input" if _stencil_only else "skew_stroke" if _skew is not None else "paint_stroke",
        operation=job_operation,
    )
    job.start()
    temp = tempfile.TemporaryDirectory(prefix="painter-mcp-stroke-")
    before_path, after_path = Path(temp.name) / "before.png", Path(temp.name) / "after.png"
    stencil_before_path = Path(temp.name) / "stencil-before.png"
    state = {"phase": "preparing", "sent": 0, "accepted": 0, "pressed": False, "last": points[0], "index": 0,
             "clone_key_pressed": False, "preparation_attempted": False}
    timer = QTimer()
    timer.setSingleShot(True)
    before = None
    before_info = None
    history_watch = None
    input_watch = None
    rebake_watch = None
    stencil_input = None
    stencil_watch = None
    stencil_results = []
    stencil_baseline = None
    stencil_parameters = None
    mesh_mapping = None
    uv_frame_attempt = None
    uv_frame_observation = None

    def changes_may_remain():
        return bool(state["preparation_attempted"] or state["sent"] or stencil_results or (stencil_input is not None and stencil_input.sent))

    def guard():
        if job.state not in {"queued", "running"}:
            return False
        if (ctx.document_id != job.document or not project.is_open()
                or str(project.get_uuid()) != project_uuid):
            raise PainterError("document_changed", "Document changed during the stroke.")
        if not shiboken6.isValid(viewport) or not viewport.isVisible() or not viewport.isEnabled():
            raise PainterError("viewport_unavailable", "The native input viewport disappeared.")
        if (viewport.width(), viewport.height()) != size:
            raise PainterError("viewport_changed", "The viewport changed size during the stroke.")
        paint_target.require_visible()
        if not paint_target.matches(check_active=_skew is None):
            raise PainterError("selection_changed", "The target layer/" + target + " selection changed during the stroke.")
        if painter_ui.get_current_mode() != required_mode or QApplication.activeModalWidget() or QApplication.activePopupWidget():
            raise PainterError("paint_mode_changed", "Painting mode/input context changed during the stroke.")
        from ..codec import texture_set_name
        if _skew is not None and skew.target(ctx, texture_set_name(_skew))[1].uid() != uid:
            raise PainterError("skew_selection_changed", "The native skew painting context changed during the stroke.")
        if dedicated_skew_evidence:
            roots = layerstack.get_root_layer_nodes(stack)
            extra = [r for r in roots if r.uid() != uid and not (isinstance(r, layerstack.FillLayerNode) and r.get_name() == "")]
            unexpected_mask = node.has_mask() and any(e.get_name() != "skew_protection_mask" for e in node.mask_effects())
            if unexpected_mask or node.content_effects() or extra:
                raise PainterError("skew_evidence_stack_changed", "The dedicated native skew stack gained another layer, mask or effect.")
        if not paint_controls.action(tool).isChecked():
            raise PainterError("paint_tool_changed", "The selected native painting tool changed during the stroke.")
        if polygon_mode is not None and paint_controls.polygon_modes()["current"] != polygon_mode:
            raise PainterError("polygon_mode_changed", "The selected Polygon Fill mode changed during the stroke.")
        if history_watch is not None and history_watch.user_input:
            raise PainterError("paint_input_interrupted", "User input interrupted the bridge stroke.")
        if input_watch is not None and input_watch.user_input:
            raise PainterError("paint_input_interrupted", "User input interrupted painting or raster capture.")
        if native_layer_evidence and not uv_coordinates._foreground(ui._root()):
            raise PainterError("paint_layer_export_foreground_changed", "Painter lost the actual foreground before stroke input or native raster completion.")
        if evidence_tiles is not None and paint_raster.tile_coordinates(stack) != evidence_tiles:
            raise PainterError("paint_udim_tiles_changed", "The native UV tile set changed during the stroke.")
        if udim_stack is not None and stencil_gestures and not uv_coordinates._foreground(ui._root()):
            raise PainterError("uv_viewport_not_foreground", "Painter lost the actual foreground during UDIM Content stencil input.")
        if stencil_watch is not None and stencil_watch.user_input:
            raise PainterError("paint_input_interrupted", "User input interrupted stencil preparation.")
        if "mask_value" in args and not math.isclose(paint_controls.mask_value()["value"], args["mask_value"], abs_tol=1e-6):
            raise PainterError("mask_value_changed", "The grayscale paint value changed during the stroke.")
        if mesh_mapping is not None:
            mesh_coordinates.require_unchanged(mesh_mapping, viewport, ctx, uv_frame_attempt)
        elif uv_frame_observation is not None:
            uv_coordinates.require_unchanged(ctx, viewport, uv_frame_attempt, uv_frame_observation)
        return True

    def send(kind, point):
        local = QPointF(point[0] * (size[0] - 1), point[1] * (size[1] - 1))
        global_pos = viewport.mapToGlobal(local)
        button = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseMove else Qt.MouseButton.LeftButton
        buttons = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else Qt.MouseButton.LeftButton
        if device is None:
            event = QMouseEvent(kind, local, global_pos, button, buttons, Qt.KeyboardModifier.NoModifier)
        else:
            tablet_kind = {QEvent.Type.MouseMove: QEvent.Type.TabletMove,
                           QEvent.Type.MouseButtonPress: QEvent.Type.TabletPress,
                           QEvent.Type.MouseButtonRelease: QEvent.Type.TabletRelease}[kind]
            pressure = 0.0 if kind == QEvent.Type.MouseButtonRelease else pressures[min(state["index"], len(pressures) - 1)]
            event = QTabletEvent(tablet_kind, device, local, global_pos, pressure, 0, 0, 0, 0, 0,
                                 Qt.KeyboardModifier.NoModifier, button, buttons)
        event.setTimestamp(int(time.monotonic() * 1000))
        QApplication.sendEvent(viewport, event)
        state["sent"] += 1
        state["accepted"] += int(event.isAccepted())
        state["last"] = point

    def release():
        if state["pressed"]:
            state["pressed"] = False
            if shiboken6.isValid(viewport):
                send(QEvent.Type.MouseButtonRelease, state["last"])

    def clone_key(pressed):
        event = QKeyEvent(QEvent.Type.KeyPress if pressed else QEvent.Type.KeyRelease,
                          Qt.Key.Key_V, Qt.KeyboardModifier.NoModifier, "v")
        QApplication.sendEvent(viewport, event)
        state["clone_key_pressed"] = pressed

    def exit_path():
        if not path_input or not shiboken6.isValid(viewport) or ctx.document_id != job.document or not project.is_open():
            return
        if painter_ui.get_current_mode() != painter_ui.UIMode.Edition or not paint_controls.action(tool).isChecked():
            return
        if not paint_target.matches():
            return
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            QApplication.sendEvent(viewport, QKeyEvent(kind, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier, "\r"))

    def release_clone_key():
        if state["clone_key_pressed"] and shiboken6.isValid(viewport):
            clone_key(False)

    def raster(file):
        pixels, info = _raster(raster_uid, channel, resolution, file, stack=udim_stack)
        if dedicated_skew_evidence:
            info = {**info, "raster_scope": raster_scope, "native_stack_name": stack.name(),
                    "native_layer_uid": uid, "scope_limitation": "Dedicated single-Paint skew stack channel, not a layer Mask raster."}
        return pixels, info

    def read_result(after=None, after_info=None):
        if not guard():
            return
        if after_info is None:
            after, after_info = raster(after_path)
        if not guard():
            return
        if native_layer_evidence:
            paint_layer_raster.require_same_maps(before, before_info, after, after_info)
        if before_info.get("tiles") and [item["uv_tile"] for item in before_info["tiles"]] != [item["uv_tile"] for item in after_info.get("tiles", [])]:
            raise PainterError("paint_udim_tiles_changed", "Evidence tile identities changed during the stroke.")
        changed, changed_tiles = _count_pixel_diffs(before, after, before_info)
        data = {"uid": uid, "target": target, "tool": tool, "viewport": viewport_name, "coordinate_space": "normalized_viewport",
                "calibrate_uv_frame": uv_calibration,
                "raster_uid": raster_uid, "raster_scope": raster_scope,
                "raster_node": layers._ref(ctx, paint_target.owner()),
                "observed_mask_value": paint_controls.mask_value()["value"] if target == "mask" else None,
                "polygon_mode": paint_controls.polygon_modes()["current"] if tool == "polygon_fill" else None,
                "channel_identifier": None if native_layer_evidence and target == "content" else channel,
                "native_channel_name": args.get("native_channel_name") if native_layer_evidence else None,
                "raster_evidence": args.get("raster_evidence", "default"),
                "input_events": {"sent": state["sent"], "accepted": state["accepted"]},
                "input_mode": ("path_" if path_input else "") + ("tablet" if device is not None else "mouse"), "pressures": pressures,
                "stencil_gestures": stencil_results,
                "before": before_info, "after": after_info, "changed_pixels": changed,
                "changes_may_remain": True, "node": layers._snapshot(ctx, layerstack.get_node_by_uid(uid), True)}
        if mesh_mapping is not None:
            data["coordinate_space"] = coordinate_space
            data["mesh_mapping"] = mesh_mapping
        if evidence_tiles:
            data["raster_stack"] = ctx.refs.put(stack, "stack", stack.stack_id)
            data["changed_tiles"] = changed_tiles
        if quality_contract is not None:
            ch_key = (args.get("native_channel_name") if native_layer_evidence and target == "content" else channel) or "default"
            before_bufs = _canonical_buffers_from_packed(before, before_info, ch_key)
            after_bufs = _canonical_buffers_from_packed(after, after_info, ch_key)
            evaluation = evaluate_stroke_quality(before_bufs, after_bufs, quality_contract)
            data["quality_evaluation"] = evaluation
            if not evaluation["passed"]:
                if uv_calibration:
                    uv_coordinates.invalidate_calibration(ctx)
                fail_code = "stroke_quality_mismatch" if evaluation["status"] != "stroke_pixels_unchanged" else "stroke_pixels_unchanged"
                job.fail(fail_code, "Stroke observation did not satisfy the StrokeQualityContract: " + str(evaluation.get("failure_reason")), data)
                return
        elif not changed:
            if uv_calibration:
                uv_coordinates.invalidate_calibration(ctx)
            job.fail("stroke_pixels_unchanged", "Native viewport input did not change the target layer/channel raster. No stroke completion is established.", data)
            return
        if path:
            if any(item.exists() for item in result_paths) and not args.get("overwrite", False):
                raise PainterError("file_exists", "result_path appeared while the stroke was running.")
            path.parent.mkdir(parents=True, exist_ok=True)
            sources = paint_raster.paths(after_path, evidence_tiles) if evidence_tiles else [after_path]
            files = []
            data["files"] = files
            for source, destination in zip(sources, result_paths):
                # Exclusive creation closes the race with another process.
                with destination.open("wb" if args.get("overwrite", False) else "xb") as handle, source.open("rb") as native:
                    shutil.copyfileobj(native, handle)
                files.append(output._file(destination))
            if not evidence_tiles:
                data["file"] = files[0]
        if _skew is not None:
            data["history"] = {"available": False, "reason": "Guarded skew history is not established."}
            data["rebake"] = rebake_watch.result()
            if args.get("require_rebake", True) and not data["rebake"]["completion_established"]:
                job.fail("skew_rebake_unconfirmed", "Skew pixels changed, but native rebake completion was not established.", data)
                return
        elif native_layer_evidence:
            data["history"] = paint_layer_history.own(ctx, history_watch, paint_target, resolution,
                                                    before_info, after_info, args.get("native_channel_name"))
        elif history_watch is not None:
            data["history"] = history_watch.own(ctx, raster_uid, channel, resolution, before_info, after_info, raster_stack=udim_stack)
        if uv_calibration:
            try:
                data["uv_frame_calibration"] = uv_coordinates.record_calibration(
                    ctx, viewport, stack, mesh_mapping["mesh_snapshot"]["sha256"], mesh_mapping["uv_frame"],
                    before, after, before_info, after_info, mesh_mapping["points"], job.id)
                data["mesh_mapping"]["uv_frame"]["provisional_for_calibration"] = False
                data["mesh_mapping"]["uv_frame"]["calibration"] = uv_coordinates.require_calibration(
                    ctx, viewport, stack, mesh_mapping["mesh_snapshot"]["sha256"])
            except Exception as exc:
                uv_coordinates.invalidate_calibration(ctx)
                data["uv_frame_calibration"] = {"available": False, "diagnostic": getattr(exc, "data", None)}
                job.fail(getattr(exc, "code", type(exc).__name__), str(exc), data)
                return
        job.succeed(data)

    def export_failed(exc):
        job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                 {"uid": uid, "phase": state["phase"], "input_events_sent": state["sent"],
                  "changes_may_remain": changes_may_remain(), "diagnostic": getattr(exc, "data", None)})

    def export_raster(base_path, callback):
        capture = paint_layer_raster.Capture(ctx, job, paint_target, resolution, base_path, callback, export_failed,
                    native_channel=args.get("native_channel_name"),
                    interrupted=lambda: input_watch is not None and input_watch.user_input)
        job.add_cleanup(capture.close)
        capture.start()

    def finish(after=None, after_info=None):
        try:
            if native_layer_evidence and after_info is None:
                # Close the exclusive stroke macro before opening export UI.
                # Its separate owned-history route reads these exact native
                # layer/mask maps again, never the composed-stack fallback.
                history_watch.close()
                state["phase"] = "exporting_after"
                export_raster(after_path, finish)
                return
            read_result(after, after_info)
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                     {"uid": uid, "phase": "reading_result", "input_events_sent": state["sent"], "changes_may_remain": True})

    def step():
        nonlocal before, before_info, history_watch, input_watch, rebake_watch, stencil_input, stencil_watch, stencil_baseline, stencil_parameters, mesh_mapping, points, clone_source, uv_frame_attempt, uv_frame_observation
        try:
            if state["phase"] == "preparing":
                if ctx.document_id != job.document or job.state not in {"queued", "running"}:
                    return
                if not project.is_open() or str(project.get_uuid()) != project_uuid:
                    raise PainterError("document_changed", "The actual native project changed before stroke preparation; no selection, setting or input was changed.")
                state["preparation_attempted"] = True
                if uv_calibration:
                    uv_coordinates.invalidate_calibration(ctx)
                input_watch = (paint_layer_raster._InputWatch(ui._root()) if native_layer_evidence
                               else history.Watch("paint_input", group=False))
                job.add_cleanup(input_watch.close)
                if _skew is None and textureset.get_active_stack().stack_id != stack.stack_id:
                    textureset.set_active_stack(stack)
                paint_target.select()
                if _skew is None and not paint_target.matches():
                    raise PainterError("selection_unconfirmed", "Native painting selection did not match the requested target before input.")
                paint_controls.select(tool)
                exit_path()
                if polygon_mode is not None:
                    paint_controls.select_polygon_mode(polygon_mode)
                if args.get("brush_settings"):
                    paint_controls.apply(args["brush_settings"])
                if "mask_value" in args:
                    paint_controls.mask_value(args["mask_value"])
                if not uv_2d_input and not native_layer_evidence and not (udim_stack is not None and stencil_gestures):
                    ui._root().activateWindow()
                viewport.setFocus(Qt.FocusReason.OtherFocusReason)
                if args.get("frame_view", False):
                    actions = ([uv_coordinates.frame_action(viewport)] if viewport_name == "2d" else
                               [a for a in viewport.actions() if a.objectName() == "SHOW_ENTIRE_MESH" and a.shortcut().toString() == "F"])
                    if len(actions) != 1 or not actions[0].isEnabled():
                        raise PainterError("ui_contract_changed", "Observed viewport frame action is unavailable.")
                    if uv_fit_input:
                        uv_frame_attempt = uv_coordinates.begin_frame(ctx, viewport)
                        job.add_cleanup(uv_frame_attempt.close)
                    else:
                        actions[0].trigger()
                state["phase"] = "baseline"
                if stencil_gestures:
                    _, stencil_baseline = raster(stencil_before_path)
                    stencil_parameters = {"brush": paint_resources.state(), "material": paint_resources.material_observation()}
                    stencil_watch = history.Watch("stencil", group=False)
                    job.add_cleanup(stencil_watch.close)
                    state["stencil_index"] = 0
                    stencil_input = stencil.Gesture(viewport, stencil_gestures[0])
                    job.add_cleanup(stencil_input.close)
                    state["phase"] = "stencil_gesture"
                    stencil_input.start()
                timer.start(500 if mesh_input and viewport_name == "2d" else 250)
                return
            if not guard():
                return
            if state["phase"] == "stencil_gesture":
                if stencil_input.advance():
                    stencil_results.append(stencil_input.result())
                    state["stencil_index"] += 1
                    if state["stencil_index"] < len(stencil_gestures):
                        stencil_input = stencil.Gesture(viewport, stencil_gestures[state["stencil_index"]])
                        job.add_cleanup(stencil_input.close)
                        stencil_input.start()
                    else:
                        stencil_watch.close()
                        state["phase"] = "baseline"
                timer.start(max(interval, stencil_input.delay_ms) if state["phase"] == "stencil_gesture" else 250)
                return
            if state["phase"] == "baseline":
                if uv_fit_input and uv_frame_observation is None:
                    if not uv_coordinates.settle_frame(ctx, viewport, uv_frame_attempt):
                        timer.start(150)
                        return
                    uv_frame_observation = uv_coordinates.fit_mapping(ctx, viewport, uv_frame_attempt)
                if uv_calibration and paint_controls.read()["size"]["value"] > 1:
                    raise PreconditionError("uv_frame_calibration_brush_too_large", "Native calibration requires a brush size of at most 1; no dot was sent.")
                if mesh_input:
                    mapping_points = points + [clone_source] if clone_source is not None else points
                    faces = args.get("mesh_face_indices")
                    if clone_source is not None:
                        faces = (faces if faces is not None else [None] * len(points)) + [args.get("clone_face_index")]
                    points, mesh_mapping = mesh_coordinates.map_points(ctx, stack, viewport, mapping_points, faces, coordinate_space,
                                                                      framed_2d=args.get("frame_view", False) and viewport_name == "2d",
                                                                      frame_attempt=uv_frame_attempt, calibrating=uv_calibration,
                                                                      mask_target=mask_mapping_target)
                    if clone_source is not None:
                        clone_source = points.pop()
                        mesh_mapping["clone_source"] = mesh_mapping["points"].pop()
                    state["last"] = points[0]
                if native_layer_evidence:
                    state["phase"] = "exporting_before"
                    def captured(raw, info):
                        nonlocal before, before_info
                        before, before_info = raw, info
                        state["phase"] = "baseline_ready"
                        timer.start(0)
                    export_raster(before_path, captured)
                    return
                before, before_info = raster(before_path)
                state["phase"] = "baseline_ready"
            if state["phase"] == "baseline_ready":
                if not guard():
                    return
                if stencil_baseline is not None and before_info["sha256"] != stencil_baseline["sha256"]:
                    raise PainterError("stencil_changed_layer_pixels", "Stencil input unexpectedly changed layer pixels; no transform completion is established.")
                current_parameters = {"brush": paint_resources.state(), "material": paint_resources.material_observation()} if stencil_parameters is not None else None
                if stencil_parameters is not None and stencil_parameters != current_parameters:
                    raise PainterError("stencil_changed_paint_settings", "Stencil input changed observed brush/material settings; no transform completion is established.",
                                       {"before": stencil_parameters, "after": current_parameters})
                if _stencil_only:
                    job.succeed({"uid": uid, "target": target, "viewport": viewport_name, "coordinate_space": "normalized_viewport",
                                 "raster_uid": raster_uid, "raster_scope": raster_scope,
                                 "raster_stack": ctx.refs.put(stack, "stack", stack.stack_id) if udim_stack is not None else None,
                                 "stencil_gestures": stencil_results, "channel_identifier": channel,
                                 "before": stencil_baseline, "after": before_info,
                                 "channel_pixels_unchanged": True, "observed_paint_settings_unchanged": True,
                                 "transform_readback_available": False,
                                 "result_state": "native_input_delivered_transform_requires_observation"})
                    return
                history_watch = history.Watch(tool, group=_skew is None)
                job.add_cleanup(history_watch.close)
                if _skew is not None:
                    rebake_watch = skew.RebakeWatch(ctx, _skew, job)
                    job.add_cleanup(rebake_watch.close)
                    rebake_watch.armed = True
                if clone_source is not None:
                    clone_key(True)
                    state["pressed"] = True
                    send(QEvent.Type.MouseButtonPress, clone_source)
                    release()
                    release_clone_key()
                state["phase"] = "drawing"
                state["index"] = 0
                state["pressed"] = True
                send(QEvent.Type.MouseButtonPress, points[0])
                if path_input or uv_calibration:
                    release()
                timer.start(interval)
            elif state["phase"] == "drawing":
                state["index"] += 1
                if state["index"] < len(points):
                    if path_input or uv_calibration:
                        state["pressed"] = True
                        send(QEvent.Type.MouseButtonPress, points[state["index"]])
                        release()
                    else:
                        send(QEvent.Type.MouseMove, points[state["index"]])
                    timer.start(interval)
                else:
                    release()
                    exit_path()
                    state["phase"] = "reading_result"
                    state["input_ended_at"] = time.monotonic()
                    timer.start(200)
            else:
                if (_skew is not None and args.get("require_rebake", True)
                        and rebake_watch.native_status is None and not rebake_watch.invalid
                        and time.monotonic() - state["input_ended_at"] < args.get("rebake_timeout_ms", 30000) / 1000):
                    # Painter can launch auto-rebake after the input/export queue
                    # becomes idle. Idle alone does not establish completion.
                    state["phase"] = "awaiting_native_rebake"
                    job.update(data={"uid": uid, "phase": state["phase"], "input_events_sent": state["sent"]})
                    timer.start(100)
                    return
                project.execute_when_not_busy(finish)
        except Exception as exc:
            release()
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                     {"uid": uid, "phase": state["phase"], "input_events_sent": state["sent"],
                      "stencil_gestures": stencil_results, "changes_may_remain": changes_may_remain(),
                      "diagnostic": getattr(exc, "data", None)})
        if job.state == "running":
            job.update(data={"uid": uid, "phase": state["phase"], "input_events_sent": state["sent"]})

    def cancel():
        timer.stop()
        release()
        exit_path()
        if uv_calibration:
            uv_coordinates.invalidate_calibration(ctx)
        job.finish("cancelled", {"uid": uid, "input_events_sent": state["sent"],
                                 "stencil_gestures": stencil_results, "changes_may_remain": changes_may_remain()})

    timer.timeout.connect(step)
    job.set_cancel(cancel)
    job.add_cleanup(timer.stop)
    job.add_cleanup(release)
    job.add_cleanup(exit_path)
    job.add_cleanup(release_clone_key)
    job.add_cleanup(timer.deleteLater)
    job.add_cleanup(temp.cleanup)
    if device is not None:
        job.add_cleanup(device.deleteLater)
    timer.start(0)
    return job.accepted({"uid": uid, "target": target, "viewport": viewport_name, "coordinate_space": coordinate_space,
                         "calibrate_uv_frame": uv_calibration,
                         "raster_uid": raster_uid, "raster_scope": raster_scope,
                         "channel_identifier": channel, "pressure": "explicit_samples" if device is not None else "mouse_default"})


def register(registry):
    handler_map = {
        "painter_paint_stroke": stroke,
        "painter_paint_status": status,
        "painter_paint_settings": settings,
        "painter_paint_resource": paint_resources.apply,
        "painter_skew_status": skew.status,
        "painter_skew_settings": skew.settings,
        "painter_skew_stroke": skew_stroke,
        "painter_stencil_input": stencil_input,
        "painter_uv_frame": lambda ctx, args: uv_coordinates.frame(ctx, args, _viewport("TextureViewer", "painter_uv_frame")),
        "painter_uv_calibrate": lambda ctx, args: uv_calibration.calibrate(ctx, args, _viewport("TextureViewer", "painter_uv_calibrate")),
        "painter_uv_navigate": lambda ctx, args: uv_navigation.navigate(ctx, args, _viewport("TextureViewer", "painter_uv_navigate")),
        "painter_paint_raster": paint_layer_raster.snapshot,
        "painter_paint_raster_history": paint_layer_history.perform,
        "painter_paint_raster_history_status": paint_layer_history.status,
        "painter_uv_mask_calibrate": lambda ctx, args: uv_mask_calibration.calibrate(ctx, args, _viewport("TextureViewer", "painter_uv_mask_calibrate")),
    }
    descriptor_names = [d["name"] for d in TOOLS]
    if len(descriptor_names) != len(set(descriptor_names)) or set(descriptor_names) != set(handler_map):
        raise ValueError("Painter paint tool/handler mismatch.")
    for descriptor in TOOLS:
        registry.add(descriptor, handler_map[descriptor["name"]])


def skew_stroke(ctx, args):
    ts, node = skew.target(ctx, args["texture_set"])
    payload = {k: v for k, v in args.items() if k not in {"texture_set", "expected_revision"}}
    payload.update(node=layers._snapshot(ctx, node, False)["ref"], viewport="3d", channel_identifier="blendingMask")
    return stroke(ctx, payload, _skew=ts)


def stencil_input(ctx, args):
    paint_target = paint_targets.from_args(ctx, args)
    if not paint_target.matches():
        raise PreconditionError("paint_layer_required", "Select the exact target layer's " + args.get("target", "content") + " first.")
    selected = [key for key, data in paint_controls.tools().items() if data.get("selected")]
    if len(selected) != 1 or selected[0].startswith("path_") or selected[0] == "polygon_fill":
        raise PreconditionError("paint_tool_unavailable", "Select an ordinary native brush tool before stencil input.")
    gesture = {key: args[key] for key in ("operation", "points", "snap90") if key in args}
    payload = {key: args[key] for key in ("node", "target", "viewport", "interval_ms", "channel_identifier") if key in args}
    payload.update(tool=selected[0], points=[[.5, .5]], stencil_gestures=[gesture])
    # Clone source is not needed: this path returns before sending any stroke.
    if selected[0].startswith("clone_"):
        payload["clone_source"] = [.5, .5]
    return stroke(ctx, payload, _stencil_only=True)


def status(ctx, args):
    result = {"tools": paint_controls.tools(), "mode": ctx.encode(painter_ui.get_current_mode())}
    try:
        result["uv_coordinate_mapping"] = uv_coordinates.observe(_viewport("TextureViewer"), include_image=args.get("uv_viewport_image", False))
    except PainterError as exc:
        result["uv_coordinate_mapping"] = {"available": False, "state": exc.code, "reason": str(exc),
                                           "viewport_observation_error": {"code": exc.code, "message": str(exc)}}
    result["uv_coordinate_mapping"]["session_calibration"] = uv_coordinates.calibration_status(ctx)
    result["uv_coordinate_mapping"]["affine_calibration"] = uv_affine.status(ctx)
    result["uv_coordinate_mapping"]["mask_affine_calibration"] = uv_affine.mask_status(ctx)
    mapping = result["uv_coordinate_mapping"]
    mapping["direct_native_transform_reader_available"] = False
    mapping["available"] = any(mapping[key]["available"] for key in ("session_calibration", "affine_calibration", "mask_affine_calibration"))
    if mapping["available"]:
        mapping["state"] = "measured_mapping_requires_route_guards"
        mapping["reason"] = "Native raster measurement exists; each route still checks its frame/input lifetime, viewport, stack, mesh and tiles. A direct arbitrary camera getter remains unavailable."
    result["resource_slots"] = {k: v for k, v in paint_resources.state().items() if k in paint_resources.SLOTS}
    if args.get("resource_slot_metadata", False):
        result["resource_slot_metadata"] = paint_resources.slot_metadata()
    result["observed_material_controls"] = paint_resources.material_observation()
    try:
        result["polygon_modes"] = paint_controls.polygon_modes()
    except PainterError:
        result["polygon_modes"] = None
    try:
        result["brush_settings"] = paint_controls.read()
    except PainterError as exc:
        result["brush_settings"] = None
        result["brush_settings_reason"] = str(exc)
    return result


def settings(ctx, args):
    if painter_ui.get_current_mode() != painter_ui.UIMode.Edition:
        raise PainterError("paint_mode_required", "Enter Edition mode before selecting a painting tool.")
    if QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PainterError("modal_dialog", "Resolve the host modal/popup before setting painting controls.")
    if not args.get("settings") and "tool" not in args and "polygon_mode" not in args and "mask_value" not in args:
        raise ValueError("Supply a tool, Polygon Fill mode, grayscale value and/or nonempty brush settings.")
    if "polygon_mode" in args and "tool" in args and args["tool"] != "polygon_fill":
        raise ValueError("polygon_mode is available only for the Polygon Fill tool.")
    if "mask_value" in args:
        if paint_targets.selected().part != "mask":
            raise PreconditionError("mask_selection_required", "Select a layer mask or a mask Paint effect before changing mask_value.")
    if "tool" in args:
        paint_controls.select(args["tool"])
    if args.get("settings"):
        paint_controls.apply(args["settings"])
    if "polygon_mode" in args:
        paint_controls.select_polygon_mode(args["polygon_mode"])
    if "mask_value" in args:
        paint_controls.mask_value(args["mask_value"])
    return status(ctx, {})
