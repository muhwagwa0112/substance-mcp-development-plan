import os
import subprocess
from pathlib import Path

PRODUCTS = {"painter": "Adobe Substance 3D Painter.exe", "sampler": "Adobe Substance 3D Sampler.exe",
            "designer": "Adobe Substance 3D Designer.exe"}


def session_dir(product):
    if product not in PRODUCTS:
        raise ValueError("Unknown Substance product.")
    root = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(root) / ("Substance" + product.title() + "MCPNext") / "sessions"


def private_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        account = os.environ["USERDOMAIN"] + "\\" + os.environ["USERNAME"]
        result = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", account + ":(OI)(CI)F"],
                                capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=15)
        if result.returncode:
            raise OSError("Cannot protect bridge discovery directory with Windows ACL.")
    else:
        path.chmod(0o700)


def process_matches(product, info):
    if os.name != "nt":
        os.kill(int(info["pid"]), 0)
        return True
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    handle = kernel.OpenProcess(0x1000, False, int(info["pid"]))
    if not handle:
        return False
    try:
        image, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        if not kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size)):
            return False
        if os.path.basename(image.value).casefold() != PRODUCTS[product].casefold():
            return False
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
            return False
        created = ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime) / 10_000_000 - 11644473600
        return abs(created - float(info["process_started"])) < .01
    finally:
        kernel.CloseHandle(handle)


def process_start_time():
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    times = [wintypes.FILETIME() for _ in range(4)]
    if not kernel.GetProcessTimes(kernel.GetCurrentProcess(), *(ctypes.byref(value) for value in times)):
        raise OSError("Cannot read the host process creation time.")
    return ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime) / 10_000_000 - 11644473600
