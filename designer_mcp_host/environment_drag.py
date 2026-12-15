"""One real mouse gesture starts a Qt/OLE local-file URI drag.

Manual delivery waits for one real gesture. Optional automatic delivery uses
the common bounded foreground PointerDrag, with its original interruption and
occlusion guards. Qt dispatches the real drag; no fabricated drop events,
source-model moves, foreground activation, clipboard or forced acceptance.
"""
import time

from PySide6.QtCore import QEvent, QMimeData, QPoint, QTimer, Qt
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import QApplication

from substance_mcp_common.errors import PreconditionError
from ._qt_drag_relay import DragRelay


class EnvironmentURIDrag:
    def __init__(self, adapter, panel, view, target, index, urls, guard, facts, automatic=False):
        self.adapter, self.panel, self.view, self.target = adapter, panel, view, target
        self.index, self.urls, self.guard, self.facts = index, urls, guard, facts
        self.viewport = view.viewport()
        self.started = self.running = self.closed = False
        self.press = None
        self.drag = None
        self.drop_seen = False
        self.events = []
        self.pending_error = None
        self.cancel_requested = False
        self.automatic = automatic
        self.pointer = None
        self.pointer_start = None
        self.completed_drag = None
        self.visibility_guard = None
        self.last_pointer_moves = 0
        self.last_pointer_progress = time.monotonic()
        self.job = adapter.ctx.jobs.create("designer_viewer_environment_uri_drag")
        self.relay = DragRelay(self)
        self.timer = QTimer()
        self.timer.setInterval(200)
        self.timer.timeout.connect(self.tick)
        self.deadline = time.monotonic() + 120
        self.job.add_cleanup(self.close)
        self.job.set_cancel(self.cancel)

    def document_current(self):
        if self.closed or self.job.state in ("succeeded", "failed", "cancelled", "outcome_unknown"):
            return False
        # Context.document_id is cached between requests. Native UI package
        # lifecycle changes must be synchronized before queued input, native
        # Drop dispatch, and every completion path, without graph fingerprint.
        # sync_document may invalidate this job and invoke close immediately.
        self.adapter.ctx.sync_document(fingerprint=False)
        return (not self.closed and self.job.document == self.adapter.ctx.document_id
                and self.job.state not in ("succeeded", "failed", "cancelled", "outcome_unknown"))

    def arm(self):
        if not self.document_current():
            raise PreconditionError("document_changed", "The document ended before its environment gesture was armed.")
        self.guard()
        rect = self.view.visualRect(self.index)
        clipped = rect.intersected(self.viewport.rect())
        if clipped.isEmpty() or clipped != rect or not self.view.selectionModel().isSelected(self.index):
            raise PreconditionError("environment_drag_source_hidden", "Select and reveal the exact full Library item before arming its URI drag.")
        point = rect.center()
        if self.view.indexAt(point) != self.index:
            raise PreconditionError("environment_drag_source_changed", "The visible source point no longer resolves to this exact Library item.")
        origin = self.viewport.mapToGlobal(rect.topLeft())
        source = self.viewport.mapToGlobal(point)
        destination = self.target.mapToGlobal(QPoint(self.target.width() // 2, self.target.height() // 2))
        self.facts.update(source_screen_point=[source.x(), source.y()],
                          source_screen_rect=[origin.x(), origin.y(), rect.width(), rect.height()],
                          destination_screen_point=[destination.x(), destination.y()])
        self.source_geometry = (origin.x(), origin.y(), rect.width(), rect.height())
        if self.automatic:
            from substance_mcp_common.pointer_drag import PointerDrag
            from substance_mcp_common.window_target import describe
            from substance_mcp_common.windows_capture import _api, _rectangle, _visible
            root = self.adapter.qt_window().window()
            native = describe(root)
            if int(root.winId()) != native["hwnd"]:
                raise PreconditionError("native_drag_root_unavailable", "The actual Qt top-level is not the verified own native GA_ROOT; no input was sent.")
            if root.devicePixelRatioF() != 1:
                raise PreconditionError("native_drag_dpi_profile", "This observed physical gesture adapter requires host DPR 1; no input was sent.")
            user, _ = _api()
            client_rectangle = _rectangle(user, root, root)
            target_rectangle = _rectangle(user, root, self.target)
            def visible():
                if (_rectangle(user, root, root) != client_rectangle
                        or _rectangle(user, root, self.target) != target_rectangle):
                    raise PreconditionError("native_drag_geometry_changed", "The observed own root or target moved before the gesture finished.")
                # Use the original shared Z-order/foreground/modal guards.
                # Do not exempt transparent, managed or same-process overlays.
                _visible(user, root, root, client_rectangle)
                _visible(user, root, self.viewport, self.source_geometry)
                _visible(user, root, self.target, target_rectangle)
            self.visibility_guard = visible
            visible()
            hints = QApplication.styleHints()
            # The common driver verifies the exact native root's foreground,
            # window rectangle, hit PID, no held input, and human interruption.
            # Its worker uses Win32 only; no Qt/SDK work leaves this GUI thread.
            self.pointer = PointerDrag(native["hwnd"], (source.x(), source.y()),
                                       (destination.x(), destination.y()),
                                       client_rectangle,
                                       self.source_geometry, hints.startDragDistance(), hints.startDragTime())
            self.pointer_start = QTimer()
            self.pointer_start.setSingleShot(True)
            self.pointer_start.timeout.connect(self.start_pointer)
            self.deadline = time.monotonic() + 15
        self.facts.update(gesture_delivery="bounded_Windows_PointerDrag" if self.automatic else "caller_normal_UI_gesture",
                          automatic=self.automatic, foreground_activation_by_adapter=False,
                          native_guards_unchanged=True)
        QApplication.instance().installEventFilter(self.relay)
        self.timer.start()
        self.job.start()
        phase = "queued_bounded_pointer_gesture" if self.automatic else "awaiting_real_source_mouse_gesture"
        self.job.update(data={**self.facts, "phase": phase, "expires_seconds": 15 if self.automatic else 120})
        if self.pointer_start is not None:
            self.pointer_start.start(0)
        return self.job.accepted({**self.facts, "phase": phase,
                                  "cancellable": True, "input_dispatch": "queued" if self.automatic else "caller_required",
                                  "environment_binding_verified": False})

    def start_pointer(self):
        try:
            if self.document_current():
                self.guard()
                self.visibility_guard()
                self.pointer.start()
        except Exception as exc:
            self.failed(exc)

    def observe_exec_loop(self):
        # Runs only when Qt actually pumps the nested QDrag.exec loop. This is
        # not a fabricated native DragStarted signal or drop acceptance.
        if self.running and self.pointer is not None and not self.closed:
            self.pointer.drag_observed.set()
            self.facts["drag_start_observation"] = "real_mouse_threshold_and_QDrag_exec_nested_event_loop"

    def event(self, watched, event):
        if self.closed:
            return False
        event_type = event.type()
        if event_type == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.cancel()
            return False
        if self.running and event_type in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            # The application-wide filter owns only this source's active drag.
            # Other native drags must not be consumed or interpreted as ours.
            if event.source() is not self.view:
                return False
            if not self.document_current():
                event.ignore()
                return True
            if event.source() is self.view and event_type == QEvent.Type.Drop and not self.adapter.within(watched, self.target):
                # Reject an unintended same-process destination. Do not force
                # the requested target to accept any format or action.
                event.ignore()
                self.failed(PreconditionError("environment_drag_wrong_target", "The drop was outside the explicitly armed viewer target."))
                return True
            if event.source() is self.view and self.adapter.within(watched, self.panel):
                exact_urls = [url.toString() for url in event.mimeData().urls()]
                if exact_urls != [url.toString() for url in self.urls]:
                    # Cancellation alone does not suppress the current event:
                    # returning False would still deliver a changed payload
                    # to Designer's native drop handler.
                    event.ignore()
                    self.failed(PreconditionError("environment_drag_payload_changed", "The active native drag payload changed."))
                    return True
                if len(self.events) < 32:
                    self.events.append({"type": event_type.name, "class": watched.metaObject().className(),
                                        "proposed_action": event.proposedAction().name,
                                        "position": [event.position().x(), event.position().y()]})
                if event_type == QEvent.Type.Drop and (watched is self.target or self.adapter.within(watched, self.target)):
                    self.drop_seen = True
            return False  # The native handler alone chooses acceptance.
        if watched is not self.viewport or self.started:
            return False
        if event_type == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            if not self.document_current():
                return True
            self.guard()
            rect = self.view.visualRect(self.index)
            origin = self.viewport.mapToGlobal(rect.topLeft())
            if (origin.x(), origin.y(), rect.width(), rect.height()) != self.source_geometry:
                raise PreconditionError("environment_drag_source_moved", "The source item's observed geometry changed before its real gesture.")
            if self.view.indexAt(event.position().toPoint()) != self.index:
                self.failed(PreconditionError("environment_drag_source_changed", "Mouse press was outside the explicitly armed Library item."))
                return False
            self.press = event.position().toPoint()
            return True  # Do not start the Library model's independent row drag.
        if event_type == QEvent.Type.MouseMove and self.press is not None:
            if not self.document_current():
                return True
            if not event.buttons() & Qt.MouseButton.LeftButton:
                return False
            if (event.position().toPoint() - self.press).manhattanLength() < QApplication.startDragDistance():
                return True
            self.guard()
            self.started, self.running = True, True
            mime = QMimeData()
            mime.setUrls(self.urls)  # Only exact native-declared local-file URIs.
            self.drag = QDrag(self.view)
            self.drag.setMimeData(mime)
            if self.pointer is not None:
                QTimer.singleShot(0, self.observe_exec_loop)
            self.job.update(data={**self.facts, "phase": "native_QDrag_exec", "submitted_mime_formats": list(mime.formats())})
            try:
                result = self.drag.exec(Qt.DropAction.CopyAction | Qt.DropAction.LinkAction, Qt.DropAction.CopyAction)
            finally:
                self.running = False
                if self.pointer is not None:
                    self.pointer.cancel_sent.set()
                if self.closed:
                    self.release_drag()
            data = {**self.facts, "native_drop_action": result.name, "native_target_drop_observed": self.drop_seen,
                    "native_drop_accepted": result in (Qt.DropAction.CopyAction, Qt.DropAction.LinkAction),
                    "native_drag_events": self.events, "environment_binding_verified": False,
                    "gpu_effect_verified": False, "source_rows_moved_by_adapter": False,
                    "changes_applied": "unknown", "automatic_replay_safe": False,
                    "verification_scope": "Qt_OLE_drag_result_and_exact_viewer_drop_event_only"}
            self.completed_drag = data
            if self.pointer is None or self.pointer.done.is_set():
                self.finish_drag()
            return True
        if event_type == QEvent.Type.MouseButtonRelease and self.press is not None:
            # Automatic input's owned LEFTUP can reach Qt before its worker
            # unhooks and sets done. Use the deferred failure path too.
            self.failed(PreconditionError("environment_drag_not_started", "The real source gesture ended before the native drag threshold."))
            return True
        return False

    def tick(self):
        try:
            if not self.document_current():
                return
            if self.pointer is not None:
                if self.pending_error is None and not self.cancel_requested:
                    self.visibility_guard()
                if self.pointer.moves != self.last_pointer_moves:
                    self.last_pointer_moves = self.pointer.moves
                    self.last_pointer_progress = time.monotonic()
                if self.pointer.cancelled.is_set() and self.pending_error is None and not self.cancel_requested:
                    raise PreconditionError("native_drag_interrupted", self.pointer.reason or "The bounded pointer gesture was interrupted.")
                if self.running and time.monotonic() - self.last_pointer_progress > 3:
                    # A blocked Python worker/GIL or native loop is a failure,
                    # not permission to replace it with another input route.
                    raise PreconditionError("native_drag_progress_stalled", "The scoped pointer made no progress during QDrag.exec; cancelling the owned native drag without a GIL/input workaround.")
                if not self.running and self.pointer.done.is_set():
                    if self.pending_error is not None:
                        self.failed(self.pending_error)
                    elif self.cancel_requested:
                        self.job.finish("cancelled", self.cancel_result())
                    elif self.completed_drag is not None:
                        self.finish_drag()
                    else:
                        self.failed(PreconditionError("native_drag_not_observed", "The pointer gesture ended before this owner's QDrag.exec was observed."))
                    return
            if time.monotonic() >= self.deadline:
                raise PreconditionError("environment_drag_timeout", "The bounded native URI gesture expired; it is never replayed.")
            if not self.running and self.completed_drag is None and self.pending_error is None and not self.cancel_requested:
                self.guard()
        except Exception as exc:
            self.failed(exc)

    def failed(self, exc):
        if self.closed or self.job.state in ("succeeded", "failed", "cancelled", "outcome_unknown"):
            return
        if self.pending_error is None:
            self.pending_error = exc
        exc = self.pending_error
        if self.pointer is not None:
            self.pointer.cancel(getattr(exc, "code", "environment_uri_drag_failed"))
        if self.running:
            QDrag.cancel()  # Only this owner's currently executing native drag.
        else:
            if self.pointer is not None:
                self.pointer.cancel_sent.set()
                if self.pointer.thread is not None and not self.pointer.done.is_set():
                    return  # Keep the owner until the owned button/hooks release.
            self.job.fail(getattr(exc, "code", "environment_uri_drag_failed"), str(exc),
                          {**self.facts, **(self.completed_drag or {}), "native_drag_events": self.events,
                           "pointer_input": self.pointer.result if self.pointer else None,
                           "changes_applied": "unknown" if self.started else False, "automatic_replay_safe": False})

    def finish_drag(self):
        if not self.document_current():
            return
        data = {**self.completed_drag, "pointer_input": self.pointer.result if self.pointer else None}
        if self.pending_error is not None:
            self.failed(self.pending_error)
        elif self.cancel_requested or self.job.state == "cancelling":
            self.job.finish("cancelled", self.cancel_result())
        elif self.pointer is not None and not (self.pointer.result or {}).get("input_delivered"):
            self.job.fail("native_drag_input_incomplete", "The bounded pointer did not complete; inspect its native result and scene binding before another write.", data)
        elif not data["native_drop_accepted"] or not self.drop_seen:
            # Designer 16.0.7 changes bindings even while returning IgnoreAction.
            self.job.finish("outcome_unknown", data, {
                "code": "environment_binding_readback_required",
                "message": "Qt did not confirm a drop at the explicit target. Native changes may remain, including after IgnoreAction. Save/read the native scene binding before another write; never replay this drag automatically."})
        else:
            self.job.succeed({**data, "next": "Save/read the actual native scene binding and compare GPU captures, then restore. Drag acceptance alone does not complete an environment edit."})

    def cancel(self):
        if self.closed or self.job.state in ("succeeded", "failed", "cancelled", "outcome_unknown"):
            return True
        self.cancel_requested = True
        if self.pointer is not None:
            self.pointer.cancel("cancel_requested")
        if self.running:
            QDrag.cancel()
        else:
            if self.pointer is not None:
                self.pointer.cancel_sent.set()
                if self.pointer.thread is not None and not self.pointer.done.is_set():
                    return True
            self.job.finish("cancelled", self.cancel_result())
        return True

    def cancel_result(self):
        return {**self.facts, **(self.completed_drag or {}),
                "pointer_input": self.pointer.result if self.pointer else None,
                "cancelled_before_native_drag": not self.started,
                "native_changes_may_remain": self.started,
                "changes_applied": "unknown" if self.started else False,
                "automatic_replay_safe": False}

    def close(self):
        if self.closed:
            return
        if self.running:
            QDrag.cancel()
        if self.pointer is not None:
            self.pointer.cancel_sent.set()
            self.pointer.close()
        if self.pointer_start is not None:
            self.pointer_start.stop()
            self.pointer_start.deleteLater()
        self.closed = True
        self.timer.stop()
        self.timer.deleteLater()
        QApplication.instance().removeEventFilter(self.relay)
        self.relay.owner = None
        self.relay.deleteLater()
        if not self.running:
            self.release_drag()
        if getattr(self.adapter, "_environment_uri_drag", None) is self:
            self.adapter._environment_uri_drag = None

    def release_drag(self):
        import shiboken6
        if self.drag is not None and shiboken6.isValid(self.drag):
            self.drag.deleteLater()
        self.drag = None
