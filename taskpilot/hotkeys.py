from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes
from typing import Callable

from .wininput import KEY_MAP, parse_hotkey


WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
PM_NOREMOVE = 0x0000


class GlobalHotkeyManager:
    def __init__(
        self,
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        on_error: Callable[[str], None],
        on_pause: Callable[[], None],
        on_restart: Callable[[], None] | None = None,
    ) -> None:
        self.on_start = on_start
        self.on_stop = on_stop
        self.on_error = on_error
        self.on_pause = on_pause
        self.on_restart = on_restart
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self._error: str | None = None
        self._hotkey = ""
        self._stop_hotkey = "F8"
        self._pause_hotkey = "Ctrl+Alt+P"
        self._restart_hotkey = "Ctrl+Alt+R"

    def start(
        self,
        hotkey: str,
        stop_hotkey: str = "F8",
        pause_hotkey: str = "Ctrl+Alt+P",
        restart_hotkey: str = "Ctrl+Alt+R",
    ) -> None:
        self.stop()
        self._hotkey = hotkey
        self._stop_hotkey = stop_hotkey
        self._pause_hotkey = pause_hotkey
        self._restart_hotkey = restart_hotkey
        self._error = None
        self._ready.clear()
        self._thread = threading.Thread(target=self._message_loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)
        if self._error:
            error = self._error
            self.stop()
            raise ValueError(error)

    def _message_loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = kernel32.GetCurrentThreadId()
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)
        try:
            start_mods, start_vk = parse_hotkey(self._hotkey)
            stop_mods, stop_vk = parse_hotkey(self._stop_hotkey)
            pause_mods, pause_vk = parse_hotkey(self._pause_hotkey)
            restart_mods, restart_vk = parse_hotkey(self._restart_hotkey)
            if not user32.RegisterHotKey(None, 1, start_mods, start_vk):
                raise ValueError("启动快捷键已被其他程序占用。")
            if not user32.RegisterHotKey(None, 2, stop_mods, stop_vk):
                user32.UnregisterHotKey(None, 1)
                raise ValueError("停止快捷键已被其他程序占用。")
            if not user32.RegisterHotKey(None, 3, pause_mods, pause_vk):
                user32.UnregisterHotKey(None, 1)
                user32.UnregisterHotKey(None, 2)
                raise ValueError("暂停快捷键已被其他程序占用。")
            if not user32.RegisterHotKey(None, 4, restart_mods, restart_vk):
                user32.UnregisterHotKey(None, 1)
                user32.UnregisterHotKey(None, 2)
                user32.UnregisterHotKey(None, 3)
                raise ValueError("重新开始快捷键已被其他程序占用。")
        except Exception as exc:
            self._error = str(exc)
            self._ready.set()
            return

        self._ready.set()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    if msg.wParam == 1:
                        self.on_start()
                    elif msg.wParam == 2:
                        self.on_stop()
                    elif msg.wParam == 3:
                        self.on_pause()
                    elif msg.wParam == 4 and self.on_restart:
                        self.on_restart()
        finally:
            user32.UnregisterHotKey(None, 1)
            user32.UnregisterHotKey(None, 2)
            user32.UnregisterHotKey(None, 3)
            user32.UnregisterHotKey(None, 4)

    def stop(self) -> None:
        if self._thread and self._thread.is_alive():
            if self._thread_id:
                ctypes.windll.user32.PostThreadMessageW(
                    self._thread_id, WM_QUIT, 0, 0
                )
            self._thread.join(timeout=1.0)
        self._thread = None
        self._thread_id = None


def qt_or_tk_hotkey_label(display: str) -> str:
    return " + ".join(part.strip() for part in display.split("+") if part.strip())
