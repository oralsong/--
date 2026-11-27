from __future__ import annotations

import os
from pathlib import Path


APP_NAME = "TaskPilot"


def local_data_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    path = base / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def config_path() -> Path:
    return local_data_dir() / "config.json"


def state_path() -> Path:
    return local_data_dir() / "task_state.json"


def log_dir() -> Path:
    path = local_data_dir() / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def default_task_folder() -> Path:
    documents = Path(os.environ.get("USERPROFILE", Path.home())) / "Documents"
    path = documents / APP_NAME / "Inbox"
    path.mkdir(parents=True, exist_ok=True)
    return path
