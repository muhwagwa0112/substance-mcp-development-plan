"""Inspect only our own loader's fixed QML root fields, without opening it."""
from collections import deque


def panel_state(base):
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtCore import QObject
    from PySide6.QtQuick import QQuickItem, QQuickWindow
    from .ui_export import bases
    from shiboken6 import isValid, getCppPointer
    queue, hidden, seen, roots, errors = deque(), deque(), set(), [], []
    def enqueue(item, depth):
        if item is None or not isinstance(item, QObject) or not isValid(item):
            return
        if isinstance(item, QQuickItem):
            visible = item.isVisible()
        elif "QQuickPopup" in bases(item):
            visible = item.property("visible") is True
        else:
            return
        (queue if visible else hidden).append((item, depth))

    for window in QGuiApplication.topLevelWindows():
        if not isValid(window) or window.objectName() != "mainWindow":
            continue
        if isinstance(window, QQuickWindow):
            enqueue(window.contentItem(), 0)
        # PySide can expose the same native QQuickWindow as a QWindow wrapper.
        # Its existing QObject children still include the visual content item;
        # never reconstruct the window from a raw pointer to force a cast.
        for child in window.children():
            enqueue(child, 0)
    depth_truncated = False
    while (queue or hidden) and len(seen) < 2000:
        item, depth = (queue if queue else hidden).popleft()
        if item is None or not isinstance(item, QObject) or not isValid(item):
            continue
        is_item = isinstance(item, QQuickItem)
        is_popup = "QQuickPopup" in bases(item)
        if not is_item and not is_popup:
            continue
        identity = getCppPointer(item)[0]
        if identity in seen:
            continue
        seen.add(identity)
        try:
            if item.objectName() == "SamplerMCPNextPanelRoot":
                # These are our source-owned QML fields, not Sampler models.
                attempts, error = item.property("proxyAttempts"), item.property("proxyError")
                roots.append({"object_name": item.objectName(), "visible": item.isVisible(),
                              "proxy_attempts": attempts if type(attempts) is int else None,
                              "proxy_error": error[:500] if isinstance(error, str) else None})
            children = list(item.childItems()) if is_item else [item.property("contentItem")]
            children.extend(child for child in item.children() if isinstance(child, QObject)
                            and (isinstance(child, QQuickItem) or "QQuickPopup" in bases(child)))
            if depth < 24:
                for child in children:
                    enqueue(child, depth + 1)
            elif children:
                depth_truncated = True
        except RuntimeError:
            errors.append("qt_object_deleted")
    if base.get("proxies"):
        state = "proxy_instantiated"
    elif any(root["proxy_error"] and (root["proxy_attempts"] or 0) >= 180 for root in roots):
        state = "panel_proxy_error"
    elif roots:
        state = "panel_waiting_proxy"
    elif errors or queue or hidden or depth_truncated:
        state = "panel_observation_incomplete"
    else:
        state = "registered_proxy_not_observed" if base.get("qml_type_registered") else "qml_not_registered"
    return {**base, "state": state, "panel_roots": roots, "observation_truncated": bool(queue or hidden or depth_truncated),
            "observation_partial": bool(errors), "errors": errors, "visited_items": len(seen),
            "panel_open_requested": False, "panel_owns_transport": False}
