"""Qt input adapter with transparent QtGui fallback when Sampler omits Qt6Test.dll (6.1.0+)."""


class _QtGuiInputFallback:
    """Drop-in subset of PySide6.QtTest.QTest using public QtGui events and QCoreApplication.sendEvent."""

    @staticmethod
    def _mouse(window, event_type, button, buttons, modifiers, pos, ts_offset=0):
        from PySide6.QtCore import QCoreApplication, QPointF
        from PySide6.QtGui import QMouseEvent

        local = QPointF(pos) if not isinstance(pos, QPointF) else pos
        global_pos = window.mapToGlobal(local)
        ev = QMouseEvent(event_type, local, local, global_pos, button, buttons, modifiers)
        base_ts = ev.point(0).timestamp()
        ev.setTimestamp(base_ts + 1 + ts_offset)
        QCoreApplication.sendEvent(window, ev)

    @classmethod
    def mousePress(cls, window, button, modifiers=None, pos=None, delay=-1):
        from PySide6.QtCore import QEvent, QPoint, Qt
        mods = Qt.KeyboardModifier.NoModifier if modifiers is None else modifiers
        pt = QPoint(0, 0) if pos is None else pos
        cls._mouse(window, QEvent.Type.MouseButtonPress, button, button, mods, pt, ts_offset=0)

    @classmethod
    def mouseRelease(cls, window, button, modifiers=None, pos=None, delay=-1):
        from PySide6.QtCore import QEvent, QPoint, Qt
        mods = Qt.KeyboardModifier.NoModifier if modifiers is None else modifiers
        pt = QPoint(0, 0) if pos is None else pos
        cls._mouse(window, QEvent.Type.MouseButtonRelease, button, Qt.MouseButton.NoButton, mods, pt, ts_offset=1)

    @classmethod
    def mouseMove(cls, window, pos, delay=-1):
        from PySide6.QtCore import QEvent, Qt
        cls._mouse(window, QEvent.Type.MouseMove, Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton,
                   Qt.KeyboardModifier.NoModifier, pos, ts_offset=1)

    @classmethod
    def mouseClick(cls, window, button, modifiers=None, pos=None, delay=-1):
        cls.mousePress(window, button, modifiers, pos)
        cls.mouseRelease(window, button, modifiers, pos)

    @classmethod
    def mouseDClick(cls, window, button, modifiers=None, pos=None, delay=-1):
        from PySide6.QtCore import QEvent, QPoint, Qt
        mods = Qt.KeyboardModifier.NoModifier if modifiers is None else modifiers
        pt = QPoint(0, 0) if pos is None else pos
        cls._mouse(window, QEvent.Type.MouseButtonPress, button, button, mods, pt, ts_offset=0)
        cls._mouse(window, QEvent.Type.MouseButtonRelease, button, Qt.MouseButton.NoButton, mods, pt, ts_offset=1)
        cls._mouse(window, QEvent.Type.MouseButtonDblClick, button, button, mods, pt, ts_offset=2)
        cls._mouse(window, QEvent.Type.MouseButtonRelease, button, Qt.MouseButton.NoButton, mods, pt, ts_offset=3)

    @staticmethod
    def keyClick(window, key, modifiers=None, delay=-1):
        from PySide6.QtCore import QCoreApplication, QEvent, Qt
        from PySide6.QtGui import QKeyEvent

        mods = Qt.KeyboardModifier.NoModifier if modifiers is None else modifiers
        text = ""
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            text = "\r"
        elif key == Qt.Key.Key_Tab:
            text = "\t"
        press = QKeyEvent(QEvent.Type.KeyPress, key, mods, text)
        release = QKeyEvent(QEvent.Type.KeyRelease, key, mods, text)
        QCoreApplication.sendEvent(window, press)
        QCoreApplication.sendEvent(window, release)

    @classmethod
    def keySequence(cls, window, sequence):
        from PySide6.QtCore import Qt
        for i in range(sequence.count()):
            combo = sequence[i]
            key = combo.key() if hasattr(combo, "key") else Qt.Key(int(combo) & 0x01FFFFFF)
            mods = combo.keyboardModifiers() if hasattr(combo, "keyboardModifiers") else Qt.KeyboardModifier(int(combo) & ~0x01FFFFFF)
            cls.keyClick(window, key, mods)


def qtest():
    """Return PySide6.QtTest.QTest when available, else the public QtGui event fallback."""
    try:
        from PySide6.QtTest import QTest
        return QTest
    except ImportError:
        return _QtGuiInputFallback
