"""Windows 托盘图标（纯 ctypes，无第三方依赖）。

菜单项用 (文案, 回调) 传入，文案为 "-" 表示分隔线。
左键双击托盘图标触发 on_open。
"""

from __future__ import annotations

import ctypes
import traceback
from ctypes import wintypes
from pathlib import Path
from typing import Callable

from .config import RUNTIME_DIR


def _log_error(message: str) -> None:
    """把异常写进 app.log —— pythonw 没有控制台，不落盘就什么都看不到。"""
    try:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with open(RUNTIME_DIR / "app.log", "a", encoding="utf-8") as fh:
            fh.write(message + "\n")
    except OSError:
        pass

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_USER = 0x0400
WM_TRAY = WM_USER + 1
WM_RBUTTONUP = 0x0205
WM_LBUTTONDBLCLK = 0x0203

NIM_ADD = 0
NIM_DELETE = 2
NIF_MESSAGE = 0x01
NIF_ICON = 0x02
NIF_TIP = 0x04

MF_STRING = 0x0000
MF_SEPARATOR = 0x0800
TPM_RIGHTBUTTON = 0x0002
IDI_APPLICATION = 32512
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
NIM_MODIFY = 1
WM_TIMER = 0x0113
SM_CXSMICON = 49
SM_CYSMICON = 50

WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DefWindowProcW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
user32.LoadIconW.restype = wintypes.HICON
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT, wintypes.LPCWSTR]
user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.LPVOID,
]
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostMessageW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
user32.GetMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = ctypes.c_ssize_t
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL
user32.LoadImageW.argtypes = [
    wintypes.HINSTANCE,
    wintypes.LPCWSTR,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.LoadImageW.restype = wintypes.HANDLE
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_uint
user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_uint]


def load_icon(path: str) -> int:
    """从 .ico 文件加载图标句柄；文件不存在或加载失败返回 0。"""
    if not Path(path).exists():
        return 0
    width = user32.GetSystemMetrics(SM_CXSMICON)
    height = user32.GetSystemMetrics(SM_CYSMICON)
    handle = user32.LoadImageW(None, path, IMAGE_ICON, width, height, LR_LOADFROMFILE)
    return int(handle or 0)


class Tray:
    def __init__(
        self,
        tooltip: str,
        menu: list[tuple[str, Callable[[], None] | None]],
        on_open: Callable[[], None],
        state_provider: Callable[[], bool] | None = None,
        icons: dict[str, str] | None = None,
        tick_ms: int = 3000,
    ) -> None:
        self.tooltip = tooltip
        self.menu = [(1000 + index, label, cb) for index, (label, cb) in enumerate(menu)]
        self.base_menu = self.menu
        self.choices = lambda: []
        self.on_open = on_open
        self.state_provider = state_provider
        self.icons = icons or {}
        self.tick_ms = tick_ms
        self.hwnd: int | None = None
        self.nid: NOTIFYICONDATAW | None = None
        self.icon_added = False
        self._icon_handles: dict[str, int] = {}
        self._state: bool | None = None
        self._wndproc = WNDPROC(self._handle)

    def _handle(
        self, hwnd: int, msg: int, wparam: int, lparam: int
    ) -> int:
        try:
            return self._dispatch(hwnd, msg, wparam, lparam)
        except Exception:
            _log_error("tray callback error:\n" + traceback.format_exc())
            return 0

    def _dispatch(
        self, hwnd: int, msg: int, wparam: int, lparam: int
    ) -> int:
        if msg == WM_TIMER:
            self._refresh_state()
            return 0
        if msg == WM_TRAY:
            if lparam == WM_RBUTTONUP:
                self._show_menu(hwnd)
            elif lparam == WM_LBUTTONDBLCLK:
                self.on_open()
            return 0
        if msg == WM_COMMAND:
            command = wparam & 0xFFFF
            for item_id, _, callback in self.menu:
                if item_id == command and callback is not None:
                    callback()
                    break
            return 0
        if msg in (WM_CLOSE, WM_DESTROY):
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _show_menu(self, hwnd: int) -> None:
        extra = [(2000+i, label, action) for i, (label, action) in enumerate(self.choices())]
        self.menu = self.base_menu[:-2] + extra + self.base_menu[-2:]
        menu = user32.CreatePopupMenu()
        for item_id, label, _ in self.menu:
            if label == "-":
                user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            else:
                user32.AppendMenuW(menu, MF_STRING, item_id, label)
        point = POINT()
        user32.GetCursorPos(ctypes.byref(point))
        user32.SetForegroundWindow(hwnd)
        user32.TrackPopupMenu(menu, TPM_RIGHTBUTTON, point.x, point.y, 0, hwnd, None)
        user32.DestroyMenu(menu)

    def create(self) -> None:
        hinstance = ctypes.windll.kernel32.GetModuleHandleW(None)
        class_name = "ClearwayTrayWindow"
        wnd_class = WNDCLASSEXW()
        wnd_class.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wnd_class.lpfnWndProc = self._wndproc
        wnd_class.hInstance = hinstance
        wnd_class.lpszClassName = class_name
        user32.RegisterClassExW(ctypes.byref(wnd_class))

        self.hwnd = user32.CreateWindowExW(
            0, class_name, "Clearway", 0, 0, 0, 0, 0, None, None, hinstance, None
        )
        if not self.hwnd:
            raise OSError("创建托盘窗口失败")

        self._icon_handles = {key: load_icon(path) for key, path in self.icons.items()}
        self._icon_handles = {key: h for key, h in self._icon_handles.items() if h}
        running = bool(self.state_provider()) if self.state_provider else False
        self._state = running

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._icon_handles.get("on" if running else "off") or user32.LoadIconW(
            None, ctypes.cast(IDI_APPLICATION, wintypes.LPCWSTR)
        )
        nid.szTip = self._tip(running)
        self.nid = nid
        self.icon_added = bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))

        if self.state_provider and self.tick_ms:
            user32.SetTimer(self.hwnd, 1, self.tick_ms, None)

    def notify(self, text):
        if not self.icon_added or not self.nid:
            return
        data = NOTIFYICONDATAW()
        data.cbSize = ctypes.sizeof(data)
        data.hWnd = self.hwnd
        data.uID = 1
        data.uFlags = 0x10  # NIF_INFO
        data.dwInfoFlags = 2
        data.szInfoTitle = "Clearway"
        data.szInfo = text[:240]
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(data))

    def _tip(self, running: bool) -> str:
        return f"{self.tooltip} · {'代理运行中' if running else '代理未运行'}"

    def _apply_state(self, running: bool) -> None:
        if self.nid is None or not self.icon_added:
            return
        handle = self._icon_handles.get("on" if running else "off")
        if handle:
            self.nid.hIcon = handle
        self.nid.szTip = self._tip(running)
        self.nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self.nid))

    def _refresh_state(self) -> None:
        if not self.state_provider:
            return
        try:
            running = bool(self.state_provider())
        except Exception:
            return
        if running != self._state:
            self._state = running
            self._apply_state(running)

    def run(self) -> None:
        """阻塞在消息循环里，直到 request_quit() 或窗口被销毁。"""
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def request_quit(self) -> None:
        """线程安全：把 WM_CLOSE 投给窗口，由窗口过程在主线程里退出消息循环。"""
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)

    def destroy(self) -> None:
        if self.hwnd:
            user32.KillTimer(self.hwnd, 1)
        if self.icon_added and self.nid is not None:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self.nid))
            self.icon_added = False
