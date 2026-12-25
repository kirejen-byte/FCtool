"""Cross-app session lock so only one of FCTool / FCPilot shows previews.

Uses a session-scoped Win32 named mutex (``Local\\FCTool.PreviewOwner``) and
shared-memory info block (``Local\\FCTool.PreviewOwner.Info``) storing
``(magic, pid, app_id)``. Respects ``FCTOOL_INSTANCE_SCOPE`` using the same
sanitization rules as ``single_instance.py`` so tests never touch live apps.

Stdlib + ctypes only; on non-Win32 platforms (or unexpected Win32 errors) it
fails open so previews still work.
"""
from __future__ import annotations

import logging
import os
import struct
import sys
import threading

log = logging.getLogger(__name__)

MUTEX_NAME = "Local\\FCTool.PreviewOwner"
MAPPING_NAME = "Local\\FCTool.PreviewOwner.Info"
SCOPE_ENV = "FCTOOL_INSTANCE_SCOPE"
_SCOPE_MAX = 64

_MAGIC = 0x5052564F  # "PRVO"
_RECORD = struct.Struct("<III")  # magic, pid, app_id

_APP_TO_ID = {"FCTool": 1, "FCPilot": 2}
_ID_TO_APP = {1: "FCTool", 2: "FCPilot"}

_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_PAGE_READWRITE = 0x04
_FILE_MAP_ALL_ACCESS = 0x000F001F
_INVALID_HANDLE_VALUE = -1


def _scope_suffix() -> str:
    raw = os.environ.get(SCOPE_ENV, "")
    if not raw:
        return ""
    safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in raw)
    safe = safe[:_SCOPE_MAX].strip("._")
    if not safe or safe.casefold() == "pilot":
        return ""
    return f".scope.{safe}"


def object_names() -> tuple[str, str]:
    suf = _scope_suffix()
    return (f"{MUTEX_NAME}{suf}", f"{MAPPING_NAME}{suf}")


class _Win32PreviewLockApi:
    """Thin ctypes wrapper for a non-blocking session mutex + shared-mem tag."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        k32.ReleaseMutex.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CreateFileMappingW.argtypes = [
            wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
        ]
        k32.CreateFileMappingW.restype = wintypes.HANDLE
        k32.MapViewOfFile.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, ctypes.c_size_t,
        ]
        k32.MapViewOfFile.restype = wintypes.LPVOID
        k32.UnmapViewOfFile.argtypes = [wintypes.LPCVOID]
        k32.UnmapViewOfFile.restype = wintypes.BOOL
        self._k32 = k32
        self._mutex_name, self._mapping_name = object_names()
        self._mutex = None
        self._mapping = None
        self._view = None

    def _ensure_handles(self) -> None:
        if not self._mutex:
            self._mutex = self._k32.CreateMutexW(None, False, self._mutex_name)
        if not self._mapping:
            hmap = self._k32.CreateFileMappingW(
                self._ctypes.c_void_p(_INVALID_HANDLE_VALUE),
                None,
                _PAGE_READWRITE,
                0,
                _RECORD.size,
                self._mapping_name,
            )
            if hmap:
                self._mapping = hmap
                self._view = self._k32.MapViewOfFile(
                    hmap, _FILE_MAP_ALL_ACCESS, 0, 0, _RECORD.size
                )

    def try_acquire(self, app_name: str, pid: int) -> tuple[bool, str]:
        self._ensure_handles()
        if not self._mutex:
            return (True, "")
        rc = self._k32.WaitForSingleObject(self._mutex, 0)
        if rc in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            self._write_holder(app_name, pid)
            return (True, "")
        return (False, self._read_holder() or "another app")

    def release(self) -> None:
        if self._mutex:
            try:
                self._write_holder("", 0)
            except Exception:
                pass
            try:
                self._k32.ReleaseMutex(self._mutex)
            except Exception:
                pass

    def close(self) -> None:
        self.release()
        if self._view:
            try:
                self._k32.UnmapViewOfFile(self._view)
            except Exception:
                pass
            self._view = None
        if self._mapping:
            try:
                self._k32.CloseHandle(self._mapping)
            except Exception:
                pass
            self._mapping = None
        if self._mutex:
            try:
                self._k32.CloseHandle(self._mutex)
            except Exception:
                pass
            self._mutex = None

    def _write_holder(self, app_name: str, pid: int) -> None:
        if not self._view:
            return
        app_id = _APP_TO_ID.get(app_name, 0)
        data = _RECORD.pack(_MAGIC, int(pid) & 0xFFFFFFFF, app_id)
        self._ctypes.memmove(self._view, data, len(data))

    def _read_holder(self) -> str:
        if not self._view:
            return ""
        raw = self._ctypes.string_at(self._view, _RECORD.size)
        magic, _pid, app_id = _RECORD.unpack(raw)
        if magic != _MAGIC:
            return ""
        return _ID_TO_APP.get(app_id, "")


class InMemoryPreviewLockHub:
    """Thread-safe fake lock backend for deterministic cross-app tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner_token: object | None = None
        self._owner_app: str = ""

    def make_api(self) -> "_FakeApi":
        return _FakeApi(self)


class _FakeApi:
    def __init__(self, hub: InMemoryPreviewLockHub) -> None:
        self._hub = hub
        self._token = object()

    def try_acquire(self, app_name: str, pid: int) -> tuple[bool, str]:
        del pid
        with self._hub._lock:
            if self._hub._owner_token is None or self._hub._owner_token is self._token:
                self._hub._owner_token = self._token
                self._hub._owner_app = str(app_name)
                return (True, "")
            return (False, self._hub._owner_app or "another app")

    def release(self) -> None:
        with self._hub._lock:
            if self._hub._owner_token is self._token:
                self._hub._owner_token = None
                self._hub._owner_app = ""

    def close(self) -> None:
        self.release()


class PreviewOwnerLock:
    """High-level non-blocking owner lock for FCTool / FCPilot previews."""

    def __init__(self, app_name: str, *, api=None, pid: int | None = None) -> None:
        self._app_name = str(app_name or "FCTool")
        self._pid = os.getpid() if pid is None else int(pid)
        self._held = False
        if api is not None:
            self._api = api
        elif sys.platform == "win32":
            try:
                self._api = _Win32PreviewLockApi()
            except Exception as exc:
                log.warning("[preview-lock] Win32 lock unavailable: %s", exc)
                self._api = None
        else:
            self._api = None

    def is_held_by_me(self) -> bool:
        return self._held

    def try_acquire(self) -> tuple[bool, str]:
        if self._held:
            return (True, "")
        if self._api is None:
            self._held = True
            return (True, "")
        try:
            ok, holder = self._api.try_acquire(self._app_name, self._pid)
        except Exception as exc:
            log.warning("[preview-lock] try_acquire failed open: %s", exc)
            self._held = True
            return (True, "")
        if ok:
            self._held = True
            return (True, "")
        return (False, str(holder or "another app"))

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        if self._api is not None:
            try:
                self._api.release()
            except Exception:
                pass
