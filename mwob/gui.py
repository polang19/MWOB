"""Tkinter control panel for the packaged app.

The GUI only collects settings and shows status; all of the sharing logic runs
in a background thread with its own asyncio loop (``Agent.serve``).  Status
lines arrive from the hook thread / loop thread and are marshalled onto the Tk
thread through a queue - never touch widgets from another thread.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import logging.handlers
import os
import platform
import queue
import socket
import sys
import math
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox, ttk

from . import __version__
from .agent import Agent
from .config import DEFAULT_PORT, Config
from .relay import Relay
from .crypto import key_fingerprint, psk_from_security_key
from .platform.win32 import HookSource, Win32Backend, enable_dpi_awareness

APP_TITLE = f"无界鼠标 mwob {__version__}"

POLICIES = {
    "抢回（推荐）": "reclaim",
    "锁住本机": "block",
    "互不干扰": "ignore",
}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def state_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    d = Path(base) / "mwob"
    d.mkdir(parents=True, exist_ok=True)
    return d


def setup_logging() -> None:
    handler = logging.handlers.RotatingFileHandler(
        state_dir() / "mwob.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)


def _is_usable(ip: str) -> bool:
    if ip.startswith(("127.", "169.254.", "198.18.", "198.19.")):
        return False
    return True


def _ip_rank(ip: str) -> tuple[int, str]:
    if ip.startswith("192.168."):
        return (0, ip)
    if ip.startswith("10."):
        return (1, ip)
    return (2, ip)


def local_ipv4() -> list[str]:
    found: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if _is_usable(ip):
                found.add(ip)
    except OSError:
        pass
    if not found:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            if _is_usable(ip):
                found.add(ip)
        except OSError:
            pass
    return sorted(found, key=_ip_rank)


def new_key() -> str:
    import secrets

    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4))


# --------------------------------------------------------------------------- #
# self test (works in a windowed exe: writes a file and shows a message box)
# --------------------------------------------------------------------------- #
def run_selftest_dialog() -> int:
    enable_dpi_awareness()
    lines = [f"mwob {__version__}", f"python {platform.python_version()}", ""]
    ok = True
    try:
        backend = Win32Backend()
        vr = backend.virtual_rect()
        lines.append(f"桌面: {vr.width}x{vr.height} @ ({vr.left},{vr.top})")
        for m in backend.monitors():
            lines.append(f"  显示器 {m.name} {m.w}x{m.h} @ ({m.x},{m.y})")
        cur = backend.cursor()
        backend.set_cursor(cur.x, cur.y)
        after = backend.cursor()
        drift = max(abs(after.x - cur.x), abs(after.y - cur.y))
        lines.append(f"光标: ({cur.x},{cur.y})  注入漂移: {drift}px")

        source = HookSource()
        source.start(on_move=lambda *a: False, on_button=lambda *a: False,
                     on_wheel=lambda *a: False, on_key=lambda *a: False)
        source.stop()
        lines.append("输入钩子: 安装/卸载正常")
        lines.append("")
        lines.append("结论: 这台机器可以运行 mwob" if drift <= 2 else "结论: 注入坐标异常")
    except Exception as exc:  # noqa: BLE001 - surface anything to the user
        ok = False
        lines.append(f"失败: {exc}")
        lines.append("")
        lines.append("如果失败，请尝试右键 -> 以管理员身份运行")

    text = "\n".join(lines)
    try:
        (state_dir() / "selftest.txt").write_text(text, encoding="utf-8")
    except OSError:
        pass
    ctypes.windll.user32.MessageBoxW(None, text, "mwob 自检", 0x40 if ok else 0x10)
    return 0 if ok else 1


# --------------------------------------------------------------------------- #
# main window
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, root: tk.Tk, scale: float = 1.0, autostart: bool = False) -> None:
        self.root = root
        self.scale = scale
        self.agent = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self.queue: "queue.Queue[tuple[str, str | threading.Thread]]" = queue.Queue()
        self.running = False
        self.closing = False
        self._stop_deadline = 0.0
        self._close_started = 0.0

        self._load_settings()
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(120, self._drain)
        self._log(f"本机 IP: {', '.join(self.ips) or '未检测到'}")
        self._log("填好密钥后点「启动」。两台机器的密钥必须完全一致。")
        if autostart:
            self.root.after(400, self._start)

    # -- layout --------------------------------------------------------- #
    def _build(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass

        outer = ttk.Frame(self.root, padding=(14, 12))
        outer.pack(fill="both", expand=True)

        def add_row(top: int = 3) -> ttk.Frame:
            frame = ttk.Frame(outer)
            frame.pack(fill="x", pady=top)
            return frame

        def add_label(parent: ttk.Frame, text: str) -> None:
            ttk.Label(parent, text=text, width=7, anchor="w").pack(side="left")

        # 名称 + 端口
        row = add_row(0)
        add_label(row, "本机名称")
        self.name_var = tk.StringVar(value=self.settings.get("name") or self.hostname)
        ttk.Entry(row, textvariable=self.name_var, width=24).pack(side="left")
        ttk.Label(row, text="端口").pack(side="left", padx=(18, 4))
        self.port_var = tk.StringVar(value=str(self.settings.get("port", DEFAULT_PORT)))
        ttk.Entry(row, textvariable=self.port_var, width=8).pack(side="left")
        self.port_var.trace_add("write", lambda *_: self._refresh_addr())

        # 密钥
        row = add_row()
        add_label(row, "安全密钥")
        self.key_var = tk.StringVar(value=self.settings.get("key") or new_key())
        ttk.Entry(row, textvariable=self.key_var).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="生成", width=6, command=self._gen_key).pack(
            side="left", padx=(6, 0))
        ttk.Button(row, text="复制", width=6, command=self._copy_key).pack(
            side="left", padx=(4, 0))

        # 对端
        row = add_row()
        add_label(row, "对端地址")
        self.peer_var = tk.StringVar(value=self.settings.get("peer", ""))
        ttk.Entry(row, textvariable=self.peer_var).pack(side="left", fill="x", expand=True)

        row = add_row()
        add_label(row, "中继地址")
        self.relay_var = tk.StringVar(value=self.settings.get("relay", ""))
        ttk.Entry(row, textvariable=self.relay_var, width=23).pack(side="left")
        ttk.Label(row, text=" 房间码（不保存）").pack(side="left")
        self.rpc_var = tk.BooleanVar(value=bool(self.settings.get("rpc", False)))
        ttk.Checkbutton(row, text="R4 RPC", variable=self.rpc_var).pack(side="right")
        self.room_var = tk.StringVar()
        ttk.Entry(row, show="*", textvariable=self.room_var).pack(
            side="left", fill="x", expand=True)

        row = add_row()
        self.discover_var = tk.BooleanVar(value=bool(self.settings.get("discover", True)))
        ttk.Checkbutton(row, text="局域网自动发现", variable=self.discover_var).pack(side="left")
        ttk.Label(row, text="被控时本机输入").pack(side="left", padx=(18, 4))
        self.policy_var = tk.StringVar(value=self.settings.get("policy", "抢回（推荐）"))
        ttk.Combobox(row, textvariable=self.policy_var, width=12, state="readonly",
                     values=list(POLICIES)).pack(side="left")
        self.clip_var = tk.BooleanVar(value=bool(self.settings.get("clipboard", True)))
        ttk.Checkbutton(row, text="共享剪贴板", variable=self.clip_var).pack(
            side="left", padx=(18, 0))

        row = add_row()
        ttk.Label(row, text="远端鼠标倍率").pack(side="left")
        self.speed_var = tk.StringVar(value=str(self.settings.get("speed", 1.0)))
        ttk.Spinbox(row, textvariable=self.speed_var, from_=0.1, to=5.0,
                    increment=0.1, width=6).pack(side="left", padx=(6, 14))
        self.speed_mode_var = tk.BooleanVar(
            value=self.settings.get("speed_mode", "pixels") == "screen")
        ttk.Checkbutton(row, text="按两台屏幕分辨率补偿速度",
                        variable=self.speed_mode_var).pack(side="left")
        ttk.Label(row, text="停止后修改，启动生效").pack(side="left", padx=8)

        # 本机地址
        row = add_row()
        self.ips = local_ipv4()
        self.addr_var = tk.StringVar()
        ttk.Label(row, textvariable=self.addr_var, foreground="#14507a").pack(side="left")
        ttk.Button(row, text="复制", width=6, command=self._copy_addr).pack(
            side="left", padx=(8, 0))
        self._refresh_addr()

        # 按钮 + 状态
        row = ttk.Frame(outer)
        row.pack(fill="x", pady=(12, 4))
        self.start_btn = ttk.Button(row, text="启动", command=self._start)
        self.start_btn.pack(side="left", ipadx=16)
        self.stop_btn = ttk.Button(row, text="停止", command=self._stop, state="disabled")
        self.stop_btn.pack(side="left", padx=(8, 0), ipadx=16)
        self.rtt_btn = ttk.Button(row, text="测延迟", command=self._measure_rtt)
        self.rtt_btn.pack(side="left", padx=(8, 0))
        self.status_var = tk.StringVar(value="未启动")
        ttk.Label(row, textvariable=self.status_var,
                  font=("Microsoft YaHei UI", 10, "bold")).pack(side="left", padx=(16, 0))
        self.rtt_var = tk.StringVar(value="延迟 --")
        ttk.Label(row, textvariable=self.rtt_var, foreground="#14507a").pack(
            side="left", padx=(12, 0))

        # 提示
        ttk.Label(
            outer,
            text="两台电脑填同一个密钥；其中一台填另一台的地址。"
                 "鼠标推到边缘切换，Ctrl+Alt+F12 夺回。",
            foreground="#555555",
            wraplength=int(620 * self.scale),
            justify="left",
        ).pack(fill="x", pady=(2, 8))

        # 日志
        ttk.Label(outer, text="日志").pack(anchor="w")
        log_wrap = ttk.Frame(outer)
        log_wrap.pack(fill="both", expand=True, pady=(2, 0))
        self.log_text = tk.Text(log_wrap, height=11, wrap="word", state="disabled",
                                font=("Consolas", 9), relief="solid", borderwidth=1)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(log_wrap, command=self.log_text.yview)
        scroll.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=scroll.set)

    def _refresh_addr(self) -> None:
        port = self.port_var.get().strip() or str(DEFAULT_PORT)
        if self.ips:
            self.addr_var.set(f"本机地址：{self.ips[0]}:{port}"
                              + (f"（另有 {len(self.ips) - 1} 个网卡）" if len(self.ips) > 1 else ""))
        else:
            self.addr_var.set("本机地址：未检测到（可先 ping 一下）")

    # -- settings ------------------------------------------------------- #
    def _load_settings(self) -> None:
        self.hostname = socket.gethostname().lower().replace(" ", "-") or "pc"
        self.settings: dict = {}
        path = state_dir() / "gui.json"
        if path.exists():
            try:
                self.settings = json.loads(path.read_text(encoding="utf-8-sig"))
            except Exception:
                self.settings = {}

    def _save_settings(self) -> None:
        data = {
            "name": self.name_var.get().strip(),
            "port": self.port_var.get().strip(),
            "key": self.key_var.get().strip(),
            "rpc": self.rpc_var.get(),
            "relay": self.relay_var.get().strip(),
            "peer": self.peer_var.get().strip(),
            "discover": self.discover_var.get(),
            "policy": self.policy_var.get(),
            "clipboard": self.clip_var.get(),
            "speed": self.speed_var.get(),
            "speed_mode": "screen" if self.speed_mode_var.get() else "pixels",
        }
        try:
            (state_dir() / "gui.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    # -- actions -------------------------------------------------------- #
    def _gen_key(self) -> None:
        self.key_var.set(new_key())

    def _copy_key(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(self.key_var.get().strip())
        self._log("密钥已复制到剪贴板")

    def _copy_addr(self) -> None:
        addr = self.ips[0] if self.ips else "127.0.0.1"
        self.root.clipboard_clear()
        self.root.clipboard_append(f"{addr}:{self.port_var.get().strip()}")
        self._log("本机地址已复制")

    def _parse_peers(self) -> list[tuple[str, int]]:
        raw = self.peer_var.get().strip()
        if not raw:
            return []
        out = []
        for part in raw.replace("，", ",").split(","):
            part = part.strip()
            if not part:
                continue
            host, _, port = part.partition(":")
            out.append((host.strip(), int(port) if port.strip() else int(self.port_var.get())))
        return out

    def _start(self) -> None:
        if self.running:
            return
        name = self.name_var.get().strip() or self.hostname
        key = self.key_var.get().strip()
        if not key:
            key = new_key()
            self.key_var.set(key)
        try:
            port = int(self.port_var.get().strip())
            if not (1 <= port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_TITLE, "端口必须是 1-65535 的数字")
            return
        try:
            address = self.relay_var.get().strip()
            relay = Relay.parse(address, self.room_var.get().strip(), self.rpc_var.get()) if address else None
            if relay and self.peer_var.get().strip():
                raise ValueError("使用中继时请清空对端地址")
            if not relay and self.room_var.get().strip():
                raise ValueError("请填写中继地址")
            peers = self._parse_peers()
        except ValueError as exc:
            messagebox.showerror(APP_TITLE, str(exc))
            return

        try:
            speed = float(self.speed_var.get())
            if not math.isfinite(speed) or not 0.1 <= speed <= 5.0:
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_TITLE, "鼠标倍率必须在 0.1 到 5.0 之间")
            return

        cfg = Config(
            machine_id=name,
            name=name,
            port=port,
            key=key,
            peers=peers,
            relay=relay,
            local_policy=POLICIES.get(self.policy_var.get(), "reclaim"),
            clipboard=self.clip_var.get(),
            speed=speed,
            speed_mode="screen" if self.speed_mode_var.get() else "pixels",
            discover=self.discover_var.get() and not relay,
        )
        self._save_settings()
        self.running = True
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.status_var.set("正在启动…")
        self._log("─" * 46)
        self._log(f"启动：名称 {name}  端口 {port}  密钥指纹 "
                  f"{key_fingerprint(psk_from_security_key(key))}")
        if relay:
            self._log("中继模式，已停用本地监听和局域网发现")
        elif peers:
            self._log("拨号对端：" + ", ".join(f"{h}:{p}" for h, p in peers))
        else:
            self._log("未配置对端，只监听；等对方的「对端地址」填本机地址。")

        self.thread = threading.Thread(target=self._agent_thread, args=(cfg,),
                                       name="mwob-gui", daemon=True)
        self.thread.start()

    def _agent_thread(self, cfg: Config) -> None:
        loop = asyncio.new_event_loop()
        self.loop = loop
        asyncio.set_event_loop(loop)
        try:
            backend = Win32Backend()
            agent = Agent(cfg, backend, HookSource(), on_status=self._post)
            self.agent = agent
            loop.run_until_complete(agent.serve())
        except OSError as exc:  # noqa: BLE001
            logging.getLogger("mwob.gui").exception("agent failed to start")
            if getattr(exc, "winerror", None) == 10048:
                self._post("启动失败：端口已被占用，换一个端口或先关掉另一个 mwob。")
            else:
                self._post(f"启动失败：{exc}")
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("mwob.gui").exception("agent crashed")
            self._post(f"启动失败：{exc}")
        finally:
            self.agent = None
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.wait_for(
                        asyncio.gather(*pending, return_exceptions=True), timeout=5.0))
                loop.run_until_complete(asyncio.wait_for(
                    loop.shutdown_asyncgens(), timeout=5.0))
                loop.run_until_complete(asyncio.wait_for(
                    loop.shutdown_default_executor(), timeout=5.0))
            except Exception:
                pass
            finally:
                try:
                    loop.close()
                except Exception:
                    pass
                self.loop = None
                self.queue.put(("stopped", threading.current_thread()))

    def _measure_rtt(self) -> None:
        agent, loop = self.agent, self.loop
        if not self.running or agent is None or loop is None:
            messagebox.showinfo(APP_TITLE, "先点「启动」，等对端连接后再测")
            return
        try:
            peers = sorted(agent._links)
        except RuntimeError:
            # the loop thread mutated the dict mid-iteration; just retry later
            peers = []
        if not peers:
            messagebox.showinfo(APP_TITLE, "还没有连上对端")
            return
        mid = peers[0]
        self._log(f"测量到 {mid} 的延迟（40 次）…")

        fut = asyncio.run_coroutine_threadsafe(agent.measure_rtt(mid, 40), loop)

        def done(f) -> None:
            try:
                stats = f.result()
            except Exception as exc:  # noqa: BLE001
                self._post(f"测延迟失败：{exc}")
                return
            if not stats or stats.get("avg") is None:
                self._post("测延迟失败：对端没有回应")
                return
            text = (f"min {stats['min']:.1f} / avg {stats['avg']:.1f} / "
                    f"p95 {stats['p95']:.1f} / max {stats['max']:.1f} ms")
            if stats.get("lost"):
                text += f"，丢 {stats['lost']}"
            self._post(f"延迟测量：{text}")
            self.queue.put(("rtt", f"延迟 {stats['avg']:.0f} ms"))

        fut.add_done_callback(done)

    def _stop(self) -> None:
        if not self.running:
            return
        self.status_var.set("正在停止…")
        self.stop_btn.configure(state="disabled")
        self._stop_deadline = time.monotonic() + 10.0
        self._request_stop(self.thread)

    def _request_stop(self, worker) -> None:
        if worker is not self.thread or not self.running:
            return
        agent, loop = self.agent, self.loop
        if agent is not None and loop is not None:
            try:
                loop.call_soon_threadsafe(agent.request_stop)
            except RuntimeError:
                pass
            else:
                self.root.after(10_000, self._stop_watchdog, worker)
                return
        # The worker thread may not have published its loop/agent yet (user
        # clicked 停止 right after 启动), or it is already tearing down.  Retry
        # briefly instead of silently doing nothing and freezing the UI.
        if (self.thread is not None and self.thread.is_alive()
                and time.monotonic() < self._stop_deadline):
            self.root.after(100, self._request_stop, worker)
            return
        if worker is not None and worker.is_alive():
            self.root.after(500, self._request_stop, worker)
            return
        self._finalize_stopped()

    def _stop_watchdog(self, worker) -> None:
        if worker is not self.thread or not self.running:
            return
        if self.thread is not None and self.thread.is_alive():
            logging.getLogger("mwob.gui").error("stop did not complete in 10s")
            self._log("停止超时：后台线程仍在清理。若长时间无响应，请关闭程序后重新启动。")
            self.root.after(2000, self._stop_watchdog, worker)
            return
        self._finalize_stopped()

    def _finalize_stopped(self) -> None:
        self.running = False
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.status_var.set("已停止")
        self.rtt_var.set("延迟 --")

    def _on_close(self) -> None:
        if self.closing:
            return
        if self.running and not messagebox.askokcancel(APP_TITLE, "正在运行，确定退出？"):
            return
        self.closing = True
        self._close_started = time.monotonic()
        self._save_settings()
        if self.running:
            self._stop()
            self._wait_for_exit()
        else:
            self.root.destroy()

    def _wait_for_exit(self) -> None:
        if self.thread is not None and self.thread.is_alive():
            if time.monotonic() - self._close_started < 10.0:
                self.status_var.set("正在等待后台清理完成…")
                self.root.after(100, self._wait_for_exit)
                return
            logging.getLogger("mwob.gui").warning(
                "agent thread did not exit within 10s; closing window anyway")
        self.root.destroy()

    # -- log plumbing --------------------------------------------------- #
    def _post(self, text: str) -> None:
        self.queue.put(("log", text))

    def _log(self, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _drain(self) -> None:
        try:
            while True:
                kind, text = self.queue.get_nowait()
                if kind == "log":
                    self._log(text)
                    if text.startswith(">>>"):
                        self.status_var.set("正在控制对端")
                    elif text.startswith("<<<"):
                        self.status_var.set("本地控制")
                    elif text.startswith("remote control from"):
                        self.status_var.set("正在被对端控制")
                    elif text.startswith("peer up"):
                        self.status_var.set("已连接")
                    elif text.startswith("peer down"):
                        self.rtt_var.set("延迟 --")
                        if self.agent is None or not self.agent._links:
                            self.status_var.set("连接已断开")
                    elif text.startswith("RTT "):
                        self.rtt_var.set("延迟 " + text.split(":", 1)[-1].strip())
                elif kind == "rtt":
                    self.rtt_var.set(text)
                elif kind == "stopped":
                    if text is not self.thread:
                        continue
                    if self.thread is not None and self.thread.is_alive():
                        self.queue.put((kind, text))
                        break
                    self._finalize_stopped()
                    self._log("后台已停止，请检查日志中是否有清理错误。")
        except queue.Empty:
            pass
        if not self.closing:
            self.root.after(120, self._drain)


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return run_selftest_dialog()
    if "--version" in argv:
        ctypes.windll.user32.MessageBoxW(None, f"mwob {__version__}", APP_TITLE, 0x40)
        return 0

    enable_dpi_awareness()
    setup_logging()

    root = tk.Tk()
    root.withdraw()
    root.update_idletasks()
    try:
        dpi = root.winfo_fpixels("1i")
        root.tk.call("tk", "scaling", dpi / 72.0)
    except tk.TclError:
        dpi = 96.0
    scale = max(1.0, dpi / 96.0)

    root.title(APP_TITLE)
    root.geometry(f"{int(720 * scale)}x{int(650 * scale)}")
    root.minsize(int(640 * scale), int(480 * scale))
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
        try:
            tkfont.nametofont(name).configure(family="Microsoft YaHei UI", size=10)
        except tk.TclError:
            pass
    try:
        base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
        icon = base / "assets" / "mwob.ico"
        root.iconbitmap(default=str(icon if icon.exists() else sys.executable))
    except Exception:
        pass
    App(root, scale, autostart="--autostart" in argv)
    root.deiconify()
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
