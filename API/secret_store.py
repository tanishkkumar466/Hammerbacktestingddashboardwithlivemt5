"""
Encrypt API account passwords for accounts.json with Windows DPAPI.

Only the same Windows user on the same PC can decrypt them — copying accounts.json
to another machine or user leaves the password blank (the app asks for it again).
Where DPAPI is unavailable (macOS dev machines) nothing is stored.
"""

from __future__ import annotations

import base64
import sys

PREFIX = "dpapi:"
_ENTROPY = b"Hammer.API.accounts.v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


def available(platform: str = sys.platform) -> bool:
    return platform == "win32"


def _blob_types():
    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    return ctypes, wintypes, DataBlob


def _call(fn_name: str, data: bytes) -> bytes:
    ctypes, wintypes, DataBlob = _blob_types()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = getattr(crypt32, fn_name)
    fn.argtypes = [
        ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.POINTER(DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob),
    ]
    fn.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_buf = ctypes.create_string_buffer(data, len(data))
    ent_buf = ctypes.create_string_buffer(_ENTROPY, len(_ENTROPY))
    blob_in = DataBlob(len(data), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    blob_ent = DataBlob(len(_ENTROPY), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DataBlob()
    if not fn(ctypes.byref(blob_in), None, ctypes.byref(blob_ent), None, None,
              _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out)):
        raise OSError(ctypes.get_last_error(), f"{fn_name} failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def protect(secret: str) -> str:
    """Encrypted text for the account file, or "" when it cannot be stored safely."""
    if not secret or not available():
        return ""
    try:
        raw = _call("CryptProtectData", secret.encode("utf-8"))
    except OSError:
        return ""
    return PREFIX + base64.b64encode(raw).decode("ascii")


def unprotect(stored: str) -> str:
    """Plain secret, or "" when missing / written by another Windows user or PC."""
    if not stored or not stored.startswith(PREFIX) or not available():
        return ""
    try:
        raw = base64.b64decode(stored[len(PREFIX):])
        return _call("CryptUnprotectData", raw).decode("utf-8")
    except (OSError, ValueError, UnicodeDecodeError):
        return ""
