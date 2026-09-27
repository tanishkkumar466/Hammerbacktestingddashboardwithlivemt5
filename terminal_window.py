"""
Keep an API account's MT5 terminal windows hidden.

MetaTrader 5 has no headless mode — the Python API needs a running terminal64.exe —
so API accounts hide every window that belongs to their own portable terminal
(matched by the exe path, so the user's normal MT5 is never touched).
The C++ engine does the same for terminals it starts; this also covers a terminal
that MetaTrader5.initialize() had to start itself.

Windows only (no-op elsewhere). Set HAMMER_SHOW_MT5=1 to leave the windows visible.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Callable, Dict, Optional

SHOW_MT5_ENV = "HAMMER_SHOW_MT5"
FAST_SECONDS = 90.0      # terminal boot + login: MT5 may re-show its window several times
FAST_INTERVAL = 0.1
SLOW_INTERVAL = 1.0


def hiding_enabled(platform: str = sys.platform) -> bool:
    return platform == "win32" and os.environ.get(SHOW_MT5_ENV) != "1"


def same_exe(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def hide_windows_of_exe(exe_path: str) -> int:
    """Hide every visible top-level window whose process runs exe_path. Returns the count."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    process_query_limited_information = 0x1000

    def image_of(pid: int) -> str:
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            kernel32.CloseHandle(handle)

    owned: Dict[int, bool] = {}
    hidden = 0

    def visit(hwnd, _lparam):
        nonlocal hidden
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in owned:
            owned[pid.value] = same_exe(image_of(pid.value), exe_path)
        if owned[pid.value]:
            user32.ShowWindow(hwnd, 0)  # SW_HIDE
            hidden += 1
        return True

    user32.EnumWindows(enum_proc(visit), 0)
    return hidden


class TerminalWindowHider:
    """Background thread that keeps one terminal's windows hidden until stop()."""

    def __init__(
        self,
        hide_fn: Callable[[str], int] = hide_windows_of_exe,
        enabled: Optional[Callable[[], bool]] = None,
        fast_seconds: float = FAST_SECONDS,
        fast_interval: float = FAST_INTERVAL,
        slow_interval: float = SLOW_INTERVAL,
    ):
        self._hide_fn = hide_fn
        self._enabled = enabled or hiding_enabled
        self._fast_seconds = fast_seconds
        self._fast_interval = fast_interval
        self._slow_interval = slow_interval
        self._stop: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None
        self.exe_path = ""

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, exe_path: str) -> bool:
        self.stop()
        exe_path = (exe_path or "").strip()
        if not exe_path or not self._enabled():
            return False
        stop = threading.Event()
        self._stop = stop
        self.exe_path = exe_path
        self._thread = threading.Thread(
            target=self._run, args=(exe_path, stop), name="mt5-window-hider", daemon=True,
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        self._stop = None
        self._thread = None
        self.exe_path = ""

    def _run(self, exe_path: str, stop: threading.Event) -> None:
        t0 = time.monotonic()
        while not stop.is_set():
            try:
                self._hide_fn(exe_path)
            except Exception:
                pass
            fast = time.monotonic() - t0 < self._fast_seconds
            stop.wait(self._fast_interval if fast else self._slow_interval)
