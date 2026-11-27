from __future__ import annotations

import math
import tkinter as tk
from functools import lru_cache

from PIL import Image, ImageDraw, ImageTk


class IconFactory:
    def __init__(self, root: tk.Misc) -> None:
        self.root = root
        self._cache: dict[tuple[str, str, int], ImageTk.PhotoImage] = {}

    def get(self, name: str, color: str = "#18212B", size: int = 18) -> ImageTk.PhotoImage:
        key = (name, color, size)
        if key not in self._cache:
            image = _render_icon(name, color, size)
            self._cache[key] = ImageTk.PhotoImage(image, master=self.root)
        return self._cache[key]


def icon_image(name: str, color: str = "#18212B", size: int = 64) -> Image.Image:
    return _render_icon(name, color, size).copy()


@lru_cache(maxsize=256)
def _render_icon(name: str, color: str, size: int) -> Image.Image:
    scale = 4
    canvas_size = size * scale
    image = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    stroke = max(2, round(canvas_size / 12))

    def point(x: float, y: float) -> tuple[float, float]:
        return (canvas_size * x / 24.0, canvas_size * y / 24.0)

    def line(points: list[tuple[float, float]], width: int = stroke) -> None:
        scaled = [point(x, y) for x, y in points]
        draw.line(scaled, fill=color, width=width, joint="curve")

    if name == "play":
        draw.polygon([point(8, 5), point(19, 12), point(8, 19)], fill=color)
    elif name == "stop":
        draw.rounded_rectangle(
            (*point(6, 6), *point(18, 18)),
            radius=stroke,
            fill=color,
        )
    elif name == "pause":
        draw.rounded_rectangle(
            (*point(6, 5), *point(10, 19)),
            radius=stroke,
            fill=color,
        )
        draw.rounded_rectangle(
            (*point(14, 5), *point(18, 19)),
            radius=stroke,
            fill=color,
        )
    elif name == "folder":
        line([(3, 7), (3, 19), (21, 19), (21, 8), (11, 8), (9, 6), (3, 6)])
    elif name == "file":
        line([(6, 3), (14, 3), (19, 8), (19, 21), (6, 21), (6, 3)])
        line([(14, 3), (14, 8), (19, 8)])
    elif name == "refresh":
        draw.arc(
            (*point(4, 4), *point(20, 20)),
            start=35,
            end=320,
            fill=color,
            width=stroke,
        )
        line([(17, 3), (20, 6), (16, 8)])
    elif name == "settings":
        draw.ellipse((*point(5, 5), *point(19, 19)), outline=color, width=stroke)
        draw.ellipse((*point(9, 9), *point(15, 15)), outline=color, width=stroke)
        for angle in range(0, 360, 45):
            rad = math.radians(angle)
            x1 = 12 + math.cos(rad) * 5.5
            y1 = 12 + math.sin(rad) * 5.5
            x2 = 12 + math.cos(rad) * 8.5
            y2 = 12 + math.sin(rad) * 8.5
            line([(x1, y1), (x2, y2)])
    elif name == "tasks":
        line([(5, 5), (19, 5)])
        line([(5, 12), (19, 12)])
        line([(5, 19), (19, 19)])
        for y in (5, 12, 19):
            draw.ellipse((*point(1.5, y - 1.5), *point(4.5, y + 1.5)), fill=color)
    elif name == "eye":
        line([(2, 12), (6, 7), (12, 5), (18, 7), (22, 12), (18, 17), (12, 19), (6, 17), (2, 12)])
        draw.ellipse((*point(9, 9), *point(15, 15)), fill=color)
    elif name == "eye_off":
        line([(2, 12), (6, 7), (12, 5), (18, 7), (22, 12), (18, 17), (12, 19), (6, 17), (2, 12)])
        line([(4, 3), (20, 21)])
    elif name == "monitor":
        draw.rounded_rectangle(
            (*point(3, 4), *point(21, 17)),
            radius=stroke,
            outline=color,
            width=stroke,
        )
        line([(12, 17), (12, 21)])
        line([(8, 21), (16, 21)])
    elif name == "keyboard":
        draw.rounded_rectangle(
            (*point(2, 5), *point(22, 19)),
            radius=stroke,
            outline=color,
            width=stroke,
        )
        for y in (9, 13, 17):
            for x in (6, 10, 14, 18):
                r = 0.6
                draw.ellipse((*point(x - r, y - r), *point(x + r, y + r)), fill=color)
    elif name == "mouse":
        draw.rounded_rectangle(
            (*point(7, 2), *point(17, 22)),
            radius=stroke * 2,
            outline=color,
            width=stroke,
        )
        line([(12, 3), (12, 10)])
    elif name == "clock":
        draw.ellipse((*point(3, 3), *point(21, 21)), outline=color, width=stroke)
        line([(12, 7), (12, 12), (16, 15)])
    elif name == "check":
        line([(4, 12), (9, 17), (20, 6)])
    elif name == "x":
        line([(5, 5), (19, 19)])
        line([(19, 5), (5, 19)])
    elif name == "plus":
        line([(12, 4), (12, 20)])
        line([(4, 12), (20, 12)])
    elif name == "shield":
        line([(12, 3), (20, 6), (19, 13), (15, 19), (12, 21), (9, 19), (5, 13), (4, 6), (12, 3)])
        line([(8, 12), (11, 15), (16, 9)])
    elif name == "external":
        line([(14, 3), (21, 3), (21, 10)])
        line([(21, 3), (11, 13)])
        line([(18, 14), (18, 21), (3, 21), (3, 6), (10, 6)])
    elif name == "chevron_right":
        line([(9, 5), (16, 12), (9, 19)])
    elif name == "chevron_down":
        line([(5, 9), (12, 16), (19, 9)])
    elif name == "save":
        line([(4, 4), (17, 4), (20, 7), (20, 20), (4, 20), (4, 4)])
        line([(7, 4), (7, 10), (16, 10), (16, 4)])
        draw.rectangle((*point(8, 14), *point(16, 20)), outline=color, width=stroke)
    elif name == "spark":
        line([(12, 2), (14, 9), (21, 12), (14, 15), (12, 22), (10, 15), (3, 12), (10, 9), (12, 2)])
    elif name == "circle":
        draw.ellipse((*point(5, 5), *point(19, 19)), outline=color, width=stroke)
    else:
        draw.ellipse((*point(5, 5), *point(19, 19)), outline=color, width=stroke)

    return image.resize((size, size), Image.Resampling.LANCZOS)
