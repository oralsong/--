from __future__ import annotations

import io
import hashlib
import itertools
import json
import os
import queue
import random
import re
import shutil
import subprocess
import threading
import time
import traceback
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher, unified_diff
from pathlib import Path
from typing import Any

from PIL import Image

from .config import AppConfig
from .caret import (
    EditorDocumentInfo,
    VSCodeExplorerItem,
    detect_editor_caret,
    editor_line_screen_point,
    editor_rect,
    editor_window_is_open,
    focus_vscode_window,
    focus_source_editor_window,
    foreground_editor_document,
    foreground_explorer_item,
    foreground_notepad3_save_button,
    read_foreground_editor_text,
    read_vscode_explorer_state,
    window_title_for_handle,
)
from .model import (
    Action,
    ModelClient,
    ModelDecision,
    code_brace_delta,
    humanize_structured_code,
    replacement_inside_todo_section,
    structured_block_end_line,
    todo_placeholder_is_filled,
    todo_section_bounds_for_line,
)
from .paths import local_data_dir, log_dir
from .screen import ScreenCapture, ScreenFrame
from .tasks import TaskContent, read_task, read_text_file
from .wininput import (
    InputInterrupted,
    WindowsInput,
    foreground_window_title,
    foreground_window_class,
    foreground_window_rect,
    get_cursor_position,
    open_folder_in_explorer,
)


@dataclass
class AgentEvent:
    kind: str
    payload: dict[str, Any]


class AgentStopped(Exception):
    pass


class PauseInterrupted(InputInterrupted):
    pass


ROUTINE_IDENTITY_TERMS = (
    "班级",
    "姓名",
    "学号",
    "学院",
    "专业",
)
FORBIDDEN_CONTENT_NAVIGATION_KEYS = {
    "alt+g",
    "ctrl+f",
    "ctrl+g",
    "ctrl+home",
    "ctrl+end",
    "ctrl+f+shift",
    "ctrl+g+shift",
    "delete",
    "home",
    "home+shift",
    "pageup",
    "pagedown",
}
MODIFIER_KEY_TOKENS = {"ctrl", "control", "alt", "shift", "win", "windows"}
MAX_SOURCE_ALIGN_LINES = 200
MAX_SOURCE_REJECTIONS_BEFORE_PAUSE = 6
HIDDEN_CONSOLE_CREATIONFLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SOURCE_BUG_COMMENT_TERMS = (
    "defect",
    "code review",
    "缺陷",
    "代码审查",
)
EDITOR_POSITIONING_TERMS = (
    "光标",
    "定位",
    "行号",
    "该行",
    "这一行",
    "第",
    "line",
)
FILE_OPEN_DIALOG_TERMS = (
    "打开方式",
    "选择一个应用",
    "选择应用",
    "open with",
    "how do you want to open",
    "choose an app",
)
CONSOLE_WINDOW_TERMS = (
    "cmd",
    "command prompt",
    "powershell",
    "terminal",
    "windows terminal",
    "console",
    "命令提示符",
    "终端",
    "控制台",
)


def is_routine_identity_request(message: str) -> bool:
    return any(term in message for term in ROUTINE_IDENTITY_TERMS)


def is_forbidden_content_navigation(
    decision: ModelDecision,
    source_mode: bool,
) -> bool:
    if not source_mode or decision.action.type not in {"press", "repeat"}:
        return False
    tokens = [
        token
        for token in decision.action.text("keys")
        .lower()
        .replace(" ", "")
        .replace(",", "+")
        .split("+")
        if token
    ]
    aliases = {"control": "ctrl", "windows": "win"}
    tokens = [aliases.get(token, token) for token in tokens]
    keys = "+".join(sorted(tokens))
    return keys in FORBIDDEN_CONTENT_NAVIGATION_KEYS


def is_forbidden_keyboard_shortcut(decision: ModelDecision) -> bool:
    if decision.action.type != "press":
        return False
    raw = decision.action.text("keys").lower().replace(" ", "")
    tokens = [
        token
        for token in raw.replace(",", "+").split("+")
        if token
    ]
    return len(tokens) > 1 or any(token in MODIFIER_KEY_TOKENS for token in tokens)


def is_forbidden_source_key(decision: ModelDecision, source_mode: bool) -> bool:
    if not source_mode or decision.action.type not in {"press", "repeat"}:
        return False
    key = decision.action.text("keys").strip().casefold()
    return key in {"enter", "return", "tab", "backspace", "delete"}


def contradicts_explicit_inclusive_threshold(
    task_text: str,
    current_line: str,
    replacement: str,
) -> bool:
    if "大于等于" not in task_text or "秒" not in task_text:
        return False
    variable_match = re.search(
        r"([A-Za-z_]\w*)\s*>=\s*([A-Za-z_]\w*|\d+(?:\.\d+)?)",
        current_line,
    )
    if not variable_match:
        return False
    variable = re.escape(variable_match.group(1))
    threshold = re.escape(variable_match.group(2))
    replacement_operator = re.search(
        rf"\b{variable}\s*(>=|>)\s*{threshold}",
        replacement,
    )
    return bool(replacement_operator and replacement_operator.group(1) == ">")


def is_editor_positioning_click(
    decision: ModelDecision,
    source_mode: bool,
) -> bool:
    if not source_mode or decision.action.type != "click":
        return False
    thought = decision.thought.casefold()
    return any(term.casefold() in thought for term in EDITOR_POSITIONING_TERMS)


def console_window_is_active() -> bool:
    title = foreground_window_title().casefold()
    return bool(title) and any(term in title for term in CONSOLE_WINDOW_TERMS)


def supported_editor_is_active(title: str) -> bool:
    folded = title.casefold()
    return "notepad3" in folded or "visual studio code" in folded


def is_file_open_dialog(title: str, window_class: str = "") -> bool:
    folded = title.casefold()
    return (
        window_class.strip().casefold() == "open with"
        or any(term.casefold() in folded for term in FILE_OPEN_DIALOG_TERMS)
    )


def point_in_window(
    x: int,
    y: int,
    rect: tuple[int, int, int, int],
) -> bool:
    left, top, right, bottom = rect
    return left <= x < right and top <= y < bottom


def source_caret_can_align(line_delta: int) -> bool:
    return abs(int(line_delta)) <= MAX_SOURCE_ALIGN_LINES


def source_rejection_should_pause(rejection_count: int) -> bool:
    return int(rejection_count) >= MAX_SOURCE_REJECTIONS_BEFORE_PAUSE


def source_editing_guard_required(
    source_mode: bool,
    source_open_attempted: bool,
    plan: Any,
    structured_source_edits_complete: bool,
) -> bool:
    return bool(
        source_mode
        and source_open_attempted
        and not structured_source_edits_complete
        and (
            plan is None
            or not plan.planned_edits
            or bool(plan.pending_edits())
        )
    )


def structured_todo_replacement_bounds(
    lines: list[str],
    line_number: int,
    old_text: str,
) -> tuple[int, int] | None:
    bounds = todo_section_bounds_for_line(lines, line_number)
    if bounds is None:
        return None
    start, end = bounds
    section_text = "\n".join(lines[start - 1 : end])
    if not todo_placeholder_is_filled(section_text):
        return bounds
    if old_text.strip() == lines[start - 1].strip():
        return bounds
    return None


def path_component_matches(left: str, right: str) -> bool:
    folded_left = left.casefold()
    folded_right = right.casefold()
    if folded_left == folded_right:
        return True
    left_ascii = re.match(r"[a-z0-9._-]+", folded_left)
    right_ascii = re.match(r"[a-z0-9._-]+", folded_right)
    if left_ascii is None or right_ascii is None:
        return False
    prefix_left = left_ascii.group(0)
    prefix_right = right_ascii.group(0)
    return len(prefix_left) >= 3 and prefix_left == prefix_right


def path_tail_match_score(
    candidate: Path,
    target: Path,
    use_parent: bool = False,
) -> int:
    candidate_parts = candidate.parts
    target_parts = (target.parent if use_parent else target).parts
    limit = min(len(candidate_parts), len(target_parts))
    score = 0
    for offset in range(1, limit + 1):
        if not path_component_matches(
            candidate_parts[-offset],
            target_parts[-offset],
        ):
            break
        score += 1
    return score


def preferred_editor_for_source(
    path: Path,
    prefer_vscode: bool = False,
) -> Path | None:
    local_app_data = Path(os.environ.get("LOCALAPPDATA", ""))
    vscode_candidates = (
        local_app_data / "Programs" / "Microsoft VS Code" / "Code.exe",
        Path(r"C:\Program Files\Microsoft VS Code\Code.exe"),
    )
    notepad3_candidates = (
        Path(r"C:\Program Files\Notepad3\Notepad3.exe"),
        Path(r"C:\Program Files (x86)\Notepad3\Notepad3.exe"),
        Path(r"C:\Program Files\Rizonesoft\Notepad3\Notepad3.exe"),
    )
    # An editor the user already opened should remain the working context.
    # Notepad3 remains the fallback when no VSCode window is running.
    groups = (
        (vscode_candidates, notepad3_candidates)
        if prefer_vscode
        else (notepad3_candidates, vscode_candidates)
    )
    for candidates in groups:
        for candidate in candidates:
            if candidate.is_file():
                return candidate
    return None


def open_source_in_editor(path: Path, prefer_vscode: bool = False) -> str:
    executable = preferred_editor_for_source(
        path,
        prefer_vscode=prefer_vscode,
    )
    if executable is None:
        return ""
    subprocess.Popen(
        [str(executable), str(path)],
        cwd=str(path.parent),
        close_fds=True,
        creationflags=HIDDEN_CONSOLE_CREATIONFLAGS,
    )
    return executable.name


def preferred_initial_source_attachment(content: TaskContent):
    if not content.source_attachments:
        return None
    return next(
        (
            attachment
            for attachment in content.source_attachments
            if ">>>" in attachment.text
            and "TODO" in attachment.text
            and not todo_placeholder_is_filled(attachment.text)
        ),
        next(
            (
                attachment
                for attachment in content.source_attachments
                if "TODO" in attachment.text
            ),
            content.source_attachments[0],
        ),
    )


def common_source_root(content: TaskContent) -> Path | None:
    paths = [
        (content.task.path.parent / attachment.relative_path).resolve(
            strict=False
        )
        for attachment in content.source_attachments
    ]
    if not paths:
        return None
    try:
        common = Path(os.path.commonpath([str(path) for path in paths]))
    except ValueError:
        return None
    if common in paths:
        common = common.parent
    return common


def current_source_snapshot(content: TaskContent) -> str:
    blocks: list[str] = []
    attachments = sorted(
        content.source_attachments,
        key=lambda attachment: (
            0
            if ">>>" in attachment.text
            and "TODO" in attachment.text
            and not todo_placeholder_is_filled(attachment.text)
            else 1
        ),
    )
    for attachment in attachments:
        path = content.task.path.parent / attachment.relative_path
        try:
            text = read_text_file(path)
        except OSError:
            continue
        blocks.append(
            f"--- {attachment.relative_path} ---\n"
            f"{text.rstrip()}"
        )
    return "\n\n".join(blocks)


def classify_active_source_file(
    document: EditorDocumentInfo | None,
    expected_paths: set[Path],
) -> tuple[bool | None, str]:
    if document is None:
        return None, "No supported foreground editor is active."
    if document.path is not None:
        active = document.path.resolve(strict=False)
        expected = {
            path.resolve(strict=False).as_posix().casefold()
            for path in expected_paths
        }
        if active.as_posix().casefold() in expected:
            return True, f"Active editor file matches task source: {active}"
        return False, (
            "Active editor file is outside the task source set and must be ignored: "
            f"{active}"
        )
    expected_names = {path.name.casefold() for path in expected_paths}
    if document.filename.casefold() not in expected_names:
        return False, (
            "Active editor filename does not belong to the task source set and "
            f"must be ignored: {document.filename}"
        )
    return False, (
        "Active editor filename matches a task source, but its full path "
        "cannot be verified. The editor must be ignored until the exact "
        f"task-folder path is available: {document.filename}"
    )


def classify_trusted_active_source_file(
    document: EditorDocumentInfo | None,
    expected_paths: set[Path],
    directly_opened_path: Path | None,
) -> tuple[bool | None, str]:
    matches, context = classify_active_source_file(document, expected_paths)
    expected = {
        path.resolve(strict=False).as_posix().casefold()
        for path in expected_paths
    }
    trusted_path = (
        directly_opened_path.resolve(strict=False)
        if directly_opened_path is not None
        else None
    )
    if (
        matches is False
        and document is not None
        and document.path is None
        and trusted_path is not None
        and trusted_path.as_posix().casefold() in expected
        and document.application in {"notepad3", "vscode"}
        and document.filename.casefold()
        == trusted_path.name.casefold()
    ):
        return True, (
            "TaskPilot directly launched this exact editor file: "
            f"{trusted_path}"
        )
    if (
        matches is False
        and document is not None
        and document.path is None
        and document.application in {"notepad3", "vscode"}
    ):
        unique_candidates = [
            path
            for path in expected_paths
            if path.name.casefold() == document.filename.casefold()
        ]
        if len(unique_candidates) == 1:
            generic_parts = {
                "users",
                "desktop",
                "documents",
                "downloads",
                "windows",
                "program files",
            }
            title = document.title.casefold()
            parent_markers = {
                part.name.casefold()
                for part in unique_candidates[0].parents
                if len(part.name) >= 3
                and part.name.casefold() not in generic_parts
            }
            if any(marker in title for marker in parent_markers):
                return True, (
                    "Unique task filename and workspace title verified: "
                    f"{unique_candidates[0]}"
                )
    return matches, context


def source_attachment_for_active_path(
    content: TaskContent,
    active_path: Path | None,
) -> int | None:
    if active_path is None:
        return None
    active = active_path.resolve(strict=False)
    for index, attachment in enumerate(content.source_attachments):
        expected = (
            content.task.path.parent / attachment.relative_path
        ).resolve(strict=False)
        if active.as_posix().casefold() == expected.as_posix().casefold():
            return index
    return None


def source_attachment_for_active_document(
    content: TaskContent,
    document: EditorDocumentInfo | None,
    directly_opened_path: Path | None,
) -> int | None:
    active_path = (
        document.path
        if document is not None and document.path is not None
        else directly_opened_path
    )
    return source_attachment_for_active_path(content, active_path)


def editor_content_is_blank_dark(
    frame: ScreenFrame,
    window_rect: tuple[int, int, int, int],
) -> bool:
    if not frame.jpeg:
        return False
    left, top, right, bottom = window_rect
    if right - left < 120 or bottom - top < 120:
        return False
    try:
        width = max(1, frame.bounds.width)
        height = max(1, frame.bounds.height)
        image = Image.open(io.BytesIO(frame.jpeg)).convert("L")
        x1 = round((left - frame.bounds.left) / width * image.width)
        x2 = round((right - frame.bounds.left) / width * image.width)
        y1 = round((top + 45 - frame.bounds.top) / height * image.height)
        y2 = round((bottom - 20 - frame.bounds.top) / height * image.height)
        x1 = max(0, min(image.width - 1, x1))
        x2 = max(x1 + 1, min(image.width, x2))
        y1 = max(0, min(image.height - 1, y1))
        y2 = max(y1 + 1, min(image.height, y2))
        crop = image.crop((x1, y1, x2, y2))
        pixels = list(crop.getdata())
        if not pixels:
            return False
        bright_ratio = sum(1 for value in pixels if value > 24) / len(pixels)
        mean = sum(pixels) / len(pixels)
        return mean < 20 and bright_ratio < 0.008
    except Exception:
        return False


def normalize_code_edit_text(text: str) -> str:
    lines = [
        line.rstrip()
        for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    compacted: list[str] = []
    blank_count = 0
    for line in lines:
        if line.strip():
            blank_count = 0
            compacted.append(line)
        else:
            blank_count += 1
            if blank_count <= 1:
                compacted.append("")
    return "\n".join(compacted)


def contains_human_code_block(saved_text: str, expected_text: str) -> bool:
    def canonical(line: str) -> str:
        return re.sub(r"\s+", "", line.strip())

    actual_lines = [
        canonical(line)
        for line in saved_text.replace("\r\n", "\n").splitlines()
        if line.strip()
    ]
    expected_lines = [
        canonical(line)
        for line in expected_text.replace("\r\n", "\n").splitlines()
        if line.strip()
    ]
    if not expected_lines or len(expected_lines) > len(actual_lines):
        return False
    width = len(expected_lines)
    return any(
        actual_lines[index : index + width] == expected_lines
        for index in range(len(actual_lines) - width + 1)
    )


def human_code_block_similarity(saved_text: str, expected_text: str) -> float:
    def structural_lines(value: str) -> list[str]:
        result: list[str] = []
        for raw_line in value.replace("\r\n", "\n").splitlines():
            if not raw_line.strip():
                continue
            output: list[str] = []
            quote: str | None = None
            escaped = False
            for char in raw_line:
                if quote is not None:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == quote:
                        quote = None
                        output.append(char)
                    continue
                if char in {'"', "'", "`"}:
                    quote = char
                    output.append(char)
                    continue
                if not char.isspace():
                    output.append(char)
            result.append("".join(output))
        return result

    actual_lines = structural_lines(saved_text)
    expected_lines = structural_lines(expected_text)
    if not actual_lines or not expected_lines:
        return 0.0
    if len(expected_lines) > len(actual_lines):
        return SequenceMatcher(
            None,
            expected_lines,
            actual_lines,
            autojunk=False,
        ).ratio()
    best = 0.0
    width = len(expected_lines)
    for start in range(len(actual_lines) - width + 1):
        ratio = SequenceMatcher(
            None,
            expected_lines,
            actual_lines[start : start + width],
            autojunk=False,
        ).ratio()
        if ratio > best:
            best = ratio
    return best


def extra_closing_line_after_block(
    saved_text: str,
    expected_text: str,
) -> tuple[int, int] | None:
    actual_lines = saved_text.replace("\r\n", "\n").splitlines()
    normalized_actual = [line.strip() for line in actual_lines]
    expected_lines = [
        line.strip()
        for line in expected_text.replace("\r\n", "\n").splitlines()
        if line.strip()
    ]
    if not expected_lines:
        return None
    width = len(expected_lines)
    for start in range(len(normalized_actual) - width + 1):
        if normalized_actual[start : start + width] != expected_lines:
            continue
        cursor = start + width
        while cursor < len(actual_lines) and not actual_lines[cursor].strip():
            cursor += 1
        if cursor < len(actual_lines) and re.fullmatch(
            r"[}\])]+;?",
            actual_lines[cursor].strip(),
        ):
            expected_end = start + width - 1
            end_indent = len(actual_lines[expected_end]) - len(
                actual_lines[expected_end].lstrip()
            )
            close_indent = len(actual_lines[cursor]) - len(
                actual_lines[cursor].lstrip()
            )
            if close_indent >= end_indent:
                return cursor, expected_end
        return None
    return None


def completed_closing_line_after_block(
    saved_text: str,
    expected_text: str,
) -> tuple[str, int] | None:
    """Return a saved block completed by an editor-generated closer."""
    if code_brace_delta(expected_text) <= 0:
        return None
    actual_lines = saved_text.replace("\r\n", "\n").splitlines()
    normalized_actual = [line.strip() for line in actual_lines]
    expected_lines = [
        line.strip()
        for line in expected_text.replace("\r\n", "\n").splitlines()
        if line.strip()
    ]
    if not expected_lines:
        return None
    width = len(expected_lines)
    for start in range(len(normalized_actual) - width + 1):
        if normalized_actual[start : start + width] != expected_lines:
            continue
        cursor = start + width
        while cursor < len(actual_lines) and not actual_lines[cursor].strip():
            cursor += 1
        if cursor >= len(actual_lines) or not re.fullmatch(
            r"[}\])]+;?",
            actual_lines[cursor].strip(),
        ):
            return None
        completed_lines = [
            line for line in actual_lines[start : cursor + 1] if line.strip()
        ]
        completed = "\n".join(completed_lines)
        if code_brace_delta(completed) == 0:
            return completed, cursor
        return None
    return None


def normalize_structured_indentation(
    text: str,
    base_indent: str,
    indent_width: int = 2,
) -> str:
    """Rebuild brace-language indentation from block depth."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    output: list[str] = []
    depth = 0
    unit = " " * max(1, indent_width)
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            output.append("")
            continue
        leading_closers = 0
        remainder = stripped
        while remainder.startswith("}"):
            leading_closers += 1
            remainder = remainder[1:].lstrip()
        line_depth = max(0, depth - leading_closers)
        prefix = "" if not output else base_indent + unit * line_depth
        output.append(prefix + stripped)
        depth = max(0, depth + code_brace_delta(stripped))
    return "\n".join(output)


def structured_line_mismatches(
    saved_text: str,
    expected_text: str,
    start_line: int,
) -> list[tuple[int, str]]:
    """Find a small number of input-drifted lines in a saved code block."""
    actual_lines = saved_text.replace("\r\n", "\n").splitlines()
    expected_lines = expected_text.replace("\r\n", "\n").splitlines()
    start = start_line - 1
    end = start + len(expected_lines)
    if start < 0 or end > len(actual_lines):
        return []
    comparable = 0
    matched = 0
    mismatches: list[tuple[int, str]] = []
    for offset, expected_line in enumerate(expected_lines):
        wanted = expected_line.strip()
        if not wanted:
            continue
        comparable += 1
        actual_line = actual_lines[start + offset]
        if offset == 0:
            is_match = wanted in actual_line
        else:
            is_match = actual_line.strip() == wanted
        if is_match:
            matched += 1
        elif offset > 0:
            mismatches.append((offset, expected_line))
    if comparable < 2 or matched * 3 < comparable * 2:
        return []
    if not mismatches or len(mismatches) > max(2, comparable // 5):
        return []
    return mismatches


def compact_code_spacing(text: str) -> str:
    result: list[str] = []
    quote: str | None = None
    escaped = False
    line_comment = False
    block_comment = False
    index = 0
    operators = set("+-*/%<>=!&|^~?")
    punctuation = set("()[]{},.;:")
    remove_after = set("([{,:;.")
    risky_operator_pairs = {
        "++",
        "--",
        "//",
        "/*",
        "<<",
        ">>",
        "<=",
        ">=",
        "==",
        "!=",
        "&&",
        "||",
        "+=",
        "-=",
        "*=",
        "/=",
        "%=",
        "&=",
        "|=",
        "^=",
    }

    while index < len(text):
        char = text[index]
        if line_comment:
            result.append(char)
            if char == "\n":
                line_comment = False
            index += 1
            continue
        if block_comment:
            result.append(char)
            if char == "*" and index + 1 < len(text) and text[index + 1] == "/":
                result.append("/")
                index += 2
                block_comment = False
            else:
                index += 1
            continue
        if quote:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            index += 1
            continue
        if char in {'"', "'"}:
            result.append(char)
            quote = char
            index += 1
            continue
        if text.startswith("//", index):
            result.extend(("//",))
            line_comment = True
            index += 2
            continue
        if text.startswith("/*", index):
            result.extend(("/*",))
            block_comment = True
            index += 2
            continue
        if char.isspace():
            end = index + 1
            while end < len(text) and text[end].isspace():
                end += 1
            whitespace = text[index:end]
            if "\n" in whitespace:
                newline_count = min(2, whitespace.count("\n"))
                trailing_indent = whitespace.rsplit("\n", 1)[-1]
                result.append("\n" * newline_count)
                result.append(trailing_indent)
                index = end
                continue
            next_char = text[end] if end < len(text) else ""
            previous_char = result[-1] if result else ""
            remove_space = (
                next_char in operators
                or next_char in punctuation
                or previous_char in operators
                or previous_char in remove_after
            )
            if (
                previous_char in operators
                and next_char in operators
                and previous_char + next_char in risky_operator_pairs
            ):
                remove_space = False
            if remove_space:
                index = end
                continue
            result.append(text[index:end])
            index = end
            continue
        result.append(char)
        index += 1
    return "".join(result)


def compact_parenthesis_spacing(text: str) -> str:
    return compact_code_spacing(text)


def source_task_requires_bug_comments(task_text: str) -> bool:
    normalized = task_text.casefold()
    if any(term.casefold() in normalized for term in SOURCE_BUG_COMMENT_TERMS):
        return True
    return bool(
        re.search(
            r"(?<![a-z])(?:bug|review)(?![a-z])",
            normalized,
        )
    )


def source_task_requires_comments(task_text: str) -> bool:
    if source_task_requires_bug_comments(task_text):
        return True
    normalized = task_text.casefold()
    return bool(
        re.search(
            r"(?:添加|增加|补充|加入|写|保留).{0,8}注释|"
            r"注释(?:说明|标注)",
            normalized,
        )
    )


def text_contains_chinese(text: str) -> bool:
    return bool(re.search(r"[\u3400-\u9fff]", text))


def read_source_text_from_disk(path: Path) -> str:
    return read_text_file(path)


def source_text_digest(text: str) -> str:
    normalized = text.replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def javascript_syntax_error(path: Path) -> str:
    if path.suffix.lower() not in {".js", ".cjs", ".mjs"}:
        return ""
    last_detail = ""
    for attempt in range(2):
        try:
            result = subprocess.run(
                ["node", "--check", str(path)],
                cwd=str(path.parent),
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=HIDDEN_CONSOLE_CREATIONFLAGS,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return f"无法执行 JavaScript 语法检查：{exc}"
        if result.returncode == 0:
            return ""
        detail = (result.stderr or result.stdout).strip().splitlines()
        syntax_line = next(
            (line for line in detail if "SyntaxError" in line),
            "",
        )
        if syntax_line and attempt > 0:
            return syntax_line
        last_detail = (
            syntax_line
            or (detail[-1] if detail else "")
        )
        if not last_detail:
            last_detail = (
                f"node --check 退出码 {result.returncode}"
            )
        if attempt == 0:
            time.sleep(0.6)
    return last_detail


def code_paren_delta(text: str) -> int:
    delta = 0
    quote: str | None = None
    escaped = False
    line_comment = False
    block_comment = False
    index = 0
    while index < len(text):
        char = text[index]
        next_char = text[index + 1] if index + 1 < len(text) else ""
        if line_comment:
            if char == "\n":
                line_comment = False
            index += 1
            continue
        if block_comment:
            if char == "*" and next_char == "/":
                block_comment = False
                index += 2
            else:
                index += 1
            continue
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            index += 1
            continue
        if char in {'"', "'", "`"}:
            quote = char
            index += 1
            continue
        if char == "/" and next_char == "/":
            line_comment = True
            index += 2
            continue
        if char == "/" and next_char == "*":
            block_comment = True
            index += 2
            continue
        if char == "(":
            delta += 1
        elif char == ")":
            delta -= 1
        index += 1
    return delta


def sanitize_generated_javascript(text: str) -> str:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    for index, line in enumerate(lines):
        lines[index] = re.sub(r"\bariaValueMax\b", "value", line)
        lines[index] = re.sub(
            r"\bariaChecked\b",
            "checked",
            lines[index],
        )
    cleaned = "\n".join(lines)
    while lines and code_brace_delta(cleaned) < 0:
        last_nonempty = next(
            (
                index
                for index in range(len(lines) - 1, -1, -1)
                if lines[index].strip()
            ),
            None,
        )
        if last_nonempty is None or not re.fullmatch(
            r"[}\])]+;?",
            lines[last_nonempty].strip(),
        ):
            break
        lines.pop(last_nonempty)
        cleaned = "\n".join(lines)
    while lines and code_paren_delta(cleaned) < 0:
        changed = False
        for index in range(len(lines) - 1, -1, -1):
            stripped = lines[index].strip()
            if not stripped or not re.fullmatch(r"[}\])]+;?", stripped):
                continue
            close = lines[index].rfind(")")
            if close >= 0:
                lines[index] = (
                    lines[index][:close] + lines[index][close + 1 :]
                )
                changed = True
                break
        if not changed:
            break
        cleaned = "\n".join(lines)
    return cleaned


def build_source_audit_text(
    content: TaskContent,
    active_path: Path | None = None,
    active_text: str = "",
) -> str:
    active_resolved = (
        active_path.resolve(strict=False) if active_path is not None else None
    )
    parts: list[str] = []
    for attachment in content.source_attachments:
        attachment_path = (
            content.task.path.parent / attachment.relative_path
        ).resolve(strict=False)
        try:
            source_text = (
                active_text
                if active_resolved is not None
                and attachment_path == active_resolved
                and active_text
                else read_source_text_from_disk(attachment_path)
            )
        except OSError:
            continue
        parts.append(
            f"--- {attachment.relative_path} ---\n{source_text}"
        )
    return "\n\n".join(parts)


def editor_source_diff(source_text: str, editor_text: str) -> str:
    source_lines = source_text.replace("\r\n", "\n").splitlines()
    editor_lines = editor_text.replace("\r\n", "\n").splitlines()
    if source_lines == editor_lines:
        return "No unsaved difference between the source attachment and editor."
    lines = list(
        unified_diff(
            source_lines,
            editor_lines,
            fromfile="source_attachment",
            tofile="current_editor",
            n=2,
            lineterm="",
        )
    )
    if len(lines) > 160:
        lines = lines[:160] + ["... diff truncated ..."]
    return "\n".join(lines)


def map_source_line_to_editor(
    source_lines: list[str],
    editor_lines: list[str],
    source_line_number: int,
) -> int | None:
    matcher = SequenceMatcher(
        None,
        source_lines,
        editor_lines,
        autojunk=False,
    )
    for tag, source_start, source_end, editor_start, editor_end in matcher.get_opcodes():
        if source_start < source_line_number <= source_end:
            if tag == "equal":
                offset = source_line_number - source_start - 1
                return editor_start + offset + 1
            if editor_start < editor_end:
                return editor_start + 1
    return None


def current_source_validation_line(
    original_text: str,
    current_text: str,
    source_line_number: int,
) -> tuple[int, str] | None:
    original_lines = original_text.replace("\r\n", "\n").splitlines()
    current_lines = current_text.replace("\r\n", "\n").splitlines()
    mapped_line = map_source_line_to_editor(
        original_lines,
        current_lines,
        source_line_number,
    )
    if mapped_line is None or not 1 <= mapped_line <= len(current_lines):
        return None
    return mapped_line, current_lines[mapped_line - 1]


def map_editor_line_to_source(
    original_text: str,
    current_text: str,
    editor_line_number: int,
) -> int | None:
    original_lines = original_text.replace("\r\n", "\n").splitlines()
    current_lines = current_text.replace("\r\n", "\n").splitlines()
    if not 1 <= editor_line_number <= len(current_lines):
        return None
    matcher = SequenceMatcher(
        None,
        original_lines,
        current_lines,
        autojunk=False,
    )
    for tag, source_start, source_end, editor_start, editor_end in matcher.get_opcodes():
        if not editor_start < editor_line_number <= editor_end:
            continue
        if tag == "equal":
            offset = editor_line_number - editor_start - 1
            return source_start + offset + 1
        return max(1, min(len(original_lines), source_start + 1))
    return None


def resolve_source_edit_target(
    original_text: str,
    current_text: str,
    requested_line: int,
    current_line_hint: int,
    old_text: str = "",
    replacement: str = "",
) -> tuple[int, str, int | None] | None:
    original_lines = original_text.replace("\r\n", "\n").splitlines()
    current_lines = current_text.replace("\r\n", "\n").splitlines()
    candidates: list[tuple[int, int | None, str]] = []

    def add_candidate(line_number: int, editor_line: int | None, origin: str) -> None:
        if not 1 <= line_number <= len(original_lines):
            return
        if editor_line is not None and not 1 <= editor_line <= len(current_lines):
            editor_line = None
        item = (line_number, editor_line, origin)
        if item not in candidates:
            candidates.append(item)

    if 1 <= requested_line <= len(original_lines):
        mapped_editor = (
            map_source_line_to_editor(
                original_lines,
                current_lines,
                requested_line,
            )
            if current_lines
            else None
        )
        add_candidate(requested_line, mapped_editor, "original")

    if current_lines and 1 <= requested_line <= len(current_lines):
        mapped_original = map_editor_line_to_source(
            original_text,
            current_text,
            requested_line,
        )
        if mapped_original is not None:
            add_candidate(mapped_original, requested_line, "current")

    if current_lines and 1 <= current_line_hint <= len(current_lines):
        mapped_original = map_editor_line_to_source(
            original_text,
            current_text,
            current_line_hint,
        )
        if mapped_original is not None:
            add_candidate(mapped_original, current_line_hint, "caret")

    if not candidates:
        return None

    def compact(value: str) -> str:
        return re.sub(r"\s+", "", value)

    old_compact = compact(old_text)
    replacement_compact = compact(replacement)

    def score(candidate: tuple[int, int | None, str]) -> int:
        line_number, editor_line, origin = candidate
        source_compact = compact(original_lines[line_number - 1])
        current_compact = (
            compact(current_lines[editor_line - 1])
            if editor_line is not None
            else ""
        )
        value = 0
        if not old_compact and not replacement_compact and origin == "original":
            value += 5
        if old_compact:
            if old_compact in source_compact:
                value += 8
            if old_compact in current_compact:
                value += 4
        if replacement_compact:
            if replacement_compact in current_compact:
                value += 6
            if replacement_compact in source_compact:
                value += 2
        if origin == "current":
            value += 3
        elif origin == "caret":
            value += 1
        if editor_line is not None:
            value += 1
        return value

    line_number, editor_target, _origin = max(candidates, key=score)
    return line_number, original_lines[line_number - 1], editor_target


def plan_item_source_lines(item_text: str) -> set[int]:
    lines: set[int] = set()
    matches: list[tuple[int, int]] = []
    for match in re.finditer(
        r"(?:第\s*)?(\d{1,4})(?:\s*[-–—]\s*(\d{1,4}))?\s*行",
        item_text,
    ):
        matches.append((int(match.group(1)), int(match.group(2) or match.group(1))))
    for match in re.finditer(r"\bline\s*(\d{1,4})\b", item_text, flags=re.IGNORECASE):
        value = int(match.group(1))
        matches.append((value, value))
    for match in re.finditer(r"\|\s*(\d{1,4})\s*\|", item_text):
        value = int(match.group(1))
        matches.append((value, value))
    for start, end in matches:
        if end < start or end - start > 200:
            continue
        lines.update(range(start, end + 1))
    return lines


def locate_editor_target_line(
    editor_lines: list[str],
    source_line: str,
    desired_line: str,
    expected_line_number: int,
) -> tuple[int, bool] | None:
    search_start = max(0, expected_line_number - 35)
    search_end = min(len(editor_lines), expected_line_number + 35)

    def nearest(matches: list[int]) -> int | None:
        if not matches:
            return None
        return min(
            matches,
            key=lambda line_number: abs(line_number - expected_line_number),
        )

    def equivalent(actual: str, expected: str) -> bool:
        if actual.rstrip() == expected.rstrip():
            return True
        actual_compact = re.sub(r"\s+", "", actual)
        expected_compact = re.sub(r"\s+", "", expected)
        return bool(actual_compact) and actual_compact == expected_compact

    desired_matches = [
        index + 1
        for index in range(search_start, search_end)
        if equivalent(editor_lines[index], desired_line)
    ]
    desired_match = nearest(desired_matches)
    if desired_match is not None:
        return desired_match, True

    source_matches = [
        index + 1
        for index in range(search_start, search_end)
        if equivalent(editor_lines[index], source_line)
    ]
    source_match = nearest(source_matches)
    if source_match is not None:
        return source_match, False
    return None


def normalize_visual_code_lines(text: str) -> list[str]:
    lines: list[str] = []
    for line in text.replace("\r\n", "\n").splitlines():
        cleaned = re.sub(r"^\s*\d+\s*(?:\||:)\s?", "", line)
        lines.append(cleaned)
    return lines


def normalize_source_comment(
    comment: str,
    source_path: str,
    force_chinese: bool = False,
    bug_label: bool = False,
) -> str:
    text = " ".join(comment.replace("\r", " ").replace("\n", " ").split())
    if not text:
        return ""
    marker_match = re.match(r"^(//|#|--|/\*|<!--|;)\s*", text)
    if marker_match:
        rest = text[marker_match.end() :]
        if force_chinese and bug_label:
            rest = re.sub(
                r"^(bug|defect|fix):\s*",
                "缺陷:",
                rest,
                flags=re.I,
            )
        rest = re.sub(
            r"^(bug|defect|fix|缺陷|修复):\s*",
            lambda match: (
                "缺陷:"
                if force_chinese
                and bug_label
                and match.group(1).casefold() in {"bug", "defect", "fix"}
                else match.group(1) + ":"
            ),
            rest,
            flags=re.I,
        )
        return marker_match.group(1) + rest
    body = (
        text
        if re.match(r"^(?:bug|defect|fix|缺陷|修复)\b", text, re.I)
        else f"{'缺陷:' if bug_label else ('说明:' if force_chinese else 'BUG:')}{text}"
    )
    suffix = Path(source_path).suffix.casefold()
    if suffix in {".py", ".ps1", ".sh", ".rb", ".yaml", ".yml", ".toml"}:
        return f"#{body}"
    if suffix in {".sql", ".lua"}:
        return f"--{body}"
    if suffix == ".html":
        return f"<!--{body}-->"
    if suffix in {".css", ".scss", ".sass"}:
        return f"/*{body}*/"
    return f"//{body}"


def fallback_source_comment(plan_item: str) -> str:
    text = re.sub(
        r"^第\s*\d+(?:\s*[-–—]\s*\d+)?\s*行\s*[:：]?\s*",
        "",
        plan_item,
    )
    text = re.sub(r"^[^|]+\|\s*\d+\s*\|\s*", "", text)
    if "`" in text:
        after_code = text.rsplit("`", 1)[-1].strip(" ，,。.;；")
        if after_code and text_contains_chinese(after_code):
            text = after_code
    text = re.sub(r"^(?:使|以便|用于)\s*", "", text)
    text = text.strip(" ，,。.;；")
    if not text:
        return ""
    return text[:80]


def locate_source_fragment(
    source_line: str,
    old_text: str,
    column_start: int,
) -> tuple[int, int] | None:
    if not source_line or not old_text or "\n" in old_text or "\r" in old_text:
        return None
    wanted_index = max(0, int(column_start) - 1)
    candidates: list[tuple[int, int]] = []
    exact_start = source_line.find(old_text)
    while exact_start >= 0:
        candidates.append((exact_start, len(old_text)))
        exact_start = source_line.find(old_text, exact_start + 1)

    stripped = old_text.strip()
    if stripped and stripped != old_text:
        stripped_start = source_line.find(stripped)
        while stripped_start >= 0:
            candidates.append((stripped_start, len(stripped)))
            stripped_start = source_line.find(stripped, stripped_start + 1)

    if not candidates and stripped:
        compact = re.sub(r"\s+", "", stripped)
        if compact:
            pattern = r"\s*".join(re.escape(char) for char in compact)
            for match in re.finditer(pattern, source_line):
                if match.end() > match.start():
                    candidates.append((match.start(), match.end() - match.start()))

    if not candidates:
        return None
    return min(candidates, key=lambda item: abs(item[0] - wanted_index))


def infer_replace_delete_count(
    decision: ModelDecision,
    content: TaskContent,
) -> int:
    action = decision.action
    explicit = int(action.number("delete_count", 0))
    if explicit > 0:
        return explicit
    old_text = action.text("old_text")
    if old_text:
        return len(old_text)
    sources = content.source_attachments
    if not sources:
        return 0

    source = sources[0]
    path_hint = action.text("file_path").replace("/", "\\").casefold()
    if path_hint:
        source = next(
            (
                attachment
                for attachment in sources
                if path_hint.endswith(attachment.relative_path.replace("/", "\\").casefold())
                or attachment.relative_path.replace("/", "\\").casefold().endswith(path_hint)
            ),
            source,
        )

    line_number = int(action.number("line_number", 0))
    if line_number <= 0:
        match = re.search(
            r"(?:第\s*(\d+)\s*行|\bline\s*(\d+)\b)",
            decision.thought,
            flags=re.IGNORECASE,
        )
        if match:
            line_number = int(match.group(1) or match.group(2))
    if line_number <= 0:
        return 0
    lines = source.text.replace("\r\n", "\n").splitlines()
    if line_number > len(lines):
        return 0
    return len(lines[line_number - 1])


def resolve_source_line(
    decision: ModelDecision,
    content: TaskContent,
) -> tuple[str, int, str] | None:
    action = decision.action
    sources = content.source_attachments
    if not sources:
        return None
    source = sources[0]
    path_hint = action.text("file_path").replace("/", "\\").casefold()
    if path_hint:
        source = next(
            (
                attachment
                for attachment in sources
                if path_hint.endswith(attachment.relative_path.replace("/", "\\").casefold())
                or attachment.relative_path.replace("/", "\\").casefold().endswith(path_hint)
            ),
            source,
        )
    line_number = int(action.number("line_number", 0))
    if line_number <= 0:
        match = re.search(
            r"(?:第\s*(\d+)\s*行|\bline\s*(\d+)\b)",
            decision.thought,
            flags=re.IGNORECASE,
        )
        if match:
            line_number = int(match.group(1) or match.group(2))
    if line_number <= 0:
        return None
    lines = source.text.replace("\r\n", "\n").splitlines()
    if line_number > len(lines):
        return None
    return source.relative_path, line_number, lines[line_number - 1]


def backup_source_attachments(content: TaskContent, run_id: str) -> Path | None:
    if not content.source_attachments:
        return None
    root = local_data_dir() / "backups" / run_id
    root.mkdir(parents=True, exist_ok=True)
    for attachment in content.source_attachments:
        source = content.task.path.parent / attachment.relative_path
        destination = root / attachment.relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    return root


class PauseController:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._paused = False
        self._resume_serial = 0

    def toggle(self) -> bool:
        with self._condition:
            was_paused = self._paused
            self._paused = not self._paused
            if was_paused and not self._paused:
                self._resume_serial += 1
            self._condition.notify_all()
            return self._paused

    def pause(self) -> None:
        with self._condition:
            self._paused = True

    def is_paused(self) -> bool:
        with self._condition:
            return self._paused

    @property
    def resume_serial(self) -> int:
        with self._condition:
            return self._resume_serial

    def wait(self, stop_event: threading.Event) -> None:
        with self._condition:
            while self._paused:
                if stop_event.is_set():
                    raise AgentStopped()
                self._condition.wait(timeout=0.1)
        if stop_event.is_set():
            raise AgentStopped()


class HumanIdleMotion:
    def __init__(
        self,
        keyboard: WindowsInput,
        stop_event: threading.Event,
        pause_controller: PauseController,
        rng: random.Random,
    ) -> None:
        self.keyboard = keyboard
        self.stop_event = stop_event
        self.pause_controller = pause_controller
        self.rng = rng
        self.anchor = get_cursor_position()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self.stop_event.is_set() and not self._stop_event.is_set():
            rest = self.rng.uniform(2.2, 6.8)
            if self.rng.random() < 0.42:
                rest += self.rng.uniform(2.5, 7.5)
            if self._stop_event.wait(rest):
                return
            if self.stop_event.is_set():
                return
            if self.pause_controller.is_paused():
                continue
            burst_size = self.rng.randint(2, 5)
            for _ in range(burst_size):
                if self.stop_event.is_set() or self._stop_event.is_set():
                    return
                if self.pause_controller.is_paused():
                    break
                target_x = self.anchor[0] + self.rng.randint(-18, 18)
                target_y = self.anchor[1] + self.rng.randint(-13, 13)
                self.keyboard.move_to(target_x, target_y)
                gap = self.rng.uniform(0.08, 0.42)
                if self.rng.random() < 0.12:
                    gap += self.rng.uniform(0.35, 0.9)
                if self._stop_event.wait(gap):
                    return

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=1.0)


class SourceLinePacer:
    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self._lines_since_rest = 0
        self._line_limit = self.rng.randint(3, 5)
        self._pending_rest: tuple[int, float] | None = None

    def mark_line(self) -> None:
        self._lines_since_rest += 1
        if self._lines_since_rest < self._line_limit:
            return
        delay = self.rng.uniform(10.0, 20.0)
        self._pending_rest = (self._line_limit, delay)
        self._lines_since_rest = 0
        self._line_limit = self.rng.randint(3, 5)

    def take_due_rest(self) -> tuple[int, float] | None:
        pending = self._pending_rest
        self._pending_rest = None
        return pending


class VSCodeAutomationSettings:
    SETTINGS = {
        "editor.autoClosingBrackets": "never",
        "editor.autoClosingQuotes": "never",
        "editor.acceptSuggestionOnEnter": "off",
        "editor.quickSuggestions": {
            "other": False,
            "comments": False,
            "strings": False,
        },
        "editor.suggestOnTriggerCharacters": False,
        "editor.inlineSuggest.enabled": False,
        "editor.parameterHints.enabled": False,
        "editor.tabCompletion": "off",
    }

    def __init__(self, workspace_root: Path | None) -> None:
        self.workspace_root = workspace_root
        self.settings_path = (
            workspace_root / ".vscode" / "settings.json"
            if workspace_root is not None
            else None
        )
        self.original_text: str | None = None
        self.applied = False

    def apply(self) -> bool:
        if self.settings_path is None:
            return False
        parent = self.settings_path.parent
        try:
            if self.settings_path.exists():
                self.original_text = self.settings_path.read_text(encoding="utf-8")
                payload = json.loads(self.original_text)
                if not isinstance(payload, dict):
                    return False
            else:
                payload = {}
                self.original_text = None
            payload.update(self.SETTINGS)
            parent.mkdir(parents=True, exist_ok=True)
            self.settings_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            self.applied = True
            return True
        except (OSError, json.JSONDecodeError):
            return False

    def restore(self) -> None:
        if not self.applied or self.settings_path is None:
            return
        try:
            if self.original_text is None:
                self.settings_path.unlink(missing_ok=True)
                parent = self.settings_path.parent
                if parent.exists() and not any(parent.iterdir()):
                    parent.rmdir()
            else:
                self.settings_path.write_text(
                    self.original_text,
                    encoding="utf-8",
                )
        except OSError:
            pass
        finally:
            self.applied = False


def action_summary(decision: ModelDecision) -> str:
    action = decision.action
    kind = action.type
    if kind in {"click", "double_click", "right_click", "move"}:
        return f"{kind} ({round(action.number('x'))}, {round(action.number('y'))})"
    if kind == "drag":
        return (
            f"drag ({round(action.number('x'))}, {round(action.number('y'))}) -> "
            f"({round(action.number('x2'))}, {round(action.number('y2'))})"
        )
    if kind == "type":
        text = action.text("text").replace("\n", "\\n")
        return f"type {text[:48]!r}"
    if kind == "replace_line":
        text = action.text("text").replace("\n", "\\n")
        return f"replace_line {text[:48]!r}"
    if kind == "replace_range":
        text = action.text("text").replace("\n", "\\n")
        return f"replace_range col={round(action.number('column_start'))} {text[:36]!r}"
    if kind == "press":
        return f"press {action.text('keys')}"
    if kind == "repeat":
        return f"repeat {action.text('keys')} x{round(action.number('count', 1))}"
    if kind == "scroll":
        return f"scroll {round(action.number('amount'))}"
    if kind == "wait":
        return f"wait {action.number('seconds', 0.8):.1f}s"
    if kind == "finish":
        return "finish"
    if kind == "ask_user":
        return "ask_user"
    return kind


def action_signature(decision: ModelDecision) -> str:
    action = decision.action
    if action.type in {"click", "double_click", "right_click", "move"}:
        return f"{action.type}:{round(action.number('x'))}:{round(action.number('y'))}"
    if action.type == "drag":
        return (
            f"drag:{round(action.number('x'))}:{round(action.number('y'))}:"
            f"{round(action.number('x2'))}:{round(action.number('y2'))}"
        )
    if action.type == "type":
        return f"type:{action.text('text')}"
    if action.type == "replace_line":
        return f"replace_line:{action.text('text')}"
    if action.type == "replace_range":
        return (
            f"replace_range:{round(action.number('line_number'))}:"
            f"{round(action.number('column_start'))}:{action.text('text')}"
        )
    if action.type == "press":
        return f"press:{action.text('keys').lower()}"
    if action.type == "repeat":
        return f"repeat:{action.text('keys').lower()}:{round(action.number('count', 1))}"
    if action.type == "scroll":
        return f"scroll:{round(action.number('x'))}:{round(action.number('y'))}:{round(action.number('amount'))}"
    return action.type


class DesktopAgentRunner:
    def __init__(
        self,
        task_path: Path,
        config: AppConfig,
        api_key: str,
        dry_run: bool,
        event_queue: queue.Queue[AgentEvent],
    ) -> None:
        self.task_path = task_path
        self.config = config
        self.api_key = api_key
        self.dry_run = dry_run
        self.events = event_queue
        self.stop_event = threading.Event()
        self.pause_controller = PauseController()
        self.thread: threading.Thread | None = None
        self._log_file: Path | None = None
        self._handle: Any = None
        self._rng = random.Random()
        self._source_line_pacer = SourceLinePacer(self._rng)
        self._mutation_in_progress = False
        self._pause_after_mutation = False

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def toggle_pause(self) -> bool | str:
        if self._pause_after_mutation:
            self._pause_after_mutation = False
            return False
        if self._mutation_in_progress and not self.pause_controller.is_paused():
            self._pause_after_mutation = True
            return "pending"
        return self.pause_controller.toggle()

    def _emit(self, kind: str, **payload: Any) -> None:
        self.events.put(AgentEvent(kind, payload))
        message = payload.get("message")
        if self._handle and message:
            timestamp = datetime.now().strftime("%H:%M:%S")
            self._handle.write(f"[{timestamp}] {message}\n")
            self._handle.flush()

    def _check_stopped(self) -> None:
        if self.stop_event.is_set():
            raise AgentStopped()

    def _wait_if_paused(self) -> None:
        self.pause_controller.wait(self.stop_event)

    def _wait_source_line_rest_if_due(self) -> None:
        due = self._source_line_pacer.take_due_rest()
        if due is None:
            return
        line_count, delay = due
        self._emit(
            "log",
            message=(
                f"已连续输入 {line_count} 行源码，"
                f"休息 {delay:.1f} 秒后继续。"
            ),
        )
        self.stop_event.wait(delay)
        self._check_stopped()

    def _execute(
        self,
        decision: ModelDecision,
        frame: ScreenFrame,
        keyboard: WindowsInput,
        source_mode: bool,
    ) -> bool:
        action = decision.action
        self._check_stopped()
        action_resume_serial = self.pause_controller.resume_serial

        def wait_action_pause() -> None:
            if self._mutation_in_progress:
                if self.stop_event.is_set():
                    raise AgentStopped()
                return
            self._wait_if_paused()
            if self.pause_controller.resume_serial != action_resume_serial:
                raise PauseInterrupted()

        wait_action_pause()
        if self.dry_run:
            self._emit(
                "log",
                step=action_summary(decision),
                message=f"预演：{action_summary(decision)}",
            )
            time.sleep(0.35)
            return False

        comment_inserted = False
        if action.type == "move":
            keyboard.move_to(*frame.map_point(action.number("x"), action.number("y")))
        elif action.type in {"click", "double_click", "right_click"}:
            keyboard.click(
                *frame.map_point(action.number("x"), action.number("y")),
                button="right" if action.type == "right_click" else "left",
                double=action.type == "double_click",
            )
        elif action.type == "drag":
            keyboard.drag(
                frame.map_point(action.number("x"), action.number("y")),
                frame.map_point(action.number("x2"), action.number("y2")),
                button=action.text("button", "left"),
            )
        elif action.type == "type":
            text = action.text("text")
            if not text:
                raise ValueError("模型要求输入文本，但文本为空。")
            if source_mode:
                text = normalize_code_edit_text(text)
            keyboard.type_text(text, pause_callback=wait_action_pause)
        elif action.type == "replace_line":
            text = action.text("text")
            if not text:
                raise ValueError("模型要求替换当前行，但文本为空。")
            if source_mode:
                text = normalize_code_edit_text(text)
            delete_count = int(action.number("delete_count", 0))
            if delete_count <= 0:
                old_text = action.text("old_text")
                delete_count = len(old_text)
            if delete_count <= 0:
                raise ValueError("替换当前行时必须提供原行内容或删除字符数。")
            caret = detect_editor_caret()
            current_column = caret.column if caret and caret.column else 0
            line_length = len(action.text("old_text"))
            keyboard.replace_current_line(
                text,
                delete_count,
                line_length,
                current_column,
                pause_callback=wait_action_pause,
            )
        elif action.type == "replace_range":
            text = action.text("text")
            if not text:
                raise ValueError("模型要求范围替换，但替换文本为空。")
            if source_mode:
                text = normalize_code_edit_text(text)
            align_delta = int(action.number("caret_align_delta", 0))
            target_editor_line = int(action.number("editor_line_number", 0))
            if align_delta:
                keyboard.press_repeat(
                    "down" if align_delta > 0 else "up",
                    abs(align_delta),
                    pause_callback=wait_action_pause,
                )
                time.sleep(self._rng.uniform(0.08, 0.20))
            caret = detect_editor_caret()
            if (
                target_editor_line > 0
                and caret is not None
                and caret.line is not None
                and caret.line != target_editor_line
            ):
                raise ValueError(
                    "方向键校准后光标不在目标行："
                    f"目标第 {target_editor_line} 行，实际第 {caret.line} 行。"
                )
            current_column = int(action.number("current_column", 0))
            if caret and caret.column:
                current_column = caret.column
            keyboard.replace_column_range(
                int(action.number("column_start", 1)),
                int(action.number("delete_count", 0)),
                text,
                current_column,
                old_text=(
                    ""
                    if action.raw.get("replace_whole_fragment")
                    else action.text("old_text")
                ),
                pause_callback=wait_action_pause,
            )
            comment = ""
            if comment and bool(action.raw.get("insert_comment")):
                caret_after_edit = detect_editor_caret()
                after_column = (
                    caret_after_edit.column
                    if caret_after_edit and caret_after_edit.column
                    else int(action.number("column_start", 1)) + len(text)
                )
                keyboard.insert_comment_above(
                    comment,
                    after_column,
                    pause_callback=wait_action_pause,
                )
                comment_inserted = True
        elif action.type == "press":
            keys = action.text("keys")
            if not keys:
                raise ValueError("模型要求按键，但没有指定按键组合。")
            keyboard.press_combo(keys)
        elif action.type == "repeat":
            keys = action.text("keys")
            if not keys:
                raise ValueError("模型要求重复按键，但没有指定按键。")
            keyboard.press_repeat(
                keys,
                int(action.number("count", 1)),
                pause_callback=wait_action_pause,
            )
        elif action.type == "scroll":
            keyboard.scroll(
                *frame.map_point(action.number("x"), action.number("y")),
                int(action.number("amount")),
            )
        elif action.type == "wait":
            remaining = max(0.15, min(12.0, action.number("seconds", 0.8)))
            while remaining > 0:
                wait_action_pause()
                interval = min(0.1, remaining)
                self.stop_event.wait(interval)
                remaining -= interval
        else:
            raise ValueError(f"无法执行动作：{action.type}")
        return comment_inserted

    def _apply_structured_source_edits(
        self,
        content: TaskContent,
        plan: Any,
        keyboard: WindowsInput,
        frame: ScreenFrame,
        client: ModelClient | None = None,
    ) -> tuple[int, list[str]]:
        if not plan.edits and client is None:
            return 0, []
        applied = 0
        errors: list[str] = []

        def iter_structured_edits():
            if client is None:
                yield from enumerate(plan.edits, start=1)
                return
            max_dynamic_edits = max(1, len(plan.planned_edits) + 4)
            for _attempt in range(max_dynamic_edits):
                self._wait_if_paused()
                if not plan.pending_edits():
                    return
                next_edit = client.create_next_source_edit(
                    content,
                    current_source_snapshot(content),
                    plan,
                )
                if next_edit is None:
                    return
                plan_item, edit = next_edit
                if edit is None:
                    plan.completed_indices.add(plan_item)
                    self._emit(
                        "log",
                        message=(
                            f"清单 {plan_item} 已由当前源码满足，"
                            "跳过重复修改。"
                        ),
                    )
                    continue
                yield plan_item, edit

        for index, edit in iter_structured_edits():
            self._wait_if_paused()
            attachment = next(
                (
                    item
                    for item in content.source_attachments
                    if item.relative_path.replace("/", "\\").casefold()
                    == edit.file_path.replace("/", "\\").casefold()
                ),
                None,
            )
            if attachment is None:
                errors.append(f"第 {index} 项找不到源码文件：{edit.file_path}")
                break

            original_lines = attachment.text.replace("\r\n", "\n").splitlines()
            line_number = edit.line_number
            old_text = edit.old_text.strip()
            source_line = (
                original_lines[line_number - 1]
                if 1 <= line_number <= len(original_lines)
                else ""
            )
            section_bounds = structured_todo_replacement_bounds(
                original_lines,
                line_number,
                old_text,
            )
            use_todo_section = section_bounds is not None
            if use_todo_section and section_bounds is not None:
                line_number = section_bounds[0]
                source_line = original_lines[line_number - 1]
                old_text = source_line.strip()
                fragment_start = 0
                delete_count = 0
            else:
                if not source_line or old_text not in source_line:
                    candidates = [
                        candidate
                        for candidate, line in enumerate(
                            original_lines,
                            start=1,
                        )
                        if old_text in line
                    ]
                    if not candidates:
                        errors.append(
                            f"第 {index} 项原文不存在：{old_text}"
                        )
                        break
                    line_number = min(
                        candidates,
                        key=lambda candidate: abs(candidate - edit.line_number),
                    )
                    source_line = original_lines[line_number - 1]
                located = locate_source_fragment(source_line, old_text, 1)
                if located is None:
                    errors.append(f"第 {index} 项无法定位原片段：{old_text}")
                    break
                fragment_start, delete_count = located
            source_path = content.task.path.parent / attachment.relative_path
            replacement = compact_code_spacing(
                humanize_structured_code(
                    normalize_code_edit_text(edit.text)
                )
            )
            if source_path.suffix.lower() in {
                ".js",
                ".jsx",
                ".ts",
                ".tsx",
            }:
                replacement = sanitize_generated_javascript(replacement)
            if source_path.suffix.lower() in {
                ".js",
                ".jsx",
                ".ts",
                ".tsx",
                ".java",
                ".c",
                ".cc",
                ".cpp",
                ".h",
                ".hpp",
                ".cs",
                ".go",
                ".php",
            }:
                indent_width = (
                    4
                    if source_path.suffix.lower()
                    in {".java", ".c", ".cc", ".cpp", ".h", ".hpp", ".cs"}
                    else 2
                )
                replacement = normalize_structured_indentation(
                    replacement,
                    source_line[:fragment_start],
                    indent_width=indent_width,
                )
            if use_todo_section and section_bounds is not None:
                replacement = replacement_inside_todo_section(
                    original_lines,
                    section_bounds[0],
                    replacement,
                )
                block_end_line = None
            else:
                block_end_line = structured_block_end_line(
                    original_lines,
                    line_number,
                    source_line,
                    replacement,
                )
            replacement_lines = replacement.splitlines()
            source_line_is_unique = (
                sum(
                    1
                    for original_line in original_lines
                    if original_line.strip() == source_line.strip()
                )
                == 1
            )
            desired_line = (
                replacement
                if use_todo_section
                else (
                    source_line[:fragment_start]
                    + replacement
                    + source_line[fragment_start + delete_count :]
                )
            )

            if not self._ensure_structured_source_file(source_path, keyboard):
                errors.append(
                    f"第 {index} 项无法切换到目标源码文件：{source_path}"
                )
                break
            try:
                current_text = read_text_file(source_path)
            except OSError as exc:
                errors.append(f"第 {index} 项无法读取当前源码：{exc}")
                break
            normalized_current_text = current_text.replace("\r\n", "\n")
            normalized_desired_line = desired_line.replace("\r\n", "\n")
            if (
                normalized_desired_line
                and contains_human_code_block(
                    normalized_current_text,
                    replacement,
                )
            ):
                plan.completed_indices.add(index)
                self._emit(
                    "log",
                    message=f"结构化清单 {index} 已经是目标内容，跳过重复修改。",
                )
                continue
            current_lines = normalized_current_text.splitlines()
            editor_target_line = map_source_line_to_editor(
                original_lines,
                current_lines,
                line_number,
            )
            if "\n" not in replacement:
                detected = locate_editor_target_line(
                    current_lines,
                    source_line,
                    desired_line,
                    editor_target_line or line_number,
                )
                if detected:
                    editor_target_line = detected[0]
            if editor_target_line is None:
                errors.append(f"第 {index} 项无法映射当前编辑器行。")
                break
            editor_section_start = None
            editor_section_end = None
            if use_todo_section and section_bounds is not None:
                editor_section_start = map_source_line_to_editor(
                    original_lines,
                    current_lines,
                    section_bounds[0],
                )
                editor_section_end = map_source_line_to_editor(
                    original_lines,
                    current_lines,
                    section_bounds[1],
                )
            editor_block_end_line = (
                map_source_line_to_editor(
                    original_lines,
                    current_lines,
                    block_end_line,
                )
                if block_end_line is not None
                else None
            )
            self._mutation_in_progress = True
            try:
                try:
                    self._wait_source_line_rest_if_due()
                    if not self._ensure_structured_input_focus(
                        keyboard,
                        source_path,
                    ):
                        raise ValueError(
                            "开始源码输入前无法聚焦目标文件。"
                        )
                    if (
                        editor_section_start is not None
                        and editor_section_end is not None
                        and editor_section_start == editor_target_line
                    ):
                        self._replace_todo_section(
                            keyboard,
                            source_path,
                            editor_section_start,
                            editor_section_end,
                            replacement,
                        )
                    elif (
                        editor_block_end_line is not None
                        and editor_block_end_line >= editor_target_line
                    ):
                        self._replace_structured_block(
                            keyboard,
                            source_path,
                            editor_target_line,
                            editor_block_end_line,
                            replacement,
                        )
                    else:
                        caret = self._position_editor_at_line(
                            keyboard,
                            editor_target_line,
                            fragment_start + 1,
                        )
                        if (
                            caret is None
                            or caret.line != editor_target_line
                            or not caret.column
                        ):
                            actual_line = (
                                caret.line
                                if caret is not None
                                else None
                            )
                            raise ValueError(
                                "光标未稳定在目标行："
                                f"目标 {editor_target_line}，"
                                f"实际 {actual_line}。"
                            )
                        comment = ""
                        raw = {
                            "type": "replace_range",
                            "line_number": line_number,
                            "editor_line_number": editor_target_line,
                            "column_start": fragment_start + 1,
                            "delete_count": delete_count,
                            "old_text": source_line[
                                fragment_start : fragment_start + delete_count
                            ],
                            "text": replacement_lines[0].strip(),
                            "full_text": replacement,
                            "replace_whole_fragment": True,
                            "comment": "",
                            "insert_comment": False,
                            "caret_align_delta": 0,
                            "current_column": caret.column,
                            "plan_item": index,
                            "plan_complete": True,
                            "source_edit_key": (
                                f"{attachment.relative_path.casefold()}:"
                                f"{line_number}:"
                                f"{source_line[fragment_start:fragment_start + delete_count]}:"
                                f"{replacement}"
                            ),
                        }
                        decision = ModelDecision(
                            thought=f"结构化清单第 {index} 项",
                            action=Action("replace_range", raw),
                        )
                        keyboard.press_combo("esc")
                        self._execute(
                            decision,
                            frame,
                            keyboard,
                            True,
                        )
                        if replacement_lines[0].strip():
                            self._source_line_pacer.mark_line()
                        self._type_structured_remainder(
                            keyboard,
                            replacement,
                            source_path,
                        )
                except (AgentStopped, PauseInterrupted):
                    raise
                except Exception as exc:
                    errors.append(f"第 {index} 项执行失败：{exc}")
                    break
            finally:
                self._mutation_in_progress = False
            self.stop_event.wait(0.15)
            editor_title = foreground_window_title().casefold()
            if "notepad3" in editor_title:
                save_button = foreground_notepad3_save_button()
                if save_button is None:
                    errors.append(f"第 {index} 项修改后找不到保存按钮。")
                    break
                keyboard.click(*save_button)
                self.stop_event.wait(0.35)
            elif "visual studio code" in editor_title:
                keyboard.press_combo("ctrl+s")
                self.stop_event.wait(0.45)
            else:
                errors.append(
                    f"第 {index} 项修改后编辑器不是支持的源码编辑器，无法自动保存。"
                )
                break
            try:
                saved_text = read_text_file(source_path).replace(
                    "\r\n",
                    "\n",
                )
            except OSError as exc:
                errors.append(f"第 {index} 项保存后无法读取源码：{exc}")
                break
            extra_close = extra_closing_line_after_block(
                saved_text,
                replacement,
            )
            completion = completed_closing_line_after_block(
                saved_text,
                replacement,
            )
            if completion is not None:
                completed_text, _completed_line = completion
                replacement = normalize_code_edit_text(completed_text)
                replacement_lines = replacement.splitlines()
                self._emit(
                    "log",
                    message=(
                        f"结构化清单 {index} 采用编辑器自动补全的闭合括号，"
                        "并已确认括号配平。"
                    ),
                )
                extra_close = None
            if extra_close is not None:
                extra_line_index, expected_end_index = extra_close
                down_count = extra_line_index - expected_end_index
                if 1 <= down_count <= 3:
                    self._mutation_in_progress = True
                    try:
                        keyboard.press_repeat(
                            "down",
                            down_count,
                            pause_callback=self._check_stopped,
                        )
                        self.stop_event.wait(0.12)
                        keyboard.press_combo("home")
                        keyboard.press_combo("home")
                        keyboard.press_combo("shift+end")
                        keyboard.press_combo("backspace")
                        keyboard.press_combo("backspace")
                        editor_title = foreground_window_title().casefold()
                        if "notepad3" in editor_title:
                            save_button = foreground_notepad3_save_button()
                            if save_button is None:
                                raise ValueError("找不到保存按钮。")
                            keyboard.click(*save_button)
                        elif "visual studio code" in editor_title:
                            keyboard.press_combo("ctrl+s")
                        else:
                            raise ValueError("编辑器已失去焦点。")
                        self.stop_event.wait(0.35)
                        saved_text = read_text_file(source_path).replace(
                            "\r\n",
                            "\n",
                        )
                    except Exception as exc:
                        errors.append(
                            f"第 {index} 项清理多余右括号失败：{exc}"
                        )
                        break
                    finally:
                        self._mutation_in_progress = False
            syntax_error = javascript_syntax_error(source_path)
            if syntax_error:
                errors.append(
                    f"第 {index} 项保存后 JavaScript 语法错误：{syntax_error}"
                )
                break
            drift = structured_line_mismatches(
                saved_text,
                replacement,
                editor_target_line,
            )
            similarity = human_code_block_similarity(
                saved_text,
                replacement,
            )
            if drift and similarity < 0.985:
                self._mutation_in_progress = True
                try:
                    self._emit(
                        "log",
                        message=(
                            f"结构化清单 {index} 检测到输入漂移，正在逐行校对："
                            + "、".join(
                                str(editor_target_line + offset)
                                for offset, _line in drift
                            )
                        ),
                    )
                    self._repair_structured_line_drift(
                        keyboard,
                        saved_text,
                        editor_target_line,
                        drift,
                    )
                    saved_text = read_text_file(source_path).replace(
                        "\r\n",
                        "\n",
                    )
                except Exception as exc:
                    errors.append(f"第 {index} 项逐行校对失败：{exc}")
                    break
                finally:
                    self._mutation_in_progress = False
            elif drift:
                self._emit(
                    "log",
                    message=(
                        f"结构化清单 {index} 仅检测到极小文案差异，"
                        f"代码结构已通过语法检查（相似度 {similarity:.3f}），"
                        "不再进行有失焦风险的逐行重写。"
                    ),
                )
            syntax_error = javascript_syntax_error(source_path)
            if syntax_error:
                errors.append(
                    f"第 {index} 项校对后 JavaScript 语法错误：{syntax_error}"
                )
                break
            exact_block = contains_human_code_block(saved_text, replacement)
            similarity = human_code_block_similarity(saved_text, replacement)
            if not exact_block and similarity < 0.985:
                errors.append(
                    f"第 {index} 项保存后未在磁盘文件中确认目标内容。"
                )
                break
            if not exact_block:
                self._emit(
                    "log",
                    message=(
                        f"结构化清单 {index} 的代码结构与计划一致，"
                        f"仅保留极小文案差异（相似度 {similarity:.3f}）。"
                    ),
                )
            if (
                not use_todo_section
                and source_line_is_unique
                and source_line.strip() != replacement.strip()
                and any(
                    line.strip() == source_line.strip()
                    for line in saved_text.splitlines()
                )
            ):
                errors.append(
                    f"第 {index} 项保存后原始占位内容仍然存在。"
                )
                break
            plan.completed_indices.add(index)
            applied += 1
            self._emit(
                "log",
                message=f"结构化清单 {index} 已应用并保存：{replacement}",
            )
            if self._pause_after_mutation:
                self._pause_after_mutation = False
                self.pause_controller.pause()
                self._emit(
                    "paused",
                    message="当前结构化修改已完成并保存，任务已暂停。",
                )
                self._wait_if_paused()
        if errors:
            self.pause_controller.pause()
            for error in errors:
                self._emit("log", message=f"结构化校验：{error}")
            self._emit(
                "needs_user",
                message=(
                    "结构化源码写入未通过逐项校验，已暂停。"
                    f"原因：{errors[0] if errors else '未知错误'}"
                    "。请检查当前代码后继续。"
                ),
                log_path=str(self._log_file),
            )
            self._wait_if_paused()
        return applied, errors

    def _switch_vscode_source_via_explorer(
        self,
        keyboard: WindowsInput,
        source_path: Path,
    ) -> bool:
        focus_vscode_window(source_path)
        self.stop_event.wait(0.25)
        state = read_vscode_explorer_state(source_path)
        if state is not None and not state.items and state.activator_point:
            keyboard.click(*state.activator_point)
            self.stop_event.wait(0.35)
            state = read_vscode_explorer_state(source_path)
        if state is None or not state.items:
            return False
        last_snapshot = ""
        unchanged_scans = 0
        for _attempt in range(8):
            target = next(
                (
                    item
                    for item in state.items
                    if not item.is_folder
                    and path_tail_match_score(item.path, source_path) >= 2
                ),
                None,
            )
            if target is not None:
                keyboard.click(*target.screen_point)
                self.stop_event.wait(0.65)
                for _check in range(3):
                    title = window_title_for_handle(state.window_handle)
                    if source_path.name.casefold() in title.casefold():
                        return True
                    self.stop_event.wait(0.25)
                return False
            ancestors = sorted(
                (
                    item
                    for item in state.items
                    if item.is_folder
                    and path_tail_match_score(
                        item.path,
                        source_path,
                        use_parent=True,
                    )
                    >= 1
                ),
                key=lambda item: (
                    path_tail_match_score(
                        item.path,
                        source_path,
                        use_parent=True,
                    ),
                    len(item.path.parts),
                ),
                reverse=True,
            )
            ancestor = ancestors[0] if ancestors else None
            if ancestor is not None and not ancestor.expanded:
                keyboard.click(*ancestor.screen_point)
                self.stop_event.wait(0.45)
            elif state.tree_center is not None:
                keyboard.scroll(*state.tree_center, 3)
                self.stop_event.wait(0.25)
            else:
                break
            state = read_vscode_explorer_state(source_path)
            if state is None:
                break
            snapshot = "|".join(
                f"{item.path}:{item.is_folder}:{item.expanded}"
                for item in state.items
            )
            if snapshot == last_snapshot:
                unchanged_scans += 1
                if unchanged_scans >= 2:
                    break
            else:
                last_snapshot = snapshot
                unchanged_scans = 0
        return False

    def _ensure_structured_source_file(
        self,
        source_path: Path,
        keyboard: WindowsInput,
    ) -> bool:
        if self.dry_run:
            return True
        expected = source_path.resolve(strict=False)
        prefer_vscode = editor_window_is_open("visual studio code")
        document = foreground_editor_document()
        matches, _context = classify_active_source_file(document, {expected})
        if matches is True:
            return True
        if prefer_vscode and self._switch_vscode_source_via_explorer(
            keyboard,
            source_path,
        ):
            return True
        if focus_source_editor_window(
            source_path,
            prefer_vscode=prefer_vscode,
        ):
            self.stop_event.wait(0.25)
            document = foreground_editor_document()
            matches, _context = classify_active_source_file(
                document,
                {expected},
            )
            if matches is True:
                return True
        editor_name = open_source_in_editor(
            source_path,
            prefer_vscode=prefer_vscode,
        )
        if not editor_name:
            return False
        self._emit(
            "log",
            message=f"已切换到源码文件：{editor_name} | {source_path}",
        )
        self.stop_event.wait(1.0)
        focus_source_editor_window(source_path)
        self.stop_event.wait(0.35)
        document = foreground_editor_document()
        matches, _context = classify_active_source_file(document, {expected})
        return matches is True

    def _type_structured_remainder(
        self,
        keyboard: WindowsInput,
        replacement: str,
        source_path: Path | None = None,
    ) -> None:
        lines = replacement.splitlines()
        if source_path is not None and not self._ensure_structured_input_focus(
            keyboard,
            source_path,
        ):
            raise ValueError("逐行输入前无法重新聚焦目标源码文件。")
        current_line = None
        for _attempt in range(4):
            caret = detect_editor_caret()
            if caret is not None and caret.line is not None:
                current_line = caret.line
                break
            self.stop_event.wait(0.2)
        if current_line is None:
            raise ValueError("无法读取当前编辑器行号，已停止逐行输入。")
        typing_vscode = (
            "visual studio code" in foreground_window_title().casefold()
        )
        for line in lines[1:]:
            self._check_stopped()
            if (
                source_path is not None
                and not self._ensure_structured_input_focus(
                    keyboard,
                    source_path,
                )
            ):
                raise ValueError("源码输入焦点已离开目标文件。")
            self._wait_source_line_rest_if_due()
            current_line, _current_column = (
                self._press_verified_editor_newline(
                    keyboard,
                    current_line,
                    source_path,
                )
            )
            if line:
                keyboard.press_combo("esc")
                keyboard.type_text(
                    line.lstrip() if typing_vscode else line,
                    pause_callback=self._check_stopped,
                    source_edit=True,
                )
                self._source_line_pacer.mark_line()
            caret = detect_editor_caret()
            if caret is None or caret.line != current_line:
                actual = caret.line if caret is not None else None
                raise ValueError(
                    "源码输入后光标离开了目标行："
                    f"目标 {current_line}，实际 {actual}。"
                )
        keyboard.press_combo("esc")

    def _press_verified_editor_newline(
        self,
        keyboard: WindowsInput,
        current_line: int,
        source_path: Path | None = None,
    ) -> tuple[int, int]:
        for _attempt in range(3):
            if (
                source_path is not None
                and not self._ensure_structured_input_focus(
                    keyboard,
                    source_path,
                )
            ):
                raise ValueError("回车前无法重新聚焦目标源码文件。")
            keyboard.press_combo("esc")
            self.stop_event.wait(0.10)
            keyboard.press_combo("esc")
            self.stop_event.wait(0.12)
            keyboard.press_repeat(
                "enter",
                1,
                pause_callback=self._check_stopped,
            )
            self.stop_event.wait(0.28)
            caret = detect_editor_caret()
            if (
                caret is not None
                and caret.line is not None
                and caret.line == current_line + 1
            ):
                return (
                    caret.line,
                    caret.column if caret.column is not None else 1,
                )
        if "visual studio code" in foreground_window_title().casefold():
            keyboard.press_combo("ctrl+enter")
            self.stop_event.wait(0.35)
            caret = detect_editor_caret()
            if (
                caret is not None
                and caret.line is not None
                and caret.line == current_line + 1
            ):
                return (
                    caret.line,
                    caret.column if caret.column is not None else 1,
                )
        raise ValueError(
            "回车没有建立新行，自动补全可能仍处于展开状态。"
            f"目标下一行：{current_line + 1}。"
        )

    def _structured_editor_title_matches(self, source_path: Path) -> bool:
        title = foreground_window_title().casefold()
        supported = (
            "visual studio code" in title or "notepad3" in title
        )
        return supported and source_path.name.casefold() in title

    def _ensure_structured_input_focus(
        self,
        keyboard: WindowsInput,
        source_path: Path,
    ) -> bool:
        if self._structured_editor_title_matches(source_path):
            return True
        self._emit(
            "log",
            message=(
                "检测到源码输入焦点已离开目标文件，正在重新聚焦："
                f"{source_path}"
            ),
        )
        prefer_vscode = editor_window_is_open("visual studio code")
        if focus_source_editor_window(
            source_path,
            prefer_vscode=prefer_vscode,
        ):
            self.stop_event.wait(0.3)
            if self._structured_editor_title_matches(source_path):
                return True
        if prefer_vscode and self._switch_vscode_source_via_explorer(
            keyboard,
            source_path,
        ):
            self.stop_event.wait(0.2)
            return self._structured_editor_title_matches(source_path)
        return False

    def _replace_structured_block(
        self,
        keyboard: WindowsInput,
        source_path: Path,
        start_line: int,
        end_line: int,
        replacement: str,
    ) -> None:
        caret = self._position_editor_at_line(
            keyboard,
            start_line,
            1,
        )
        if caret is None or caret.line != start_line:
            actual = caret.line if caret is not None else None
            raise ValueError(
                f"块替换光标未落在第 {start_line} 行，实际为 {actual}。"
            )
        keyboard.press_combo("esc")
        keyboard.press_combo("home")
        keyboard.press_combo("home")
        keyboard.select_lines_down(
            max(0, end_line - start_line),
            pause_callback=self._check_stopped,
        )
        keyboard.press_combo("backspace")
        self.stop_event.wait(0.18)
        keyboard.press_combo("esc")
        first_line = replacement.splitlines()[0]
        keyboard.type_text(
            first_line,
            pause_callback=self._check_stopped,
            source_edit=True,
        )
        if first_line.strip():
            self._source_line_pacer.mark_line()
        self._type_structured_remainder(
            keyboard,
            replacement,
            source_path,
        )

    def _replace_todo_section(
        self,
        keyboard: WindowsInput,
        source_path: Path,
        start_line: int,
        end_line: int,
        replacement: str,
    ) -> None:
        if end_line <= start_line:
            raise ValueError("TODO 起止注释范围无效。")
        content_count = max(0, end_line - start_line - 1)
        if content_count:
            caret = self._position_editor_at_line(
                keyboard,
                start_line + 1,
                1,
            )
            if caret is None or caret.line != start_line + 1:
                actual = caret.line if caret is not None else None
                raise ValueError(
                    "清理 TODO 区域时光标未落到起始内容行："
                    f"目标 {start_line + 1}，实际 {actual}。"
                )
            keyboard.press_combo("home")
            keyboard.press_combo("home")
            keyboard.select_lines_down(
                content_count,
                pause_callback=self._check_stopped,
                include_line_end=False,
            )
            keyboard.press_combo("backspace")
            self.stop_event.wait(0.16)

        caret = self._position_editor_at_line(
            keyboard,
            start_line,
            1,
        )
        if caret is None or caret.line != start_line:
            actual = caret.line if caret is not None else None
            raise ValueError(
                "TODO 起始注释定位失败："
                f"目标 {start_line}，实际 {actual}。"
            )
        keyboard.press_combo("end")
        keyboard.press_combo("enter")
        self.stop_event.wait(0.2)
        first_line = replacement.splitlines()[0]
        typing_vscode = (
            "visual studio code" in foreground_window_title().casefold()
        )
        keyboard.type_text(
            first_line.lstrip() if typing_vscode else first_line,
            pause_callback=self._check_stopped,
            source_edit=True,
        )
        if first_line.strip():
            self._source_line_pacer.mark_line()
        self._type_structured_remainder(
            keyboard,
            replacement,
            source_path,
        )

    def _position_editor_at_line(
        self,
        keyboard: WindowsInput,
        target_line: int,
        target_column: int = 1,
    ) -> CaretInfo | None:
        click_point = editor_line_screen_point(
            target_line,
            target_column,
        )
        if click_point is not None:
            keyboard.click(*click_point)
            self.stop_event.wait(0.35)
        caret = None
        for _attempt in range(4):
            caret = detect_editor_caret()
            if caret is not None and caret.line == target_line:
                return caret
            if caret is None or caret.line is None:
                break
            align_delta = target_line - caret.line
            if not source_caret_can_align(align_delta):
                break
            keyboard.press_repeat(
                "down" if align_delta > 0 else "up",
                abs(align_delta),
                pause_callback=self._check_stopped,
            )
            self.stop_event.wait(0.25)
        editor_title = foreground_window_title().casefold()
        if "visual studio code" not in editor_title:
            return caret
        keyboard.press_combo("ctrl+g")
        self.stop_event.wait(0.25)
        keyboard.type_text(
            str(target_line),
            pause_callback=self._check_stopped,
        )
        self.stop_event.wait(0.15)
        keyboard.press_combo("enter")
        self.stop_event.wait(0.35)
        return detect_editor_caret()

    def _repair_structured_line_drift(
        self,
        keyboard: WindowsInput,
        saved_text: str,
        start_line: int,
        mismatches: list[tuple[int, str]],
    ) -> None:
        for offset, expected_line in mismatches:
            self._wait_source_line_rest_if_due()
            target_line = start_line + offset
            caret = self._position_editor_at_line(
                keyboard,
                target_line,
                1,
            )
            if caret is None or caret.line != target_line:
                actual = caret.line if caret is not None else None
                raise ValueError(
                    f"校对光标未落在第 {target_line} 行，实际为 {actual}。"
                )
            keyboard.press_combo("esc")
            keyboard.press_combo("home")
            keyboard.press_combo("home")
            keyboard.press_combo("shift+end")
            keyboard.press_combo("backspace")
            keyboard.type_text(
                expected_line.rstrip(),
                pause_callback=self._check_stopped,
                source_edit=True,
            )
            if expected_line.strip():
                self._source_line_pacer.mark_line()
            keyboard.press_combo("esc")
            self.stop_event.wait(self._rng.uniform(0.08, 0.18))
        editor_title = foreground_window_title().casefold()
        if "notepad3" in editor_title:
            save_button = foreground_notepad3_save_button()
            if save_button is None:
                raise ValueError("找不到保存按钮。")
            keyboard.click(*save_button)
        elif "visual studio code" in editor_title:
            keyboard.press_combo("ctrl+s")
        else:
            raise ValueError("校对后编辑器已失去焦点。")
        self.stop_event.wait(0.35)

    def _run(self) -> None:
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        self._log_file = log_dir() / f"{run_id}-{self.task_path.stem}.log"
        history: list[str] = []
        vscode_settings: VSCodeAutomationSettings | None = None
        try:
            self._handle = self._log_file.open("w", encoding="utf-8")
            self._emit("status", message="正在读取任务文件…")
            content = read_task(self.task_path, self.config.include_document_images)
            for warning in content.warnings:
                self._emit("log", message=f"提示：{warning}")
            backup_root = backup_source_attachments(content, run_id)
            if backup_root:
                self._emit("log", message=f"源码已备份：{backup_root}")
            self._emit(
                "log",
                message=f"任务已载入：{content.task.path.name}",
            )
            client = ModelClient(self.config, self.api_key)
            capture = ScreenCapture(self.config.screenshot_width)
            keyboard = WindowsInput(self.config.input_speed)

            plan = None
            plan_generation_attempted = False
            plan_ready = threading.Event()
            last_known_source_digest = ""
            force_source_refresh = False
            observed_resume_serial = self.pause_controller.resume_serial

            def build_task_plan(current_source: str = "") -> None:
                nonlocal plan
                if self.dry_run:
                    plan_ready.set()
                    return
                self._emit(
                    "status",
                    message="正在后台建立任务清单；源码定位将同步继续…",
                )
                try:
                    plan = client.create_plan(content, current_source)
                    self._emit("log", message=f"任务目标：{plan.goal}")
                    for index, item in enumerate(plan.planned_edits, start=1):
                        self._emit("log", message=f"清单 {index}：{item}")
                    self._emit(
                        "log",
                        message=f"结构化修改项：{len(plan.edits)} 个。",
                    )
                except Exception as exc:
                    plan = None
                    self._emit("log", message=f"任务清单生成失败：{exc}")
                finally:
                    plan_ready.set()

            def start_plan_generation(current_source: str = "") -> None:
                nonlocal plan_generation_attempted
                if self.dry_run or plan_generation_attempted:
                    return
                plan_generation_attempted = True
                plan_ready.clear()
                threading.Thread(
                    target=build_task_plan,
                    args=(current_source,),
                    daemon=True,
                ).start()

            last_click_signature = ""
            source_mode = bool(content.source_attachments)
            if source_mode and not self.dry_run:
                vscode_settings = VSCodeAutomationSettings(
                    common_source_root(content)
                )
                if vscode_settings.apply():
                    self._emit(
                        "log",
                        message=(
                            "已临时关闭 VSCode 自动补全、自动闭合括号和"
                            "自动闭合引号，任务结束后恢复原设置。"
                        ),
                    )
                    self.stop_event.wait(0.8)
                else:
                    vscode_settings = None
            # The user has explicitly banned all new source comments.
            requires_source_comments = False
            requires_bug_comments = False
            task_uses_chinese_comments = False
            commented_targets: set[str] = set()
            inserted_comment_lines: dict[str, set[int]] = {}
            applied_edits: set[str] = set()
            must_scroll_next = False
            must_keyboard_next = False
            positioning_click_count = 0
            source_rejection_count = 0
            consecutive_action_errors = 0
            consecutive_model_errors = 0
            source_launch_guard_until = 0.0
            blank_editor_count = 0
            structured_edits_attempted = False
            structured_source_edits_complete = False
            structured_replan_count = 0
            source_file_stems = {
                Path(attachment.relative_path).stem.casefold()
                for attachment in content.source_attachments
            }
            expected_source_paths = {
                (content.task.path.parent / attachment.relative_path).resolve(
                    strict=False
                )
                for attachment in content.source_attachments
            }
            if expected_source_paths:
                self._emit(
                    "log",
                    message="任务源码白名单："
                    + "；".join(
                        str(path)
                        for path in sorted(
                            expected_source_paths,
                            key=lambda item: str(item).casefold(),
                        )
                    ),
                )
            last_unrelated_editor_context = ""

            if source_mode:
                start_plan_generation(current_source_snapshot(content))

            initial_source_attachment = preferred_initial_source_attachment(content)
            initial_source_path = (
                content.task.path.parent / initial_source_attachment.relative_path
                if initial_source_attachment is not None
                else None
            )
            directly_opened_source_path: Path | None = None
            if source_mode and not self.dry_run and initial_source_path is not None:
                prefer_vscode = editor_window_is_open("visual studio code")
                existing_document = foreground_editor_document()
                existing_matches, existing_context = classify_active_source_file(
                    existing_document,
                    expected_source_paths,
                )
                if existing_matches is True and existing_document is not None:
                    directly_opened_source_path = existing_document.path
                    self._emit(
                        "log",
                        message=(
                            "检测到目标源码已在编辑器中打开，将直接复用："
                            f"{existing_document.path or initial_source_path}"
                        ),
                    )
                else:
                    reused_background_editor = False
                    if focus_source_editor_window(
                        initial_source_path,
                        prefer_vscode=prefer_vscode,
                    ):
                        self.stop_event.wait(0.35)
                        background_document = foreground_editor_document()
                        background_matches, _context = (
                            classify_active_source_file(
                                background_document,
                                expected_source_paths,
                            )
                        )
                        if (
                            background_matches is True
                            and background_document is not None
                        ):
                            directly_opened_source_path = (
                                background_document.path
                                or initial_source_path.resolve(strict=False)
                            )
                            reused_background_editor = True
                            self._emit(
                                "log",
                                message=(
                                    "检测到目标源码已在后台编辑器中打开，"
                                    f"已切回并复用：{directly_opened_source_path}"
                                ),
                            )
                    if not reused_background_editor:
                        if existing_context:
                            self._emit("log", message=existing_context)
                        try:
                            if prefer_vscode:
                                self._emit(
                                    "log",
                                    message=(
                                        "检测到 VSCode 已运行，将在现有 VSCode "
                                        "中打开目标源码。"
                                    ),
                                )
                            else:
                                self._emit(
                                    "status",
                                    message="正在打开任务源码文件夹…",
                                )
                                open_folder_in_explorer(
                                    initial_source_path.parent
                                )
                                self._emit(
                                    "log",
                                    message=(
                                        "已打开任务源码文件夹："
                                        f"{initial_source_path.parent}"
                                    ),
                                )
                                self.stop_event.wait(0.8)
                            editor_name = open_source_in_editor(
                                initial_source_path,
                                prefer_vscode=prefer_vscode,
                            )
                            if editor_name:
                                directly_opened_source_path = (
                                    initial_source_path.resolve(strict=False)
                                )
                                self._emit(
                                    "log",
                                    message=(
                                        f"已通过 {editor_name} 直接打开任务源码："
                                        f"{initial_source_path}"
                                    ),
                                )
                                self.stop_event.wait(1.2)
                        except Exception as exc:
                            self._emit(
                                "log",
                                message=f"打开任务源码失败：{exc}",
                            )
            source_open_attempted = False
            if not source_mode:
                plan_generation_attempted = True
                build_task_plan()
            if source_mode and not self.dry_run:
                self._emit(
                    "status",
                    message="正在等待改动清单；清单就绪前不会修改源码…",
                )
                wait_started = time.monotonic()
                while not plan_ready.wait(0.1):
                    self._check_stopped()
                    if (
                        time.monotonic() - wait_started
                        > self.config.request_timeout
                    ):
                        self._emit(
                            "log",
                            message="等待改动清单超时，将先重新观察任务。",
                        )
                        break

            def is_source_launch_action(decision: ModelDecision) -> bool:
                if not source_mode or decision.action.type != "double_click":
                    return False
                thought = decision.thought.casefold()
                launch_terms = (
                    "打开",
                    "双击",
                    "open",
                    "double",
                )
                return any(term in thought for term in launch_terms) and any(
                    stem in thought for stem in source_file_stems
                )

            for step in itertools.count(1):
                self._check_stopped()
                self._wait_if_paused()
                current_resume_serial = self.pause_controller.resume_serial
                if current_resume_serial != observed_resume_serial:
                    observed_resume_serial = current_resume_serial
                    force_source_refresh = True
                self._emit(
                    "status",
                    message=f"正在观察屏幕并规划第 {step} 步…",
                )
                try:
                    frame = capture.capture()
                except Exception as exc:
                    note = f"屏幕截图失败：{exc}。稍后重试。"
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    self.stop_event.wait(1.0)
                    continue
                self._emit(
                    "step",
                    step=step,
                    total=None,
                    screenshot=frame.jpeg,
                )
                foreground_title = foreground_window_title()
                foreground_title_folded = foreground_title.casefold()
                if (
                    source_mode
                    and not self.dry_run
                    and not source_open_attempted
                    and initial_source_path is not None
                    and (
                        "文件资源管理器" in foreground_title
                        or "file explorer" in foreground_title_folded
                    )
                ):
                    item_point = None
                    for attempt in range(8):
                        item_point = foreground_explorer_item(
                            initial_source_path.name
                        )
                        if item_point is not None:
                            break
                        self.stop_event.wait(0.3 + attempt * 0.08)
                    if item_point is not None:
                        keyboard.click(*item_point, double=True)
                        self._emit(
                            "log",
                            message=f"已通过鼠标双击任务源码：{initial_source_path}",
                        )
                        self.stop_event.wait(0.9)
                    else:
                        self._emit(
                            "log",
                            message=(
                                "已打开任务源码文件夹，但暂时没有找到目标文件："
                                f"{initial_source_path.name}"
                            ),
                        )
                    source_open_attempted = True
                    continue
                supported_editor_active = (
                    source_mode
                    and supported_editor_is_active(foreground_title)
                )
                active_editor_document = (
                    foreground_editor_document()
                    if supported_editor_active
                    else None
                )
                active_file_matches, active_file_context = (
                    classify_trusted_active_source_file(
                        active_editor_document,
                        expected_source_paths,
                        directly_opened_source_path,
                    )
                    if source_mode
                    else (None, "")
                )
                notepad3_saved_ok = True
                if active_file_matches is False:
                    if active_file_context != last_unrelated_editor_context:
                        self._emit("log", message=active_file_context)
                        history.append(
                            f"Step {step}: {active_file_context}. "
                            "Ignore this editor and switch to the task source file."
                        )
                        last_unrelated_editor_context = active_file_context
                elif active_file_matches is True:
                    source_open_attempted = True
                    last_unrelated_editor_context = ""
                    if (
                        active_editor_document is not None
                        and active_editor_document.application == "notepad3"
                        and foreground_title.lstrip().startswith("*")
                    ):
                        notepad3_saved_ok = False
                        save_button = foreground_notepad3_save_button()
                        if save_button is not None:
                            keyboard.click(*save_button)
                            self.stop_event.wait(0.45)
                            foreground_title = foreground_window_title()
                            foreground_title_folded = foreground_title.casefold()
                            notepad3_saved_ok = not foreground_title.lstrip().startswith(
                                "*"
                            )
                            self._emit(
                                "log",
                                message=(
                                    "已通过保存按钮同步 Notepad3 当前修改。"
                                    if notepad3_saved_ok
                                    else "Notepad3 保存失败，暂不使用磁盘内容对照。"
                                ),
                            )
                    if source_mode and notepad3_saved_ok:
                        current_source_text = ""
                        active_source_index_for_plan = (
                            source_attachment_for_active_document(
                                content,
                                active_editor_document,
                                directly_opened_source_path,
                            )
                        )
                        if active_source_index_for_plan is not None:
                            active_source_file = (
                                content.task.path.parent
                                / content.source_attachments[
                                    active_source_index_for_plan
                                ].relative_path
                            )
                            current_source_text = (
                                read_foreground_editor_text()
                                or read_source_text_from_disk(active_source_file)
                            )
                            current_digest = source_text_digest(
                                current_source_text
                            )
                            if (
                                force_source_refresh
                                and last_known_source_digest
                                and current_digest != last_known_source_digest
                            ):
                                self._emit(
                                    "log",
                                    message=(
                                        "检测到暂停期间源码已人工修改，"
                                        "正在按当前完整文件重建任务清单。"
                                    ),
                                )
                                plan = None
                                plan_generation_attempted = False
                            force_source_refresh = False
                            last_known_source_digest = current_digest
                        if not plan_generation_attempted:
                            start_plan_generation(current_source_text)
                notepad3_editor_visible = (
                    source_mode
                    and active_file_matches is True
                    and "notepad3" in foreground_title_folded
                    and any(
                        stem in foreground_title_folded
                        for stem in source_file_stems
                    )
                )
                window_rect = foreground_window_rect()
                if (
                    notepad3_editor_visible
                    and window_rect
                    and editor_content_is_blank_dark(frame, window_rect)
                ):
                    blank_editor_count += 1
                    note = (
                        "Notepad3 内容区仍是纯黑，尚未完成渲染；"
                        "已暂停操作并等待重绘。"
                    )
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    if blank_editor_count >= 3:
                        history.append(
                            "Notepad3 持续黑屏或已崩溃。不要再重复双击它，"
                            "请改用已经打开或通过界面启动的 VSCode。"
                        )
                        self.pause_controller.pause()
                        self._emit(
                            "needs_user",
                            message="编辑器持续黑屏，处理后按暂停快捷键继续。",
                            log_path=str(self._log_file),
                        )
                        self._wait_if_paused()
                        blank_editor_count = 0
                    else:
                        self.stop_event.wait(1.2)
                    continue
                blank_editor_count = 0
                if (
                    source_mode
                    and active_file_matches is True
                    and supported_editor_is_active(foreground_title)
                    and plan is not None
                    and plan.pending_edits()
                    and not structured_edits_attempted
                ):
                    structured_edits_attempted = True
                    self._emit(
                        "status",
                        message="正在逐项读取当前源码并应用下一处修改…",
                    )
                    applied_count, structured_errors = (
                        self._apply_structured_source_edits(
                            content,
                            plan,
                            keyboard,
                            frame,
                            client,
                        )
                    )
                    if not structured_errors:
                        structured_source_edits_complete = True
                    for error in structured_errors:
                        self._emit("log", message=error)
                        history.append(f"Step {step}: {error}")
                    self._emit(
                        "log",
                        message=(
                            f"结构化清单已逐项应用 {applied_count} 处修改。"
                        ),
                    )
                    if structured_errors:
                        if structured_replan_count >= 1:
                            message = (
                                "结构化修改连续两次失败，已停止任务以避免"
                                "恢复后再次自动暂停。请检查源码和任务清单。"
                            )
                            self._emit(
                                "failed",
                                message=message,
                                log_path=str(self._log_file),
                            )
                            return
                        structured_replan_count += 1
                        self._emit(
                            "log",
                            message=(
                                "结构化修改失败后已恢复，将读取当前磁盘源码"
                                "重新生成任务清单。"
                            ),
                        )
                        plan = None
                        structured_edits_attempted = False
                        force_source_refresh = True
                        plan_generation_attempted = False
                        plan_ready.clear()
                        start_plan_generation(
                            current_source_snapshot(content)
                        )
                        while not plan_ready.wait(0.1):
                            self._check_stopped()
                        if plan is None or not plan.pending_edits():
                            self._emit(
                                "failed",
                                message=(
                                    "重新生成结构化清单失败，任务已停止，"
                                    "不会反复恢复后暂停。"
                                ),
                                log_path=str(self._log_file),
                            )
                            return
                        continue
                    if initial_source_path is not None:
                        try:
                            last_known_source_digest = source_text_digest(
                                read_text_file(initial_source_path)
                            )
                            force_source_refresh = False
                        except OSError:
                            force_source_refresh = True
                    else:
                        force_source_refresh = True
                    if applied_count:
                        self.stop_event.wait(0.2)
                        continue
                if (
                    source_mode
                    and active_file_matches is True
                    and plan is not None
                    and plan.pending_edits()
                    and not structured_edits_attempted
                ):
                    self.stop_event.wait(0.05)
                    continue
                decision_resume_serial = self.pause_controller.resume_serial
                idle_motion = HumanIdleMotion(
                    keyboard,
                    self.stop_event,
                    self.pause_controller,
                    self._rng,
                )
                if (
                    self.config.human_idle_motion
                    and not self.dry_run
                    and not source_mode
                ):
                    idle_motion.start()
                while True:
                    active_source_index = source_attachment_for_active_document(
                        content,
                        active_editor_document
                        if active_file_matches is True
                        else None,
                        directly_opened_source_path
                        if active_file_matches is True
                        else None,
                    )
                    if (
                        active_source_index is not None
                        and active_editor_document is not None
                        and active_editor_document.application == "notepad3"
                    ):
                        active_source_file = (
                            content.task.path.parent
                            / content.source_attachments[
                                active_source_index
                            ].relative_path
                        )
                        editor_text = (
                            read_source_text_from_disk(active_source_file)
                            if notepad3_saved_ok
                            else None
                        )
                    else:
                        editor_text = (
                            read_foreground_editor_text()
                            if supported_editor_active
                            and active_file_matches is True
                            else None
                        )
                        if editor_text:
                            last_known_source_digest = source_text_digest(
                                editor_text
                            )
                    editor_source_text = (
                        content.source_attachments[active_source_index].text
                        if active_source_index is not None
                        else ""
                    )
                    editor_diff_text = (
                        editor_source_diff(editor_source_text, editor_text)
                        if editor_text is not None and editor_source_text
                        else ""
                    )
                    try:
                        decision = client.next_action(
                            content,
                            frame,
                            history,
                            step,
                            None,
                            self.dry_run,
                            plan,
                            (
                                detect_editor_caret()
                                if supported_editor_active
                                and active_file_matches is True
                                else None
                            ),
                            editor_diff_text,
                            active_file_context,
                            editor_text or "",
                        )
                    except Exception as exc:
                        idle_motion.stop()
                        if self._handle:
                            self._handle.write(traceback.format_exc(limit=8) + "\n")
                            self._handle.flush()
                        consecutive_model_errors += 1
                        note = f"模型观察失败：{exc}。正在重试。"
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        if consecutive_model_errors >= 3:
                            self.pause_controller.pause()
                            self._emit(
                                "needs_user",
                                message="模型连续失败，处理后按暂停快捷键继续。",
                                log_path=str(self._log_file),
                            )
                            self._wait_if_paused()
                            consecutive_model_errors = 0
                        else:
                            self.stop_event.wait(consecutive_model_errors * 1.2)
                        continue
                    else:
                        idle_motion.stop()
                        consecutive_model_errors = 0
                        break
                self._wait_if_paused()
                if self.pause_controller.resume_serial != decision_resume_serial:
                    note = (
                        "检测到暂停后恢复，丢弃暂停前的动作，"
                        "保留当前清单并按最新源码状态继续。"
                    )
                    self._emit("log", message=note)
                    history.clear()
                    history.append(f"Step {step}: {note}")
                    last_click_signature = ""
                    must_scroll_next = False
                    must_keyboard_next = False
                    positioning_click_count = 0
                    if initial_source_path is not None:
                        focus_source_editor_window(initial_source_path)
                    force_source_refresh = True
                    self.stop_event.wait(0.05)
                    continue
                if decision.thought:
                    self._emit("log", message=f"判断：{decision.thought}")

                if decision.action.type == "finish":
                    if plan is not None and plan.planned_edits:
                        if (
                            active_editor_document is not None
                            and active_editor_document.application == "notepad3"
                            and not notepad3_saved_ok
                        ):
                            note = "Notepad3 当前修改尚未成功保存，禁止结束任务。"
                            self._emit("log", message=note)
                            history.append(f"Step {step}: {note}")
                            self.stop_event.wait(0.05)
                            continue
                        if source_mode and editor_text:
                            active_path = (
                                active_editor_document.path.resolve(
                                    strict=False
                                )
                                if active_editor_document is not None
                                and active_editor_document.path is not None
                                else None
                            )
                            try:
                                missing_items, unplanned_issues = (
                                    client.audit_source_checklist(
                                    content,
                                    build_source_audit_text(
                                        content,
                                        active_path,
                                        editor_text,
                                    ),
                                    plan,
                                    )
                                )
                            except Exception as exc:
                                self._emit(
                                    "log",
                                    message=f"完成前源码审计失败：{exc}",
                                )
                                history.append(
                                    f"Step {step}: completion audit failed: {exc}"
                                )
                                self.stop_event.wait(0.3)
                                continue
                            if missing_items:
                                for item_index in missing_items:
                                    plan.completed_indices.discard(item_index)
                                note = (
                                    "完成前审计发现源码仍有未完成清单项："
                                    + "、".join(str(index) for index in missing_items)
                                )
                                self._emit("log", message=note)
                                history.append(f"Step {step}: {note}")
                                self.stop_event.wait(0.05)
                                continue
                            if unplanned_issues:
                                for issue in unplanned_issues:
                                    plan.planned_edits.append(
                                        f"Completion audit found: {issue}"
                                    )
                                note = (
                                    "完成前审计发现清单遗漏了 "
                                    f"{len(unplanned_issues)} 项要求，已加入清单。"
                                )
                                self._emit("log", message=note)
                                history.append(f"Step {step}: {note}")
                                self.stop_event.wait(0.05)
                                continue
                            plan.completed_indices.update(
                                range(1, len(plan.planned_edits) + 1)
                            )
                        else:
                            pending = plan.pending_edits()
                            if pending:
                                note = (
                                    "任务清单尚未完成，禁止结束。待完成："
                                    + "；".join(
                                        f"{index}. {item}"
                                        for index, item in pending[:6]
                                    )
                                )
                                self._emit("log", message=note)
                                history.append(f"Step {step}: {note}")
                                self.stop_event.wait(0.05)
                                continue
                    message = decision.action.text("message", "任务执行完成。")
                    self._emit("log", message=f"完成：{message}")
                    self._emit("finished", message=message, log_path=str(self._log_file))
                    return
                if decision.action.type == "ask_user":
                    message = decision.action.text(
                        "message", "任务需要人工介入后才能继续。"
                    )
                    if is_routine_identity_request(message):
                        note = (
                            "用户已预先准备班级、姓名、学号等常规信息；"
                            "不要再次询问，跳过该项并继续任务。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        self.stop_event.wait(0.05)
                        continue
                    self.pause_controller.pause()
                    self._emit(
                        "needs_user",
                        message=message,
                        log_path=str(self._log_file),
                    )
                    self._wait_if_paused()
                    history.append(
                        f"Step {step}: user resolved the blocker; continue from here."
                    )
                    self._emit("log", message="阻塞已处理，继续当前任务。")
                    continue

                if decision.action.type == "move":
                    note = "已跳过无点击的纯移动动作，下一步必须推进或查看新内容。"
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    if source_mode:
                        must_keyboard_next = True
                    self.stop_event.wait(0.05)
                    continue

                if (
                    source_mode
                    and decision.action.type == "type"
                    and not console_window_is_active()
                ):
                    note = (
                        "当前前台不是终端，源码编辑区禁止直接追加文本。"
                        "请使用经过源码校验的 replace_range 修改目标字符。"
                    )
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    self.stop_event.wait(0.05)
                    continue

                if must_scroll_next and decision.action.type != "scroll":
                    note = "本步已被要求使用鼠标滚轮，其他导航动作已跳过。"
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    self.stop_event.wait(0.05)
                    continue

                if must_keyboard_next and decision.action.type in {
                    "click",
                    "double_click",
                    "right_click",
                    "drag",
                }:
                    note = (
                        "定位点击次数已达上限。请用方向键微调光标，"
                        "并用 replace_range 修改目标字符。"
                    )
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    self.stop_event.wait(0.05)
                    continue

                source_editing_pending = source_editing_guard_required(
                    source_mode,
                    source_open_attempted,
                    plan,
                    structured_source_edits_complete,
                )
                if (
                    source_editing_pending
                    and decision.action.type
                    in {"click", "double_click", "right_click"}
                ):
                    foreground_title = foreground_window_title()
                    foreground_class = foreground_window_class()
                    if (
                        not supported_editor_is_active(foreground_title)
                        and not is_file_open_dialog(
                            foreground_title,
                            foreground_class,
                        )
                    ):
                        note = (
                            "源码修改尚未完成，但前台不是目标编辑器。"
                            "已拦截点击并重新聚焦源码窗口。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        if initial_source_path is not None:
                            focus_source_editor_window(initial_source_path)
                        last_click_signature = ""
                        self.stop_event.wait(0.12)
                        continue
                    if supported_editor_is_active(foreground_title):
                        click_document = foreground_editor_document()
                        click_file_matches, click_file_context = (
                            classify_trusted_active_source_file(
                                click_document,
                                expected_source_paths,
                                directly_opened_source_path,
                            )
                        )
                        if click_file_matches is not True:
                            note = (
                                "路径校验拒绝源码点击："
                                f"{click_file_context} "
                                "已重新聚焦任务目标文件。"
                            )
                            self._emit("log", message=note)
                            history.append(f"Step {step}: {note}")
                            if initial_source_path is not None:
                                focus_source_editor_window(initial_source_path)
                            last_click_signature = ""
                            self.stop_event.wait(0.12)
                            continue
                    click_x, click_y = frame.map_point(
                        decision.action.number("x"),
                        decision.action.number("y"),
                    )
                    current_window = foreground_window_rect()
                    allowed_rect = current_window
                    if (
                        supported_editor_is_active(foreground_title)
                        and is_editor_positioning_click(decision, source_mode)
                    ):
                        allowed_rect = (
                            editor_rect()
                            or current_window
                        )
                    if allowed_rect and not point_in_window(
                        click_x,
                        click_y,
                        allowed_rect,
                    ):
                        note = (
                            "点击坐标位于源码编辑器区域外，已拦截。"
                            "请只使用一次编辑器内定位点击，再改用方向键。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        if initial_source_path is not None:
                            focus_source_editor_window(initial_source_path)
                        last_click_signature = ""
                        self.stop_event.wait(0.1)
                        continue

                if is_editor_positioning_click(decision, source_mode):
                    positioning_click_count += 1
                    if positioning_click_count > 1:
                        note = (
                            "源码编辑只允许一次鼠标定位点击。"
                            "现在必须用方向键逐行/逐字符微调。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        must_keyboard_next = True
                        self.stop_event.wait(0.05)
                        continue
                    must_keyboard_next = True
                elif decision.action.type in {
                    "scroll",
                    "repeat",
                    "type",
                    "replace_line",
                    "replace_range",
                }:
                    positioning_click_count = 0
                    must_keyboard_next = False

                if decision.action.type == "replace_line":
                    if source_mode:
                        note = (
                            "源码修改已禁用整行替换。"
                            "请改用 replace_range 只替换出错字符。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        self.stop_event.wait(0.05)
                        continue
                    delete_count = infer_replace_delete_count(decision, content)
                    if delete_count <= 0:
                        note = (
                            "replace_line 缺少可推断的原行长度，已跳过并重新观察。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        self.stop_event.wait(0.05)
                        continue
                    decision.action.raw["delete_count"] = delete_count

                if decision.action.type == "replace_range":
                    if source_rejection_count >= 3:
                        if source_rejection_should_pause(source_rejection_count):
                            source_rejection_count = 0
                            self.pause_controller.pause()
                            self._emit(
                                "needs_user",
                                message=(
                                    "源码替换连续校验失败，已暂停。"
                                    "请检查当前编辑器内容后按暂停快捷键继续。"
                                ),
                                log_path=str(self._log_file),
                            )
                            self._wait_if_paused()
                            continue
                        source_rejection_count += 1
                        history.clear()
                        note = (
                            "连续多次源码替换校验失败，已停止重复旧策略。"
                            "请重新读取当前编辑器行并只修复当前残缺内容。"
                        )
                        history.append(f"Step {step}: {note}")
                        self._emit("log", message=note)
                        if initial_source_path is not None:
                            focus_source_editor_window(initial_source_path)
                        self.stop_event.wait(0.1)
                        continue
                    if not supported_editor_active:
                        focused = (
                            focus_source_editor_window(initial_source_path)
                            if initial_source_path is not None
                            else False
                        )
                        if focused:
                            self._emit(
                                "log",
                                message="已重新聚焦任务源码编辑器。",
                            )
                            self.stop_event.wait(0.15)
                            continue
                        note = (
                            "当前前台不是 Notepad3 或 VSCode，"
                            "拒绝执行源码范围修改。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        source_rejection_count += 1
                        self.stop_event.wait(0.05)
                        continue
                    if active_file_matches is not True:
                        note = (
                            "当前编辑器未能精确确认是任务区源码文件，"
                            "已忽略并拒绝修改。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        source_rejection_count += 1
                        self.stop_event.wait(0.05)
                        continue
                    current_line_hint = int(
                        decision.action.number("current_line_number", 0)
                    )
                    if current_line_hint <= 0 and editor_text:
                        caret_hint = detect_editor_caret()
                        if caret_hint and caret_hint.line is not None:
                            current_line_hint = caret_hint.line
                    requested_line = int(
                        decision.action.number("line_number", 0)
                    )
                    old_text = decision.action.text("old_text")
                    if not old_text:
                        note = "replace_range 缺少 old_text 校验内容，已跳过。"
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        source_rejection_count += 1
                        self.stop_event.wait(0.05)
                        continue
                    replacement = normalize_code_edit_text(
                        decision.action.text("text")
                    )
                    replacement = compact_code_spacing(replacement)
                    if not replacement:
                        note = "replace_range 缺少替换文本，已跳过。"
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        source_rejection_count += 1
                        self.stop_event.wait(0.05)
                        continue
                    edit_target = None
                    editor_target_line = None
                    if active_source_index is not None:
                        source_attachment = content.source_attachments[
                            active_source_index
                        ]
                        edit_target = resolve_source_edit_target(
                            source_attachment.text,
                            editor_text or "",
                            requested_line,
                            current_line_hint,
                            old_text,
                            replacement,
                        )
                    if edit_target is not None:
                        line_number, source_line, editor_target_line = edit_target
                        source_attachment = content.source_attachments[
                            active_source_index
                        ]
                        source_path = source_attachment.relative_path
                        self._emit(
                            "log",
                            message=(
                                f"已按原始第 {line_number} 行定位，"
                                f"当前编辑器目标为第 {editor_target_line or '未知'} 行。"
                            ),
                        )
                    else:
                        resolved = resolve_source_line(decision, content)
                        if resolved is None:
                            note = "replace_range 无法确定源码目标行，已跳过。"
                            self._emit("log", message=note)
                            history.append(f"Step {step}: {note}")
                            source_rejection_count += 1
                            self.stop_event.wait(0.05)
                            continue
                        source_path, line_number, source_line = resolved
                    plan_item = int(decision.action.number("plan_item", 0))
                    if (
                        plan is not None
                        and 1 <= plan_item <= len(plan.planned_edits)
                    ):
                        expected_lines = plan_item_source_lines(
                            plan.planned_edits[plan_item - 1]
                        )
                        canonical_expected_lines = set(expected_lines)
                        if editor_text and active_source_index is not None:
                            original_source_text = content.source_attachments[
                                active_source_index
                            ].text
                            for expected_line in expected_lines:
                                mapped_expected = map_editor_line_to_source(
                                    original_source_text,
                                    editor_text,
                                    expected_line,
                                )
                                if mapped_expected is not None:
                                    canonical_expected_lines.add(mapped_expected)
                        if (
                            expected_lines
                            and line_number not in canonical_expected_lines
                        ):
                            note = (
                                "清单目标行与实际编辑行不一致："
                                f"清单 {sorted(expected_lines)[:6]}，"
                                f"原始行 {line_number}，当前行 {current_line_hint}。"
                            )
                            self._emit("log", message=note)
                            history.append(f"Step {step}: {note}")
                            source_rejection_count += 1
                            self.stop_event.wait(0.05)
                            continue
                    column_start = int(
                        decision.action.number("column_start", 0)
                    )
                    if contradicts_explicit_inclusive_threshold(
                        content.text,
                        source_line,
                        replacement,
                    ):
                        note = (
                            "已拦截与题目明确条件冲突的修改："
                            "题目要求“大于等于”时必须保留 >=。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        source_rejection_count += 1
                        self.stop_event.wait(0.05)
                        continue
                    located = locate_source_fragment(
                        source_line,
                        old_text,
                        column_start,
                    )
                    if located is None:
                        note = "replace_range 与源码原文校验不一致，已跳过。"
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        source_rejection_count += 1
                        self.stop_event.wait(0.05)
                        continue
                    fragment_start, delete_count = located
                    if column_start != fragment_start + 1:
                        self._emit(
                            "log",
                            message="已根据源码原文自动校正 replace_range 列位置。",
                        )
                    column_start = fragment_start + 1
                    decision.action.raw["text"] = replacement
                    decision.action.raw["old_text"] = source_line[
                        fragment_start : fragment_start + delete_count
                    ]
                    actual_old_text = decision.action.text("old_text")
                    desired_line = (
                        source_line[:fragment_start]
                        + replacement
                        + source_line[fragment_start + delete_count :]
                    )
                    edit_key = (
                        f"{source_path.casefold()}:{line_number}:"
                        f"{actual_old_text}:{replacement}"
                    )
                    if edit_key in applied_edits:
                        note = (
                            f"第 {line_number} 行的目标修改已经应用，"
                            "已跳过重复操作。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        continue

                    detected_editor_line = None
                    foreground_title_folded = (
                        foreground_window_title().casefold()
                    )
                    editor_is_active = supported_editor_is_active(
                        foreground_title_folded
                    )
                    current_document = (
                        foreground_editor_document()
                        if editor_is_active
                        else None
                    )
                    current_file_matches, current_file_context = (
                        classify_trusted_active_source_file(
                            current_document,
                            expected_source_paths,
                            directly_opened_source_path,
                        )
                        if source_mode
                        else (None, "")
                    )
                    if current_file_matches is not True:
                        note = (
                            f"{current_file_context} "
                            "修改前复核未通过，已取消本次源码操作。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        source_rejection_count += 1
                        self.stop_event.wait(0.05)
                        continue
                    current_editor_text = None
                    if editor_is_active:
                        if (
                            active_editor_document is not None
                            and active_editor_document.application
                            == "notepad3"
                            and editor_text
                        ):
                            current_editor_text = editor_text
                        else:
                            current_editor_text = read_foreground_editor_text()
                    visual_editor_text = ""
                    if (
                        current_editor_text is None
                        and (
                            "visual studio code" in foreground_title_folded
                            or "notepad3" in foreground_title_folded
                        )
                    ):
                        try:
                            visual_editor_text = client.read_visible_code(
                                frame,
                                source_path,
                                detect_editor_caret(),
                            )
                        except Exception as exc:
                            self._emit(
                                "log",
                                message=f"可见代码识别失败：{exc}",
                            )
                    source_attachment = next(
                        (
                            attachment
                            for attachment in content.source_attachments
                            if attachment.relative_path == source_path
                        ),
                        content.source_attachments[0],
                    )
                    current_lines: list[str] | None = None
                    if current_editor_text is not None:
                        current_lines = current_editor_text.replace(
                            "\r\n",
                            "\n",
                        ).splitlines()
                    elif visual_editor_text:
                        current_lines = normalize_visual_code_lines(
                            visual_editor_text
                        )
                    if current_lines is not None and source_attachment.text:
                        source_lines = source_attachment.text.replace(
                            "\r\n",
                            "\n",
                        ).splitlines()
                        expected_editor_line = (
                            editor_target_line
                            or map_source_line_to_editor(
                                source_lines,
                                current_lines,
                                line_number,
                            )
                        )
                        fallback_editor_line = line_number + sum(
                            1
                            for inserted_line in inserted_comment_lines.get(
                                source_path.casefold(),
                                set(),
                            )
                            if inserted_line <= line_number
                        )
                        detected = locate_editor_target_line(
                            current_lines,
                            source_line,
                            desired_line,
                            expected_editor_line or fallback_editor_line,
                        )
                        if detected:
                            detected_editor_line, already_applied = detected
                            if already_applied:
                                applied_edits.add(edit_key)
                                source_rejection_count = 0
                                if (
                                    plan is not None
                                    and bool(
                                        decision.action.raw.get("plan_complete")
                                    )
                                ):
                                    plan_item = int(
                                        decision.action.number("plan_item", 0)
                                    )
                                    if (
                                        1
                                        <= plan_item
                                        <= len(plan.planned_edits)
                                    ):
                                        plan.completed_indices.add(plan_item)
                                note = (
                                    f"编辑缓冲区显示第 {line_number} 行已经是"
                                    "目标内容，已跳过重复修改。"
                                )
                                self._emit("log", message=note)
                                history.append(f"Step {step}: {note}")
                                continue

                    target_key = f"{source_path.casefold()}:{line_number}"
                    raw_comment = ""
                    if (
                        requires_source_comments
                        and not raw_comment
                        and plan is not None
                        and 1 <= plan_item <= len(plan.planned_edits)
                    ):
                        raw_comment = fallback_source_comment(
                            plan.planned_edits[plan_item - 1]
                        )
                        if raw_comment:
                            self._emit(
                                "log",
                                message=f"已从清单补齐缺陷注释：{raw_comment}",
                            )
                    if requires_source_comments and not raw_comment:
                        raw_comment = fallback_source_comment(
                            f"将 `{old_text}` 改为 `{replacement}`"
                        ) or "修复源码缺陷"
                    if requires_source_comments and not raw_comment:
                        note = (
                            "任务要求标注缺陷，但本次修改缺少 comment，已跳过。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        source_rejection_count += 1
                        self.stop_event.wait(0.05)
                        continue
                    if (
                        task_uses_chinese_comments
                        and raw_comment
                        and not text_contains_chinese(raw_comment)
                    ):
                        translation_serial = self.pause_controller.resume_serial
                        try:
                            translated_comment = (
                                client.translate_comment_to_chinese(
                                    raw_comment,
                                    bug_comment=requires_bug_comments,
                                )
                            )
                        except Exception as exc:
                            self._emit(
                                "log",
                                message=f"中文注释翻译失败：{exc}",
                            )
                            translated_comment = ""
                        self._wait_if_paused()
                        if (
                            self.pause_controller.resume_serial
                            != translation_serial
                        ):
                            note = (
                                "注释翻译期间发生暂停，已丢弃旧判断并重新观察。"
                            )
                            self._emit("log", message=note)
                            history.append(f"Step {step}: {note}")
                            continue
                        raw_comment = translated_comment
                        if not raw_comment or not text_contains_chinese(raw_comment):
                            note = (
                                "任务要求中文注释，但英文注释翻译失败，"
                                "已跳过本次修改。"
                            )
                            self._emit("log", message=note)
                            history.append(f"Step {step}: {note}")
                            self.stop_event.wait(0.05)
                            continue
                        self._emit(
                            "log",
                            message=f"已将注释转换为中文：{raw_comment}",
                        )
                    comment = ""
                    insert_comment = False

                    editor_line_number = detected_editor_line or (
                        line_number
                        + sum(
                            1
                            for inserted_line in inserted_comment_lines.get(
                                source_path.casefold(),
                                set(),
                            )
                            if inserted_line <= line_number
                        )
                    )
                    caret = detect_editor_caret()
                    align_delta = 0
                    current_column = 0
                    if caret and caret.line is not None:
                        align_delta = editor_line_number - caret.line
                        if not source_caret_can_align(align_delta):
                            note = (
                                "当前光标与目标行相距超过 "
                                f"{MAX_SOURCE_ALIGN_LINES} 行，请先用滚轮接近。"
                            )
                            self._emit("log", message=note)
                            history.append(f"Step {step}: {note}")
                            must_scroll_next = True
                            self.stop_event.wait(0.05)
                            continue
                        current_column = caret.column or 0
                    if current_column <= 0:
                        current_column = int(
                            decision.action.number("caret_column", 0)
                        )
                    caret_ready = bool(decision.action.raw.get("caret_ready"))
                    if current_column <= 0 and caret_ready:
                        current_column = column_start
                    if current_column <= 0:
                        note = (
                            "无法读取光标列，且尚未完成方向键校准，"
                            "已跳过本次修改。"
                        )
                        self._emit("log", message=note)
                        history.append(f"Step {step}: {note}")
                        source_rejection_count += 1
                        self.stop_event.wait(0.05)
                        continue
                    decision.action.raw["line_number"] = line_number
                    decision.action.raw["editor_line_number"] = editor_line_number
                    decision.action.raw["column_start"] = column_start
                    decision.action.raw["delete_count"] = delete_count
                    decision.action.raw["caret_align_delta"] = align_delta
                    decision.action.raw["current_column"] = current_column
                    decision.action.raw["comment"] = comment
                    decision.action.raw["insert_comment"] = insert_comment
                    decision.action.raw["source_comment_key"] = target_key
                    decision.action.raw["source_comment_path"] = source_path
                    decision.action.raw["source_comment_line"] = line_number
                    decision.action.raw["source_edit_key"] = edit_key

                if is_forbidden_keyboard_shortcut(decision):
                    note = (
                        "已拦截键盘快捷键。请改用单个原始按键，"
                        "保存等操作通过可见菜单点击完成。"
                    )
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    self.stop_event.wait(0.05)
                    continue

                if is_forbidden_source_key(decision, source_mode):
                    note = (
                        "已拦截源码编辑中的回车或制表键。"
                        "修改只能使用 replace_range。"
                    )
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    self.stop_event.wait(0.05)
                    continue

                if is_forbidden_content_navigation(decision, source_mode):
                    note = (
                        "已拦截直接跳转到行/翻页操作。必须使用鼠标滚轮"
                        "小步滚动并重新观察屏幕。"
                    )
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    must_scroll_next = True
                    self.stop_event.wait(0.05)
                    continue

                source_launch_action = is_source_launch_action(decision)
                if (
                    source_launch_action
                    and time.monotonic() < source_launch_guard_until
                ):
                    note = (
                        "源码文件刚刚启动，编辑器可能仍在加载。"
                        "禁止重复双击启动，等待窗口完成渲染。"
                    )
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    self.stop_event.wait(0.8)
                    continue

                if decision.action.type == "scroll":
                    must_scroll_next = False

                signature = action_signature(decision)
                if (
                    decision.action.type in {"click", "double_click", "right_click"}
                    and signature == last_click_signature
                ):
                    note = (
                        "检测到连续重复点击同一位置。已跳过该动作，"
                        "请改用滚轮、键盘或新的可见目标。"
                    )
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    last_click_signature = ""
                    if source_mode:
                        must_keyboard_next = True
                    self.stop_event.wait(0.05)
                    continue
                if decision.action.type in {"click", "double_click", "right_click"}:
                    last_click_signature = signature

                try:
                    source_mutation = (
                        source_mode and decision.action.type == "replace_range"
                    )
                    if source_mutation:
                        self._mutation_in_progress = True
                    try:
                        comment_inserted = self._execute(
                            decision,
                            frame,
                            keyboard,
                            source_mode,
                        )
                    finally:
                        if source_mutation:
                            self._mutation_in_progress = False
                            if self._pause_after_mutation:
                                self._pause_after_mutation = False
                                self.pause_controller.pause()
                                self._emit(
                                    "paused",
                                    message="当前修改已完成，任务已暂停。",
                                )
                                self._wait_if_paused()
                except AgentStopped:
                    raise
                except PauseInterrupted:
                    consecutive_action_errors = 0
                    note = (
                        "暂停中断了一处源码输入，当前行可能不完整。"
                        "恢复后将按最新源码修复，不继续旧输入。"
                    )
                    self._emit("log", message=note)
                    history.clear()
                    history.append(f"Step {step}: {note}")
                    last_click_signature = ""
                    must_scroll_next = False
                    must_keyboard_next = False
                    positioning_click_count = 0
                    if source_mode and initial_source_path is not None:
                        focus_source_editor_window(initial_source_path)
                    force_source_refresh = True
                    self.stop_event.wait(0.1)
                    continue
                except Exception as exc:
                    consecutive_action_errors += 1
                    note = (
                        f"本步执行失败：{exc}。"
                        "已保留当前任务并重新观察屏幕。"
                    )
                    self._emit("log", message=note)
                    history.append(f"Step {step}: {note}")
                    if consecutive_action_errors >= 3:
                        self.pause_controller.pause()
                        self._emit(
                            "needs_user",
                            message="连续执行失败，处理后按暂停快捷键继续。",
                            log_path=str(self._log_file),
                        )
                        self._wait_if_paused()
                        consecutive_action_errors = 0
                    else:
                        self.stop_event.wait(
                            min(4.0, 0.6 * consecutive_action_errors)
                        )
                    continue
                consecutive_action_errors = 0
                if decision.action.type == "replace_range":
                    source_rejection_count = 0
                if plan is not None and plan.planned_edits:
                    plan_item = int(decision.action.number("plan_item", 0))
                    if (
                        1 <= plan_item <= len(plan.planned_edits)
                        and bool(decision.action.raw.get("plan_complete"))
                    ):
                        plan.completed_indices.add(plan_item)
                        self._emit(
                            "log",
                            message=f"清单完成：{plan_item}. {plan.planned_edits[plan_item - 1]}",
                        )
                if source_launch_action:
                    source_launch_guard_until = time.monotonic() + 15.0
                applied_edit_key = decision.action.text("source_edit_key")
                if applied_edit_key:
                    applied_edits.add(applied_edit_key)
                if comment_inserted:
                    target_key = decision.action.text("source_comment_key")
                    source_path = decision.action.text("source_comment_path")
                    source_line = int(
                        decision.action.number("source_comment_line", 0)
                    )
                    if target_key:
                        commented_targets.add(target_key)
                    if source_path and source_line > 0:
                        inserted_comment_lines.setdefault(
                            source_path.casefold(),
                            set(),
                        ).add(source_line)
                summary = f"Step {step}: {action_summary(decision)}"
                if self.dry_run:
                    summary += " [dry-run]"
                history.append(summary)
                self._emit("log", message=f"执行：{action_summary(decision)}")
                if self.dry_run:
                    self.stop_event.wait(0.05)
                else:
                    pause_roll = self._rng.random()
                    if pause_roll < 0.20:
                        pause = self._rng.uniform(0.02, 0.12)
                    elif pause_roll < 0.82:
                        pause = self._rng.uniform(0.16, 0.62)
                    else:
                        pause = self._rng.uniform(0.8, 2.2)
                    self.stop_event.wait(pause)
                    self._check_stopped()

        except AgentStopped:
            self._emit("stopped", message="任务已停止。", log_path=str(self._log_file))
        except Exception as exc:
            detail = traceback.format_exc(limit=4)
            if self._handle:
                self._handle.write(detail + "\n")
                self._handle.flush()
            self._emit("failed", message=str(exc), log_path=str(self._log_file))
        finally:
            if vscode_settings is not None:
                vscode_settings.restore()
            if self._handle:
                self._handle.close()
                self._handle = None
