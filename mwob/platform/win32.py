"""Windows implementation: low level hooks in, SendInput out.

Three things this file has to get exactly right, because they are the parts
that make or break a Mouse-Without-Borders clone:

1. **Suppression.**  ``WH_MOUSE_LL`` / ``WH_KEYBOARD_LL`` callbacks are the only
   user-mode way to stop an input event from reaching the desktop.  Returning
   1 from the callback eats it.  The callback must return *immediately* - if it
   is slow Windows silently unhooks it (LowLevelHooksTimeout).

2. **Injected input detection.**  Everything we inject with ``SendInput`` comes
   back through our own hook flagged ``LLMHF_INJECTED`` / ``LLKHF_INJECTED``.
   Without that check the two machines would ping-pong events forever.

3. **DPI.**  The process must be per-monitor DPI aware, otherwise Windows lies
   about monitor geometry and every coordinate is off on scaled displays.

Elevated windows are out of reach for a non-elevated process (UIPI), and the
secure desktop (UAC/lock screen) is out of reach even for an elevated one -
that is exactly why the real Mouse Without Borders ships a Windows service.
See docs/PRINCIPLES.md for how that service works.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import threading
import time

from ..layout import Monitor, Point, Rect

log = logging.getLogger("mwob.win32")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# ---------------------------------------------------------------- constants
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
HC_ACTION = 0
WM_QUIT = 0x0012

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0201, 0x0202
WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0204, 0x0205
WM_MBUTTONDOWN, WM_MBUTTONUP = 0x0207, 0x0208
WM_MOUSEWHEEL, WM_MOUSEHWHEEL = 0x020A, 0x020E
WM_XBUTTONDOWN, WM_XBUTTONUP = 0x020B, 0x020C
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105

LLMHF_INJECTED = 0x00000001
LLKHF_EXTENDED = 0x00000001
LLKHF_INJECTED = 0x00000010

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP = 0x0080, 0x0100
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79
MONITORINFOF_PRIMARY = 0x1
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
WHEEL_DELTA = 120


# ---------------------------------------------------------------- structures
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wt.HWND), ("message", wt.UINT), ("wParam", wt.WPARAM),
        ("lParam", wt.LPARAM), ("time", wt.DWORD), ("pt", wt.POINT),
    ]


class RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("rcMonitor", RECT), ("rcWork", RECT),
        ("dwFlags", wt.DWORD), ("szDevice", wt.WCHAR * 32),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t)
MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wt.BOOL, wt.HANDLE, wt.HDC, ctypes.POINTER(RECT), wt.LPARAM
)

user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
user32.SetWindowsHookExW.restype = wt.HHOOK
user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
user32.UnhookWindowsHookEx.restype = wt.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wt.HWND, wt.UINT, wt.UINT]
user32.GetMessageW.restype = wt.BOOL
user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.PostThreadMessageW.restype = wt.BOOL
user32.PeekMessageW.argtypes = [ctypes.POINTER(MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.GetCursorPos.restype = wt.BOOL
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wt.BOOL
user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wt.UINT
user32.EnumDisplayMonitors.argtypes = [wt.HDC, ctypes.POINTER(RECT), MONITORENUMPROC, wt.LPARAM]
user32.EnumDisplayMonitors.restype = wt.BOOL
user32.GetMonitorInfoW.argtypes = [wt.HANDLE, ctypes.POINTER(MONITORINFOEXW)]
user32.GetMonitorInfoW.restype = wt.BOOL
user32.OpenClipboard.argtypes = [wt.HWND]
user32.OpenClipboard.restype = wt.BOOL
user32.CloseClipboard.restype = wt.BOOL
user32.GetClipboardData.argtypes = [wt.UINT]
user32.GetClipboardData.restype = wt.HANDLE
user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
user32.SetClipboardData.restype = wt.HANDLE
user32.EmptyClipboard.restype = wt.BOOL
user32.GetClipboardSequenceNumber.restype = wt.DWORD
user32.SetCursor.argtypes = [wt.HANDLE]
user32.SetCursor.restype = wt.HANDLE
user32.ShowCursor.argtypes = [wt.BOOL]
user32.ShowCursor.restype = ctypes.c_int
user32.CreateCursor.argtypes = [wt.HINSTANCE, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
user32.CreateCursor.restype = wt.HANDLE
user32.LoadCursorW.argtypes = [wt.HINSTANCE, wt.LPCWSTR]
user32.LoadCursorW.restype = wt.HANDLE

kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wt.HGLOBAL
kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
kernel32.GlobalUnlock.restype = wt.BOOL
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetModuleHandleW.restype = wt.HMODULE

IDC_ARROW = 32512


def enable_dpi_awareness() -> None:
    """Physical pixels everywhere.  Must run before any window/monitor call."""
    try:
        set_ctx = user32.SetProcessDpiAwarenessContext
        set_ctx.argtypes = [ctypes.c_void_p]
        set_ctx.restype = wt.BOOL
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == -4
        if set_ctx(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


# ---------------------------------------------------------------- clipboard
class _Clipboard:
    def _open(self, tries: int = 5) -> bool:
        for _ in range(tries):
            if user32.OpenClipboard(None):
                return True
            time.sleep(0.005)
        return False

    def seq(self) -> int:
        return int(user32.GetClipboardSequenceNumber())

    def text(self) -> str | None:
        if not self._open():
            return None
        try:
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return None
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return None
            try:
                return ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()

    def set_text(self, text: str) -> None:
        data = (text + "\0").encode("utf-16-le")
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            raise OSError("GlobalAlloc failed")
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            raise OSError("GlobalLock failed")
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        if not self._open():
            raise OSError("cannot open clipboard")
        try:
            user32.EmptyClipboard()
            if not user32.SetClipboardData(CF_UNICODETEXT, handle):
                raise OSError("SetClipboardData failed")
        finally:
            user32.CloseClipboard()


# ---------------------------------------------------------------- cursor hider
class _CursorHider:
    """Keeps the local pointer invisible while somebody else owns it.

    Windows has no "hide the pointer globally" API that survives a window
    repaint, so this re-asserts a 1x1 transparent cursor a few times per
    second.  Best effort - if it flickers, nothing breaks.
    """

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._blank = 0
        self.active = False

    def start(self) -> None:
        if self.active:
            return
        if not self._blank:
            and_mask = (ctypes.c_ubyte * 2)(0xFF, 0x00)
            xor_mask = (ctypes.c_ubyte * 2)(0x00, 0x00)
            self._blank = user32.CreateCursor(
                None, 0, 0, 1, 1, ctypes.cast(and_mask, ctypes.c_void_p),
                ctypes.cast(xor_mask, ctypes.c_void_p)
            )
        self.active = True
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="mwob-cursor-hide", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if self._blank:
                    user32.SetCursor(self._blank)
                else:
                    user32.ShowCursor(False)
            except Exception:
                pass
            self._stop.wait(0.03)

    def stop(self) -> None:
        if not self.active:
            return
        self.active = False
        self._stop.set()
        if self._thread is not None:
            # The hider wakes within ~30ms; keep the bound small because this
            # may run on the input-hook thread (must stay under the OS
            # LowLevelHooksTimeout, otherwise the hook is silently removed).
            self._thread.join(timeout=0.2)
        try:
            arrow = user32.LoadCursorW(None, ctypes.cast(ctypes.c_void_p(IDC_ARROW), wt.LPCWSTR))
            user32.SetCursor(arrow)
            user32.ShowCursor(True)
        except Exception:
            pass


# ---------------------------------------------------------------- backend
class Win32Backend:
    def __init__(self) -> None:
        enable_dpi_awareness()
        self._clipboard = _Clipboard()
        self._hider = _CursorHider()
        self._monitors: list[Monitor] | None = None
        self._monitors_at = 0.0

    # -- geometry ------------------------------------------------------- #
    def _enum_monitors(self) -> list[Monitor]:
        found: list[Monitor] = []

        def _cb(hmon, hdc, lprc, data):
            info = MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcMonitor
                found.append(Monitor(
                    x=r.left, y=r.top, w=r.right - r.left, h=r.bottom - r.top,
                    name=info.szDevice, primary=bool(info.dwFlags & MONITORINFOF_PRIMARY),
                ))
            return True

        user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0)
        return found

    def monitors(self) -> list[Monitor]:
        now = time.monotonic()
        if self._monitors is None or now - self._monitors_at > 5.0:
            self._monitors = self._enum_monitors()
            self._monitors_at = now
        return list(self._monitors)

    def virtual_rect(self) -> Rect:
        ms = self.monitors()
        if not ms:
            return Rect(0, 0, 1920, 1080)
        return Rect(
            min(m.x for m in ms), min(m.y for m in ms),
            max(m.x + m.w for m in ms), max(m.y + m.h for m in ms),
        )

    def cursor(self) -> Point:
        pt = wt.POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            return Point(pt.x, pt.y)
        return Point(0, 0)

    def set_cursor(self, x: int, y: int) -> None:
        vr = self.virtual_rect()
        x, y = vr.clamp(x, y)
        # Absolute *injected* move: unlike SetCursorPos this generates a real
        # mouse input event, so hover states / dragging / raw-input apps all see
        # it.  Normalised to 0..65535 over the whole virtual desktop.
        nx = int(round((x - vr.left) * 65535 / max(1, vr.width - 1)))
        ny = int(round((y - vr.top) * 65535 / max(1, vr.height - 1)))
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi.dx = nx
        inp.mi.dy = ny
        inp.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
        if user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) != 1:
            user32.SetCursorPos(int(x), int(y))

    def move_cursor(self, x: int, y: int) -> None:
        """Reposition the pointer without injecting an event (SetCursorPos).

        Unlike :meth:`set_cursor` this never goes through the low-level hook
        chain, so it is safe to call from the input-hook thread while parking
        or restoring our own (hidden) cursor.
        """
        vr = self.virtual_rect()
        x, y = vr.clamp(x, y)
        user32.SetCursorPos(int(x), int(y))

    # -- injection ------------------------------------------------------ #
    _BUTTON_FLAGS = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        "x1": (MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP),
        "x2": (MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP),
    }

    def inject_button(self, button: str, down: bool) -> None:
        if button not in self._BUTTON_FLAGS:
            return
        down_flag, up_flag = self._BUTTON_FLAGS[button]
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi.dwFlags = down_flag if down else up_flag
        if button in ("x1", "x2"):
            inp.mi.mouseData = 1 if button == "x1" else 2
            inp.mi.mouseData <<= 16
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    def inject_wheel(self, delta: int, horizontal: bool = False) -> None:
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi.mouseData = ctypes.c_ulong(delta & 0xFFFFFFFF).value
        inp.mi.dwFlags = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    def inject_key(self, vk: int, scan: int, down: bool, extended: bool) -> None:
        flags = 0
        if scan:
            flags |= KEYEVENTF_SCANCODE
        if not down:
            flags |= KEYEVENTF_KEYUP
        if extended:
            flags |= KEYEVENTF_EXTENDEDKEY
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.ki.wVk = vk if not scan else 0
        inp.ki.wScan = scan
        inp.ki.dwFlags = flags
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    # -- cosmetics ------------------------------------------------------ #
    def hide_cursor(self, hide: bool) -> None:
        if hide:
            self._hider.start()
        else:
            self._hider.stop()

    # -- clipboard ------------------------------------------------------ #
    def clipboard_text(self) -> str | None:
        try:
            return self._clipboard.text()
        except Exception:
            return None

    def set_clipboard_text(self, text: str) -> None:
        self._clipboard.set_text(text)

    def clipboard_seq(self) -> int:
        return self._clipboard.seq()


# ---------------------------------------------------------------- hooks
class HookSource:
    """Installs both low level hooks on one dedicated message-loop thread."""

    def __init__(self, *, filter_injected: bool = True) -> None:
        # filter_injected must stay True in production: our own SendInput events
        # come back through this hook and re-forwarding them would loop.
        self._filter_injected = filter_injected
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._error: str | None = None
        self._thread_id = 0
        self._hook_mouse = None
        self._hook_key = None
        self._callbacks = None
        self._stop = False
        # Keep ctypes callbacks alive for the lifetime of the hooks.
        self._mouse_proc = HOOKPROC(self._on_mouse)
        self._key_proc = HOOKPROC(self._on_key)

    # -- callbacks: must return fast, never raise ----------------------- #
    def _on_mouse(self, nCode, wParam, lParam):
        if nCode == HC_ACTION and not self._stop:
            try:
                info = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                if not (self._filter_injected and (info.flags & LLMHF_INJECTED)):
                    cb = self._callbacks
                    swallow = False
                    if wParam == WM_MOUSEMOVE:
                        pt = wt.POINT()
                        user32.GetCursorPos(ctypes.byref(pt))
                        # NOTE: info.pt is the physical position *after* the
                        # move and it is NOT clamped to the desktop - that is
                        # how the "walk off the edge" overshoot is observable.
                        # GetCursorPos() is still the pre-event position here,
                        # so this difference is exactly one hardware delta.
                        dx = info.pt.x - pt.x
                        dy = info.pt.y - pt.y
                        if dx or dy:
                            if abs(dx) > 1500 or abs(dy) > 1500:
                                return user32.CallNextHookEx(self._hook_mouse, nCode, wParam, lParam)
                            swallow = bool(cb[0](dx, dy))
                    elif wParam in (WM_LBUTTONDOWN, WM_LBUTTONUP):
                        swallow = bool(cb[1]("left", wParam == WM_LBUTTONDOWN))
                    elif wParam in (WM_RBUTTONDOWN, WM_RBUTTONUP):
                        swallow = bool(cb[1]("right", wParam == WM_RBUTTONDOWN))
                    elif wParam in (WM_MBUTTONDOWN, WM_MBUTTONUP):
                        swallow = bool(cb[1]("middle", wParam == WM_MBUTTONDOWN))
                    elif wParam in (WM_XBUTTONDOWN, WM_XBUTTONUP):
                        which = "x1" if (info.mouseData >> 16) == 1 else "x2"
                        swallow = bool(cb[1](which, wParam == WM_XBUTTONDOWN))
                    elif wParam == WM_MOUSEWHEEL:
                        delta = ctypes.c_short(info.mouseData >> 16).value
                        swallow = bool(cb[2](delta, False))
                    elif wParam == WM_MOUSEHWHEEL:
                        delta = ctypes.c_short(info.mouseData >> 16).value
                        swallow = bool(cb[2](delta, True))
                    if swallow:
                        return 1
            except Exception:
                log.exception("mouse hook callback failed")
        # Pass the real hook handle.  Passing NULL here makes the OS walk the
        # hook chain from the start, which recurses forever when more than one
        # low-level mouse hook exists (two mwob instances, a mouse driver, a
        # screenshot/automation tool, ...) and hangs the hook thread.
        return user32.CallNextHookEx(self._hook_mouse, nCode, wParam, lParam)

    def _on_key(self, nCode, wParam, lParam):
        if nCode == HC_ACTION and not self._stop:
            try:
                info = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if not (self._filter_injected and (info.flags & LLKHF_INJECTED)):
                    cb = self._callbacks
                    if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                        if cb[3](int(info.vkCode), int(info.scanCode), True,
                                 bool(info.flags & LLKHF_EXTENDED)):
                            return 1
                    elif wParam in (WM_KEYUP, WM_SYSKEYUP):
                        if cb[3](int(info.vkCode), int(info.scanCode), False,
                                 bool(info.flags & LLKHF_EXTENDED)):
                            return 1
            except Exception:
                log.exception("keyboard hook callback failed")
        return user32.CallNextHookEx(self._hook_key, nCode, wParam, lParam)

    # -- lifecycle ------------------------------------------------------ #
    def start(self, *, on_move, on_button, on_wheel, on_key) -> None:
        self._callbacks = (on_move, on_button, on_wheel, on_key)
        self._thread = threading.Thread(target=self._run, name="mwob-hooks", daemon=True)
        self._thread.start()
        if not self._ready.wait(5.0):
            raise RuntimeError("input hook thread did not start")
        if self._error:
            raise RuntimeError(self._error)

    def _run(self) -> None:
        try:
            self._thread_id = kernel32.GetCurrentThreadId()
            msg = MSG()
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # create queue
            hmod = kernel32.GetModuleHandleW(None)
            self._hook_mouse = user32.SetWindowsHookExW(
                WH_MOUSE_LL, self._mouse_proc, hmod, 0)
            self._hook_key = user32.SetWindowsHookExW(
                WH_KEYBOARD_LL, self._key_proc, hmod, 0)
            if not self._hook_mouse or not self._hook_key:
                err = ctypes.get_last_error()
                self._error = f"SetWindowsHookEx failed (error {err})"
                self._ready.set()
                return
            self._ready.set()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass
        except Exception as exc:  # pragma: no cover - startup failure path
            self._error = str(exc)
            self._ready.set()
        finally:
            for hook in (self._hook_mouse, self._hook_key):
                if hook:
                    user32.UnhookWindowsHookEx(hook)

    def stop(self) -> None:
        if self._thread is None:
            return
        self._stop = True
        if self._thread_id:
            if not user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0):
                raise ctypes.WinError(ctypes.get_last_error())
        self._thread.join(timeout=3.0)
        if self._thread.is_alive():
            raise RuntimeError("Input hook thread did not stop within 3 seconds")
        self._thread = None
        self._hook_mouse = None
        self._hook_key = None
