"""Mã hoá bằng Windows DPAPI: chỉ đúng tài khoản Windows này giải mã được.

Dùng cho cookie đăng nhập và mật khẩu proxy cất trong SQL Server: ai đọc được
database (backup, tài khoản SQL khác) cũng không đọc được session.
"""

from __future__ import annotations

import ctypes
import sys

# Phân biệt với dữ liệu của chương trình khác dùng DPAPI trên cùng tài khoản.
_ENTROPY = b"muse-video/session/v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


class DpapiError(RuntimeError):
    """Không mã hoá/giải mã được (sai tài khoản Windows, dữ liệu hỏng...)."""


if sys.platform == "win32":
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_Blob), wintypes.LPCWSTR, ctypes.POINTER(_Blob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    def _blob(data: bytes) -> tuple[_Blob, ctypes.Array]:
        buffer = ctypes.create_string_buffer(data, len(data))
        return _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer

    def _call(function, data: bytes, action: str) -> bytes:
        source, _keep_source = _blob(data)
        entropy, _keep_entropy = _blob(_ENTROPY)
        output = _Blob()
        ok = function(
            ctypes.byref(source), None, ctypes.byref(entropy), None, None,
            _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output),
        )
        if not ok:
            raise DpapiError(f"DPAPI không {action} được (mã lỗi {ctypes.get_last_error()})")
        try:
            return ctypes.string_at(output.pbData, output.cbData)
        finally:
            _kernel32.LocalFree(output.pbData)

    def protect(data: bytes) -> bytes:
        return _call(_crypt32.CryptProtectData, data, "mã hoá")

    def unprotect(blob: bytes) -> bytes:
        return _call(_crypt32.CryptUnprotectData, blob, "giải mã")

else:  # pragma: no cover - app chỉ chạy trên Windows

    def protect(data: bytes) -> bytes:
        raise DpapiError("DPAPI chỉ có trên Windows; đặt encrypt_sessions = false")

    def unprotect(blob: bytes) -> bytes:
        raise DpapiError("DPAPI chỉ có trên Windows; đặt encrypt_sessions = false")
