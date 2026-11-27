from __future__ import annotations

import tkinter as tk
from tkinter import ttk


BG = "#F4F6F8"
SURFACE = "#FFFFFF"
SURFACE_ALT = "#F8FAFC"
SIDEBAR = "#16202A"
SIDEBAR_ACTIVE = "#22313F"
SIDEBAR_TEXT = "#D8E1E8"
SIDEBAR_MUTED = "#93A4B2"
TEXT = "#18212B"
MUTED = "#667484"
SUBTLE = "#8A98A7"
BORDER = "#DDE3E9"
BORDER_STRONG = "#C8D1DB"
ACCENT = "#0F766E"
ACCENT_HOVER = "#0B625C"
ACCENT_SOFT = "#E8F4F1"
SUCCESS = "#19734D"
SUCCESS_SOFT = "#E9F6EF"
WARNING = "#A15C12"
WARNING_SOFT = "#FFF4E5"
DANGER = "#B42318"
DANGER_SOFT = "#FEECE9"
BLUE = "#2563A8"
BLUE_SOFT = "#EAF2FC"

FONT = "Microsoft YaHei UI"
MONO = "Cascadia Mono"


def apply_theme(root: tk.Tk) -> None:
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    style.configure(
        ".",
        font=(FONT, 10),
        background=BG,
        foreground=TEXT,
    )
    style.configure(
        "Treeview",
        background=SURFACE,
        fieldbackground=SURFACE,
        foreground=TEXT,
        borderwidth=0,
        relief="flat",
        rowheight=38,
        font=(FONT, 10),
    )
    style.map(
        "Treeview",
        background=[("selected", ACCENT_SOFT)],
        foreground=[("selected", TEXT)],
    )
    style.configure(
        "Treeview.Heading",
        background=SURFACE_ALT,
        foreground=MUTED,
        borderwidth=0,
        relief="flat",
        padding=(10, 9),
        font=(FONT, 9, "bold"),
    )
    style.map("Treeview.Heading", background=[("active", SURFACE_ALT)])
    style.configure(
        "Vertical.TScrollbar",
        background=BORDER,
        troughcolor=SURFACE,
        borderwidth=0,
        arrowsize=12,
    )
    style.configure(
        "TEntry",
        fieldbackground=SURFACE,
        foreground=TEXT,
        bordercolor=BORDER_STRONG,
        lightcolor=BORDER_STRONG,
        darkcolor=BORDER_STRONG,
        padding=(10, 8),
    )
    style.map(
        "TEntry",
        bordercolor=[("focus", ACCENT)],
        lightcolor=[("focus", ACCENT)],
        darkcolor=[("focus", ACCENT)],
    )
    style.configure(
        "TCombobox",
        fieldbackground=SURFACE,
        background=SURFACE,
        foreground=TEXT,
        bordercolor=BORDER_STRONG,
        arrowcolor=MUTED,
        padding=(8, 7),
    )
    style.map(
        "TCombobox",
        bordercolor=[("focus", ACCENT)],
        fieldbackground=[("readonly", SURFACE)],
        selectbackground=[("readonly", SURFACE)],
        selectforeground=[("readonly", TEXT)],
    )
    style.configure(
        "TSpinbox",
        fieldbackground=SURFACE,
        background=SURFACE,
        foreground=TEXT,
        bordercolor=BORDER_STRONG,
        arrowcolor=MUTED,
        padding=(8, 7),
    )
    style.configure(
        "TCheckbutton",
        background=SURFACE,
        foreground=TEXT,
        font=(FONT, 10),
        padding=(0, 2),
    )
    style.map("TCheckbutton", background=[("active", SURFACE)])
    style.configure(
        "Vista.TCheckbutton",
        background=SURFACE,
        foreground=TEXT,
        font=(FONT, 10),
    )
    style.configure(
        "TNotebook",
        background=BG,
        borderwidth=0,
    )
