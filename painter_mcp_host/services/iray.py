"""Iray's observed native Qt controls, completion labels and image-save workflow."""
import html
import os
import re
import time
from pathlib import Path
import shiboken6
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QImageReader
from PySide6.QtWidgets import QApplication, QWidget, QPushButton, QSpinBox, QComboBox, QLabel, QFileDialog, QLineEdit
from substance_painter import application, ui as painter_ui
from painter_mcp_contract.iray import TOOLS
from ..errors import PainterError
from ..host_versions import require_supported
from . import ui


def _panel():
    require_supported(application.version(), "painter_iray_status")
    matches = [w for w in ui._root().findChildren(QWidget)
               if w.objectName() == "irayParametersView" and w.metaObject().className() == "Alg::IRayParametersView"]
    if len(matches) != 1:
        raise PainterError("ui_contract_changed", "Expected one observed native Iray parameter view.")
    return matches[0]


def _one(panel, name, cls):
    matches = [w for w in panel.findChildren(QWidget) if w.objectName() == name
               and (w.metaObject().className() == cls if isinstance(cls, str) else isinstance(w, cls))]
    if len(matches) != 1:
        raise PainterError("ui_contract_changed", "Expected one native Iray control: " + name)
    return matches[0]


def _controls(panel):
    names = {"minSamples": "Alg::Slider", "maxSamples": "Alg::Slider", "maxTime": "Alg::Slider",
             "timeFormat": QComboBox, "width": QSpinBox, "height": QSpinBox,
             "overrideViewportRes": QPushButton, "pause_button": QPushButton, "saveRender": QPushButton,
             "statusLabel": QLabel, "iterationsLabel": QLabel, "resolutionLabel": QLabel, "timeLabel": QLabel}
    return {name: _one(panel, name, cls) for name, cls in names.items()}


def _settings(controls):
    return {"min_samples": controls["minSamples"].property("value"),
            "max_samples": controls["maxSamples"].property("value"),
            "max_time": controls["maxTime"].property("value"),
            "time_unit_index": controls["timeFormat"].currentIndex(),
            "time_unit_text": controls["timeFormat"].currentText(),
            "width": controls["width"].value(), "height": controls["height"].value(),
            "override_resolution": controls["overrideViewportRes"].isChecked(),
            "paused": controls["pause_button"].isChecked()}


def _status(controls):
    raw = controls["statusLabel"].text()
    text = html.unescape(re.sub(r"<[^>]*>", "", raw)).strip()
    iterations = re.fullmatch(r"(\d+)\s*/\s*(\d+)", controls["iterationsLabel"].text())
    resolution = re.fullmatch(r"(\d+)\s*x\s*(\d+)", controls["resolutionLabel"].text())
    return {"state": "completed" if text == "완료" else "paused" if controls["pause_button"].isChecked() else "rendering",
            "native_status": text, "native_status_html": raw,
            "iterations": list(map(int, iterations.groups())) if iterations else None,
            "resolution": list(map(int, resolution.groups())) if resolution else None,
            "time": controls["timeLabel"].text()}


def status(ctx, args):
    mode = painter_ui.get_current_mode()
    if mode != painter_ui.UIMode.Visualisation:
        return {"mode": ctx.encode(mode), "state": "inactive"}
    controls = _controls(_panel())
    return {"mode": ctx.encode(mode), "settings": _settings(controls), **_status(controls)}


def _toggle(button, checked):
    if not button.isCheckable() or not button.isEnabled():
        raise PainterError("ui_control_unavailable", "Native Iray toggle is unavailable: " + button.objectName())
    if button.isChecked() != checked:
        button.click()
    if button.isChecked() != checked:
        raise PainterError("ui_parameter_rejected", "Native Iray toggle did not retain the requested value.")


def _slider(control, value):
    if not control.setProperty("value", float(value)) or control.property("value") != float(value):
        raise PainterError("ui_parameter_rejected", "Native Iray slider rejected the value: " + control.objectName())


def _apply(controls, args):
    # Validate all requested values against native ranges before writing any.
    current = _settings(controls)
    minimum, maximum = args.get("min_samples", current["min_samples"]), args.get("max_samples", current["max_samples"])
    if minimum > maximum:
        raise PainterError("invalid_settings", "min_samples must not exceed max_samples.")
    if "max_time_seconds" in args and controls["timeFormat"].itemText(0) != "초":
        raise PainterError("ui_locale_unprobed", "The observed seconds item is unavailable in this UI locale.")
    for key, name in [("min_samples", "minSamples"), ("max_samples", "maxSamples"), ("max_time_seconds", "maxTime")]:
        if key in args and not controls[name].property("editorMin") <= args[key] <= controls[name].property("editorMax"):
            raise PainterError("invalid_settings", "Value is outside the native editor range: " + key)
    for key in ("width", "height"):
        if key in args and not controls[key].minimum() <= args[key] <= controls[key].maximum():
            raise PainterError("invalid_settings", "Resolution is outside the native range: " + key)
    if ("width" in args or "height" in args) and args.get("override_resolution") is False:
        raise PainterError("invalid_settings", "Explicit resolution requires override_resolution=true.")
    if "min_samples" in args and minimum < current["min_samples"]:
        _slider(controls["minSamples"], minimum)
    if "max_samples" in args:
        _slider(controls["maxSamples"], maximum)
    if "min_samples" in args:
        _slider(controls["minSamples"], minimum)
    if "max_time_seconds" in args:
        controls["timeFormat"].setCurrentIndex(0)
        _slider(controls["maxTime"], args["max_time_seconds"])
    if "override_resolution" in args or "width" in args or "height" in args:
        _toggle(controls["overrideViewportRes"], args.get("override_resolution", True))
    for key in ("width", "height"):
        if key in args:
            controls[key].setValue(args[key])
            if controls[key].value() != args[key]:
                raise PainterError("ui_parameter_rejected", "Native Iray resolution rejected the requested value.")
    return _settings(controls)


def settings(ctx, args):
    if painter_ui.get_current_mode() != painter_ui.UIMode.Visualisation:
        raise PainterError("ui_mode_mismatch", "Iray settings require Visualisation mode.")
    if QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PainterError("ui_dialog_open", "Resolve the current dialog before changing Iray settings.")
    return _apply(_controls(_panel()), args)


def render(ctx, args):
    path = Path(args["path"])
    if not path.is_absolute() or path.suffix.lower() != ".png":
        raise PainterError("invalid_path", "Use an absolute PNG output path.")
    if path.exists() and not args.get("overwrite"):
        raise PainterError("file_exists", "Explicit overwrite is required.")
    if QApplication.activeModalWidget() or QApplication.activePopupWidget():
        raise PainterError("ui_dialog_open", "Resolve the current dialog before rendering.")
    original_mode = painter_ui.get_current_mode()
    require_supported(application.version(), "painter_iray_render")
    controls, original_settings = {}, {}
    previous_file = (path.stat().st_mtime_ns, path.stat().st_size) if path.exists() else None
    job = ctx.jobs.create("iray_render", operation="painter_iray_render")
    job.start()
    deadline = time.monotonic() + args.get("timeout_seconds", 120)
    state = {"dialog": None, "restored": False, "native_complete": None}
    attribute = Qt.ApplicationAttribute.AA_DontUseNativeDialogs
    native_dialog_setting = QApplication.testAttribute(attribute)

    def restore():
        QApplication.setAttribute(attribute, native_dialog_setting)
        if state["restored"] or not args.get("restore_ui", True):
            return
        state["restored"] = True
        if job.document != ctx.document_id:
            return  # Never write the previous settings into a replacement document.
        if original_settings and painter_ui.get_current_mode() == painter_ui.UIMode.Visualisation:
            _apply(controls, {"min_samples": int(original_settings["min_samples"]),
                             "max_samples": int(original_settings["max_samples"]),
                             "width": original_settings["width"], "height": original_settings["height"]})
            controls["timeFormat"].setCurrentIndex(original_settings["time_unit_index"])
            _slider(controls["maxTime"], original_settings["max_time"])
            _toggle(controls["overrideViewportRes"], original_settings["override_resolution"])
            _toggle(controls["pause_button"], original_settings["paused"])
        if painter_ui.get_current_mode() != original_mode:
            painter_ui.switch_to_mode(original_mode)

    def fail(exc):
        dialog = state["dialog"]
        if dialog is not None and shiboken6.isValid(dialog) and dialog.isVisible():
            dialog.reject()
        try:
            restore()
        except Exception as cleanup:
            job.fail("iray_restore_failed", str(cleanup), {"operation_error": str(exc), "path": str(path), "changes_may_remain": True})
            return
        job.fail(getattr(exc, "code", type(exc).__name__), str(exc),
                 {"path": str(path), "native_complete": state["native_complete"],
                  "details": getattr(exc, "data", None), "changes_may_remain": True})

    def cancelled():
        try:
            if controls:
                _toggle(controls["pause_button"], True)
            dialog = state["dialog"]
            if dialog is not None and shiboken6.isValid(dialog) and dialog.isVisible():
                dialog.reject()
            restore()
            job.finish("cancelled", {"native_pause_requested": bool(controls), "path": str(path)})
        except Exception as exc:
            fail(exc)
        return True
    job.set_cancel(cancelled)

    def cleanup():
        QApplication.setAttribute(attribute, native_dialog_setting)
        dialog = state["dialog"]
        if dialog is not None and shiboken6.isValid(dialog) and dialog.isVisible():
            dialog.reject()
    job.add_cleanup(cleanup)

    def guard():
        if job.state not in {"running", "queued"}:
            return False
        if job.document != ctx.document_id or painter_ui.get_current_mode() != painter_ui.UIMode.Visualisation:
            raise PainterError("document_or_mode_changed", "Document or mode changed during Iray rendering.")
        if time.monotonic() > deadline:
            raise PainterError("iray_timeout", "Iray did not complete the render/save workflow within the requested timeout.")
        return True

    def verify_image():
        try:
            if not guard():
                return
            current_file = (path.stat().st_mtime_ns, path.stat().st_size) if path.exists() else None
            if current_file is None or current_file == previous_file:
                QTimer.singleShot(100, verify_image)
                return
            reader = QImageReader(str(path))
            image = reader.read()
            expected = state["native_complete"]["resolution"]
            if image.isNull() or [image.width(), image.height()] != expected:
                raise PainterError("render_output_mismatch", "Saved native image is unreadable or has a different resolution.")
            result = {"path": str(path), "bytes": path.stat().st_size, "width": image.width(), "height": image.height(),
                      "native_render": state["native_complete"], "settings": state["used_settings"],
                      "ui_restored": args.get("restore_ui", True)}
            restore()
            job.succeed(result)
        except Exception as exc:
            fail(exc)

    def accept_file():
        try:
            if not guard():
                return
            dialog = state["dialog"]
            if not shiboken6.isValid(dialog) or not dialog.isVisible():
                raise PainterError("render_save_cancelled", "The render-save dialog closed before path selection.")
            editors = dialog.findChildren(QLineEdit, "fileNameEdit")
            if len(editors) != 1 or not editors[0].isEnabled():
                raise PainterError("render_filename_editor_unavailable", "Expected the enabled Qt save dialog filename editor.")
            # Directory-model completion can clear selectFile's initial edit.
            # Set the live dialog's filename only after that update has settled.
            editors[0].setText(path.name)
            selected = dialog.selectedFiles()
            if len(selected) != 1 or os.path.normcase(os.path.abspath(selected[0])) != os.path.normcase(str(path.resolve())):
                raise PainterError("render_path_mismatch", "Native file dialog did not select the requested output path.",
                                   {"selected": selected, "directory": dialog.directory().absolutePath(),
                                    "filter": dialog.selectedNameFilter(), "file_mode": str(dialog.fileMode())})
            dialog.accept()
        except Exception as exc:
            fail(exc)

    def choose_file():
        try:
            if not guard():
                return
            dialog = QApplication.activeModalWidget()
            if dialog is None:
                QTimer.singleShot(50, choose_file)
                return
            if not isinstance(dialog, QFileDialog) or dialog.acceptMode() != QFileDialog.AcceptMode.AcceptSave:
                raise PainterError("unexpected_render_dialog", "Painter did not open the expected native render-save QFileDialog.")
            state["dialog"] = dialog
            dialog.finished.connect(lambda result: state.update(save_dialog_result=result))
            QApplication.setAttribute(attribute, native_dialog_setting)
            filters = [item for item in dialog.nameFilters() if "*.png" in item.lower()]
            if len(filters) != 1:
                raise PainterError("render_format_unavailable", "Expected one native PNG format in the render-save dialog.")
            dialog.selectNameFilter(filters[0])
            dialog.setOption(QFileDialog.Option.DontConfirmOverwrite, bool(args.get("overwrite")))
            dialog.setDirectory(str(path.parent))
            dialog.selectFile(path.name)
            # QFileSystemModel directory loading is asynchronous. Let the native
            # dialog finish that update before confirming its selected path.
            QTimer.singleShot(100, accept_file)
        except Exception as exc:
            fail(exc)

    def open_save():
        try:
            if not guard():
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and not args.get("overwrite"):
                raise PainterError("file_exists", "The output appeared while rendering; explicit overwrite is required.")
            QApplication.setAttribute(attribute, True)
            QTimer.singleShot(50, choose_file)
            controls["saveRender"].click()
            QApplication.setAttribute(attribute, native_dialog_setting)
            if job.state in {"running", "queued"}:
                if state.get("save_dialog_result") != QFileDialog.DialogCode.Accepted.value:
                    raise PainterError("render_save_cancelled", "The native render-save dialog was not accepted.")
                verify_image()
        except Exception as exc:
            fail(exc)

    def wait_render():
        try:
            if not guard():
                return
            observed = _status(controls)
            expected = state["used_settings"]
            matching = observed["iterations"] and observed["iterations"][1] == int(expected["max_samples"])
            if expected["override_resolution"]:
                matching = matching and observed["resolution"] == [expected["width"], expected["height"]]
            if observed["state"] == "completed" and matching and controls["saveRender"].isEnabled():
                state["native_complete"] = observed
                QTimer.singleShot(0, open_save)
                return
            job.update(data={"phase": "rendering", "native_render": observed})
            QTimer.singleShot(100, wait_render)
        except Exception as exc:
            fail(exc)

    def start():
        try:
            if job.state not in {"running", "queued"}:
                return
            if job.document != ctx.document_id:
                raise PainterError("document_changed", "Document changed before Iray rendering started.")
            if painter_ui.get_current_mode() != painter_ui.UIMode.Visualisation:
                painter_ui.switch_to_mode(painter_ui.UIMode.Visualisation)
            # Some layouts instantiate their mode's widgets only on first entry.
            controls.update(_controls(_panel()))
            original_settings.update(_settings(controls))
            if controls["timeFormat"].itemText(0) != "초":
                raise PainterError("ui_locale_unprobed", "The observed Korean Iray UI profile is unavailable.")
            _apply(controls, args.get("settings", {}))
            _toggle(controls["pause_button"], False)
            state["used_settings"] = _settings(controls)
            QTimer.singleShot(200, wait_render)
        except Exception as exc:
            fail(exc)
    QTimer.singleShot(0, start)
    return job.accepted({"path": str(path)})


def register(registry):
    handler_map = {
        "painter_iray_status": status,
        "painter_iray_settings": settings,
        "painter_iray_render": render,
    }
    descriptor_names = [d["name"] for d in TOOLS]
    if len(descriptor_names) != len(set(descriptor_names)) or set(descriptor_names) != set(handler_map):
        raise ValueError("Painter iray tool/handler mismatch.")
    for descriptor in TOOLS:
        registry.add(descriptor, handler_map[descriptor["name"]])
