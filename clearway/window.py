"""桌面窗口：用 Edge / Chrome 的「应用模式」把面板开成无地址栏的独立窗口。

不引入第三方依赖：浏览器以 --app 启动，外观就是一个原生窗口（没有标签页和地址栏）。
窗口关掉不影响服务（等于最小化到托盘），托盘菜单可以重新打开；只有退出时才真正关掉。
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import webbrowser
from ctypes import wintypes
from pathlib import Path

user32 = ctypes.WinDLL("user32", use_last_error=True)

SW_RESTORE = 9

BROWSER_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
]

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
BROWSER_IMAGES = {"msedge.exe", "chrome.exe", "chromium.exe", "brave.exe"}

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def _image_name(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buffer = ctypes.create_unicode_buffer(1024)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ""
        return Path(buffer.value).name.lower()
    finally:
        kernel32.CloseHandle(handle)

user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]


def find_browser() -> str | None:
    for path in BROWSER_CANDIDATES:
        if Path(path).exists():
            return path
    for name in ("msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


class AppWindow:
    def __init__(
        self,
        url: str,
        profile_dir: Path,
        title: str = "Clearway",
        size: tuple[int, int] = (1180, 780),
    ) -> None:
        self.url = url
        self.profile_dir = Path(profile_dir)
        self.title = title
        self.size = size
        self.proc: subprocess.Popen[bytes] | None = None

    def _find_hwnd(self) -> int:
        """在可见的顶层窗口里找标题匹配的窗口；优先匹配我们自己启动的那个进程。"""
        matches: list[tuple[int, int]] = []

        def callback(hwnd: int, _: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            if buffer.value == self.title:
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                matches.append((hwnd, pid.value))
            return True

        user32.EnumWindows(WNDENUMPROC(callback), 0)
        if not matches:
            return 0
        if self.proc is not None and self.proc.poll() is None:
            for hwnd, pid in matches:
                if pid == self.proc.pid:
                    return hwnd
        return matches[0][0]

    def open(self) -> None:
        """窗口已经开着就前置，否则新开一个应用模式窗口。"""
        hwnd = self._find_hwnd()
        if hwnd:
            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetForegroundWindow(hwnd)
            return

        browser = find_browser()
        if not browser:
            webbrowser.open(self.url)
            return

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        width, height = self.size
        args = [
            browser,
            f"--app={self.url}",
            f"--user-data-dir={self.profile_dir}",
            f"--window-size={width},{height}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
        ]
        self.proc = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    def close(self) -> None:
        # 浏览器的启动器进程会立刻退出，把窗口交给另一个浏览器进程，
        # 所以不能结束记录下来的 pid，要按窗口找到真正持有它的进程。
        hwnd = self._find_hwnd()
        owner = self._window_owner(hwnd)
        if owner:
            subprocess.run(
                ["taskkill", "/PID", str(owner), "/F", "/T"], capture_output=True
            )
        if self.proc is not None and self.proc.poll() is None:
            subprocess.run(
                ["taskkill", "/PID", str(self.proc.pid), "/F", "/T"], capture_output=True
            )
        self.proc = None

    def _window_owner(self, hwnd: int) -> int:
        """窗口所属进程的 pid；标题相同但不是浏览器（比如同名文件夹的资源管理器窗口）时返回 0。"""
        if not hwnd:
            return 0
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value if pid.value and _image_name(pid.value) in BROWSER_IMAGES else 0
