"""Visible host desktop pixels, including native GPU presentation."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QPoint, QSaveFile
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
import shiboken6

from .errors import PreconditionError, HostError


def _api():
    user = ctypes.WinDLL("user32", use_last_error=True)
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetTopWindow.argtypes = [wintypes.HWND]
    user.GetTopWindow.restype = wintypes.HWND
    user.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user.GetWindow.restype = wintypes.HWND
    for name in ("IsWindowVisible", "IsIconic"):
        getattr(user, name).argtypes = [wintypes.HWND]
    user.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user.GetDC.argtypes = [wintypes.HWND]
    user.GetDC.restype = wintypes.HDC
    user.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi.CreateCompatibleDC.restype = wintypes.HDC
    gdi.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
    gdi.SelectObject.restype = wintypes.HANDLE
    gdi.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi.DeleteDC.argtypes = [wintypes.HDC]
    gdi.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
    gdi.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                            ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
    return user, gdi


def _rectangle(user, root, target):
    hwnd = int(root.winId())
    rect, origin = wintypes.RECT(), wintypes.POINT()
    if not user.GetClientRect(hwnd, ctypes.byref(rect)) or not user.ClientToScreen(hwnd, ctypes.byref(origin)):
        raise PreconditionError("capture_geometry_unavailable", "Cannot read the host's native client rectangle.")
    scale = root.devicePixelRatioF()
    if abs((rect.right - rect.left) - root.width() * scale) > 2 or abs((rect.bottom - rect.top) - root.height() * scale) > 2:
        raise PreconditionError("capture_dpi_mismatch", "Native and Qt client geometry disagree; no desktop pixels were read.")
    point = target.mapTo(root, QPoint(0, 0))
    left, top = origin.x + round(point.x() * scale), origin.y + round(point.y() * scale)
    return left, top, round(target.width() * scale), round(target.height() * scale)


def _visible(user, root, target, rectangle):
    if (not shiboken6.isValid(root) or not shiboken6.isValid(target)
            or not root.isVisible() or not target.isVisible() or QApplication.activeModalWidget()
            or QApplication.activePopupWidget() or user.IsIconic(int(root.winId()))):
        raise PreconditionError("capture_window_unavailable", "The host and requested region must be visible without a popup or modal dialog.")
    hwnd = int(root.winId())
    if user.GetForegroundWindow() != hwnd:
        raise PreconditionError("capture_not_foreground", "Bring the host to the foreground before capturing its visible OS pixels.")
    x, y, width, height = rectangle
    if width <= 0 or height <= 0 or width * height > 32_000_000:
        raise PreconditionError("capture_size_invalid", "The observed capture rectangle is empty or too large.")
    window = user.GetTopWindow(None)
    dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
    dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    for _ in range(1024):
        if window == hwnd:
            return
        if not window:
            break
        if user.IsWindowVisible(window) and not user.IsIconic(window):
            cloaked, bounds = wintypes.DWORD(), wintypes.RECT()
            code = dwm.DwmGetWindowAttribute(window, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            if (code != 0 or not cloaked.value) and user.GetWindowRect(window, ctypes.byref(bounds)):
                if max(x, bounds.left) < min(x + width, bounds.right) and max(y, bounds.top) < min(y + height, bounds.bottom):
                    name, process = ctypes.create_unicode_buffer(256), wintypes.DWORD()
                    user.GetClassNameW(window, name, len(name))
                    user.GetWindowThreadProcessId(window, ctypes.byref(process))
                    raise PreconditionError("capture_occluded", "Another top-level window covers part of the requested host region.",
                                            {"window_class": name.value, "process_id": process.value,
                                             "same_host_process": process.value == os.getpid(),
                                             "window_rectangle": [bounds.left, bounds.top, bounds.right, bounds.bottom],
                                             "capture_rectangle": list(rectangle), "window_title_included": False})
        window = user.GetWindow(window, 2)  # GW_HWNDNEXT, front to back.
    raise PreconditionError("capture_window_order_unavailable", "Could not establish the host's visible window order.")


def _pixels(user, gdi, rectangle):
    class Header(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG),
                    ("planes", wintypes.WORD), ("bits", wintypes.WORD), ("compression", wintypes.DWORD),
                    ("image_size", wintypes.DWORD), ("xppm", wintypes.LONG), ("yppm", wintypes.LONG),
                    ("colors", wintypes.DWORD), ("important", wintypes.DWORD)]
    x, y, width, height = rectangle
    desktop, memory, bitmap, original = user.GetDC(None), None, None, None
    try:
        if not desktop:
            raise HostError("capture_failed", "Cannot access the desktop composition DC.")
        memory = gdi.CreateCompatibleDC(desktop)
        bitmap = gdi.CreateCompatibleBitmap(desktop, width, height)
        if not memory or not bitmap:
            raise HostError("capture_failed", "Cannot allocate the desktop capture bitmap.")
        original = gdi.SelectObject(memory, bitmap)
        if not original or original == ctypes.c_void_p(-1).value:
            raise HostError("capture_failed", "Cannot select the desktop capture bitmap.")
        if not gdi.BitBlt(memory, 0, 0, width, height, desktop, x, y, 0x40CC0020):
            raise HostError("capture_failed", "The OS did not copy the visible host pixels.")
        # GetDIBits requires the bitmap to be deselected from its memory DC.
        gdi.SelectObject(memory, original)
        original = None
        header = Header(ctypes.sizeof(Header), width, -height, 1, 32, 0, width * height * 4, 0, 0, 0, 0)
        data = ctypes.create_string_buffer(width * height * 4)
        if gdi.GetDIBits(memory, bitmap, 0, height, data, ctypes.byref(header), 0) != height:
            raise HostError("capture_failed", "The OS did not return all capture scanlines.")
        return QImage(data.raw, width, height, width * 4, QImage.Format.Format_RGB32).convertToFormat(QImage.Format.Format_RGB888)
    finally:
        if original and memory:
            gdi.SelectObject(memory, original)
        if bitmap:
            gdi.DeleteObject(bitmap)
        if memory:
            gdi.DeleteDC(memory)
        if desktop:
            user.ReleaseDC(None, desktop)


def capture(root, target, args):
    if os.name != "nt":
        raise PreconditionError("capture_platform_unprobed", "This compositor capture route is implemented for Windows.")
    path = Path(args["path"])
    if not path.is_absolute() or path.suffix.lower() != ".png" or path.is_symlink():
        raise PreconditionError("invalid_path", "Use an absolute regular PNG destination.")
    if path.exists() and (not path.is_file() or not args.get("overwrite", False)):
        raise PreconditionError("file_exists", "Explicit overwrite of a regular file is required.")
    user, gdi = _api()
    rectangle = _rectangle(user, root, target)
    _visible(user, root, target, rectangle)
    image = _pixels(user, gdi, rectangle)
    if rectangle != _rectangle(user, root, target):
        raise PreconditionError("capture_geometry_changed", "The host moved or resized during capture; no PNG was written.")
    _visible(user, root, target, rectangle)
    if image.isNull():
        raise HostError("capture_failed", "The captured OS image is empty.")
    payload, buffer = QByteArray(), QBuffer()
    buffer.setBuffer(payload)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise HostError("capture_failed", "Could not encode captured OS pixels.")
    buffer.close()
    path.parent.mkdir(parents=True, exist_ok=True)
    if args.get("overwrite", False):
        output = QSaveFile(str(path))
        if not output.open(QIODevice.OpenModeFlag.WriteOnly) or output.write(payload) != payload.size() or not output.commit():
            raise HostError("capture_save_failed", "Could not atomically save the capture PNG.")
    else:
        with path.open("xb") as output:
            output.write(bytes(payload))
    decoded = QImage(str(path))
    if decoded.isNull() or decoded.size() != image.size():
        raise HostError("capture_readback_failed", "Saved PNG did not decode with the captured dimensions.", {"path": str(path)})
    return {"path": str(path), "width": decoded.width(), "height": decoded.height(), "bytes": path.stat().st_size,
            "method": "Win32_BitBlt_visible_desktop_composition", "physical_rectangle": list(rectangle),
            "device_pixel_ratio": root.devicePixelRatioF(), "scope": args.get("viewport", "main_window"),
            "color_space": None, "render_completion_established": False}
