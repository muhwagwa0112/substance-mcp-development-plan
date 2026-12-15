"""Observed Painter 12.1.5 viewport display selectors."""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QWidget, QComboBox, QApplication
import shiboken6
from substance_painter import application, ui

from ..errors import PreconditionError, PainterError
from ..host_versions import require_supported


def viewport(root, kind):
    require_supported(application.version(), "painter_viewport_display_status")
    name = {"2d": "TextureViewer", "3d": "Viewer3D"}[kind]
    matches = [w for w in root.findChildren(QWidget) if shiboken6.isValid(w)
               and w.objectName() == name and w.metaObject().className() == "Alg::PaintViewer"]
    if len(matches) != 1 or not matches[0].isVisible():
        raise PreconditionError("viewport_unavailable", "Show the unique requested Painter viewport before using it.")
    return matches[0]


def _selector(root, kind):
    view = viewport(root, kind)
    frames = [w for w in view.findChildren(QWidget) if w.objectName() == "viewermode_viewport_combobox"
              and w.metaObject().className() == "QFrame" and w.isVisible()]
    if len(frames) != 1:
        raise PreconditionError("display_selector_unavailable", "Expected one observed display-selector frame inside this viewport.")
    choices = [w for w in frames[0].findChildren(QComboBox) if w.parent() is frames[0] and w.isVisible()]
    if len(choices) != 1 or choices[0].isEditable() or not choices[0].isEnabled():
        raise PreconditionError("display_selector_unavailable", "The native viewport display selector must be visible, enabled and noneditable.")
    return view, choices[0]


def _state(view, combo, kind):
    if not shiboken6.isValid(view) or not shiboken6.isValid(combo) or not 1 <= combo.count() <= 256:
        raise PreconditionError("display_selector_changed", "Rediscover the current native display selector.")
    model = combo.model()
    choices = []
    for index in range(combo.count()):
        native = model.index(index, combo.modelColumn(), combo.rootModelIndex())
        flags = model.flags(native)
        text = combo.itemText(index)
        choices.append({"index": index, "text": text, "opens_dialog": text.endswith(("...", "…")),
                        "enabled": bool(flags & Qt.ItemFlag.ItemIsEnabled),
                        "selectable": bool(flags & Qt.ItemFlag.ItemIsSelectable)})
    return {"viewport": kind, "viewport_object": view.objectName(), "current_index": combo.currentIndex(),
            "current_text": combo.currentText(), "choices": choices,
            "verification_scope": "observed_native_viewport_display_selector", "render_completion_established": False}


def status(root, args):
    kind = args.get("viewport", "3d")
    return _state(*_selector(root, kind), kind)


def set_display(ctx, root, args):
    if QApplication.activeModalWidget() or QApplication.activePopupWidget() or ui.get_current_mode() != ui.UIMode.Edition:
        raise PreconditionError("display_mode_unavailable", "Use Edition mode without a modal dialog or popup.")
    kind = args.get("viewport", "3d")
    view, combo = _selector(root, kind)
    before = _state(view, combo, kind)
    index = args["index"]
    if index >= len(before["choices"]):
        raise PreconditionError("display_choice_missing", "The requested display choice no longer exists.")
    choice = before["choices"][index]
    if choice["text"] != args["expected_text"] or not choice["enabled"] or not choice["selectable"] or choice["opens_dialog"]:
        raise PreconditionError("display_choice_changed", "Use the exact enabled index/text returned by viewport_display_status.")
    if before["current_index"] == index:
        return {"changed": False, "before": before, "after": before}
    job = ctx.jobs.create("viewport_display_set", operation="painter_viewport_display_set")
    document = ctx.document_id
    job.start()

    def apply():
        if job.state not in {"queued", "running"}:
            return
        try:
            if ctx.document_id != document or _selector(root, kind) != (view, combo) or _state(view, combo, kind) != before:
                raise PreconditionError("display_selector_changed", "Document or selector changed before display input.")
            combo.setCurrentIndex(index)
            combo.activated.emit(index)
            QTimer.singleShot(150, observe)
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc))

    def observe():
        if job.state not in {"queued", "running"}:
            return
        try:
            if ctx.document_id != document or _selector(root, kind) != (view, combo):
                raise PreconditionError("display_selector_changed", "Document or selector changed after display input.")
            after = _state(view, combo, kind)
            if after["choices"] != before["choices"] or after["current_index"] != index or after["current_text"] != choice["text"]:
                raise PainterError("display_choice_unconfirmed", "Native viewport selector did not retain the requested choice.", {"after": after})
            job.succeed({"changed": True, "before": before, "after": after,
                         "route": "observed_QComboBox_selection_and_activation"})
        except Exception as exc:
            job.fail(getattr(exc, "code", type(exc).__name__), str(exc))

    QTimer.singleShot(0, apply)
    return job.accepted({"viewport": kind, "requested": choice})
