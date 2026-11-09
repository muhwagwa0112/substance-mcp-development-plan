"""Relative stencil gestures through the documented native S modifier."""
import math
import time
import shiboken6
from PySide6.QtCore import QEvent, Qt, QPointF
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QToolButton
from ..errors import PreconditionError
from . import paint_resources


def validate(gestures):
    clear = paint_resources._slot("stencil").findChildren(QToolButton, "clear")
    if len(clear) != 1 or not clear[0].isEnabled():
        raise PreconditionError("stencil_resource_required", "Load a stencil resource before transforming it.")
    for g in gestures:
        points = g["points"]
        if g["operation"] not in {"translate", "rotate", "scale"}:
            raise ValueError("Unknown stencil operation.")
        if not 2 <= len(points) <= 256 or any(not isinstance(p, (list, tuple)) or len(p) != 2 for p in points):
            raise ValueError("Stencil gestures require 2-256 coordinate pairs.")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               or not 0 <= v <= 1 for p in points for v in p):
            raise ValueError("Stencil gestures require at least two finite normalized viewport points.")
        if g.get("snap90") and g["operation"] != "rotate":
            raise ValueError("snap90 is available only for stencil rotation.")


class Gesture:
    def __init__(self, viewport, args):
        self.viewport, self.args = viewport, args
        self.size = (viewport.width(), viewport.height())
        self.points = args["points"]
        self.button = {"translate": Qt.MouseButton.MiddleButton, "rotate": Qt.MouseButton.LeftButton,
                       "scale": Qt.MouseButton.RightButton}[args["operation"]]
        self.index = 0
        self.held = False
        self.shift = False
        self.pressed = False
        self.sent = 0
        self.accepted = 0
        self.phase = "idle"
        self.delay_ms = 75

    def _key(self, key, pressed):
        modifiers = Qt.KeyboardModifier.ShiftModifier if self.shift else Qt.KeyboardModifier.NoModifier
        event = QKeyEvent(QEvent.Type.KeyPress if pressed else QEvent.Type.KeyRelease, key, modifiers,
                          "s" if key == Qt.Key.Key_S else "")
        QApplication.sendEvent(self.viewport, event)

    def _mouse(self, kind, point):
        local = QPointF(point[0] * (self.size[0] - 1), point[1] * (self.size[1] - 1))
        event = QMouseEvent(kind, local, self.viewport.mapToGlobal(local),
                           Qt.MouseButton.NoButton if kind == QEvent.Type.MouseMove else self.button,
                           Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else self.button,
                           Qt.KeyboardModifier.ShiftModifier if self.shift else Qt.KeyboardModifier.NoModifier)
        event.setTimestamp(int(time.monotonic() * 1000))
        QApplication.sendEvent(self.viewport, event)
        self.sent += 1
        self.accepted += int(event.isAccepted())

    def start(self):
        self.held = True
        self._key(Qt.Key.Key_S, True)
        if self.args.get("snap90"):
            self.shift = True
            self._key(Qt.Key.Key_Shift, True)
        # Let Painter process S across an event-loop turn before pressing.
        self.phase = "key_down"

    def advance(self):
        if self.phase == "key_down":
            self.pressed = True
            self._mouse(QEvent.Type.MouseButtonPress, self.points[0])
            self.phase = "dragging"
            self.delay_ms = 0
            return False
        if self.phase == "mouse_released":
            self.close()
            self.phase = "complete"
            return True
        self.index += 1
        if self.index < len(self.points):
            self._mouse(QEvent.Type.MouseMove, self.points[self.index])
            return False
        self.pressed = False
        self._mouse(QEvent.Type.MouseButtonRelease, self.points[-1])
        self.phase = "mouse_released"
        self.delay_ms = 75
        return False

    def close(self):
        if not shiboken6.isValid(self.viewport):
            self.pressed = self.held = self.shift = False
            return
        try:
            if self.pressed:
                self.pressed = False
                self._mouse(QEvent.Type.MouseButtonRelease, self.points[min(self.index, len(self.points) - 1)])
        finally:
            try:
                if self.held:
                    self.held = False
                    self._key(Qt.Key.Key_S, False)
            finally:
                if self.shift:
                    self.shift = False
                    self._key(Qt.Key.Key_Shift, False)

    def result(self):
        return {"operation": self.args["operation"], "points": self.points,
                "snap90": self.args.get("snap90", False),
                "mouse_events": {"sent": self.sent, "accepted": self.accepted},
                "transform_readback_available": False,
                "result_state": "native_input_sent_transform_requires_observation"}


