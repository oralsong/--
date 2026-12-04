from __future__ import annotations

import ctypes
import math
import os
import random
import re
import time
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache

import jieba
from pypinyin import lazy_pinyin as _lazy_pinyin


SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
WM_INPUTLANGCHANGEREQUEST = 0x0050
KLF_ACTIVATE = 0x00000001

IME_CMODE_NATIVE = 0x0001
MAX_IME_WORD_CHARS = 12
CJK_PATTERN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
CHINESE_PUNCTUATION_KEYS = {
    "，": (0xBC, False),
    "。": (0xBE, False),
    "！": (0x31, True),
    "？": (0xBF, True),
    "：": (0xBA, True),
    "；": (0xBA, False),
    "（": (0x39, True),
    "）": (0x30, True),
    "、": (0xDC, False),
    "“": (0xDE, True),
    "”": (0xDE, True),
}


class InputInterrupted(Exception):
    pass

KEY_MAP = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "win": 0x5B,
    "windows": 0x5B,
    "apps": 0x5D,
    "num0": 0x60,
    "num1": 0x61,
    "num2": 0x62,
    "num3": 0x63,
    "num4": 0x64,
    "num5": 0x65,
    "num6": 0x66,
    "num7": 0x67,
    "num8": 0x68,
    "num9": 0x69,
    "multiply": 0x6A,
    "add": 0x6B,
    "subtract": 0x6D,
    "decimal": 0x6E,
    "divide": 0x6F,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "semicolon": 0xBA,
    "equals": 0xBB,
    "comma": 0xBC,
    "minus": 0xBD,
    "period": 0xBE,
    "slash": 0xBF,
    "backtick": 0xC0,
    "leftbracket": 0xDB,
    "backslash": 0xDC,
    "rightbracket": 0xDD,
    "quote": 0xDE,
}
for _index in range(1, 25):
    KEY_MAP[f"f{_index}"] = 0x6F + _index
EXTENDED_KEY_CODES = {
    0x21,
    0x22,
    0x23,
    0x24,
    0x25,
    0x26,
    0x27,
    0x28,
    0x2D,
    0x2E,
    0x5B,
    0x5D,
}


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class INPUTUNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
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
        ("rcCaret", wintypes.RECT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", INPUTUNION)]


@dataclass(frozen=True)
class ScreenBounds:
    left: int
    top: int
    width: int
    height: int


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def virtual_screen_bounds() -> ScreenBounds:
    user32 = ctypes.windll.user32
    return ScreenBounds(
        left=user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        top=user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        width=user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
        height=user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


def _send_inputs(items: list[INPUT]) -> None:
    if not items:
        return
    array_type = INPUT * len(items)
    array = array_type(*items)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    sent = user32.SendInput(
        len(items), ctypes.byref(array), ctypes.sizeof(INPUT)
    )
    if sent == 0 and len(items):
        time.sleep(0.025)
        sent = user32.SendInput(
            len(items), ctypes.byref(array), ctypes.sizeof(INPUT)
        )
    if sent == 0:
        error = ctypes.get_last_error()
        raise OSError(f"Windows did not accept simulated input (error {error}).")


def _open_ime_context() -> tuple[ctypes.WinDLL, ctypes.WinDLL, int, int] | None:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        imm32 = ctypes.WinDLL("imm32", use_last_error=True)
        imm32.ImmGetContext.argtypes = [wintypes.HWND]
        imm32.ImmGetContext.restype = wintypes.HANDLE
        imm32.ImmReleaseContext.argtypes = [wintypes.HWND, wintypes.HANDLE]
        imm32.ImmReleaseContext.restype = wintypes.BOOL
        imm32.ImmGetConversionStatus.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        imm32.ImmGetConversionStatus.restype = wintypes.BOOL
        imm32.ImmSetConversionStatus.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        imm32.ImmSetConversionStatus.restype = wintypes.BOOL
        hwnd = int(user32.GetForegroundWindow())
        if not hwnd:
            return None
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetGUIThreadInfo.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(GUITHREADINFO),
        ]
        user32.GetGUIThreadInfo.restype = wintypes.BOOL
        thread_id = int(
            user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), None)
        )
        focus_hwnd = hwnd
        if thread_id:
            info = GUITHREADINFO()
            info.cbSize = ctypes.sizeof(info)
            if user32.GetGUIThreadInfo(thread_id, ctypes.byref(info)):
                focus_hwnd = int(info.hwndFocus or info.hwndActive or hwnd)
        context = imm32.ImmGetContext(wintypes.HWND(focus_hwnd))
        if not context:
            return None
        return user32, imm32, focus_hwnd, int(context)
    except Exception:
        return None


def _mouse_input(dx: int, dy: int, flags: int, data: int = 0) -> INPUT:
    item = INPUT(type=INPUT_MOUSE)
    item.union.mi = MOUSEINPUT(
        dx=dx,
        dy=dy,
        mouseData=data & 0xFFFFFFFF,
        dwFlags=flags,
        time=0,
        dwExtraInfo=0,
    )
    return item


def _key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    item = INPUT(type=INPUT_KEYBOARD)
    item.union.ki = KEYBDINPUT(
        wVk=vk,
        wScan=scan,
        dwFlags=flags,
        time=0,
        dwExtraInfo=0,
    )
    return item


def get_cursor_position() -> tuple[int, int]:
    point = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y


def foreground_window_title() -> str:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = int(user32.GetForegroundWindow())
        if not hwnd:
            return ""
        length = int(user32.GetWindowTextLengthW(wintypes.HWND(hwnd)))
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(wintypes.HWND(hwnd), buffer, length + 1)
        return buffer.value
    except Exception:
        return ""


def foreground_window_class() -> str:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = int(user32.GetForegroundWindow())
        if not hwnd:
            return ""
        buffer = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(wintypes.HWND(hwnd), buffer, 256)
        return buffer.value
    except Exception:
        return ""


def foreground_window_rect() -> tuple[int, int, int, int] | None:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = int(user32.GetForegroundWindow())
        if not hwnd:
            return None
        rect = wintypes.RECT()
        if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            return None
        return rect.left, rect.top, rect.right, rect.bottom
    except Exception:
        return None


def _absolute_mouse_move(x: int, y: int) -> None:
    bounds = virtual_screen_bounds()
    width = max(1, bounds.width - 1)
    height = max(1, bounds.height - 1)
    normalized_x = round((x - bounds.left) * 65535 / width)
    normalized_y = round((y - bounds.top) * 65535 / height)
    flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    _send_inputs([_mouse_input(normalized_x, normalized_y, flags)])


def _speed_profile(label: str) -> tuple[float, int, float]:
    if label == "谨慎":
        return 1.45, 18, 0.035
    if label == "快速":
        return 0.68, 11, 0.009
    return 1.0, 14, 0.018


def pinyin_for_text(text: str) -> str:
    if not text:
        return ""
    syllables = _lazy_pinyin(
        text,
        errors=lambda chars: list(chars),
    )
    result = "".join(str(syllable) for syllable in syllables).casefold()
    return result if result.isascii() and result.isalpha() else ""


def open_folder_in_explorer(path) -> None:
    os.startfile(str(path))


@lru_cache(maxsize=256)
def _chinese_word_spans(text: str) -> dict[int, int]:
    spans: dict[int, int] = {}
    offset = 0
    for token in jieba.cut(text, cut_all=False):
        if (
            1 < len(token) <= MAX_IME_WORD_CHARS
            and all(CJK_PATTERN.fullmatch(char) for char in token)
        ):
            spans[offset] = offset + len(token)
        offset += len(token)
    return spans


def next_chinese_word(text: str, start: int) -> tuple[str, int]:
    """Return the next locally segmented Chinese word, or one character."""
    end = _chinese_word_spans(text).get(start, start + 1)
    return text[start:end], end


def generate_mouse_path(
    start: tuple[int, int],
    target: tuple[int, int],
    speed: str = "自然",
    rng: random.Random | None = None,
) -> list[tuple[int, int, float]]:
    rng = rng or random.Random()
    x0, y0 = start
    x1, y1 = target
    dx, dy = x1 - x0, y1 - y0
    distance = math.hypot(dx, dy)
    if distance < 2:
        return [(x1, y1, 0.01)]

    speed_factor, density, base_pause = _speed_profile(speed)
    perpendicular = (-dy / distance, dx / distance)
    unit_x, unit_y = dx / distance, dy / distance
    bend_scale = min(48.0, max(5.0, distance * rng.uniform(0.035, 0.11)))
    phase = rng.uniform(0, math.pi * 2)

    overshoot_distance = 0.0
    if distance > 120 and rng.random() < 0.58:
        overshoot_distance = rng.uniform(2.0, min(14.0, distance * 0.035))
    main_x = x1 + unit_x * overshoot_distance
    main_y = y1 + unit_y * overshoot_distance
    if overshoot_distance:
        main_x += perpendicular[0] * rng.uniform(-3.0, 3.0)
        main_y += perpendicular[1] * rng.uniform(-3.0, 3.0)

    points: list[tuple[int, int, float]] = [
        (
            x0 + rng.randint(-1, 1),
            y0 + rng.randint(-1, 1),
            rng.uniform(0.10, 0.34) * speed_factor,
        )
    ]
    previous = (x0, y0)
    segment_count = 3 if distance > 240 else 2
    progress = 0.0
    for segment_index in range(segment_count):
        if segment_index == segment_count - 1:
            progress = 1.0
            segment_end = (round(main_x), round(main_y))
        else:
            progress += rng.uniform(0.22, 0.46)
            progress = min(progress, 0.82)
            lateral = rng.uniform(-bend_scale, bend_scale) * 0.45
            segment_end = (
                round(x0 + (main_x - x0) * progress + perpendicular[0] * lateral),
                round(y0 + (main_y - y0) * progress + perpendicular[1] * lateral),
            )

        segment_dx = segment_end[0] - previous[0]
        segment_dy = segment_end[1] - previous[1]
        segment_distance = math.hypot(segment_dx, segment_dy)
        if segment_distance < 1:
            continue
        segment_perpendicular = (
            -segment_dy / segment_distance,
            segment_dx / segment_distance,
        )
        bend = rng.uniform(-bend_scale, bend_scale)
        control_1 = (
            previous[0] + segment_dx * rng.uniform(0.18, 0.34)
            + segment_perpendicular[0] * bend,
            previous[1] + segment_dy * rng.uniform(0.18, 0.34)
            + segment_perpendicular[1] * bend,
        )
        control_2 = (
            previous[0] + segment_dx * rng.uniform(0.62, 0.82)
            - segment_perpendicular[0] * bend * rng.uniform(0.15, 0.55),
            previous[1] + segment_dy * rng.uniform(0.62, 0.82)
            - segment_perpendicular[1] * bend * rng.uniform(0.15, 0.55),
        )
        segment_steps = max(
            4,
            min(
                38,
                int(segment_distance / density) + rng.randint(4, 10),
            ),
        )
        for index in range(1, segment_steps + 1):
            t = index / segment_steps
            smooth = t * t * (3.0 - 2.0 * t)
            one_minus = 1.0 - smooth
            px = (
                one_minus**3 * previous[0]
                + 3 * one_minus**2 * smooth * control_1[0]
                + 3 * one_minus * smooth**2 * control_2[0]
                + smooth**3 * segment_end[0]
            )
            py = (
                one_minus**3 * previous[1]
                + 3 * one_minus**2 * smooth * control_1[1]
                + 3 * one_minus * smooth**2 * control_2[1]
                + smooth**3 * segment_end[1]
            )
            wobble_amplitude = min(7.0, max(1.0, distance * 0.012))
            wobble = (
                math.sin(phase + t * math.pi * 2.8)
                * (1.0 - t * 0.65)
                * wobble_amplitude
            )
            px += segment_perpendicular[0] * wobble
            py += segment_perpendicular[1] * wobble
            point = (round(px), round(py))
            travelled = math.hypot(
                point[0] - previous[0],
                point[1] - previous[1],
            )
            velocity_wave = 0.62 + 0.70 * abs(
                math.sin(phase + t * math.pi * 2.3)
            )
            delay = (
                base_pause + min(0.014, travelled / 14000.0)
            ) * speed_factor * velocity_wave
            pause_roll = rng.random()
            if pause_roll < 0.022:
                delay += rng.uniform(0.045, 0.16)
            elif pause_roll < 0.028:
                delay += rng.uniform(0.18, 0.38)
            points.append((point[0], point[1], delay))
        previous = segment_end
        if segment_index < segment_count - 1:
            rest_roll = rng.random()
            if rest_roll < 0.22:
                points.append(
                    (
                        segment_end[0],
                        segment_end[1],
                        rng.uniform(0.035, 0.11) * speed_factor,
                    )
                )
            elif rest_roll < 0.30:
                points.append(
                    (
                        segment_end[0],
                        segment_end[1],
                        rng.uniform(0.16, 0.34) * speed_factor,
                    )
                )

    if overshoot_distance:
        correction_steps = rng.randint(4, 8)
        correction_dx = x1 - previous[0]
        correction_dy = y1 - previous[1]
        correction_distance = max(1.0, math.hypot(correction_dx, correction_dy))
        correction_perpendicular = (
            -correction_dy / correction_distance,
            correction_dx / correction_distance,
        )
        for index in range(1, correction_steps + 1):
            t = index / correction_steps
            smooth = t * t * (3.0 - 2.0 * t)
            lateral = (
                math.sin(phase + t * math.pi * 3.2)
                * (1.0 - t)
                * rng.uniform(0.8, 2.4)
            )
            px = previous[0] + correction_dx * smooth
            py = previous[1] + correction_dy * smooth
            px += correction_perpendicular[0] * lateral
            py += correction_perpendicular[1] * lateral
            points.append(
                (
                    round(px),
                    round(py),
                    rng.uniform(0.014, 0.042) * speed_factor,
                )
            )
    points[-1] = (x1, y1, points[-1][2])
    return points


class WindowsInput:
    def __init__(self, speed: str = "自然") -> None:
        self.speed = speed
        self.rng = random.Random()
        self.ime_candidate_selector: Callable[[str, str], bool] | None = None
        self._source_edit_typing = False

    def move_to(self, x: int, y: int) -> None:
        start = get_cursor_position()
        for px, py, delay in generate_mouse_path(start, (x, y), self.speed, self.rng):
            _absolute_mouse_move(px, py)
            time.sleep(delay)

    def idle_micro_move(self, x: int, y: int) -> None:
        bounds = virtual_screen_bounds()
        x = max(bounds.left, min(bounds.left + bounds.width - 1, x))
        y = max(bounds.top, min(bounds.top + bounds.height - 1, y))
        _absolute_mouse_move(x, y)
        time.sleep(self.rng.uniform(0.025, 0.09))

    def _button(self, flags_down: int, flags_up: int) -> None:
        _send_inputs([_mouse_input(0, 0, flags_down)])
        time.sleep(self.rng.uniform(0.045, 0.11))
        _send_inputs([_mouse_input(0, 0, flags_up)])

    def click(self, x: int, y: int, button: str = "left", double: bool = False) -> None:
        self.move_to(x, y)
        time.sleep(self.rng.uniform(0.04, 0.09))
        if button == "right":
            down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
        else:
            down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP
        self._button(down, up)
        if double:
            time.sleep(self.rng.uniform(0.07, 0.13))
            self._button(down, up)

    def drag(
        self,
        start: tuple[int, int],
        end: tuple[int, int],
        button: str = "left",
    ) -> None:
        self.move_to(*start)
        time.sleep(self.rng.uniform(0.05, 0.1))
        down = MOUSEEVENTF_RIGHTDOWN if button == "right" else MOUSEEVENTF_LEFTDOWN
        up = MOUSEEVENTF_RIGHTUP if button == "right" else MOUSEEVENTF_LEFTUP
        _send_inputs([_mouse_input(0, 0, down)])
        try:
            time.sleep(self.rng.uniform(0.08, 0.16))
            for px, py, delay in generate_mouse_path(
                start, end, self.speed, self.rng
            ):
                _absolute_mouse_move(px, py)
                time.sleep(max(0.008, delay * 1.15))
        finally:
            _send_inputs([_mouse_input(0, 0, up)])

    def scroll(self, x: int, y: int, amount: int) -> None:
        self.move_to(x, y)
        clicks = int(amount)
        if clicks == 0:
            return
        direction = 1 if clicks > 0 else -1
        remaining = min(12, abs(clicks))
        speed_factor = _speed_profile(self.speed)[0]
        time.sleep(self.rng.uniform(0.075, 0.22) * speed_factor)
        phase = self.rng.uniform(0, math.pi * 2)
        while remaining > 0:
            chunk_size = min(remaining, self.rng.randint(1, 3))
            for _ in range(chunk_size):
                _send_inputs(
                    [_mouse_input(0, 0, MOUSEEVENTF_WHEEL, 120 * direction)]
                )
                remaining -= 1
                velocity_wave = 0.72 + 0.58 * abs(
                    math.sin(phase + remaining * 0.83)
                )
                delay = self.rng.uniform(0.025, 0.065) * speed_factor
                delay *= velocity_wave
                if self.rng.random() < 0.10:
                    delay += self.rng.uniform(0.07, 0.20)
                time.sleep(delay)
            if remaining:
                pause_roll = self.rng.random()
                if pause_roll < 0.62:
                    time.sleep(self.rng.uniform(0.045, 0.16) * speed_factor)
                elif pause_roll < 0.90:
                    time.sleep(self.rng.uniform(0.18, 0.42) * speed_factor)
                else:
                    time.sleep(self.rng.uniform(0.45, 0.85) * speed_factor)

    def _key_down(self, vk: int, extended: bool = False) -> None:
        flags = KEYEVENTF_EXTENDEDKEY if extended else 0
        _send_inputs([_key_input(vk=vk, flags=flags)])

    def _key_up(self, vk: int, extended: bool = False) -> None:
        flags = KEYEVENTF_KEYUP | (
            KEYEVENTF_EXTENDEDKEY if extended else 0
        )
        _send_inputs([_key_input(vk=vk, flags=flags)])

    def press_combo(self, combo: str) -> None:
        raw_tokens = [
            token.strip().lower()
            for token in combo.replace(",", "+").split("+")
            if token.strip()
        ]
        if not raw_tokens:
            raise ValueError("按键组合为空。")
        modifier_tokens = {"ctrl", "control", "alt", "shift", "win", "windows"}
        modifiers: list[int] = []
        regular_keys: list[int] = []
        for token in raw_tokens:
            if token in KEY_MAP:
                vk = KEY_MAP[token]
            elif len(token) == 1 and token.isascii() and token.isalnum():
                vk = ord(token.upper())
            else:
                raise ValueError(f"不支持的按键：{token}")
            if token in modifier_tokens:
                modifiers.append(vk)
            else:
                regular_keys.append(vk)
        vk_keys = [*modifiers, *regular_keys]
        pressed: list[int] = []
        try:
            for vk in vk_keys:
                self._key_down(vk, extended=vk in EXTENDED_KEY_CODES)
                pressed.append(vk)
                time.sleep(self.rng.uniform(0.012, 0.035))
            time.sleep(self.rng.uniform(0.025, 0.06))
        finally:
            for vk in reversed(pressed):
                self._key_up(vk, extended=vk in EXTENDED_KEY_CODES)
                time.sleep(self.rng.uniform(0.008, 0.02))

    def press_repeat(
        self,
        key: str,
        count: int,
        pause_callback: Callable[[], None] | None = None,
    ) -> None:
        token = key.strip().lower()
        if token in KEY_MAP:
            vk = KEY_MAP[token]
        elif len(token) == 1 and token.isascii() and token.isalnum():
            vk = ord(token.upper())
        else:
            raise ValueError(f"不支持的重复按键：{key}")
        actual_count = max(1, min(200, int(count)))
        speed_factor = _speed_profile(self.speed)[0]
        for _ in range(actual_count):
            if pause_callback:
                pause_callback()
            extended = vk in EXTENDED_KEY_CODES
            self._key_down(vk, extended=extended)
            time.sleep(self.rng.uniform(0.018, 0.052) * speed_factor)
            self._key_up(vk, extended=extended)
            delay = self.rng.uniform(0.025, 0.085) * speed_factor
            if self.rng.random() < 0.10:
                delay += self.rng.uniform(0.06, 0.18)
            time.sleep(delay)

    def select_lines_down(
        self,
        line_count: int,
        pause_callback: Callable[[], None] | None = None,
        include_line_end: bool = True,
    ) -> None:
        count = max(0, int(line_count))
        shift = KEY_MAP["shift"]
        self._key_down(shift)
        try:
            if count:
                self.press_repeat(
                    "down",
                    count,
                    pause_callback=pause_callback,
                )
            if include_line_end:
                self.press_repeat(
                    "end",
                    1,
                    pause_callback=pause_callback,
                )
        finally:
            self._key_up(shift)

    def replace_current_line(
        self,
        text: str,
        delete_count: int,
        current_line_length: int,
        current_column: int,
        pause_callback: Callable[[], None] | None = None,
    ) -> None:
        if pause_callback:
            pause_callback()
        if current_column <= 0 or current_line_length < 0:
            raise ValueError("无法确定当前行的光标位置。")
        travel_count = max(0, int(current_line_length) - int(current_column) + 1)
        if travel_count > 0:
            self.press_repeat(
                "right",
                travel_count,
                pause_callback=pause_callback,
            )
        time.sleep(self.rng.uniform(0.035, 0.09))
        self.press_repeat(
            "backspace",
            max(1, min(200, int(delete_count))),
            pause_callback=pause_callback,
        )
        time.sleep(self.rng.uniform(0.045, 0.12))
        self.type_text(text, pause_callback=pause_callback)

    def replace_column_range(
        self,
        column_start: int,
        delete_count: int,
        text: str,
        current_column: int,
        old_text: str = "",
        pause_callback: Callable[[], None] | None = None,
    ) -> None:
        if pause_callback:
            pause_callback()
        if current_column <= 0:
            raise ValueError("无法读取当前光标列，不能执行源码范围替换。")

        def move_horizontal(count: int, forward: bool) -> None:
            if count <= 0:
                return
            self.press_repeat(
                "right" if forward else "left",
                count,
                pause_callback=pause_callback,
            )
            time.sleep(self.rng.uniform(0.035, 0.09))

        horizontal_delta = int(column_start) - int(current_column)
        if horizontal_delta > 0:
            move_horizontal(horizontal_delta, forward=True)
        elif horizontal_delta < 0:
            move_horizontal(abs(horizontal_delta), forward=False)

        if old_text and len(old_text) == int(delete_count):
            matcher = SequenceMatcher(None, old_text, text, autojunk=False)
            for operation, old_start, old_end, new_start, new_end in matcher.get_opcodes():
                old_length = old_end - old_start
                new_fragment = text[new_start:new_end]
                if operation == "equal":
                    move_horizontal(old_length, forward=True)
                    continue
                if operation in {"delete", "replace"} and old_length > 0:
                    move_horizontal(old_length, forward=True)
                    self.press_repeat(
                        "backspace",
                        old_length,
                        pause_callback=pause_callback,
                    )
                    time.sleep(self.rng.uniform(0.035, 0.09))
                if new_fragment:
                    self.type_text(
                        new_fragment,
                        pause_callback=pause_callback,
                        source_edit=True,
                    )
                if pause_callback:
                    pause_callback()
            return

        fragment_end_column = int(column_start) + max(0, int(delete_count))
        move_horizontal(
            fragment_end_column - int(column_start),
            forward=True,
        )
        if delete_count > 0:
            self.press_repeat(
                "backspace",
                delete_count,
                pause_callback=pause_callback,
            )
            time.sleep(self.rng.uniform(0.035, 0.09))
        if text:
            self.type_text(
                text,
                pause_callback=pause_callback,
                source_edit=True,
            )

    def insert_comment_above(
        self,
        comment: str,
        current_column: int,
        pause_callback: Callable[[], None] | None = None,
    ) -> None:
        if pause_callback:
            pause_callback()
        if current_column <= 0:
            raise ValueError("无法确定注释插入位置。")
        left_count = current_column - 1
        if left_count > 0:
            self.press_repeat(
                "left",
                left_count,
                pause_callback=pause_callback,
            )
            time.sleep(self.rng.uniform(0.035, 0.09))
        # Splitting at column zero creates the blank line immediately above
        # the source line. Up then puts the caret on that blank line.
        self.press_repeat("enter", 1, pause_callback=pause_callback)
        time.sleep(self.rng.uniform(0.05, 0.12))
        self.press_repeat("up", 1, pause_callback=pause_callback)
        time.sleep(self.rng.uniform(0.05, 0.12))
        self.type_text(
            comment,
            pause_callback=pause_callback,
            source_edit=True,
        )

    def _type_unicode_unit(self, unit: int) -> None:
        _send_inputs(
            [
                _key_input(scan=unit, flags=KEYEVENTF_UNICODE),
                _key_input(scan=unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP),
            ]
        )

    def _ime_conversion_status(self) -> tuple[int, int] | None:
        opened = _open_ime_context()
        if opened is None:
            return None
        _user32, imm32, hwnd, context = opened
        try:
            conversion = wintypes.DWORD()
            sentence = wintypes.DWORD()
            if not imm32.ImmGetConversionStatus(
                context,
                ctypes.byref(conversion),
                ctypes.byref(sentence),
            ):
                return None
            return int(conversion.value), int(sentence.value)
        finally:
            imm32.ImmReleaseContext(wintypes.HWND(hwnd), context)

    def _set_ime_native_mode(self, native: bool) -> bool:
        opened = _open_ime_context()
        if opened is None:
            return False
        _user32, imm32, hwnd, context = opened
        try:
            conversion = wintypes.DWORD()
            sentence = wintypes.DWORD()
            if not imm32.ImmGetConversionStatus(
                context,
                ctypes.byref(conversion),
                ctypes.byref(sentence),
            ):
                return False
            desired = int(conversion.value)
            if native:
                desired |= IME_CMODE_NATIVE
            else:
                desired &= ~IME_CMODE_NATIVE
            if desired == int(conversion.value):
                return True
            return bool(
                imm32.ImmSetConversionStatus(
                    context,
                    desired,
                    int(sentence.value),
                )
            )
        finally:
            imm32.ImmReleaseContext(wintypes.HWND(hwnd), context)

    def _restore_ime_status(self, status: tuple[int, int] | None) -> None:
        if status is None:
            return
        opened = _open_ime_context()
        if opened is None:
            return
        _user32, imm32, hwnd, context = opened
        try:
            imm32.ImmSetConversionStatus(context, status[0], status[1])
        finally:
            imm32.ImmReleaseContext(wintypes.HWND(hwnd), context)

    def _foreground_keyboard_layout(self) -> int | None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND,
                ctypes.POINTER(wintypes.DWORD),
            ]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
            user32.GetKeyboardLayout.restype = wintypes.HANDLE
            hwnd = int(user32.GetForegroundWindow())
            if not hwnd:
                return None
            thread_id = int(
                user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), None)
            )
            layout = int(user32.GetKeyboardLayout(thread_id))
            return layout or None
        except Exception:
            return None

    def _activate_input_language(self, chinese: bool) -> bool:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.LoadKeyboardLayoutW.argtypes = [
                wintypes.LPCWSTR,
                wintypes.UINT,
            ]
            user32.LoadKeyboardLayoutW.restype = wintypes.HANDLE
            user32.PostMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            user32.PostMessageW.restype = wintypes.BOOL
            hwnd = int(user32.GetForegroundWindow())
            if not hwnd:
                return False
            layout_name = "00000804" if chinese else "00000409"
            layout = int(user32.LoadKeyboardLayoutW(layout_name, KLF_ACTIVATE))
            if not layout:
                return False
            accepted = bool(
                user32.PostMessageW(
                    wintypes.HWND(hwnd),
                    WM_INPUTLANGCHANGEREQUEST,
                    0,
                    layout,
                )
            )
            if accepted:
                time.sleep(self.rng.uniform(0.12, 0.24))
            return accepted
        except Exception:
            return False

    def _restore_input_language(self, layout: int | None) -> None:
        if not layout:
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.PostMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            user32.PostMessageW.restype = wintypes.BOOL
            hwnd = int(user32.GetForegroundWindow())
            if hwnd:
                user32.PostMessageW(
                    wintypes.HWND(hwnd),
                    WM_INPUTLANGCHANGEREQUEST,
                    0,
                    layout,
                )
                time.sleep(self.rng.uniform(0.08, 0.16))
        except Exception:
            return

    def _physical_key_for_char(
        self,
        char: str,
    ) -> tuple[int, bool] | None:
        mapped = CHINESE_PUNCTUATION_KEYS.get(char)
        if mapped:
            return mapped
        try:
            result = int(ctypes.WinDLL("user32").VkKeyScanW(ord(char)))
        except Exception:
            return None
        if result == -1:
            return None
        vk = result & 0xFF
        state = (result >> 8) & 0xFF
        if state & 0x06:
            return None
        return vk, bool(state & 0x01)

    def _type_physical_char(self, char: str) -> bool:
        key = self._physical_key_for_char(char)
        if key is None:
            return False
        vk, shifted = key
        extended = vk in EXTENDED_KEY_CODES
        fast = self._source_edit_typing
        try:
            if shifted:
                self._key_down(KEY_MAP["shift"])
                time.sleep(
                    self.rng.uniform(0.010, 0.020)
                    if fast
                    else self.rng.uniform(0.018, 0.045)
                )
            self._key_down(vk, extended=extended)
            time.sleep(
                self.rng.uniform(0.022, 0.045)
                if fast
                else self.rng.uniform(0.035, 0.09)
            )
            self._key_up(vk, extended=extended)
            time.sleep(
                self.rng.uniform(0.015, 0.032)
                if fast
                else self.rng.uniform(0.018, 0.055)
            )
            if shifted:
                self._key_up(KEY_MAP["shift"])
                time.sleep(
                    self.rng.uniform(0.008, 0.018)
                    if fast
                    else self.rng.uniform(0.012, 0.035)
                )
            return True
        except Exception:
            if shifted:
                self._key_up(KEY_MAP["shift"])
            return False

    def type_text(
        self,
        text: str,
        pause_callback: Callable[[], None] | None = None,
        source_edit: bool = False,
    ) -> None:
        timing_profiles = {
            "谨慎": {
                "burst": (0.055, 0.16),
                "normal": (0.18, 0.42),
                "slow": (0.46, 0.95),
                "burst_chars": (2, 6),
                "rest": (0.35, 1.25),
                "think": (1.2, 2.8),
            },
            "自然": {
                "burst": (0.022, 0.085),
                "normal": (0.09, 0.24),
                "slow": (0.30, 0.70),
                "burst_chars": (4, 10),
                "rest": (0.24, 0.95),
                "think": (0.9, 2.2),
            },
            "快速": {
                "burst": (0.012, 0.05),
                "normal": (0.055, 0.15),
                "slow": (0.20, 0.48),
                "burst_chars": (5, 12),
                "rest": (0.18, 0.72),
                "think": (0.7, 1.7),
            },
            "源码": {
                "burst": (0.050, 0.105),
                "normal": (0.13, 0.26),
                "slow": (0.30, 0.55),
                "burst_chars": (3, 7),
                "rest": (0.32, 0.75),
                "think": (0.80, 1.40),
            },
        }
        timing = (
            timing_profiles["源码"]
            if source_edit
            else timing_profiles.get(self.speed, timing_profiles["自然"])
        )
        previous_source_edit = self._source_edit_typing
        self._source_edit_typing = source_edit
        burst_limit = self.rng.randint(*timing["burst_chars"])
        burst_characters = 0
        initial_ime_status = self._ime_conversion_status()
        initial_layout = self._foreground_keyboard_layout()
        active_language: bool | None = None

        def ensure_language(chinese: bool) -> bool:
            nonlocal active_language
            if active_language is chinese:
                return True
            if self._set_ime_native_mode(chinese):
                active_language = chinese
                return True
            if self._activate_input_language(chinese):
                active_language = chinese
                return True
            return False

        def key_delay(
            multiplier: float = 1.0,
            punctuation: bool = False,
            allow_long_pause: bool = True,
        ) -> None:
            nonlocal burst_characters, burst_limit
            roll = self.rng.random()
            if roll < 0.64:
                delay_range = timing["burst"]
            elif roll < 0.90:
                delay_range = timing["normal"]
            else:
                delay_range = timing["slow"]
            delay = self.rng.uniform(*delay_range) * multiplier
            if punctuation:
                delay += self.rng.uniform(0.08, 0.28)
            if not allow_long_pause:
                delay = min(delay, 0.26)
            time.sleep(delay)
            burst_characters += 1
            if burst_characters >= burst_limit:
                if allow_long_pause:
                    time.sleep(self.rng.uniform(*timing["rest"]))
                else:
                    time.sleep(self.rng.uniform(0.025, 0.09))
                burst_characters = 0
                burst_limit = self.rng.randint(*timing["burst_chars"])
            elif allow_long_pause and self.rng.random() < 0.035:
                time.sleep(self.rng.uniform(*timing["think"]))

        try:
            index = 0
            while index < len(text):
                char = text[index]
                if char in {"\r"}:
                    index += 1
                    continue
                if char == "\n":
                    if pause_callback:
                        pause_callback()
                    ensure_language(False)
                    self.press_combo("enter")
                    key_delay(1.2)
                    index += 1
                    continue
                if char == "\t":
                    if pause_callback:
                        pause_callback()
                    ensure_language(False)
                    self.press_combo("tab")
                    key_delay(1.1)
                    index += 1
                    continue

                if source_edit and char.isascii() and char.isprintable():
                    if pause_callback:
                        pause_callback()
                    self._type_unicode_unit(ord(char))
                    key_delay(
                        1.0,
                        punctuation=char in "，。,.!?！？：:;；",
                    )
                    index += 1
                    continue

                if CJK_PATTERN.fullmatch(char):
                    group, end = next_chinese_word(text, index)
                    if pause_callback:
                        pause_callback()
                    pinyin = pinyin_for_text(group)
                    typed_composition = False
                    if pinyin and ensure_language(True):
                        typed_composition = True
                        for syllable_char in pinyin:
                            if pause_callback:
                                pause_callback()
                            if not self._type_physical_char(syllable_char):
                                typed_composition = False
                                break
                            key_delay(1.05, allow_long_pause=False)
                    if typed_composition:
                        time.sleep(self.rng.uniform(0.08, 0.18))
                        if pause_callback:
                            pause_callback()
                        selected = False
                        if self.ime_candidate_selector:
                            try:
                                selected = self.ime_candidate_selector(
                                    group,
                                    pinyin,
                                )
                            except InputInterrupted:
                                raise
                            except Exception:
                                selected = False
                        if selected:
                            time.sleep(self.rng.uniform(0.12, 0.28))
                            index = end
                            continue
                        self.press_combo("esc")
                        time.sleep(self.rng.uniform(0.04, 0.10))
                    encoded = group.encode("utf-16-le", errors="surrogatepass")
                    for offset in range(0, len(encoded), 2):
                        if pause_callback:
                            pause_callback()
                        self._type_unicode_unit(
                            int.from_bytes(
                                encoded[offset : offset + 2],
                                "little",
                            )
                        )
                        key_delay(1.05, allow_long_pause=False)
                    time.sleep(self.rng.uniform(0.06, 0.16))
                    index = end
                    continue

                if pause_callback:
                    pause_callback()
                is_chinese_punctuation = char in CHINESE_PUNCTUATION_KEYS
                can_type_physically = (
                    char.isascii() and char.isprintable()
                ) or is_chinese_punctuation
                if can_type_physically and ensure_language(
                    is_chinese_punctuation
                ):
                    typed = self._type_physical_char(char)
                else:
                    typed = False
                if not typed:
                    encoded = char.encode("utf-16-le", errors="surrogatepass")
                    for offset in range(0, len(encoded), 2):
                        self._type_unicode_unit(
                            int.from_bytes(
                                encoded[offset : offset + 2],
                                "little",
                            )
                        )
                key_delay(
                    1.0,
                    punctuation=char in "，。,.!?！？：:;；",
                )
                index += 1
        except InputInterrupted:
            try:
                self.press_combo("esc")
            except Exception:
                pass
            raise
        except Exception:
            try:
                self.press_combo("esc")
            except Exception:
                pass
            raise
        finally:
            self._source_edit_typing = previous_source_edit
            self._restore_input_language(initial_layout)
            self._restore_ime_status(initial_ime_status)

def parse_hotkey(display: str) -> tuple[int, int]:
    tokens = [part.strip().lower() for part in display.split("+") if part.strip()]
    if not tokens:
        raise ValueError("快捷键为空。")
    modifiers = 0
    keys: list[str] = []
    for token in tokens:
        if token in {"ctrl", "control"}:
            modifiers |= MOD_CONTROL
        elif token == "alt":
            modifiers |= MOD_ALT
        elif token == "shift":
            modifiers |= MOD_SHIFT
        elif token in {"win", "windows"}:
            modifiers |= MOD_WIN
        else:
            keys.append(token)
    if len(keys) != 1:
        raise ValueError("快捷键需要且只能包含一个主按键。")
    key = keys[0]
    if key in KEY_MAP:
        vk = KEY_MAP[key]
    elif len(key) == 1 and key.isascii() and key.isalnum():
        vk = ord(key.upper())
    else:
        raise ValueError(f"快捷键包含不支持的按键：{key}")
    if not modifiers and not (len(key) >= 2 and key.startswith("f")):
        raise ValueError("快捷键至少需要一个 Ctrl、Alt、Shift 或 Win 修饰键。")
    return modifiers, vk
