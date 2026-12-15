"""Bounded, observed Qt control handles and fixed input events; no eval/router."""
from dataclasses import dataclass
from collections import OrderedDict
import math
import os
import time
from substance_mcp_common.errors import PreconditionError


SIDE_BUTTONS = {"side_button_exportPanel", "side_button_metadata", "side_button_physicalSize",
                "side_button_exposedParameters", "side_button_crop", "side_button_perspectiveCorrection",
                "side_button_transform", "side_button_clonePatch", "side_button_channelSettings",
                "side_button_quickActions", "side_button_MCPNext"}


@dataclass
class ControlRecord:
    native: object
    window: object
    role: str
    observed: float
    state: dict
    window_key: int
    label: object = None
    keepalive: tuple = ()
    history_menu: object = None
    layer_menu: tuple = ()
    export_panel: object = None
    observed_ancestors: tuple = ()


class QtControls:
    def __init__(self, adapter):
        self.a = adapter
        self.records = OrderedDict()

    def close(self):
        for record, reference in self.records.values():
            self.a.ctx.refs.remove(reference)
            record.native = None
            record.window = None
            record.label = None
            record.keepalive = ()
            record.history_menu = None
            record.layer_menu = ()
            record.export_panel = None
            record.observed_ancestors = ()
        self.records.clear()

    @staticmethod
    def same_window(left, right):
        from shiboken6 import isValid, getCppPointer
        # PySide may expose both QWindow and QQuickWindow wrappers for the
        # same C++ object. Compare existing valid wrappers, never wrap a pointer.
        return bool(left is not None and right is not None and isValid(left) and isValid(right)
                    and getCppPointer(left)[0] == getCppPointer(right)[0])

    @staticmethod
    def foreground_state(window):
        from shiboken6 import isValid
        valid = window is not None and isValid(window)
        state = {"qt_window_active": window.isActive() if valid else False,
                 "qt_window_valid": valid, "sampler_pid": os.getpid(), "foreground_pid": None}
        if os.name == "nt":
            import ctypes
            get_foreground = ctypes.windll.user32.GetForegroundWindow
            get_foreground.argtypes = []
            get_foreground.restype = ctypes.c_void_p
            get_process = ctypes.windll.user32.GetWindowThreadProcessId
            get_process.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            process_id = ctypes.c_ulong()
            get_process(get_foreground(), ctypes.byref(process_id))
            state["foreground_pid"] = process_id.value
        state["own_foreground"] = state["qt_window_active"] and (os.name != "nt" or state["foreground_pid"] == state["sampler_pid"])
        return state

    @staticmethod
    def require_foreground(window):
        state = QtControls.foreground_state(window)
        if not state["own_foreground"]:
            raise PreconditionError("sampler_foreground_required", "Sampler must own the OS foreground UI slot. No event was sent.", state)

    @staticmethod
    def echo_mode(obj):
        try:
            echo = obj.property("echoMode")
        except RuntimeError:
            # PySide does not expose QQuickTextInput::EchoMode in this
            # host. Query only this fixed public scalar in its existing QML
            # context. Do not use newQObject: that changes object ownership.
            # No expression, property name or context is supplied by clients.
            from PySide6.QtQml import QQmlExpression, qmlContext
            context = qmlContext(obj)
            if context is None:
                return None
            expression = QQmlExpression(context, obj, "Number(echoMode)")
            result = expression.evaluate()
            if expression.hasError():
                return None
            # PySide versions expose the optional undefined out-parameter
            # either as a tuple or as the scalar return value alone.
            if isinstance(result, tuple):
                result, undefined = result
                if undefined:
                    return None
            echo = int(result) if type(result) in (int, float) and result in (0, 1, 2, 3) else None
        echo = getattr(echo, "value", echo)
        return echo if type(echo) is int else None

    @staticmethod
    def state(obj, role, label=None):
        from PySide6.QtCore import QPointF
        point = obj.mapToScene(QPointF(0, 0))
        center = obj.mapToScene(QPointF(obj.width() / 2, obj.height() / 2))
        value = {"object_name": obj.objectName(), "visible": obj.isVisible(), "enabled": obj.isEnabled(),
                 "opacity": obj.opacity(), "active_focus": obj.hasActiveFocus(),
                 "geometry": [point.x(), point.y(), obj.width(), obj.height()],
                 "center": [center.x(), center.y()]}
        opacity, ancestor = 1.0, obj
        for _ in range(40):
            if ancestor is None:
                break
            opacity *= ancestor.opacity()
            ancestor = ancestor.parentItem()
        value["effective_opacity"] = opacity
        if role == "combo_box":
            value.update(text=obj.property("currentText"), current_index=obj.property("currentIndex"),
                         count=obj.property("count"), editable=obj.property("editable") is True,
                         highlighted_index=obj.property("highlightedIndex"))
        if role == "input":
            echo = QtControls.echo_mode(obj)
            value.update(read_only=obj.property("readOnly") is True, echo_mode=echo if type(echo) is int else None)
        if role == "input" and value["echo_mode"] != 0:
            value.update(text=None, text_redacted=True)
        elif role in ("button", "input", "layer_name"):
            value["text"] = obj.property("text")
        elif role != "combo_box":
            value["text"] = label.property("text") if label is not None else ""
        if role == "button":
            value.update(checkable=obj.property("checkable") is True, checked=obj.property("checked") is True)
        return value

    @staticmethod
    def label_for_area(obj, preferred_labels=()):
        # Only an actual standard text sibling/child can label a MouseArea.
        # Do not read custom application properties or QML context/model data.
        own_children = []
        queue = [(child, 1) for child in obj.childItems()[:16]]
        while queue and len(own_children) < 96:
            child, depth = queue.pop(0)
            own_children.append(child)
            if depth < 4:
                queue.extend((item, depth + 1) for item in child.childItems()[:16])
        candidates = list(own_children)
        parent = obj.parentItem()
        if parent is not None:
            candidates.extend(parent.childItems())
        labels, own_labels, seen = [], [], set()
        from shiboken6 import getCppPointer, isValid
        for item in candidates[:128]:
            if not isValid(item) or not item.isVisible():
                continue
            key = getCppPointer(item)[0]
            if key in seen:
                continue
            seen.add(key)
            meta = item.metaObject()
            for _ in range(20):
                if meta is None:
                    break
                if meta.className() == "QQuickText":
                    text = item.property("text")
                    if isinstance(text, str) and 0 < len(text) <= 1000:
                        labels.append(item)
                        if any(getCppPointer(child)[0] == key for child in own_children):
                            own_labels.append(item)
                    break
                meta = meta.superClass()
        if len(own_labels) == 1:
            return own_labels[0]
        # Export book tabs have a title plus a changing format subtitle.
        # Only the host's fixed localized page titles may disambiguate them;
        # generic MouseArea discovery still refuses multiple labels.
        preferred = [item for item in own_labels if item.property("text") in preferred_labels]
        if len(preferred) == 1:
            return preferred[0]
        return labels[0] if not own_labels and len(labels) == 1 else None

    def capture(self, ctx, obj, window, bases, layer_name=False, *, keepalive=(), history_menu=None, layer_menu=(), export_panel=None, observed_ancestors=()):
        from shiboken6 import isValid, getCppPointer
        if not isValid(obj):
            return None
        owner = obj.window()
        if not self.same_window(owner, window) or owner.objectName() != "mainWindow":
            return None
        role = ("combo_box" if "QQuickComboBox" in bases else "button" if "QQuickAbstractButton" in bases else "input" if "QQuickTextInput" in bases
                else "named_side_button" if obj.objectName() in SIDE_BUTTONS else "mouse_area" if "QQuickMouseArea" in bases else None)
        if role is None and layer_name and "QQuickText" in bases and obj.property("text"):
            role = "layer_name"
        if role is None:
            return None
        page_labels = ()
        if role == "mouse_area" and any(name == "ExportPopup" for name, _ in observed_ancestors):
            from PySide6.QtCore import QCoreApplication
            page_labels = tuple(QCoreApplication.translate("ExportPopup", name)
                                for name in ("General settings", "Material settings"))
        label = self.label_for_area(obj, page_labels) if role == "mouse_area" else None
        if role == "mouse_area" and label is None:
            return None
        state = self.state(obj, role, label)
        if role == "input" and state["echo_mode"] != 0:
            return None
        if not state["visible"] or state["effective_opacity"] <= 0 or any(not math.isfinite(v) for v in state["geometry"]):
            return None
        if len(self.records) >= 512:
            _, (old, reference) = self.records.popitem(last=False)
            ctx.refs.remove(reference)
        # Retain the QQuickWindow returned by the item itself. A transient
        # topLevelWindows QWindow wrapper can be invalidated by PySide's
        # wrapper specialization while this native window is still alive.
        record = ControlRecord(obj, owner, role, time.monotonic(), state, getCppPointer(owner)[0], label, keepalive, history_menu, layer_menu, export_panel, observed_ancestors)
        reference = ctx.refs.put(record, "sampler_qt_control")
        self.records[reference["handle"]] = record, reference
        return {"ref": reference, "role": role, "observed_state": state,
                "activation": role in ("button", "named_side_button", "mouse_area"),
                "text_input": role == "input" and not state.get("read_only", True),
                "selection": role == "combo_box",
                "layer_row_text": role == "layer_name",
                "lifetime_seconds": 120}

    def validate(self, record, action=False):
        from PySide6.QtCore import QCoreApplication, QThread
        from shiboken6 import isValid, getCppPointer
        app = QCoreApplication.instance()
        if app is None or QThread.currentThread() != app.thread() or QCoreApplication.closingDown():
            raise PreconditionError("ui_main_thread_required", "Operate observed controls only on the running Qt GUI thread.")
        obj, window = record.native, record.window
        # The SDK can invalidate a Python window wrapper between requests.
        # Re-read only this surviving control's owner; require the exact C++
        # window identity from observation. Never reconstruct or retarget a
        # native object from an address, name or screen coordinate.
        owner = obj.window() if obj is not None and isValid(obj) else None
        if owner is not None and isValid(owner) and getCppPointer(owner)[0] == record.window_key:
            window = record.window = owner
        if obj is None or window is None or not isValid(obj) or not isValid(window) or not self.same_window(owner, window):
            raise PreconditionError("qt_control_deleted", "The observed control or owning window no longer exists.",
                {"control_valid": obj is not None and isValid(obj), "window_valid": window is not None and isValid(window)})
        if time.monotonic() - record.observed > 120:
            raise PreconditionError("qt_observation_expired", "Observe the current control again before using it.")
        if window.objectName() != "mainWindow" or not window.isVisible() or not window.isExposed():
            raise PreconditionError("qt_window_changed", "Only the observed exposed mainWindow is supported.")
        if record.label is not None and not isValid(record.label):
            raise PreconditionError("qt_label_deleted", "The observed control's text label no longer exists.")
        current = self.state(obj, record.role, record.label)
        if current["object_name"] != record.state["object_name"] or current["text"] != record.state["text"]:
            raise PreconditionError("qt_control_changed", "Control identity/text differs from the observation. Observe again.")
        if not current["visible"] or not current["enabled"] or current["effective_opacity"] <= 0:
            raise PreconditionError("qt_control_unavailable", "The observed control is not visible and enabled.")
        if any(abs(left - right) > 0.5 for left, right in zip(current["geometry"], record.state["geometry"])):
            raise PreconditionError("qt_geometry_changed", "The observed control moved or resized. Observe again.")
        if action:
            # Never activate a window or send OS-global input to acquire focus.
            # The caller must already own the separately coordinated foreground.
            self.require_foreground(window)
            from PySide6.QtGui import QGuiApplication
            from PySide6.QtCore import Qt
            if any(w.isVisible() and w is not window and w.modality() != Qt.WindowModality.NonModal for w in QGuiApplication.topLevelWindows()):
                raise PreconditionError("ui_modal_present", "Close the modal dialog before operating main-window controls.")
            # topLevelWindows can specialize/invalidate the previous wrapper.
            # Retain only the same surviving item's exact native window.
            owner = obj.window() if isValid(obj) else None
            if owner is None or not isValid(owner) or getCppPointer(owner)[0] != record.window_key:
                raise PreconditionError("qt_window_changed", "The control's owning window changed during validation.")
            record.window = owner
        return current

    def activate(self, ctx, args):
        record = ctx.refs.resolve(args["control"], "sampler_qt_control")
        if record.role not in ("button", "named_side_button", "mouse_area"):
            raise PreconditionError("qt_not_button", "Only an observed standard button or verified named side control can be activated.")
        navigation = self.project_navigation(record)
        if navigation is not None:
            from PySide6.QtCore import QCoreApplication
            from .host_versions import UNSAFE_QUICKSTART_TAB_VERSIONS
            if QCoreApplication.applicationVersion() in UNSAFE_QUICKSTART_TAB_VERSIONS:
                raise PreconditionError("project_navigation_native_unsafe",
                    "Sampler 6.0.4 crashed after QuickStart tab input through both QTest and posted Qt mouse events. "
                    "Use the actual Windows UI to select this tab, then observe its name/folder/Create controls. No event was queued.",
                    {"event_queued": False, "automatic_retry": False,
                     "native_creation_available": "sampler_ui_project_begin / sampler_ui_project_finish"})
            def verify_navigation():
                from .qt_project_navigation import page_state
                root = next(item for name, item in record.observed_ancestors if name == "QuickStart")
                return page_state(root, record.window, record.window_key, navigation)

            def preflight_navigation():
                if self.project_navigation(record) != navigation:
                    raise PreconditionError("project_navigation_changed",
                        "The observed QuickStart tab changed before input. No event was queued.")
            return self.perform(ctx, args, record, None, verify=verify_navigation,
                                preflight=preflight_navigation,
                                dispatch_mode="post_project_navigation")
        if record.role == "named_side_button" and record.state["object_name"] == "side_button_quickActions":
            from .qt_quick_actions import panel_state
            panel_before = None

            def preflight():
                nonlocal panel_before
                observed = panel_state(record.window, record.window_key)
                if panel_before is None:
                    panel_before = observed
                elif (panel_before.get("available") and (not observed.get("available")
                        or observed["effective_visible"] != panel_before["effective_visible"])):
                    raise PreconditionError("quick_actions_panel_changed",
                        "Quick Actions visibility changed before posting; observe again. No event was queued.")

            def verify():
                observed = panel_state(record.window, record.window_key)
                available = panel_before.get("available") and observed.get("available")
                changed = bool(available and observed["effective_visible"] != panel_before["effective_visible"])
                return {"verified": changed, "verification_scope": "quick_actions_panel_visibility_toggle",
                        "panel_before": panel_before, "panel_readback": observed,
                        "visibility_changed": changed,
                        "terminal_unverified": not available}

            return self.perform(ctx, args, record, None, verify=verify, preflight=preflight,
                                dispatch_mode="post_quick_actions")
        return self.perform(ctx, args, record, None)

    @staticmethod
    def project_navigation(record):
        """Only the two shipped QuickStart book tabs; never a caller event mode."""
        from PySide6.QtCore import QCoreApplication
        from shiboken6 import isValid
        if record.role != "mouse_area" or not record.native.inherits("QQuickMouseArea"):
            return None
        roots = [item for name, item in record.observed_ancestors if name == "QuickStart"]
        if len(roots) != 1 or not isValid(roots[0]) or roots[0].property("visible") is not True:
            return None
        labels = {
            QCoreApplication.translate("QuickStart", "Get started"):
                QCoreApplication.translate("QuickStart", "Create a new asset from a file"),
            QCoreApplication.translate("QuickStart", "Custom Project"):
                QCoreApplication.translate("QuickStart", "Create a blank project with custom settings"),
        }
        return labels.get(record.state["text"])

    def input(self, ctx, args):
        record = ctx.refs.resolve(args["control"], "sampler_qt_control")
        if record.role != "input":
            raise PreconditionError("qt_not_text_input", "This is not an observed QQuickTextInput.")
        return self.perform(ctx, args, record, args["text"])

    def input_hit(self, window, point, button=None):
        """Find a visible input receiver; decorative rectangles are transparent.

        Qt childAt returns a visual item, not necessarily a mouse receiver.
        Observe fixed Qt state in paint order, honoring clipping and bounds.
        """
        from PySide6.QtCore import Qt
        from shiboken6 import isValid
        if button is None:
            button = Qt.MouseButton.LeftButton
        visited = 0
        def visit(item, depth):
            nonlocal visited
            visited += 1
            if visited > 8192 or depth > 64:
                raise PreconditionError("qt_hit_budget", "Input hit observation exceeded its fixed bound; no event was sent.")
            if not isValid(item) or not item.isVisible() or not item.isEnabled() or item.opacity() <= 0:
                return None
            local = item.mapFromScene(point)
            inside = item.contains(local)
            if item.clip() and not inside:
                return None
            children = list(enumerate(item.childItems()))
            children.sort(key=lambda pair: (pair[1].z(), pair[0]), reverse=True)
            for _, child in children:
                found = visit(child, depth + 1)
                if found is not None:
                    return found
            # MouseArea exposes its own mouse-input enabled property. It can
            # be false while QQuickItem.isEnabled() remains true (Sampler's
            # color-dialog forwarding area). Its children are still visited;
            # only this disabled receiver is transparent to the hit test.
            if item.inherits("QQuickMouseArea") and item.property("enabled") is False:
                return None
            if item.metaObject().className() == "QQuickOverlay":
                # Qt's overlay accepts every button but ignores a press when
                # it has only a non-interactive tooltip. Keep real popup/menu
                # outside-click barriers; do not mistake tooltip decoration
                # for an input receiver blocking the whole application.
                blocking = False
                for child in item.childItems():
                    if not child.isVisible():
                        continue
                    parent, tooltip = child.parent(), False
                    meta = parent.metaObject() if parent is not None else None
                    for _ in range(20):
                        if meta is None:
                            break
                        if meta.className() == "QQuickToolTip":
                            tooltip = True
                            break
                        meta = meta.superClass()
                    if not tooltip:
                        blocking = True
                if not blocking:
                    return None
            if inside and item.acceptedMouseButtons() & button:
                return item
            return None
        return visit(window.contentItem(), 0)

    def require_hit(self, record, state, hit_target=None, button=None):
        try:
            return self._require_hit(record, state, hit_target, button)
        except RuntimeError as exc:
            # Hit testing sends no input. A disappearing native Qt wrapper
            # must not be reported as a partially applied document mutation.
            import traceback
            raise PreconditionError("qt_hit_reference_expired",
                "A Qt object changed during hit testing; observe again before input.",
                {"frames": [{"function": frame.name, "line": frame.lineno}
                            for frame in traceback.extract_tb(exc.__traceback__)[-4:]]}) from exc

    def _require_hit(self, record, state, hit_target=None, button=None):
        from PySide6.QtCore import QPointF
        from shiboken6 import isValid
        point = QPointF(*state["center"])
        if not (0 <= point.x() < record.window.width() and 0 <= point.y() < record.window.height()):
            raise PreconditionError("qt_control_offscreen", "The observed center lies outside its window.")
        hit = self.input_hit(record.window, point, button)
        hit_state = {"class": hit.metaObject().className(), "object_name": hit.objectName(),
                     "accepted_mouse_buttons": int(hit.acceptedMouseButtons().value),
                     "geometry": self.state(hit, "mouse_area")["geometry"],
                     "target_geometry": state["geometry"]} if hit is not None else {"class": None}
        receiver = hit_target if hit_target is not None else record.native
        if receiver is None or not isValid(receiver):
            raise PreconditionError("qt_control_deleted", "The observed input receiver no longer exists.")
        for _ in range(32):
            if self.same_window(hit, receiver):
                return
            hit = hit.parentItem() if hit is not None else None
        raise PreconditionError("qt_control_occluded", "The observed control is covered or clipped; no event was sent.", hit_state)

    def perform(self, ctx, args, record, text, *, verify=None, preflight=None, job_kind=None, verify_timeout=4,
                double_click=False, hit_target=None, mouse_button="left", commit_key="return", before_delivery=None,
                dispatch_mode="qtest"):
        from PySide6.QtCore import QTimer, QPointF, Qt, QCoreApplication
        from PySide6.QtGui import QInputMethodEvent, QKeySequence
        from .qt_input import qtest as _qtest
        QTest = _qtest()
        # Internal domain option only. The external control tools expose no
        # arbitrary mouse button or event name argument.
        button = {"left": Qt.MouseButton.LeftButton, "right": Qt.MouseButton.RightButton}[mouse_button]
        # Internal domain choice only: export dialogs bind Return to submission.
        # Tab commits their field by focus loss without invoking that shortcut.
        commit_button = {"return": Qt.Key.Key_Return, "tab": Qt.Key.Key_Tab}[commit_key]
        before = self.validate(record, action=True)
        # Internal fixed workaround only; no public event/dispatch argument.
        posted_dispatch = dispatch_mode in ("post_quick_actions", "post_project_navigation")
        allowed_post = ((dispatch_mode == "post_quick_actions" and record.role == "named_side_button"
                         and before["object_name"] == "side_button_quickActions")
                        or (dispatch_mode == "post_project_navigation" and self.project_navigation(record) is not None))
        if dispatch_mode not in ("qtest", "post_quick_actions", "post_project_navigation") or (posted_dispatch and (
                text is not None or double_click or mouse_button != "left" or hit_target is not None
                or not allowed_post
                or not record.native.inherits("QQuickMouseArea"))):
            raise PreconditionError("qt_dispatch_unsupported", "Queued mouse input is restricted to the observed Quick Actions side button or fixed QuickStart book tabs.")
        if args["expected_text"] != before["text"] or args["expected_object_name"] != before["object_name"]:
            raise PreconditionError("qt_expectation_mismatch", "Expected label and object name must match the observed control exactly.")
        if "expected_checked" in args and before.get("checked") != args["expected_checked"]:
            raise PreconditionError("qt_expectation_mismatch", "The button checked state changed.")
        if text is not None and (before.get("read_only") or before.get("echo_mode") != 0):
            raise PreconditionError("qt_text_input_protected", "Read-only and password inputs are not supported.")
        self.require_hit(record, before, hit_target, button)
        if preflight is not None:
            preflight()
        job = ctx.jobs.create(job_kind or ("sampler_ui_input" if text is not None else "sampler_ui_activate"))
        job.start()
        readback_deadline = time.monotonic() + verify_timeout
        delivered = False
        posted_events = 0

        def delivery_data():
            if posted_dispatch:
                return {"event_queued": posted_events == 2, "posted_mouse_event_count": posted_events,
                        "event_delivered": None, "delivery_status": "queued_delivery_unconfirmed",
                        "dispatch_mode": dispatch_mode}
            return {"event_delivered": True}

        event_description = "Mouse events were queued; delivery is unconfirmed" if posted_dispatch else "The event was delivered"
        def alive():
            if self.a._closed or job.state not in {"queued", "running"}:
                return False
            ctx.sync_document(fingerprint=False)
            return (not self.a._closed and job.state in {"queued", "running"}
                    and ctx.document_id == job.document)

        def readback():
            from shiboken6 import isValid
            from . import phases
            try:
                phases.record("ui.control.readback.begin")
                if not alive():
                    return
                if verify is not None:
                    phases.record("ui.control.semantic.begin")
                    semantic = verify()
                    phases.record("ui.control.semantic.end")
                    if not alive():
                        return
                    if semantic.get("terminal_unverified") is True:
                        job.finish("outcome_unknown", data={**delivery_data(),
                            "readback": semantic, "feature_result_verified": False,
                            "automatic_retry": False}, error={
                            "code": "ui_native_readback_unavailable",
                            "message": event_description + "; native verification is unavailable. Do not replay automatically."})
                    elif semantic.get("verified") is True:
                        job.succeed({**delivery_data(), "before": before,
                                     "feature_result_verified": True, **semantic})
                    elif time.monotonic() < readback_deadline:
                        QTimer.singleShot(100, self.a.callback(readback))
                    else:
                        job.finish("outcome_unknown", data={**delivery_data(), "readback": semantic,
                            "feature_result_verified": False, "automatic_retry": False}, error={"code": "ui_domain_readback_mismatch",
                            "message": event_description + "; the requested domain result was not confirmed. Do not replay automatically."})
                    return
                state = self.state(record.native, record.role, record.label) if isValid(record.native) else None
                if posted_dispatch:
                    job.finish("outcome_unknown", data={**delivery_data(), "readback": state, "before": before,
                        "feature_result_verified": False, "automatic_retry": False}, error={
                        "code": "ui_native_readback_unavailable",
                        "message": "Mouse events were queued; delivery and panel toggle are unconfirmed. Do not replay automatically."})
                elif text is not None and (state is None or state["text"] != text):
                    job.fail("ui_input_readback_mismatch", "The input event did not produce the requested text.", {"readback": state})
                else:
                    job.succeed({"event_delivered": True, "readback": state, "before": before,
                        "text_verified": text is not None, "feature_result_verified": False,
                        "completion": "queued_Qt_event_and_next_event_loop_readback"})
            except Exception as exc:
                if posted_events or (verify is not None and delivered):
                    job.finish("outcome_unknown", error={"code": "ui_readback_failed", "message": str(exc)},
                        data={**delivery_data(), "feature_result_verified": False, "automatic_retry": False})
                else:
                    job.fail("ui_readback_failed", str(exc))
        def apply():
            nonlocal delivered, posted_events
            from . import phases
            try:
                if not alive():
                    return
                current = self.validate(record, action=True)
                if preflight is not None:
                    preflight()
                    if not alive():
                        return
                    # Domain SDK reads and UI witnesses may invalidate a Qt
                    # wrapper or change layout. Reacquire and guard the exact
                    # observed control again after those reads, before input.
                    current = self.validate(record, action=True)
                if "expected_checked" in args and current.get("checked") != args["expected_checked"]:
                    raise PreconditionError("qt_expectation_mismatch", "Button state changed before event delivery.")
                # A popup can appear between request acceptance and this queued
                # callback. Re-observe immediately before either click or focus.
                self.require_hit(record, current, hit_target, button)
                # Generic observed controls can also create/delete/import assets.
                # Named duplicate, conversion and history use this same path.
                self.a.invalidate_project_assets("qt_control_event")
                if before_delivery is not None:
                    before_delivery()
                if text is None:
                    if posted_dispatch:
                        from .qt_quick_actions import mouse_events
                        events = mouse_events(record.window, current["center"])
                        phases.record("ui.control.mouse.post.begin")
                        for event in events:
                            QCoreApplication.postEvent(record.window, event)
                            posted_events += 1
                        phases.record("ui.control.mouse.post.end")
                    else:
                        delivered = True
                        click = QTest.mouseDClick if double_click else QTest.mouseClick
                        phases.record("ui.control.mouse.begin")
                        click(record.window, button, Qt.KeyboardModifier.NoModifier,
                              QPointF(*before["center"]).toPoint())
                        phases.record("ui.control.mouse.end")
                else:
                    if current.get("read_only") or current.get("echo_mode") != 0:
                        raise PreconditionError("qt_text_input_protected", "The input became read-only or protected before event delivery.")
                    record.native.forceActiveFocus(Qt.FocusReason.OtherFocusReason)
                    if not record.native.hasActiveFocus():
                        raise PreconditionError("ui_focus_failed", "The observed text input did not acquire Qt focus.")
                    QTest.keySequence(record.window, QKeySequence(QKeySequence.StandardKey.SelectAll))
                    event = QInputMethodEvent()
                    event.setCommitString(text)
                    delivered = True
                    QCoreApplication.sendEvent(record.native, event)
                    if args.get("commit", False):
                        # Text delivery can run application handlers. Never
                        # commit a different document/editor after reentry.
                        from shiboken6 import isValid, getCppPointer
                        if not alive():
                            return
                        if not isValid(record.native) or not record.native.hasActiveFocus():
                            raise PreconditionError("ui_commit_focus_changed", "Text was delivered, but the original editor lost focus; The commit key was not sent.")
                        owner = record.native.window()
                        if owner is None or not isValid(owner) or getCppPointer(owner)[0] != record.window_key:
                            raise PreconditionError("ui_commit_window_changed", "Text was delivered, but the original owning window changed; The commit key was not sent.")
                        self.require_foreground(owner)
                        state = self.state(record.native, record.role, record.label)
                        if state.get("text") != text or state.get("read_only") or state.get("echo_mode") != 0:
                            raise PreconditionError("ui_commit_editor_changed", "The original editor no longer contains the requested editable text; The commit key was not sent.")
                        QTest.keyClick(owner, commit_button)
                QTimer.singleShot(200, self.a.callback(readback))
            except Exception as exc:
                if posted_events or (verify is not None and delivered):
                    job.finish("outcome_unknown", error={"code": getattr(exc, "code", "ui_event_failed"), "message": str(exc)},
                        data={"event_completion_unconfirmed": True, "automatic_retry": False,
                              **(delivery_data() if posted_dispatch else {})})
                else:
                    job.fail(getattr(exc, "code", "ui_event_failed"), str(exc),
                             {"event_completion_unconfirmed": delivered,
                              "precondition": getattr(exc, "data", None)})
        QTimer.singleShot(50, self.a.callback(apply))
        return job.accepted({"completion": ("guarded_posted_Qt_mouse_events_then_semantic_readback" if posted_dispatch
                                           else "guarded_Qt_event_then_readback"), "feature_result_verified": False,
                             **({"dispatch_mode": dispatch_mode, "event_queued": False,
                                 "event_delivered": None} if posted_dispatch else {})})

    @staticmethod
    def _local_point(item, scene):
        value = item.mapFromScene(scene)
        return value.x(), value.y()
