"""Bounded Windows pointer drag for a foreground host's observed controls.

Construct/start on the host GUI thread so low-level hooks use its event loop.
The worker calls Win32 only; it never reads Qt or Adobe objects.
"""
import ctypes
from ctypes import wintypes
import os
import secrets
import threading
import time

from .errors import PreconditionError


ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t


class Mouse(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", ULONG_PTR)]


class InputData(ctypes.Union):
    _fields_ = [("mouse", Mouse)]


class Input(ctypes.Structure):
    _fields_ = [("kind", wintypes.DWORD), ("data", InputData)]


class MouseHookData(ctypes.Structure):
    _fields_ = [("point", wintypes.POINT), ("data", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ULONG_PTR)]


class PointerDrag:
    def __init__(self, hwnd, source, destination, region, source_row, start_distance, start_time_ms):
        if os.name != "nt":
            raise PreconditionError("native_drag_platform", "This observed pointer-drag route requires Windows.")
        self.hwnd, self.source, self.destination, self.region = int(hwnd), tuple(source), tuple(destination), tuple(region)
        self.start_distance = max(12, int(start_distance) + 2)
        self.source_row = tuple(source_row)
        self.start_time = max(.12, int(start_time_ms) / 1000 + .05)
        if not 0 < self.start_distance <= 64 or not .12 <= self.start_time <= 2:
            raise PreconditionError("native_drag_style_unavailable", "The observed native drag distance/time is outside the bounded profile.")
        self.cancelled, self.cancel_sent, self.drag_observed, self.done = (threading.Event() for _ in range(4))
        self.reason, self.result, self.thread = None, None, None
        self.moves, self.own_events, self.pressed = 0, 0, False
        self.destination_updates = 0
        self.marker = secrets.randbits(32) | 1
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        u = self.user
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.WindowFromPoint.argtypes = [wintypes.POINT]
        u.WindowFromPoint.restype = wintypes.HWND
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        u.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int]
        u.SendInput.restype = wintypes.UINT
        self.callback_type = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        u.SetWindowsHookExW.argtypes = [ctypes.c_int, self.callback_type, wintypes.HINSTANCE, wintypes.DWORD]
        u.SetWindowsHookExW.restype = wintypes.HANDLE
        u.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        u.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        u.CallNextHookEx.restype = LRESULT
        self.window_rectangle = self._window_rectangle()
        # The observed Painter row starts its native drag on a downward exit.
        # Starting upwards delivered mouse events but never started a QDrag.
        # Use the same proven departure even when the destination is above.
        distance = max(self.start_distance, self.source_row[1] + self.source_row[3] + 2 - self.source[1])
        self.threshold = self.source[0] + self.start_distance, self.source[1] + distance
        self.mouse_hook, self.keyboard_hook = None, None
        self.mouse_callback = self.callback_type(self._mouse_event)
        self.keyboard_callback = self.callback_type(self._keyboard_event)
        self._guard()
        self._guard(self.threshold)
        self._guard(self.destination)
        for key in (1, 2, 4, 16, 17, 18, 27, 91, 92):
            if u.GetAsyncKeyState(key) & 0x8000:
                raise PreconditionError("native_drag_input_busy", "Release mouse buttons and modifier keys before native layer movement.")
        self.mouse_hook = u.SetWindowsHookExW(14, self.mouse_callback, None, 0)
        self.keyboard_hook = u.SetWindowsHookExW(13, self.keyboard_callback, None, 0)
        if not self.mouse_hook or not self.keyboard_hook:
            self._unhook()
            raise PreconditionError("native_drag_watch_unavailable", "Cannot observe interruption by user input; no pointer input was sent.")

    def _mouse_event(self, code, message, pointer):
        if code >= 0:
            try:
                data = ctypes.cast(pointer, ctypes.POINTER(MouseHookData)).contents
                if data.extra == self.marker and data.flags & 1:
                    self.own_events += 1
                else:
                    self.cancel("user_pointer_input")
            except Exception:
                self.cancel("input_observation_failed")
        return self.user.CallNextHookEx(None, code, message, pointer)

    def _keyboard_event(self, code, message, pointer):
        if code >= 0:
            self.cancel("user_keyboard_input")
        return self.user.CallNextHookEx(None, code, message, pointer)

    def _unhook(self):
        for name in ("mouse_hook", "keyboard_hook"):
            handle = getattr(self, name, None)
            if handle:
                self.user.UnhookWindowsHookEx(handle)
                setattr(self, name, None)

    def _window_rectangle(self):
        rectangle = wintypes.RECT()
        if not self.user.GetWindowRect(self.hwnd, ctypes.byref(rectangle)):
            raise PreconditionError("native_drag_window_unavailable", "The observed host window no longer exists.")
        return rectangle.left, rectangle.top, rectangle.right, rectangle.bottom

    def _guard(self, point=None):
        if self.cancelled.is_set():
            raise PreconditionError("native_drag_interrupted", self.reason or "Native drag cancelled.")
        if self.user.GetForegroundWindow() != self.hwnd or self._window_rectangle() != self.window_rectangle:
            raise PreconditionError("native_drag_window_changed", "The host lost foreground or moved; no further pointer moves were sent.")
        if point is not None:
            x, y, width, height = self.region
            if not x <= point[0] < x + width or not y <= point[1] < y + height:
                raise PreconditionError("native_drag_region_changed", "A pointer target is outside the observed layer panel.")
            window = self.user.WindowFromPoint(wintypes.POINT(*point))
            pid = wintypes.DWORD()
            if not window or not self.user.GetWindowThreadProcessId(window, ctypes.byref(pid)) or pid.value != os.getpid():
                raise PreconditionError("native_drag_occluded", "A foreign window covers the observed pointer target.")

    def _send(self, flags, point=None):
        dx = dy = 0
        if point is not None:
            self._guard(point)
            vx, vy, width, height = (self.user.GetSystemMetrics(index) for index in (76, 77, 78, 79))
            if width <= 1 or height <= 1 or not vx <= point[0] < vx + width or not vy <= point[1] < vy + height:
                raise PreconditionError("native_drag_screen_bounds", "The observed control is outside the virtual desktop.")
            dx, dy = round((point[0] - vx) * 65535 / (width - 1)), round((point[1] - vy) * 65535 / (height - 1))
            flags |= 0xC001  # MOVE | ABSOLUTE | VIRTUALDESK.
        event = Input(0, InputData(mouse=Mouse(dx, dy, 0, flags, 0, self.marker)))
        if self.user.SendInput(1, ctypes.byref(event), ctypes.sizeof(Input)) != 1:
            raise PreconditionError("native_drag_input_denied", "Windows did not accept the scoped pointer event.")
        if point is not None:
            self.moves += 1

    def _pause(self, duration):
        end = time.monotonic() + duration
        while time.monotonic() < end:
            self._guard()
            time.sleep(.01)

    def cancel(self, reason="cancel_requested"):
        if self.reason is None:
            self.reason = reason
        self.cancelled.set()

    def update_destination(self, point):
        """GUI owner re-observed its same uniquely identified visible label."""
        point = tuple(int(value) for value in point)
        self._guard(point)
        if point != self.destination:
            self.destination = point
            self.destination_updates += 1

    def start(self):
        if self.thread is not None:
            raise RuntimeError("A pointer drag is never replayed.")
        self.thread = threading.Thread(target=self._run, daemon=True, name="SubstanceOwnedLayerDrag")
        try:
            self.thread.start()
        except Exception:
            self.thread = None
            self._unhook()
            raise

    def close(self):
        self.cancel("owner_ended")
        if self.thread is None:
            self._unhook()

    def _run(self):
        try:
            self._send(0, self.source)
            self._pause(.06)
            self._guard(self.source)
            self._send(2)  # LEFTDOWN, owned and always released below.
            self.pressed = True
            self._pause(self.start_time)
            threshold = self.threshold
            for step in range(1, 5):
                point = tuple(round(a + (b - a) * step / 4) for a, b in zip(self.source, threshold))
                self._send(0, point)
                self._pause(.04)
            self._pause(.18)
            if not self.drag_observed.is_set():
                raise PreconditionError("native_drag_not_observed", "Painter did not begin the owned native drag; no destination drop was attempted.")
            for step in range(1, 17):
                point = tuple(round(a + (b - a) * step / 16) for a, b in zip(threshold, self.destination))
                self._send(0, point)
                self._pause(.02)
            self._pause(.12)
            for _ in range(8):
                endpoint = self.destination
                self._send(0, endpoint)
                self._pause(.06)
                if self.destination == endpoint:
                    break
            else:
                raise PreconditionError("native_drag_destination_unstable", "The observed native destination did not stabilize; no drop was submitted.")
            self._guard(endpoint)
            if self.destination != endpoint:
                raise PreconditionError("native_drag_destination_unstable", "The native destination moved before release; no drop was submitted.")
            self._send(4)  # LEFTUP.
            self.pressed = False
            self._pause(.05)
            self.result = {"input_delivered": True, "moves": self.moves, "owned_events_observed": self.own_events,
                           "destination_updates": self.destination_updates,
                           "start_distance": self.start_distance, "start_time_seconds": self.start_time}
        except Exception as exc:
            self.cancel(getattr(exc, "code", type(exc).__name__))
            self.result = {"input_delivered": False, "moves": self.moves, "owned_events_observed": self.own_events,
                           "destination_updates": self.destination_updates,
                           "start_distance": self.start_distance, "start_time_seconds": self.start_time, "error": {
                "code": getattr(exc, "code", type(exc).__name__), "message": str(exc)}, "reason": self.reason}
        finally:
            if self.pressed:
                # The GUI owner cancels only its observed QDrag before release.
                if self.drag_observed.is_set():
                    self.cancel_sent.wait(.3)
                try:
                    self._send(4)
                    self.pressed = False
                except Exception as exc:
                    self.result = {**(self.result or {}), "button_release_error": str(exc)}
            self._unhook()
            self.done.set()
