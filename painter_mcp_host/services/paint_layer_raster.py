"""Asynchronous, explicit layer/mask UDIM evidence from native export actions.

This never substitutes document compositing for an individual mask. Native
exports must contain every declared tile at its actual resolution; absent
files are not interpreted as blank pixels.
"""
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import time

import shiboken6
from PySide6.QtCore import QEvent, QMetaObject, QObject, QTimer, Qt
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QLineEdit, QProgressDialog, QWidget
from substance_painter import exception, layerstack, project, textureset, ui as painter_ui

from ..errors import PainterError, PreconditionError
from . import layer_export, output, paint_raster, paint_targets, ui, uv_coordinates
from .paint_quality import StrokeQualityContract, evaluate_stroke_quality
from .paint_raster import (
    DEFAULT_RASTER_MEMORY_BUDGET_BYTES,
    RasterTileSpec,
    SAMPLE_TYPE_BYTES,
    preflight_raster_memory_budget,
)


_ACTIONS = {"content": "채널을 파일로 내보내기", "mask": "파일로 마스크 내보내기"}


class PrivateStage:
    """Owned export files whose lifetime includes native save-slot return."""
    def __init__(self, prefix):
        self.prefix = prefix
        self.path = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
        self.closed = False

    def close(self, captures):
        if self.closed:
            return
        unresolved = [child for child in captures if native_return_unconfirmed(child)]
        if unresolved:
            # Closing a Python observer cannot cancel an already executing
            # native save slot. Retain its files instead of racing its writer.
            raise PainterError("paint_native_export_unsettled", "Native export return is unconfirmed; its private staging directory was retained.",
                               {"retained_stage_directory": str(self.path), "unconfirmed_exports": len(unresolved)})
        if (self.path.resolve() != self.path or self.path.is_symlink()
                or self.path.parent != Path(tempfile.gettempdir()).resolve()
                or not self.path.name.startswith(self.prefix)):
            raise PainterError("paint_stage_identity_changed", "The owned temporary export directory no longer matches its created absolute path.")
        shutil.rmtree(self.path)
        self.closed = True


def native_return_unconfirmed(capture):
    return ((capture.triggered and not capture.native_returned)
            or (capture.file_chosen and not capture.accept_returned))


def _parented_to(obj, root):
    # QWidget.isAncestorOf does not describe every parented top-level window.
    # The observed export QFileDialog's QObject parent is S4MainWindow.
    for _ in range(32):
        if obj is root:
            return True
        if obj is None:
            return False
        obj = obj.parent()
    return False


class _NativeCall:
    """A cancellable native Qt timer -> public native slot connection.

    The native slot is connected directly. Python preflight returns first;
    it does not wrap the modal-opening call. Stopping this timer prevents an
    invocation that has not started yet.
    """
    def __init__(self, receiver, signature, returned, *, preflight, failed):
        self.closed = False
        self.connection = None
        self.preflight, self.failed, self.returned = preflight, failed, returned
        self.timer = QTimer()
        self.timer.setSingleShot(True)
        try:
            slot = ui._public_slot(receiver, signature)
            signal_index = self.timer.metaObject().indexOfSignal("timeout()")
            if slot is None or signal_index < 0:
                raise PainterError("paint_layer_export_native_slot_unavailable", "The exact public native export slot is unavailable: " + signature)
            signal = self.timer.metaObject().method(signal_index)
            # This callback returns before the next, native connection runs.
            # On rejection disconnect that connection during this emission;
            # raising out of a Python Qt callback alone would not suppress it.
            self.timer.timeout.connect(self._before_call)
            self.connection = QObject.connect(self.timer, signal, receiver, slot, Qt.ConnectionType.DirectConnection)
            if not self.connection:
                raise PainterError("paint_layer_export_native_slot_unavailable", "Cannot connect the owned native timer to " + signature)
            # Qt invokes slots in connection order. Observe return only after
            # the native slot, not around a Python call to QAction.trigger().
            self.timer.timeout.connect(self._after_call)
        except Exception:
            self.close()
            raise

    def _before_call(self):
        if self.closed:
            return
        try:
            self.preflight()
        except Exception as exc:
            try:
                self.close()
            except Exception as cleanup:
                exc = PainterError(getattr(exc, "code", type(exc).__name__), str(exc),
                                   {"cause": getattr(exc, "data", None), "cleanup_error": str(cleanup)})
            self.failed(exc)

    def _after_call(self):
        if not self.closed:
            self.returned()

    def start(self):
        self.timer.start(0)

    def stop_pending(self):
        if not self.closed:
            self.timer.stop()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.timer.stop()
        try:
            if self.connection is not None:
                QObject.disconnect(self.connection)
        finally:
            self.timer.deleteLater()


class _InputWatch(QObject):
    def __init__(self, root, on_input=None):
        super().__init__()
        self.root, self.user_input, self.closed = root, False, False
        self.on_input, self.stop_error = on_input, None
        QApplication.instance().installEventFilter(self)

    def eventFilter(self, receiver, event):
        if not self.closed and event.spontaneous() and event.type() in {
                QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick, QEvent.Type.KeyPress,
                QEvent.Type.TabletPress, QEvent.Type.Wheel, QEvent.Type.NativeGesture, QEvent.Type.TouchBegin}:
            modal = QApplication.activeModalWidget()
            if (not shiboken6.isValid(self.root)
                    or isinstance(receiver, QWidget) and _parented_to(receiver, self.root)
                    or receiver is self.root.windowHandle()
                    or modal is not None and _parented_to(modal, self.root) and receiver is modal.windowHandle()):
                first_input = not self.user_input
                self.user_input = True
                if first_input and self.on_input is not None:
                    try:
                        self.on_input()
                    except Exception as exc:
                        self.stop_error = str(exc)
        return False

    def close(self):
        if not self.closed:
            self.closed = True
            QApplication.instance().removeEventFilter(self)
            self.deleteLater()


def build_tile_specs(tiles, *, sample_type="uint8", channels=4, color_role="unknown",
                     alpha="straight", native_channel=None) -> list[RasterTileSpec]:
    """Convert native tile snapshot dict into per-tile RasterTileSpec objects (P01)."""
    specs = []
    for udim, tile in sorted(tiles.items(), key=lambda kv: (kv[1]["u"], kv[1]["v"])):
        w, h = int(tile["resolution"][0]), int(tile["resolution"][1])
        specs.append(RasterTileSpec(
            tile_id=udim if udim is not None else "default",
            width=w, height=h, sample_type=sample_type, channels=channels,
            color_role=color_role, alpha=alpha,
            uv_tile=(tile["u"], tile["v"]),
            native_channel_name=native_channel,
        ))
    return specs


def prerequisites(target, resolution=None, native_channel=None, *,
                  require_uniform_resolution=False, sample_type="uint8", channels=4,
                  budget_bytes=DEFAULT_RASTER_MEMORY_BUDGET_BYTES, capabilities=None):
    owner = target.owner()
    tiles = layer_export._tile_snapshot(owner)
    if not owner.get_stack().material().has_uv_tiles():
        raise PreconditionError("paint_layer_export_udim_required", "This evidence route requires a UV-tile project.")
    for tile in tiles.values():
        w, h = tile["resolution"]
        if w <= 0 or w & (w - 1) or h <= 0 or h & (h - 1):
            raise PreconditionError("paint_layer_export_resolution_required",
                                    "Native layer export requires power-of-two tile dimensions.", {"native_tiles": tiles})
    if require_uniform_resolution and resolution is not None:
        if (resolution <= 0 or resolution & (resolution - 1)
                or any(tile["resolution"] != [resolution, resolution] for tile in tiles.values())):
            raise PreconditionError("paint_layer_export_resolution_required",
                                    "This fixed calibration route requires every native tile to match the requested uniform resolution.",
                                    {"native_tiles": tiles, "expected_resolution": resolution})
    specs = build_tile_specs(
        tiles, sample_type=sample_type, channels=channels,
        color_role="mask" if target.part == "mask" else "unknown",
        alpha="none" if channels == 1 else "straight",
        native_channel=native_channel,
    )
    preflight_raster_memory_budget(specs, budget_bytes=budget_bytes, capabilities=capabilities)
    if target.part == "content" and (not isinstance(native_channel, str) or not native_channel.strip()):
        raise PreconditionError("paint_native_channel_required", "Provide an exact native_channel_name observed in painter_layer_export; SDK channel aliases are not inferred.")
    if target.part == "mask" and native_channel is not None:
        raise ValueError("Mask export has exactly one native map and does not take native_channel_name.")
    if painter_ui.get_current_mode() != painter_ui.UIMode.Edition:
        raise PreconditionError("paint_layer_export_edition_required", "Per-layer/mask native export currently requires Edition mode; it is not Baking skew evidence.")
    return tiles


def map_identity(info):
    """Identity of an observed native map, excluding its pixel/file hashes (P01/P02)."""
    return (info["raster_uid"], info["raster_scope"], info["native_export_action"],
            info.get("encoding"),
            tuple((tile["udim"], tuple(tile["uv_tile"]), tile["native_channel_name"],
                   tile["width"], tile["height"],
                   tile.get("sample_type", "uint8"), tile.get("channels", 4),
                   tile.get("alpha", "straight")) for tile in info["tiles"]))


def require_same_maps(before_pixels, before, after_pixels, after):
    if map_identity(before) != map_identity(after):
        raise PainterError("paint_layer_export_map_changed", "Native raster UID, scope, action, map name, tile order, encoding, sample_type or dimensions changed between the stroke's exports.")
    expected = sum(
        tile["width"] * tile["height"] * tile.get("channels", 4) * SAMPLE_TYPE_BYTES.get(tile.get("sample_type", "uint8"), 1)
        for tile in before["tiles"]
    )
    if expected == 0 or len(before_pixels) != expected or len(after_pixels) != expected:
        raise PainterError("paint_layer_export_pixel_size_mismatch", "Both decoded native rasters must contain exactly the same complete canonical tile buffers before pixel differences can be counted.")


class Capture:
    """A child operation within one existing paint job, without a nested job."""
    def __init__(self, ctx, job, target, resolution, base_path, complete, fail, *, native_channel=None, interrupted=None, allow_cancelling=False):
        self.ctx, self.job, self.target = ctx, job, target
        self.active_states = {"running", "cancelling"} if allow_cancelling else {"running"}
        self.resolution, self.native_channel = resolution, native_channel
        self.tiles = prerequisites(target, resolution, native_channel)
        self.complete, self.fail = complete, fail
        self.root = ui._root()
        self.project_uuid = str(project.get_uuid())
        self.input_watch = None
        self.interrupted = lambda: bool(self.input_watch and self.input_watch.user_input) or bool(interrupted and interrupted())
        self.view, _ = ui._layer_view()
        self.base_path = Path(base_path)
        self.stage = self.base_path.parent / (self.base_path.stem + "-native")
        self.stage.mkdir()
        self.uid = target.owner_uid
        self.native_name = "node-" + str(self.uid) + ("_mask(.$udim).png" if target.part == "mask" else "_$srcMap(.$udim)")
        # Painter reuses an existing hidden QFileDialog. Attribute its new
        # visibility after this exact action, not allocation of a new object.
        self.before_widgets = {w for w in QApplication.topLevelWidgets() if w.isVisible()}
        self.dialog, self.save_dialog, self.action = None, None, None
        self.native_calls = []
        self.accept_dialog, self.accept_returned = None, False
        self.chosen_filter = None
        self.closed, self.file_chosen, self.native_returned = False, False, False
        self.triggered, self.error = False, None
        self.native_wait_reason, self.native_lock_observations = None, 0
        self.phase, self.deadline = "trigger", time.monotonic() + 30
        self.attribute = Qt.ApplicationAttribute.AA_DontUseNativeDialogs
        self.old_attribute = QApplication.testAttribute(self.attribute)
        self.timer = QTimer()
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._tick)

    def start(self):
        if QApplication.activeModalWidget() or QApplication.activePopupWidget():
            raise PreconditionError("paint_layer_export_dialog_open", "Resolve the current dialog before native raster capture.")
        self.input_watch = _InputWatch(self.root, self._stop_pending_calls)
        self.timer.start(0)

    def _stop_pending_calls(self):
        failures = []
        for call in self.native_calls:
            try:
                call.stop_pending()
            except Exception as exc:
                failures.append(str(exc))
        if failures:
            raise PainterError("paint_layer_export_pending_stop_failed", "An owned native timer could not be stopped.", {"errors": failures})

    def _passive_guard(self):
        if self.closed or self.job.state not in self.active_states:
            raise PainterError("paint_layer_export_stopped", "The native raster job is no longer running; no pending native call may start.")
        if time.monotonic() >= self.deadline:
            raise PainterError("paint_layer_export_timeout", "Native per-layer/mask export exceeded its 30-second observation deadline.")
        if self.ctx.document_id != self.job.document or not project.is_open():
            raise PainterError("paint_layer_export_document_changed", "Document changed during native layer/mask capture.")
        if self.interrupted():
            raise PainterError("paint_layer_export_interrupted", "User input interrupted the native raster capture.",
                               {"native_call_stop_error": self.input_watch.stop_error if self.input_watch is not None else None})
        if not shiboken6.isValid(self.root) or not shiboken6.isValid(self.view) or not self.view.isVisible():
            raise PainterError("paint_layer_export_context_changed", "The native export window or layer view disappeared.")

    def _guard(self, *, owner_selected=True):
        self._passive_guard()
        if str(project.get_uuid()) != self.project_uuid:
            raise PainterError("paint_layer_export_document_changed", "The actual native project changed during layer/mask capture.")
        if (painter_ui.get_current_mode() != painter_ui.UIMode.Edition
                or textureset.get_active_stack().stack_id != self.target.stack.stack_id
                or layer_export._tile_snapshot(self.target.owner()) != self.tiles):
            raise PainterError("paint_layer_export_context_changed", "Native view, stack, tile identities or resolutions changed.")
        if owner_selected and ([node.uid() for node in layerstack.get_selected_nodes(self.target.stack)] != [self.uid]
                or layerstack.get_selection_type(self.target.owner()) != self.target.selection_type):
            raise PainterError("paint_layer_export_selection_changed", "The exact export owner UID/Content/Mask selection changed.")
        if not owner_selected and not self.target.matches():
            raise PainterError("paint_layer_export_selection_changed", "The exact requested paint/effect UID and selection part changed before export preparation.")

    def _idle_guard(self):
        # Export acceptance starts a native project lock. Both slot returns and
        # is_busy:false must precede content getters; a native lock may outlast
        # the reported busy state briefly. Retry only this exact observed read
        # failure within the original deadline, never the action or acceptance.
        if not self.native_returned or not self.accept_returned or project.is_busy():
            self.native_wait_reason = "native_export_pending"
            self.timer.start(100)
            return False
        try:
            self._guard()
        except exception.ProjectError as exc:
            if str(exc) != "The project is locked.":
                raise
            self.native_lock_observations += 1
            self.native_wait_reason = "native_project_locked"
            self.timer.start(100)
            return False
        self.native_wait_reason = None
        return True

    def _trigger(self):
        self._guard(owner_selected=False)
        if QApplication.activeModalWidget() or QApplication.activePopupWidget():
            raise PainterError("paint_layer_export_dialog_open", "A dialog or popup appeared before native export preparation.")
        if not uv_coordinates._foreground(self.root):
            raise PainterError("paint_layer_export_foreground_changed", "Painter is no longer the actual foreground; no export action was triggered.")
        if self.target.effect:
            owner = self.target.owner()
            layerstack.set_selected_nodes([owner])
            layerstack.set_selection_type(owner, self.target.selection_type)
        self._guard()
        if ui._public_slot(self.view, ui._LAYER_UPDATE_SLOT) is None or not QMetaObject.invokeMethod(
                self.view, "updateContextMenuActions", Qt.ConnectionType.DirectConnection):
            raise PainterError("paint_layer_export_slot_unavailable", "The observed public native action refresh is unavailable.")
        matches = [a for a in self.view.actions() if a.text() == _ACTIONS[self.target.part]
                   and not a.shortcut().toString() and a.isEnabled()]
        if len(matches) != 1:
            raise PainterError("paint_layer_export_action_unavailable", "Expected the uniquely observed attached native layer/mask export action.", {"text": _ACTIONS[self.target.part], "matches": len(matches)})
        self.action = matches[0]
        QApplication.setAttribute(self.attribute, True)
        self.phase = "observe"
        self.timer.start(50)  # QFileDialog.exec can run a nested native event loop.
        call = _NativeCall(self.action, "trigger()", self._trigger_returned,
                           preflight=self._trigger_preflight, failed=self._failed)
        self.native_calls.append(call)
        call.start()

    def _trigger_preflight(self):
        self._guard()
        if (self.phase != "observe" or self.triggered
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()
                or not uv_coordinates._foreground(self.root)):
            raise PainterError("paint_layer_export_trigger_context_changed", "The exact foreground export context changed before the queued native action; no export action was sent.")
        matches = [a for a in self.view.actions() if a.text() == _ACTIONS[self.target.part]
                   and not a.shortcut().toString() and a.isEnabled()]
        if len(matches) != 1 or matches[0] is not self.action:
            raise PainterError("paint_layer_export_action_changed", "The exact attached export action was replaced or disabled before its native call.")
        self.triggered = True

    def _trigger_returned(self):
        self.native_returned = True
        if not self.closed:
            self.timer.start(50)

    def _owned_dialog(self):
        candidates = [w for w in QApplication.topLevelWidgets() if w not in self.before_widgets
                      and w.isVisible() and _parented_to(w, self.root)]
        modal = QApplication.activeModalWidget()
        if modal is not None and modal not in candidates:
            parent = modal.parent()
            raise PainterError("paint_layer_export_foreign_dialog", "An unattributed modal interrupted export; it was not accepted.",
                               {"class": modal.metaObject().className(), "object_name": modal.objectName(),
                                "parent_class": parent.metaObject().className() if parent is not None else None,
                                "parented_to_root": _parented_to(modal, self.root),
                                "visible_before_action": modal in self.before_widgets})
        return modal if modal is not None else candidates[0] if len(candidates) == 1 else None

    def _save_profile(self, dialog):
        if dialog is None or not shiboken6.isValid(dialog):
            raise PainterError("paint_layer_export_dialog_changed", "The attributable export dialog disappeared.")
        if (not isinstance(dialog, QFileDialog) or dialog.objectName() != "QFileDialog"
                or dialog.acceptMode() != QFileDialog.AcceptMode.AcceptSave
                or dialog.fileMode() != QFileDialog.FileMode.AnyFile
                or dialog.windowTitle() != "채널 내보내기"):
            raise PainterError("paint_layer_export_dialog_unestablished", "The attributable export dialog has no established save-file profile.",
                               {"class": dialog.metaObject().className(), "title": dialog.windowTitle(), "controls": layer_export._controls(dialog)})

    def _choose_file(self, dialog):
        self._save_profile(dialog)
        # Only a save dialog whose exact public profile was checked is an
        # owned cleanup target. An unknown newly visible modal stays untouched.
        self.save_dialog = dialog
        QApplication.setAttribute(self.attribute, self.old_attribute)
        if self.target.part == "mask":
            png_filters = [name for name in dialog.nameFilters() if "(*.png)" in name.lower()]
            if len(png_filters) != 1:
                raise PainterError("paint_mask_export_format_unestablished", "The native mask dialog must expose one explicit PNG filter.", {"filters": dialog.nameFilters()})
            dialog.selectNameFilter(png_filters[0])
        self.chosen_filter = dialog.selectedNameFilter()
        dialog.setDirectory(str(self.stage))
        dialog.selectFile(self.native_name)
        self.phase = "accept"
        self.timer.start(100)

    def _accept(self):
        self._guard()
        dialog = self.dialog
        if dialog is None or dialog is not self.save_dialog or not shiboken6.isValid(dialog) or not dialog.isVisible():
            raise PainterError("paint_layer_export_dialog_changed", "The owned export dialog disappeared.")
        self._save_profile(dialog)
        foreground = uv_coordinates._window_api().GetForegroundWindow()
        if foreground not in {int(self.root.winId()), int(dialog.winId())}:
            raise PainterError("paint_layer_export_foreground_changed", "The exact Painter root or attributable export dialog must remain the actual foreground before export acceptance.")
        editors = dialog.findChildren(QLineEdit, "fileNameEdit")
        if len(editors) != 1 or not editors[0].isEnabled():
            raise PainterError("paint_layer_export_filename_unavailable", "The native filename editor is unavailable.")
        editors[0].setText(self.native_name)
        files = dialog.selectedFiles()
        if len(files) != 1 or Path(files[0]).resolve() != (self.stage / self.native_name).resolve():
            raise PainterError("paint_layer_export_path_mismatch", "The native dialog did not select the unique private path.")
        call = _NativeCall(dialog, "accept()", self._accept_returned,
                           preflight=self._accept_preflight, failed=self._failed)
        self.native_calls.append(call)
        self.phase = "accept_queued"
        self.accept_dialog = dialog
        call.start()
        self.timer.start(50)

    def _accept_preflight(self):
        self._guard()
        dialog = self.accept_dialog
        if (self.phase != "accept_queued" or self.file_chosen
                or dialog is None or dialog is not self.save_dialog or not shiboken6.isValid(dialog)
                or not dialog.isVisible() or QApplication.activeModalWidget() is not dialog
                or QApplication.activePopupWidget() or self._owned_dialog() is not dialog):
            raise PainterError("paint_layer_export_accept_context_changed", "The exact owned save dialog changed before its queued native accept call; no save acceptance was sent.")
        self._save_profile(dialog)
        foreground = uv_coordinates._window_api().GetForegroundWindow()
        if foreground not in {int(self.root.winId()), int(dialog.winId())}:
            raise PainterError("paint_layer_export_foreground_changed", "Painter or its exact owned save dialog lost foreground before the queued native accept call.")
        files = dialog.selectedFiles()
        editors = dialog.findChildren(QLineEdit, "fileNameEdit")
        if (len(editors) != 1 or not editors[0].isEnabled() or editors[0].text() != self.native_name
                or len(files) != 1 or Path(files[0]).resolve() != (self.stage / self.native_name).resolve()
                or dialog.selectedNameFilter() != self.chosen_filter):
            raise PainterError("paint_layer_export_path_mismatch", "The private export filename, path or format changed before the queued native accept call.")
        self.file_chosen = True

    def _accept_returned(self):
        self.accept_returned = True

    def _result(self):
        records = layer_export._inventory(self.stage, self.uid, self.tiles)
        if self.target.part == "mask":
            channels = {r["native_channel_name"] for r in records}
            if len(channels) != 1:
                raise PainterError("paint_mask_export_ambiguous", "The explicit mask export did not produce exactly one native map per tile.")
            chosen = records
        else:
            chosen = [r for r in records if r["native_channel_name"] == self.native_channel]
        if ({r["udim"] for r in chosen} != set(self.tiles) or len(chosen) != len(self.tiles)
                or any(r["format"] != "png" or not r["pixels_decoded"] for r in chosen)):
            raise PainterError("paint_layer_export_png_tiles_missing", "The requested native map must provide a decoded PNG for every exact native tile; unreported channels and blank tiles are not inferred.",
                               {"native_channel_name": self.native_channel, "actual_maps": [{"channel": r["native_channel_name"], "udim": r["udim"], "format": r["format"]} for r in records]})
        pixels, tiles = [], []
        for record in sorted(chosen, key=lambda r: (r["uv_tile"][0], r["uv_tile"][1])):
            native_res = self.tiles[record["udim"]]["resolution"]
            raw, tile_info = paint_raster._decode(record["source"], tuple(native_res))
            pixels.append(raw)
            tiles.append({"udim": record["udim"], "uv_tile": record["uv_tile"],
                          "native_channel_name": record["native_channel_name"], **tile_info})
        identity = [{k: tile[k] for k in ("udim", "uv_tile", "native_channel_name", "sha256",
                                          "width", "height", "sample_type", "channels", "alpha")}
                    for tile in tiles]
        scope = ("composed_layer_" if self.target.effect else "layer_") + ("mask" if self.target.part == "mask" else "channel")
        first = tiles[0]
        uniform_dims = len({(t["width"], t["height"]) for t in tiles}) == 1
        info = {"sha256": hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                "width": first["width"] if uniform_dims else None,
                "height": first["height"] if uniform_dims else None,
                "mixed_tile_resolutions": not uniform_dims,
                "tiles": tiles, "raster_scope": scope,
                "raster_uid": self.uid, "native_export_action": _ACTIONS[self.target.part],
                "encoding": first["encoding"], "sample_type": first["sample_type"],
                "channels": first["channels"], "alpha": first["alpha"],
                "file_bytes": sum(t["file_bytes"] for t in tiles),
                "channel_identifier_correlated": self.target.part == "mask", "blank_tiles_inferred": False}
        # Keep decoded outputs at the existing paint/history publication paths.
        for record in chosen:
            tile_path = paint_raster.paths(self.base_path, [tuple(record["uv_tile"])])[0]
            with tile_path.open("xb") as destination:
                layer_export._copy_native(record, destination)
            if layer_export._sha256(tile_path, record["bytes"]) != record["sha256"]:
                raise PainterError("paint_layer_export_copy_mismatch", "Published evidence differs from the native map.")
        return b"".join(pixels), info

    def _tick(self):
        if self.closed or self.job.state not in self.active_states:
            return
        try:
            self._passive_guard()
            if self.phase == "trigger":
                self._trigger()
                return
            if self.phase == "accept":
                self._accept()
                return
            self.dialog = self._owned_dialog()
            if self.phase == "accept_queued" and self.dialog is self.accept_dialog:
                if self.accept_returned:
                    raise PainterError("paint_layer_export_accept_unconfirmed", "The owned native save slot returned while its dialog remained visible; no export completion is established.")
                self.timer.start(50)
                return
            if self.phase == "accept_queued":
                if not self.file_chosen:
                    raise PainterError("paint_layer_export_dialog_changed", "The owned save dialog disappeared before its queued acceptance; no acceptance is repeated.")
                self.phase = "observe"
            if self.dialog is not None:
                if self.file_chosen and isinstance(self.dialog, QProgressDialog):
                    if self.dialog.wasCanceled():
                        raise PainterError("paint_layer_export_cancelled", "Native raster export was cancelled.")
                elif not self.file_chosen:
                    self._guard()
                    self._choose_file(self.dialog)
                    return
                else:
                    raise PainterError("paint_layer_export_dialog_unestablished", "Unexpected owned dialog appeared during export.", {"class": self.dialog.metaObject().className(), "title": self.dialog.windowTitle()})
            elif self.file_chosen and self._idle_guard() and next(self.stage.iterdir(), None) is not None:
                if not uv_coordinates._foreground(self.root):
                    raise PainterError("paint_layer_export_foreground_changed", "Painter lost the actual foreground before native export completion.")
                result = self._result()
                self.target.select()
                if not self.target.matches():
                    raise PainterError("paint_layer_export_restore_failed", "The exact original paint/effect UID and selection part were not restored.")
                self.close()
                self.complete(*result)
                return
            self.timer.start(50)
        except Exception as exc:
            self._failed(exc)

    def _failed(self, exc):
        cleanup_error = None
        try:
            self.close()
        except Exception as cleanup:
            cleanup_error = {"message": str(cleanup), "data": getattr(cleanup, "data", None)}
        exc = PainterError(getattr(exc, "code", type(exc).__name__), str(exc),
                           {"cause": getattr(exc, "data", None), "cleanup_error": cleanup_error,
                            "phase": self.phase, "native_export_action_attempted": self.triggered,
                            "native_save_accept_attempted": self.file_chosen,
                            "native_export_action_returned": self.native_returned,
                            "native_save_accept_returned": self.accept_returned,
                            "native_wait_reason": self.native_wait_reason,
                            "native_lock_observations": self.native_lock_observations,
                            "owned_save_dialog_visible": bool(self.save_dialog is not None
                                and shiboken6.isValid(self.save_dialog) and self.save_dialog.isVisible()),
                            "modal_remaining": QApplication.activeModalWidget() is not None})
        self.fail(exc)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.timer.stop()
        failures = []
        for call in self.native_calls:
            try:
                call.close()
            except Exception as exc:
                failures.append(str(exc))
        try:
            QApplication.setAttribute(self.attribute, self.old_attribute)
            interrupted = self.interrupted()
            if self.save_dialog is None and self.triggered and not interrupted:
                try:
                    candidate = self._owned_dialog()
                    if candidate is not None:
                        self._save_profile(candidate)
                        self.save_dialog = candidate
                except PainterError:
                    pass  # Unknown or foreign modals are never cleanup targets.
            # A generic root-parented error/progress dialog has no established
            # ownership profile. Do not reject it or the save dialog under it.
            owned = []
            for dialog in (self.save_dialog, self.accept_dialog):
                if (dialog is not None and dialog not in owned and shiboken6.isValid(dialog)
                        and dialog not in self.before_widgets and _parented_to(dialog, self.root)):
                    owned.append(dialog)
            modal = QApplication.activeModalWidget()
            same_document = False
            try:
                same_document = (self.ctx.document_id == self.job.document and project.is_open()
                                 and str(project.get_uuid()) == self.project_uuid)
            except Exception as exc:
                failures.append(str(exc))
            if not interrupted and same_document and (modal is None or modal in owned):
                for dialog in owned:
                    try:
                        if dialog.isVisible():
                            dialog.reject() if isinstance(dialog, QDialog) else dialog.close()
                    except Exception as exc:
                        failures.append(str(exc))
            if (not interrupted and same_document
                    and QApplication.activeModalWidget() is None
                    and textureset.get_active_stack().stack_id == self.target.stack.stack_id
                    and [n.uid() for n in layerstack.get_selected_nodes(self.target.stack)] == [self.uid]
                    and not self.target.matches()):
                self.target.select()
        finally:
            try:
                if self.input_watch is not None:
                    self.input_watch.close()
            finally:
                self.timer.deleteLater()
        if failures:
            raise PainterError("paint_layer_export_cleanup_failed", "Owned native raster cleanup did not fully complete.", {"errors": failures})


def snapshot(ctx, args):
    """Expose the same exact native raster route without sending a stroke."""
    target = paint_targets.from_args(ctx, args)
    if (not uv_coordinates._foreground(ui._root()) or QApplication.activeModalWidget()
            or QApplication.activePopupWidget()):
        raise PreconditionError("paint_layer_export_foreground_required", "Painter must already be foreground without a modal/popup; this route never activates it.")
    if not target.matches():
        raise PreconditionError("paint_layer_export_selection_required", "Select the exact requested painting target and Content/Mask part first.")
    resolution = args.get("evidence_resolution", 512)
    tiles = prerequisites(target, resolution, args.get("native_channel_name"))
    coordinates = [(tile["u"], tile["v"]) for tile in sorted(tiles.values(), key=lambda t: (t["u"], t["v"]))]
    path = Path(output._path(args["result_path"])) if "result_path" in args else None
    if path is not None and (path.suffix.lower() != ".png" or path.is_dir()):
        raise ValueError("result_path must be an absolute PNG naming base.")
    destinations = paint_raster.paths(path, coordinates) if path else []
    if any(p.is_dir() or p.exists() and not args.get("overwrite", False) for p in destinations):
        raise PreconditionError("file_exists", "Generated paths must name files; existing files require explicit overwrite.")
    private = tempfile.TemporaryDirectory(prefix="painter-mcp-native-raster-")
    try:
        job = ctx.jobs.create("paint_layer_raster", operation="painter_paint_raster")
    except Exception:
        private.cleanup()
        raise
    job.start()
    base = Path(private.name) / "raster.png"
    state = {"files": [], "publication_paths": []}

    def failed(exc):
        restored, restore_error = False, None
        if ctx.document_id == job.document and project.is_open():
            try:
                restored = target.matches()
            except Exception as restore:
                restore_error = str(restore)
        job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                 {"uid": target.uid, "raster_uid": target.owner_uid, "stroke_input_events_sent": 0,
                  "diagnostic": getattr(exc, "data", None), "files": state["files"],
                  "selection_restored": restored, "selection_readback_error": restore_error,
                  "partial_outputs_may_remain": bool(state["publication_paths"]),
                  "publication_paths": state["publication_paths"]})

    def complete(_pixels, info):
        try:
            if job.state != "running":
                return
            if path:
                path.parent.mkdir(parents=True, exist_ok=True)
                for source, destination in zip(paint_raster.paths(base, coordinates), destinations):
                    # Decode/hash equality is already established by Capture;
                    # publication additionally preserves exact native bytes.
                    size = source.stat().st_size
                    digest = layer_export._sha256(source, size)
                    record = {"source": source, "bytes": size, "sha256": digest,
                              "_source_signature": layer_export._file_signature(source.lstat())}
                    state["publication_paths"].append(str(destination))
                    if args.get("overwrite", False):
                        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".painter-mcp-raster-", delete=False) as handle:
                            temporary = Path(handle.name)
                            try:
                                layer_export._copy_native(record, handle)
                            except Exception:
                                handle.close()
                                temporary.unlink()
                                raise
                        try:
                            temporary.replace(destination)
                        finally:
                            temporary.unlink(missing_ok=True)
                    else:
                        with destination.open("xb") as handle:
                            layer_export._copy_native(record, handle)
                    if layer_export._sha256(destination, size) != digest:
                        raise PainterError("paint_layer_export_copy_mismatch", "Published PNG differs from its native raster.")
                    state["files"].append(output._file(destination))
            job.succeed({"uid": target.uid, "raster_uid": target.owner_uid, "target": target.part,
                         "raster_scope": info["raster_scope"], "raster": info, "files": state["files"],
                         "stroke_input_events_sent": 0, "selection_restored": target.matches(),
                         "blank_tiles_inferred": False})
        except Exception as exc:
            failed(exc)

    try:
        capture = Capture(ctx, job, target, resolution, base, complete, failed,
                          native_channel=args.get("native_channel_name"))
        job.add_cleanup(capture.close)
        job.add_cleanup(private.cleanup)
        job.set_cancel(lambda: job.finish("cancelled", {"uid": target.uid, "stroke_input_events_sent": 0,
                                                       "files": state["files"], "selection_changes_may_remain": True}))
        capture.start()
    except Exception as exc:
        private.cleanup()
        failed(exc)
    return job.accepted({"uid": target.uid, "target": target.part, "stroke_input_events_sent": 0})
