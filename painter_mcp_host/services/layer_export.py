"""Native layer export with explicit dialog and output evidence."""
import time
import os
import tempfile
import re
import hashlib
import stat
from pathlib import Path
import shiboken6
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QImageReader
from PySide6.QtWidgets import QApplication, QWidget, QDialog, QComboBox, QLineEdit, QAbstractButton, QFileDialog, QProgressDialog
from substance_painter import layerstack, project
from painter_mcp_contract.layer_export import TOOLS
from ..errors import PainterError, PreconditionError
from . import ui, output, history
from . import layer_export_image_headers as image_headers


def _tile_snapshot(node):
    material = node.get_stack().material()
    if material.has_uv_tiles():
        tiles = {}
        for tile in material.all_uv_tiles():
            udim = 1001 + tile.u + 10 * tile.v
            if tile.u not in range(10) or tile.v < 0 or udim in tiles:
                raise PainterError("layer_export_tile_mismatch", "Declared UV tiles have invalid or duplicate UDIM coordinates.")
            resolution = tile.get_resolution()
            tiles[udim] = {"u": tile.u, "v": tile.v, "resolution": [resolution.width, resolution.height]}
    else:
        resolution = material.get_resolution()
        tiles = {None: {"u": 0, "v": 0, "resolution": [resolution.width, resolution.height]}}
    if not tiles or len(tiles) > image_headers.MAX_EXPORT_FILES:
        raise PainterError("layer_export_size_limit", "Declared tile count is empty or exceeds the export file limit.")
    for tile in tiles.values():
        image_headers.check_dimensions(*tile["resolution"])
    return tiles


def _file_signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _sha256(path, expected_size):
    digest, count = hashlib.sha256(), 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            count += len(block)
            if count > expected_size:
                raise PainterError("layer_export_output_changed", "Image size changed during export inspection or publication.")
            digest.update(block)
    if count != expected_size:
        raise PainterError("layer_export_output_changed", "Image size changed during export inspection or publication.")
    return digest.hexdigest()


def _copy_native(item, handle):
    digest, count = hashlib.sha256(), 0
    with item["source"].open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            count += len(block)
            if count > item["bytes"]:
                raise PainterError("layer_export_output_changed", "Native output grew during publication.")
            handle.write(block)
            digest.update(block)
    if (count != item["bytes"] or digest.hexdigest() != item["sha256"]
            or _file_signature(item["source"].lstat()) != item["_source_signature"]):
        raise PainterError("layer_export_copy_mismatch", "Native output changed during publication.")


def _image_info(file, format_name, expected, file_size):
    try:
        info = (image_headers.png_header(file) if format_name == "png"
                else image_headers.exr_header(file, file_size))
    except ValueError as exc:
        raise PainterError("layer_export_output_invalid", str(exc), {"name": file.name}) from exc
    except PainterError as exc:
        raise PainterError(exc.code, str(exc), {"name": file.name, **(exc.data or {})}) from exc
    if [info["width"], info["height"]] != expected:
        raise PainterError("layer_export_output_invalid", "The native image header differs from its tile's declared resolution.",
                           {"name": file.name, "expected": expected, "actual": [info["width"], info["height"]]})
    reader = QImageReader(str(file))
    detected = bytes(reader.format()).decode("ascii", errors="replace").lower()
    if detected and detected not in (("png",) if format_name == "png" else ("exr", "openexr")):
        raise PainterError("layer_export_format_mismatch", "Qt detected a format different from the native extension/header.",
                           {"name": file.name, "detected": detected})
    size = reader.size()
    if size.isValid():
        image_headers.check_dimensions(size.width(), size.height())
        if [size.width(), size.height()] != expected:
            raise PainterError("layer_export_output_invalid", "Qt image dimensions differ from the declared native tile.", {"name": file.name})
    image = reader.read()
    decoded = not image.isNull()
    info.update(pixels_decoded=decoded, validation="qt_decoded" if decoded else "exr_header_and_chunk_bounds",
                qt_decode={"decoded": decoded, "detected_format": detected or None})
    if decoded:
        if [image.width(), image.height()] != expected:
            raise PainterError("layer_export_output_invalid", "Decoded image differs from its tile's declared resolution.", {"name": file.name})
        info["qt_decode"]["has_alpha"] = image.hasAlphaChannel()
        if format_name == "png":
            info.update(has_alpha=image.hasAlphaChannel(), alpha_source="qt_decoded_image")
        else:
            info["exr"]["pixel_payload_verified"] = True
    else:
        info["qt_decode"].update(error=str(reader.error()), error_string=reader.errorString(),
                                 reason="Qt could not decode this EXR; only its header and chunk bounds were checked.")
        if format_name == "png":
            raise PainterError("layer_export_output_invalid", "The native PNG is undecodable.",
                               {"name": file.name, "qt_error": reader.errorString()})
    return info


def _inventory(stage, uid, tiles):
    pattern = re.compile(r"node-" + re.escape(str(uid)) + r"_([^<>:\"/\\|?*\x00-\x1f]+?)(?:\.([0-9]{4,}))?\.((?i:png|exr))")
    records, candidates = [], []
    channels, channel_names, filenames, file_ids = {}, {}, set(), set()
    total_bytes = 0
    for file in stage.iterdir():
        if len(candidates) >= image_headers.MAX_EXPORT_FILES:
            raise PainterError("layer_export_size_limit", "Native export exceeds 4096 files.")
        file_stat = file.lstat()
        if (not stat.S_ISREG(file_stat.st_mode) or file.is_symlink()
                or getattr(file_stat, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise PainterError("layer_export_output_unexpected", "The native exporter created an unexpected directory, link or special file.", {"name": file.name})
        match = pattern.fullmatch(file.name)
        if match is None:
            raise PainterError("layer_export_output_unexpected", "The native output filename does not match the observed channel/UDIM profile.", {"name": file.name})
        channel = match[1]
        tile = int(match[2]) if match[2] else None
        if channel.strip() != channel or channel.endswith(".") or (match[2] and str(tile) != match[2]):
            raise PainterError("layer_export_output_unexpected", "Native channel/UDIM naming is ambiguous.", {"name": file.name})
        channel_key = channel.casefold()
        if (tile not in tiles or tile in channels.setdefault(channel_key, set())
                or channel_names.setdefault(channel_key, channel) != channel):
            raise PainterError("layer_export_tile_mismatch", "Native output has an unexpected or duplicate UV tile.", {"name": file.name})
        file_id = (file_stat.st_dev, file_stat.st_ino)
        if file.name.casefold() in filenames or (file_stat.st_ino and file_id in file_ids):
            raise PainterError("layer_export_output_unexpected", "Native output contains a duplicate filename or file identity.", {"name": file.name})
        filenames.add(file.name.casefold())
        file_ids.add(file_id)
        total_bytes += file_stat.st_size
        if not 0 < file_stat.st_size <= image_headers.MAX_FILE_BYTES or total_bytes > image_headers.MAX_EXPORT_BYTES:
            raise PainterError("layer_export_size_limit", "Native output is empty or exceeds 1 GiB per file / 4 GiB per export.", {"name": file.name})
        channels[channel_key].add(tile)
        candidates.append((file, channel, tile, match[3].lower(), file_stat))
    if not candidates:
        raise PainterError("layer_export_outputs_missing", "The native exporter returned without PNG/EXR outputs; no blank raster is established.")
    if any(actual != set(tiles) for actual in channels.values()):
        raise PainterError("layer_export_tiles_missing", "A reported native channel lacks a declared UV tile.")
    for file, channel, tile, format_name, file_stat in sorted(candidates):
        info = _image_info(file, format_name, tiles[tile]["resolution"], file_stat.st_size)
        digest = _sha256(file, file_stat.st_size)
        if _file_signature(file.lstat()) != _file_signature(file_stat):
            raise PainterError("layer_export_output_changed", "Native output changed during inspection.", {"name": file.name})
        records.append({"source": file, "_source_signature": _file_signature(file_stat),
                        "native_channel_name": channel, "udim": tile,
                        "uv_tile": [tiles[tile]["u"], tiles[tile]["v"]] if tile is not None else None,
                        **info, "native_extension": file.suffix, "bytes": file_stat.st_size, "sha256": digest})
    return records


def _publish(records, uid, path, overwrite):
    targets = [path.with_name(path.stem + item["source"].name[len("node-" + str(uid)):]) for item in records]
    if len({os.path.normcase(str(target)).casefold() for target in targets}) != len(targets):
        raise PainterError("layer_export_output_unexpected", "Native filenames resolve to duplicate publication paths.")
    if not overwrite and any(target.exists() for target in targets):
        raise PreconditionError("file_exists", "Explicit overwrite is required for generated layer export files.",
                                {"paths": [str(target) for target in targets if target.exists()]})
    path.parent.mkdir(parents=True, exist_ok=True)
    published = []
    try:
        for item, target in zip(records, targets):
            if _file_signature(item["source"].lstat()) != item["_source_signature"]:
                raise PainterError("layer_export_output_changed", "Native output changed before publication.")
            if overwrite:
                with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".painter-mcp-layer-", delete=False) as handle:
                    temporary = Path(handle.name)
                    try:
                        _copy_native(item, handle)
                    except Exception:
                        handle.close()
                        temporary.unlink()
                        raise
                try:
                    os.replace(temporary, target)
                finally:
                    temporary.unlink(missing_ok=True)
            else:
                with target.open("xb") as handle:
                    _copy_native(item, handle)
            if (_sha256(target, item["bytes"]) != item["sha256"]
                    or _file_signature(item["source"].lstat()) != item["_source_signature"]):
                raise PainterError("layer_export_copy_mismatch", "Published file differs from the native output.")
            published.append({**{key: value for key, value in item.items() if key != "source" and not key.startswith("_")}, "path": str(target)})
    except Exception as exc:
        raise PainterError(getattr(exc, "code", type(exc).__name__), str(exc), {"files": published, "partial_outputs_may_remain": True}) from exc
    return published


def _controls(widget):
    result = []
    for child in widget.findChildren(QWidget):
        if not child.isVisible():
            continue
        item = {"class": child.metaObject().className(), "object_name": child.objectName(), "enabled": child.isEnabled()}
        if isinstance(child, QComboBox):
            item.update(current=child.currentText(), items=[child.itemText(i) for i in range(min(child.count(), 64))])
        elif isinstance(child, QLineEdit):
            item.update(text=child.text(), read_only=child.isReadOnly())
        elif isinstance(child, QAbstractButton):
            item.update(text=child.text(), checked=child.isChecked())
        else:
            continue
        result.append(item)
    return result[:128]


def export_layer(ctx, args):
    path = Path(output._path(args["path"]))
    if path.suffix.lower() != ".png" or path.is_dir():
        raise ValueError("Layer export requires an absolute PNG path.")
    node = ctx.refs.resolve(args["node"], "node")
    if not isinstance(node, layerstack.LayerNode):
        raise PreconditionError("wrong_node_type", "Native context export requires a layer node.")
    uid = node.uid()
    tiles = _tile_snapshot(node)
    watch = history.Watch("layer_export", group=False)
    try:
        job = ctx.jobs.create("layer_export")
    except Exception:
        watch.close()
        raise
    job.add_cleanup(watch.close)
    job.start()
    attribute = Qt.ApplicationAttribute.AA_DontUseNativeDialogs
    native_dialog_setting = QApplication.testAttribute(attribute)
    state = {"dialog": None, "menu": None, "triggered": False, "native_returned": False, "file_chosen": False}
    deadline = time.monotonic() + 30
    before_widgets = set(QApplication.topLevelWidgets())
    staging = tempfile.TemporaryDirectory(prefix="painter-mcp-layer-export-")
    stage = Path(staging.name)
    # This dialog accepts a naming prefix; Painter chooses each native extension.
    native_name = "node-" + str(uid) + "_$srcMap(.$udim)"

    def cleanup():
        QApplication.setAttribute(attribute, native_dialog_setting)
        dialog = state["dialog"]
        if dialog is not None and shiboken6.isValid(dialog) and dialog.isVisible():
            dialog.reject() if isinstance(dialog, QDialog) else dialog.close()
        menu = state["menu"]
        if menu is not None and shiboken6.isValid(menu):
            menu.close()
    job.add_cleanup(cleanup)
    job.add_cleanup(staging.cleanup)
    def cancel():
        if state["file_chosen"]:
            return False
        job.finish("cancelled", {"uid": uid, "completed": False, "changes_may_remain": True})
    job.set_cancel(cancel)

    def accept_file():
        if job.state != "running":
            return
        try:
            dialog = state["dialog"]
            editors = dialog.findChildren(QLineEdit, "fileNameEdit")
            if not shiboken6.isValid(dialog) or not dialog.isVisible() or len(editors) != 1 or not editors[0].isEnabled():
                raise PainterError("layer_export_filename_unavailable", "Expected the live native channel-export filename editor.")
            editors[0].setText(native_name)
            selected = dialog.selectedFiles()
            expected = stage / native_name
            if len(selected) != 1 or os.path.normcase(os.path.abspath(selected[0])) != os.path.normcase(str(expected)):
                raise PainterError("layer_export_path_mismatch", "The native export dialog did not select the private staging path.")
            state["file_chosen"] = True
            dialog.accept()
            state["dialog"] = None
            QTimer.singleShot(50, observe)
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), {"uid": uid, "completed": False})

    def observe():
        if job.state != "running":
            return
        try:
            if ctx.document_id != job.document:
                raise PainterError("document_changed", "Document changed during layer export.")
            if watch.user_input:
                raise PainterError("layer_export_input_interrupted", "User input interrupted the owned layer export.")
            current = layerstack.get_node_by_uid(uid)
            if _tile_snapshot(current) != tiles or [item.uid() for item in layerstack.get_selected_nodes(current.get_stack())] != [uid]:
                raise PainterError("layer_export_context_changed", "Native layer selection or UV tile resolutions changed during export.")
            widgets = [widget for widget in QApplication.topLevelWidgets()
                       if widget not in before_widgets and widget.isVisible() and widget is not state["menu"]]
            modal = QApplication.activeModalWidget()
            dialog = modal if modal in widgets else widgets[0] if len(widgets) == 1 else None
            if dialog is not None:
                state["dialog"] = dialog
                if state["file_chosen"] and isinstance(dialog, QProgressDialog):
                    if time.monotonic() >= deadline:
                        raise PainterError("layer_export_native_timeout", "The native layer export progress dialog exceeded the 30-second deadline.")
                    if dialog.wasCanceled():
                        raise PainterError("layer_export_native_cancelled", "The native layer export progress dialog was cancelled; completeness is not established.")
                    job.update(data={"uid": uid, "phase": "native_export", "native_progress": {
                        "minimum": dialog.minimum(), "maximum": dialog.maximum(), "value": dialog.value(),
                        "label": dialog.labelText(), "cancelled": dialog.wasCanceled()}})
                    QTimer.singleShot(50, observe)
                    return
                if (not state["file_chosen"] and isinstance(dialog, QFileDialog)
                        and dialog.objectName() == "QFileDialog" and dialog.windowTitle() == "채널 내보내기"
                        and dialog.acceptMode() == QFileDialog.AcceptMode.AcceptSave and dialog.fileMode() == QFileDialog.FileMode.AnyFile):
                    QApplication.setAttribute(attribute, native_dialog_setting)
                    dialog.setDirectory(str(stage))
                    dialog.selectFile(native_name)
                    QTimer.singleShot(150, accept_file)
                    return
                data = {"uid": uid, "class": dialog.metaObject().className(), "object_name": dialog.objectName(),
                        "title": dialog.windowTitle(), "controls": _controls(dialog), "completed": False}
                if isinstance(dialog, QFileDialog):
                    data.update(filters=dialog.nameFilters(), accept_mode=str(dialog.acceptMode()), file_mode=str(dialog.fileMode()))
                job.fail("layer_export_ui_profile_unestablished", "The native layer export dialog requires a verified control profile.", data)
                return
            if state["native_returned"] and not project.is_busy():
                if next(stage.iterdir(), None) is None:
                    if time.monotonic() < deadline:
                        QTimer.singleShot(100, observe)
                        return
                    job.fail("layer_export_outputs_missing", "The native exporter returned without PNG/EXR outputs; no blank raster is established.",
                             {"uid": uid, "actual_files": [], "completed": False, "blank_channels_inferred": False})
                    return
                records = _inventory(stage, uid, tiles)
                files = _publish(records, uid, path, args.get("overwrite", False))
                ctx.registry.evidence.add("painter_layer_export")
                job.succeed({"uid": uid, "raster_scope": "native_layer_channels", "files": files,
                             "exported_file_count": len(files), "completed": True,
                             "native_channel_aliases_readback_available": False, "blank_channels_inferred": False,
                             "all_pixels_decoded": all(item["pixels_decoded"] for item in files),
                             "unreported_native_channels_verified": False})
                return
            if time.monotonic() >= deadline:
                if state["file_chosen"]:
                    raise PainterError("layer_export_native_timeout", "The native layer export did not finish within the 30-second deadline.")
                raise PainterError("layer_export_dialog_missing", "No attributable layer export dialog appeared.")
            QTimer.singleShot(50, observe)
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc), {"uid": uid, "completed": False,
                     "changes_may_remain": True, "diagnostic": getattr(exc, "data", None)})

    def on_menu(menu, existing_job, selected_uid, stack):
        state["menu"] = menu
        matches = [action for action in menu.actions() if action.text() == "채널을 파일로 내보내기" and action.isEnabled()]
        if selected_uid != uid or len(matches) != 1:
            raise PainterError("layer_export_action_unavailable", "Expected one observed enabled layer-channel export action for the requested UID.")
        action = matches[0]
        menu.close()
        QApplication.setAttribute(attribute, True)
        QTimer.singleShot(50, observe)

        def trigger():
            if job.state != "running":
                return
            if not shiboken6.isValid(action):
                job.fail("layer_export_action_changed", "The observed native export action disappeared.")
                return
            state["triggered"] = True
            try:
                action.trigger()
                state["native_returned"] = True
            except Exception as exc:
                job.fail(getattr(exc, "code", type(exc).__name__), str(exc))
        QTimer.singleShot(0, trigger)

    try:
        ui.layer_context_menu(ctx, {"node": args["node"]}, on_menu=on_menu, existing_job=job)
    except Exception:
        job.finish("failed", {"uid": uid, "completed": False})
        raise
    return job.accepted({"uid": uid, "path": str(path)})


def register(registry):
    registry.add(TOOLS[0], export_layer)
