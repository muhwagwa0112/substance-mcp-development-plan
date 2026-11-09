"""Small Qt relay retained across domain reloads, like qt_lifetime.

The relay owns no native control. Its current owner is detached before reload;
keeping this class imported avoids registering repeated PySide QObject types.
"""
from PySide6.QtCore import QObject, QEvent


class DragRelay(QObject):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner

    def eventFilter(self, watched, event):
        owner = self.owner
        if owner is None:
            return False
        owned_drag_event = (owner.running and event.type() in (
            QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop)
            and event.source() is owner.view)
        try:
            return owner.event(watched, event)
        except Exception as exc:
            if owned_drag_event:
                event.ignore()
            owner.failed(exc)
            # A guard exception must not deliver this same owned Drop to the
            # native handler after requesting cancellation. Unrelated events
            # continue through the application's normal event filters.
            return owned_drag_event
