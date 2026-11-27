from __future__ import annotations

import argparse
import sys
import tkinter as tk
from pathlib import Path

from PIL import ImageGrab

from taskpilot.ui.main_window import MainWindow
from taskpilot.wininput import enable_dpi_awareness


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TaskPilot desktop task agent")
    parser.add_argument(
        "--screenshot",
        type=Path,
        help="Render the main window and save a screenshot, then exit.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    enable_dpi_awareness()
    root = tk.Tk()
    MainWindow(root)

    if args.screenshot:
        output = args.screenshot.resolve()
        output.parent.mkdir(parents=True, exist_ok=True)

        def capture() -> None:
            root.update_idletasks()
            image = ImageGrab.grab(window=root.winfo_id())
            image.save(output)
            root.after(100, root.destroy)

        root.after(900, capture)

    try:
        root.mainloop()
    except KeyboardInterrupt:
        try:
            root.destroy()
        except tk.TclError:
            pass
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
