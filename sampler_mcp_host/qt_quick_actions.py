"""Fixed Quick Actions panel witness and queued mouse-event construction."""
import math


def panel_state(window, window_key):
    """Read only the observed panel identity and standard QQuickItem state.

    Missing, duplicate, deleted or incompletely searched panels are unknown,
    never evidence that the panel is closed.
    """
    from shiboken6 import getCppPointer, isValid
    from PySide6.QtQuick import QQuickItem

    unknown = {"object_name": "QuickActionsPanel", "available": False}
    try:
        if (window is None or not isValid(window) or window.objectName() != "mainWindow"
                or getCppPointer(window)[0] != window_key):
            return {**unknown, "reason": "owning_window_unavailable"}
        # The complete visual tree includes thousands of hidden library
        # delegates. Query this one fixed QObject name in native Qt, then
        # inspect only its standard item state. No model/QML properties.
        candidates = window.findChildren(QQuickItem, "QuickActionsPanel")
        if len(candidates) > 4:
            return {**unknown, "reason": "panel_ambiguous"}
        seen, matches = set(), []
        for item in candidates:
            if item is None or not isValid(item):
                return {**unknown, "reason": "panel_tree_changed"}
            key = getCppPointer(item)[0]
            if key in seen:
                continue
            seen.add(key)
            if item.objectName() == "QuickActionsPanel":
                # Observed native class: QuickActionsPanel_QMLTYPE_1149.
                # Qt assigns the numeric QMLTYPE suffix per process/load.
                native_class = item.metaObject().className()
                stem, separator, suffix = native_class.partition("_QMLTYPE_")
                owner = item.window()
                if (stem != "QuickActionsPanel" or not separator or not suffix.isdecimal()
                        or owner is None or not isValid(owner) or getCppPointer(owner)[0] != window_key):
                    return {**unknown, "reason": "panel_identity_changed"}
                opacity, ancestor = 1.0, item
                for _ in range(64):
                    if ancestor is None:
                        break
                    if not isValid(ancestor):
                        return {**unknown, "reason": "panel_tree_changed"}
                    opacity *= ancestor.opacity()
                    ancestor = ancestor.parentItem()
                if ancestor is not None or not math.isfinite(opacity):
                    return {**unknown, "reason": "panel_opacity_unavailable"}
                matches.append({"object_name": "QuickActionsPanel", "class": native_class,
                                "available": True, "visible": item.isVisible(),
                                "enabled": item.isEnabled(), "effective_opacity": opacity,
                                "effective_visible": item.isVisible() and opacity > 0})
        if len(matches) != 1:
            return {**unknown, "reason": "panel_not_observed" if not matches else "panel_ambiguous"}
        return matches[0]
    except RuntimeError:
        return {**unknown, "reason": "panel_tree_changed"}


def mouse_events(window, center):
    """Construct both events before posting either; no synchronous delivery.

    Sampler's shipped PySide6/QtGui.pyi declares this overload with localPos,
    scenePos, globalPos, button, buttons and modifiers, plus point/setTimestamp.
    For a QWindow receiver, local and scene positions are window coordinates.
    """
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    local = QPointF(*center)
    global_pos = window.mapToGlobal(local)
    left, modifiers = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    press = QMouseEvent(QEvent.Type.MouseButtonPress, local, local, global_pos, left, left, modifiers)
    # Qt 6.5/6.8 QSinglePointEvent appends a shared copy of the device's
    # persistent point. Constructing release now would also change press's
    # point state to Released. QPointerEvent.setTimestamp detaches that copy
    # via QMutableEventPoint.setTimestamp, provided the timestamp changes.
    # Advance from Qt's inherited device timestamp, without mixing clock epochs.
    timestamp = press.point(0).timestamp() + 1
    press.setTimestamp(timestamp)
    release = QMouseEvent(QEvent.Type.MouseButtonRelease, local, local, global_pos,
                          left, Qt.MouseButton.NoButton, modifiers)
    # Detach release too, so a later native/constructed event cannot rewrite it
    # while both events are still queued. No event loop or delivery runs here.
    release.setTimestamp(timestamp + 1)
    return press, release
