"""Read the visible page heading in the captured native QuickStart popup."""
import math


def page_state(root, window, window_key, heading):
    from PySide6.QtQuick import QQuickItem
    from shiboken6 import getCppPointer, isValid

    result = {"verified": False, "verification_scope": "quick_start_visible_page_heading",
              "expected_heading": heading, "heading_observed": False}
    try:
        if (root is None or not isValid(root) or root.property("visible") is not True
                or window is None or not isValid(window)
                or getCppPointer(window)[0] != window_key):
            return {**result, "terminal_unverified": True, "reason": "popup_unavailable"}
        content = root.property("contentItem")
        if not isinstance(content, QQuickItem) or not isValid(content):
            return {**result, "terminal_unverified": True, "reason": "popup_content_unavailable"}
        queue, visited = [(content, 0)], 0
        while queue:
            item, depth = queue.pop(0)
            visited += 1
            if visited > 1024 or depth > 48:
                return {**result, "terminal_unverified": True, "reason": "page_search_budget"}
            if not isValid(item):
                return {**result, "terminal_unverified": True, "reason": "page_tree_changed"}
            if not item.isVisible() or item.opacity() <= 0:
                continue
            queue.extend((child, depth + 1) for child in item.childItems())
            if not item.inherits("QQuickText") or item.property("text") != heading:
                continue
            owner = item.window()
            if owner is None or not isValid(owner) or getCppPointer(owner)[0] != window_key:
                continue
            opacity, ancestor = 1.0, item
            rect = item.mapRectToScene(item.boundingRect())
            unobstructed = rect.width() > 0 and rect.height() > 0
            for _ in range(64):
                if ancestor is None:
                    break
                if not isValid(ancestor):
                    return {**result, "terminal_unverified": True, "reason": "page_tree_changed"}
                opacity *= ancestor.opacity()
                unobstructed = unobstructed and ancestor.isVisible()
                if ancestor.clip():
                    unobstructed = unobstructed and ancestor.mapRectToScene(ancestor.boundingRect()).contains(rect)
                ancestor = ancestor.parentItem()
            if ancestor is not None or not math.isfinite(opacity):
                continue
            unobstructed = (unobstructed and opacity >= 0.999
                            and rect.left() >= 0 and rect.top() >= 0
                            and rect.right() <= window.width() and rect.bottom() <= window.height())
            if unobstructed:
                return {**result, "verified": True, "heading_observed": True,
                        "effective_opacity": opacity}
        return result
    except RuntimeError:
        return {**result, "terminal_unverified": True, "reason": "page_tree_changed"}
