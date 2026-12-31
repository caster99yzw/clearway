"""Windows user-bound protection for local recovery copies."""
import base64
import ctypes as ct
from ctypes import wintypes


class Blob(ct.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ct.c_void_p)]


def _convert(payload: bytes, decrypt: bool) -> bytes:
    crypt = ct.WinDLL("crypt32", use_last_error=True)
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    buf = ct.create_string_buffer(payload)
    source = Blob(len(payload), ct.addressof(buf))
    out = Blob()
    if not fn(ct.byref(source), None, None, None, None, 1, ct.byref(out)):
        raise ct.WinError(ct.get_last_error())
    try:
        return ct.string_at(out.data, out.size)
    finally:
        ct.windll.kernel32.LocalFree(ct.c_void_p(out.data))


def protect(text: str) -> str:
    return "dpapi:" + base64.b64encode(_convert(text.encode(), False)).decode()


def reveal(text: str) -> str:
    if text.startswith("dpapi:"):
        return _convert(base64.b64decode(text[6:]), True).decode()
    return text
