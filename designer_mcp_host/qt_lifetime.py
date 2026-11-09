"""Keep borrowed Designer Qt roots alive across bridge reloads.

This module is deliberately excluded from the domain reload list. It owns no
native widgets and never closes/deletes host windows. Native destruction still
invalidates Shiboken wrappers normally when Designer shuts down.
"""
import shiboken6


_roots = {}


def retain_window(window):
    current = window
    while current is not None:
        if not shiboken6.isValid(current):
            raise RuntimeError("Designer Qt root wrapper was destroyed.")
        _roots[shiboken6.getCppPointer(current)[0]] = current
        current = current.parentWidget()
    for key in [key for key, root in _roots.items() if not shiboken6.isValid(root)]:
        del _roots[key]
    return window
