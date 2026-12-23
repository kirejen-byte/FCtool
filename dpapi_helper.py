"""Windows DPAPI wrapper for encrypting Hub secrets at rest (stdlib only).

Uses ``crypt32.CryptProtectData`` / ``CryptUnprotectData`` under the current
Windows user scope with ``CRYPTPROTECT_UI_FORBIDDEN`` so no password prompt is
ever shown. On non-Windows platforms or if DPAPI fails, degrades gracefully
and logs a warning once.
"""
from __future__ import annotations

import base64
import ctypes
import logging
import os

log = logging.getLogger(__name__)

_DPAPI_PREFIX = "dpapi:"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1

_warned_protect = False
_warned_unprotect = False

if os.name == "nt":
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL

    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def protect_secret(plaintext: str) -> str:
    """Encrypt *plaintext* with Windows DPAPI and return a ``dpapi:`` string."""
    global _warned_protect
    text = str(plaintext or "")
    if not text:
        return ""
    if os.name != "nt":
        if not _warned_protect:
            _warned_protect = True
            log.warning("[dpapi] DPAPI unavailable on non-Windows platform; storing plaintext")
        return text
    try:
        raw = text.encode("utf-8")
        buf = ctypes.create_string_buffer(raw, len(raw))
        in_blob = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
        out_blob = _DATA_BLOB()
        ok = _crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), "CryptProtectData failed")
        try:
            encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                _kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))
        return _DPAPI_PREFIX + base64.b64encode(encrypted).decode("ascii")
    except Exception as exc:
        if not _warned_protect:
            _warned_protect = True
            log.warning("[dpapi] protect_secret failed (%s); storing plaintext", type(exc).__name__)
        return text


def unprotect_secret_checked(stored: str) -> tuple[str, bool]:
    """Decrypt a ``dpapi:`` string and report whether decryption succeeded.

    Returns ``(plaintext, True)`` for empty strings, legacy plaintext, and
    successfully decrypted DPAPI blobs. Returns ``("", False)`` ONLY when
    *stored* starts with ``dpapi:`` and could not be decrypted (for example,
    after moving the config to another PC or Windows account).
    """
    global _warned_unprotect
    text = str(stored or "")
    if not text:
        return "", True
    if not text.startswith(_DPAPI_PREFIX):
        return text, True
    if os.name != "nt":
        if not _warned_unprotect:
            _warned_unprotect = True
            log.warning("[dpapi] cannot decrypt DPAPI secret on non-Windows platform")
        return "", False
    try:
        b64 = text[len(_DPAPI_PREFIX):]
        raw = base64.b64decode(b64.encode("ascii"), validate=True)
        buf = ctypes.create_string_buffer(raw, len(raw))
        in_blob = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
        out_blob = _DATA_BLOB()
        ok = _crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), "CryptUnprotectData failed")
        try:
            decrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                _kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))
        return decrypted.decode("utf-8"), True
    except Exception as exc:
        if not _warned_unprotect:
            _warned_unprotect = True
            log.warning("[dpapi] unprotect_secret failed (%s)", type(exc).__name__)
        return "", False


def unprotect_secret(stored: str) -> str:
    """Decrypt a ``dpapi:`` string or return legacy plaintext as-is."""
    plain, _ok = unprotect_secret_checked(stored)
    return plain
