"""Open and verify a single Windows process handle before acting on it."""
import ctypes as ct
from ctypes import wintypes as w
from pathlib import Path
import _winapi

kernel = ct.WinDLL("kernel32", use_last_error=True)
image = kernel.QueryFullProcessImageNameW
image.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ct.POINTER(w.DWORD)]
times = kernel.GetProcessTimes
times.argtypes = [w.HANDLE] + [ct.POINTER(ct.c_ulonglong)] * 4


def identity(handle):
    buf = ct.create_unicode_buffer(32768)
    size = w.DWORD(len(buf))
    dates = [ct.c_ulonglong() for _ in range(4)]
    if not image(handle, 0, buf, ct.byref(size)) or not times(handle, *map(ct.byref, dates)):
        raise ct.WinError(ct.get_last_error())
    return Path(buf.value).resolve(), dates[0].value


def inspect(pid, path, stamp, terminate=False):
    if pid <= 0:
        return False
    try:
        handle = _winapi.OpenProcess(0x101000 | int(terminate), False, pid)
    except OSError as exc:
        if exc.winerror == 87:
            return False
        raise
    try:
        if _winapi.WaitForSingleObject(handle, 0) == 0:
            return False
        actual, created = identity(handle)
        if actual != path.resolve() or (stamp and stamp != created):
            return False
        if terminate:
            if not stamp:
                raise RuntimeError("旧版内核缺少启动记录，请先用旧版托盘退出")
            _winapi.TerminateProcess(handle, 0)
            if _winapi.WaitForSingleObject(handle, 5000) != 0:
                raise TimeoutError("内核未退出")
        return True
    finally:
        _winapi.CloseHandle(handle)
