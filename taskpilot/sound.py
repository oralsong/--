from __future__ import annotations

import threading
import time


def _play_sequence(notes: tuple[tuple[int, int], ...]) -> None:
    try:
        import winsound

        for frequency, duration in notes:
            winsound.Beep(frequency, duration)
            time.sleep(0.035)
    except Exception:
        try:
            import winsound

            winsound.MessageBeep(winsound.MB_OK)
        except Exception:
            pass


def play_pause_sound() -> None:
    threading.Thread(
        target=_play_sequence,
        args=(((560, 75), (430, 95)),),
        daemon=True,
    ).start()


def play_resume_sound() -> None:
    threading.Thread(
        target=_play_sequence,
        args=(((680, 70), (920, 95)),),
        daemon=True,
    ).start()


def play_info_sound() -> None:
    threading.Thread(
        target=_play_sequence,
        args=(((620, 90),),),
        daemon=True,
    ).start()


def play_success_sound() -> None:
    threading.Thread(
        target=_play_sequence,
        args=(((620, 70), (780, 75), (980, 120)),),
        daemon=True,
    ).start()


def play_error_sound() -> None:
    threading.Thread(
        target=_play_sequence,
        args=(((390, 150), (290, 220)),),
        daemon=True,
    ).start()
