"""In-memory backend used by the tests.

It behaves like a single-monitor desktop of a configurable size, records every
injection so assertions can look at them, and lets a test place the cursor
anywhere it likes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from ..layout import Monitor, Point, Rect


@dataclass
class FakeBackend:
    width: int = 1920
    height: int = 1080
    left: int = 0
    top: int = 0
    name: str = "screen"
    cursor_pos: Point = field(default_factory=lambda: Point(0, 0))
    hidden: bool = False
    buttons: list[tuple[str, bool]] = field(default_factory=list)
    wheels: list[tuple[int, bool]] = field(default_factory=list)
    keys: list[tuple[int, int, bool, bool]] = field(default_factory=list)
    clipboard: str = ""
    clipboard_counter: int = 0
    cursor_moves: list[Point] = field(default_factory=list)

    # --- geometry ------------------------------------------------------ #
    def monitors(self) -> Sequence[Monitor]:
        return [Monitor(self.left, self.top, self.width, self.height, self.name, True)]

    def virtual_rect(self) -> Rect:
        return Rect(self.left, self.top, self.left + self.width, self.top + self.height)

    def cursor(self) -> Point:
        return self.cursor_pos

    def set_cursor(self, x: int, y: int) -> None:
        x, y = self.virtual_rect().clamp(x, y)
        self.cursor_pos = Point(x, y)
        self.cursor_moves.append(self.cursor_pos)

    def move_cursor(self, x: int, y: int) -> None:
        # Same observable effect as set_cursor for tests; the real backend
        # differs only in that it does not emit an input event.
        self.set_cursor(x, y)

    # --- injection ----------------------------------------------------- #
    def inject_button(self, button: str, down: bool) -> None:
        self.buttons.append((button, down))

    def inject_wheel(self, delta: int, horizontal: bool = False) -> None:
        self.wheels.append((delta, horizontal))

    def inject_key(self, vk: int, scan: int, down: bool, extended: bool) -> None:
        self.keys.append((vk, scan, down, extended))

    # --- cosmetics ----------------------------------------------------- #
    def hide_cursor(self, hide: bool) -> None:
        self.hidden = hide

    # --- clipboard ----------------------------------------------------- #
    def clipboard_text(self) -> str | None:
        return self.clipboard

    def set_clipboard_text(self, text: str) -> None:
        self.clipboard = text
        self.clipboard_counter += 1

    def clipboard_seq(self) -> int:
        return self.clipboard_counter
