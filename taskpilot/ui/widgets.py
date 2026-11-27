from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable

from .icons import IconFactory
from .theme import (
    ACCENT_SOFT,
    BG,
    BORDER,
    FONT,
    MUTED,
    SURFACE,
    SURFACE_ALT,
    TEXT,
)


class ToolTip:
    def __init__(self, widget: tk.Widget, text: str, delay: int = 450) -> None:
        self.widget = widget
        self.text = text
        self.delay = delay
        self._after_id: str | None = None
        self._window: tk.Toplevel | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event: tk.Event) -> None:
        self._cancel()
        self._after_id = self.widget.after(self.delay, self._show)

    def _cancel(self) -> None:
        if self._after_id:
            self.widget.after_cancel(self._after_id)
            self._after_id = None

    def _show(self) -> None:
        if self._window or not self.text:
            return
        x = self.widget.winfo_rootx() + self.widget.winfo_width() // 2
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 7
        window = tk.Toplevel(self.widget)
        window.wm_overrideredirect(True)
        window.configure(bg="#26323D")
        label = tk.Label(
            window,
            text=self.text,
            bg="#26323D",
            fg="#FFFFFF",
            font=(FONT, 9),
            padx=9,
            pady=6,
        )
        label.pack()
        window.update_idletasks()
        x = max(4, x - window.winfo_width() // 2)
        window.geometry(f"+{x}+{y}")
        self._window = window

    def _hide(self, _event: tk.Event | None = None) -> None:
        self._cancel()
        if self._window:
            self._window.destroy()
            self._window = None


class IconButton(tk.Button):
    def __init__(
        self,
        master: tk.Misc,
        icon_factory: IconFactory,
        icon: str,
        text: str = "",
        command: Callable[[], None] | None = None,
        *,
        tone: str = "default",
        tooltip: str = "",
        size: int = 17,
        font_size: int = 10,
        width: int | None = None,
    ) -> None:
        palettes = {
            "default": (SURFACE, TEXT, SURFACE_ALT, BORDER),
            "ghost": (BG, TEXT, ACCENT_SOFT, BG),
            "accent": ("#0F766E", "#FFFFFF", "#0B625C", "#0F766E"),
            "sidebar": ("#22313F", "#EAF0F4", "#2A3C4C", "#22313F"),
            "danger": ("#B42318", "#FFFFFF", "#942016", "#B42318"),
        }
        bg, fg, active_bg, border = palettes[tone]
        super().__init__(
            master,
            text=text,
            image=icon_factory.get(icon, fg, size),
            compound=tk.LEFT,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=active_bg,
            activeforeground=fg,
            disabledforeground="#9AA6B2",
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            font=(FONT, font_size, "bold" if tone == "accent" else "normal"),
            padx=11 if text else 7,
            pady=8,
            width=width or 0,
        )
        if text:
            self.configure(anchor=tk.W, padx=11)
        self._tooltip = ToolTip(self, tooltip) if tooltip else None


class NavButton(tk.Button):
    def __init__(
        self,
        master: tk.Misc,
        icon_factory: IconFactory,
        icon: str,
        text: str,
        command: Callable[[], None],
    ) -> None:
        super().__init__(
            master,
            text=text,
            image=icon_factory.get(icon, "#AFC0CD", 18),
            compound=tk.LEFT,
            command=command,
            bg="#16202A",
            fg="#AFC0CD",
            activebackground="#22313F",
            activeforeground="#FFFFFF",
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            anchor=tk.W,
            cursor="hand2",
            padx=15,
            pady=11,
            font=(FONT, 10),
        )
        self._active = False

    def set_active(self, active: bool, icon_factory: IconFactory, icon: str) -> None:
        self._active = active
        if active:
            self.configure(
                bg="#22313F",
                fg="#FFFFFF",
                image=icon_factory.get(icon, "#61C8B9", 18),
                font=(FONT, 10, "bold"),
            )
        else:
            self.configure(
                bg="#16202A",
                fg="#AFC0CD",
                image=icon_factory.get(icon, "#AFC0CD", 18),
                font=(FONT, 10),
            )


class Panel(tk.Frame):
    def __init__(self, master: tk.Misc, **kwargs: object) -> None:
        super().__init__(
            master,
            bg=SURFACE,
            highlightbackground=BORDER,
            highlightcolor=BORDER,
            highlightthickness=1,
            bd=0,
            **kwargs,
        )


class Divider(tk.Frame):
    def __init__(self, master: tk.Misc, padx: int = 0, pady: int = 0) -> None:
        super().__init__(master, bg=BORDER, height=1)
        self.pack_propagate(False)
        self.grid_propagate(False)
        if padx:
            self.configure(highlightbackground=BG)


class StatusPill(tk.Label):
    COLORS = {
        "ready": ("#E9F6EF", "#19734D"),
        "running": ("#EAF2FC", "#2563A8"),
        "warning": ("#FFF4E5", "#A15C12"),
        "error": ("#FEECE9", "#B42318"),
        "neutral": ("#EDF1F4", "#667484"),
    }

    def __init__(self, master: tk.Misc, text: str = "就绪") -> None:
        super().__init__(
            master,
            text=text,
            font=(FONT, 9, "bold"),
            padx=10,
            pady=5,
        )
        self.set(text, "ready")

    def set(self, text: str, tone: str = "neutral") -> None:
        bg, fg = self.COLORS.get(tone, self.COLORS["neutral"])
        self.configure(text=text, bg=bg, fg=fg)


class SectionTitle(tk.Frame):
    def __init__(
        self,
        master: tk.Misc,
        title: str,
        subtitle: str = "",
        icon_factory: IconFactory | None = None,
        icon: str = "",
    ) -> None:
        super().__init__(master, bg=SURFACE)
        if icon_factory and icon:
            tk.Label(
                self,
                image=icon_factory.get(icon, "#0F766E", 18),
                bg=SURFACE,
            ).pack(side=tk.LEFT, padx=(0, 9))
        text_frame = tk.Frame(self, bg=SURFACE)
        text_frame.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(
            text_frame,
            text=title,
            bg=SURFACE,
            fg=TEXT,
            font=(FONT, 12, "bold"),
            anchor=tk.W,
        ).pack(fill=tk.X)
        if subtitle:
            tk.Label(
                text_frame,
                text=subtitle,
                bg=SURFACE,
                fg=MUTED,
                font=(FONT, 9),
                anchor=tk.W,
            ).pack(fill=tk.X, pady=(2, 0))


class ScrollableFrame(tk.Frame):
    def __init__(self, master: tk.Misc, bg: str = BG) -> None:
        super().__init__(master, bg=bg)
        self.canvas = tk.Canvas(
            self,
            bg=bg,
            bd=0,
            highlightthickness=0,
            yscrollincrement=24,
        )
        self.scrollbar = ttk.Scrollbar(
            self,
            orient=tk.VERTICAL,
            command=self.canvas.yview,
        )
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._window_id = self.canvas.create_window(
            (0, 0),
            window=self.inner,
            anchor=tk.NW,
        )
        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel, add="+")

    def _on_inner_configure(self, _event: tk.Event) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event: tk.Event) -> None:
        self.canvas.itemconfigure(self._window_id, width=event.width)

    def _on_mousewheel(self, event: tk.Event) -> None:
        try:
            if self.winfo_containing(event.x_root, event.y_root) is None:
                return
            widget = self.winfo_containing(event.x_root, event.y_root)
            parent = widget
            while parent is not None:
                if parent == self.canvas or parent == self.inner:
                    self.canvas.yview_scroll(int(-event.delta / 120), "units")
                    return
                parent = parent.master
        except (tk.TclError, AttributeError):
            return
