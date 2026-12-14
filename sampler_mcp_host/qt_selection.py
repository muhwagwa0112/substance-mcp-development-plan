"""A fixed standard ComboBox interaction used only by named domain adapters."""
import time
from substance_mcp_common.errors import PreconditionError


def owned_popup(combo):
    """Find the single QObject-owned Qt popup without QQuickPopup* conversion."""
    from shiboken6 import isValid
    matches = []
    for child in combo.children():
        if isValid(child) and child.inherits("QQuickPopup"):
            matches.append(child)
    if len(matches) != 1:
        raise PreconditionError("qt_combo_popup_ambiguous", "The observed ComboBox must own exactly one standard Qt popup.",
                                {"matching_popups": len(matches)})
    return matches[0]


def highlighted_option(popup):
    from shiboken6 import isValid
    from PySide6.QtQuick import QQuickItem
    root = popup.property("contentItem")
    if not isinstance(root, QQuickItem):
        return None
    queue, count, matches = [(root, 0)], 0, []
    while queue and count < 512:
        item, depth = queue.pop(0)
        count += 1
        if not isValid(item) or not item.isVisible():
            continue
        meta, bases = item.metaObject(), []
        for _ in range(20):
            if meta is None:
                break
            bases.append(meta.className())
            meta = meta.superClass()
        if "QQuickItemDelegate" in bases and item.property("highlighted") is True:
            matches.append(item)
        if depth < 16:
            queue.extend((child, depth + 1) for child in item.childItems())
    return matches[0] if not queue and len(matches) == 1 else None


def select_combo(controls, ctx, args, *, verify, preflight, job_kind):
    from PySide6.QtCore import QTimer, Qt, QPointF
    from .qt_input import qtest as _qtest
    QTest = _qtest()
    from shiboken6 import isValid
    record = ctx.refs.resolve(args["control"], "sampler_qt_control")
    if record.role != "combo_box":
        raise PreconditionError("qt_not_combo_box", "Observe the actual standard Qt ComboBox for this named operation.")
    before = controls.validate(record, action=True)
    if (args["expected_text"] != before["text"] or args["expected_object_name"] != before["object_name"]
            or args["expected_index"] != before["current_index"]):
        raise PreconditionError("qt_expectation_mismatch", "ComboBox identity, current text and index must match the observation.")
    index = args["index"]
    if (before["editable"] or type(index) is not int or type(before["count"]) is not int
            or not 0 <= index < before["count"] <= 128):
        raise PreconditionError("qt_combo_selection_bounds", "Use a noneditable observed ComboBox with at most 128 options and an existing target index.")
    if not isinstance(args["selected_text"], str) or not 0 < len(args["selected_text"]) <= 1000:
        raise PreconditionError("qt_combo_target_text", "Supply the exact observed target option label.")
    popup = owned_popup(record.native)
    if popup is None or not isValid(popup) or popup.property("visible") is True:
        raise PreconditionError("qt_combo_popup_state", "Start with this ComboBox's own popup closed.")
    controls.require_hit(record, before)
    preflight()
    job = ctx.jobs.create(job_kind)
    job.start()
    committed, opened, navigation_started = False, False, False
    deadline = time.monotonic() + 6

    def fail(exc):
        # Close only the popup we opened, only while Sampler still has focus.
        # No native mutation is retried or reverted by recreating layer data.
        cleanup_errors = []
        try:
            if (opened and not controls.a._closed and ctx.document_id == job.document
                    and job.state not in {"succeeded", "failed", "cancelled", "outcome_unknown"}
                    and isValid(popup) and popup.property("visible") is True):
                if not isValid(record.native) or not controls.same_window(owned_popup(record.native), popup):
                    raise PreconditionError("qt_combo_popup_changed", "The opened popup no longer belongs to the observed ComboBox.")
                controls.require_foreground(record.native.window())
                controls.a.invalidate_project_assets("qt_selection_cancel")
                QTest.keyClick(record.native.window(), Qt.Key.Key_Escape)
                if isValid(popup) and popup.property("visible") is True:
                    raise PreconditionError("qt_combo_popup_cleanup_unconfirmed", "Escape was sent, but the owned popup remains visible.")
        except Exception as cleanup_exc:
            cleanup_errors.append({"code": getattr(cleanup_exc, "code", "ui_selection_cleanup_failed"),
                                   "message": str(cleanup_exc)})
        data = {"selection_committed": committed, "feature_result_verified": False,
                "automatic_retry": False, "cleanup_errors": cleanup_errors,
                "navigation_started": navigation_started}
        if committed or navigation_started:
            job.finish("outcome_unknown", data=data, error={"code": getattr(exc, "code", "ui_selection_unconfirmed"), "message": str(exc)})
        else:
            job.fail(getattr(exc, "code", "ui_selection_failed"), str(exc), data)

    def alive():
        if controls.a._closed or job.state not in {"queued", "running"}:
            return False
        ctx.sync_document(fingerprint=False)
        return (job.state in {"queued", "running"} and not controls.a._closed
                and ctx.document_id == job.document)

    def readback():
        try:
            if not alive():
                return
            semantic = verify()
            if not alive():
                return
            state = controls.state(record.native, "combo_box") if isValid(record.native) else None
            if semantic.get("verified") is True and (state is None or
                    (state["current_index"] == index and state["text"] == args["selected_text"])):
                job.succeed({"selection_committed": True, "before": before, "qt_readback": state,
                             "feature_result_verified": True, **semantic})
            elif time.monotonic() < deadline:
                QTimer.singleShot(100, controls.a.callback(readback))
            else:
                raise PreconditionError("ui_domain_readback_mismatch", "The requested domain value was not confirmed after selection. Do not replay automatically.", semantic)
        except Exception as exc:
            fail(exc)

    def choose():
        nonlocal committed, navigation_started
        try:
            if not alive():
                return
            controls.validate(record, action=True)
            preflight()
            if not alive():
                return
            controls.validate(record, action=True)
            if not isValid(popup) or popup.property("visible") is not True:
                raise PreconditionError("qt_combo_popup_unconfirmed", "The observed ComboBox did not open its own standard popup.")
            controls.a.invalidate_project_assets("qt_selection_navigation")
            navigation_started = True
            QTest.keyClick(record.native.window(), Qt.Key.Key_Home)
            for _ in range(index):
                QTest.keyClick(record.native.window(), Qt.Key.Key_Down)
            selected = controls.state(record.native, "combo_box")
            if selected["current_index"] != before["current_index"]:
                committed = True
                raise PreconditionError("qt_combo_navigation_changed_value", "This control changes its value while navigating. No confirmation key was sent.")
            option = highlighted_option(popup)
            if (selected["highlighted_index"] != index or option is None or option.property("text") != args["selected_text"]):
                raise PreconditionError("qt_combo_delegate_unconfirmed", "The highlighted standard option label does not match the requested option. No confirmation key was sent.")
            # Spectrum Picker's delegate click applies the chosen value. Return
            # can be intercepted by dialog shortcuts and is not proof that the
            # highlighted option was activated. Hit-test the actual delegate.
            from .ui_export import bases
            captured = controls.capture(ctx, option, record.native.window(), bases(option), keepalive=(popup,))
            if captured is None:
                raise PreconditionError("qt_combo_delegate_unconfirmed", "The highlighted option is not a supported visible Qt button.")
            delegate = ctx.refs.resolve(captured["ref"], "sampler_qt_control")
            target = controls.validate(delegate, action=True)
            if target["text"] != args["selected_text"]:
                raise PreconditionError("qt_combo_delegate_changed", "The option label changed before selection.")
            controls.require_hit(delegate, target)
            committed = True
            controls.a.invalidate_project_assets("qt_selection_commit")
            QTest.mouseClick(delegate.window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                             QPointF(*target["center"]).toPoint())
            QTimer.singleShot(200, controls.a.callback(readback))
        except Exception as exc:
            fail(exc)

    def open_popup():
        nonlocal opened
        try:
            if not alive():
                return
            current = controls.validate(record, action=True)
            preflight()
            if not alive():
                return
            current = controls.validate(record, action=True)
            controls.require_hit(record, current)
            record.native.forceActiveFocus(Qt.FocusReason.OtherFocusReason)
            if not record.native.hasActiveFocus():
                raise PreconditionError("qt_combo_focus_failed", "The observed ComboBox did not acquire Qt focus.")
            controls.a.invalidate_project_assets("qt_selection_open")
            opened = True
            QTest.mouseClick(record.native.window(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                             QPointF(*current["center"]).toPoint())
            QTimer.singleShot(150, controls.a.callback(choose))
        except Exception as exc:
            fail(exc)

    QTimer.singleShot(50, controls.a.callback(open_popup))
    return job.accepted({"completion": "observed_standard_Qt_option_then_native_domain_readback",
                         "feature_result_verified": False, "automatic_retry": False})
