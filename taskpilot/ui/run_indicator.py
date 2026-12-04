from __future__ import annotations

import tkinter as tk
from collections.abc import Callable


RUNNING_COLOR = "#22C55E"
STOPPED_COLOR = "#EF4444"


def indicator_color(running: bool) -> str:
    return RUNNING_COLOR if running else STOPPED_COLOR


class RunStatusIndicator:
    SIZE = 24
    MARGIN = 12
    TRANSPARENT_COLOR = "#010203"

    def __init__(
        self,
        root: tk.Misc,
        on_click: Callable[[], None] | None = None,
    ) -> None:
        self.window = tk.Toplevel(root)
        self.window.title("TaskPilot 状态")
        self._on_click = on_click
        self.window.overrideredirect(True)
        self.window.configure(bg=self.TRANSPARENT_COLOR)
        try:
            self.window.wm_attributes(
                "-transparentcolor",
                self.TRANSPARENT_COLOR,
            )
        except tk.TclError:
            pass
        self.window.attributes("-topmost", True)
        self.canvas = tk.Canvas(
            self.window,
            width=self.SIZE,
            height=self.SIZE,
            bg=self.TRANSPARENT_COLOR,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack()
        self.canvas.create_oval(
            5,
            5,
            20,
            20,
            fill="#0F172A",
            outline="",
        )
        self._dot = self.canvas.create_oval(
            6,
            6,
            19,
            19,
            fill=STOPPED_COLOR,
            outline="#F8FAFC",
            width=1,
        )
        self.canvas.create_oval(
            9,
            9,
            12,
            12,
            fill="#FFFFFF",
            outline="",
            stipple="gray50",
        )
        for widget in (self.window, self.canvas):
            widget.configure(cursor="hand2")
            widget.bind("<Button-1>", self._clicked)
        self._running = False
        self._position()

    def _clicked(self, _event: tk.Event) -> None:
        if self._on_click is not None:
            self._on_click()

    def _position(self) -> None:
        self.window.update_idletasks()
        x = max(0, self.window.winfo_screenwidth() - self.SIZE - self.MARGIN)
        y = self.MARGIN
        self.window.geometry(f"{self.SIZE}x{self.SIZE}+{x}+{y}")

    def set_running(self, running: bool) -> None:
        self._running = bool(running)
        self.canvas.itemconfigure(
            self._dot,
            fill=indicator_color(self._running),
        )
        self.window.attributes("-topmost", True)
        self.window.lift()

    def bring_to_front(self) -> None:
        self.window.attributes("-topmost", True)
        self.window.lift()

    def destroy(self) -> None:
        try:
            self.window.destroy()
        except tk.TclError:
            pass
