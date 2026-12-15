"""Observe native layer drag contracts without synthesizing unsupported moves."""
import hashlib
import json
import uuid
from PySide6.QtCore import QObject, QEvent, QTimer, Qt
from PySide6.QtWidgets import QApplication, QWidget
from substance_painter import layerstack
from painter_mcp_contract.layer_drag import TOOLS
from ..errors import PainterError
from . import ui, layers


def _location(uid):
    node = layerstack.get_node_by_uid(uid)
    parent = node.get_parent()
    return {"uid": uid, "parent_uid": parent.uid() if parent is not None else None,
            "stack_id": node.get_stack().stack_id, "name": node.get_name()}


def _layer_owner(widget):
    current = widget
    for _ in range(128):
        if not isinstance(current, QWidget):
            return None
        if current.metaObject().className() == ui._LAYER_CLASS:
            return current if ui._root().isAncestorOf(current) else None
        current = current.parentWidget()
    return None


class DragObservation(QObject):
    def __init__(self, ctx, node, view):
        super().__init__()
        self.ctx, self.view = ctx, view
        self.uid, self.document = node.uid(), ctx.document_id
        self.id = str(uuid.uuid4())
        self.state = "listening"
        self.before = _location(self.uid)
        self.after = None
        self.events = []
        self.payloads = {}
        self.completion_scheduled = False
        self.events_truncated = False
        QApplication.instance().installEventFilter(self)

    def close(self):
        QApplication.instance().removeEventFilter(self)
        if self.state == "listening":
            self.state = "stopped"

    def snapshot(self):
        return {"observation_id": self.id, "state": self.state, "document": self.document,
                "before": self.before, "after": self.after, "current_location": _location(self.uid),
                "events": self.events, "events_truncated": self.events_truncated}

    def eventFilter(self, receiver, event):
        drag_types = {QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop}
        mouse_types = {QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease}
        if event.type() not in drag_types | mouse_types:
            return False
        try:
            if self.ctx.document_id != self.document:
                self.state = "document_changed"
                self.close()
                return False
            owner = _layer_owner(receiver)
            if owner is None:
                return False
            if event.type() in drag_types:
                sender = event.source()
                if _layer_owner(sender) is not owner:
                    return False
            elif event.type() == QEvent.Type.MouseMove:
                if not (event.buttons() & Qt.MouseButton.LeftButton):
                    return False
            elif event.button() != Qt.MouseButton.LeftButton:
                return False
            selected = layerstack.get_selected_nodes(layerstack.get_node_by_uid(self.uid).get_stack())
            critical = event.type() in {QEvent.Type.Drop, QEvent.Type.MouseButtonRelease}
            if len(self.events) >= 128:
                self.events_truncated = True
                if not critical:
                    return False
                # Preserve terminal evidence even after a long drag's move stream.
                index = next((i for i, old in enumerate(self.events)
                              if old.get("type") in {"MouseMove", "DragMove"}), 0)
                self.events.pop(index)
            formats = []
            mime = event.mimeData() if event.type() in drag_types else None
            for format in mime.formats()[:32] if mime is not None else []:
                data = bytes(mime.data(format))
                entry = {"format": format, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                if len(data) <= 1024 * 1024:
                    self.payloads[format] = data
                if len(data) <= 65536:
                    try:
                        entry["json"] = json.loads(data.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        entry["hex_prefix"] = data[:64].hex()
                formats.append(entry)
            point = event.position()
            item = {"type": event.type().name, "receiver": ui._object_info(self.ctx, receiver),
                    "position": [point.x(), point.y()], "formats": formats,
                    "selected_uids": [node.uid() for node in selected]}
            if event.type() in drag_types:
                item["proposed_action"] = str(event.proposedAction())
                item["source"] = ui._object_info(self.ctx, event.source())
                item["mime_object"] = ui._inspect_object(self.ctx, mime, limit=32)
            else:
                global_point = event.globalPosition()
                item.update(global_position=[global_point.x(), global_point.y()], buttons=str(event.buttons()))
            self.events.append(item)
            if critical and not self.completion_scheduled:
                self.completion_scheduled = True
                def after_drop():
                    try:
                        self.after = _location(self.uid)
                        targeted = self.after != self.before
                        self.state = ("observed_drop" if targeted else "observed_drop_without_target_change") if any(e["type"] == "Drop" for e in self.events) else "observed_release"
                    except Exception as exc:
                        self.after = {"error": type(exc).__name__, "message": str(exc)}
                        self.state = "source_uid_missing"
                    self.close()
                QTimer.singleShot(50, after_drop)
        except Exception as exc:
            self.events.append({"observation_error": type(exc).__name__, "message": str(exc)})
        return False  # Never consume or change the native gesture.


def observe(ctx, args):
    observation = getattr(ctx, "layer_drag_observation", None)
    if args["action"] == "start":
        if "node" not in args:
            raise PainterError("missing_node", "Starting an observation requires a native layer reference.")
        node = layers._node(ctx, args["node"], layerstack.LayerNode)
        view, _ = ui._layer_view()
        if observation is not None:
            observation.close()
        observation = DragObservation(ctx, node, view)
        ctx.layer_drag_observation = observation
        ctx.runtime_cleanup.append(observation.close)
    elif observation is None:
        raise PainterError("no_drag_observation", "Start a scoped native layer observation first.")
    if args["action"] == "stop":
        observation.close()
    return observation.snapshot()



def register(registry):
    registry.add(TOOLS[0], observe)
