from __future__ import annotations

import base64
import ctypes
import json
import os
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .paths import config_path, default_task_folder, state_path


SPEED_OPTIONS = ("谨慎", "自然", "快速")
SCREENSHOT_WIDTH_OPTIONS = (1280, 1600, 1920)


@dataclass
class AppConfig:
    task_folder: str = field(default_factory=lambda: str(default_task_folder()))
    hotkey: str = "Ctrl+Alt+F9"
    stop_hotkey: str = "F8"
    pause_hotkey: str = "Ctrl+Alt+P"
    restart_hotkey: str = "Ctrl+Alt+R"
    api_base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4.1-mini"
    planning_model: str = ""
    max_steps: int = 80
    input_speed: str = "自然"
    screenshot_width: int = 1600
    dry_run: bool = False
    include_document_images: bool = True
    human_idle_motion: bool = True
    request_timeout: int = 90

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AppConfig":
        allowed = cls.__dataclass_fields__.keys()
        values = {key: raw[key] for key in allowed if key in raw}
        config = cls(**values)
        config.max_steps = max(1, min(200, int(config.max_steps)))
        config.request_timeout = max(20, min(300, int(config.request_timeout)))
        if config.input_speed not in SPEED_OPTIONS:
            config.input_speed = "自然"
        if config.screenshot_width not in SCREENSHOT_WIDTH_OPTIONS:
            config.screenshot_width = 1600
        return config


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _protect_secret(secret: str) -> str:
    if not secret:
        return ""
    data = secret.encode("utf-8")
    buffer = ctypes.create_string_buffer(data)
    in_blob = _DataBlob(
        len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
    )
    out_blob = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "TaskPilot API Key",
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError("Windows could not protect the API key.")
    try:
        protected = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)
    return base64.b64encode(protected).decode("ascii")


def _unprotect_secret(encoded: str) -> str:
    if not encoded:
        return ""
    try:
        protected = base64.b64decode(encoded)
        buffer = ctypes.create_string_buffer(protected)
        in_blob = _DataBlob(
            len(protected),
            ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)),
        )
        out_blob = _DataBlob()
        crypt32 = ctypes.windll.crypt32
        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DataBlob),
            ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DataBlob),
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        description = wintypes.LPWSTR()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            ctypes.byref(description),
            None,
            None,
            None,
            0,
            ctypes.byref(out_blob),
        )
        if not ok:
            return ""
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData).decode("utf-8")
        finally:
            ctypes.windll.kernel32.LocalFree(out_blob.pbData)
            if description:
                ctypes.windll.kernel32.LocalFree(description)
    except (ValueError, OSError, UnicodeDecodeError):
        return ""


class SettingsStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or config_path()
        self.config = AppConfig()
        self.api_key = ""
        self._has_saved_key = False

    @property
    def has_saved_key(self) -> bool:
        return self._has_saved_key

    def load(self) -> AppConfig:
        if not self.path.exists():
            return self.config
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return self.config
        self.config = AppConfig.from_dict(raw)
        self.api_key = _unprotect_secret(str(raw.get("api_key_protected", "")))
        self._has_saved_key = bool(self.api_key)
        return self.config

    def save(self, config: AppConfig, api_key: str | None = None) -> None:
        if api_key is not None:
            self.api_key = api_key.strip()
            self._has_saved_key = bool(self.api_key)
        payload = asdict(config)
        if self.api_key:
            payload["api_key_protected"] = _protect_secret(self.api_key)
        else:
            payload.pop("api_key_protected", None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, self.path)
        self.config = config

    def clear_key(self) -> None:
        self.api_key = ""
        self._has_saved_key = False
        self.save(self.config, api_key="")


class TaskStateStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or state_path()
        self._states: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._states = raw
        except (OSError, json.JSONDecodeError):
            self._states = {}

    def _key(self, path: Path) -> str:
        return str(path.resolve()).casefold()

    def status_for(self, path: Path, mtime_ns: int) -> str:
        entry = self._states.get(self._key(path))
        if not entry or int(entry.get("mtime_ns", -1)) != int(mtime_ns):
            return "pending"
        status = str(entry.get("status", "pending"))
        return status if status in {"pending", "done", "failed"} else "pending"

    def set_status(self, path: Path, mtime_ns: int, status: str) -> None:
        self._states[self._key(path)] = {
            "status": status,
            "mtime_ns": int(mtime_ns),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(self._states, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, self.path)
