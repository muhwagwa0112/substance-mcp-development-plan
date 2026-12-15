"""Read-only Windows process discovery for the native launch collision guard."""
import os


def find_native_processes(executable):
    """Return exact-image PIDs and unverifiable same-basename candidates.

    Enumeration failures raise rather than allowing a launch with incomplete data.
    A process that exits during inspection can safely be ignored.
    """
    if os.name != "nt":
        return [], []

    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for name in ("Process32FirstW", "Process32NextW"):
        function = getattr(kernel, name)
        function.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        function.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    def normalized(path):
        # QueryFullProcessImageNameW uses Win32 paths (flags=0).
        if path.startswith("\\\\?\\"):
            path = path[4:]
            if path.startswith("UNC\\"):
                path = "\\\\" + path[4:]
        return os.path.normcase(os.path.normpath(path))

    expected = normalized(os.path.abspath(executable))
    basename = os.path.basename(expected)
    matches, unverified = [], []
    snapshot = kernel.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if snapshot == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        raise OSError(error, "Native process enumeration failed; launch blocked: " + ctypes.FormatError(error))
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        available = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while available:
            if entry.szExeFile.casefold() == basename.casefold():
                pid = int(entry.th32ProcessID)
                handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
                if not handle:
                    error = ctypes.get_last_error()
                    # ERROR_INVALID_PARAMETER: this snapshot PID has already exited.
                    if error != 87:
                        unverified.append({"pid": pid, "error": error, "reason": ctypes.FormatError(error).strip()})
                else:
                    try:
                        image = ctypes.create_unicode_buffer(32768)
                        size = wintypes.DWORD(len(image))
                        image_ok = kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size))
                        image_error = ctypes.get_last_error() if not image_ok else None
                        times = [wintypes.FILETIME() for _ in range(4)]
                        times_ok = kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times))
                        times_error = ctypes.get_last_error() if not times_ok else None
                        exited = times_ok and (times[1].dwLowDateTime or times[1].dwHighDateTime)
                        if not exited:
                            if not image_ok or not times_ok:
                                error = image_error if not image_ok else times_error
                                unverified.append({"pid": pid, "error": error, "reason": ctypes.FormatError(error).strip()})
                            elif normalized(image.value) == expected:
                                matches.append(pid)
                    finally:
                        kernel.CloseHandle(handle)
            available = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        error = ctypes.get_last_error()
        if error != 18:  # ERROR_NO_MORE_FILES is the only successful end of enumeration.
            raise OSError(error, "Native process enumeration incomplete; launch blocked: " + ctypes.FormatError(error))
    finally:
        kernel.CloseHandle(snapshot)
    return sorted(matches), sorted(unverified, key=lambda item: item["pid"])
