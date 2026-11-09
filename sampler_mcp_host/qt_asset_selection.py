"""Read the observed active viewport header, without a native selection getter."""
from collections import deque

from substance_mcp_common.errors import PreconditionError


def asset_witness(ui, expected_name):
    from PySide6.QtCore import QCoreApplication, QThread
    from PySide6.QtQuick import QQuickItem, QQuickWindow
    from shiboken6 import getCppPointer, isValid
    from .ui_export import ancestor, bases

    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() != app.thread() or QCoreApplication.closingDown():
        raise PreconditionError("ui_main_thread_required", "Read the asset viewport header only on the running Qt GUI thread.")
    window = ui.main_window()
    window_key = getCppPointer(window)[0]
    roots = [child for child in window.children() if isinstance(child, QQuickItem)]
    if isinstance(window, QQuickWindow):
        roots.append(window.contentItem())
    queue, seen, headers, partial = deque((root, 0) for root in roots), set(), [], False
    observation_errors = []
    # Sampler's shipped dock/Loader hierarchy exceeds 32 levels even for the
    # three-asset saved fixture. Traverse the complete visible hierarchy with
    # bounded work; exhausting either bound still refuses confirmation.
    while queue and len(seen) < 8192:
        item, depth = queue.popleft()
        if item is None or not isValid(item):
            partial = True
            if len(observation_errors) < 8:
                observation_errors.append({"reason": "item_destroyed", "depth": depth})
            continue
        key = getCppPointer(item)[0]
        if key in seen:
            continue
        seen.add(key)
        try:
            if not item.isVisible():
                continue
            if item.objectName() == "viewportTopBar":
                viewport = ancestor(item, "Viewport")
                owner = item.window()
                if (viewport is not None and owner is not None and isValid(owner)
                        and getCppPointer(owner)[0] == window_key):
                    labels = []
                    # Observed 6.0.4 hierarchy: Viewport/viewportTopBar/
                    # QQuickRow/direct Body(QQuickLabel). Project asset-list
                    # labels and nested resolution-control labels cannot match.
                    for row in item.childItems():
                        if not isValid(row) or not row.isVisible() or "QQuickRow" not in bases(row):
                            continue
                        for label in row.childItems():
                            if isValid(label) and label.isVisible() and "QQuickLabel" in bases(label):
                                text = label.property("text")
                                if isinstance(text, str) and text:
                                    labels.append(text)
                    headers.append(labels)
            children = item.childItems()
            if depth >= 64:
                clipped = any(child.isVisible() for child in children if isValid(child))
                partial = partial or clipped
                if clipped and len(observation_errors) < 8:
                    observation_errors.append({"reason": "depth_limit", "depth": depth,
                                               "class": item.metaObject().className()})
                continue
            queue.extend((child, depth + 1) for child in children)
        except RuntimeError as exc:
            partial = True
            if len(observation_errors) < 8:
                observation_errors.append({"reason": "native_read_failed", "depth": depth,
                                           "message": str(exc)})
    truncated = bool(queue)
    displayed = headers[0][0] if len(headers) == 1 and len(headers[0]) == 1 else None
    return {"confirmed": not partial and not truncated and displayed == expected_name,
            "expected_name": expected_name, "displayed_name": displayed,
            "viewport_headers": len(headers), "partial": partial, "truncated": truncated,
            "observation_errors": observation_errors,
            "visited_items": len(seen), "native_selected_getter_called": False,
            "evidence": "observed_Viewport_viewportTopBar_QQuickRow_direct_QQuickLabel"}
