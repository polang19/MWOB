"""OS abstraction used by the controller/executor.

Everything the sharing logic needs from the operating system lives behind this
interface, which keeps the state machine testable on any platform (see
``fake.py``) while ``win32.py`` provides the real thing.
"""

from __future__ import annotations

from typing import Protocol, Sequence

from ..layout import Monitor, Point, Rect


class Backend(Protocol):
    # --- geometry ------------------------------------------------------ #
    def monitors(self) -> Sequence[Monitor]: ...

    def virtual_rect(self) -> Rect: ...

    def cursor(self) -> Point: ...

    def set_cursor(self, x: int, y: int) -> None:
        """Move the pointer by *injecting* a real mouse event (SendInput)."""

    def move_cursor(self, x: int, y: int) -> None:
        """Reposition the local pointer WITHOUT generating an input event.

        Used only to park/restore our own cursor while it is hidden.  This is
        called from the input-hook thread, so it must never use SendInput:
        injecting from inside a low-level hook can deadlock the hook thread and
        freeze the whole agent (see controller._local_move)."""

    # --- injection ----------------------------------------------------- #
    def inject_button(self, button: str, down: bool) -> None:
        """button: left | right | middle | x1 | x2"""

    def inject_wheel(self, delta: int, horizontal: bool = False) -> None: ...

    def inject_key(self, vk: int, scan: int, down: bool, extended: bool) -> None: ...

    # --- cosmetics ----------------------------------------------------- #
    def hide_cursor(self, hide: bool) -> None: ...

    # --- clipboard ----------------------------------------------------- #
    def clipboard_text(self) -> str | None: ...

    def set_clipboard_text(self, text: str) -> None: ...

    def clipboard_seq(self) -> int:
        """Changes whenever *any* process writes the clipboard."""
