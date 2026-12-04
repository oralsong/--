from __future__ import annotations

import io
import json
import queue
import random
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from taskpilot.agent import (
    AgentEvent,
    backup_source_attachments,
    compact_code_spacing,
    compact_parenthesis_spacing,
    common_source_root,
    contains_human_code_block,
    completed_closing_line_after_block,
    contradicts_explicit_inclusive_threshold,
    current_source_snapshot,
    current_source_validation_line,
    classify_active_source_file,
    classify_trusted_active_source_file,
    DesktopAgentRunner,
    editor_source_diff,
    fallback_source_comment,
    extra_closing_line_after_block,
    human_code_block_similarity,
    HIDDEN_CONSOLE_CREATIONFLAGS,
    PauseInterrupted,
    PauseController,
    infer_replace_delete_count,
    is_forbidden_content_navigation,
    is_forbidden_keyboard_shortcut,
    is_forbidden_source_key,
    is_editor_positioning_click,
    is_file_open_dialog,
    is_routine_identity_request,
    javascript_syntax_error,
    locate_editor_target_line,
    map_source_line_to_editor,
    map_editor_line_to_source,
    locate_source_fragment,
    source_attachment_for_active_document,
    source_attachment_for_active_path,
    source_rejection_should_pause,
    source_editing_guard_required,
    source_caret_can_align,
    source_text_digest,
    normalize_code_edit_text,
    normalize_structured_indentation,
    normalize_source_comment,
    normalize_visual_code_lines,
    path_tail_match_score,
    plan_item_source_lines,
    point_in_window,
    preferred_editor_for_source,
    preferred_initial_source_attachment,
    resolve_source_line,
    resolve_source_edit_target,
    sanitize_generated_javascript,
    source_task_requires_bug_comments,
    source_task_requires_comments,
    SourceLinePacer,
    VSCodeAutomationSettings,
    structured_line_mismatches,
    structured_todo_replacement_bounds,
    supported_editor_is_active,
    text_contains_chinese,
)
from taskpilot.caret import (
    CaretInfo,
    EditorDocumentInfo,
    VSCodeExplorerItem,
    VSCodeExplorerState,
    detect_editor_caret,
    parse_vscode_status_text,
    title_matches_source_path,
    vscode_line_point_from_caret,
    vscode_line_screen_point,
)
from taskpilot.config import AppConfig, SettingsStore, TaskStateStore
from taskpilot.model import (
    checklist_item_is_noop,
    humanize_structured_code,
    missing_structured_edit_lines,
    missing_todo_source_attachments,
    missing_required_structured_lines,
    ModelClient,
    numbered_source_for_prompt,
    PlannedEdit,
    TaskPlan,
    parse_decision,
    parse_plan,
    parse_next_source_edit,
    replacement_inside_todo_section,
    structured_block_end_line,
    todo_section_bounds,
    todo_section_bounds_list,
    todo_section_bounds_for_line,
    todo_placeholder_line,
    todo_placeholder_is_filled,
)
from taskpilot.screen import ScreenFrame
from taskpilot.tasks import (
    AttachmentFile,
    TaskContent,
    TaskFile,
    read_task,
    read_text_file,
    scan_tasks,
    task_folder_signature,
)
from taskpilot.ui.main_window import MainWindow
from taskpilot.ui.run_indicator import (
    RUNNING_COLOR,
    STOPPED_COLOR,
    indicator_color,
)
from taskpilot.wininput import (
    ScreenBounds,
    WindowsInput,
    generate_mouse_path,
    next_chinese_word,
    open_folder_in_explorer,
    parse_hotkey,
    pinyin_for_text,
)


class MousePathTests(unittest.TestCase):
    def test_path_ends_at_target_and_has_variable_delays(self) -> None:
        points = generate_mouse_path(
            (20, 30),
            (700, 420),
            speed="自然",
            rng=random.Random(7),
        )
        self.assertGreaterEqual(len(points), 12)
        self.assertEqual(points[-1][:2], (700, 420))
        delays = [point[2] for point in points]
        self.assertGreater(max(delays), min(delays))
        self.assertGreater(len(set(round(delay, 6) for delay in delays)), 5)

    def test_short_move_stays_precise(self) -> None:
        points = generate_mouse_path((10, 10), (11, 11), rng=random.Random(1))
        self.assertEqual(points[-1][:2], (11, 11))

    def test_path_has_reaction_delay_and_lateral_variation(self) -> None:
        start = (100, 100)
        target = (800, 500)
        points = generate_mouse_path(
            start,
            target,
            speed="自然",
            rng=random.Random(11),
        )
        self.assertGreaterEqual(points[0][2], 0.1)
        dx = target[0] - start[0]
        dy = target[1] - start[1]
        distance = (dx * dx + dy * dy) ** 0.5
        deviations = [
            abs(
                dy * (point[0] - start[0])
                - dx * (point[1] - start[1])
            )
            / distance
            for point in points
        ]
        self.assertGreater(max(deviations), 2.0)

    def test_scroll_uses_variable_human_speed(self) -> None:
        keyboard = WindowsInput("自然")
        keyboard.rng = random.Random(21)
        keyboard.move_to = lambda _x, _y: None
        with patch("taskpilot.wininput._send_inputs") as send, patch(
            "taskpilot.wininput.time.sleep"
        ) as sleep:
            keyboard.scroll(100, 100, 8)
        self.assertEqual(send.call_count, 8)
        delays = [call.args[0] for call in sleep.call_args_list]
        self.assertGreaterEqual(max(delays), 0.05)
        self.assertGreater(max(delays) - min(delays), 0.03)
        self.assertGreaterEqual(
            len({round(delay, 3) for delay in delays}),
            4,
        )

    def test_repeat_key_checks_pause_and_releases_each_key(self) -> None:
        keyboard = WindowsInput("自然")
        key_downs = []
        key_ups = []
        checks = 0
        keyboard._key_down = (
            lambda vk, extended=False: key_downs.append((vk, extended))
        )
        keyboard._key_up = (
            lambda vk, extended=False: key_ups.append((vk, extended))
        )

        def pause_callback() -> None:
            nonlocal checks
            checks += 1

        with patch("taskpilot.wininput.time.sleep"):
            keyboard.press_repeat(
                "down",
                4,
                pause_callback=pause_callback,
            )
        self.assertEqual(checks, 4)
        self.assertEqual(key_downs, [(0x28, True)] * 4)
        self.assertEqual(key_ups, [(0x28, True)] * 4)

        left_downs = []
        keyboard._key_down = (
            lambda vk, extended=False: left_downs.append((vk, extended))
        )
        keyboard._key_up = lambda _vk, extended=False: None
        with patch("taskpilot.wininput.time.sleep"):
            keyboard.press_repeat("left", 2)
        self.assertEqual(left_downs, [(0x25, True)] * 2)

    def test_shift_selection_spans_whole_block(self) -> None:
        keyboard = WindowsInput("自然")
        events: list[tuple[str, int]] = []
        keyboard._key_down = (
            lambda vk, extended=False: events.append(("down", vk))
        )
        keyboard._key_up = (
            lambda vk, extended=False: events.append(("up", vk))
        )
        keyboard.press_repeat = (
            lambda key, count, pause_callback=None: events.append(
                (key, count)
            )
        )
        keyboard.select_lines_down(3)
        self.assertEqual(events[0], ("down", 0x10))
        self.assertIn(("down", 3), events)
        self.assertIn(("end", 1), events)
        self.assertEqual(events[-1], ("up", 0x10))

    def test_structured_block_detection_includes_original_closer(self) -> None:
        lines = [
            "if(p==='/api/customers'&&method==='POST'){",
            "  // >>> TODO <<<",
            "  return send(res,501,{ok:false});",
            "}",
            "return serveStatic(req,res,p);",
        ]
        replacement = (
            "if(p==='/api/customers'&&method==='POST'){\n"
            "  const body=await readBody(req);\n"
            "  return send(res,201,{ok:true});\n"
            "}"
        )
        self.assertEqual(
            structured_block_end_line(
                lines,
                1,
                lines[0],
                replacement,
            ),
            4,
        )

    def test_todo_section_extracts_only_the_marked_body(self) -> None:
        lines = [
            "if(p==='/api/customers'&&method==='POST'){",
            "  // >>> 在此处开始编写 TODO-1 的后台接口代码 <<<",
            "  return send(res,501,{ok:false});",
            "  // >>> TODO-1 后台接口代码结束 <<<",
            "}",
        ]
        replacement = (
            "if(p==='/api/customers'&&method==='POST'){\n"
            "  const body=await readBody(req);\n"
            "  return send(res,201,{ok:true});\n"
            "}"
        )
        self.assertEqual(todo_section_bounds(lines), (2, 4))
        self.assertEqual(
            replacement_inside_todo_section(lines, 2, replacement),
            (
                "  const body=await readBody(req);\n"
                "  return send(res,201,{ok:true});"
            ),
        )

    def test_comma_separated_modifier_combo_is_pressed_modifier_first(self) -> None:
        keyboard = WindowsInput("自然")
        events = []
        keyboard._key_down = (
            lambda vk, extended=False: events.append(("down", vk, extended))
        )
        keyboard._key_up = (
            lambda vk, extended=False: events.append(("up", vk, extended))
        )
        with patch("taskpilot.wininput.time.sleep"):
            keyboard.press_combo("home,shift")
        self.assertEqual(
            events,
            [
                ("down", 0x10, False),
                ("down", 0x24, True),
                ("up", 0x24, True),
                ("up", 0x10, False),
            ],
        )


class HotkeyTests(unittest.TestCase):
    def test_default_hotkey_parses(self) -> None:
        modifiers, key = parse_hotkey("Ctrl+Alt+F9")
        self.assertGreater(modifiers, 0)
        self.assertGreater(key, 0)
        pause_modifiers, pause_key = parse_hotkey("Ctrl+Alt+P")
        self.assertGreater(pause_modifiers, 0)
        self.assertGreater(pause_key, 0)

    def test_plain_letter_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            parse_hotkey("T")

    def test_restart_hotkey_has_a_compatible_default(self) -> None:
        self.assertEqual(AppConfig().restart_hotkey, "Ctrl+Alt+R")
        loaded = AppConfig.from_dict({"hotkey": "Ctrl+Alt+F9"})
        self.assertEqual(loaded.restart_hotkey, "Ctrl+Alt+R")

    def test_pause_hotkey_capture_updates_only_pause_binding(self) -> None:
        class FakeVar:
            def __init__(self, value: str) -> None:
                self.value = value

            def get(self) -> str:
                return self.value

            def set(self, value: str) -> None:
                self.value = value

        class FakeButton:
            def __init__(self) -> None:
                self.options: dict[str, object] = {}

            def configure(self, **options: object) -> None:
                self.options.update(options)

        class FakeIcons:
            def get(self, _name: str, _color: str, _size: int) -> str:
                return "icon"

        window = MainWindow.__new__(MainWindow)
        window._capturing_hotkey = True
        window._capture_target = "pause"
        window._binding_id = None
        window.hotkey_var = FakeVar("Ctrl+Alt+F9")
        window.pause_hotkey_var = FakeVar("Ctrl+Alt+P")
        window.restart_hotkey_var = FakeVar("Ctrl+Alt+R")
        window.capture_button = FakeButton()
        window.pause_capture_button = FakeButton()
        window.restart_capture_button = FakeButton()
        window.icons = FakeIcons()
        event = SimpleNamespace(keysym="k", state=0x0004 | 0x0008)
        result = window._capture_hotkey(event)
        self.assertEqual(result, "break")
        self.assertEqual(window.hotkey_var.get(), "Ctrl+Alt+F9")
        self.assertEqual(window.pause_hotkey_var.get(), "Ctrl + Alt + K")
        self.assertEqual(
            window.restart_hotkey_var.get(),
            "Ctrl+Alt+R",
        )


class SourceWritingPaceTests(unittest.TestCase):
    def test_source_rest_starts_after_three_to_five_lines(self) -> None:
        class FakeRandom:
            def __init__(self) -> None:
                self.limits = iter([3, 4, 5])
                self.delays = iter([10.0, 15.5, 20.0])

            def randint(self, _start: int, _end: int) -> int:
                return next(self.limits)

            def uniform(self, _start: float, _end: float) -> float:
                return next(self.delays)

        pacer = SourceLinePacer(FakeRandom())
        pacer.mark_line()
        pacer.mark_line()
        self.assertIsNone(pacer.take_due_rest())
        pacer.mark_line()
        self.assertEqual(pacer.take_due_rest(), (3, 10.0))
        for _ in range(4):
            pacer.mark_line()
        self.assertEqual(pacer.take_due_rest(), (4, 15.5))

    def test_source_click_guard_stops_after_structured_edits(self) -> None:
        plan = TaskPlan(
            goal="补全源码",
            planned_edits=["补全 TODO", "运行验证"],
            edits=[
                PlannedEdit(
                    "frontend\\app.js",
                    1,
                    "TODO",
                    "done",
                )
            ],
        )
        self.assertFalse(
            source_editing_guard_required(
                True,
                True,
                plan,
                True,
            )
        )
        self.assertTrue(
            source_editing_guard_required(
                True,
                True,
                plan,
                False,
            )
        )


class PauseTests(unittest.TestCase):
    def test_plan_item_line_numbers_are_extracted(self) -> None:
        self.assertEqual(
            plan_item_source_lines("第 96-98 行：将 diff 改为绝对值"),
            {96, 97, 98},
        )
        self.assertEqual(
            plan_item_source_lines("PaddleBalance.java | 133 | distance"),
            {133},
        )
        self.assertEqual(
            plan_item_source_lines("第 62 行循环，总数 20 次，阈值 2.5cm"),
            {62},
        )

    def test_source_click_boundary_and_comment_fallback(self) -> None:
        window = (100, 200, 900, 800)
        self.assertTrue(point_in_window(100, 200, window))
        self.assertTrue(point_in_window(899, 799, window))
        self.assertFalse(point_in_window(99, 799, window))
        self.assertFalse(point_in_window(900, 799, window))
        self.assertEqual(
            fallback_source_comment(
                "第 96 行：将 `double diff = dLeft - dRight;` "
                "改为 `double diff = Math.abs(dLeft - dRight);`，使差值取绝对值。"
            ),
            "差值取绝对值",
        )
        self.assertTrue(source_caret_can_align(34))
        self.assertTrue(source_caret_can_align(-69))
        self.assertTrue(source_caret_can_align(200))
        self.assertFalse(source_caret_can_align(201))
        self.assertFalse(source_rejection_should_pause(5))
        self.assertTrue(source_rejection_should_pause(6))
        self.assertTrue(is_file_open_dialog("打开方式"))
        self.assertTrue(
            is_file_open_dialog("选择一个应用以打开此.js文件")
        )
        self.assertTrue(is_file_open_dialog("", "Open With"))
        self.assertTrue(is_file_open_dialog("How do you want to open this file?"))
        self.assertFalse(is_file_open_dialog("DeepSeek"))

    def test_source_edit_aborts_when_alignment_lands_on_wrong_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_path = Path(directory) / "task.txt"
            task_path.write_text("修改源码", encoding="utf-8")
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            keyboard = WindowsInput("自然")
            calls = []
            keyboard.press_repeat = lambda *_args, **_kwargs: None
            keyboard.replace_column_range = lambda *args, **kwargs: calls.append(
                (args, kwargs)
            )
            decision = parse_decision(
                json.dumps(
                    {
                        "thought": "修改",
                        "action": {
                            "type": "replace_range",
                            "text": "Math.abs(diff)",
                            "old_text": "diff",
                            "line_number": 10,
                            "editor_line_number": 10,
                            "caret_align_delta": 5,
                            "current_column": 1,
                            "column_start": 1,
                            "delete_count": 4,
                        },
                    }
                )
            )
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            with patch(
                "taskpilot.agent.detect_editor_caret",
                side_effect=[
                    CaretInfo("Notepad3 Scintilla", 0, 0, line=5, column=1),
                    CaretInfo("Notepad3 Scintilla", 0, 0, line=9, column=1),
                ],
            ):
                with self.assertRaises(ValueError):
                    runner._execute(decision, frame, keyboard, True)
            self.assertEqual(calls, [])

    def test_pause_during_source_mutation_is_deferred(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_path = Path(directory) / "task.txt"
            task_path.write_text("测试暂停", encoding="utf-8")
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            runner._mutation_in_progress = True
            self.assertEqual(runner.toggle_pause(), "pending")
            self.assertTrue(runner._pause_after_mutation)
            self.assertFalse(runner.toggle_pause())
            self.assertFalse(runner._pause_after_mutation)

    def test_explicit_inclusive_threshold_cannot_be_narrowed(self) -> None:
        self.assertTrue(
            contradicts_explicit_inclusive_threshold(
                "距离差超过2.5CM，且持续时间大于等于2秒，就会侧翻",
                "} else if (dwell >= FLIP_DWELL) {",
                "} else if (dwell > FLIP_DWELL) {",
            )
        )
        self.assertFalse(
            contradicts_explicit_inclusive_threshold(
                "距离差超过2.5CM，且持续时间大于等于2秒，就会侧翻",
                "} else if (dwell >= FLIP_DWELL) {",
                "} else if (dwell >= FLIP_DWELL) {",
            )
        )

    def test_source_digest_detects_manual_content_changes(self) -> None:
        self.assertEqual(
            source_text_digest("class A {}\r\n"),
            source_text_digest("class A {}\n"),
        )
        self.assertNotEqual(
            source_text_digest("class A {}"),
            source_text_digest("class A { int x; }"),
        )

    def test_javascript_syntax_check_rejects_duplicate_closers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            valid = root / "valid.js"
            valid.write_text("function run(){return true;}\n", encoding="utf-8")
            invalid = root / "invalid.js"
            invalid.write_text(
                "function run(){return true;}\n))\n",
                encoding="utf-8",
            )
            self.assertEqual(javascript_syntax_error(valid), "")
            self.assertIn("SyntaxError", javascript_syntax_error(invalid))

    def test_javascript_syntax_check_retries_transient_exit(self) -> None:
        path = Path("app.js")
        transient = SimpleNamespace(
            returncode=3221225786,
            stdout="",
            stderr="",
        )
        valid = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            patch(
                "taskpilot.agent.subprocess.run",
                side_effect=[transient, valid],
            ) as run,
            patch("taskpilot.agent.time.sleep"),
        ):
            self.assertEqual(javascript_syntax_error(path), "")
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(
                call.kwargs.get("creationflags"),
                HIDDEN_CONSOLE_CREATIONFLAGS,
            )

    def test_javascript_syntax_check_retries_transient_syntax_error(self) -> None:
        path = Path("server.js")
        transient = SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="SyntaxError: Unexpected identifier 'record'",
        )
        valid = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            patch(
                "taskpilot.agent.subprocess.run",
                side_effect=[transient, valid],
            ) as run,
            patch("taskpilot.agent.time.sleep") as sleep,
        ):
            self.assertEqual(javascript_syntax_error(path), "")
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(0.6)

    def test_generated_javascript_cleans_common_editor_tail_errors(self) -> None:
        generated = (
            "if(btnSave)\n"
            "{\n"
            "  const phone=phoneInput.ariaValueMax.trim();\n"
            "  btnSave.ariaChecked=true;\n"
            "  btnSave.addEventListener('click',handleSave);\n"
            "})\n"
            "}\n"
        )
        cleaned = sanitize_generated_javascript(generated)
        self.assertNotIn("ariaValueMax", cleaned)
        self.assertNotIn("ariaChecked", cleaned)
        self.assertIn("phoneInput.value.trim()", cleaned)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cleaned.js"
            path.write_text(cleaned, encoding="utf-8")
            self.assertEqual(javascript_syntax_error(path), "")

    def test_replacement_validation_uses_current_editor_text(self) -> None:
        original = "class A {\n  int value = 1;\n}"
        current = "class A {\n  int value = Math.absdLeft;\n}"
        self.assertEqual(
            current_source_validation_line(original, current, 2),
            (2, "  int value = Math.absdLeft;"),
        )
        self.assertEqual(
            map_editor_line_to_source(original, current, 2),
            2,
        )
        shifted_original = "a\nb\nc"
        shifted_current = "a\ncomment\nb\nc"
        self.assertEqual(
            map_editor_line_to_source(shifted_original, shifted_current, 3),
            2,
        )

    def test_source_edit_target_maps_original_line_after_comment_insert(self) -> None:
        original_lines = [f"line {index}" for index in range(1, 101)]
        original_lines[95] = "double diff = dLeft - dRight;"
        current_lines = (
            original_lines[:60]
            + ["//缺陷:循环多执行一次"]
            + original_lines[60:]
        )
        target = resolve_source_edit_target(
            "\n".join(original_lines),
            "\n".join(current_lines),
            requested_line=96,
            current_line_hint=96,
        )
        self.assertIsNotNone(target)
        line_number, source_line, editor_line = target
        self.assertEqual(line_number, 96)
        self.assertEqual(source_line, "double diff = dLeft - dRight;")
        self.assertEqual(editor_line, 97)

        two_comments = (
            original_lines[:60]
            + ["//缺陷:循环多执行一次"]
            + original_lines[60:79]
            + ["//缺陷:差值未取绝对值"]
            + original_lines[79:]
        )
        target = resolve_source_edit_target(
            "\n".join(original_lines),
            "\n".join(two_comments),
            requested_line=96,
            current_line_hint=97,
        )
        self.assertIsNotNone(target)
        line_number, source_line, editor_line = target
        self.assertEqual(line_number, 96)
        self.assertEqual(source_line, "double diff = dLeft - dRight;")
        self.assertEqual(editor_line, 98)

    def test_source_edit_target_accepts_a_current_line_number(self) -> None:
        original_lines = [f"line {index}" for index in range(1, 101)]
        original_lines[95] = "double diff = dLeft - dRight;"
        original_lines[96] = (
            "double dwell = MIN_DWELL + RANDOM.nextDouble() * MAX_DWELL;"
        )
        current_lines = (
            original_lines[:60]
            + ["//缺陷:循环多执行一次"]
            + original_lines[60:]
        )
        target = resolve_source_edit_target(
            "\n".join(original_lines),
            "\n".join(current_lines),
            requested_line=97,
            current_line_hint=97,
            old_text="dLeft - dRight",
            replacement="Math.abs(dLeft - dRight)",
        )
        self.assertIsNotNone(target)
        line_number, source_line, editor_line = target
        self.assertEqual(line_number, 96)
        self.assertEqual(source_line, "double diff = dLeft - dRight;")
        self.assertEqual(editor_line, 97)

        target = resolve_source_edit_target(
            "\n".join(original_lines),
            "\n".join(current_lines),
            requested_line=98,
            current_line_hint=98,
            old_text="RANDOM.nextDouble() * MAX_DWELL",
            replacement="RANDOM.nextDouble() * (MAX_DWELL - MIN_DWELL)",
        )
        self.assertIsNotNone(target)
        line_number, source_line, editor_line = target
        self.assertEqual(line_number, 97)
        self.assertIn("RANDOM.nextDouble() * MAX_DWELL", source_line)
        self.assertEqual(editor_line, 98)

    def test_source_editor_rejects_enter_and_tab_commands(self) -> None:
        enter = parse_decision(
            json.dumps(
                {
                    "thought": "换行",
                    "action": {"type": "press", "keys": "enter"},
                }
            )
        )
        self.assertTrue(is_forbidden_source_key(enter, True))
        self.assertFalse(is_forbidden_source_key(enter, False))
        backspace = parse_decision(
            json.dumps(
                {
                    "thought": "删除整行",
                    "action": {
                        "type": "repeat",
                        "keys": "backspace",
                        "count": 80,
                    },
                }
            )
        )
        self.assertTrue(is_forbidden_source_key(backspace, True))
        self.assertFalse(is_forbidden_source_key(backspace, False))

    def test_preferred_source_editor_uses_plain_line_editor_first(self) -> None:
        with patch.object(Path, "is_file", return_value=True):
            editor = preferred_editor_for_source(Path("server.js"))
        self.assertIsNotNone(editor)
        assert editor is not None
        self.assertEqual(editor.name.casefold(), "notepad3.exe")
        with patch(
            "taskpilot.agent.Path.is_file",
            autospec=True,
            side_effect=lambda path: path.name.casefold() == "code.exe",
        ):
            fallback = preferred_editor_for_source(Path("server.js"))
        self.assertIsNotNone(fallback)
        assert fallback is not None
        self.assertEqual(fallback.name.casefold(), "code.exe")
        with patch.object(Path, "is_file", return_value=True):
            existing_vscode = preferred_editor_for_source(
                Path("server.js"),
                prefer_vscode=True,
            )
        self.assertIsNotNone(existing_vscode)
        assert existing_vscode is not None
        self.assertEqual(existing_vscode.name.casefold(), "code.exe")

    def test_structured_edit_switches_to_the_exact_target_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "backend" / "tests" / "api.test.js"
            target.parent.mkdir(parents=True)
            target.write_text("// test\n", encoding="utf-8")
            runner = DesktopAgentRunner(
                task_path=root / "task.txt",
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            keyboard = WindowsInput("自然")
            other = EditorDocumentInfo(
                "notepad3",
                "server.js",
                root / "backend" / "server.js",
                "server.js",
            )
            matching = EditorDocumentInfo(
                "notepad3",
                target.name,
                target,
                target.name,
            )
            with (
                patch(
                    "taskpilot.agent.foreground_editor_document",
                    side_effect=[other, matching],
                ),
                patch(
                    "taskpilot.agent.editor_window_is_open",
                    return_value=False,
                ),
                patch(
                    "taskpilot.agent.open_source_in_editor",
                    return_value="Notepad3.exe",
                ) as opener,
                patch(
                    "taskpilot.agent.focus_source_editor_window",
                    side_effect=[False, True],
                ),
                patch.object(runner.stop_event, "wait", return_value=False),
            ):
                self.assertTrue(
                    runner._ensure_structured_source_file(target, keyboard)
                )
        opener.assert_called_once_with(target, prefer_vscode=False)

    def test_structured_edit_reuses_background_vscode_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "backend" / "server.js"
            target.parent.mkdir(parents=True)
            target.write_text("// server\n", encoding="utf-8")
            runner = DesktopAgentRunner(
                task_path=root / "task.txt",
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            keyboard = WindowsInput("自然")
            other = EditorDocumentInfo(
                "vscode",
                "欢迎",
                None,
                "欢迎",
            )
            matching = EditorDocumentInfo(
                "vscode",
                target.name,
                target,
                target.name,
            )
            with (
                patch(
                    "taskpilot.agent.foreground_editor_document",
                    side_effect=[other, matching],
                ),
                patch(
                    "taskpilot.agent.editor_window_is_open",
                    return_value=True,
                ),
                patch.object(
                    runner,
                    "_switch_vscode_source_via_explorer",
                    return_value=False,
                ),
                patch(
                    "taskpilot.agent.focus_source_editor_window",
                    return_value=True,
                ),
                patch("taskpilot.agent.open_source_in_editor") as opener,
                patch.object(runner.stop_event, "wait", return_value=False),
            ):
                self.assertTrue(
                    runner._ensure_structured_source_file(target, keyboard)
                )
        opener.assert_not_called()

    def test_vscode_explorer_click_expands_folder_then_selects_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "backend" / "tests" / "api.test.js"
            target.parent.mkdir(parents=True)
            target.write_text("// test\n", encoding="utf-8")
            runner = DesktopAgentRunner(
                task_path=root / "task.txt",
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            keyboard = WindowsInput("自然")
            clicks: list[tuple[int, int]] = []
            keyboard.click = lambda x, y: clicks.append((x, y))
            collapsed = VSCodeExplorerState(
                window_handle=1,
                activator_point=(20, 80),
                tree_center=(150, 400),
                items=(
                    VSCodeExplorerItem(
                        path=target.parent,
                        screen_point=(150, 200),
                        is_folder=True,
                        expanded=False,
                    ),
                ),
            )
            expanded = VSCodeExplorerState(
                window_handle=1,
                activator_point=(20, 80),
                tree_center=(150, 400),
                items=(
                    VSCodeExplorerItem(
                        path=target.parent,
                        screen_point=(150, 200),
                        is_folder=True,
                        expanded=True,
                    ),
                    VSCodeExplorerItem(
                        path=target,
                        screen_point=(150, 220),
                        is_folder=False,
                        expanded=False,
                    ),
                ),
            )
            matching = EditorDocumentInfo(
                "vscode",
                target.name,
                target,
                target.name,
            )
            with (
                patch(
                    "taskpilot.agent.focus_vscode_window",
                    return_value=1,
                ),
                patch(
                    "taskpilot.agent.read_vscode_explorer_state",
                    side_effect=[collapsed, expanded, expanded],
                ),
                patch(
                    "taskpilot.agent.foreground_editor_document",
                    return_value=matching,
                ),
                patch(
                    "taskpilot.agent.window_title_for_handle",
                    return_value=(
                        "api.test.js - 01-BS模式 - Visual Studio Code"
                    ),
                ),
                patch.object(runner.stop_event, "wait", return_value=False),
            ):
                self.assertTrue(
                    runner._switch_vscode_source_via_explorer(
                        keyboard,
                        target,
                    )
                )
        self.assertEqual(clicks, [(150, 200), (150, 220)])

    def test_vscode_explorer_path_tail_tolerates_mojibake_root(self) -> None:
        target = Path(
            r"C:\Users\example\Desktop\task\01-BS模式"
            r"\backend\tests\api.test.js"
        )
        scanned = Path(
            r"C:\Users\example\Desktop\task\01-BSģʽ"
            r"\backend\tests\api.test.js"
        )
        self.assertGreaterEqual(path_tail_match_score(scanned, target), 3)

    def test_pause_blocks_until_resumed(self) -> None:
        controller = PauseController()
        stop_event = threading.Event()
        self.assertTrue(controller.toggle())
        completed = threading.Event()

        def worker() -> None:
            controller.wait(stop_event)
            completed.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.assertFalse(completed.wait(0.15))
        self.assertFalse(controller.toggle())
        self.assertTrue(completed.wait(1.0))
        thread.join(timeout=1.0)

    def test_pause_can_request_manual_block(self) -> None:
        controller = PauseController()
        controller.pause()
        self.assertTrue(controller.is_paused())
        self.assertFalse(controller.toggle())
        self.assertEqual(controller.resume_serial, 1)

    def test_paused_old_action_is_discarded_after_resume(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_path = Path(directory) / "task.txt"
            task_path.write_text("测试暂停恢复", encoding="utf-8")
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            runner.pause_controller.pause()
            decision = parse_decision(
                json.dumps(
                    {
                        "thought": "旧判断",
                        "action": {"type": "wait", "seconds": 0.1},
                    }
                )
            )
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            def resume() -> None:
                time.sleep(0.12)
                runner.pause_controller.toggle()

            resume_thread = threading.Thread(target=resume, daemon=True)
            resume_thread.start()
            with self.assertRaises(PauseInterrupted):
                runner._execute(
                    decision,
                    frame,
                    WindowsInput("自然"),
                    False,
                )
            resume_thread.join(timeout=1.0)

    def test_pause_discards_a_partially_started_source_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_path = Path(directory) / "task.txt"
            task_path.write_text("测试源码替换暂停", encoding="utf-8")
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            keyboard = WindowsInput("自然")
            completed = []

            def replace_range(
                column_start,
                delete_count,
                text,
                current_column,
                old_text="",
                pause_callback=None,
            ):
                runner.pause_controller.pause()

                def resume() -> None:
                    time.sleep(0.1)
                    runner.pause_controller.toggle()

                thread = threading.Thread(target=resume, daemon=True)
                thread.start()
                pause_callback()
                thread.join(timeout=1.0)
                completed.append((column_start, delete_count, text))

            keyboard.replace_column_range = replace_range
            caret = CaretInfo(
                source="Notepad3 Scintilla",
                screen_x=100,
                screen_y=200,
                line=10,
                column=5,
            )
            decision = parse_decision(
                json.dumps(
                    {
                        "thought": "替换字符",
                        "action": {
                            "type": "replace_range",
                            "line_number": 1,
                            "column_start": 5,
                            "delete_count": 1,
                            "old_text": "a",
                            "text": "b",
                            "current_column": 5,
                            "caret_ready": True,
                        },
                    }
                )
            )
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            with patch("taskpilot.agent.detect_editor_caret", return_value=caret):
                with self.assertRaises(PauseInterrupted):
                    runner._execute(decision, frame, keyboard, True)
            self.assertEqual(completed, [])

    def test_typing_uses_slower_delays_and_checks_pause(self) -> None:
        keyboard = WindowsInput("自然")
        keyboard.rng = random.Random(7)
        keyboard._ime_conversion_status = lambda: (0, 0)
        keyboard._restore_ime_status = lambda _status: None
        keyboard._foreground_keyboard_layout = lambda: 0
        keyboard._restore_input_language = lambda _layout: None
        keyboard._set_ime_native_mode = lambda _native: True
        keyboard._type_physical_char = lambda _char: True
        checks = 0

        def pause_callback() -> None:
            nonlocal checks
            checks += 1

        with patch("taskpilot.wininput.time.sleep") as sleep:
            keyboard.type_text("abcdefghijklmnopqrst", pause_callback=pause_callback)
        self.assertEqual(checks, 20)
        delays = [call.args[0] for call in sleep.call_args_list]
        self.assertLess(min(delays), 0.06)
        self.assertGreater(max(delays), 0.20)
        self.assertGreater(max(delays) - min(delays), 0.25)

    def test_chinese_typing_uses_pinyin_composition(self) -> None:
        self.assertEqual(pinyin_for_text("计算机学院"), "jisuanjixueyuan")
        word, end = next_chinese_word("计算机学院已经打开", 0)
        self.assertEqual(word, "计算机")
        self.assertEqual(end, len(word))
        keyboard = WindowsInput("自然")
        physical = []
        combos = []
        unicode_units = []
        keyboard._ime_conversion_status = lambda: (0, 0)
        keyboard._restore_ime_status = lambda _status: None
        keyboard._foreground_keyboard_layout = lambda: 0
        keyboard._restore_input_language = lambda _layout: None
        keyboard._set_ime_native_mode = lambda native: True
        keyboard._type_physical_char = (
            lambda char: physical.append(char) or True
        )
        keyboard._type_unicode_unit = (
            lambda unit: unicode_units.append(unit)
        )
        keyboard.press_combo = lambda combo: combos.append(combo)
        with patch("taskpilot.wininput.time.sleep"):
            keyboard.type_text("中")
        self.assertEqual(physical, list("zhong"))
        self.assertEqual(combos, ["esc"])
        self.assertEqual("".join(chr(unit) for unit in unicode_units), "中")

    def test_chinese_words_are_typed_without_long_model_pauses(self) -> None:
        keyboard = WindowsInput("自然")
        keyboard.rng = random.Random(9)
        physical = []
        combos = []
        unicode_units = []
        keyboard._ime_conversion_status = lambda: (0, 0)
        keyboard._restore_ime_status = lambda _status: None
        keyboard._foreground_keyboard_layout = lambda: 0
        keyboard._restore_input_language = lambda _layout: None
        keyboard._set_ime_native_mode = lambda native: True
        keyboard._type_physical_char = (
            lambda char: physical.append(char) or True
        )
        keyboard._type_unicode_unit = (
            lambda unit: unicode_units.append(unit)
        )
        keyboard.press_combo = lambda combo: combos.append(combo)
        with patch("taskpilot.wininput.time.sleep") as sleep:
            keyboard.type_text("计算机学院")
        delays = [call.args[0] for call in sleep.call_args_list]
        self.assertLessEqual(max(delays), 0.30)
        self.assertEqual(
            "".join(chr(unit) for unit in unicode_units),
            "计算机学院",
        )
        self.assertEqual(combos, ["esc", "esc"])

    def test_source_fragment_typing_is_slower_and_variable(self) -> None:
        keyboard = WindowsInput("自然")
        keyboard.rng = random.Random(13)
        keyboard._ime_conversion_status = lambda: (0, 0)
        keyboard._restore_ime_status = lambda _status: None
        keyboard._foreground_keyboard_layout = lambda: 0
        keyboard._restore_input_language = lambda _layout: None
        keyboard._set_ime_native_mode = lambda _native: True
        physical = []
        unicode_units = []
        keyboard._type_physical_char = (
            lambda char: physical.append(char) or True
        )
        keyboard._type_unicode_unit = (
            lambda unit: unicode_units.append(unit)
        )
        source_text = "Math.abs(dLeft-dRight).trim()"
        with patch("taskpilot.wininput.time.sleep") as sleep:
            keyboard.type_text(
                source_text,
                source_edit=True,
            )
        delays = [call.args[0] for call in sleep.call_args_list]
        self.assertLess(min(delays), 0.10)
        self.assertGreater(max(delays), 0.25)
        self.assertGreater(max(delays) - min(delays), 0.20)
        self.assertEqual(physical, [])
        self.assertEqual(
            "".join(chr(unit) for unit in unicode_units),
            source_text,
        )
        self.assertFalse(keyboard._source_edit_typing)

    def test_chinese_typing_uses_visible_candidate_selection_when_available(
        self,
    ) -> None:
        keyboard = WindowsInput("自然")
        physical = []
        combos = []
        unicode_units = []
        keyboard._ime_conversion_status = lambda: (0, 0)
        keyboard._restore_ime_status = lambda _status: None
        keyboard._foreground_keyboard_layout = lambda: 0
        keyboard._restore_input_language = lambda _layout: None
        keyboard._set_ime_native_mode = lambda native: True
        keyboard._type_physical_char = (
            lambda char: physical.append(char) or True
        )
        keyboard._type_unicode_unit = (
            lambda unit: unicode_units.append(unit)
        )
        keyboard.press_combo = lambda combo: combos.append(combo)
        keyboard.ime_candidate_selector = lambda text, pinyin: True
        with patch("taskpilot.wininput.time.sleep"):
            keyboard.type_text("中")
        self.assertEqual(physical, list("zhong"))
        self.assertEqual(combos, [])
        self.assertEqual(unicode_units, [])

    def test_ascii_typing_uses_physical_key_events(self) -> None:
        keyboard = WindowsInput("自然")
        physical = []
        keyboard._ime_conversion_status = lambda: (0, 0)
        keyboard._restore_ime_status = lambda _status: None
        keyboard._foreground_keyboard_layout = lambda: 0
        keyboard._restore_input_language = lambda _layout: None
        keyboard._set_ime_native_mode = lambda native: True
        keyboard._type_physical_char = (
            lambda char: physical.append(char) or True
        )
        with patch("taskpilot.wininput.time.sleep"):
            keyboard.type_text("a1;")
        self.assertEqual(physical, ["a", "1", ";"])

    def test_typing_falls_back_to_language_switch_when_ime_context_is_unavailable(
        self,
    ) -> None:
        keyboard = WindowsInput("自然")
        languages = []
        keyboard._ime_conversion_status = lambda: None
        keyboard._restore_ime_status = lambda _status: None
        keyboard._foreground_keyboard_layout = lambda: 1033
        keyboard._restore_input_language = lambda _layout: None
        keyboard._set_ime_native_mode = lambda _native: False
        keyboard._activate_input_language = (
            lambda chinese: languages.append(chinese) or True
        )
        keyboard._type_physical_char = lambda _char: True
        keyboard._type_unicode_unit = lambda _unit: None
        keyboard.press_combo = lambda _combo: None
        with patch("taskpilot.wininput.time.sleep"):
            keyboard.type_text("a中")
        self.assertEqual(languages, [False, True])

    def test_task_folder_open_uses_the_exact_folder_path(self) -> None:
        folder = Path(r"C:\Users\example\Desktop\task\java")
        with patch("taskpilot.wininput.os.startfile") as startfile:
            open_folder_in_explorer(folder)
        startfile.assert_called_once_with(str(folder))

    def test_replace_current_line_selects_original_line_first(self) -> None:
        keyboard = WindowsInput("自然")
        repeats = []
        typed = []
        keyboard.press_repeat = (
            lambda key, count, pause_callback=None: repeats.append((key, count))
        )
        keyboard.type_text = (
            lambda text, pause_callback=None, source_edit=False: typed.append(text)
        )
        with patch("taskpilot.wininput.time.sleep"):
            keyboard.replace_current_line(
                "// BUG\\nint value = 2;",
                delete_count=18,
                current_line_length=18,
                current_column=1,
            )
        self.assertEqual(
            repeats,
            [("right", 18), ("backspace", 18)],
        )
        self.assertEqual(typed, ["// BUG\\nint value = 2;"])

    def test_replace_column_range_moves_and_deletes_only_target(self) -> None:
        keyboard = WindowsInput("自然")
        repeats = []
        typed = []
        keyboard.press_repeat = (
            lambda key, count, pause_callback=None: repeats.append((key, count))
        )
        keyboard.type_text = (
            lambda text, pause_callback=None, source_edit=False: typed.append(text)
        )
        with patch("taskpilot.wininput.time.sleep"):
            keyboard.replace_column_range(
                column_start=20,
                delete_count=2,
                text="<",
                current_column=10,
            )
        self.assertEqual(
            repeats,
            [("right", 10), ("right", 2), ("backspace", 2)],
        )
        self.assertEqual(typed, ["<"])

    def test_replace_column_range_moves_left_without_home_or_delete(self) -> None:
        keyboard = WindowsInput("自然")
        repeats = []
        typed = []
        keyboard.press_repeat = (
            lambda key, count, pause_callback=None: repeats.append((key, count))
        )
        keyboard.type_text = (
            lambda text, pause_callback=None, source_edit=False: typed.append(text)
        )
        with patch("taskpilot.wininput.time.sleep"):
            keyboard.replace_column_range(
                column_start=4,
                delete_count=2,
                text=">",
                current_column=9,
            )
        self.assertEqual(repeats, [("left", 5), ("right", 2), ("backspace", 2)])
        self.assertEqual(typed, [">"])

    def test_source_replacement_types_only_the_minimal_difference(self) -> None:
        keyboard = WindowsInput("自然")
        repeats = []
        typed = []
        keyboard.press_repeat = (
            lambda key, count, pause_callback=None: repeats.append((key, count))
        )
        keyboard.type_text = (
            lambda text, pause_callback=None, source_edit=False: typed.append(text)
        )
        old_text = "double diff   = dLeft - dRight;"
        new_text = "double diff   = Math.abs(dLeft - dRight);"
        with patch("taskpilot.wininput.time.sleep"):
            keyboard.replace_column_range(
                column_start=1,
                delete_count=len(old_text),
                text=new_text,
                current_column=1,
                old_text=old_text,
            )
        self.assertEqual("".join(typed), "Math.abs()")
        self.assertNotIn(("backspace", 1), repeats)

    def test_comment_insertion_uses_relative_arrows_only(self) -> None:
        keyboard = WindowsInput("自然")
        repeats = []
        typed = []
        keyboard.press_repeat = (
            lambda key, count, pause_callback=None: repeats.append((key, count))
        )
        keyboard.type_text = (
            lambda text, pause_callback=None, source_edit=False: typed.append(text)
        )
        with patch("taskpilot.wininput.time.sleep"):
            keyboard.insert_comment_above(
                "// BUG: boundary is off by one",
                current_column=8,
            )
        self.assertEqual(
            repeats,
            [("left", 7), ("enter", 1), ("up", 1)],
        )
        self.assertEqual(typed, ["// BUG: boundary is off by one"])

    def test_source_range_execution_never_inserts_comment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_path = Path(directory) / "task.txt"
            task_path.write_text("修复 bug 并标注注释", encoding="utf-8")
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            decision = parse_decision(
                json.dumps(
                    {
                        "thought": "替换循环条件",
                        "action": {
                            "type": "replace_range",
                            "line_number": 61,
                            "editor_line_number": 61,
                            "column_start": 31,
                            "current_column": 31,
                            "caret_align_delta": 1,
                            "delete_count": 2,
                            "old_text": "<=",
                            "text": "<",
                            "comment": "// BUG: loop boundary is off by one",
                            "insert_comment": True,
                        },
                    },
                    ensure_ascii=False,
                )
            )
            keyboard = WindowsInput("自然")
            calls = []
            repeats = []
            keyboard.press_repeat = (
                lambda key, count, pause_callback=None:
                repeats.append((key, count))
            )
            keyboard.replace_column_range = (
                lambda column_start, delete_count, text, current_column, old_text="", pause_callback=None:
                calls.append(("replace", column_start, delete_count, text, current_column))
            )
            keyboard.insert_comment_above = (
                lambda comment, current_column, pause_callback=None:
                calls.append(("comment", comment, current_column))
            )
            caret_before = CaretInfo(
                source="Notepad3 Scintilla",
                screen_x=400,
                screen_y=500,
                line=61,
                column=31,
            )
            caret_after = CaretInfo(
                source="Notepad3 Scintilla",
                screen_x=406,
                screen_y=500,
                line=61,
                column=32,
            )
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            with (
                patch(
                    "taskpilot.agent.detect_editor_caret",
                    side_effect=[caret_before, caret_after],
                ),
                patch("taskpilot.agent.time.sleep"),
            ):
                inserted = runner._execute(decision, frame, keyboard, True)
        self.assertFalse(inserted)
        self.assertEqual(
            calls,
            [
                ("replace", 31, 2, "<", 31),
            ],
        )
        self.assertEqual(repeats, [("down", 1)])

    def test_structured_fragment_replacement_deletes_whole_old_fragment(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_path = Path(directory) / "task.txt"
            task_path.write_text("补全接口", encoding="utf-8")
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            decision = parse_decision(
                json.dumps(
                    {
                        "thought": "逐行写入",
                        "action": {
                            "type": "replace_range",
                            "line_number": 79,
                            "editor_line_number": 79,
                            "column_start": 5,
                            "current_column": 5,
                            "delete_count": 20,
                            "old_text": "return oldPlaceholder();",
                            "text": "const body = await readBody(req);",
                            "replace_whole_fragment": True,
                        },
                    }
                )
            )
            keyboard = WindowsInput("自然")
            captured = []
            keyboard.replace_column_range = (
                lambda column_start, delete_count, text, current_column,
                old_text="", pause_callback=None: captured.append(
                    (column_start, delete_count, text, old_text)
                )
            )
            caret = CaretInfo(
                source="VSCode status bar",
                screen_x=500,
                screen_y=500,
                line=79,
                column=5,
            )
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            with patch(
                "taskpilot.agent.detect_editor_caret",
                return_value=caret,
            ):
                runner._execute(decision, frame, keyboard, True)
        self.assertEqual(
            captured,
            [
                (
                    5,
                    20,
                    "const body = await readBody(req);",
                    "",
                )
            ],
        )

    def test_source_range_execution_aligns_far_visible_caret(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_path = Path(directory) / "task.txt"
            task_path.write_text("修复 bug", encoding="utf-8")
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            decision = parse_decision(
                json.dumps(
                    {
                        "thought": "替换循环条件",
                        "action": {
                            "type": "replace_range",
                            "line_number": 61,
                            "editor_line_number": 61,
                            "column_start": 31,
                            "caret_align_delta": -69,
                            "current_column": 31,
                            "delete_count": 2,
                            "old_text": "<=",
                            "text": "<",
                        },
                    },
                    ensure_ascii=False,
                )
            )
            keyboard = WindowsInput("自然")
            repeats = []
            replacements = []
            keyboard.press_repeat = (
                lambda key, count, pause_callback=None:
                repeats.append((key, count))
            )
            keyboard.replace_column_range = (
                lambda column_start, delete_count, text, current_column,
                old_text="", pause_callback=None:
                replacements.append(
                    (column_start, delete_count, text, current_column)
                )
            )
            target_caret = CaretInfo(
                source="Notepad3 Scintilla",
                screen_x=400,
                screen_y=300,
                line=61,
                column=31,
            )
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            with (
                patch(
                    "taskpilot.agent.detect_editor_caret",
                    return_value=target_caret,
                ),
                patch("taskpilot.agent.time.sleep"),
            ):
                inserted = runner._execute(decision, frame, keyboard, True)
        self.assertFalse(inserted)
        self.assertEqual(repeats, [("up", 69)])
        self.assertEqual(replacements, [(31, 2, "<", 31)])

    def test_structured_source_edits_are_applied_sequentially(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修改两处数字", encoding="utf-8")
            source = root / "src" / "Example.java"
            source.parent.mkdir()
            source.write_text(
                "class Example {\n    int first = 1;\n    int second = 2;\n}\n",
                encoding="utf-8",
            )
            content = read_task(task_path)
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            plan = TaskPlan(
                goal="修改两处数字",
                planned_edits=["第一处", "第二处"],
                edits=[
                    PlannedEdit(
                        "src\\Example.java",
                        2,
                        "int first = 1;",
                        "int first = 10;",
                        "//缺陷:first",
                        auto_comment=False,
                    ),
                    PlannedEdit(
                        "src\\Example.java",
                        3,
                        "int second = 2;",
                        "int second = 20;",
                        "",
                        auto_comment=False,
                    ),
                ],
            )
            keyboard = WindowsInput("自然")
            keyboard.click = lambda *args, **kwargs: None
            keyboard.press_combo = lambda _keys: None
            caret = CaretInfo(
                source="Notepad3 Scintilla",
                screen_x=100,
                screen_y=100,
                line=2,
                column=1,
            )
            second_caret = CaretInfo(
                source="Notepad3 Scintilla",
                screen_x=100,
                screen_y=119,
                line=3,
                column=1,
            )

            def fake_execute(decision, _frame, _keyboard, _source_mode):
                line_number = int(decision.action.number("line_number"))
                lines = source.read_text(encoding="utf-8").splitlines()
                replacement = decision.action.raw.get(
                    "full_text",
                    decision.action.text("text"),
                )
                lines[line_number - 1] = lines[line_number - 1].replace(
                    decision.action.text("old_text"),
                    replacement,
                )
                source.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return False

            runner._execute = fake_execute
            runner._ensure_structured_source_file = (
                lambda _path, _keyboard: True
            )
            runner._ensure_structured_input_focus = lambda *_args: True
            runner._wait_if_paused = lambda: None
            runner._type_structured_remainder = (
                lambda _keyboard, _replacement, *_args: None
            )
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            with (
                patch(
                    "taskpilot.agent.detect_editor_caret",
                    side_effect=[caret, caret, second_caret],
                ),
                patch(
                    "taskpilot.agent.foreground_window_title",
                    return_value="PaddleBalance.java [test] - Notepad3",
                ),
                patch(
                    "taskpilot.agent.foreground_notepad3_save_button",
                    return_value=(50, 50),
                ),
            ):
                applied, errors = runner._apply_structured_source_edits(
                    content,
                    plan,
                    keyboard,
                    frame,
                )
                updated = source.read_text(encoding="utf-8")
        self.assertEqual(applied, 2)
        self.assertEqual(errors, [])
        self.assertIn("int first=10;", updated)
        self.assertIn("int second=20;", updated)
        self.assertEqual(plan.completed_indices, {1, 2})

    def test_structured_source_edit_saves_and_verifies_in_vscode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修复响应状态码", encoding="utf-8")
            source = root / "backend" / "server.js"
            source.parent.mkdir()
            source.write_text(
                "function handle(res) {\n"
                "  return send(res, 501, 'NOT_IMPLEMENTED');\n"
                "}\n",
                encoding="utf-8",
            )
            content = read_task(task_path)
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            plan = TaskPlan(
                goal="修复响应状态码",
                planned_edits=["第 2 行改为 201"],
                edits=[
                    PlannedEdit(
                        "backend\\server.js",
                        2,
                        "return send(res, 501, 'NOT_IMPLEMENTED');",
                        "const data = { id: 1 };\n"
                        "  return send(res, 201, data);",
                        "",
                        auto_comment=False,
                    )
                ],
            )
            keyboard = WindowsInput("自然")
            keyboard.click = lambda *args, **kwargs: None
            saved_shortcuts: list[str] = []
            keyboard.press_combo = lambda keys: saved_shortcuts.append(keys)
            caret = CaretInfo(
                source="VSCode status bar",
                screen_x=700,
                screen_y=300,
                line=2,
                column=3,
            )

            def fake_execute(decision, _frame, _keyboard, _source_mode):
                line_number = int(decision.action.number("line_number"))
                lines = source.read_text(encoding="utf-8").splitlines()
                replacement = decision.action.raw.get(
                    "full_text",
                    decision.action.text("text"),
                )
                lines[line_number - 1] = lines[line_number - 1].replace(
                    decision.action.text("old_text"),
                    replacement,
                )
                source.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return False

            runner._execute = fake_execute
            runner._ensure_structured_source_file = (
                lambda _path, _keyboard: True
            )
            runner._ensure_structured_input_focus = lambda *_args: True
            runner._type_structured_remainder = (
                lambda _keyboard, _replacement, *_args: None
            )
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            with (
                patch("taskpilot.agent.detect_editor_caret", return_value=caret),
                patch(
                    "taskpilot.agent.editor_line_screen_point",
                    return_value=(700, 300),
                ),
                patch(
                    "taskpilot.agent.foreground_window_title",
                    return_value="server.js - Visual Studio Code",
                ),
            ):
                applied, errors = runner._apply_structured_source_edits(
                    content,
                    plan,
                    keyboard,
                    frame,
                )
                updated = source.read_text(encoding="utf-8")
        self.assertEqual(applied, 1)
        self.assertEqual(errors, [])
        self.assertEqual(saved_shortcuts, ["esc", "ctrl+s"])
        self.assertIn("const data={id:1};", updated)
        self.assertIn("return send(res,201,data);", updated)
        self.assertEqual(plan.completed_indices, {1})

    def test_structured_edit_replaces_only_todo_marked_body(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("补全后台接口", encoding="utf-8")
            source = root / "backend" / "server.js"
            source.parent.mkdir()
            source.write_text(
                "async function handle(req,res){\n"
                "  if(p==='/api/customers'&&method==='POST'){\n"
                "    // >>> 在此处开始编写 TODO-1 的后台接口代码 <<<\n"
                "    return send(res,501,{ok:false});\n"
                "    // >>> TODO-1 后台接口代码结束 <<<\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            content = read_task(task_path)
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            plan = TaskPlan(
                goal="补全后台接口",
                planned_edits=["补全 POST /api/customers"],
                edits=[
                    PlannedEdit(
                        "backend\\server.js",
                        3,
                        "// >>> 在此处开始编写 TODO-1 的后台接口代码 <<<",
                        (
                            "  const body=await readBody(req);\n"
                            "  return send(res,201,{data:body});"
                        ),
                        "",
                        auto_comment=False,
                    )
                ],
            )
            keyboard = WindowsInput("自然")
            keyboard.press_combo = lambda _keys: None
            captured: list[tuple[int, int, str]] = []
            runner._ensure_structured_source_file = (
                lambda _path, _keyboard: True
            )
            runner._ensure_structured_input_focus = lambda *_args: True
            runner._wait_if_paused = lambda: None
            runner._type_structured_remainder = (
                lambda _keyboard, _replacement, *_args: None
            )

            def replace_section(
                _keyboard,
                _path,
                start_line,
                end_line,
                replacement,
            ):
                captured.append((start_line, end_line, replacement))
                lines = source.read_text(encoding="utf-8").splitlines()
                lines[start_line:end_line - 1] = replacement.splitlines()
                source.write_text("\n".join(lines) + "\n", encoding="utf-8")

            runner._replace_todo_section = replace_section
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            with patch(
                "taskpilot.agent.foreground_window_title",
                return_value="server.js - Visual Studio Code",
            ):
                applied, errors = runner._apply_structured_source_edits(
                    content,
                    plan,
                    keyboard,
                    frame,
                )
            updated = source.read_text(encoding="utf-8")
        self.assertEqual(errors, [])
        self.assertEqual(applied, 1)
        self.assertEqual(captured[0][0:2], (3, 5))
        self.assertIn("const body=await readBody(req);", captured[0][2])
        self.assertIn(">>> 在此处开始编写 TODO-1", updated)
        self.assertIn(">>> TODO-1 后台接口代码结束", updated)
        self.assertIn("return send(res,201,{data:body});", updated)
        self.assertNotIn("return send(res,501", updated)

    def test_partial_todo_edits_preserve_existing_user_code(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修正前端保存逻辑", encoding="utf-8")
            source = root / "frontend" / "js" / "app.js"
            source.parent.mkdir(parents=True)
            source.write_text(
                "function save() {\n"
                "  // >>> 在此处开始编写 TODO-1 的前端代码 <<<\n"
                "  const phone=document.getElementById('phone');\n"
                "  phoneError.hidden=false;\n"
                "  phoneError.hidden=true;\n"
                "  // >>> TODO-1 前端代码结束 <<<\n"
                "}\n",
                encoding="utf-8",
            )
            content = read_task(task_path)
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=queue.Queue(),
            )
            plan = TaskPlan(
                goal="修正前端保存逻辑",
                planned_edits=["修正校验显示", "修正校验隐藏", "已满足项"],
            )
            keyboard = WindowsInput("自然")
            keyboard.press_combo = lambda _keys: None
            snapshots: list[str] = []

            class DynamicClient:
                def create_next_source_edit(
                    self,
                    _content,
                    current_source,
                    _plan,
                ):
                    snapshots.append(current_source)
                    if "phoneError.hidden=false;" in current_source:
                        return (
                            1,
                            PlannedEdit(
                                r"frontend\js\app.js",
                                4,
                                "phoneError.hidden=false;",
                                "phoneError.classList.add('show');",
                                "",
                                auto_comment=False,
                            ),
                        )
                    if "phoneError.hidden=true;" in current_source:
                        return (
                            2,
                            PlannedEdit(
                                r"frontend\js\app.js",
                                5,
                                "phoneError.hidden=true;",
                                "phoneError.classList.remove('show');",
                                "",
                                auto_comment=False,
                            ),
                        )
                    if "phoneError.classList.remove('show');" in current_source:
                        return (3, None)
                    return None

            dynamic_client = DynamicClient()

            def fake_execute(decision, _frame, _keyboard, _source_mode):
                line_number = int(decision.action.number("line_number"))
                lines = source.read_text(encoding="utf-8").splitlines()
                replacement = decision.action.raw.get(
                    "full_text",
                    decision.action.text("text"),
                )
                lines[line_number - 1] = lines[line_number - 1].replace(
                    decision.action.text("old_text"),
                    replacement,
                )
                source.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return False

            runner._execute = fake_execute
            runner._ensure_structured_source_file = (
                lambda _path, _keyboard: True
            )
            runner._ensure_structured_input_focus = lambda *_args: True
            runner._wait_if_paused = lambda: None
            runner._wait_source_line_rest_if_due = lambda: None
            runner._type_structured_remainder = (
                lambda _keyboard, _replacement, *_args: None
            )
            runner._position_editor_at_line = (
                lambda _keyboard, line, column: CaretInfo(
                    source="VSCode status bar",
                    screen_x=700,
                    screen_y=300,
                    line=line,
                    column=column,
                )
            )
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            with (
                patch(
                    "taskpilot.agent.foreground_window_title",
                    return_value="app.js - Visual Studio Code",
                ),
                patch(
                    "taskpilot.agent.javascript_syntax_error",
                    return_value="",
                ),
                patch(
                    "taskpilot.agent.structured_line_mismatches",
                    return_value=[],
                ),
            ):
                applied, errors = runner._apply_structured_source_edits(
                    content,
                    plan,
                    keyboard,
                    frame,
                    dynamic_client,
                )
            updated = source.read_text(encoding="utf-8")

        self.assertEqual(errors, [])
        self.assertEqual(applied, 2)
        self.assertIn("const phone=document.getElementById('phone');", updated)
        self.assertIn("phoneError.classList.add('show');", updated)
        self.assertIn("phoneError.classList.remove('show');", updated)
        self.assertNotIn("phoneError.hidden=false;", updated)
        self.assertNotIn("phoneError.hidden=true;", updated)
        self.assertEqual(len(snapshots), 3)
        self.assertIn("phoneError.classList.add('show');", snapshots[1])
        self.assertIn("phoneError.hidden=true;", snapshots[1])
        self.assertEqual(plan.completed_indices, {1, 2, 3})

    def test_structured_remainder_is_typed_one_code_line_at_a_time(self) -> None:
        runner = DesktopAgentRunner(
            task_path=Path("task.txt"),
            config=AppConfig(),
            api_key="test-key",
            dry_run=False,
            event_queue=queue.Queue(),
        )
        keyboard = WindowsInput("自然")
        actions: list[tuple[str, object]] = []
        keyboard.press_repeat = (
            lambda key, count, pause_callback=None: actions.append(
                ("press", (key, count))
            )
        )
        keyboard.type_text = (
            lambda text, pause_callback=None, source_edit=False: actions.append(
                ("type", text)
            )
        )
        keyboard.press_combo = lambda keys: actions.append(("combo", keys))
        replacement = (
            "if (!body) {\n"
            "  return send(res, 400);\n"
            "}\n"
            "return send(res, 201, body);"
        )
        line_reads = iter([
            (79, 1),
            (80, 5),
            (80, 1),
            (81, 3),
            (81, 1),
            (82, 3),
            (82, 1),
        ])
        def read_caret() -> CaretInfo:
            line, column = next(line_reads)
            return CaretInfo(
                "VSCode status bar",
                0,
                0,
                line=line,
                column=column,
            )
        with (
            patch.object(runner.stop_event, "wait", return_value=False),
            patch(
                "taskpilot.agent.foreground_window_title",
                return_value="server.js - Visual Studio Code",
            ),
            patch(
                "taskpilot.agent.detect_editor_caret",
                side_effect=read_caret,
            ),
        ):
            runner._type_structured_remainder(keyboard, replacement)
        self.assertEqual(
            actions,
            [
                ("combo", "esc"),
                ("combo", "esc"),
                ("press", ("enter", 1)),
                ("combo", "esc"),
                ("type", "return send(res, 400);"),
                ("combo", "esc"),
                ("combo", "esc"),
                ("press", ("enter", 1)),
                ("combo", "esc"),
                ("type", "}"),
                ("combo", "esc"),
                ("combo", "esc"),
                ("press", ("enter", 1)),
                ("combo", "esc"),
                ("type", "return send(res, 201, body);"),
                ("combo", "esc"),
            ],
        )

    def test_vscode_newline_retries_until_line_advances(self) -> None:
        runner = DesktopAgentRunner(
            task_path=Path("task.txt"),
            config=AppConfig(),
            api_key="test-key",
            dry_run=False,
            event_queue=queue.Queue(),
        )
        keyboard = WindowsInput("自然")
        enters: list[tuple[str, int]] = []
        keyboard.press_combo = lambda _keys: None
        keyboard.press_repeat = (
            lambda key, count, pause_callback=None: enters.append((key, count))
        )
        reads = iter([
            CaretInfo("VSCode status bar", 0, 0, line=10, column=1),
            CaretInfo("VSCode status bar", 0, 0, line=11, column=1),
        ])
        with (
            patch.object(runner.stop_event, "wait", return_value=False),
            patch(
                "taskpilot.agent.detect_editor_caret",
                side_effect=lambda: next(reads),
            ),
        ):
            next_line = runner._press_verified_editor_newline(
                keyboard,
                10,
            )
        self.assertEqual(next_line, (11, 1))
        self.assertEqual(enters, [("enter", 1), ("enter", 1)])

    def test_vscode_newline_falls_back_to_insert_line_below(self) -> None:
        runner = DesktopAgentRunner(
            task_path=Path("task.txt"),
            config=AppConfig(),
            api_key="test-key",
            dry_run=False,
            event_queue=queue.Queue(),
        )
        keyboard = WindowsInput("自然")
        combos: list[str] = []
        enters: list[tuple[str, int]] = []
        keyboard.press_combo = lambda keys: combos.append(keys)
        keyboard.press_repeat = (
            lambda key, count, pause_callback=None: enters.append((key, count))
        )
        reads = iter([
            CaretInfo("VSCode status bar", 0, 0, line=100, column=46),
            CaretInfo("VSCode status bar", 0, 0, line=100, column=46),
            CaretInfo("VSCode status bar", 0, 0, line=100, column=46),
            CaretInfo("VSCode status bar", 0, 0, line=101, column=1),
        ])
        with (
            patch.object(runner.stop_event, "wait", return_value=False),
            patch(
                "taskpilot.agent.foreground_window_title",
                return_value="server.js - Visual Studio Code",
            ),
            patch(
                "taskpilot.agent.detect_editor_caret",
                side_effect=lambda: next(reads),
            ),
        ):
            next_line = runner._press_verified_editor_newline(
                keyboard,
                100,
            )
        self.assertEqual(next_line, (101, 1))
        self.assertEqual(enters, [("enter", 1), ("enter", 1), ("enter", 1)])
        self.assertEqual(combos.count("ctrl+enter"), 1)

    def test_structured_input_refocuses_target_file(self) -> None:
        runner = DesktopAgentRunner(
            task_path=Path("task.txt"),
            config=AppConfig(),
            api_key="test-key",
            dry_run=False,
            event_queue=queue.Queue(),
        )
        keyboard = WindowsInput("自然")
        with (
            patch(
                "taskpilot.agent.foreground_window_title",
                side_effect=[
                    "ChatGPT",
                    "server.js - Visual Studio Code",
                ],
            ),
            patch(
                "taskpilot.agent.editor_window_is_open",
                return_value=True,
            ),
            patch(
                "taskpilot.agent.focus_source_editor_window",
                return_value=True,
            ) as focus,
            patch.object(runner.stop_event, "wait", return_value=False),
        ):
            self.assertTrue(
                runner._ensure_structured_input_focus(
                    keyboard,
                    Path("server.js"),
                )
            )
        focus.assert_called_once()

    def test_todo_section_replacement_keeps_markers(self) -> None:
        runner = DesktopAgentRunner(
            task_path=Path("task.txt"),
            config=AppConfig(),
            api_key="test-key",
            dry_run=False,
            event_queue=queue.Queue(),
        )
        keyboard = WindowsInput("自然")
        actions: list[tuple[str, object]] = []
        keyboard.press_combo = lambda keys: actions.append(("combo", keys))
        keyboard.select_lines_down = (
            lambda count, pause_callback=None, include_line_end=True: actions.append(
                ("select", (count, include_line_end))
            )
        )
        keyboard.type_text = (
            lambda text, pause_callback=None, source_edit=False: actions.append(
                ("type", text)
            )
        )
        carets = iter([
            CaretInfo("VSCode status bar", 0, 0, line=3, column=1),
            CaretInfo("VSCode status bar", 0, 0, line=2, column=1),
        ])
        typed_remainder: list[tuple[str, Path | None]] = []
        with (
            patch.object(
                runner,
                "_position_editor_at_line",
                side_effect=lambda *_args, **_kwargs: next(carets),
            ),
            patch(
                "taskpilot.agent.foreground_window_title",
                return_value="server.js - Visual Studio Code",
            ),
            patch.object(
                runner,
                "_type_structured_remainder",
                side_effect=lambda _keyboard, text, path=None: (
                    typed_remainder.append((text, path))
                ),
            ),
            patch.object(runner.stop_event, "wait", return_value=False),
        ):
            runner._replace_todo_section(
                keyboard,
                Path("server.js"),
                2,
                5,
                "  const body=await readBody(req);\n"
                "  return send(res,201,body);",
            )
        self.assertIn(("select", (2, False)), actions)
        self.assertIn(("combo", "enter"), actions)
        self.assertIn(("type", "const body=await readBody(req);"), actions)
        self.assertEqual(typed_remainder[0][1], Path("server.js"))

    def test_structured_indentation_is_rebuilt_from_brace_depth(self) -> None:
        source = (
            "const body=await readBody(req);\n"
            "    if(!body){\n"
            "        return send(res,400);\n"
            "    }\n"
            "    return send(res,201);"
        )
        self.assertEqual(
            normalize_structured_indentation(source, "    ", indent_width=2),
            "const body=await readBody(req);\n"
            "    if(!body){\n"
            "      return send(res,400);\n"
            "    }\n"
            "    return send(res,201);",
        )

    def test_structured_line_drift_finds_single_bad_line(self) -> None:
        expected = (
            "const created=await request('POST','/api/customers');"
            "\nassert('POST /api/customers 合法手机号 -> 201',created.status===201);"
            "\nconst detail=await request('GET','/api/customers/'+created.body.data.id);"
        )
        saved = (
            "function run() {\n"
            "  const created=await request('POST','/api/customers');\n"
            "  assert('POST /ap  i/customers 合法手机号 -> 201',created.status===201);\n"
            "  const detail=await request('GET','/api/customers/'+created.body.data.id);\n"
            "}\n"
        )
        self.assertEqual(
            structured_line_mismatches(saved, expected, 2),
            [
                (
                    1,
                    "assert('POST /api/customers 合法手机号 -> 201',"
                    "created.status===201);",
                )
            ],
        )

    def test_structured_line_repair_deletes_the_full_original_line(self) -> None:
        runner = DesktopAgentRunner(
            task_path=Path("task.txt"),
            config=AppConfig(),
            api_key="test-key",
            dry_run=False,
            event_queue=queue.Queue(),
        )
        keyboard = WindowsInput("自然")
        actions: list[tuple[str, object]] = []
        keyboard.click = lambda x, y: actions.append(("click", (x, y)))
        keyboard.press_combo = lambda keys: actions.append(("combo", keys))
        keyboard.press_repeat = (
            lambda key, count, pause_callback=None: actions.append(
                ("press", (key, count))
            )
        )
        keyboard.type_text = (
            lambda text, pause_callback=None, source_edit=False: actions.append(
                ("type", text)
            )
        )
        saved = (
            "function run() {\n"
            "  const ok=true;\n"
            "  assert('bad  label',ok);\n"
            "}\n"
        )
        expected_line = "  assert('bad label',ok);"
        with (
            patch(
                "taskpilot.agent.editor_line_screen_point",
                return_value=(700, 300),
            ),
            patch(
                "taskpilot.agent.detect_editor_caret",
                return_value=CaretInfo(
                    "Notepad3 Scintilla",
                    700,
                    300,
                    line=3,
                    column=1,
                ),
            ),
            patch(
                "taskpilot.agent.foreground_window_title",
                return_value="api.test.js - Notepad3",
            ),
            patch(
                "taskpilot.agent.foreground_notepad3_save_button",
                return_value=(900, 40),
            ),
            patch.object(runner.stop_event, "wait", return_value=False),
        ):
            runner._repair_structured_line_drift(
                keyboard,
                saved,
                2,
                [(1, expected_line)],
            )
        self.assertIn(("combo", "home"), actions)
        self.assertIn(("combo", "shift+end"), actions)
        self.assertIn(("combo", "backspace"), actions)
        self.assertIn(("type", expected_line), actions)
        self.assertEqual(actions[-1], ("click", (900, 40)))

    def test_vscode_drift_repair_uses_go_to_line_fallback(self) -> None:
        runner = DesktopAgentRunner(
            task_path=Path("task.txt"),
            config=AppConfig(),
            api_key="test-key",
            dry_run=False,
            event_queue=queue.Queue(),
        )
        keyboard = WindowsInput("自然")
        actions: list[tuple[str, object]] = []
        keyboard.click = lambda x, y: actions.append(("click", (x, y)))
        keyboard.press_combo = lambda keys: actions.append(("combo", keys))
        keyboard.press_repeat = (
            lambda key, count, pause_callback=None: actions.append(
                ("press", (key, count))
            )
        )
        keyboard.type_text = (
            lambda text, pause_callback=None, source_edit=False: actions.append(
                ("type", text)
            )
        )
        carets = iter(
            [
                CaretInfo("VSCode status bar", 700, 300, line=111, column=1),
                CaretInfo("VSCode status bar", 700, 300, line=111, column=1),
                CaretInfo("VSCode status bar", 700, 300, line=111, column=1),
                CaretInfo("VSCode status bar", 700, 300, line=111, column=1),
                CaretInfo("VSCode status bar", 700, 300, line=57, column=1),
            ]
        )
        with (
            patch(
                "taskpilot.agent.editor_line_screen_point",
                return_value=(700, 300),
            ),
            patch(
                "taskpilot.agent.detect_editor_caret",
                side_effect=lambda: next(carets),
            ),
            patch(
                "taskpilot.agent.foreground_window_title",
                return_value="app.js - Visual Studio Code",
            ),
            patch.object(runner.stop_event, "wait", return_value=False),
        ):
            caret = runner._position_editor_at_line(keyboard, 57)
        self.assertIsNotNone(caret)
        assert caret is not None
        self.assertEqual(caret.line, 57)
        self.assertIn(("combo", "ctrl+g"), actions)
        self.assertIn(("type", "57"), actions)

    def test_saved_code_block_ignores_inserted_whitespace_only(self) -> None:
        expected = "assert('POST /api/customers ok',done);"
        self.assertTrue(
            contains_human_code_block(
                "function run() {\n  assert('POST /ap  i/customers ok',done);\n}\n",
                expected,
            )
        )
        self.assertFalse(
            contains_human_code_block(
                "function run() {\n  assert('POST /api/custmers ok',done);\n}\n",
                expected,
            )
        )
        similar = human_code_block_similarity(
            "/* file header */\n"
            "const unrelated=1;\n"
            "function run() {\n"
            "  assert('POST /api/customers ok',done);\n"
            "  btnSave.addEventListener('click',save);\n"
            "  saveResult.hidden=false;\n"
            "  saveResult.textContent='保存失败:'+err.message;\n"
            "}\n",
            "function run() {\n"
            "  assert('POST /api/customers ok',done);\n"
            "  btnSave.addEventListener('click',save);\n"
            "  saveResult.hidden=false;\n"
            "  saveResult.textContent='请求异常:'+err.message;\n"
            "}\n",
        )
        self.assertEqual(similar, 1.0)
        changed_structure = human_code_block_similarity(
            "function run() {\n"
            "  assert('POST /api/customers ok',done);\n"
            "  btnSave.addEventListener('click',save);\n"
            "  saveResult.hidden=true;\n"
            "}\n",
            "function run() {\n"
            "  assert('POST /api/customers ok',done);\n"
            "  btnSave.addEventListener('click',save);\n"
            "  saveResult.hidden=false;\n"
            "}\n",
        )
        self.assertLess(changed_structure, 0.985)

    def test_extra_closing_brace_after_structured_block_is_detected(
        self,
    ) -> None:
        expected = (
            "const body = parse(req);\n"
            "if (!body) {\n"
            "  return send(res, 400);\n"
            "}\n"
            "return send(res, 201, body);"
        )
        saved = (
            "function handle(res) {\n"
            "  const body = parse(req);\n"
            "  if (!body) {\n"
            "    return send(res, 400);\n"
            "  }\n"
            "  return send(res, 201, body);\n"
            "    }\n"
            "  // TODO end\n"
            "}\n"
        )
        self.assertEqual(
            extra_closing_line_after_block(saved, expected),
            (6, 5),
        )

    def test_editor_generated_call_closer_can_complete_unbalanced_block(
        self,
    ) -> None:
        expected = (
            "btnSave.addEventListener('click',function(){"
            "\n  Api.post('/api/customers',payload).then(function(res){"
            "\n    show(res);"
            "\n  });"
        )
        saved = expected + "\n});"
        completed = completed_closing_line_after_block(saved, expected)
        self.assertIsNotNone(completed)
        replacement, line_index = completed
        self.assertEqual(replacement, saved)
        self.assertEqual(line_index, 4)

    def test_structured_source_edits_pause_between_items(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修改两处数字", encoding="utf-8")
            source = root / "src" / "Example.java"
            source.parent.mkdir()
            source.write_text(
                "class Example {\n    int first = 1;\n    int second = 2;\n}\n",
                encoding="utf-8",
            )
            content = read_task(task_path)
            events: queue.Queue[AgentEvent] = queue.Queue()
            runner = DesktopAgentRunner(
                task_path=task_path,
                config=AppConfig(task_folder=directory),
                api_key="test-key",
                dry_run=False,
                event_queue=events,
            )
            plan = TaskPlan(
                goal="修改两处数字",
                planned_edits=["第一处", "第二处"],
                edits=[
                    PlannedEdit(
                        "src\\Example.java",
                        2,
                        "int first = 1;",
                        "int first = 10;",
                        "",
                        auto_comment=False,
                    ),
                    PlannedEdit(
                        "src\\Example.java",
                        3,
                        "int second = 2;",
                        "int second = 20;",
                        "",
                        auto_comment=False,
                    ),
                ],
            )
            keyboard = WindowsInput("自然")
            keyboard.click = lambda *args, **kwargs: None
            keyboard.press_combo = lambda _keys: None
            caret = CaretInfo(
                source="Notepad3 Scintilla",
                screen_x=100,
                screen_y=100,
                line=2,
                column=1,
            )
            second_caret = CaretInfo(
                source="Notepad3 Scintilla",
                screen_x=100,
                screen_y=119,
                line=3,
                column=1,
            )
            pause_result = []

            def fake_execute(decision, _frame, _keyboard, _source_mode):
                line_number = int(decision.action.number("line_number"))
                lines = source.read_text(encoding="utf-8").splitlines()
                lines[line_number - 1] = lines[line_number - 1].replace(
                    decision.action.text("old_text"),
                    decision.action.text("text"),
                )
                source.write_text("\n".join(lines) + "\n", encoding="utf-8")
                if line_number == 2:
                    pause_result.append(runner.toggle_pause())
                return False

            def resume_when_paused() -> None:
                for _ in range(1000):
                    if runner.pause_controller.is_paused():
                        runner.pause_controller.toggle()
                        return
                    time.sleep(0.005)

            runner._execute = fake_execute
            runner._ensure_structured_source_file = (
                lambda _path, _keyboard: True
            )
            runner._ensure_structured_input_focus = lambda *_args: True
            runner._type_structured_remainder = (
                lambda _keyboard, _replacement, *_args: None
            )
            resume_thread = threading.Thread(target=resume_when_paused, daemon=True)
            resume_thread.start()
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            with (
                patch(
                    "taskpilot.agent.detect_editor_caret",
                    side_effect=[caret, caret, second_caret],
                ),
                patch(
                    "taskpilot.agent.foreground_window_title",
                    return_value="PaddleBalance.java [test] - Notepad3",
                ),
                patch(
                    "taskpilot.agent.foreground_notepad3_save_button",
                    return_value=(50, 50),
                ),
            ):
                applied, errors = runner._apply_structured_source_edits(
                    content,
                    plan,
                    keyboard,
                    frame,
                )
                updated = source.read_text(encoding="utf-8")
            resume_thread.join(timeout=1.0)
        self.assertEqual(pause_result, ["pending"])
        self.assertEqual(applied, 2)
        self.assertEqual(errors, [])
        self.assertIn("int first=10;", updated)
        self.assertIn("int second=20;", updated)
        paused_events = []
        while not events.empty():
            event = events.get_nowait()
            if event.kind == "paused":
                paused_events.append(event)
        self.assertEqual(len(paused_events), 1)

    def test_routine_identity_requests_are_detected(self) -> None:
        self.assertTrue(
            is_routine_identity_request("请提供您的班级、姓名、学号")
        )
        self.assertFalse(
            is_routine_identity_request("请完成登录验证码后继续")
        )

    def test_direct_line_navigation_is_blocked_in_source_mode(self) -> None:
        decision = parse_decision(
            json.dumps(
                {
                    "thought": "jump",
                    "action": {"type": "press", "keys": "ctrl+g"},
                }
            )
        )
        self.assertTrue(is_forbidden_content_navigation(decision, True))
        self.assertFalse(is_forbidden_content_navigation(decision, False))

        find_decision = parse_decision(
            json.dumps(
                {
                    "thought": "find",
                    "action": {"type": "press", "keys": "ctrl+f"},
                }
            )
        )
        self.assertTrue(is_forbidden_content_navigation(find_decision, True))

        shift_home = parse_decision(
            json.dumps(
                {
                    "thought": "select line manually",
                    "action": {"type": "press", "keys": "home,shift"},
                }
            )
        )
        self.assertTrue(is_forbidden_content_navigation(shift_home, True))

        for keys in ("home", "delete"):
            decision = parse_decision(
                json.dumps(
                    {
                        "thought": "unsafe primitive",
                        "action": {"type": "press", "keys": keys},
                    }
                )
            )
            self.assertTrue(is_forbidden_content_navigation(decision, True))

        allowed = parse_decision(
            json.dumps(
                {
                    "thought": "quick open file",
                    "action": {"type": "press", "keys": "ctrl+p"},
                }
            )
        )
        self.assertFalse(is_forbidden_content_navigation(allowed, True))

        repeated_home = parse_decision(
            json.dumps(
                {
                    "thought": "repeat home",
                    "action": {"type": "repeat", "keys": "home", "count": 1},
                }
            )
        )
        self.assertTrue(is_forbidden_content_navigation(repeated_home, True))

    def test_repetitive_line_positioning_clicks_are_detected(self) -> None:
        decision = parse_decision(
            json.dumps(
                {
                    "thought": "点击第61行定位光标",
                    "action": {"type": "click", "x": 500, "y": 600},
                },
                ensure_ascii=False,
            )
        )
        self.assertTrue(is_editor_positioning_click(decision, True))
        self.assertFalse(is_editor_positioning_click(decision, False))

    def test_all_keyboard_shortcuts_are_forbidden(self) -> None:
        for keys in ("ctrl+s", "alt+f4", "shift+home", "home,shift"):
            decision = parse_decision(
                json.dumps(
                    {
                        "thought": "shortcut",
                        "action": {"type": "press", "keys": keys},
                    }
                )
            )
            self.assertTrue(is_forbidden_keyboard_shortcut(decision))
        plain = parse_decision(
            json.dumps(
                {
                    "thought": "primitive key",
                    "action": {"type": "press", "keys": "enter"},
                }
            )
        )
        self.assertFalse(is_forbidden_keyboard_shortcut(plain))

    def test_code_text_removes_trailing_spaces_and_extra_blank_lines(self) -> None:
        source = "\n\n    if (ready) {   \n\n\n        run();\t\n\n"
        normalized = normalize_code_edit_text(source)
        self.assertEqual(
            normalized,
            "    if (ready) {\n\n        run();",
        )

    def test_source_code_parenthesis_spacing_is_compacted_outside_strings(
        self,
    ) -> None:
        self.assertEqual(
            compact_parenthesis_spacing("Math.abs ( dLeft - dRight )"),
            "Math.abs(dLeft-dRight)",
        )
        self.assertEqual(
            compact_parenthesis_spacing("if (diff <= SAFE_DIFF) {"),
            "if(diff<=SAFE_DIFF){",
        )
        self.assertEqual(
            compact_parenthesis_spacing(
                'System.out.println("( 保留字符串内空格 )");'
            ),
            'System.out.println("( 保留字符串内空格 )");',
        )

    def test_source_code_operator_spacing_is_compacted_safely(self) -> None:
        self.assertEqual(
            compact_code_spacing(
                "MIN_DWELL + RANDOM.nextDouble() * (MAX_DWELL - MIN_DWELL)"
            ),
            "MIN_DWELL+RANDOM.nextDouble()*(MAX_DWELL-MIN_DWELL)",
        )
        self.assertEqual(
            compact_code_spacing("double diff   = dLeft - dRight;"),
            "double diff=dLeft-dRight;",
        )
        self.assertEqual(
            compact_code_spacing("x = a + +b;"),
            "x=a+ +b;",
        )
        self.assertEqual(
            compact_code_spacing("i = a-- - b;"),
            "i=a-- -b;",
        )
        self.assertEqual(
            compact_code_spacing("// keep a + b and ( spaces )"),
            "// keep a + b and ( spaces )",
        )
        self.assertEqual(
            compact_code_spacing(
                "return send(res, 201, { code: 0, message: 'created', data: record });"
            ),
            "return send(res,201,{code:0,message:'created',data:record});",
        )
        self.assertEqual(
            compact_code_spacing(
                "if (a === b && c !== d) {\n"
                "  return send(res, 201, { code: 0 });\n"
                "}"
            ),
            "if(a===b&&c!==d){\n"
            "  return send(res,201,{code:0});\n"
            "}",
        )

    def test_source_fragment_locator_corrects_column_and_whitespace(self) -> None:
        source_line = "        for (int round = 0; round <= TOTAL_ROUNDS; round++) {"
        located = locate_source_fragment(
            source_line,
            "round<=TOTAL_ROUNDS",
            column_start=80,
        )
        self.assertIsNotNone(located)
        start, length = located
        self.assertEqual(source_line[start : start + length], "round <= TOTAL_ROUNDS")

    def test_editor_buffer_diff_and_existing_target_are_detected(self) -> None:
        source_lines = ["class A {", "    int value = 1;", "}"]
        editor_lines = ["class A {", "    //缺陷:边界", "    int value=2;", "}"]
        mapped = map_source_line_to_editor(source_lines, editor_lines, 2)
        self.assertIsNotNone(mapped)
        located = locate_editor_target_line(
            editor_lines,
            source_lines[1],
            editor_lines[2],
            mapped or 2,
        )
        self.assertEqual(located, (3, True))
        diff = editor_source_diff("\n".join(source_lines), "\n".join(editor_lines))
        self.assertIn("-    int value = 1;", diff)
        self.assertIn("+    int value=2;", diff)
        self.assertEqual(
            normalize_visual_code_lines("0061 | if(diff<=SAFE_DIFF){"),
            ["if(diff<=SAFE_DIFF){"],
        )

    def test_active_editor_outside_task_folder_is_rejected(self) -> None:
        expected = Path(r"C:\Users\example\Desktop\task\java\PaddleBalance.java")
        matching = EditorDocumentInfo(
            "vscode",
            expected.name,
            expected,
            expected.name,
        )
        unrelated = EditorDocumentInfo(
            "vscode",
            "notes.txt",
            Path(r"C:\Users\example\Desktop\notes.txt"),
            "notes.txt",
        )
        unknown_path = EditorDocumentInfo(
            "vscode",
            expected.name,
            None,
            expected.name,
        )
        self.assertTrue(classify_active_source_file(matching, {expected})[0])
        self.assertFalse(classify_active_source_file(unrelated, {expected})[0])
        self.assertFalse(
            classify_active_source_file(unknown_path, {expected})[0]
        )

    def test_unknown_editor_path_is_trusted_only_for_directly_opened_file(
        self,
    ) -> None:
        expected = Path(r"C:\Users\example\Desktop\task\backend\server.js")
        unknown_path = EditorDocumentInfo(
            "vscode",
            expected.name,
            None,
            expected.name,
        )
        same_name_other_path = EditorDocumentInfo(
            "vscode",
            expected.name,
            Path(r"C:\Users\example\Desktop\other\backend\server.js"),
            expected.name,
        )
        other_direct_path = Path(
            r"C:\Users\example\Desktop\other\backend\server.js"
        )
        self.assertTrue(
            classify_trusted_active_source_file(
                unknown_path,
                {expected},
                expected,
            )[0]
        )
        self.assertFalse(
            classify_trusted_active_source_file(
                unknown_path,
                {expected},
                other_direct_path,
            )[0]
        )
        self.assertFalse(
            classify_trusted_active_source_file(
                same_name_other_path,
                {expected},
                expected,
            )[0]
        )
        self.assertFalse(
            classify_trusted_active_source_file(
                unknown_path,
                {expected},
                None,
            )[0]
        )

    def test_unique_filename_and_workspace_title_are_trusted(self) -> None:
        expected = Path(
            r"C:\Users\example\Desktop\task\01-BS模式\backend\tests\api.test.js"
        )
        vscode_document = EditorDocumentInfo(
            "vscode",
            "api.test.js - 01-BS模式 - Visual Studio Code",
            None,
            "api.test.js",
        )
        other_workspace = EditorDocumentInfo(
            "vscode",
            "api.test.js - 其他项目 - Visual Studio Code",
            None,
            "api.test.js",
        )
        self.assertTrue(
            classify_trusted_active_source_file(
                vscode_document,
                {expected},
                None,
            )[0]
        )
        self.assertFalse(
            classify_trusted_active_source_file(
                other_workspace,
                {expected},
                None,
            )[0]
        )

    def test_active_source_attachment_is_selected_by_exact_path(self) -> None:
        task_path = Path(r"C:\Users\example\Desktop\task\task.txt")
        content = TaskContent(
            task=TaskFile(
                path=task_path,
                name=task_path.name,
                suffix=".txt",
                size=1,
                modified_ns=1,
                modified_at="2026-11-26 12:00",
                status="pending",
            ),
            text="修改源码",
            attachments=[
                AttachmentFile(r"java\Main.java", 10, "class Main {}"),
                AttachmentFile(r"web\Main.java", 10, "class Main { int x; }"),
            ],
        )
        selected = source_attachment_for_active_path(
            content,
            Path(r"C:\Users\example\Desktop\task\web\Main.java"),
        )
        self.assertEqual(selected, 1)
        self.assertIsNone(
            source_attachment_for_active_path(
                content,
                Path(r"C:\Users\example\Desktop\other\web\Main.java"),
            )
        )
        unknown_path = EditorDocumentInfo(
            "vscode",
            "Main.java",
            None,
            "Main.java",
        )
        self.assertEqual(
            source_attachment_for_active_document(
                content,
                unknown_path,
                Path(r"C:\Users\example\Desktop\task\web\Main.java"),
            ),
            1,
        )
        self.assertIsNone(
            source_attachment_for_active_document(
                content,
                unknown_path,
                Path(r"C:\Users\example\Desktop\other\web\Main.java"),
            )
        )

    def test_vscode_status_bar_supplies_caret_line_and_column(self) -> None:
        self.assertEqual(parse_vscode_status_text("行 75，列 22"), (75, 22))
        self.assertEqual(parse_vscode_status_text("Ln 79, Col 13"), (79, 13))
        self.assertIsNone(parse_vscode_status_text("UTF-8  LF"))

        caret = CaretInfo(
            source="VSCode status bar",
            screen_x=700,
            screen_y=500,
            line=75,
            column=22,
        )
        point = vscode_line_point_from_caret(
            caret,
            (100, 100, 1500, 900),
            79,
            13,
        )
        self.assertIsNotNone(point)
        assert point is not None
        self.assertEqual(point[1], 595)
        self.assertLess(point[0], caret.screen_x)
        self.assertIsNone(
            vscode_line_point_from_caret(
                caret,
                (100, 100, 1500, 900),
                120,
                13,
            )
        )

    def test_vscode_line_position_falls_back_to_editor_focus_point(self) -> None:
        with (
            patch(
                "taskpilot.caret._foreground_hwnd",
                return_value=123,
            ),
            patch(
                "taskpilot.caret._window_text",
                return_value="server.js - Visual Studio Code",
            ),
            patch(
                "taskpilot.caret._vscode_uia_state",
                return_value=((88, 82), (452, 174, 1652, 974)),
            ),
            patch(
                "taskpilot.caret._gui_thread_caret",
                return_value=None,
            ),
        ):
            point = vscode_line_screen_point(79, 5)
        self.assertIsNotNone(point)
        assert point is not None
        self.assertGreaterEqual(point[0], 452)
        self.assertLess(point[0], 1652)
        self.assertGreaterEqual(point[1], 174)
        self.assertLess(point[1], 974)

    def test_source_comments_are_required_and_normalized_for_java(self) -> None:
        self.assertTrue(source_task_requires_comments("请标注缺陷并修复 bug"))
        self.assertTrue(source_task_requires_comments("请给函数添加注释"))
        self.assertTrue(source_task_requires_bug_comments("请标注缺陷并修复 bug"))
        self.assertFalse(source_task_requires_bug_comments("请给函数添加注释"))
        self.assertFalse(source_task_requires_bug_comments("打开 preview 页面"))
        self.assertFalse(source_task_requires_comments("打开网站并填写表单"))
        self.assertTrue(text_contains_chinese("中文任务"))
        self.assertFalse(text_contains_chinese("English only"))
        self.assertTrue(
            supported_editor_is_active("PaddleBalance.java - Visual Studio Code")
        )
        self.assertTrue(
            supported_editor_is_active("PaddleBalance.java - Notepad3")
        )
        self.assertFalse(supported_editor_is_active("C:\\Users\\win11\\Desktop"))
        self.assertEqual(
            normalize_source_comment(
                "循环多执行了一轮",
                "PaddleBalance.java",
                force_chinese=True,
                bug_label=True,
            ),
            "//缺陷:循环多执行了一轮",
        )
        self.assertEqual(
            normalize_source_comment(
                "// BUG: already formatted",
                "App.java",
                force_chinese=True,
                bug_label=True,
            ),
            "//缺陷:already formatted",
        )
        self.assertEqual(
            normalize_source_comment(
                "这个函数用于计算结果",
                "App.java",
                force_chinese=True,
            ),
            "//说明:这个函数用于计算结果",
        )
        self.assertEqual(
            normalize_source_comment("// BUG: already formatted", "App.java"),
            "//BUG:already formatted",
        )

    def test_replace_line_can_infer_original_length_from_source_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修改第二行", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "Example.java").write_text(
                "class Example {\n    int value = 1;\n}\n",
                encoding="utf-8",
            )
            content = read_task(task_path)
            decision = parse_decision(
                json.dumps(
                    {
                        "thought": "光标已在第2行",
                        "action": {
                            "type": "replace_line",
                            "text": "    int value = 2;",
                        },
                    },
                    ensure_ascii=False,
                )
            )
            self.assertEqual(
                infer_replace_delete_count(decision, content),
                len("    int value = 1;"),
            )

    def test_replace_range_line_is_resolved_from_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修改第二行", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "Example.java").write_text(
                "class Example {\n    boolean ok = true;\n}\n",
                encoding="utf-8",
            )
            content = read_task(task_path)
            decision = parse_decision(
                json.dumps(
                    {
                        "thought": "第2行",
                        "action": {
                            "type": "replace_range",
                            "line_number": 2,
                            "column_start": 18,
                            "delete_count": 4,
                            "old_text": "true",
                            "text": "false",
                        },
                    },
                    ensure_ascii=False,
                )
            )
            resolved = resolve_source_line(decision, content)
            self.assertIsNotNone(resolved)
            _, line_number, source_line = resolved
            self.assertEqual(line_number, 2)
            self.assertEqual(source_line[17:21], "true")

    def test_source_files_are_backed_up_before_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修改源码", encoding="utf-8")
            (root / "src").mkdir()
            source = root / "src" / "Example.java"
            source.write_text("class Example {}", encoding="utf-8")
            content = read_task(task_path)
            backup_base = root / "backup-base"
            with patch(
                "taskpilot.agent.local_data_dir",
                return_value=backup_base,
            ):
                backup_root = backup_source_attachments(content, "run-1")
            self.assertIsNotNone(backup_root)
            copied = backup_root / "src" / "Example.java"
            self.assertEqual(copied.read_text(encoding="utf-8"), source.read_text(encoding="utf-8"))


class ModelProtocolTests(unittest.TestCase):
    def test_planning_never_auto_switches_away_from_configured_model(self) -> None:
        client = ModelClient(
            AppConfig(
                api_base_url="https://api.deepseek.com",
                model="deepseek-flash",
            ),
            "test-key",
        )
        self.assertEqual(client.planning_model, "deepseek-flash")
        configured = ModelClient(
            AppConfig(
                api_base_url="https://api.deepseek.com",
                model="deepseek-flash",
                planning_model="custom-planner",
            ),
            "test-key",
        )
        self.assertEqual(configured.planning_model, "deepseek-flash")

    def test_json_fence_and_coordinate_alias_are_supported(self) -> None:
        content = """```json
        {
          "thought": "点击搜索框",
          "action": {
            "type": "click",
            "coordinate": [320, 180]
          }
        }
        ```"""
        decision = parse_decision(content)
        self.assertEqual(decision.action.type, "click")
        self.assertEqual(decision.action.number("x"), 320)
        self.assertEqual(decision.action.number("y"), 180)

    def test_decision_parser_ignores_text_after_first_json_object(self) -> None:
        content = (
            '{"thought":"输入内容","action":{"type":"type","text":"abc"}}'
            "\n这条附加说明不应让整个动作解析失败。"
        )
        decision = parse_decision(content)
        self.assertEqual(decision.action.type, "type")
        self.assertEqual(decision.action.text("text"), "abc")

    def test_repeat_action_is_supported(self) -> None:
        decision = parse_decision(
            json.dumps(
                {
                    "thought": "arrow down",
                    "action": {
                        "type": "repeat",
                        "keys": "down",
                        "count": 3,
                    },
                }
            )
        )
        self.assertEqual(decision.action.type, "repeat")
        self.assertEqual(decision.action.number("count"), 3)

        horizontal = parse_decision(
            json.dumps(
                {
                    "thought": "arrow right",
                    "action": {
                        "type": "repeat",
                        "keys": "right",
                        "count": 2,
                    },
                }
            )
        )
        self.assertEqual(horizontal.action.type, "repeat")
        self.assertEqual(horizontal.action.text("keys"), "right")

    def test_replace_line_action_is_supported(self) -> None:
        decision = parse_decision(
            json.dumps(
                {
                    "thought": "replace old line",
                    "action": {
                        "type": "replace_line",
                        "text": "// BUG\\nint value = 2;",
                    },
                }
            )
        )
        self.assertEqual(decision.action.type, "replace_line")
        self.assertIn("// BUG", decision.action.text("text"))

    def test_replace_range_action_is_supported(self) -> None:
        decision = parse_decision(
            json.dumps(
                {
                    "thought": "replace <= token",
                    "action": {
                        "type": "replace_range",
                        "line_number": 61,
                        "column_start": 30,
                        "delete_count": 2,
                        "old_text": "<=",
                        "text": "<",
                    },
                }
            )
        )
        self.assertEqual(decision.action.type, "replace_range")
        self.assertEqual(decision.action.number("line_number"), 61)
        self.assertEqual(decision.action.text("old_text"), "<=")

    def test_ime_candidate_reader_uses_zoomed_screenshot_and_visible_number(
        self,
    ) -> None:
        output = io.BytesIO()
        Image.new("RGB", (320, 200), "white").save(output, format="JPEG")
        frame = ScreenFrame(
            jpeg=output.getvalue(),
            image_width=320,
            image_height=200,
            bounds=ScreenBounds(0, 0, 320, 200),
        )
        caret = CaretInfo(
            source="test",
            screen_x=160,
            screen_y=100,
            line=1,
            column=1,
        )
        client = ModelClient(AppConfig(model="vision-model"), "test-key")
        captured = {}

        def fake_chat(messages, **_kwargs):
            captured["messages"] = messages
            return '{"candidate": 3, "text": "中文测试"}'

        client._chat = fake_chat
        candidate = client.choose_ime_candidate(
            "中文测试",
            "zhongwenceshi",
            frame,
            caret,
        )
        self.assertEqual(candidate, 3)
        content = captured["messages"][1]["content"]
        self.assertIn("中文测试", content[0]["text"])
        self.assertEqual(sum(item["type"] == "image_url" for item in content), 2)

    def test_english_code_comment_can_be_translated_to_chinese(self) -> None:
        client = ModelClient(AppConfig(model="vision-model"), "test-key")
        client._chat = lambda _messages, **_kwargs: "//说明:循环多执行一次"
        translated = client.translate_comment_to_chinese(
            "//BUG:loop runs one extra round"
        )
        self.assertEqual(translated, "//说明:循环多执行一次")

    def test_unknown_action_is_rejected(self) -> None:
        with self.assertRaises(RuntimeError):
            parse_decision(
                json.dumps(
                    {
                        "thought": "bad",
                        "action": {"type": "run_shell", "text": "dir"},
                    }
                )
            )

    def test_task_plan_parses_edits_and_success_criteria(self) -> None:
        plan = parse_plan(
            json.dumps(
                {
                    "goal": "修复 Java bug",
                    "steps": [
                        "新建记事本输入班级、姓名、学号",
                        "打开源码",
                        "用 Ctrl+G 跳到目标行",
                        "用 Shift+Home 选中整行并修改",
                    ],
                    "checklist": [
                        "java/PaddleBalance.java | 将 <= 改为 <",
                        "修改停留时间范围为 0.5 到 4 秒",
                    ],
                    "success_criteria": "源码窗口显示修改后的代码",
                },
                ensure_ascii=False,
            )
        )
        self.assertEqual(plan.goal, "修复 Java bug")
        self.assertEqual(len(plan.steps), 3)
        self.assertEqual(plan.steps[0], "打开源码")
        self.assertNotIn("ctrl+g", plan.steps[1].lower())
        self.assertIn("mouse-wheel scroll", plan.steps[1])
        self.assertNotIn("shift+home", plan.steps[2].lower())
        self.assertIn("arrow-key", plan.steps[2])
        self.assertIn("<= 改为 <", plan.planned_edits[0])
        self.assertIn("源码窗口", plan.success_criteria)
        self.assertFalse(plan.is_complete())
        plan.completed_indices.add(1)
        self.assertEqual(plan.pending_edits()[0][0], 2)
        self.assertIn("[DONE] 1.", plan.as_prompt())
        self.assertIn("[TODO] 2.", plan.as_prompt())

    def test_task_plan_parses_structured_source_edits(self) -> None:
        plan = parse_plan(
            json.dumps(
                {
                    "goal": "修复 Java bug",
                    "steps": ["打开源码"],
                    "checklist": ["第 61 行修改循环条件"],
                    "edits": [
                        {
                            "file_path": "java/PaddleBalance.java",
                            "line_number": 61,
                            "old_text": "round<=TOTAL_ROUNDS",
                            "text": "round<TOTAL_ROUNDS",
                            "comment": "//缺陷:循环多执行一次",
                        },
                        {
                            "file_path": "java/PaddleBalance.java",
                            "line_number": 62,
                            "old_text": "round<TOTAL_ROUNDS",
                            "text": "round < TOTAL_ROUNDS",
                            "comment": "",
                        }
                    ],
                    "success_criteria": "程序运行正常",
                },
                ensure_ascii=False,
            ),
            max_edits=1,
        )
        self.assertEqual(len(plan.edits), 2)
        edit = plan.edits[0]
        self.assertEqual(edit.file_path, "java\\PaddleBalance.java")
        self.assertEqual(edit.line_number, 61)
        self.assertEqual(edit.old_text, "round<=TOTAL_ROUNDS")
        self.assertEqual(edit.text, "round<TOTAL_ROUNDS")
        self.assertEqual(edit.comment, "")
        self.assertFalse(edit.auto_comment)
        self.assertEqual(plan.edits[1].comment, "")
        self.assertFalse(plan.edits[1].auto_comment)

    def test_next_source_edit_must_match_the_current_snapshot(self) -> None:
        plan = TaskPlan(
            goal="继续半成品",
            planned_edits=[
                "frontend/js/app.js 第 3 行修正手机号提示",
                "frontend/js/app.js 第 4 行修正隐藏逻辑",
            ],
        )
        snapshot = (
            "--- frontend/js/app.js ---\n"
            "const phone=document.getElementById('phone');\n"
            "phoneError.hidden=false;\n"
            "phoneError.hidden=true;\n"
        )
        response = json.dumps(
            {
                "complete": False,
                "checklist_index": 1,
                "file_path": "frontend/js/app.js",
                "line_number": 2,
                "old_text": "phoneError.hidden=false;",
                "text": "phoneError.classList.add('show');",
                "comment": "",
            },
            ensure_ascii=False,
        )
        index, edit = parse_next_source_edit(response, snapshot, plan)
        self.assertEqual(index, 1)
        self.assertEqual(edit.old_text, "phoneError.hidden=false;")
        with self.assertRaises(RuntimeError):
            parse_next_source_edit(
                response.replace(
                    "phoneError.hidden=false;",
                    "phoneError.hidden=missing;",
                ),
                snapshot,
                plan,
            )
        satisfied = parse_next_source_edit(
            json.dumps(
                {
                    "complete": False,
                    "already_satisfied": True,
                    "checklist_index": 2,
                    "reason": "current source already matches",
                }
            ),
            snapshot,
            plan,
        )
        self.assertEqual(satisfied, (2, None))
        indentation_only = parse_next_source_edit(
            json.dumps(
                {
                    "complete": False,
                    "already_satisfied": False,
                    "checklist_index": 1,
                    "file_path": "frontend/js/app.js",
                    "line_number": 2,
                    "old_text": "     phoneError.hidden=false;",
                    "text": "    phoneError.hidden=false;",
                    "comment": "",
                }
            ),
            snapshot,
            plan,
        )
        self.assertEqual(indentation_only, (1, None))

    def test_task_plan_accepts_multiline_structured_replacement(self) -> None:
        plan = parse_plan(
            json.dumps(
                {
                    "goal": "补全接口",
                    "steps": ["打开 server.js"],
                    "checklist": ["第 79 行补全 POST 接口"],
                    "edits": [
                        {
                            "file_path": "backend/server.js",
                            "line_number": 79,
                            "old_text": "return send(res, 501);",
                            "text": (
                                "const data = { ok: true };\n"
                                "  return send(res, 201, data);"
                            ),
                            "comment": "",
                        }
                    ],
                },
                ensure_ascii=False,
            )
        )
        self.assertEqual(len(plan.edits), 1)
        self.assertIn("\n", plan.edits[0].text)
        self.assertIn("send(res, 201", plan.edits[0].text)

    def test_structured_code_is_expanded_to_human_line_style(self) -> None:
        formatted = humanize_structured_code(
            "const body = parse(req);\n"
            "    if (!body) { return send(res, 400); }\n"
            "    return send(res, 201, body);\n"
            "}"
        )
        self.assertEqual(
            formatted.splitlines(),
            [
                "const body = parse(req);",
                "    if (!body) {",
                "      return send(res, 400);",
                "    }",
                "    return send(res, 201, body);",
            ],
        )

    def test_structured_edits_must_cover_checklist_line_ranges(self) -> None:
        missing_without_edits = TaskPlan(
            goal="补全接口",
            planned_edits=["第 79 行替换为完整 POST 实现"],
        )
        self.assertEqual(
            missing_structured_edit_lines(missing_without_edits),
            {79},
        )
        plan = TaskPlan(
            goal="修复输入",
            planned_edits=["第 153-154 行：改成逗号解析"],
            edits=[
                PlannedEdit(
                    "src\\Example.java",
                    153,
                    "double x = scanner.nextDouble();",
                    "double x = parseX();",
                )
            ],
        )
        self.assertEqual(missing_structured_edit_lines(plan), {154})
        plan.edits.append(
            PlannedEdit(
                "src\\Example.java",
                154,
                "double y = scanner.nextDouble();",
                "double y = parseY();",
            )
        )
        self.assertEqual(missing_structured_edit_lines(plan), set())
        multiline = TaskPlan(
            goal="补全接口",
            planned_edits=[
                "第 77 行进入 POST 分支",
                "第 78 行读取请求体",
                "第 79 行校验手机号",
                "第 80 行保存客户",
                "第 81 行返回 201",
            ],
            edits=[
                PlannedEdit(
                    "backend\\server.js",
                    79,
                    "return send(res, 501);",
                    "const body = parse(req);\n"
                    "  validate(body);\n"
                    "  const record = save(body);\n"
                    "  return send(res, 201, record);",
                )
            ],
        )
        self.assertEqual(missing_structured_edit_lines(multiline), set())

    def test_every_todo_source_file_requires_a_structured_edit(self) -> None:
        task_path = Path(r"C:\Users\example\Desktop\task\task.txt")
        content = TaskContent(
            task=TaskFile(
                path=task_path,
                name=task_path.name,
                suffix=".txt",
                size=1,
                modified_ns=1,
                modified_at="2026-11-27 12:00",
                status="pending",
            ),
            text="补全所有 TODO",
            attachments=[
                AttachmentFile(
                    r"backend\server.js",
                    10,
                    "if (route) {\n// >>> TODO backend <<<\n}\n",
                ),
                AttachmentFile(
                    r"frontend\js\app.js",
                    20,
                    "// setup\n// >>> TODO frontend <<<\n// end\n",
                ),
                AttachmentFile(
                    r"frontend\index.html",
                    30,
                    "<!-- TODO-1 label already has its element -->\n",
                ),
            ],
        )
        plan = TaskPlan(
            goal="补全所有 TODO",
            planned_edits=["backend/server.js 第 2 行补全接口"],
            edits=[
                PlannedEdit(
                    "backend\\server.js",
                    2,
                    "TODO backend",
                    "implemented",
                )
            ],
        )
        missing = missing_todo_source_attachments(content, plan)
        self.assertEqual(
            [attachment.relative_path for attachment in missing],
            [r"frontend\js\app.js"],
        )
        self.assertEqual(todo_placeholder_line(content.source_attachments[1].text), 2)

    def test_completed_todo_sections_do_not_block_remaining_todo_edit(
        self,
    ) -> None:
        task_path = Path(r"C:\Users\example\Desktop\task\task.txt")
        completed = (
            "if (route) {\n"
            "  // >>> 在此处开始编写 TODO-1 的后台接口代码 <<<\n"
            "  return send(res, 201, body);\n"
            "  // >>> TODO-1 后台接口代码结束 <<<\n"
            "}\n"
        )
        pending = (
            "// >>> 在此处开始编写 TODO-1 的前端代码 <<<\n"
            "\n"
            "// >>> TODO-1 前端代码结束 <<<\n"
        )
        content = TaskContent(
            task=TaskFile(
                path=task_path,
                name=task_path.name,
                suffix=".txt",
                size=1,
                modified_ns=1,
                modified_at="2026-11-28 12:00",
                status="pending",
            ),
            text="补全所有 TODO",
            attachments=[
                AttachmentFile(r"backend\server.js", 10, completed),
                AttachmentFile(r"frontend\js\app.js", 20, pending),
            ],
        )
        plan = TaskPlan(
            goal="补全所有 TODO",
            planned_edits=[
                "backend/server.js 第 1-4 行完成后台接口",
                "frontend/js/app.js 第 2 行补全前端逻辑",
            ],
        )
        self.assertTrue(todo_placeholder_is_filled(completed))
        self.assertFalse(todo_placeholder_is_filled(pending))
        self.assertTrue(
            todo_placeholder_is_filled(
                "const created=await request('POST','/api/customers',{});\n"
                "// >>> TODO-1 测试代码结束 <<<\n"
            )
        )
        self.assertFalse(
            todo_placeholder_is_filled(
                "/* TODO-1 学生手工补齐测试代码 */\n"
                "// >>> TODO-1 测试代码结束 <<<\n"
            )
        )
        self.assertEqual(
            [
                attachment.relative_path
                for attachment in missing_todo_source_attachments(
                    content,
                    plan,
                )
            ],
            [r"frontend\js\app.js"],
        )
        self.assertEqual(
            missing_required_structured_lines(content, plan),
            {2},
        )

    def test_multiple_todo_sections_target_only_the_unfinished_section(
        self,
    ) -> None:
        task_path = Path(r"C:\Users\example\Desktop\task\task.txt")
        completed = (
            "if (route) {\n"
            "  // >>> 在此处开始编写 TODO-1 的后台接口代码 <<<\n"
            "  return send(res, 201, body);\n"
            "  // >>> TODO-1 后台接口代码结束 <<<\n"
            "}\n"
        )
        mixed = (
            "// setup\n"
            "// >>> 在此处开始编写 TODO-1 的前端按钮逻辑 <<<\n"
            "const ready=true;\n"
            "// >>> TODO-1 前端按钮逻辑结束 <<<\n"
            "\n"
            "// >>> 在此处开始编写 TODO-1 的前端提交与渲染代码 <<<\n"
            "\n"
            "// >>> TODO-1 前端提交与渲染代码结束 <<<\n"
        )
        content = TaskContent(
            task=TaskFile(
                path=task_path,
                name=task_path.name,
                suffix=".txt",
                size=1,
                modified_ns=1,
                modified_at="2026-12-02 21:30",
                status="pending",
            ),
            text="补全所有 TODO",
            attachments=[
                AttachmentFile(r"backend\server.js", 10, completed),
                AttachmentFile(r"frontend\js\app.js", 20, mixed),
            ],
        )
        stale_plan = TaskPlan(
            goal="补全所有 TODO",
            planned_edits=["frontend/js/app.js 第 2 行补全按钮逻辑"],
            edits=[
                PlannedEdit(
                    r"frontend\js\app.js",
                    2,
                    "// >>> 在此处开始编写 TODO-1 的前端按钮逻辑 <<<",
                    "const ready=true;",
                )
            ],
        )
        pending_plan = TaskPlan(
            goal="补全所有 TODO",
            planned_edits=["frontend/js/app.js 第 6 行补全提交与渲染"],
            edits=[
                PlannedEdit(
                    r"frontend\js\app.js",
                    6,
                    "// >>> 在此处开始编写 TODO-1 的前端提交与渲染代码 <<<",
                    "async function submitRepair(payload){}",
                )
            ],
        )

        self.assertFalse(todo_placeholder_is_filled(mixed))
        self.assertEqual(todo_placeholder_line(mixed), 6)
        self.assertEqual(
            todo_section_bounds_for_line(mixed.splitlines(), 6),
            (6, 8),
        )
        self.assertEqual(
            [
                attachment.relative_path
                for attachment in missing_todo_source_attachments(
                    content,
                    stale_plan,
                )
            ],
            [r"frontend\js\app.js"],
        )
        self.assertEqual(
            missing_todo_source_attachments(content, pending_plan),
            [],
        )
        self.assertEqual(
            preferred_initial_source_attachment(content).relative_path,
            r"frontend\js\app.js",
        )

    def test_partial_todo_uses_surgical_edits_but_empty_todo_replaces_body(
        self,
    ) -> None:
        partial = (
            "// >>> 在此处开始编写 TODO-1 的前端代码 <<<\n"
            "const phone=document.getElementById('phone');\n"
            "phoneError.hidden=false;\n"
            "phoneError.hidden=true;\n"
            "// >>> TODO-1 前端代码结束 <<<\n"
        ).splitlines()
        self.assertIsNone(
            structured_todo_replacement_bounds(
                partial,
                3,
                "phoneError.hidden=false;",
            )
        )
        self.assertEqual(
            structured_todo_replacement_bounds(
                partial,
                1,
                "// >>> 在此处开始编写 TODO-1 的前端代码 <<<",
            ),
            (1, 5),
        )

        empty = (
            "// >>> 在此处开始编写 TODO-1 的前端代码 <<<\n"
            "\n"
            "// >>> TODO-1 前端代码结束 <<<\n"
        ).splitlines()
        self.assertEqual(
            structured_todo_replacement_bounds(
                empty,
                1,
                "// >>> 在此处开始编写 TODO-1 的前端代码 <<<",
            ),
            (1, 3),
        )

    def test_planner_limits_checklist_to_explicit_defect_count(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("请修复源码并运行验证。", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "Example.java").write_text(
                "// 程序故意留有 3 处缺陷。\nclass Example { void run() {} }",
                encoding="utf-8",
            )
            content = read_task(task_path)
            client = ModelClient(AppConfig(model="test-model"), "test-key")
            captured = {}

            def fake_chat(messages, **_kwargs):
                captured.setdefault("prompt", messages[1]["content"])
                return json.dumps(
                    {
                        "goal": "修复三处缺陷",
                        "steps": ["打开源码", "修复缺陷", "运行验证"],
                        "checklist": [
                            "第 1 行：修复第一处缺陷",
                            "第 2 行：修复第二处缺陷",
                            "第 3 行：修复第三处缺陷",
                            "运行 run.bat 验证控制台输出",
                            "手工输入边界值验证提示",
                        ],
                        "success_criteria": "程序运行正常",
                    },
                    ensure_ascii=False,
                )

            client._chat = fake_chat
            plan = client.create_plan(content)
            self.assertEqual(len(plan.planned_edits), 3)
            self.assertIn("exactly 3 source defects", captured["prompt"])
            self.assertIn("never in \"checklist\"", captured["prompt"])
            self.assertIn("one distinct faulty source expression", captured["prompt"])
            self.assertEqual(len(plan.steps), 3)

    def test_partial_source_keeps_canonical_original_checklist(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("请修复源码并运行验证。", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "Example.java").write_text(
                "// 程序故意留有 2 处缺陷。\n"
                "class Example { void first() {} void second() {} }",
                encoding="utf-8",
            )
            content = read_task(task_path)
            client = ModelClient(AppConfig(model="test-model"), "test-key")
            captured = {}

            def fake_chat(messages, **_kwargs):
                captured.setdefault("prompt", messages[1]["content"])
                return json.dumps(
                    {
                        "goal": "修复两处缺陷",
                        "steps": ["打开源码", "修复缺陷", "运行验证"],
                        "checklist": [
                            "第 2 行：修复第一处缺陷",
                            "第 2 行：修复第二处缺陷",
                        ],
                        "success_criteria": "程序运行正常",
                    },
                    ensure_ascii=False,
                )

            client._chat = fake_chat
            plan = client.create_plan(
                content,
                "// 程序故意留有 2 处缺陷。\n"
                "//缺陷:第一处已修复\n"
                "class Example { void first() {} void second() {} }",
            )
            self.assertEqual(len(plan.planned_edits), 2)
            self.assertIn("canonical full list", captured["prompt"])
            self.assertIn("original source attachment", captured["prompt"])
            self.assertIn("ATTACHMENT TEXT CONTENTS", captured["prompt"])

    def test_planner_retries_an_invalid_json_response(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_path = Path(directory) / "task.txt"
            task_path.write_text("打开记事本输入测试文本", encoding="utf-8")
            content = read_task(task_path)
            client = ModelClient(AppConfig(model="test-model"), "test-key")
            calls = []

            def fake_chat(messages, **_kwargs):
                calls.append(messages)
                if len(calls) == 1:
                    return '{"goal": "broken", "checklist": ["unterminated] }'
                return json.dumps(
                    {
                        "goal": "输入测试文本",
                        "steps": ["打开记事本", "输入测试文本"],
                        "checklist": [],
                        "success_criteria": "记事本显示测试文本",
                    },
                    ensure_ascii=False,
                )

            client._chat = fake_chat
            plan = client.create_plan(content)
            self.assertEqual(plan.goal, "输入测试文本")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][-1]["role"], "user")
            self.assertIn("valid JSON", calls[1][-1]["content"])

    def test_planner_retries_a_noop_source_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("请修复两处缺陷。", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "Example.java").write_text(
                "// 故意留有 2 处缺陷\nclass Example { int a; int b; }",
                encoding="utf-8",
            )
            content = read_task(task_path)
            client = ModelClient(AppConfig(model="test-model"), "test-key")
            calls = []

            def fake_chat(messages, **_kwargs):
                calls.append(messages)
                if len(calls) == 1:
                    return json.dumps(
                        {
                            "goal": "修复缺陷",
                            "steps": ["打开源码"],
                            "checklist": [
                                "第 1 行：将 `int a = 1;` 改为 `int a = 1;`",
                                "第 2 行：将 `int b = 2;` 改为 `int b = 3;`",
                            ],
                            "success_criteria": "源码已修复",
                        },
                        ensure_ascii=False,
                    )
                return json.dumps(
                    {
                        "goal": "修复缺陷",
                        "steps": ["打开源码"],
                        "checklist": [
                            "第 1 行：将 `int a = 1;` 改为 `int a = 4;`",
                            "第 2 行：将 `int b = 2;` 改为 `int b = 3;`",
                        ],
                        "success_criteria": "源码已修复",
                    },
                    ensure_ascii=False,
                )

            client._chat = fake_chat
            plan = client.create_plan(content)
            self.assertEqual(len(calls), 3)
            self.assertIn("no-op", calls[1][-1]["content"])
            self.assertTrue(
                all(not checklist_item_is_noop(item) for item in plan.planned_edits)
            )

    def test_planner_extracts_structured_edits_after_checklist_only_plan(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("补全第 2 行接口返回", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "server.js").write_text(
                "function handle(res) {\n"
                "  return send(res, 501, 'TODO');\n"
                "}\n",
                encoding="utf-8",
            )
            content = read_task(task_path)
            client = ModelClient(AppConfig(model="test-model"), "test-key")
            calls = []
            checklist_only = json.dumps(
                {
                    "goal": "补全接口返回",
                    "steps": ["打开 server.js"],
                    "checklist": ["第 2 行将 501 占位替换为完整返回"],
                    "success_criteria": "接口返回 201",
                },
                ensure_ascii=False,
            )

            def fake_chat(messages, **_kwargs):
                calls.append(messages)
                if len(calls) < 3:
                    return checklist_only
                return json.dumps(
                    {
                        "edits": [
                            {
                                "file_path": "src/server.js",
                                "line_number": 2,
                                "old_text": "return send(res, 501, 'TODO');",
                                "text": (
                                    "const data = { ok: true };\n"
                                    "  return send(res, 201, data);"
                                ),
                                "comment": "",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )

            client._chat = fake_chat
            plan = client.create_plan(content)
            self.assertEqual(len(calls), 3)
            self.assertIn("structured editor replacements", calls[2][1]["content"])
            self.assertEqual(len(plan.edits), 1)
            self.assertEqual(plan.edits[0].line_number, 2)
            self.assertIn("\n", plan.edits[0].text)

    def test_source_completion_audit_reopens_missing_items(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修复两处缺陷", encoding="utf-8")
            content = read_task(task_path, include_images=False)
            client = ModelClient(AppConfig(model="test-model"), "test-key")
            client._chat = lambda _messages, **_kwargs: json.dumps(
                {
                    "complete": False,
                    "incomplete_items": [
                        {"plan_item": 2, "reason": "dwell range is still wrong"}
                    ],
                    "unplanned_issues": ["range formula is still wrong"],
                }
            )
            plan = TaskPlan(
                goal="x",
                planned_edits=["first", "second"],
                completed_indices={1, 2},
            )
            missing, unplanned = client.audit_source_checklist(
                content,
                "class A {}",
                plan,
            )
            self.assertEqual(missing, [2])
            self.assertEqual(unplanned, ["range formula is still wrong"])

    def test_checklist_review_only_adds_missing_requirements(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_path = Path(directory) / "task.txt"
            task_path.write_text("修复两处缺陷", encoding="utf-8")
            content = read_task(task_path, include_images=False)
            client = ModelClient(AppConfig(model="test-model"), "test-key")
            client._chat = lambda _messages, **_kwargs: json.dumps(
                {
                    "missing_requirements": [
                        "line 9: include the omitted range check"
                    ]
                }
            )
            plan = TaskPlan(goal="x", planned_edits=["first", "second"])
            missing = client.find_missing_checklist_requirements(
                content,
                "class A {}",
                plan,
            )
            self.assertEqual(
                missing,
                ["line 9: include the omitted range check"],
            )

    def test_authentication_error_is_reported_clearly(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"invalid api key"}')

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = AppConfig(
                api_base_url=f"http://127.0.0.1:{server.server_port}/v1",
                model="vision-model",
                request_timeout=10,
            )
            with self.assertRaisesRegex(RuntimeError, "认证失败"):
                ModelClient(config, "invalid-key").test_connection()
        finally:
            server.shutdown()
            server.server_close()

    def test_reasoning_token_exhaustion_is_reported_clearly(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                payload = {
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {
                                "content": "",
                                "reasoning_content": "still reasoning",
                            },
                        }
                    ]
                }
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = AppConfig(
                api_base_url=f"http://127.0.0.1:{server.server_port}/v1",
                model="reasoning-vision-model",
                request_timeout=10,
            )
            with self.assertRaisesRegex(RuntimeError, "推理消耗完"):
                ModelClient(config, "test-key").test_connection()
        finally:
            server.shutdown()
            server.server_close()

    def test_length_response_retries_with_larger_budget(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            budgets = []

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                request_body = json.loads(self.rfile.read(length))
                Handler.budgets.append(request_body.get("max_tokens"))
                if len(Handler.budgets) == 1:
                    payload = {
                        "choices": [
                            {
                                "finish_reason": "length",
                                "message": {"content": ""},
                            }
                        ]
                    }
                else:
                    payload = {
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {"content": '{"ok":true}'},
                            }
                        ]
                    }
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = AppConfig(
                api_base_url=f"http://127.0.0.1:{server.server_port}/v1",
                model="reasoning-vision-model",
                request_timeout=10,
            )
            result = ModelClient(config, "test-key").test_connection()
            self.assertEqual(result, '{"ok":true}')
            self.assertEqual(Handler.budgets, [3000, 8192])
        finally:
            server.shutdown()
            server.server_close()

    def test_deepseek_uses_non_thinking_mode(self) -> None:
        seen_payload = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                seen_payload.update(json.loads(self.rfile.read(length)))
                payload = {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": '{"ok":true}'},
                        }
                    ]
                }
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = AppConfig(
                api_base_url=f"http://127.0.0.1:{server.server_port}/v1",
                model="deepseek-test-vision",
                request_timeout=10,
            )
            ModelClient(config, "test-key").test_connection()
            self.assertEqual(seen_payload.get("thinking"), {"type": "disabled"})
        finally:
            server.shutdown()
            server.server_close()


class CoordinateMappingTests(unittest.TestCase):
    def test_notepad3_title_matches_exact_source_folder(self) -> None:
        source = Path(r"C:\Users\example\Desktop\task\java\PaddleBalance.java")
        self.assertTrue(
            title_matches_source_path(
                r"* PaddleBalance.java [C:\Users\example\Desktop\task\java] - Notepad3",
                source,
            )
        )
        self.assertFalse(
            title_matches_source_path(
                r"* PaddleBalance.java [C:\Users\example\Desktop\other] - Notepad3",
                source,
            )
        )

    def test_caret_probe_is_not_used_for_non_editor_windows(self) -> None:
        with (
            patch("taskpilot.caret._foreground_hwnd", return_value=123),
            patch("taskpilot.caret._window_text", return_value="ChatGPT"),
            patch("taskpilot.caret._gui_thread_caret") as caret_probe,
        ):
            self.assertIsNone(detect_editor_caret())
        caret_probe.assert_not_called()

    def test_negative_virtual_origin_is_respected(self) -> None:
        frame = ScreenFrame(
            jpeg=b"",
            image_width=1920,
            image_height=1080,
            bounds=ScreenBounds(left=-1920, top=0, width=3840, height=1080),
        )
        self.assertEqual(frame.map_point(0, 0), (-1920, 0))
        self.assertEqual(frame.map_point(960, 540), (0, 540))
        self.assertEqual(frame.map_point(1919, 1079), (1918, 1079))

    def test_detected_caret_is_described_for_model(self) -> None:
        caret = CaretInfo(
            source="Notepad3 Scintilla",
            screen_x=400,
            screen_y=500,
            line=61,
            column=29,
            window_title="PaddleBalance.java - Notepad3",
        )
        description = caret.as_prompt()
        self.assertIn("line=61", description)
        self.assertIn("column=29", description)
        self.assertIn("repeat Up/Down", description)


class TaskReaderTests(unittest.TestCase):
    def test_source_attachment_content_can_be_omitted_from_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修改源码", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "Example.java").write_text(
                "class Example { int oldValue = 1; }\n",
                encoding="utf-8",
            )
            content = read_task(task_path, include_images=False)
        context = content.attachment_prompt(omit_source_contents=True)
        self.assertIn("src/Example.java", context)
        self.assertIn("CURRENT SOURCE BUFFER is authoritative", context)
        self.assertNotIn("oldValue", context)

    def test_current_source_snapshot_reads_latest_disk_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修改源码", encoding="utf-8")
            source = root / "src" / "server.js"
            source.parent.mkdir()
            source.write_text("const value=1;\n", encoding="utf-8")
            content = read_task(task_path)
            source.write_text("const value=2;\n", encoding="utf-8")
            snapshot = current_source_snapshot(content)
        self.assertIn("const value=2;", snapshot)
        self.assertNotIn("const value=1;", snapshot)

    def test_source_attachments_refresh_full_text_from_disk(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("补全末尾 TODO", encoding="utf-8")
            source = root / "src" / "app.js"
            source.parent.mkdir()
            source.write_text(
                "const prefix=true;\n"
                + ("// filler\n" * 500)
                + "// >>> 在此处开始编写 TODO-1 的前端提交代码 <<<\n"
                + "// >>> TODO-1 前端提交代码结束 <<<\n",
                encoding="utf-8",
            )
            content = TaskContent(
                task=TaskFile(
                    path=task_path,
                    name=task_path.name,
                    suffix=".txt",
                    size=1,
                    modified_ns=1,
                    modified_at="2026-12-02 21:30",
                    status="pending",
                ),
                text="补全末尾 TODO",
                attachments=[
                    AttachmentFile(r"src\app.js", source.stat().st_size, "// truncated")
                ],
            )

            source_text = content.source_attachments[0].text

        self.assertIn("TODO-1 前端提交代码结束", source_text)
        self.assertEqual(todo_section_bounds_list(source_text.splitlines()), [(502, 503)])

    def test_numbered_source_snapshot_restarts_per_file(self) -> None:
        numbered = numbered_source_for_prompt(
            "--- frontend/js/app.js ---\n"
            "// setup\n"
            "// >>> TODO-1 结束 <<<\n"
            "\n"
            "--- backend/server.js ---\n"
            "const ready=true;\n"
        )
        self.assertIn("0001 | // setup", numbered)
        self.assertIn("0001 | const ready=true;", numbered)

    def test_utf16_text_is_read_without_nul_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Example.java"
            path.write_text(
                "class Example {}\n",
                encoding="utf-16-le",
            )
            text = read_text_file(path)
        self.assertEqual(text.replace("\r\n", "\n"), "class Example {}\n")
        self.assertNotIn("\x00", text)

    def test_text_task_and_state_change(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("打开设置页", encoding="utf-8")
            state_path = root / "state.json"
            states = TaskStateStore(state_path)
            tasks = scan_tasks(root, states)
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0].status, "pending")
            first_signature = task_folder_signature(root)
            self.assertEqual(len(first_signature), 1)
            states.set_status(task_path, task_path.stat().st_mtime_ns, "done")
            states = TaskStateStore(state_path)
            self.assertEqual(
                states.status_for(task_path, task_path.stat().st_mtime_ns),
                "done",
            )
            content = read_task(task_path)
            self.assertIn("打开设置页", content.text)
            task_path.write_text("打开设置页，然后关闭", encoding="utf-8")
            self.assertNotEqual(first_signature, task_folder_signature(root))

    def test_docx_xml_text_is_read_without_office(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "task.docx"
            document = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
            <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
              <w:body>
                <w:p><w:r><w:t>打开浏览器</w:t></w:r></w:p>
                <w:p><w:r><w:t>搜索 TaskPilot</w:t></w:r></w:p>
              </w:body>
            </w:document>"""
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("word/document.xml", document)
            content = read_task(path)
            self.assertIn("打开浏览器", content.text)
            self.assertIn("搜索 TaskPilot", content.text)

    def test_nested_attachments_are_added_to_one_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("检查 Java 附件中的代码", encoding="utf-8")
            attachment_dir = root / "java"
            attachment_dir.mkdir()
            (attachment_dir / "Balance.java").write_text(
                "class Balance { int value = 10; }",
                encoding="utf-8",
            )
            (attachment_dir / "run.bat").write_text(
                "@echo off\njava Balance",
                encoding="utf-8",
            )
            (attachment_dir / "Balance.class").write_bytes(b"\xca\xfe\xba\xbe")

            tasks = scan_tasks(root, TaskStateStore(root / "state.json"))
            self.assertEqual(len(tasks), 1)

            content = read_task(task_path)
            paths = [attachment.relative_path for attachment in content.attachments]
            self.assertEqual(
                paths,
                ["java/Balance.class", "java/Balance.java", "java/run.bat"],
            )
            context = content.attachment_prompt()
            self.assertIn("class Balance", context)
            self.assertIn("@echo off", context)
            self.assertIn("java/Balance.class", context)
            self.assertIn("附件 3 个", content.preview)
            self.assertEqual(
                [attachment.relative_path for attachment in content.source_attachments],
                ["java/Balance.java"],
            )

    def test_source_file_is_explicit_in_model_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修复 Java 源码中的 bug", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "Example.java").write_text(
                "class Example { void run() {} }",
                encoding="utf-8",
            )
            content = read_task(task_path)
            config = AppConfig(model="vision-model")
            client = ModelClient(config, "test-key")
            captured = {}

            def fake_chat(messages, **_kwargs):
                captured["text"] = messages[1]["content"][0]["text"]
                return '{"thought":"open source","action":{"type":"press","keys":"ctrl+o"}}'

            client._chat = fake_chat
            frame = ScreenFrame(
                jpeg=b"",
                image_width=100,
                image_height=100,
                bounds=ScreenBounds(0, 0, 100, 100),
            )
            client.next_action(content, frame, [], 1, 10, False)
            self.assertIn("EXISTING SOURCE FILES", captured["text"])
            self.assertIn("src\\Example.java", captured["text"])

    def test_planner_uses_source_contents_and_gui_rules(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修复 Java 源码", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "Example.java").write_text(
                "class Example { boolean ok(int n) { return n <= 3; } }",
                encoding="utf-8",
            )
            content = read_task(task_path)
            config = AppConfig(model="vision-model")
            client = ModelClient(config, "test-key")
            captured = {}

            def fake_chat(messages, **_kwargs):
                captured["system"] = messages[0]["content"]
                captured["prompt"] = messages[1]["content"]
                return json.dumps(
                    {
                        "goal": "修复边界条件",
                        "steps": ["打开并滚动源码", "修改条件", "验证"],
                        "planned_edits": [
                            "src/Example.java | n <= 3 改为 n < 3"
                        ],
                        "success_criteria": "编辑器显示修改后的条件",
                    },
                    ensure_ascii=False,
                )

            client._chat = fake_chat
            plan = client.create_plan(
                content,
                "class Example { boolean ok(int n) { return n < 3; } }",
            )
            self.assertEqual(plan.steps[0], "打开并滚动源码")
            self.assertIn("visible GUI actions", captured["system"])
            self.assertIn("mouse-wheel scrolling", captured["prompt"])
            self.assertIn("repeat Up/Down", captured["prompt"])
            self.assertIn("src\\Example.java", captured["prompt"])
            self.assertIn("0001 |", captured["prompt"])
            self.assertIn("CURRENT SOURCE BUFFER", captured["prompt"])
            self.assertIn("return n < 3", captured["prompt"])
            self.assertNotIn("return n <= 3; } }", captured["prompt"])

    def test_web_attachments_are_scanned_as_existing_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.txt"
            task_path.write_text("修复网页样式和脚本", encoding="utf-8")
            web = root / "web"
            web.mkdir()
            (web / "app.js").write_text("const ready = true;", encoding="utf-8")
            (web / "index.html").write_text(
                "<main class='app'>Hello</main>",
                encoding="utf-8",
            )
            (web / "style.css").write_text(".app { color: red; }", encoding="utf-8")

            content = read_task(task_path)
            source_paths = [
                attachment.relative_path
                for attachment in content.source_attachments
            ]
            self.assertEqual(
                source_paths,
                ["web/app.js", "web/index.html", "web/style.css"],
            )
            context = content.attachment_prompt()
            self.assertIn("const ready = true", context)
            self.assertIn("<main", context)
            self.assertIn(".app { color: red; }", context)


class SettingsStoreTests(unittest.TestCase):
    def test_api_key_round_trip_uses_windows_protection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            store = SettingsStore(path)
            config = AppConfig(task_folder=directory, hotkey="Ctrl+Alt+F9")
            store.save(config, api_key="test-secret-value")
            raw = path.read_text(encoding="utf-8")
            self.assertNotIn("test-secret-value", raw)
            loaded = SettingsStore(path)
            loaded.load()
            self.assertEqual(loaded.api_key, "test-secret-value")
            self.assertTrue(loaded.has_saved_key)

    def test_vscode_automation_settings_are_merged_and_restored(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            settings = workspace / ".vscode" / "settings.json"
            settings.parent.mkdir()
            original = '{"editor.fontSize": 15}\n'
            settings.write_text(original, encoding="utf-8")
            guard = VSCodeAutomationSettings(workspace)
            self.assertTrue(guard.apply())
            active = json.loads(settings.read_text(encoding="utf-8"))
            self.assertEqual(active["editor.fontSize"], 15)
            self.assertEqual(active["editor.autoClosingBrackets"], "never")
            self.assertEqual(active["editor.acceptSuggestionOnEnter"], "off")
            guard.restore()
            self.assertEqual(settings.read_text(encoding="utf-8"), original)

    def test_common_source_root_groups_split_source_folders(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_path = root / "task.docx"
            content = TaskContent(
                task=TaskFile(
                    path=task_path,
                    name=task_path.name,
                    suffix=".docx",
                    size=1,
                    modified_ns=1,
                    modified_at="now",
                    status="pending",
                ),
                text="task",
                attachments=[
                    AttachmentFile("01-BS模式/backend/server.js", 1),
                    AttachmentFile("01-BS模式/frontend/js/app.js", 1),
                ],
            )
            self.assertEqual(
                common_source_root(content),
                root / "01-BS模式",
            )


class NotificationPolicyTests(unittest.TestCase):
    def test_run_indicator_uses_green_while_running_and_red_otherwise(
        self,
    ) -> None:
        self.assertEqual(indicator_color(True), RUNNING_COLOR)
        self.assertEqual(indicator_color(False), STOPPED_COLOR)

    def test_app_uses_sound_only_without_modal_or_tray_notifications(self) -> None:
        root = Path(__file__).resolve().parents[1]
        source = (root / "taskpilot" / "ui" / "main_window.py").read_text(
            encoding="utf-8"
        )
        for forbidden in (
            "messagebox",
            "filedialog",
            "grab_set(",
            "_tray_icon.notify(",
        ):
            self.assertNotIn(forbidden, source)
        for required in (
            "play_info_sound",
            "play_success_sound",
            "play_error_sound",
            "_sound_notice",
        ):
            self.assertIn(required, source)


class AgentLoopIntegrationTests(unittest.TestCase):
    def test_dry_run_completes_against_local_model_endpoint(self) -> None:
        responses = [
            {
                "thought": "点击目标",
                "action": {"type": "click", "x": 100, "y": 120},
            },
            {
                "thought": "任务已完成",
                "action": {"type": "finish", "message": "已完成"},
            },
        ]

        class Handler(BaseHTTPRequestHandler):
            calls = 0

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                if len(body) <= 100:
                    self.send_error(400)
                    return
                index = min(Handler.calls, len(responses) - 1)
                Handler.calls += 1
                payload = {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    responses[index], ensure_ascii=False
                                )
                            }
                        }
                    ]
                }
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                task_path = root / "task.txt"
                task_path.write_text("点击屏幕上的目标", encoding="utf-8")
                events: queue.Queue[AgentEvent] = queue.Queue()
                config = AppConfig(
                    task_folder=directory,
                    api_base_url=f"http://127.0.0.1:{server.server_port}/v1",
                    model="test-vision-model",
                    max_steps=4,
                    screenshot_width=1280,
                    request_timeout=20,
                )
                runner = DesktopAgentRunner(
                    task_path=task_path,
                    config=config,
                    api_key="local-test-key",
                    dry_run=True,
                    event_queue=events,
                )
                runner.start()
                assert runner.thread is not None
                runner.thread.join(timeout=20)
                self.assertFalse(runner.thread.is_alive())
                collected = []
                while not events.empty():
                    collected.append(events.get_nowait())
                kinds = [event.kind for event in collected]
                self.assertIn("finished", kinds)
                self.assertGreaterEqual(Handler.calls, 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_routine_identity_ask_is_skipped_without_blocking(self) -> None:
        responses = [
            {
                "thought": "需要个人信息",
                "action": {
                    "type": "ask_user",
                    "message": "请提供班级、姓名、学号",
                },
            },
            {
                "thought": "继续完成任务",
                "action": {"type": "finish", "message": "已完成"},
            },
        ]

        class Handler(BaseHTTPRequestHandler):
            calls = 0

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                index = min(Handler.calls, len(responses) - 1)
                Handler.calls += 1
                payload = {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    responses[index], ensure_ascii=False
                                )
                            },
                        }
                    ]
                }
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                task_path = Path(directory) / "task.txt"
                task_path.write_text("继续完成考核任务", encoding="utf-8")
                events: queue.Queue[AgentEvent] = queue.Queue()
                config = AppConfig(
                    task_folder=directory,
                    api_base_url=f"http://127.0.0.1:{server.server_port}/v1",
                    model="test-vision-model",
                    max_steps=4,
                    screenshot_width=1280,
                    request_timeout=20,
                )
                runner = DesktopAgentRunner(
                    task_path=task_path,
                    config=config,
                    api_key="local-test-key",
                    dry_run=True,
                    event_queue=events,
                )
                runner.start()
                assert runner.thread is not None
                runner.thread.join(timeout=20)
                self.assertFalse(runner.thread.is_alive())
                collected = []
                while not events.empty():
                    collected.append(events.get_nowait())
                kinds = [event.kind for event in collected]
                messages = [
                    str(event.payload.get("message", ""))
                    for event in collected
                ]
                self.assertNotIn("needs_user", kinds)
                self.assertIn("finished", kinds)
                self.assertTrue(
                    any("预先准备" in message for message in messages)
                )
        finally:
            server.shutdown()
            server.server_close()

    def test_manual_block_resumes_same_task_after_hotkey(self) -> None:
        responses = [
            {
                "thought": "需要登录",
                "action": {
                    "type": "ask_user",
                    "message": "请完成登录验证码",
                },
            },
            {
                "thought": "登录后继续",
                "action": {"type": "finish", "message": "已完成"},
            },
        ]

        class Handler(BaseHTTPRequestHandler):
            calls = 0

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                index = min(Handler.calls, len(responses) - 1)
                Handler.calls += 1
                payload = {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    responses[index], ensure_ascii=False
                                )
                            },
                        }
                    ]
                }
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                task_path = Path(directory) / "task.txt"
                task_path.write_text("完成需要登录的任务", encoding="utf-8")
                events: queue.Queue[AgentEvent] = queue.Queue()
                config = AppConfig(
                    task_folder=directory,
                    api_base_url=f"http://127.0.0.1:{server.server_port}/v1",
                    model="test-vision-model",
                    max_steps=5,
                    screenshot_width=1280,
                    request_timeout=20,
                )
                runner = DesktopAgentRunner(
                    task_path=task_path,
                    config=config,
                    api_key="local-test-key",
                    dry_run=True,
                    event_queue=events,
                )
                runner.start()
                assert runner.thread is not None
                collected = []
                for _ in range(20):
                    event = events.get(timeout=2)
                    collected.append(event)
                    if event.kind == "needs_user":
                        break
                self.assertTrue(runner.thread.is_alive())
                self.assertEqual(collected[-1].kind, "needs_user")
                self.assertFalse(runner.toggle_pause())
                runner.thread.join(timeout=20)
                self.assertFalse(runner.thread.is_alive())
                while not events.empty():
                    collected.append(events.get_nowait())
                kinds = [event.kind for event in collected]
                self.assertIn("finished", kinds)
                self.assertNotIn("failed", kinds)
                self.assertGreaterEqual(Handler.calls, 2)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
