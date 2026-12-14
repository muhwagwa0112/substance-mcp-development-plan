"""Native window identity; Qt is used only by the host's describe entrypoint."""
import ctypes
from ctypes import wintypes
import os

from .errors import PreconditionError


def _api():
    if os.name != "nt":
        raise PreconditionError("window_capture_platform", "Window graphics capture requires Windows.")
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user.IsIconic.argtypes = [wintypes.HWND]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user.GetAncestor.restype = wintypes.HWND
    return user


def _native(user, hwnd, pid):
    owner = wintypes.DWORD()
    user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
    if not hwnd or owner.value != pid or user.IsIconic(hwnd) or not user.IsWindowVisible(hwnd):
        raise PreconditionError("window_capture_unavailable", "The observed window must be visible, belong to the selected host PID and not be minimized.")
    rectangle = wintypes.RECT()
    if not user.GetWindowRect(hwnd, ctypes.byref(rectangle)):
        raise PreconditionError("window_capture_unavailable", "Cannot observe the host window bounds.")
    dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
    dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    visible = wintypes.RECT()
    code = dwm.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(visible), ctypes.sizeof(visible))
    return {"hwnd": hwnd, "pid": pid,
            "window_bounds": [rectangle.left, rectangle.top, rectangle.right, rectangle.bottom],
            "visible_frame_bounds": [visible.left, visible.top, visible.right, visible.bottom] if code == 0 else None,
            "window_title_metadata_included": False}


def describe(root):
    user = _api()
    if root is None:
        raise PreconditionError("window_capture_unavailable", "The host main window is not visible.")
    top = root.window() if hasattr(root, "window") and callable(root.window) else root
    target = root if root.isVisible() else (top if top is not None and top.isVisible() else None)
    if target is None:
        raise PreconditionError("window_capture_unavailable", "The host main window is not visible.")
    qt_hwnd = int(target.winId())
    # Designer's SDK QMainWindow can be a child of its native QStackedWidget frame
    # (which shows HomeScreen before entering the editor workspace). WGC
    # CreateForWindow requires the real visible top-level window, still in this PID.
    hwnd = user.GetAncestor(qt_hwnd, 2)  # GA_ROOT, not an arbitrary owner window.
    return {**_native(user, hwnd, os.getpid()), "qt_hwnd": qt_hwnd,
            "device_pixel_ratio": target.devicePixelRatio(),
            "editor_widget_visible": bool(root.isVisible()),
            "scope": "own_main_window"}


def describe_process(pid):
    """External diagnostics: one visible unowned caption window in a verified PID.

    No caller HWND/title, native app RPC, document state or activation is used.
    """
    user = _api()
    user.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user.GetWindow.restype = wintypes.HWND
    user.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    candidates = []

    @callback_type
    def observe(hwnd, _):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user.IsWindowVisible(hwnd) and not user.IsIconic(hwnd) and not user.GetWindow(hwnd, 4):
            style = user.GetWindowLongPtrW(hwnd, -16)
            extended = user.GetWindowLongPtrW(hwnd, -20)
            if style & 0x00C00000 == 0x00C00000 and not style & 0x40000000 and not extended & 0x80:
                candidates.append(hwnd)
        return True

    if not user.EnumWindows(observe, 0):
        raise PreconditionError("capture_window_enumeration_failed", "Windows could not enumerate the selected host's windows.")
    if len(candidates) != 1:
        raise PreconditionError("capture_window_ambiguous", "Diagnostics require exactly one visible unowned main window in the selected host PID.",
                                {"candidate_count": len(candidates)})
    return {**_native(user, candidates[0], pid), "scope": "discovered_host_process_window",
            "document": None, "revision": None, "native_document_state_verified": False}
