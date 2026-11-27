from __future__ import annotations

import io
from dataclasses import dataclass

import mss
from PIL import Image

from .wininput import ScreenBounds, virtual_screen_bounds


@dataclass(frozen=True)
class ScreenFrame:
    jpeg: bytes
    image_width: int
    image_height: int
    bounds: ScreenBounds

    def map_point(self, x: float, y: float) -> tuple[int, int]:
        screen_x = self.bounds.left + round(
            (float(x) / max(1, self.image_width)) * self.bounds.width
        )
        screen_y = self.bounds.top + round(
            (float(y) / max(1, self.image_height)) * self.bounds.height
        )
        screen_x = max(self.bounds.left, min(self.bounds.left + self.bounds.width - 1, screen_x))
        screen_y = max(self.bounds.top, min(self.bounds.top + self.bounds.height - 1, screen_y))
        return screen_x, screen_y


class ScreenCapture:
    def __init__(self, max_width: int = 1600) -> None:
        self.max_width = max_width

    def capture(self) -> ScreenFrame:
        bounds = virtual_screen_bounds()
        factory = getattr(mss, "MSS", mss.mss)
        with factory() as capture:
            monitor = {
                "left": bounds.left,
                "top": bounds.top,
                "width": bounds.width,
                "height": bounds.height,
            }
            raw = capture.grab(monitor)
            image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        if image.width > self.max_width:
            ratio = self.max_width / image.width
            image = image.resize(
                (self.max_width, round(image.height * ratio)),
                Image.Resampling.LANCZOS,
            )
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=84, optimize=True)
        return ScreenFrame(
            jpeg=output.getvalue(),
            image_width=image.width,
            image_height=image.height,
            bounds=bounds,
        )
