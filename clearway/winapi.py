"""Windows 进程列表与 TCP 连接表（纯 ctypes，无第三方依赖）。

连接表用 GetExtendedTcpTable 拿「连接 + 归属 PID」，
进程名用 CreateToolhelp32Snapshot 拿，避免依赖 psutil。
"""

from __future__ import annotations

import ctypes
import socket
import struct
from ctypes import wintypes
from dataclasses import dataclass

iphlpapi = ctypes.WinDLL("iphlpapi")
kernel32 = ctypes.WinDLL("kernel32")

AF_INET = 2
AF_INET6 = 23
MIB_TCP_TABLE_OWNER_PID_ALL = 5
MIB_TCP_STATE_ESTAB = 5
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("dwState", wintypes.DWORD),
        ("dwLocalAddr", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("dwRemoteAddr", wintypes.DWORD),
        ("dwRemotePort", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


class MIB_TCP6ROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("ucLocalAddr", ctypes.c_ubyte * 16),
        ("dwLocalScopeId", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("ucRemoteAddr", ctypes.c_ubyte * 16),
        ("dwRemoteScopeId", wintypes.DWORD),
        ("dwRemotePort", wintypes.DWORD),
        ("dwState", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


class PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_char * 260),
    ]


@dataclass(frozen=True)
class TcpConn:
    pid: int
    local_ip: str
    local_port: int
    remote_ip: str
    remote_port: int


iphlpapi.GetExtendedTcpTable.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(wintypes.ULONG),
    wintypes.BOOL,
    wintypes.ULONG,
    ctypes.c_int,
    wintypes.ULONG,
]
iphlpapi.GetExtendedTcpTable.restype = wintypes.ULONG

kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32)]
kernel32.Process32First.restype = wintypes.BOOL
kernel32.Process32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32)]
kernel32.Process32Next.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL


def _ntohs(value: int) -> int:
    """dwLocalPort/dwRemotePort 以网络字节序存在低 16 位。"""
    return ((value & 0xFF) << 8) | ((value >> 8) & 0xFF)


def _table(af: int) -> ctypes.Array:
    size = wintypes.ULONG(0)
    iphlpapi.GetExtendedTcpTable(
        None, ctypes.byref(size), False, af, MIB_TCP_TABLE_OWNER_PID_ALL, 0
    )
    buf = ctypes.create_string_buffer(size.value)
    rc = iphlpapi.GetExtendedTcpTable(
        buf, ctypes.byref(size), False, af, MIB_TCP_TABLE_OWNER_PID_ALL, 0
    )
    if rc != 0:
        raise OSError(f"GetExtendedTcpTable failed: {rc}")
    return buf


def _ipv4_conns() -> list[TcpConn]:
    buf = _table(AF_INET)
    count = struct.unpack_from("<I", buf, 0)[0]
    row_size = ctypes.sizeof(MIB_TCPROW_OWNER_PID)
    out: list[TcpConn] = []
    for i in range(count):
        row = MIB_TCPROW_OWNER_PID.from_buffer_copy(buf, 4 + i * row_size)
        if row.dwState != MIB_TCP_STATE_ESTAB:
            continue
        out.append(
            TcpConn(
                pid=row.dwOwningPid,
                local_ip=socket.inet_ntoa(struct.pack("<I", row.dwLocalAddr)),
                local_port=_ntohs(row.dwLocalPort),
                remote_ip=socket.inet_ntoa(struct.pack("<I", row.dwRemoteAddr)),
                remote_port=_ntohs(row.dwRemotePort),
            )
        )
    return out


def _ipv6_conns() -> list[TcpConn]:
    buf = _table(AF_INET6)
    count = struct.unpack_from("<I", buf, 0)[0]
    row_size = ctypes.sizeof(MIB_TCP6ROW_OWNER_PID)
    out: list[TcpConn] = []
    for i in range(count):
        row = MIB_TCP6ROW_OWNER_PID.from_buffer_copy(buf, 4 + i * row_size)
        if row.dwState != MIB_TCP_STATE_ESTAB:
            continue
        out.append(
            TcpConn(
                pid=row.dwOwningPid,
                local_ip=socket.inet_ntop(socket.AF_INET6, bytes(row.ucLocalAddr)),
                local_port=_ntohs(row.dwLocalPort),
                remote_ip=socket.inet_ntop(socket.AF_INET6, bytes(row.ucRemoteAddr)),
                remote_port=_ntohs(row.dwRemotePort),
            )
        )
    return out


def tcp_connections() -> list[TcpConn]:
    """所有已建立的 TCP 连接（含归属 PID）。"""
    conns = _ipv4_conns()
    try:
        conns.extend(_ipv6_conns())
    except OSError:
        pass
    return conns


def processes() -> dict[int, str]:
    """PID -> 进程名（如 steam.exe）。"""
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        raise OSError("CreateToolhelp32Snapshot failed")
    out: dict[int, str] = {}
    entry = PROCESSENTRY32()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
    try:
        ok = kernel32.Process32First(snap, ctypes.byref(entry))
        while ok:
            out[entry.th32ProcessID] = entry.szExeFile.decode("utf-8", "replace")
            ok = kernel32.Process32Next(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return out


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False
