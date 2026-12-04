from __future__ import annotations

import os
import queue
import threading
import time
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import ttk
from typing import Any

import pystray

from ..agent import AgentEvent, DesktopAgentRunner
from ..config import (
    SCREENSHOT_WIDTH_OPTIONS,
    SPEED_OPTIONS,
    AppConfig,
    SettingsStore,
    TaskStateStore,
)
from ..hotkeys import GlobalHotkeyManager
from ..model import ModelClient
from ..paths import log_dir
from ..sound import (
    play_error_sound,
    play_info_sound,
    play_pause_sound,
    play_resume_sound,
    play_success_sound,
)
from ..tasks import (
    SUPPORTED_EXTENSIONS,
    TaskFile,
    read_task,
    scan_tasks,
    task_folder_signature,
)
from ..wininput import parse_hotkey
from .icons import IconFactory, icon_image
from .run_indicator import RunStatusIndicator
from .theme import (
    ACCENT,
    ACCENT_SOFT,
    BG,
    BLUE,
    BORDER,
    DANGER,
    FONT,
    MONO,
    MUTED,
    SIDEBAR,
    SIDEBAR_ACTIVE,
    SIDEBAR_MUTED,
    SUBTLE,
    SUCCESS,
    SURFACE,
    SURFACE_ALT,
    TEXT,
    WARNING,
    apply_theme,
)
from .widgets import (
    Divider,
    IconButton,
    NavButton,
    Panel,
    ScrollableFrame,
    SectionTitle,
    StatusPill,
    ToolTip,
)


STATUS_LABELS = {
    "pending": "待处理",
    "done": "已完成",
    "failed": "需检查",
}

KEY_CAPTURE_IGNORE = {
    "Control_L",
    "Control_R",
    "Alt_L",
    "Alt_R",
    "Shift_L",
    "Shift_R",
    "Win_L",
    "Win_R",
    "Super_L",
    "Super_R",
    "Caps_Lock",
    "Num_Lock",
}


class MainWindow:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.store = SettingsStore()
        self.config = self.store.load()
        self.state_store = TaskStateStore()
        self.events: queue.Queue[AgentEvent] = queue.Queue()
        self.tasks: list[TaskFile] = []
        self.selected_task: TaskFile | None = None
        self._task_by_iid: dict[str, TaskFile] = {}
        self._preview_generation = 0
        self._capturing_hotkey = False
        self._capture_target = "start"
        self._binding_id: str | None = None
        self._running = False
        self._job: DesktopAgentRunner | None = None
        self._current_run_path: Path | None = None
        self._connection_busy = False
        self._key_visible = False
        self._tray_icon: pystray.Icon | None = None
        self._tray_thread: threading.Thread | None = None
        self._tray_available = False
        self._quitting = False
        self._folder_signature: tuple[tuple[str, int, int], ...] = ()
        self._paused = False
        self._blocked_for_user = False
        self._compact_layout: bool | None = None
        self._run_indicator: RunStatusIndicator | None = None

        self._configure_window()
        apply_theme(self.root)
        self.icons = IconFactory(self.root)
        self.root.iconphoto(True, self.icons.get("spark", ACCENT, 24))
        self._make_variables()
        self._build_shell()
        self._build_home_page()
        self._build_tasks_page()
        self._build_settings_page()
        self._create_run_indicator()
        self._show_page("home")
        self._refresh_tasks()
        self._apply_responsive_layout()
        self.root.bind("<Configure>", self._on_window_configure)
        self._register_hotkeys(first=True)
        self._start_tray()
        self.root.after(80, self._poll_events)
        self.root.after(1200, self._watch_task_folder)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_window(self) -> None:
        self.root.title("sb游戏修改器")
        self.root.configure(bg=BG)
        width, height = 760, 500
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        x = max(20, (screen_width - width) // 2)
        y = max(20, (screen_height - height) // 2)
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self.root.minsize(720, 460)

    def _create_run_indicator(self) -> None:
        try:
            self._run_indicator = RunStatusIndicator(
                self.root,
                on_click=self._restore_window,
            )
            self._run_indicator.set_running(False)
        except Exception as exc:
            self._run_indicator = None
            self._append_log(f"运行状态标识创建失败：{exc}")

    def _update_run_indicator(self, running: bool) -> None:
        if self._run_indicator is not None:
            self._run_indicator.set_running(running)

    def _on_window_configure(self, event: tk.Event) -> None:
        if event.widget is self.root:
            self._apply_responsive_layout()

    def _apply_responsive_layout(self) -> None:
        compact = (
            self.root.winfo_width() < 900
            or self.root.winfo_height() < 600
        )
        if compact == self._compact_layout:
            return
        self._compact_layout = compact
        self.sidebar.configure(width=184 if compact else 216)
        self.header.grid_configure(padx=18 if compact else 28)
        self.content.grid_configure(padx=18 if compact else 28)
        self.footer.grid_configure(padx=18 if compact else 28)
        self.run_panel.configure(width=290 if compact else 354)
        if compact:
            self.task_tree.column(
                "task",
                width=150,
                minwidth=100,
                stretch=True,
            )
            self.task_tree.column(
                "status",
                width=64,
                minwidth=54,
                stretch=False,
            )
            for column in ("kind", "modified"):
                self.task_tree.column(
                    column,
                    width=0,
                    minwidth=0,
                    stretch=False,
                )
            self.preview_text.grid_remove()
            self.run_log_head.grid_remove()
            self.run_divider.grid_remove()
            self.activity_text.grid_remove()
        else:
            widths = {
                "task": (210, 100, True),
                "kind": (52, 50, False),
                "status": (66, 54, False),
                "modified": (88, 70, False),
            }
            for column, (width, minimum, stretch) in widths.items():
                self.task_tree.column(
                    column,
                    width=width,
                    minwidth=minimum,
                    stretch=stretch,
                )
            self.preview_text.grid()
            self.run_log_head.grid()
            self.run_divider.grid()
            self.activity_text.grid()

    def _make_variables(self) -> None:
        self.folder_var = tk.StringVar(value=self.config.task_folder)
        self.hotkey_var = tk.StringVar(value=self.config.hotkey)
        self.pause_hotkey_var = tk.StringVar(
            value=self.config.pause_hotkey
        )
        self.restart_hotkey_var = tk.StringVar(
            value=self.config.restart_hotkey
        )
        self.base_url_var = tk.StringVar(value=self.config.api_base_url)
        self.model_var = tk.StringVar(value=self.config.model)
        self.api_key_var = tk.StringVar(value="")
        self.speed_var = tk.StringVar(value=self.config.input_speed)
        self.screenshot_width_var = tk.StringVar(
            value=str(self.config.screenshot_width)
        )
        self.include_images_var = tk.BooleanVar(
            value=self.config.include_document_images
        )
        self.human_idle_var = tk.BooleanVar(value=self.config.human_idle_motion)
        self.dry_run_var = tk.BooleanVar(value=self.config.dry_run)
        self.status_var = tk.StringVar(value="就绪")
        self.page_title_var = tk.StringVar(value="任务队列")
        self.page_subtitle_var = tk.StringVar(value="启动快捷键开始任务；Ctrl + Alt + P 暂停或继续")
        self.task_count_var = tk.StringVar(value="0 项任务")
        self.folder_display_var = tk.StringVar(value=self.config.task_folder)
        self.selected_name_var = tk.StringVar(value="尚未选择任务")
        self.selected_meta_var = tk.StringVar(value="")
        self.hotkey_badge_var = tk.StringVar(value=self.config.hotkey)
        self.key_status_var = tk.StringVar(
            value="密钥已安全保存" if self.store.has_saved_key else "尚未保存密钥"
        )
        self.key_status_tone = "ready" if self.store.has_saved_key else "warning"
        self.test_button_text = tk.StringVar(value="测试连接")
        self.save_button_text = tk.StringVar(value="保存设置")
        self.capture_button_text = tk.StringVar(
            value=self._display_hotkey(self.config.hotkey)
        )
        self.restart_capture_button_text = tk.StringVar(
            value=self._display_hotkey(self.config.restart_hotkey)
        )

    def _build_shell(self) -> None:
        self.root.grid_columnconfigure(1, weight=1)
        self.root.grid_rowconfigure(0, weight=1)

        sidebar = tk.Frame(self.root, bg=SIDEBAR, width=184)
        self.sidebar = sidebar
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_propagate(False)
        sidebar.grid_rowconfigure(3, weight=1)

        brand = tk.Frame(sidebar, bg=SIDEBAR)
        brand.grid(row=0, column=0, sticky="ew", padx=20, pady=(23, 28))
        mark = tk.Frame(
            brand,
            bg="#0F766E",
            width=34,
            height=34,
            highlightthickness=0,
        )
        mark.pack(side=tk.LEFT)
        mark.pack_propagate(False)
        tk.Label(
            mark,
            image=self.icons.get("spark", "#FFFFFF", 19),
            bg="#0F766E",
        ).pack(expand=True)
        brand_text = tk.Frame(brand, bg=SIDEBAR)
        brand_text.pack(side=tk.LEFT, padx=(10, 0))
        tk.Label(
            brand_text,
            text="sb游戏修改器",
            bg=SIDEBAR,
            fg="#FFFFFF",
            font=(FONT, 13, "bold"),
            anchor=tk.W,
        ).pack(fill=tk.X)

        nav = tk.Frame(sidebar, bg=SIDEBAR)
        nav.grid(row=1, column=0, sticky="ew", padx=11)
        self.nav_buttons: dict[str, NavButton] = {}
        for key, label, icon in (
            ("home", "首页", "spark"),
            ("tasks", "任务", "tasks"),
            ("settings", "设置", "settings"),
        ):
            button = NavButton(
                nav,
                self.icons,
                icon,
                label,
                command=lambda page=key: self._show_page(page),
            )
            button.pack(fill=tk.X, pady=2)
            self.nav_buttons[key] = button

        side_footer = tk.Frame(sidebar, bg=SIDEBAR)
        side_footer.grid(row=4, column=0, sticky="sew", padx=16, pady=18)
        Divider(side_footer).pack(fill=tk.X, pady=(0, 13))
        log_button = tk.Button(
            side_footer,
            text="运行日志",
            image=self.icons.get("clock", SIDEBAR_MUTED, 16),
            compound=tk.LEFT,
            command=self._open_logs,
            bg=SIDEBAR,
            fg=SIDEBAR_MUTED,
            activebackground=SIDEBAR_ACTIVE,
            activeforeground="#FFFFFF",
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            anchor=tk.W,
            padx=4,
            pady=5,
            font=(FONT, 9),
        )
        log_button.pack(fill=tk.X)
        self.sidebar_status = tk.Label(
            side_footer,
            text="●  待命",
            bg=SIDEBAR,
            fg="#61C8B9",
            font=(FONT, 9),
            anchor=tk.W,
        )
        self.sidebar_status.pack(fill=tk.X, pady=(9, 0), padx=4)

        main = tk.Frame(self.root, bg=BG)
        main.grid(row=0, column=1, sticky="nsew")
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(1, weight=1)

        header = tk.Frame(main, bg=BG, height=82)
        self.header = header
        header.grid(row=0, column=0, sticky="ew", padx=28, pady=(18, 8))
        header.grid_propagate(False)
        header.grid_columnconfigure(0, weight=1)
        title_block = tk.Frame(header, bg=BG)
        title_block.grid(row=0, column=0, sticky="w")
        tk.Label(
            title_block,
            textvariable=self.page_title_var,
            bg=BG,
            fg=TEXT,
            font=(FONT, 21, "bold"),
            anchor=tk.W,
        ).pack(fill=tk.X)
        tk.Label(
            title_block,
            textvariable=self.page_subtitle_var,
            bg=BG,
            fg=MUTED,
            font=(FONT, 9),
            anchor=tk.W,
        ).pack(fill=tk.X, pady=(4, 0))

        header_right = tk.Frame(header, bg=BG)
        header_right.grid(row=0, column=1, sticky="e")
        hotkey_box = tk.Frame(
            header_right,
            bg=SURFACE,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        hotkey_box.pack(side=tk.LEFT, padx=(0, 12))
        tk.Label(
            hotkey_box,
            image=self.icons.get("keyboard", MUTED, 15),
            bg=SURFACE,
        ).pack(side=tk.LEFT, padx=(10, 6), pady=8)
        tk.Label(
            hotkey_box,
            textvariable=self.hotkey_badge_var,
            bg=SURFACE,
            fg=TEXT,
            font=(MONO, 9),
        ).pack(side=tk.LEFT, padx=(0, 10), pady=8)
        self.header_status = StatusPill(header_right, "就绪")
        self.header_status.pack(side=tk.LEFT)

        self.content = tk.Frame(main, bg=BG)
        self.content.grid(row=1, column=0, sticky="nsew", padx=28)
        self.content.grid_columnconfigure(0, weight=1)
        self.content.grid_rowconfigure(0, weight=1)

        footer = tk.Frame(main, bg=BG, height=38)
        self.footer = footer
        footer.grid(row=2, column=0, sticky="ew", padx=28)
        footer.grid_propagate(False)
        tk.Label(
            footer,
            image=self.icons.get("shield", SUCCESS, 14),
            bg=BG,
        ).pack(side=tk.LEFT, pady=(7, 0))
        tk.Label(
            footer,
            textvariable=self.status_var,
            bg=BG,
            fg=MUTED,
            font=(FONT, 9),
            anchor=tk.W,
        ).pack(side=tk.LEFT, padx=(7, 0), pady=(7, 0))
        tk.Label(
            footer,
            text="F8  紧急停止",
            bg=BG,
            fg=SUBTLE,
            font=(MONO, 8),
        ).pack(side=tk.RIGHT, pady=(8, 0))

        self.tasks_page = tk.Frame(self.content, bg=BG)
        self.settings_page = tk.Frame(self.content, bg=BG)
        for page in (self.tasks_page, self.settings_page):
            page.grid(row=0, column=0, sticky="nsew")

    def _build_home_page(self) -> None:
        self.home_page = tk.Frame(self.content, bg=BG)
        self.home_page.grid(row=0, column=0, sticky="nsew")
        tk.Label(
            self.home_page,
            text="sb游戏修改器",
            bg=BG,
            fg=TEXT,
            font=(FONT, 34, "bold"),
        ).place(relx=0.5, rely=0.47, anchor=tk.CENTER)

    def _show_page(self, page: str) -> None:
        if page == "home":
            self.home_page.tkraise()
            self.header.grid_remove()
            self.footer.grid_remove()
        elif page == "tasks":
            self.tasks_page.tkraise()
            self.header.grid()
            self.footer.grid()
            self.page_title_var.set("任务队列")
            self.page_subtitle_var.set("启动快捷键开始任务；Ctrl + Alt + P 暂停或继续")
        else:
            self.settings_page.tkraise()
            self.header.grid()
            self.footer.grid()
            self.page_title_var.set("设置")
            self.page_subtitle_var.set("配置任务来源、模型和执行参数")
        for key, button in self.nav_buttons.items():
            icon = {
                "home": "spark",
                "tasks": "tasks",
                "settings": "settings",
            }[key]
            button.set_active(
                key == page,
                self.icons,
                icon,
            )

    def _build_tasks_page(self) -> None:
        page = self.tasks_page
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(1, weight=1)

        toolbar = tk.Frame(page, bg=BG)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        toolbar.grid_columnconfigure(1, weight=1)
        tk.Label(
            toolbar,
            image=self.icons.get("folder", ACCENT, 16),
            bg=BG,
        ).grid(row=0, column=0, padx=(0, 7))
        folder_label = tk.Label(
            toolbar,
            textvariable=self.folder_display_var,
            bg=BG,
            fg=MUTED,
            font=(FONT, 9),
            anchor=tk.W,
        )
        folder_label.grid(row=0, column=1, sticky="ew")
        ToolTip(folder_label, self.config.task_folder)
        IconButton(
            toolbar,
            self.icons,
            "folder",
            "打开文件夹",
            self._open_task_folder,
            tone="ghost",
            font_size=9,
        ).grid(row=0, column=2, padx=(8, 6))
        refresh = IconButton(
            toolbar,
            self.icons,
            "refresh",
            "",
            self._refresh_tasks,
            tone="ghost",
            tooltip="重新扫描任务",
        )
        refresh.grid(row=0, column=3)

        body = tk.Frame(page, bg=BG)
        body.grid(row=1, column=0, sticky="nsew")
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)

        queue_panel = Panel(body)
        queue_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 14))
        queue_panel.grid_columnconfigure(0, weight=1)
        queue_panel.grid_rowconfigure(1, weight=1)
        queue_head = tk.Frame(queue_panel, bg=SURFACE)
        queue_head.grid(row=0, column=0, sticky="ew", padx=18, pady=(15, 11))
        queue_head.grid_columnconfigure(0, weight=1)
        SectionTitle(
            queue_head,
            "待处理任务",
            icon_factory=self.icons,
            icon="file",
        ).grid(row=0, column=0, sticky="w")
        tk.Label(
            queue_head,
            textvariable=self.task_count_var,
            bg=SURFACE_ALT,
            fg=MUTED,
            font=(FONT, 9, "bold"),
            padx=9,
            pady=4,
        ).grid(row=0, column=1, sticky="e")

        table_frame = tk.Frame(queue_panel, bg=SURFACE)
        table_frame.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))
        table_frame.grid_columnconfigure(0, weight=1)
        table_frame.grid_rowconfigure(0, weight=1)
        self.task_tree = ttk.Treeview(
            table_frame,
            columns=("task", "kind", "status", "modified"),
            show="headings",
            selectmode="browse",
        )
        headings = {
            "task": ("任务", 210),
            "kind": ("格式", 52),
            "status": ("状态", 66),
            "modified": ("修改时间", 88),
        }
        for column, (label, width) in headings.items():
            self.task_tree.heading(column, text=label)
            self.task_tree.column(
                column,
                width=width,
                minwidth=60,
                stretch=column == "task",
                anchor=tk.W if column in {"task", "modified"} else tk.CENTER,
            )
        self.task_tree.tag_configure("done", foreground=SUBTLE)
        self.task_tree.tag_configure("failed", foreground=DANGER)
        self.task_tree.tag_configure("pending", foreground=TEXT)
        scrollbar = ttk.Scrollbar(
            table_frame,
            orient=tk.VERTICAL,
            command=self.task_tree.yview,
        )
        self.task_tree.configure(yscrollcommand=scrollbar.set)
        self.task_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.task_tree.bind("<<TreeviewSelect>>", self._on_task_select)
        self.task_tree.bind("<Double-1>", lambda _event: self._start_task())

        run_panel = Panel(body, width=290)
        self.run_panel = run_panel
        run_panel.grid(row=0, column=1, sticky="nsew")
        run_panel.grid_propagate(False)
        run_panel.grid_columnconfigure(0, weight=1)
        run_panel.grid_rowconfigure(8, weight=1)
        run_head = tk.Frame(run_panel, bg=SURFACE)
        run_head.grid(row=0, column=0, sticky="ew", padx=17, pady=(15, 10))
        run_head.grid_columnconfigure(0, weight=1)
        SectionTitle(
            run_head,
            "执行",
            icon_factory=self.icons,
            icon="play",
        ).grid(row=0, column=0, sticky="w")
        self.selected_status = StatusPill(run_head, "未选择")
        self.selected_status.grid(row=0, column=1, sticky="e")

        tk.Label(
            run_panel,
            textvariable=self.selected_name_var,
            bg=SURFACE,
            fg=TEXT,
            font=(FONT, 12, "bold"),
            anchor=tk.W,
            wraplength=310,
            justify=tk.LEFT,
        ).grid(row=1, column=0, sticky="ew", padx=17)
        tk.Label(
            run_panel,
            textvariable=self.selected_meta_var,
            bg=SURFACE,
            fg=MUTED,
            font=(FONT, 8),
            anchor=tk.W,
        ).grid(row=2, column=0, sticky="ew", padx=17, pady=(3, 10))

        self.preview_text = tk.Text(
            run_panel,
            height=7,
            wrap=tk.WORD,
            bg=SURFACE_ALT,
            fg="#405060",
            font=(FONT, 9),
            relief=tk.FLAT,
            bd=0,
            padx=10,
            pady=9,
            highlightthickness=1,
            highlightbackground="#E8EDF1",
            highlightcolor="#E8EDF1",
            cursor="arrow",
        )
        self.preview_text.grid(
            row=3, column=0, sticky="ew", padx=17, pady=(0, 11)
        )
        self.preview_text.insert("1.0", "从左侧选择一个任务。")
        self.preview_text.configure(state=tk.DISABLED)

        controls = tk.Frame(run_panel, bg=SURFACE)
        controls.grid(row=4, column=0, sticky="ew", padx=17)
        controls.grid_columnconfigure(0, weight=1)
        ttk.Checkbutton(
            controls,
            text="预演模式 · 不操作电脑",
            variable=self.dry_run_var,
        ).grid(row=0, column=0, sticky="w")

        self.start_button = IconButton(
            run_panel,
            self.icons,
            "play",
            "开始执行",
            self._start_task,
            tone="accent",
        )
        self.start_button.grid(
            row=5, column=0, sticky="ew", padx=17, pady=(10, 8)
        )
        self.pause_button = IconButton(
            run_panel,
            self.icons,
            "pause",
            "暂停",
            self._toggle_pause_task,
            tone="ghost",
            font_size=9,
        )
        self.pause_button.configure(state=tk.DISABLED)
        self.pause_button.grid(row=6, column=0, sticky="ew", padx=17, pady=(0, 5))
        self.stop_button = IconButton(
            run_panel,
            self.icons,
            "stop",
            "停止",
            self._stop_task,
            tone="ghost",
            font_size=9,
        )
        self.stop_button.configure(state=tk.DISABLED)
        self.stop_button.grid(row=7, column=0, sticky="ew", padx=17)

        self.run_divider = Divider(run_panel)
        self.run_divider.grid(
            row=8,
            column=0,
            sticky="ew",
            padx=17,
            pady=12,
        )
        log_head = tk.Frame(run_panel, bg=SURFACE)
        self.run_log_head = log_head
        log_head.grid(row=9, column=0, sticky="ew", padx=17)
        tk.Label(
            log_head,
            text="活动",
            bg=SURFACE,
            fg=TEXT,
            font=(FONT, 10, "bold"),
        ).pack(side=tk.LEFT)
        tk.Label(
            log_head,
            text="实时",
            bg=ACCENT_SOFT,
            fg=ACCENT,
            font=(FONT, 8, "bold"),
            padx=7,
            pady=2,
        ).pack(side=tk.RIGHT)
        self.activity_text = tk.Text(
            run_panel,
            height=10,
            wrap=tk.WORD,
            bg=SURFACE,
            fg=MUTED,
            font=(FONT, 8),
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            padx=15,
            pady=8,
            cursor="arrow",
        )
        self.activity_text.grid(
            row=10, column=0, sticky="nsew", padx=2, pady=(4, 8)
        )
        run_panel.grid_rowconfigure(10, weight=1)

    def _build_settings_page(self) -> None:
        page = self.settings_page
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(0, weight=1)
        scroller = ScrollableFrame(page, BG)
        scroller.grid(row=0, column=0, sticky="nsew")
        inner = scroller.inner
        inner.grid_columnconfigure(0, weight=1)
        inner.grid_rowconfigure(5, weight=1)

        action_bar = tk.Frame(inner, bg=BG)
        action_bar.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        action_bar.grid_columnconfigure(0, weight=1)
        tk.Label(
            action_bar,
            text="所有设置都保存在当前 Windows 用户下。",
            bg=BG,
            fg=MUTED,
            font=(FONT, 9),
        ).grid(row=0, column=0, sticky="w")
        self.test_button = IconButton(
            action_bar,
            self.icons,
            "circle",
            "测试连接",
            self._test_connection,
            tone="ghost",
            font_size=9,
        )
        self.test_button.grid(row=0, column=1, padx=(8, 6))
        self.save_button = IconButton(
            action_bar,
            self.icons,
            "save",
            "保存设置",
            self._save_settings,
            tone="accent",
            font_size=9,
        )
        self.save_button.grid(row=0, column=2)

        self._settings_section(
            inner,
            row=1,
            title="任务来源",
            subtitle="顶层文档作为任务，子目录、源码和其他文件自动作为附件",
            body_builder=self._build_source_section,
        )
        self._settings_section(
            inner,
            row=2,
            title="启动快捷键",
            subtitle="应用最小化或在其他窗口中时也能触发",
            body_builder=self._build_hotkey_section,
        )
        self._settings_section(
            inner,
            row=3,
            title="模型接入",
            subtitle="使用兼容 Chat Completions 的视觉模型接口",
            body_builder=self._build_model_section,
        )
        self._settings_section(
            inner,
            row=4,
            title="执行行为",
            subtitle="控制步数、鼠标节奏和截图精度",
            body_builder=self._build_execution_section,
        )

    def _settings_section(
        self,
        parent: tk.Misc,
        row: int,
        title: str,
        subtitle: str,
        body_builder: Any,
    ) -> None:
        panel = Panel(parent)
        panel.grid(row=row, column=0, sticky="ew", pady=(0, 12))
        panel.grid_columnconfigure(0, weight=1)
        header = tk.Frame(panel, bg=SURFACE)
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 9))
        SectionTitle(
            header,
            title,
            subtitle,
            icon_factory=self.icons,
            icon="settings",
        ).pack(fill=tk.X)
        Divider(panel).grid(row=1, column=0, sticky="ew", padx=18)
        body = tk.Frame(panel, bg=SURFACE)
        body.grid(row=2, column=0, sticky="ew", padx=18, pady=15)
        body.grid_columnconfigure(1, weight=1)
        body_builder(body)

    def _field_label(self, parent: tk.Misc, row: int, text: str) -> None:
        tk.Label(
            parent,
            text=text,
            bg=SURFACE,
            fg=MUTED,
            font=(FONT, 9),
            anchor=tk.W,
        ).grid(row=row, column=0, sticky="w", padx=(0, 18), pady=6)

    def _build_source_section(self, body: tk.Frame) -> None:
        self._field_label(body, 0, "文件夹")
        ttk.Entry(body, textvariable=self.folder_var).grid(
            row=0, column=1, sticky="ew", pady=5
        )
        source_buttons = tk.Frame(body, bg=SURFACE)
        source_buttons.grid(row=0, column=2, sticky="e", padx=(8, 0))
        IconButton(
            source_buttons,
            self.icons,
            "external",
            "",
            self._open_task_folder,
            tone="ghost",
            tooltip="打开任务文件夹",
        ).pack(side=tk.LEFT)

    def _build_hotkey_section(self, body: tk.Frame) -> None:
        self._field_label(body, 0, "启动")
        self.capture_button = IconButton(
            body,
            self.icons,
            "keyboard",
            self._display_hotkey(self.config.hotkey),
            lambda: self._begin_hotkey_capture("start"),
            tone="default",
            font_size=9,
        )
        self.capture_button.grid(row=0, column=1, sticky="w", pady=5)
        tk.Label(
            body,
            text="点击后按下新的组合键",
            bg=SURFACE,
            fg=SUBTLE,
            font=(FONT, 8),
        ).grid(row=0, column=2, sticky="e")
        self._field_label(body, 1, "重新开始")
        self.restart_capture_button = IconButton(
            body,
            self.icons,
            "refresh",
            self._display_hotkey(self.config.restart_hotkey),
            lambda: self._begin_hotkey_capture("restart"),
            tone="default",
            font_size=9,
        )
        self.restart_capture_button.grid(
            row=1,
            column=1,
            sticky="w",
            pady=5,
        )
        tk.Label(
            body,
            text="丢弃当前进度并重新读取任务",
            bg=SURFACE,
            fg=SUBTLE,
            font=(FONT, 8),
        ).grid(row=1, column=2, sticky="e")
        self._field_label(body, 2, "暂停 / 继续")
        self.pause_capture_button = IconButton(
            body,
            self.icons,
            "keyboard",
            self._display_hotkey(self.config.pause_hotkey),
            lambda: self._begin_hotkey_capture("pause"),
            tone="default",
            font_size=9,
        )
        self.pause_capture_button.grid(
            row=2,
            column=1,
            sticky="w",
            pady=5,
        )
        tk.Label(
            body,
            text="执行中用于暂停和继续",
            bg=SURFACE,
            fg=SUBTLE,
            font=(FONT, 8),
        ).grid(row=2, column=2, sticky="e")
        self._field_label(body, 3, "紧急停止")
        tk.Label(
            body,
            text="F8",
            bg=SURFACE_ALT,
            fg=TEXT,
            font=(MONO, 9),
            padx=10,
            pady=8,
        ).grid(row=3, column=1, sticky="w", pady=5)

    def _build_model_section(self, body: tk.Frame) -> None:
        self._field_label(body, 0, "接口地址")
        ttk.Entry(body, textvariable=self.base_url_var).grid(
            row=0, column=1, columnspan=2, sticky="ew", pady=5
        )
        self._field_label(body, 1, "模型名称")
        ttk.Entry(body, textvariable=self.model_var).grid(
            row=1, column=1, columnspan=2, sticky="ew", pady=5
        )
        self._field_label(body, 2, "API Key")
        key_row = tk.Frame(body, bg=SURFACE)
        key_row.grid(
            row=2, column=1, columnspan=2, sticky="ew", pady=5
        )
        key_row.grid_columnconfigure(0, weight=1)
        self.key_entry = ttk.Entry(
            key_row,
            textvariable=self.api_key_var,
            show="●",
        )
        self.key_entry.grid(row=0, column=0, sticky="ew")
        self.key_eye = IconButton(
            key_row,
            self.icons,
            "eye",
            "",
            self._toggle_key_visibility,
            tone="ghost",
            tooltip="显示或隐藏密钥",
        )
        self.key_eye.grid(row=0, column=1, padx=(6, 0))
        IconButton(
            key_row,
            self.icons,
            "x",
            "",
            self._clear_key,
            tone="ghost",
            tooltip="清除已保存的密钥",
        ).grid(row=0, column=2, padx=(4, 0))
        self.key_status_label = tk.Label(
            body,
            textvariable=self.key_status_var,
            bg=SURFACE,
            fg=SUCCESS if self.store.has_saved_key else WARNING,
            font=(FONT, 8),
            anchor=tk.W,
        )
        self.key_status_label.grid(
            row=3, column=1, columnspan=2, sticky="w", pady=(1, 0)
        )

    def _build_execution_section(self, body: tk.Frame) -> None:
        self._field_label(body, 0, "键鼠节奏")
        ttk.Combobox(
            body,
            textvariable=self.speed_var,
            values=SPEED_OPTIONS,
            state="readonly",
            width=12,
        ).grid(row=0, column=1, sticky="w", pady=5)
        self._field_label(body, 1, "截图宽度")
        ttk.Combobox(
            body,
            textvariable=self.screenshot_width_var,
            values=[str(value) for value in SCREENSHOT_WIDTH_OPTIONS],
            state="readonly",
            width=12,
        ).grid(row=1, column=1, sticky="w", pady=5)
        ttk.Checkbutton(
            body,
            text="把文档中的扫描页或截图一并交给模型",
            variable=self.include_images_var,
        ).grid(
            row=2, column=1, columnspan=2, sticky="w", pady=(7, 2)
        )
        ttk.Checkbutton(
            body,
            text="思考时加入轻微鼠标漂移和随机停顿",
            variable=self.human_idle_var,
        ).grid(row=3, column=1, columnspan=2, sticky="w", pady=2)
        ttk.Checkbutton(
            body,
            text="默认使用预演模式",
            variable=self.dry_run_var,
        ).grid(row=4, column=1, columnspan=2, sticky="w", pady=2)

    def _refresh_tasks(self, preserve_selection: bool = True) -> None:
        folder = Path(self.folder_var.get()).expanduser()
        if not folder.exists():
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self._set_status(f"无法创建任务文件夹：{exc}", "error")
                return
        old_path = self.selected_task.path if self.selected_task else None
        self.tasks = scan_tasks(folder, self.state_store)
        self._folder_signature = task_folder_signature(folder)
        self.folder_display_var.set(str(folder))
        self.task_count_var.set(f"{len(self.tasks)} 项任务")
        self._task_by_iid.clear()
        for item in self.task_tree.get_children():
            self.task_tree.delete(item)
        for index, task in enumerate(self.tasks):
            iid = f"task-{index}"
            self._task_by_iid[iid] = task
            self.task_tree.insert(
                "",
                tk.END,
                iid=iid,
                values=(
                    task.path.stem,
                    task.suffix,
                    STATUS_LABELS.get(task.status, task.status),
                    task.modified_at,
                ),
                tags=(task.status,),
            )
        selection = None
        if preserve_selection and old_path:
            for iid, task in self._task_by_iid.items():
                if task.path == old_path:
                    selection = iid
                    break
        if selection is None:
            pending = [
                (iid, task)
                for iid, task in self._task_by_iid.items()
                if task.status == "pending"
            ]
            if pending:
                selection = pending[0][0]
            elif self._task_by_iid:
                selection = next(iter(self._task_by_iid))
        if selection:
            self.task_tree.selection_set(selection)
            self.task_tree.focus(selection)
            self.task_tree.see(selection)
            self._activate_task(self._task_by_iid[selection])
        else:
            self.selected_task = None
            self.selected_name_var.set("尚未选择任务")
            self.selected_meta_var.set(f"将任务文件放入 {folder.name}")
            self.selected_status.set("未选择", "neutral")
            self._set_preview("将 TXT、Markdown、Word 或 PDF 任务文件放入此文件夹。")
            self._style_start_button(False)
        self._set_status(f"已扫描任务文件夹，共 {len(self.tasks)} 项。", "neutral")

    def _watch_task_folder(self) -> None:
        if self._quitting:
            return
        try:
            if not self._running and not self._connection_busy:
                folder = Path(self.folder_var.get()).expanduser()
                signature = task_folder_signature(folder)
                if signature != self._folder_signature:
                    self._refresh_tasks(preserve_selection=True)
        except Exception as exc:
            self._append_log(f"任务文件夹监视失败：{exc}")
        finally:
            if not self._quitting:
                self.root.after(1200, self._watch_task_folder)

    def _on_task_select(self, _event: tk.Event | None = None) -> None:
        selection = self.task_tree.selection()
        if not selection:
            return
        task = self._task_by_iid.get(selection[0])
        if task:
            self._activate_task(task)

    def _activate_task(self, task: TaskFile) -> None:
        self.selected_task = task
        self.selected_name_var.set(task.path.stem)
        self.selected_meta_var.set(
            f"{task.suffix}  ·  {self._format_size(task.size)}  ·  {task.modified_at}"
        )
        tone = {
            "pending": "neutral",
            "done": "ready",
            "failed": "error",
        }.get(task.status, "neutral")
        self.selected_status.set(STATUS_LABELS.get(task.status, task.status), tone)
        if not self._running:
            self._style_start_button(True)
        self.preview_text.configure(state=tk.NORMAL)
        self.preview_text.delete("1.0", tk.END)
        self.preview_text.insert("1.0", "正在读取任务…")
        self.preview_text.configure(state=tk.DISABLED)
        self._preview_generation += 1
        generation = self._preview_generation
        threading.Thread(
            target=self._load_preview_worker,
            args=(generation, task.path),
            daemon=True,
        ).start()

    def _load_preview_worker(self, generation: int, path: Path) -> None:
        try:
            content = read_task(path, include_images=False)
            preview = content.preview
            if len(preview) > 1400:
                preview = preview[:1400].rstrip() + "\n…"
            self.events.put(
                AgentEvent(
                    "preview",
                    {
                        "generation": generation,
                        "preview": preview,
                        "warnings": content.warnings,
                    },
                )
            )
        except Exception as exc:
            self.events.put(
                AgentEvent(
                    "preview",
                    {
                        "generation": generation,
                        "preview": f"无法读取任务：{exc}",
                        "warnings": [],
                    },
                )
            )

    def _set_preview(self, text: str) -> None:
        self.preview_text.configure(state=tk.NORMAL)
        self.preview_text.delete("1.0", tk.END)
        self.preview_text.insert("1.0", text)
        self.preview_text.configure(state=tk.DISABLED)

    def _start_task(self) -> None:
        if self._running:
            self._set_status("已有任务正在执行。", "warning")
            play_info_sound()
            return
        task = self.selected_task
        if task is None:
            pending = [item for item in self.tasks if item.status == "pending"]
            if pending:
                iid = next(
                    iid for iid, value in self._task_by_iid.items() if value == pending[0]
                )
                self.task_tree.selection_set(iid)
                self._activate_task(pending[0])
                task = pending[0]
        if task is None:
            self._sound_notice(
                "info",
                "没有可执行任务，请先把任务文件放入指定文件夹。",
            )
            return
        api_key = self._resolve_api_key()
        if not api_key:
            return
        if task.path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            self._sound_notice(
                "error",
                "旧版 .doc 暂不支持，请将文件另存为 .docx。",
            )
            return

        dry_run = bool(self.dry_run_var.get())
        self._running = True
        self._current_run_path = task.path
        self._set_running_ui(True)
        self._append_log(
            f"准备执行 {task.path.name}"
            + ("（预演模式）" if dry_run else "")
        )
        play_info_sound()
        if self._tray_available:
            self.root.withdraw()
        else:
            self.root.iconify()
        self.root.after(700, lambda: self._launch_agent(task.path, dry_run))

    def _launch_agent(self, task_path: Path, dry_run: bool) -> None:
        if not self._running:
            return
        try:
            config = self._collect_form_config(validate_hotkey=False)
        except ValueError as exc:
            self._finish_run("failed", str(exc))
            return
        api_key = self.api_key_var.get().strip() or self.store.api_key
        self._job = DesktopAgentRunner(
            task_path=task_path,
            config=config,
            api_key=api_key,
            dry_run=dry_run,
            event_queue=self.events,
        )
        self._job.start()

    def _restart_task(self) -> None:
        old_job = self._job
        if old_job:
            old_job.events = queue.Queue()
            old_job.stop()
        self._job = None
        self._running = False
        self._paused = False
        self._pause_pending = False
        self._blocked_for_user = False
        self._current_run_path = None
        self._set_running_ui(False)
        while True:
            try:
                self.events.get_nowait()
            except queue.Empty:
                break
        self._append_log("重新开始：已丢弃当前任务进度，重新扫描任务文件夹。")
        self._refresh_tasks(preserve_selection=True)
        if self.selected_task is None:
            self._sound_notice("warning", "没有可重新开始的任务。")
            return
        play_info_sound()
        self.root.after(80, self._start_task)

    def _stop_task(self) -> None:
        if self._job and self._running:
            self._job.stop()
            self._update_run_indicator(False)
            self._set_status("正在停止任务…", "warning")
            self.stop_button.configure(state=tk.DISABLED)
            play_info_sound()

    def _toggle_pause_task(self) -> None:
        if not self._job or not self._running:
            self._set_status("当前没有正在运行的任务。", "warning")
            play_info_sound()
            return
        was_blocked = self._blocked_for_user
        pause_result = self._job.toggle_pause()
        if pause_result == "pending":
            self._pause_pending = True
            self.pause_button.configure(text="暂停中")
            self.header_status.set("正在暂停", "warning")
            self.sidebar_status.configure(text="●  正在暂停", fg="#F1B45C")
            self._set_status("正在完成当前修改，随后暂停…", "warning")
            self._append_log("正在完成当前一处修改，完成后暂停。")
            play_info_sound()
            return
        self._pause_pending = False
        self._paused = bool(pause_result)
        if self._paused:
            self._update_run_indicator(False)
            self.pause_button.configure(
                text="继续",
                image=self.icons.get("play", TEXT, 17),
            )
            self.header_status.set("已暂停", "warning")
            self.sidebar_status.configure(text="●  已暂停", fg="#F1B45C")
            hotkey = self._display_hotkey(self.config.pause_hotkey)
            self._set_status(f"任务已暂停，再按 {hotkey} 从当前步骤继续。", "warning")
            self._append_log(f"任务已暂停；再按 {hotkey} 继续当前任务。")
            play_pause_sound()
        else:
            self._update_run_indicator(True)
            self._blocked_for_user = False
            if was_blocked and self._tray_available:
                self.root.withdraw()
            self.pause_button.configure(
                text="暂停",
                image=self.icons.get("pause", TEXT, 17),
            )
            self.header_status.set("执行中", "running")
            self.sidebar_status.configure(text="●  执行中", fg="#75B7FF")
            self._set_status("任务继续执行。", "running")
            self._append_log("任务继续执行，不重新开始。")
            play_resume_sound()

    def _set_running_ui(self, running: bool) -> None:
        self._running = running
        state = tk.DISABLED if running else tk.NORMAL
        self._style_start_button(not running)
        self.pause_button.configure(state=tk.NORMAL if running else tk.DISABLED)
        self.stop_button.configure(state=tk.NORMAL if running else tk.DISABLED)
        self.test_button.configure(state=state)
        self.save_button.configure(state=state)
        if running:
            self._blocked_for_user = False
            self.header_status.set("执行中", "running")
            self.sidebar_status.configure(text="●  执行中", fg="#75B7FF")
        else:
            self.header_status.set("就绪", "ready")
            self.sidebar_status.configure(text="●  待命", fg="#61C8B9")
            self._paused = False
            self._pause_pending = False
            self._blocked_for_user = False
            self.pause_button.configure(
                text="暂停",
                image=self.icons.get("pause", TEXT, 17),
            )
        self._update_run_indicator(running and not self._paused)

    def _style_start_button(self, enabled: bool) -> None:
        self.start_button.configure(
            state=tk.NORMAL if enabled else tk.DISABLED,
            bg=ACCENT if enabled else "#A7C8C4",
            activebackground="#0B625C",
            disabledforeground="#FFFFFF",
        )

    def _finish_run(self, kind: str, message: str) -> None:
        self._running = False
        task_path = self._current_run_path
        if task_path:
            try:
                stat = task_path.stat()
                if kind == "finished":
                    self.state_store.set_status(task_path, stat.st_mtime_ns, "done")
                elif kind in {"failed", "needs_user"}:
                    self.state_store.set_status(task_path, stat.st_mtime_ns, "failed")
            except OSError:
                pass
        self._job = None
        self._set_running_ui(False)
        self._current_run_path = None
        if self._tray_available:
            self.root.withdraw()
        else:
            self.root.iconify()
        self._refresh_tasks(preserve_selection=True)
        if kind == "finished":
            self._set_status(message or "任务执行完成。", "ready")
            play_success_sound()
        elif kind == "stopped":
            self._set_status(message or "任务已停止。", "warning")
            play_info_sound()
        else:
            self._set_status("错误", "error")
        if kind == "failed":
            self._append_log(message)
            self._notify_error_sound()

    def _notify_error_sound(self) -> None:
        if self._tray_available:
            self.root.withdraw()
        play_error_sound()

    def _poll_events(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                try:
                    self._handle_event(event)
                except Exception as exc:
                    self._append_log(f"界面事件处理失败：{exc}")
                    play_error_sound()
        except queue.Empty:
            pass
        finally:
            if not self._quitting:
                self.root.after(80, self._poll_events)

    def _handle_event(self, event: AgentEvent) -> None:
        payload = event.payload
        if event.kind == "hotkey_start":
            if self._running:
                self._toggle_pause_task()
            else:
                self._start_task()
        elif event.kind == "hotkey_restart":
            self._restart_task()
        elif event.kind == "hotkey_stop":
            self._stop_task()
        elif event.kind == "hotkey_pause":
            if self._running:
                self._toggle_pause_task()
            else:
                self._set_status("当前没有正在运行的任务。", "warning")
                play_info_sound()
        elif event.kind == "preview":
            if payload.get("generation") == self._preview_generation:
                self._set_preview(str(payload.get("preview", "")))
                warnings = payload.get("warnings") or []
                if warnings:
                    self._append_log("；".join(str(item) for item in warnings))
        elif event.kind == "status":
            message = str(payload.get("message", ""))
            self._set_status(message, "running")
            self._append_log(message)
        elif event.kind == "step":
            step = payload.get("step", 0)
            total = payload.get("total")
            label = f"第 {step}/{total} 步" if total else f"第 {step} 步"
            self.header_status.set(label, "running")
        elif event.kind == "log":
            self._append_log(str(payload.get("message", "")))
        elif event.kind == "finished":
            self._finish_run("finished", str(payload.get("message", "任务执行完成。")))
        elif event.kind == "failed":
            self._finish_run("failed", str(payload.get("message", "任务执行失败。")))
        elif event.kind == "needs_user":
            self._blocked_for_user = True
            self._paused = True
            self._update_run_indicator(False)
            self.pause_button.configure(
                text="继续",
                image=self.icons.get("play", TEXT, 17),
            )
            self.header_status.set("等待处理", "warning")
            self.sidebar_status.configure(text="●  等待处理", fg="#F1B45C")
            hotkey = self._display_hotkey(self.config.pause_hotkey)
            self._set_status(f"错误；处理后按 {hotkey} 继续。", "error")
            self._append_log(str(payload.get("message", "错误")))
            self._notify_error_sound()
        elif event.kind == "paused":
            self._paused = True
            self._pause_pending = False
            self._update_run_indicator(False)
            self.pause_button.configure(
                text="继续",
                image=self.icons.get("play", TEXT, 17),
            )
            self.header_status.set("已暂停", "warning")
            self.sidebar_status.configure(text="●  已暂停", fg="#F1B45C")
            hotkey = self._display_hotkey(self.config.pause_hotkey)
            self._set_status(
                f"任务已暂停，再按 {hotkey} 从当前步骤继续。",
                "warning",
            )
            self._append_log(str(payload.get("message", "任务已暂停。")))
            play_pause_sound()
        elif event.kind == "stopped":
            self._finish_run("stopped", str(payload.get("message", "任务已停止。")))
        elif event.kind == "connection_ok":
            self._connection_busy = False
            self.test_button.configure(state=tk.NORMAL)
            self._set_status("模型连接正常。", "ready")
            play_success_sound()
        elif event.kind == "connection_error":
            self._connection_busy = False
            self.test_button.configure(state=tk.NORMAL)
            self._set_status("模型连接失败。", "error")
            self._append_log(str(payload.get("message", "未知错误")))
            self._notify_error_sound()
        elif event.kind == "tray_open":
            self._restore_window()
        elif event.kind == "tray_logs":
            self._open_logs()
        elif event.kind == "tray_pause":
            self._toggle_pause_task()
        elif event.kind == "tray_exit":
            self._request_quit()

    def _append_log(self, message: str) -> None:
        if not message:
            return
        timestamp = time.strftime("%H:%M:%S")
        self.activity_text.configure(state=tk.NORMAL)
        if int(self.activity_text.index("end-1c").split(".")[0]) > 800:
            self.activity_text.delete("1.0", "100.0")
        self.activity_text.insert(tk.END, f"{timestamp}  {message}\n")
        self.activity_text.see(tk.END)
        self.activity_text.configure(state=tk.DISABLED)

    def _set_status(self, message: str, tone: str = "neutral") -> None:
        self.status_var.set(message)
        if tone == "running":
            self.header_status.set("执行中", "running")
        elif tone == "error":
            self.header_status.set("需处理", "error")
        elif tone == "warning":
            self.header_status.set("需注意", "warning")
        elif not self._running:
            self.header_status.set("就绪", "ready")

    def _sound_notice(
        self,
        level: str,
        message: str,
        *,
        tone: str | None = None,
        append_log: bool = True,
    ) -> None:
        if level == "success":
            play_success_sound()
            status_tone = tone or "ready"
        elif level == "error":
            play_error_sound()
            status_tone = tone or "error"
        elif level == "warning":
            play_info_sound()
            status_tone = tone or "warning"
        else:
            play_info_sound()
            status_tone = tone or "neutral"
        if message:
            self._set_status(message, status_tone)
            if append_log:
                self._append_log(message)

    def _register_hotkeys(self, first: bool = False) -> None:
        def on_start() -> None:
            self.events.put(AgentEvent("hotkey_start", {}))

        def on_stop() -> None:
            self.events.put(AgentEvent("hotkey_stop", {}))

        def on_error(message: str) -> None:
            play_error_sound()
            self.events.put(AgentEvent("log", {"message": message}))

        def on_pause() -> None:
            self.events.put(AgentEvent("hotkey_pause", {}))

        def on_restart() -> None:
            self.events.put(AgentEvent("hotkey_restart", {}))

        manager = GlobalHotkeyManager(
            on_start,
            on_stop,
            on_error,
            on_pause,
            on_restart,
        )
        try:
            manager.start(
                self.config.hotkey,
                self.config.stop_hotkey,
                self.config.pause_hotkey,
                self.config.restart_hotkey,
            )
            self.hotkey_manager = manager
            self.hotkey_badge_var.set(self._display_hotkey(self.config.hotkey))
            if not first:
                self._set_status("快捷键已更新。", "ready")
        except Exception as exc:
            if first:
                self._set_status(f"快捷键注册失败：{exc}", "warning")
                self.hotkey_badge_var.set("快捷键不可用")
                play_error_sound()
            else:
                raise

    def _begin_hotkey_capture(self, target: str = "start") -> None:
        self._capturing_hotkey = True
        self._capture_target = target
        buttons = {
            "start": self.capture_button,
            "pause": self.pause_capture_button,
            "restart": self.restart_capture_button,
        }
        button = buttons.get(target, self.capture_button)
        button.configure(text="请按下组合键…")
        button.configure(
            image=self.icons.get("keyboard", ACCENT, 17)
        )
        if self._binding_id:
            self.root.unbind("<KeyPress>", self._binding_id)
        self._binding_id = self.root.bind("<KeyPress>", self._capture_hotkey)
        self.root.focus_set()

    def _cancel_hotkey_capture(self) -> None:
        self._capturing_hotkey = False
        if self._binding_id:
            self.root.unbind("<KeyPress>", self._binding_id)
            self._binding_id = None
        self.capture_button.configure(
            text=self._display_hotkey(self.config.hotkey),
            image=self.icons.get("keyboard", TEXT, 17),
        )
        self.pause_capture_button.configure(
            text=self._display_hotkey(self.config.pause_hotkey),
            image=self.icons.get("keyboard", TEXT, 17),
        )
        self.restart_capture_button.configure(
            text=self._display_hotkey(self.config.restart_hotkey),
            image=self.icons.get("refresh", TEXT, 17),
        )

    def _capture_hotkey(self, event: tk.Event) -> str | None:
        if not self._capturing_hotkey:
            return None
        if event.keysym == "Escape":
            self._cancel_hotkey_capture()
            return "break"
        if event.keysym in KEY_CAPTURE_IGNORE:
            return "break"
        state = int(event.state)
        modifiers: list[str] = []
        if state & 0x0004:
            modifiers.append("Ctrl")
        if state & 0x20000 or state & 0x0008:
            modifiers.append("Alt")
        if state & 0x0001:
            modifiers.append("Shift")
        if state & 0x0040:
            modifiers.append("Win")

        key = self._normalize_tk_key(event.keysym)
        if not key:
            return "break"
        display = " + ".join([*modifiers, key.upper()])
        try:
            parse_hotkey(display)
        except ValueError as exc:
            buttons = {
                "start": self.capture_button,
                "pause": self.pause_capture_button,
                "restart": self.restart_capture_button,
            }
            button = buttons.get(self._capture_target, self.capture_button)
            button.configure(text=str(exc))
            return "break"
        target_is_restart = self._capture_target == "restart"
        target_is_pause = self._capture_target == "pause"
        if target_is_restart:
            self.restart_hotkey_var.set(display)
            button = self.restart_capture_button
            icon_name = "refresh"
        elif target_is_pause:
            self.pause_hotkey_var.set(display)
            button = self.pause_capture_button
            icon_name = "keyboard"
        else:
            self.hotkey_var.set(display)
            button = self.capture_button
            icon_name = "keyboard"
        button.configure(
            text=display,
            image=self.icons.get(icon_name, ACCENT, 17),
        )
        if self._binding_id:
            self.root.unbind("<KeyPress>", self._binding_id)
            self._binding_id = None
        self._capturing_hotkey = False
        return "break"

    def _normalize_tk_key(self, keysym: str) -> str:
        aliases = {
            "space": "Space",
            "Return": "Enter",
            "KP_Enter": "Enter",
            "Escape": "Esc",
            "Prior": "PageUp",
            "Next": "PageDown",
            "BackSpace": "Backspace",
            "Delete": "Delete",
            "Insert": "Insert",
            "Home": "Home",
            "End": "End",
            "Left": "Left",
            "Right": "Right",
            "Up": "Up",
            "Down": "Down",
            "Tab": "Tab",
        }
        if keysym in aliases:
            return aliases[keysym]
        if len(keysym) == 1 and keysym.isascii() and keysym.isalnum():
            return keysym
        if keysym.startswith("F") and keysym[1:].isdigit():
            return keysym
        return ""

    def _open_task_folder(self) -> None:
        folder = Path(self.folder_var.get()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(folder)
        except OSError as exc:
            self._sound_notice("error", f"无法打开任务文件夹：{exc}")

    def _open_logs(self) -> None:
        try:
            os.startfile(log_dir())
        except OSError as exc:
            self._sound_notice("error", f"无法打开日志文件夹：{exc}")

    def _toggle_key_visibility(self) -> None:
        self._key_visible = not self._key_visible
        self.key_entry.configure(show="" if self._key_visible else "●")
        self.key_eye.configure(
            image=self.icons.get(
                "eye_off" if self._key_visible else "eye",
                TEXT,
                17,
            )
        )

    def _clear_key(self) -> None:
        self.store.clear_key()
        self.api_key_var.set("")
        self.key_status_var.set("尚未保存密钥")
        self.key_status_label.configure(fg=WARNING)
        self._sound_notice("info", "已清除 API Key。", tone="warning")

    def _resolve_api_key(self) -> str:
        key = self.api_key_var.get().strip() or self.store.api_key.strip()
        model = self.model_var.get().strip()
        if not key:
            self._sound_notice(
                "warning",
                "请先在设置中填写模型 API Key。",
            )
            self._show_page("settings")
            return ""
        if model and key.casefold() == model.casefold():
            self._sound_notice(
                "error",
                "API Key 填写的是模型名称，请填写服务商密钥。",
            )
            self._show_page("settings")
            self.key_entry.focus_set()
            return ""
        return key

    def _collect_form_config(self, validate_hotkey: bool = True) -> AppConfig:
        folder_text = self.folder_var.get().strip()
        if not folder_text:
            raise ValueError("任务文件夹不能为空。")
        folder = Path(os.path.expandvars(folder_text)).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"无法使用任务文件夹：{exc}") from exc
        if not folder.is_dir():
            raise ValueError("任务路径不是文件夹。")
        base_url = self.base_url_var.get().strip()
        if not base_url.startswith(("https://", "http://")):
            raise ValueError("模型接口地址必须以 http:// 或 https:// 开头。")
        model = self.model_var.get().strip()
        if not model:
            raise ValueError("模型名称不能为空。")
        hotkey = self.hotkey_var.get().strip()
        pause_hotkey = self.pause_hotkey_var.get().strip()
        restart_hotkey = self.restart_hotkey_var.get().strip()
        if validate_hotkey:
            try:
                parse_hotkey(hotkey)
                parse_hotkey(pause_hotkey)
                parse_hotkey(restart_hotkey)
                parse_hotkey(self.config.stop_hotkey)
            except ValueError as exc:
                raise ValueError(f"快捷键无效：{exc}") from exc
            normalized = [
                hotkey.casefold().replace(" ", ""),
                pause_hotkey.casefold().replace(" ", ""),
                restart_hotkey.casefold().replace(" ", ""),
                self.config.stop_hotkey.casefold().replace(" ", ""),
            ]
            if len(set(normalized)) != len(normalized):
                raise ValueError("启动、重新开始、暂停和停止快捷键不能重复。")
        return replace(
            self.config,
            task_folder=str(folder),
            hotkey=hotkey,
            pause_hotkey=pause_hotkey,
            restart_hotkey=restart_hotkey,
            api_base_url=base_url.rstrip("/"),
            model=model,
            input_speed=self.speed_var.get(),
            screenshot_width=int(self.screenshot_width_var.get()),
            dry_run=bool(self.dry_run_var.get()),
            include_document_images=bool(self.include_images_var.get()),
            human_idle_motion=bool(self.human_idle_var.get()),
        )

    def _save_settings(self) -> None:
        try:
            config = self._collect_form_config()
        except ValueError as exc:
            self._sound_notice("error", f"设置无效：{exc}")
            return
        new_key = self.api_key_var.get().strip()
        try:
            self.store.save(config, api_key=new_key if new_key else None)
        except Exception as exc:
            self._sound_notice("error", f"设置保存失败：{exc}")
            return
        old_hotkeys = (
            self.config.hotkey,
            self.config.pause_hotkey,
            self.config.restart_hotkey,
        )
        self.config = config
        self.api_key_var.set("")
        self.key_status_var.set(
            "密钥已安全保存" if self.store.has_saved_key else "尚未保存密钥"
        )
        self.key_status_label.configure(
            fg=SUCCESS if self.store.has_saved_key else WARNING
        )
        self.folder_display_var.set(config.task_folder)
        self.hotkey_badge_var.set(self._display_hotkey(config.hotkey))
        self.capture_button.configure(
            text=self._display_hotkey(config.hotkey),
            image=self.icons.get("keyboard", TEXT, 17),
        )
        self.pause_capture_button.configure(
            text=self._display_hotkey(config.pause_hotkey),
            image=self.icons.get("keyboard", TEXT, 17),
        )
        self.restart_capture_button.configure(
            text=self._display_hotkey(config.restart_hotkey),
            image=self.icons.get("refresh", TEXT, 17),
        )
        if (
            config.hotkey,
            config.pause_hotkey,
            config.restart_hotkey,
        ) != old_hotkeys:
            hotkey_failed = False
            try:
                self.hotkey_manager.stop()
            except Exception:
                pass
            try:
                self._register_hotkeys()
            except Exception as exc:
                hotkey_failed = True
                self._sound_notice(
                    "error",
                    f"设置已保存，但快捷键注册失败：{exc}",
                )
        else:
            hotkey_failed = False
        self._refresh_tasks(preserve_selection=False)
        if not hotkey_failed:
            self._sound_notice("success", "设置已保存。")

    def _test_connection(self) -> None:
        if self._connection_busy:
            return
        try:
            config = self._collect_form_config(validate_hotkey=False)
        except ValueError as exc:
            self._sound_notice("error", f"设置无效：{exc}")
            return
        key = self._resolve_api_key()
        if not key:
            return
        self._connection_busy = True
        self.test_button.configure(state=tk.DISABLED)
        self._set_status("正在测试模型连接…", "running")

        def worker() -> None:
            try:
                ModelClient(config, key).test_connection()
                self.events.put(AgentEvent("connection_ok", {}))
            except Exception as exc:
                self.events.put(
                    AgentEvent("connection_error", {"message": str(exc)})
                )

        threading.Thread(target=worker, daemon=True).start()

    def _display_hotkey(self, hotkey: str) -> str:
        names = {
            "ctrl": "Ctrl",
            "control": "Ctrl",
            "alt": "Alt",
            "shift": "Shift",
            "win": "Win",
            "windows": "Win",
        }
        result: list[str] = []
        for token in hotkey.split("+"):
            token = token.strip()
            if token:
                result.append(names.get(token.lower(), token.upper()))
        return " + ".join(result)

    def _format_size(self, size: int) -> str:
        if size < 1024:
            return f"{size} B"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size / (1024 * 1024):.1f} MB"

    def _start_tray(self) -> None:
        try:
            menu = pystray.Menu(
                pystray.MenuItem(
                    "打开 TaskPilot",
                    lambda _icon, _item: self.events.put(
                        AgentEvent("tray_open", {})
                    ),
                    default=True,
                ),
                pystray.MenuItem(
                    "暂停 / 继续",
                    lambda _icon, _item: self.events.put(
                        AgentEvent("tray_pause", {})
                    ),
                ),
                pystray.MenuItem(
                    "运行日志",
                    lambda _icon, _item: self.events.put(
                        AgentEvent("tray_logs", {})
                    ),
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(
                    "退出",
                    lambda _icon, _item: self.events.put(
                        AgentEvent("tray_exit", {})
                    ),
                ),
            )
            self._tray_icon = pystray.Icon(
                "TaskPilot",
                icon_image("spark", "#0F766E", 64),
                "TaskPilot - 正在运行",
                menu,
            )
            self._tray_thread = threading.Thread(
                target=self._tray_icon.run,
                name="TaskPilotTray",
                daemon=True,
            )
            self._tray_thread.start()
            self._tray_available = True
        except Exception as exc:
            self._tray_available = False
            self._set_status(f"托盘图标启动失败：{exc}", "warning")
            play_error_sound()

    def _hide_to_tray(self) -> None:
        if self._tray_available:
            self.root.withdraw()
        else:
            self.root.iconify()
        self._set_status("TaskPilot 正在后台运行。", "ready")

    def _restore_window(self) -> None:
        if self._run_indicator is not None:
            self._run_indicator.bring_to_front()
        if self.root.state() == "iconic":
            self.root.state("normal")
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _request_quit(self) -> None:
        self._quit_app()

    def _quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        if self._job and self._running:
            self._job.stop()
        try:
            self.hotkey_manager.stop()
        except Exception:
            pass
        if self._tray_icon:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        if self._run_indicator is not None:
            self._run_indicator.destroy()
            self._run_indicator = None
        self.root.destroy()

    def _on_close(self) -> None:
        self._hide_to_tray()
