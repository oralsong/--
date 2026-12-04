from __future__ import annotations

import ctypes
import queue
import re
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path


SCI_GETCURRENTPOS = 2008
SCI_GETCOLUMN = 2129
SCI_GETLENGTH = 2006
SCI_GETTEXT_OLD = 2001
SCI_POINTXFROMPOSITION = 2164
SCI_POINTYFROMPOSITION = 2165
SCI_LINEFROMPOSITION = 2166
SCI_POSITIONFROMLINE = 2136
SCI_GETTEXTLENGTH = 2181
SCI_GETTEXT = 2182


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", RECT),
    ]


@dataclass(frozen=True)
class CaretInfo:
    source: str
    screen_x: int
    screen_y: int
    line: int | None = None
    column: int | None = None
    window_title: str = ""

    def as_prompt(self) -> str:
        position = f"screen=({self.screen_x}, {self.screen_y})"
        if self.line is not None and self.column is not None:
            position += f", line={self.line}, column={self.column}"
        return (
            f"Detected insertion caret via {self.source}: {position}. "
            "Use repeat Up/Down for line adjustment and repeat Left/Right "
            "for horizontal caret adjustment from this exact position. "
            "Never use Home or Delete for source editing; use Backspace only."
        )


@dataclass(frozen=True)
class EditorDocumentInfo:
    application: str
    title: str
    path: Path | None
    filename: str


@dataclass(frozen=True)
class VSCodeExplorerItem:
    path: Path
    screen_point: tuple[int, int]
    is_folder: bool
    expanded: bool


@dataclass(frozen=True)
class VSCodeExplorerState:
    window_handle: int
    activator_point: tuple[int, int] | None
    tree_center: tuple[int, int] | None
    items: tuple[VSCodeExplorerItem, ...]


_DOCUMENT_CACHE: dict[
    tuple[int, str],
    tuple[float, EditorDocumentInfo],
] = {}
_UNAVAILABLE_TEXT_CACHE: dict[tuple[int, str, int], float] = {}
_DOCUMENT_CACHE_SECONDS = 8.0
_UNAVAILABLE_TEXT_CACHE_SECONDS = 4.0
VSCODE_CHAR_WIDTH = 8.4
VSCODE_LINE_HEIGHT = 19
_VSCODE_STATUS_PATTERNS = (
    re.compile(r"行\s*(\d+)\s*[,，]\s*列\s*(\d+)", re.IGNORECASE),
    re.compile(
        r"(?:Ln|Line)\s*(\d+)\s*[,，]\s*(?:Col|Column)\s*(\d+)",
        re.IGNORECASE,
    ),
)


def _editor_filename(title: str) -> str:
    first = title.split(" - ", 1)[0].strip()
    return first.lstrip("*● ").strip()


def _window_text(hwnd: int) -> str:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    length = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buffer, length + 1)
    return buffer.value


def _class_name(hwnd: int) -> str:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(wintypes.HWND(hwnd), buffer, 256)
    return buffer.value


def _explorer_root(hwnd: int):
    title = _window_text(hwnd).casefold()
    if not (
        "文件资源管理器" in title
        or "file explorer" in title
        or _class_name(hwnd) in {"CabinetWClass", "ExploreWClass"}
    ):
        return None
    try:
        import uiautomation as auto

        return auto.ControlFromHandle(hwnd)
    except Exception:
        return None


def foreground_explorer_item(filename: str) -> tuple[int, int] | None:
    hwnd = _foreground_hwnd()
    if not hwnd:
        return None
    root = _explorer_root(hwnd)
    if root is None:
        return None
    wanted = filename.casefold()
    try:
        import uiautomation as auto

        for control, _depth in auto.WalkControl(root, maxDepth=16):
            try:
                if control.ControlTypeName != "ListItemControl":
                    continue
                if str(control.Name or "").casefold() != wanted:
                    continue
                rect = control.BoundingRectangle
                if rect.right > rect.left and rect.bottom > rect.top:
                    return (
                        (rect.left + rect.right) // 2,
                        (rect.top + rect.bottom) // 2,
                    )
            except Exception:
                continue
    except Exception:
        return None
    return None


def foreground_notepad3_save_button() -> tuple[int, int] | None:
    hwnd = _foreground_hwnd()
    if not hwnd:
        return None
    if "notepad3" not in _window_text(hwnd).casefold():
        return None
    try:
        import uiautomation as auto

        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return None
        for control, _depth in auto.WalkControl(root, maxDepth=5):
            try:
                if control.ControlTypeName != "ButtonControl":
                    continue
                name = str(control.Name or "").strip().casefold()
                if name not in {"保存", "save"}:
                    continue
                rect = control.BoundingRectangle
                if rect.right > rect.left and rect.bottom > rect.top:
                    return (
                        (rect.left + rect.right) // 2,
                        (rect.top + rect.bottom) // 2,
                    )
            except Exception:
                continue
    except Exception:
        return None
    return None


def _foreground_hwnd() -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    handle = user32.GetForegroundWindow()
    return int(handle) if handle else 0


def window_title_for_handle(hwnd: int) -> str:
    try:
        return _window_text(hwnd)
    except Exception:
        return ""


def title_matches_source_path(title: str, source_path: Path) -> bool:
    folded = title.casefold()
    if source_path.name.casefold() not in folded:
        return False
    parent = str(source_path.parent).replace("/", "\\").casefold()
    normalized_title = title.replace("/", "\\").casefold()
    return parent in normalized_title


def editor_window_is_open(application: str) -> bool:
    marker = application.casefold()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HWND,
        wintypes.LPARAM,
    )
    found = False

    @callback_type
    def callback(hwnd: int, _lparam: int) -> bool:
        nonlocal found
        if marker in _window_text(hwnd).casefold():
            found = True
            return False
        return True

    user32.EnumWindows(callback, 0)
    return found


def _bring_window_to_foreground(hwnd: int) -> bool:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.BOOL,
    ]
    user32.AttachThreadInput.restype = wintypes.BOOL
    if user32.IsIconic(wintypes.HWND(hwnd)):
        user32.ShowWindow(wintypes.HWND(hwnd), 9)
    foreground = user32.GetForegroundWindow()
    foreground_thread = int(
        user32.GetWindowThreadProcessId(foreground, None)
    )
    target_thread = int(
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), None)
    )
    current_thread = int(kernel32.GetCurrentThreadId())
    attached = False
    if (
        foreground_thread
        and current_thread
        and foreground_thread != current_thread
    ):
        attached = bool(
            user32.AttachThreadInput(
                foreground_thread,
                current_thread,
                True,
            )
        )
    try:
        user32.BringWindowToTop(wintypes.HWND(hwnd))
        user32.SetForegroundWindow(wintypes.HWND(hwnd))
        user32.SetFocus(wintypes.HWND(hwnd))
    finally:
        if attached:
            user32.AttachThreadInput(
                foreground_thread,
                current_thread,
                False,
            )
    if _foreground_hwnd() == hwnd:
        return True
    if target_thread:
        ctypes.WinDLL("user32").PostMessageW(
            wintypes.HWND(hwnd),
            0x0006,
            0,
            0,
        )
    return _foreground_hwnd() == hwnd


def focus_vscode_window(preferred_path: Path | None = None) -> int | None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HWND,
        wintypes.LPARAM,
    )
    candidates: list[int] = []
    expected = (
        preferred_path.resolve(strict=False).as_posix().casefold()
        if preferred_path is not None
        else ""
    )

    @callback_type
    def callback(hwnd: int, _lparam: int) -> bool:
        if "visual studio code" in _window_text(hwnd).casefold():
            candidates.append(int(hwnd))
        return True

    user32.EnumWindows(callback, 0)
    for hwnd in candidates:
        if not expected:
            if _bring_window_to_foreground(hwnd):
                return hwnd
            continue
        document = _vscode_document_path(hwnd)
        if (
            document is not None
            and document.resolve(strict=False).as_posix().casefold()
            == expected
            and _bring_window_to_foreground(hwnd)
        ):
            return hwnd
    for hwnd in candidates:
        if _bring_window_to_foreground(hwnd):
            return hwnd
    return None


def _rect_center(rect: tuple[int, int, int, int]) -> tuple[int, int]:
    left, top, right, bottom = rect
    return (left + (right - left) // 2, top + (bottom - top) // 2)


def read_vscode_explorer_state(
    preferred_path: Path | None = None,
) -> VSCodeExplorerState | None:
    try:
        import uiautomation as auto
    except Exception:
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HWND,
        wintypes.LPARAM,
    )
    windows: list[int] = []

    @callback_type
    def callback(hwnd: int, _lparam: int) -> bool:
        if "visual studio code" in _window_text(hwnd).casefold():
            windows.append(int(hwnd))
        return True

    user32.EnumWindows(callback, 0)
    expected = (
        preferred_path.resolve(strict=False).as_posix().casefold()
        if preferred_path is not None
        else ""
    )
    best: VSCodeExplorerState | None = None
    best_score = -1

    def path_from_name(value: str) -> Path | None:
        match = re.search(
            r"(?i)([a-z]:[\\/][^\r\n\t<>|\"?*]+)",
            value,
        )
        if not match:
            return None
        candidate = match.group(1).strip().rstrip(".,;)]}")
        return Path(candidate) if candidate else None

    for hwnd in windows:
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            continue
        activator_point: tuple[int, int] | None = None
        tree_rects: list[tuple[int, int, int, int]] = []
        items: list[VSCodeExplorerItem] = []
        for control, _depth in auto.WalkControl(root, maxDepth=28):
            try:
                control_type = str(control.ControlTypeName or "")
                name = str(control.Name or "")
                class_name = str(control.ClassName or "").casefold()
                if control_type == "TabItemControl":
                    folded = name.casefold()
                    if "资源管理器" in name or (
                        "explorer" in folded and "ctrl+shift+e" in folded
                    ):
                        rect = control.BoundingRectangle
                        activator_point = _rect_center(
                            (
                                int(rect.left),
                                int(rect.top),
                                int(rect.right),
                                int(rect.bottom),
                            )
                        )
                    continue
                if control_type == "TreeControl":
                    rect = control.BoundingRectangle
                    tree_rects.append(
                        (
                            int(rect.left),
                            int(rect.top),
                            int(rect.right),
                            int(rect.bottom),
                        )
                    )
                    continue
                if control_type != "TreeItemControl":
                    continue
                item_path: Path | None = None
                is_folder = False
                for child, _child_depth in auto.WalkControl(
                    control,
                    maxDepth=4,
                ):
                    child_class = str(child.ClassName or "").casefold()
                    if "explorer-item" not in child_class:
                        continue
                    item_path = path_from_name(str(child.Name or ""))
                    if item_path is not None:
                        is_folder = "folder-icon" in child_class
                        break
                if item_path is None:
                    continue
                expanded = False
                try:
                    pattern = control.GetExpandCollapsePattern()
                    if pattern is not None:
                        expanded = int(pattern.ExpandCollapseState) == 1
                except Exception:
                    pass
                rect = control.BoundingRectangle
                left = int(rect.left)
                top = int(rect.top)
                right = int(rect.right)
                bottom = int(rect.bottom)
                point = (
                    min(right - 8, left + 90),
                    top + (bottom - top) // 2,
                )
                items.append(
                    VSCodeExplorerItem(
                        path=item_path,
                        screen_point=point,
                        is_folder=is_folder,
                        expanded=expanded,
                    )
                )
            except Exception:
                continue
        if not items:
            continue
        score = len(items)
        if expected:
            expected_path = Path(expected)
            score += 20 * sum(
                1
                for item in items
                if item.path == expected_path
                or item.path in expected_path.parents
            )
        item_tree_rect = next(
            (
                rect
                for rect in tree_rects
                if any(
                    rect[0] <= item.screen_point[0] < rect[2]
                    and rect[1] <= item.screen_point[1] < rect[3]
                    for item in items
                )
            ),
            None,
        )
        tree_center = (
            _rect_center(item_tree_rect)
            if item_tree_rect is not None
            else None
        )
        if score > best_score:
            best_score = score
            best = VSCodeExplorerState(
                window_handle=hwnd,
                activator_point=activator_point,
                tree_center=tree_center,
                items=tuple(items),
            )
    return best


def focus_source_editor_window(
    source_path: Path,
    prefer_vscode: bool = False,
) -> bool:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HWND,
        wintypes.LPARAM,
    )
    matched: int | None = None
    notepad_candidates: list[int] = []
    vscode_candidates: list[int] = []

    @callback_type
    def callback(hwnd: int, _lparam: int) -> bool:
        nonlocal matched
        if matched is not None:
            return False
        title = _window_text(hwnd)
        if "notepad3" in title.casefold():
            notepad_candidates.append(int(hwnd))
        if "visual studio code" in title.casefold():
            vscode_candidates.append(int(hwnd))
        return True

    user32.EnumWindows(callback, 0)
    if prefer_vscode:
        expected = source_path.resolve(strict=False).as_posix().casefold()
        for hwnd in vscode_candidates:
            candidate = _vscode_document_path(hwnd)
            if (
                candidate is not None
                and candidate.resolve(strict=False).as_posix().casefold()
                == expected
            ):
                matched = hwnd
                break
    else:
        matched = next(
            (
                hwnd
                for hwnd in notepad_candidates
                if title_matches_source_path(
                    _window_text(hwnd),
                    source_path,
                )
            ),
            None,
        )
        if matched is None:
            expected = source_path.resolve(strict=False).as_posix().casefold()
            for hwnd in vscode_candidates:
                candidate = _vscode_document_path(hwnd)
                if (
                    candidate is not None
                    and candidate.resolve(strict=False).as_posix().casefold()
                    == expected
                ):
                    matched = hwnd
                    break
    if matched is None:
        return False
    # Preserve maximized/fullscreen windows. Only restore if minimized.
    if user32.IsIconic(wintypes.HWND(matched)):
        user32.ShowWindow(wintypes.HWND(matched), 9)
    user32.BringWindowToTop(wintypes.HWND(matched))
    user32.SetForegroundWindow(wintypes.HWND(matched))
    return _foreground_hwnd() == matched


def _scintilla_control(hwnd: int) -> int | None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    target: int | None = None
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback_type
    def callback(child: int, _lparam: int) -> bool:
        nonlocal target
        if _class_name(child).casefold() == "scintilla":
            target = int(child)
            return False
        return True

    user32.EnumChildWindows(wintypes.HWND(hwnd), callback, 0)
    return target


def _scintilla_caret(hwnd: int) -> CaretInfo | None:
    target = _scintilla_control(hwnd)
    if target is None:
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    position = int(
        user32.SendMessageW(
            wintypes.HWND(target),
            SCI_GETCURRENTPOS,
            0,
            0,
        )
    )
    line_zero_based = int(
        user32.SendMessageW(
            wintypes.HWND(target),
            SCI_LINEFROMPOSITION,
            position,
            0,
        )
    )
    column_zero_based = int(
        user32.SendMessageW(
            wintypes.HWND(target),
            SCI_GETCOLUMN,
            position,
            0,
        )
    )
    client_x = int(
        user32.SendMessageW(
            wintypes.HWND(target),
            SCI_POINTXFROMPOSITION,
            line_zero_based,
            position,
        )
    )
    client_y = int(
        user32.SendMessageW(
            wintypes.HWND(target),
            SCI_POINTYFROMPOSITION,
            line_zero_based,
            position,
        )
    )
    point = wintypes.POINT(client_x, client_y)
    user32.ClientToScreen(wintypes.HWND(target), ctypes.byref(point))
    return CaretInfo(
        source="Notepad3 Scintilla",
        screen_x=point.x,
        screen_y=point.y,
        line=line_zero_based + 1,
        column=column_zero_based + 1,
        window_title=_window_text(hwnd),
    )


def notepad3_line_screen_point(line_number: int) -> tuple[int, int] | None:
    if line_number <= 0:
        return None
    hwnd = _foreground_hwnd()
    if not hwnd or "notepad3" not in _window_text(hwnd).casefold():
        return None
    target = _scintilla_control(hwnd)
    if target is None:
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    position = int(
        user32.SendMessageW(
            wintypes.HWND(target),
            SCI_POSITIONFROMLINE,
            line_number - 1,
            0,
        )
    )
    if position < 0:
        return None
    client_x = int(
        user32.SendMessageW(
            wintypes.HWND(target),
            SCI_POINTXFROMPOSITION,
            position,
            position,
        )
    )
    client_y = int(
        user32.SendMessageW(
            wintypes.HWND(target),
            SCI_POINTYFROMPOSITION,
            position,
            position,
        )
    )
    point = wintypes.POINT(client_x + 8, client_y + 6)
    user32.ClientToScreen.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.POINT),
    ]
    user32.ClientToScreen.restype = wintypes.BOOL
    if not user32.ClientToScreen(wintypes.HWND(target), ctypes.byref(point)):
        return None
    control_rect = wintypes.RECT()
    user32.GetWindowRect.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.RECT),
    ]
    user32.GetWindowRect.restype = wintypes.BOOL
    if not user32.GetWindowRect(
        wintypes.HWND(target),
        ctypes.byref(control_rect),
    ):
        return None
    if not (
        control_rect.left <= point.x < control_rect.right
        and control_rect.top <= point.y < control_rect.bottom
    ):
        return None
    return point.x, point.y


def notepad3_editor_rect() -> tuple[int, int, int, int] | None:
    hwnd = _foreground_hwnd()
    if not hwnd or "notepad3" not in _window_text(hwnd).casefold():
        return None
    target = _scintilla_control(hwnd)
    if target is None:
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowRect.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.RECT),
    ]
    user32.GetWindowRect.restype = wintypes.BOOL
    rect = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(target), ctypes.byref(rect)):
        return None
    return rect.left, rect.top, rect.right, rect.bottom


def _read_notepad3_editor_text(hwnd: int, max_chars: int) -> str | None:
    target = _scintilla_control(hwnd)
    if target is None:
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.SendMessageA.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.SendMessageA.restype = ctypes.c_ssize_t
    length = int(
        user32.SendMessageW(
            wintypes.HWND(target),
            SCI_GETTEXTLENGTH,
            0,
            0,
        )
    )
    if length <= 0:
        length = int(
            user32.SendMessageW(
                wintypes.HWND(target),
                SCI_GETLENGTH,
                0,
                0,
            )
        )
    if length <= 0:
        return ""
    if length > max_chars:
        return None
    for message in (SCI_GETTEXT, SCI_GETTEXT_OLD):
        buffer = ctypes.create_string_buffer(length * 4 + 4)
        copied = int(
            user32.SendMessageA(
                wintypes.HWND(target),
                message,
                length + 1,
                wintypes.LPARAM(ctypes.addressof(buffer)),
            )
        )
        if copied <= 0:
            continue
        raw = buffer.raw[:copied]
        for encoding in ("utf-8", "gb18030"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
    return None


def _gui_thread_caret(hwnd: int) -> CaretInfo | None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    process_id = wintypes.DWORD()
    thread_id = user32.GetWindowThreadProcessId(
        wintypes.HWND(hwnd),
        ctypes.byref(process_id),
    )
    info = GUITHREADINFO()
    info.cbSize = ctypes.sizeof(info)
    if not user32.GetGUIThreadInfo(thread_id, ctypes.byref(info)):
        return None
    if not info.hwndCaret or info.rcCaret.right <= info.rcCaret.left:
        return None
    point = wintypes.POINT(info.rcCaret.left, info.rcCaret.top)
    user32.ClientToScreen(info.hwndCaret, ctypes.byref(point))
    return CaretInfo(
        source="Windows caret",
        screen_x=point.x,
        screen_y=point.y,
        window_title=_window_text(hwnd),
    )


def _read_uia_editor_text(hwnd: int, max_chars: int) -> str | None:
    try:
        import uiautomation as auto
    except Exception:
        return None
    try:
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return None
        file_hint = _editor_filename(_window_text(hwnd))
        candidates: list[tuple[int, str]] = []
        for control, _depth in auto.WalkControl(root, maxDepth=24):
            try:
                if (
                    control.ControlTypeName == "EditControl"
                    and "无法访问编辑器" in str(control.Name or "")
                ):
                    return None
                if not (
                    control.ControlTypeName in {"EditControl", "DocumentControl"}
                    or "scintilla" in control.ClassName.casefold()
                    or control.ClassName == "native-edit-context"
                ):
                    continue
                text = ""
                try:
                    text = str(control.GetValuePattern().Value or "")
                except Exception:
                    pass
                if not text:
                    try:
                        text = str(
                            control.GetTextPattern().DocumentRange.GetText(-1)
                            or ""
                        )
                    except Exception:
                        pass
                if text:
                    name_matches = bool(file_hint and file_hint in control.Name)
                    looks_like_code = len(text) >= 200 and any(
                        token in text for token in (";", "{", "}", "class ")
                    )
                    if not name_matches and not looks_like_code:
                        continue
                    priority = 1 if name_matches else 0
                    if priority == 1 and len(text) <= max_chars:
                        return text
                    candidates.append((priority, text))
            except Exception:
                continue
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], len(item[1])), reverse=True)
        text = candidates[0][1]
        return text if len(text) <= max_chars else None
    except Exception:
        return None


def _read_notepad3_accessible_text(
    hwnd: int,
    max_chars: int,
) -> str | None:
    try:
        import uiautomation as auto

        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return None
        for control, _depth in auto.WalkControl(root, maxDepth=3):
            try:
                if control.ControlTypeName != "PaneControl":
                    continue
                text = str(control.Name or "")
                # Notepad3 caps this accessibility name at 4096 characters.
                # Only treat it as the full buffer when it is below that cap.
                if 0 < len(text) < 4096 and len(text) <= max_chars:
                    return text
            except Exception:
                continue
    except Exception:
        return None
    return None


def _vscode_document_path(hwnd: int) -> Path | None:
    try:
        import uiautomation as auto
    except Exception:
        return None
    try:
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return None
        def path_from_name(value: str) -> Path | None:
            match = re.search(
                r"(?i)([a-z]:[\\/][^\r\n\t<>|\"?*]+)",
                value,
            )
            if not match:
                return None
            candidate = match.group(1).strip().rstrip(".,;)]}")
            return Path(candidate) if candidate else None

        # The selected editor tab is the authoritative active document. Its
        # child label often exposes the absolute path even when the editor
        # buffer itself is unavailable to UI Automation.
        for control, _depth in auto.WalkControl(root, maxDepth=20):
            try:
                class_name = str(control.ClassName or "").casefold()
                if control.ControlTypeName != "TabItemControl":
                    continue
                if "active" not in class_name or "selected" not in class_name:
                    continue
                for child, _child_depth in auto.WalkControl(control, maxDepth=8):
                    candidate = path_from_name(str(child.Name or ""))
                    if candidate is not None:
                        return candidate
            except Exception:
                continue

        candidates: list[Path] = []
        file_hint = _editor_filename(_window_text(hwnd))
        for control, _depth in auto.WalkControl(root, maxDepth=20):
            try:
                name = str(control.Name or "")
                class_name = str(control.ClassName or "")
                if "monaco-breadcrumb" not in class_name and "monaco-icon-label" not in class_name:
                    continue
                candidate = path_from_name(name)
                if candidate is None:
                    continue
                if file_hint and candidate.name.casefold() != file_hint.casefold():
                    continue
                candidates.append(candidate)
            except Exception:
                continue
        if not candidates:
            return None
        return max(candidates, key=lambda item: len(str(item)))
    except Exception:
        return None


def parse_vscode_status_text(value: str) -> tuple[int, int] | None:
    for pattern in _VSCODE_STATUS_PATTERNS:
        match = pattern.search(value)
        if match is None:
            continue
        line = int(match.group(1))
        column = int(match.group(2))
        if line > 0 and column > 0:
            return line, column
    return None


def _vscode_uia_state(
    hwnd: int,
) -> tuple[tuple[int, int] | None, tuple[int, int, int, int] | None]:
    try:
        import uiautomation as auto
    except Exception:
        return None, None
    try:
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return None, None
        caret_position: tuple[int, int] | None = None
        editor_candidates: list[tuple[int, tuple[int, int, int, int]]] = []
        file_hint = _editor_filename(_window_text(hwnd)).casefold()
        for control, _depth in auto.WalkControl(root, maxDepth=26):
            try:
                name = str(control.Name or "")
                if caret_position is None:
                    caret_position = parse_vscode_status_text(name)
                control_type = str(control.ControlTypeName or "")
                class_name = str(control.ClassName or "").casefold()
                is_editor_control = control_type in {
                    "DocumentControl",
                    "EditControl",
                }
                is_monaco = "monaco-editor" in class_name
                rect = control.BoundingRectangle
                width = int(rect.right - rect.left)
                height = int(rect.bottom - rect.top)
                is_editor_pane = (
                    control_type == "GroupControl"
                    and "monaco-split-view2" in class_name
                    and "vertical" in class_name
                    and 300 <= width < 1000
                    and height >= 300
                )
                if not (is_editor_control or is_monaco or is_editor_pane):
                    continue
                if width < 280 or height < 120:
                    continue
                folded_name = name.casefold()
                score = 0
                if is_editor_pane:
                    score += 20
                if control_type == "EditControl":
                    score += 4
                if "monaco-editor" in class_name:
                    score += 3
                if file_hint and file_hint in folded_name:
                    score += 3
                if folded_name in {"编辑器", "editor"}:
                    score += 2
                editor_candidates.append(
                    (
                        score,
                        (
                            int(rect.left),
                            int(rect.top),
                            int(rect.right),
                            int(rect.bottom),
                        ),
                    )
                )
            except Exception:
                continue
        if not editor_candidates:
            return caret_position, None
        editor_candidates.sort(
            key=lambda item: (
                item[0],
                (item[1][2] - item[1][0]) * (item[1][3] - item[1][1]),
            ),
            reverse=True,
        )
        return caret_position, editor_candidates[0][1]
    except Exception:
        return None, None


def vscode_editor_rect() -> tuple[int, int, int, int] | None:
    hwnd = _foreground_hwnd()
    if not hwnd or "visual studio code" not in _window_text(hwnd).casefold():
        return None
    return _vscode_uia_state(hwnd)[1]


def vscode_line_point_from_caret(
    caret: CaretInfo,
    editor_rect: tuple[int, int, int, int],
    line_number: int,
    column: int = 1,
) -> tuple[int, int] | None:
    if caret.line is None or caret.column is None or line_number <= 0:
        return None
    left, top, right, bottom = editor_rect
    x = round(
        caret.screen_x
        + (max(1, column) - caret.column) * VSCODE_CHAR_WIDTH
    )
    y = round(
        caret.screen_y
        + (line_number - caret.line + 1) * VSCODE_LINE_HEIGHT
    )
    margin = 10
    if not (left + margin <= x < right - margin):
        return None
    if not (top + margin <= y < bottom - margin):
        return None
    return x, y


def vscode_line_screen_point(
    line_number: int,
    column: int = 1,
) -> tuple[int, int] | None:
    if line_number <= 0:
        return None
    hwnd = _foreground_hwnd()
    if not hwnd or "visual studio code" not in _window_text(hwnd).casefold():
        return None
    status_position, editor_rect = _vscode_uia_state(hwnd)
    if status_position is None or editor_rect is None:
        return None
    left, top, right, bottom = editor_rect
    margin = 20
    return (
        left + min(80, max(margin, (right - left) // 8)),
        top + max(margin, (bottom - top) // 2),
    )


def editor_line_screen_point(
    line_number: int,
    column: int = 1,
) -> tuple[int, int] | None:
    hwnd = _foreground_hwnd()
    if not hwnd:
        return None
    title = _window_text(hwnd).casefold()
    if "notepad3" in title:
        return notepad3_line_screen_point(line_number)
    if "visual studio code" in title:
        return vscode_line_screen_point(line_number, column)
    return None


def editor_rect() -> tuple[int, int, int, int] | None:
    hwnd = _foreground_hwnd()
    if not hwnd:
        return None
    title = _window_text(hwnd).casefold()
    if "notepad3" in title:
        return notepad3_editor_rect()
    if "visual studio code" in title:
        return vscode_editor_rect()
    return None


def foreground_editor_document(
    timeout: float = 1.5,
) -> EditorDocumentInfo | None:
    hwnd = _foreground_hwnd()
    if not hwnd:
        return None
    title = _window_text(hwnd)
    folded = title.casefold()
    cached = _DOCUMENT_CACHE.get((hwnd, title))
    if cached and time.monotonic() - cached[0] <= _DOCUMENT_CACHE_SECONDS:
        return cached[1]
    if "notepad3" in folded:
        filename = title.split("[", 1)[0].strip().lstrip("*● ").strip()
        match = re.search(r"\[([A-Za-z]:\\[^\]]+)\]", title)
        path = Path(match.group(1)) / filename if match and filename else None
        document = EditorDocumentInfo("notepad3", title, path, filename)
        _DOCUMENT_CACHE[(hwnd, title)] = (time.monotonic(), document)
        return document
    if "visual studio code" in folded:
        filename = _editor_filename(title)
        result_queue: queue.Queue[Path | None] = queue.Queue(maxsize=1)

        def worker() -> None:
            result_queue.put(_vscode_document_path(hwnd))

        threading.Thread(target=worker, daemon=True).start()
        try:
            path = result_queue.get(timeout=timeout)
        except queue.Empty:
            path = None
        document = EditorDocumentInfo("vscode", title, path, filename)
        _DOCUMENT_CACHE[(hwnd, title)] = (time.monotonic(), document)
        return document
    return None


def _read_vscode_editor_text_with_timeout(
    hwnd: int,
    max_chars: int,
    timeout: float,
    title: str,
) -> str | None:
    cache_key = (hwnd, title, max_chars)
    cached_missing = _UNAVAILABLE_TEXT_CACHE.get(cache_key)
    if (
        cached_missing is not None
        and time.monotonic() - cached_missing <= _UNAVAILABLE_TEXT_CACHE_SECONDS
    ):
        return None
    result_queue: queue.Queue[str | None] = queue.Queue(maxsize=1)

    def worker() -> None:
        result_queue.put(_read_uia_editor_text(hwnd, max_chars))

    threading.Thread(target=worker, daemon=True).start()
    try:
        text = result_queue.get(timeout=timeout)
    except queue.Empty:
        _UNAVAILABLE_TEXT_CACHE[cache_key] = time.monotonic()
        return None
    if text is None:
        _UNAVAILABLE_TEXT_CACHE[cache_key] = time.monotonic()
    else:
        _UNAVAILABLE_TEXT_CACHE.pop(cache_key, None)
    return text


def detect_editor_caret() -> CaretInfo | None:
    hwnd = _foreground_hwnd()
    if not hwnd:
        return None
    title = _window_text(hwnd)
    folded = title.casefold()
    if "notepad3" in folded:
        return _scintilla_caret(hwnd) or _gui_thread_caret(hwnd)
    if "visual studio code" in folded:
        caret = _gui_thread_caret(hwnd)
        status_position, _editor_rect = _vscode_uia_state(hwnd)
        if status_position is None:
            return caret
        return CaretInfo(
            source="VSCode status bar",
            screen_x=caret.screen_x if caret is not None else 0,
            screen_y=caret.screen_y if caret is not None else 0,
            line=status_position[0],
            column=status_position[1],
            window_title=title,
        )
    return None


def read_foreground_editor_text(
    max_chars: int = 2_000_000,
    timeout: float = 1.5,
) -> str | None:
    hwnd = _foreground_hwnd()
    if not hwnd:
        return None
    title = _window_text(hwnd)
    if "notepad3" in title.casefold():
        return _read_notepad3_accessible_text(hwnd, max_chars)
    if "visual studio code" in title.casefold():
        return _read_vscode_editor_text_with_timeout(
            hwnd,
            max_chars,
            timeout,
            title,
        )
    return None
