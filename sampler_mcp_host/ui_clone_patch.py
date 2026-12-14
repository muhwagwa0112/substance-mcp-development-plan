"""Observed flat Clone brush input using public Qt events, never brush methods.

Installed resources in Adobe Substance 3D Sampler.exe:
:/qt/qml/Components/Viewer2D.qml:206-229,262-298 selects the native preset/tool.
:/qt/qml/TextureTools/Tools/ClonePatchTextureTool.qml:42-74 handles target/source.
:/qt/qml/TextureTools/Tools/PatchTextureTool.qml:92-99,144-171 binds preset/mask.
:/qt/qml/TextureTools/Tools/BrushWidget.qml:79-92,105-155,163-180 handles input.
:/qt/qml/Panels/PropertiesPanel.qml:175-180,626-658 identifies selected leaf.
Installed Resources/python/PySide6/QtTest.pyi:273-288 exposes QWindow gestures.

The dedicated observer handles this source-identified *unlabelled* MouseArea;
generic QtControls.capture deliberately continues rejecting unlabelled areas.
PointerDrag is not reused: its Painter QDrag gate/row-exit path is not a stroke.
"""
from dataclasses import dataclass
import math
import time

from sampler_mcp_contract.clone_brush import EXPECTED_STACK, POINT
from sampler_mcp_contract.clone_patch import EXPECTED_SETTINGS
from substance_mcp_common.errors import PreconditionError
from substance_mcp_common.validation import validate
from .clone_patch import ClonePatchService
from .native import enum_name
from .qt_controls import ControlRecord
from .tiling import TilingService
from .ui_export import bases


@dataclass
class CloneBrushRecord(ControlRecord):
    layer_token: str = ""
    document: str = ""
    extent: tuple = ()


class CloneBrushUIService:
    def __init__(self, adapter):
        self.a = adapter
        self.settings = ClonePatchService(adapter)

    @staticmethod
    def reject(message):
        raise PreconditionError("clone_brush_unconfirmed", message)

    @staticmethod
    def names(item):
        return {name.split("_QMLTYPE_")[0].split("_QML_")[0] for name in bases(item)}

    @staticmethod
    def stack(layer):
        return [{"name": item.name, "position": item.position, "type": enum_name(item.type),
                 "image_names": list(item.image_names), "presets": list(item.presets)}
                for item in sorted(layer.asset.native.get_layers(), key=lambda item: item.position)]

    def domain(self, ctx, layer, expected=None, expected_stack=None):
        self.a.ui.named.selected(ctx, layer.asset)
        self.a.refs.validate(layer, "sampler_layer")
        stack = self.stack(layer)
        if len(stack) > 256 or sum(item["name"] == layer.native.name for item in stack) != 1:
            self.reject("The native Clone Stamp leaf name must be unique in a bounded stack.")
        current = self.settings.values(ctx, self.settings.profile(layer))
        if expected_stack is not None and stack != expected_stack:
            self.reject("The native stack differs from expected_stack.")
        if expected is not None and not TilingService.matches(current, expected):
            self.reject("The full common Clone Stamp settings differ from expected_settings.")
        return current, stack

    def scene(self, window, leaf_name):
        """Downward visual observation; no private roles, texture/model getters."""
        from shiboken6 import isValid
        controls = self.a.ui.controls
        queue, retained, candidates, headings, count = [(window.contentItem(), ())], [], [], [], 0
        while queue:
            item, trail = queue.pop()
            count += 1
            if count > 8192 or len(trail) > 64:
                self.reject("The bounded brush/heading observation is incomplete.")
            if not isValid(item):
                self.reject("The visual tree changed while observing the brush.")
            retained.append(item)
            if not item.isVisible():
                continue
            names = self.names(item)
            lineage_names = [self.names(parent) for parent in trail]
            if ("QQuickLabel" in names and any("PropertiesPanel" in group for group in lineage_names)
                    and not any("RenderableAssetsTweaker" in group for group in lineage_names)
                    and len(trail) >= 4):
                shape = ("QQuickColumnLayout", "QQuickRowLayout", "QQuickItem", "QQuickLoader")
                if all(kind in group for kind, group in zip(shape, reversed(lineage_names[-4:]))):
                    headings.append(item.property("text"))
            if "QQuickMouseArea" in names and trail and "BrushWidget" in lineage_names[-1]:
                tools = [parent for parent, group in zip(trail, lineage_names)
                         if "ClonePatchTextureTool" in group and "PatchTextureTool" in group]
                providers = [parent for parent, group in zip(trail, lineage_names) if "TextureToolProvider" in group]
                viewers = [parent for parent, group in zip(trail, lineage_names) if "Viewer2D" in group]
                if len(tools) == len(providers) == len(viewers) == 1:
                    state = controls.state(item, "mouse_area")
                    if (state["enabled"] and state["effective_opacity"] > 0
                            and item.property("enabled") is True):
                        candidates.append((item, trail[-1], tools[0], providers[0], viewers[0], state, trail))
            queue.extend((child, (*trail, item)) for child in item.childItems())
        if headings != [leaf_name] or len(candidates) != 1:
            self.reject("Require one exact selected leaf heading and one visible ClonePatchTextureTool brush receiver; group selection is refused.")
        candidate = candidates[0]
        area, brush, tool, provider, viewer, state, trail = candidate
        if not controls.same_window(area.window(), window):
            self.reject("The observed brush belongs to a different window.")
        # BrushWidget.qml's flat preview fills exactly the normalized mask
        # rectangle. Spherical preview uses QQSphericalTextureViewer instead.
        previews, loaders = [], []
        for child in brush.childItems():
            if "QQuickLoader" in self.names(child):
                loaders.append(child)
                previews.extend(part for part in child.childItems()
                                if "QQTextureViewer" in self.names(part)
                                and "QQSphericalTextureViewer" not in self.names(part))
        if len(previews) != 1:
            self.reject("Require the flat BrushWidget QQTextureViewer, not a spherical or unavailable mask surface.")
        preview = previews[0]
        extent = self.extent(area)
        for other in (brush, preview):
            if any(abs(a - b) > .5 for a, b in zip(extent, self.extent(other))):
                self.reject("The mask receiver and flat image preview extents do not coincide.")
        # Keep only this receiver's ancestry/preview alive across requests.
        # The rest of the observed document UI is temporary observation data.
        return candidate, extent, (*trail, area, *loaders, preview)

    def extent(self, item):
        from PySide6.QtCore import QPointF
        points = [item.mapToScene(QPointF(x, y)) for x, y in
                  ((0, 0), (item.width(), 0), (0, item.height()), (item.width(), item.height()))]
        values = tuple(value for point in points for value in (point.x(), point.y()))
        if (not all(math.isfinite(value) for value in values) or item.width() < 2 or item.height() < 2
                or abs(points[1].y() - points[0].y()) > .01
                or abs(points[2].x() - points[0].x()) > .01
                or points[1].x() <= points[0].x() or points[2].y() <= points[0].y()
                or abs(points[3].x() - points[1].x()) > .01
                or abs(points[3].y() - points[2].y()) > .01):
            self.reject("The brush extent must be finite, flat and axis aligned.")
        return values

    def observe(self, ctx, args):
        from PySide6.QtCore import QCoreApplication, QThread
        from shiboken6 import getCppPointer
        app = QCoreApplication.instance()
        if app is None or QThread.currentThread() != app.thread():
            self.reject("Observe brush controls only on the native GUI thread.")
        layer = self.a.layers.resolve(ctx, args["layer"])
        settings, stack = self.domain(ctx, layer)
        window = self.a.ui.main_window()
        candidate, extent, retained = self.scene(window, layer.native.name)
        area, brush, tool, provider, viewer, state, trail = candidate
        if any(not math.isfinite(value) for value in state["geometry"]):
            self.reject("The observed brush has invalid geometry.")
        controls = self.a.ui.controls
        # A dedicated role prevents the generic activate/double-click tools
        # from using this unlabelled handle without the Clone domain guards.
        record = CloneBrushRecord(area, area.window(), "clone_brush", time.monotonic(), state,
            getCppPointer(area.window())[0], keepalive=retained,
            observed_ancestors=(("BrushWidget", brush), ("ClonePatchTextureTool", tool),
                                ("TextureToolProvider", provider), ("Viewer2D", viewer)),
            layer_token=layer.token, document=ctx.document_id, extent=extent)
        controls.validate(record)
        if len(controls.records) >= 512:
            _, (_, old_ref) = controls.records.popitem(last=False)
            ctx.refs.remove(old_ref)
        reference = ctx.refs.put(record, "sampler_qt_control")
        controls.records[reference["handle"]] = record, reference
        return {"control": reference, "expected_text": "", "expected_object_name": state["object_name"],
                "observed_state": state, "mask_extent_scene_corners": list(extent),
                "expected_settings": settings, "expected_stack": stack,
                "selected_leaf_name": layer.native.name, "lifetime_seconds": 120,
                "activation": "dedicated_clone_brush_stroke_only",
                "coordinates": "normalized_flat_mask_extent", **self.scope()}

    @staticmethod
    def scope(*, settings_readback=True, pointer_delivered=False):
        evidence_layers = {
            "settings_readback_verified": bool(settings_readback),
            "native_ui_commit_verified": False,
            "pointer_event_delivered": bool(pointer_delivered),
            "render_pixel_parity_verified": False,
            "save_reopen_verified": False,
        }
        return {"feature_result_verified": False, "mask_pixels_verified": False,
                "rendering_visibility_verified": False, "rendered_result_verified": False,
                "output_bindings_verified": False,
                "evidence_layers": evidence_layers,
                **evidence_layers,
                "saved_result_verified": False, "automatic_retry": False, "rollback_performed": False}

    def stroke(self, ctx, args):
        from PySide6.QtCore import QPointF, QTimer, Qt
        from PySide6.QtGui import QGuiApplication
        from .qt_input import qtest as _qtest
        QTest = _qtest()
        from shiboken6 import isValid
        validate(EXPECTED_SETTINGS, args["expected_settings"], "expected_settings")
        validate(EXPECTED_STACK, args["expected_stack"], "expected_stack")
        for key in ("start", "end"):
            validate(POINT, args[key], key)
        layer = self.a.layers.resolve(ctx, args["layer"])
        record = ctx.refs.resolve(args["control"], "sampler_qt_control")
        if (not isinstance(record, CloneBrushRecord) or record.layer_token != layer.token
                or record.document != ctx.document_id):
            self.reject("Use the dedicated clone_brush_observe control for this exact layer and document.")
        controls = self.a.ui.controls
        controls.validate(record)
        expected, stack = args["expected_settings"], args["expected_stack"]
        points = [tuple(a + (b - a) * i / 12 for a, b in zip(args["start"], args["end"]))
                  for i in range(13)]
        native_points = [record.native.mapToScene(QPointF(u * record.native.width(), v * record.native.height())).toPoint()
                         for u, v in points]
        if (native_points[-1] - native_points[0]).manhattanLength() < 2:
            self.reject("Choose distinct endpoints at least two window pixels apart.")
        state = {"pressed": False, "attempted": False, "moves": 0, "last": native_points[0],
                 "released": False, "release_error": None, "index": 0}
        deadline = time.monotonic() + 15

        def guard(*, held=False):
            if self.a._closed or ctx.document_id != record.document:
                self.reject("The brush owner or document changed.")
            if time.monotonic() > deadline:
                self.reject("The bounded stroke delivery timed out.")
            current = controls.validate(record, action=True)
            if (current["text"] != args["expected_text"]
                    or current["object_name"] != args["expected_object_name"]):
                self.reject("The observed brush identity changed.")
            self.domain(ctx, layer, expected, stack)
            candidate, extent, retained = self.scene(record.window, layer.native.name)
            if (not controls.same_window(candidate[0], record.native)
                    or any(abs(a - b) > .5 for a, b in zip(extent, record.extent))):
                self.reject("The selected flat brush surface or image extent changed.")
            for kind, captured in record.observed_ancestors:
                index = {"BrushWidget": 1, "ClonePatchTextureTool": 2,
                         "TextureToolProvider": 3, "Viewer2D": 4}[kind]
                if not controls.same_window(captured, candidate[index]):
                    self.reject("The native 2D provider/brush ancestry was replaced.")
            # Repeat the standard foreground/modal/identity/geometry guard
            # after the SDK and scene reads, immediately before delivery.
            current = controls.validate(record, action=True)
            if (QGuiApplication.queryKeyboardModifiers() != Qt.KeyboardModifier.NoModifier
                    or QGuiApplication.keyboardModifiers() != Qt.KeyboardModifier.NoModifier):
                self.reject("Release all modifiers; source selection and Shift strokes are not supported.")
            buttons = QGuiApplication.mouseButtons()
            allowed = (Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton) if held else (Qt.MouseButton.NoButton,)
            if buttons not in allowed:
                self.reject("Release other pointer input before the owned ordinary-left stroke.")
            grabber = record.window.mouseGrabberItem()
            if held and not controls.same_window(grabber, record.native):
                self.reject("The observed BrushWidget did not retain its Qt mouse grab.")
            if not held and grabber is not None:
                self.reject("Another Qt receiver already owns the mouse grab.")
            # Check the entire intended path before pressing, and again on
            # every event turn. Geometry is derived from the observed mask,
            # never from caller-supplied screen coordinates.
            for point in native_points:
                probe = {**current, "center": [point.x(), point.y()]}
                controls.require_hit(record, probe)

        guard()
        job = ctx.jobs.create("sampler_ui_clone_brush_stroke")
        job.start()

        def details():
            delivered = bool(state["released"] and state["moves"] == 12)
            return {**self.scope(settings_readback=True, pointer_delivered=delivered),
                    "verification_scope": "Qt_pointer_event_delivery_only",
                    "input_delivered": delivered,
                    "press_attempted": state["attempted"], "move_events_delivered": state["moves"],
                    "release_delivered": state["released"], "release_error": state["release_error"],
                    "start": args["start"], "end": args["end"],
                    "coordinates": "normalized_flat_mask_extent", "source_selection_performed": False}

        def cleanup():
            if state["pressed"]:
                state["pressed"] = False
                try:
                    # Release only our synthetic button on the original
                    # surviving receiver/window. Never target a new document.
                    if (self.a._closed or ctx.document_id != record.document or not isValid(record.native)
                            or not isValid(record.window)
                            or not controls.same_window(record.window.mouseGrabberItem(), record.native)):
                        raise RuntimeError("Original brush grab unavailable; owned release is unconfirmed.")
                    QTest.mouseRelease(record.window, Qt.MouseButton.LeftButton,
                                       Qt.KeyboardModifier.NoModifier, state["last"], 0)
                except Exception as exc:
                    state["release_error"] = str(exc)
                    raise

        def fail(exc, *, cancelled=False):
            try:
                cleanup()
            except Exception:
                pass
            terminal = "outcome_unknown" if state["attempted"] else "cancelled" if cancelled else "failed"
            job.finish(terminal, data=details(),
                       error={"code": getattr(exc, "code", "clone_brush_input_failed"), "message": str(exc)})

        def alive():
            if job.state != "running":
                return False
            ctx.sync_document(fingerprint=False)
            if job.state != "running":
                return False
            if self.a._closed or ctx.document_id != record.document:
                self.reject("The brush owner or document changed during delivery.")
            return True

        def readback():
            try:
                if not alive():
                    return
                self.domain(ctx, layer, expected, stack)
                candidate, extent, retained = self.scene(record.window, layer.native.name)
                if (not controls.same_window(candidate[0], record.native)
                        or any(abs(a - b) > .5 for a, b in zip(extent, record.extent))):
                    self.reject("The original brush receiver changed after release.")
                if controls.same_window(record.window.mouseGrabberItem(), record.native):
                    self.reject("The brush still owns a mouse grab after the release call.")
                job.succeed({**details(), "common_settings_unchanged": True,
                             "native_commit_required": None, "save_reopen_required": True})
            except Exception as exc:
                fail(exc)

        def tick():
            try:
                if not alive():
                    return
                guard(held=state["pressed"])
                if not state["attempted"]:
                    self.a.invalidate_project_assets("clone_brush_pointer_input")
                    state["attempted"] = state["pressed"] = True
                    QTest.mousePress(record.window, Qt.MouseButton.LeftButton,
                                     Qt.KeyboardModifier.NoModifier, native_points[0], 0)
                elif state["index"] < 12:
                    state["index"] += 1
                    state["last"] = native_points[state["index"]]
                    QTest.mouseMove(record.window, state["last"], 0)
                    state["moves"] += 1
                else:
                    # QTest processes events internally. Mark release ownership
                    # before entering it so reentrant cancellation/cleanup
                    # cannot deliver a duplicate release.
                    state["pressed"] = False
                    try:
                        QTest.mouseRelease(record.window, Qt.MouseButton.LeftButton,
                                           Qt.KeyboardModifier.NoModifier, state["last"], 0)
                    except Exception as exc:
                        state["release_error"] = str(exc)
                        raise
                    state["released"] = True
                    if job.state == "running":
                        QTimer.singleShot(200, self.a.callback(readback))
                    return
                if job.state == "running":
                    QTimer.singleShot(30, self.a.callback(tick))
            except Exception as exc:
                fail(exc)

        job.add_cleanup(cleanup)
        # Cancellation has an uncertain mask outcome after any press. It is
        # never advertised as rollback, even when the owned button is released.
        def cancel():
            fail(PreconditionError("clone_brush_cancelled", "Stroke stopped; any delivered mask input may remain."),
                 cancelled=True)
            return True
        job.set_cancel(cancel)
        self.a.defer(tick)
        return job.accepted({**self.scope(), "completion": "one_guarded_Qt_straight_stroke_then_public_readback",
                             "input_delivered": False, "automatic_retry": False})
