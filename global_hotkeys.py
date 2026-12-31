"""Windows global hotkeys without a console or a third-party dependency.

The hotkeys are registered on a dedicated thread with its own Win32 message
loop.  Events are returned through the same queue used by the process
controller, so Tkinter is only touched from its main thread.
"""

from __future__ import annotations

import ctypes
import os
import queue
import threading
from ctypes import wintypes


class _POINTL(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", _POINTL),
    ]


class GlobalHotkeys:
    """Register Ctrl+Alt+F9/F10/L and deliver hotkey events to a queue."""

    TOGGLE = 1
    WINDOW = 2
    LOGS = 3
    _HOTKEYS = (
        (TOGGLE, 0x78),  # VK_F9
        (WINDOW, 0x79),  # VK_F10
        (LOGS, 0x4C),    # VK_L
    )
    _MODIFIERS = 0x0001 | 0x0002 | 0x4000  # ALT | CONTROL | NOREPEAT
    _WM_HOTKEY = 0x0312
    _WM_QUIT = 0x0012

    def __init__(self, events: queue.Queue) -> None:
        self.events = events
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._stopping = False
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> bool:
        if os.name != "nt":
            return False
        with self._lock:
            if self.running:
                return True
            self._stopping = False
            self._ready.clear()
            self._thread = threading.Thread(
                target=self._run, name="global-hotkeys", daemon=True
            )
            self._thread.start()
        return True

    def _run(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._declare_api(user32, kernel32)
        self._thread_id = kernel32.GetCurrentThreadId()
        message = _MSG()
        # Force creation of this thread's message queue before stop() can post.
        user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)
        registered: list[int] = []
        try:
            for hotkey_id, virtual_key in self._HOTKEYS:
                if user32.RegisterHotKey(
                    None, hotkey_id, self._MODIFIERS, virtual_key
                ):
                    registered.append(hotkey_id)
                else:
                    error = ctypes.get_last_error()
                    self.events.put((
                        "log",
                        f"Глобальная горячая клавиша {hotkey_id} не зарегистрирована "
                        f"(Win32 error {error}).",
                    ))
            self._ready.set()
            while not self._stopping:
                result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
                if result == -1:
                    error = ctypes.get_last_error()
                    self.events.put(("log", f"Ошибка очереди горячих клавиш: {error}"))
                    break
                if result == 0:
                    break
                if message.message == self._WM_HOTKEY:
                    self.events.put(("hotkey", int(message.wParam)))
        finally:
            for hotkey_id in registered:
                user32.UnregisterHotKey(None, hotkey_id)
            self._ready.set()
            self._thread_id = 0

    @staticmethod
    def _declare_api(user32, kernel32) -> None:
        user32.RegisterHotKey.argtypes = [
            wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT
        ]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT
        ]
        user32.GetMessageW.restype = ctypes.c_int
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
            wintypes.UINT,
        ]
        user32.PeekMessageW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        user32.PostThreadMessageW.argtypes = [
            wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        ]
        user32.PostThreadMessageW.restype = wintypes.BOOL

    def stop(self) -> None:
        self._stopping = True
        thread = self._thread
        thread_id = self._thread_id
        if thread_id and os.name == "nt":
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.PostThreadMessageW.argtypes = [
                    wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
                ]
                user32.PostThreadMessageW.restype = wintypes.BOOL
                user32.PostThreadMessageW(thread_id, self._WM_QUIT, 0, 0)
            except (OSError, AttributeError):
                pass
        if thread and thread is not threading.current_thread():
            thread.join(timeout=2)
        with self._lock:
            self._thread = None
            self._thread_id = 0
