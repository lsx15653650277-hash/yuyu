r"""鱼的开关面板：启动 / 暂停 / 实时终端 / 提问。

为什么要有它：
  她常驻跑着会占 CPU 和额度。想吃灰的时候点一下「暂停」，进程直接停掉，
  消息不会丢（都在微信自己的库里），下次「启动」会从停机的地方接着处理。

为什么要有终端：
  她跑在后台，你看不见她在干什么。「终端」弹一个窗口，日志一行行滚出来，
  能看到收到什么、回了什么、哪句发失败了——不用再去翻文件。

为什么要有提问窗（原来这个位置是「DSH」）：
  DSH 那个窗只能看它自己的运行日志，看不出她到底吃了什么。提问窗直接摊开
  每轮发给 DeepSeek 的原文和它返回的东西——她答得怪，看一眼就知道是提示词
  的问题还是模型自己的问题。

设计上的三个原则：
  1. 暂停 = 真的停进程，不是挂个标志位继续转圈——这样才真的省电；
  2. 关窗时问一句，避免你以为关了其实还在后台跑；
  3. 终端/提问只读不写：不往进程里塞东西，避免误触把命令当真。
"""

from __future__ import annotations

from .home import home, project

import ctypes
import ctypes.wintypes

# 高分屏：必须在建窗口之前声明，否则 Windows 已经把整个窗口当位图拉过了。
from . import dpi as _dpi

_DPI_MODE = _dpi.enable()
import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.ttk as ttk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

from . import douyin_switch
from .memory_tree import MemoryTreeWindow
from .memory_view import MemoryWindow  # 旧表格窗，留作对照

ROOT = Path(project())
PY = Path(home("WeChatBridge", ".venv", "Scripts", "python.exe"))
LOG_DIR = ROOT / "logs"
DB = ROOT / "data" / "bridge.sqlite"
# 电源开关：删掉它就是最强的「叫醒」，面板只读它
POWER_FILE = ROOT / "data" / "power.json"
# 菜单密钥存这里（跟微信 owner 同一个文件，只存哈希）
ADMIN_FILE = ROOT / "data" / "admin.json"
# 抖音的配置与账本（面板的「额度」窗直接读写这两个文件）
DOUYIN_CONFIG = ROOT / "data" / "douyin" / "config.json"
DOUYIN_DB = ROOT / "data" / "douyin" / "douyin.sqlite"

DOUYIN_LIMITS = (
    ("images.daily_limit", "图片 每天"),
    ("images.per_call_limit", "图片 单次"),
)
# 2026-11-28 主人定：抖音不再单独限额，统一走总额度（quota）。
# 这里留很大的数，等于「不限」；将来真要限，改这两个数就行。
DOUYIN_DEFAULTS = {
    "images.daily_limit": 100000,
    "images.per_call_limit": 100,
}


def load_douyin_config() -> dict:
    import json

    try:
        data = json.loads(DOUYIN_CONFIG.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 文件坏了就当没有，走默认
        return {}


def get_limit(cfg: dict, dotted: str) -> int:
    node = cfg
    parts = dotted.split(".")
    try:
        for part in parts:
            node = node[part]
        return int(node)
    except Exception:  # noqa: BLE001
        return int(DOUYIN_DEFAULTS[dotted])


def save_douyin_limits(values: dict[str, int]) -> None:
    import json

    cfg = load_douyin_config()
    for dotted, value in values.items():
        parts = dotted.split(".")
        node = cfg
        for part in parts[:-1]:
            if not isinstance(node.get(part), dict):
                node[part] = {}
            node = node[part]
        node[parts[-1]] = int(value)
    DOUYIN_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = DOUYIN_CONFIG.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", "utf-8")
    tmp.replace(DOUYIN_CONFIG)


def douyin_usage() -> dict[str, int]:
    """今天的用量（只读账本，失败就当 0）。"""
    from datetime import datetime as _dt

    day = _dt.now().strftime("%Y-%m-%d")
    out = {"images": 0, "read_calls": 0, "scan_calls": 0}
    try:
        with sqlite3.connect(f"file:{DOUYIN_DB}?mode=ro", uri=True, timeout=2) as conn:
            for kind, n in conn.execute(
                "SELECT kind, n FROM usage_counter WHERE day=?", (day,)
            ):
                out[str(kind)] = int(n)
    except Exception:  # noqa: BLE001
        pass
    return out


REFRESH_MS = 2000
PID_FILE = ROOT / "data" / "bridge.pid"
PANEL_FILE = ROOT / "data" / "panel.json"
# 桥接每轮写一行：真正发给 DeepSeek 的提问 + 它返回的东西
TURNS_FILE = ROOT / "data" / "live" / "turns.jsonl"

# 终端里最多留这么多行，再多就把最老的砍掉——不然跑一整天会吃满内存
MAX_LINES = 4000
TAIL_MS = 300

FONT_UI = ("Microsoft YaHei UI", 9)
FONT_MONO = ("Consolas", 10)

# 窗口/任务栏上的那张脸：优先用仓库自带的 assets/yuyu.ico。
# 找不到就退到 data/icon 下主人自己放的图标——外接盘偶尔不在，不能因为图标丢了就打不开面板。
# 2026-12-06 开源：原来第一个候选写死成维护者 E 盘的一张图。
ICON_CANDIDATES = (
    Path(home("assets", "yuyu.ico")),
    ROOT / "data" / "icon" / "fish.ico",
)


def set_window_icon(window) -> bool:
    """给一个 Tk 窗口贴上图标。贴不上不算错，返回贴没贴上。

    两个坑，都在这里堵住了：
      1. 只写 iconbitmap(default=...) 时，Tk 把它当成「以后新开的窗用这个」，
         当前这个窗不一定换——所以不带 default 的那次也要写。
      2. 任务栏是看窗口的 WM_SETICON（大图标）画按钮的，窗口画出来之后再贴一次最稳，
         所以绑了 <Map>，每次窗口露面都补一遍。
    """
    for path in ICON_CANDIDATES:
        try:
            if not path.is_file():
                continue
            target = str(path)
            window.iconbitmap(target)
            window.iconbitmap(default=target)
            try:
                window.bind("<Map>", lambda _event, w=window, p=target: _reapply_icon(w, p), add="+")
            except Exception:  # noqa: BLE001
                pass
            return True
        except Exception:  # noqa: BLE001 - 图标失败不能影响开面板
            continue
    return False


def _reapply_icon(window, path: str) -> None:
    """窗口露面时补一次（任务栏按钮是这时候画的）。"""
    try:
        window.iconbitmap(path)
    except Exception:  # noqa: BLE001
        pass


def set_app_id(name: str = "Feiyu.Panel") -> None:
    """告诉 Windows「这是一个独立程序」，任务栏才会拿窗口自己的图标，
    而不是把它当成 pythonw.exe 的又一个实例（那就会一直是羽毛）。

    必须在建窗口之前调用；调不上（老系统/受限环境）就算了。
    """
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(name)
    except Exception:  # noqa: BLE001
        pass


class TurnTerminal:
    """提问窗：一行一轮，先看「发给 DeepSeek 的」，再看「它返回的」。

    为什么要它：DSH 那个窗只是它自己的运行日志，看不出她到底被喂了什么。
    提问是她真正吃进去的东西，答是她真正的输出——这两块才值得盯。
    只读：这里不给她喂任何东西，避免误触变成一条指令。
    """

    def __init__(self, master: tk.Misc, path: Path, on_close=None) -> None:
        self.path = path
        self.offset = 0
        self.follow = True
        self._buffer = ""
        self._on_close = on_close
        self.win = tk.Toplevel(master)
        set_window_icon(self.win)
        self.win.title("鱼 · 提问")
        # 这两个数是 96 DPI 下的设计尺寸，实际按屏幕缩放放大（200% 屏上要乘 2）
        self.win.geometry(f"{_dpi.px(master, 1080)}x{_dpi.px(master, 680)}")
        self.win.minsize(_dpi.px(master, 600), _dpi.px(master, 360))
        self.win.configure(bg="#101216")

        bar = tk.Frame(self.win, bg="#181b22")
        bar.pack(side="top", fill="x")

        self.btn_follow = tk.Button(
            bar, text="跟随中", width=8, font=FONT_UI, relief="sunken", command=self.toggle_follow
        )
        self.btn_follow.pack(side="left", padx=(8, 4), pady=6)
        tk.Button(bar, text="只看最新", width=9, font=FONT_UI, command=self.keep_last).pack(
            side="left", padx=4
        )
        tk.Button(bar, text="清屏", width=6, font=FONT_UI, command=self.clear).pack(side="left", padx=4)

        self.hint = tk.Label(
            bar,
            text="每轮自动出现",
            font=("Microsoft YaHei UI", 8),
            bg="#181b22",
            fg="#7f8899",
        )
        self.hint.pack(side="left", padx=8)

        body = tk.Frame(self.win, bg="#101216")
        body.pack(side="top", fill="both", expand=True)
        self.text = tk.Text(
            body,
            bg="#101216",
            fg="#c9d1dc",
            insertbackground="#c9d1dc",
            font=FONT_MONO,
            wrap="word",
            relief="flat",
            padx=12,
            pady=10,
            state="disabled",
        )
        scroll = tk.Scrollbar(body, command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)

        self.text.tag_config("head", foreground="#5f6b7d")
        self.text.tag_config("ask", foreground="#f0b64a")   # 发出去的那块
        self.text.tag_config("say", foreground="#8fd3a8")   # 它返回的那块
        self.text.tag_config("body", foreground="#c9d1dc")
        self.text.tag_config("rule", foreground="#2b3140")

        self.win.after(TAIL_MS, self._tick)
        # 人点 × 时告诉面板一声：勾要跟着弹回去
        self.win.bind("<Destroy>", self._on_destroy)

    def _on_destroy(self, event) -> None:
        if getattr(event, "widget", None) is not self.win:
            return  # 子控件销毁也会触发，只认自己
        callback, self._on_close = self._on_close, None
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    # ---------- 读文件 ----------

    def _tick(self) -> None:
        try:
            if not self.win.winfo_exists():
                return
        except Exception:
            return
        try:
            self._read_new()
        except Exception:
            pass
        try:
            self.win.after(TAIL_MS, self._tick)
        except Exception:
            pass

    def _read_new(self) -> None:
        if not self.path.exists():
            return
        size = self.path.stat().st_size
        if size < self.offset:  # 文件被删/被清空：从头来
            self.offset = 0
            self._buffer = ""
            self.clear()
        if size == self.offset:
            return
        with self.path.open("rb") as handle:
            handle.seek(self.offset)
            chunk = handle.read()
            self.offset = handle.tell()
        text = self._buffer + chunk.decode("utf-8", errors="replace")
        lines = text.split("\n")
        self._buffer = lines.pop()  # 最后半行留着，等它写完
        for line in lines:
            if line.strip():
                self._render(line)

    def _render(self, line: str) -> None:
        import json

        try:
            row = json.loads(line)
        except Exception:
            self._insert("（这行没解析出来）\n", "head")
            return
        at = str(row.get("at") or "")
        stamp = at.split(" ")[-1] if " " in at else at
        head = (
            f"──── {stamp} · {row.get('seconds', '?')}s · "
            f"问 {row.get('prompt_chars', 0)} 字 · 答 {row.get('reply_chars', 0)} 字 ────\n"
        )
        self.text.configure(state="normal")
        try:
            end = self.text.index("end-1c")
            self.text.insert("end", head, "head")
            self.text.insert("end", "▍发给 DeepSeek\n", "ask")
            self.text.insert("end", f"{str(row.get('prompt') or '').strip()}\n\n", "body")
            self.text.insert("end", "▍它返回的\n", "say")
            self.text.insert("end", f"{str(row.get('reply') or '').strip()}\n\n", "say")
            del end
            self._trim()
        finally:
            self.text.configure(state="disabled")
        if self.follow:
            self.text.see("end")

    def _insert(self, text: str, tag: str = "body") -> None:
        self.text.configure(state="normal")
        self.text.insert("end", text, tag)
        self.text.configure(state="disabled")

    def _trim(self) -> None:
        try:
            total = int(self.text.index("end-1c").split(".")[0])
        except Exception:
            return
        if total > MAX_LINES:
            self.text.delete("1.0", f"{total - MAX_LINES}.0")

    # ---------- 按钮 ----------

    def toggle_follow(self) -> None:
        self.follow = not self.follow
        self.btn_follow.configure(
            text="跟随中" if self.follow else "已暂停", relief="sunken" if self.follow else "raised"
        )
        if self.follow:
            self.text.see("end")

    def keep_last(self) -> None:
        """只留最近一轮：盯当前这轮就够了，翻旧的不必滚半天。"""
        content = self.text.get("1.0", "end-1c")
        marks = [i for i, line in enumerate(content.split("\n")) if line.startswith("──── ")]
        if len(marks) < 2:
            return
        self.text.configure(state="normal")
        self.text.delete("1.0", f"{marks[-1] + 1}.0")
        self.text.configure(state="disabled")

    def clear(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")


class LiveTerminal:
    """一个跟着日志文件长的窗口：只读、自动滚、可暂停跟随。"""

    def __init__(self, master: tk.Misc, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.follow = True
        self.reader = None
        self.win = tk.Toplevel(master)
        set_window_icon(self.win)
        self.win.title(f"鱼 · 终端 — {path.name}")
        self.win.geometry(f"{_dpi.px(master, 980)}x{_dpi.px(master, 600)}")
        self.win.minsize(_dpi.px(master, 560), _dpi.px(master, 320))
        self.win.configure(bg="#1e1e1e")

        bar = tk.Frame(self.win, bg="#252526")
        bar.pack(side="top", fill="x")

        self.pick = ttk.Combobox(bar, state="readonly", width=22, font=FONT_UI)
        self.pick.pack(side="left", padx=(8, 6), pady=6)
        self.pick.bind("<<ComboboxSelected>>", self._switch)

        self.btn_follow = tk.Button(
            bar, text="跟随中", width=8, font=FONT_UI, relief="sunken", command=self.toggle_follow
        )
        self.btn_follow.pack(side="left", padx=4)

        tk.Button(bar, text="清屏", width=6, font=FONT_UI, command=self.clear).pack(side="left", padx=4)
        tk.Button(bar, text="原文件", width=7, font=FONT_UI, command=self.open_raw).pack(side="left", padx=4)

        self.hint = tk.Label(bar, text="", font=("Microsoft YaHei UI", 8), bg="#252526", fg="#888")
        self.hint.pack(side="left", padx=8)

        body = tk.Frame(self.win, bg="#1e1e1e")
        body.pack(side="top", fill="both", expand=True)

        self.text = tk.Text(
            body,
            bg="#1e1e1e",
            fg="#d4d4d4",
            insertbackground="#d4d4d4",
            font=FONT_MONO,
            wrap="word",
            relief="flat",
            padx=10,
            pady=8,
            state="disabled",
        )
        scroll = tk.Scrollbar(body, command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)

        # 用颜色把关键行挑出来，扫一眼就知道有没有出事
        self.text.tag_config("err", foreground="#f48771")
        self.text.tag_config("ok", foreground="#89d185")
        self.text.tag_config("dim", foreground="#808080")
        self.text.tag_config("you", foreground="#4fc1ff")
        self.text.tag_config("her", foreground="#dcdcaa")

        self._reload_list()
        self.pump()

    # ---------- 文件 ----------

    def _reload_list(self) -> None:
        names = []
        if LOG_DIR.exists():
            names = sorted(p.name for p in LOG_DIR.glob("*.log"))
        self.pick["values"] = names
        current = self.path.name
        if current in names:
            self.pick.set(current)
        elif names:
            self.pick.set(names[0])
            self.switch_to(names[0])

    def _switch(self, _event=None) -> None:
        self.switch_to(self.pick.get())

    def switch_to(self, name: str) -> None:
        self.path = LOG_DIR / name
        set_window_icon(self.win)
        self.win.title(f"鱼 · 终端 — {name}")
        self.offset = 0
        self.clear()
        self.pump()

    def clear(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def open_raw(self) -> None:
        if self.path.exists():
            os.startfile(str(self.path))

    def toggle_follow(self) -> None:
        self.follow = not self.follow
        self.btn_follow.config(
            text="跟随中" if self.follow else "已暂停", relief="sunken" if self.follow else "raised"
        )
        self.hint.config(text="" if self.follow else "你往上翻了，先不跟着滚；点「跟随中」恢复")
        if self.follow:
            self.text.see("end")

    # ---------- 追随 ----------

    def pump(self) -> None:
        if not self.win.winfo_exists():
            return
        try:
            self._drain()
        except Exception:
            pass
        self.win.after(TAIL_MS, self.pump)

    def _drain(self) -> None:
        if not self.path.exists():
            return

        size = self.path.stat().st_size
        # 日志被截断或换了文件：从头再读，别读出乱码
        if size < self.offset:
            self.offset = 0
            self.clear()

        if size == self.offset:
            return

        with self.path.open("r", encoding="utf-8", errors="replace") as handle:
            handle.seek(self.offset)
            chunk = handle.read()
            self.offset = handle.tell()

        if not chunk:
            return

        self.text.configure(state="normal")
        for line in chunk.splitlines(keepends=True):
            self.text.insert("end", line, self._tag_for(line))
        self.text.configure(state="disabled")

        self._trim()
        if self.follow:
            self.text.see("end")

    @staticmethod
    def _tag_for(line: str) -> str:
        low = line.lower()
        if "error" in low or "失败" in line or "traceback" in low or "exception" in low:
            return "err"
        if "对方" in line or "收到" in line or "inbox" in low:
            return "you"
        if "回：" in line or "发送" in line or "outbox" in low:
            return "her"
        if "ok" in low or "成功" in line or "done" in low:
            return "ok"
        return "dim"

    def _trim(self) -> None:
        try:
            total = int(self.text.index("end-1c").split(".")[0])
        except Exception:
            return
        if total <= MAX_LINES:
            return
        self.text.configure(state="normal")
        self.text.delete("1.0", f"{total - MAX_LINES}.0")
        self.text.configure(state="disabled")


def _wan(tokens: int) -> str:
    """把 token 数写成「1.2 亿 / 3200 万」这种她和他都一眼看得懂的样子。"""
    try:
        value = int(tokens)
    except Exception:  # noqa: BLE001
        return "?"
    if value >= 100_000_000:
        return f"{value / 100_000_000:.2f} 亿"
    if value >= 10_000:
        return f"{value / 10_000:.0f} 万"
    return str(value)


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    """低层键盘钩子收到的结构（只需要 flags，但布局必须对上）。"""

    _fields_ = [
        ("vkCode", ctypes.wintypes.DWORD),
        ("scanCode", ctypes.wintypes.DWORD),
        ("flags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    """低层鼠标钩子收到的结构（只需要 flags，但布局必须对上）。"""

    _fields_ = [
        ("pt", ctypes.wintypes.POINT),
        ("mouseData", ctypes.wintypes.DWORD),
        ("flags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _EscapeGuard:
    """黑屏期间的兜底门：系统级键盘 + 鼠标钩子，按任意键/点任意地方就退出。

    为什么需要它（2026-11-23 事故）：盖层是普通窗口，只是被设成了 topmost。
    别的程序（微信那边会周期性地把自己置顶）能把它压下去，那时鼠标点不到盖层，
    人就被关在黑色里，只能杀进程。

    钩子走的是系统级，和窗口层级无关，按一下就有。

    实现上很保守：单独一个线程跑消息循环，回调里只投递一个 Tk 事件
    （root.after），不直接碰界面；钩子装不上就安静地放弃——
    退回「靠盖层自己接事件」那条老路，不能因为兜底失败反而把功能弄挂。
    """

    WH_KEYBOARD_LL = 13
    WH_MOUSE_LL = 14
    WM_KEYDOWN = 0x0100
    WM_SYSKEYDOWN = 0x0104
    WM_LBUTTONDOWN = 0x0201
    WM_RBUTTONDOWN = 0x0204
    WM_MBUTTONDOWN = 0x0207
    LLKHF_INJECTED = 0x10
    LLMHF_INJECTED = 0x10

    def __init__(self, root, on_escape) -> None:
        self.root = root
        self.on_escape = on_escape
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._hooks: list[int] = []
        self._armed = False

    @staticmethod
    def _injected(lparam, structure, mask: int) -> bool:
        """这个键鼠事件是不是程序造出来的（SendInput / mouse_event / SendKeys）。

        2026-12-06 修：她回话走 uia_driver 的 mouse_event/SendKeys，这些是注入
        事件，低层钩子一样会回调；以前不看注入位，黑屏时她一回话就把黑屏掀了。
        注入事件直接放行（CallNextHookEx），只认真人的敲击/点击。
        """
        try:
            info = ctypes.cast(lparam, ctypes.POINTER(structure)).contents
            return bool(info.flags & mask)
        except Exception:  # noqa: BLE001
            return False

    def start(self) -> bool:
        """装钩子。返回是否装上了——装不上不算错，只是少了这道门。"""
        if os.name != "nt":
            return False
        try:
            self._thread = threading.Thread(
                target=self._run, daemon=True, name="blackout-guard"
            )
            self._thread.start()
            # 等一下，让线程把钩子装上
            for _ in range(20):
                if self._armed or not self._thread.is_alive():
                    break
                time.sleep(0.05)
            return self._armed
        except Exception:  # noqa: BLE001
            return False

    def stop(self) -> None:
        self._stop.set()
        for hook in self._hooks:
            try:
                ctypes.windll.user32.UnhookWindowsHookEx(hook)
            except Exception:  # noqa: BLE001
                pass
        self._hooks = []
        self._armed = False

    def _fire(self) -> None:
        try:
            self.root.after(0, self.on_escape)
        except Exception:  # noqa: BLE001
            pass

    def _run(self) -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            HOOKPROC = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t
            )
            # 必须写死签名：不写的话 64 位下返回值会被截成 32 位，
            # 钩子句柄看起来像 0，等于「装失败」——第一版就栽在这儿。
            user32.SetWindowsHookExW.argtypes = [
                ctypes.c_int,
                HOOKPROC,
                ctypes.c_void_p,
                ctypes.c_uint,
            ]
            user32.SetWindowsHookExW.restype = ctypes.c_void_p
            user32.CallNextHookEx.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_size_t,
                ctypes.c_ssize_t,
            ]
            user32.CallNextHookEx.restype = ctypes.c_ssize_t

            def keyboard(code, wparam, lparam):
                if (
                    code >= 0
                    and wparam in (self.WM_KEYDOWN, self.WM_SYSKEYDOWN)
                    and not self._injected(
                        lparam, _KBDLLHOOKSTRUCT, self.LLKHF_INJECTED
                    )
                ):
                    self._fire()
                return user32.CallNextHookEx(None, code, wparam, lparam)

            def mouse(code, wparam, lparam):
                if (
                    code >= 0
                    and wparam in (
                        self.WM_LBUTTONDOWN,
                        self.WM_RBUTTONDOWN,
                        self.WM_MBUTTONDOWN,
                    )
                    and not self._injected(
                        lparam, _MSLLHOOKSTRUCT, self.LLMHF_INJECTED
                    )
                ):
                    self._fire()
                return user32.CallNextHookEx(None, code, wparam, lparam)

            # 回调必须一直活着，否则会被回收，钩子里就调了个空指针
            self._keyboard_proc = HOOKPROC(keyboard)
            self._mouse_proc = HOOKPROC(mouse)

            for hook_id, proc in (
                (self.WH_KEYBOARD_LL, self._keyboard_proc),
                (self.WH_MOUSE_LL, self._mouse_proc),
            ):
                hook = user32.SetWindowsHookExW(hook_id, proc, None, 0)
                if hook:
                    self._hooks.append(hook)
            self._armed = bool(self._hooks)
            if not self._armed:
                return

            msg = ctypes.wintypes.MSG()
            while not self._stop.is_set():
                got = user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1)
                if got:
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                time.sleep(0.01)
        except Exception:  # noqa: BLE001
            self._armed = False


class Panel:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.job = None  # 面板一没，桥接跟着没
        self.term_window: subprocess.Popen | None = None
        self.turn_window: TurnTerminal | None = None
        self.memory_window: MemoryTreeWindow | None = None
        import queue

        self._window_events: queue.Queue = queue.Queue()
        self.log_handle = None
        self.terminal: LiveTerminal | None = None

        self.root = tk.Tk()
        # 字体按磅算，Tk 会按这块屏的 DPI 自己换算——200% 屏上也不会被拉虚
        self._dpi_scale = _dpi.apply(self.root)
        set_window_icon(self.root)
        self.root.title("鱼 · 服务控制")
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        # 建完界面再定最小尺寸：字体变大、按钮变多都不会被裁
        self.root.after_idle(self._fit_window)

        # ---------- 顶部：状态 + 详情 ----------
        head = tk.Frame(self.root, padx=14, pady=8)
        head.pack(fill="x")

        self.status = tk.Label(
            head, text="未运行", font=("Microsoft YaHei UI", 14, "bold")
        )
        self.status.pack(anchor="w")
        # 她睡着时这几个字就是强制唤醒的按钮（不必记住口令）
        self.status.bind("<Button-1>", lambda _event: self.force_wake())

        # 换行宽度必须跟着缩放走：200% 屏上写死 330px 只够几个字，看上去就像被切了
        wrap = _dpi.px(self.root, 380)
        self.detail = tk.Label(
            head, text="", font=FONT_UI, fg="#666", wraplength=wrap, justify="left", anchor="w"
        )
        self.detail.pack(anchor="w", fill="x", pady=(4, 0))
        self.quota_line = tk.Label(
            head, text="", font=FONT_UI, fg="#666", wraplength=wrap, justify="left", anchor="w"
        )
        self.quota_line.pack(anchor="w", fill="x")
        self.last_line = tk.Label(
            head, text="", font=FONT_UI, fg="#666", wraplength=wrap, justify="left", anchor="w"
        )
        self.last_line.pack(anchor="w", fill="x")

        def group(title: str) -> tk.Frame:
            """一栏：小标题 + 里面那排控件。"""
            box = tk.Frame(self.root, padx=14, pady=6)
            box.pack(fill="x")
            tk.Label(box, text=title, font=("Microsoft YaHei UI", 8), fg="#999", anchor="w").pack(
                anchor="w"
            )
            inner = tk.Frame(box)
            inner.pack(anchor="w", fill="x", pady=(3, 0))
            return inner

        # ---------- 服务 ----------
        serve = group("服务")
        self.btn_start = tk.Button(serve, text="启动", width=7, command=self.start)
        self.btn_pause = tk.Button(serve, text="暂停", width=7, command=self.pause)
        self.btn_model = tk.Button(serve, text="模型", width=7, command=self.edit_model)
        self.btn_key = tk.Button(serve, text="密钥", width=7, command=self.set_password)
        self.btn_quota = tk.Button(serve, text="额度", width=7, command=self.douyin_settings)
        self.btn_black = tk.Button(serve, text="休眠", width=7, command=self.toggle_blackout)
        self.btn_setup = tk.Button(serve, text="适配", width=7, command=self.open_setup)
        for button in (
            self.btn_start,
            self.btn_pause,
            self.btn_model,
            self.btn_key,
            self.btn_quota,
            self.btn_black,
            self.btn_setup,
        ):
            button.pack(side="left", padx=3)

        # 抖音采集器不在就把按钮变灰（开源源码包不带那个二进制）
        try:
            from feiyu.douyin_switch import available as _douyin_available

            self._douyin_ok, self._douyin_why = _douyin_available()
        except Exception:  # noqa: BLE001
            self._douyin_ok, self._douyin_why = False, "读不到抖音模块"

        # ---------- 抖音 ----------
        douyin_box = group("抖音")
        self.btn_douyin = tk.Button(
            douyin_box, text="抖音登录", width=9, command=self.douyin_toggle
        )
        self.btn_douyin.pack(side="left", padx=3)
        self.douyin_state = tk.Label(
            douyin_box, text="服务没起", font=("Microsoft YaHei UI", 8), fg="#999"
        )
        self.douyin_state.pack(side="left", padx=(8, 0))
        # 登录流程跑着的时候（默认签到 5 分钟后），健康检查别插手改这行字，
        # 否则「登录中：等主人扫码」会被「服务没起 · 图 0/20」顶掉，看着像白点了。
        self._douyin_busy_until = 0.0
        self._douyin_proc = None
        self._douyin_health_text = None
        self._douyin_hold_until = 0.0
        self._douyin_gen = 0
        self.root.after(700, self._douyin_paint)

        # ---------- 窗口开关（勾就是开关）----------
        window_box = group("窗口")
        self.term_var = tk.BooleanVar(value=False)
        self.turns_var = tk.BooleanVar(value=False)
        self.memory_var = tk.BooleanVar(value=False)
        for text_label, var, command in (
            ("终端", self.term_var, self.toggle_terminal),
            ("提问", self.turns_var, self.toggle_turns),
            ("记忆", self.memory_var, self.toggle_memory),
        ):
            tk.Checkbutton(
                window_box,
                text=text_label,
                variable=var,
                command=command,
                font=("Microsoft YaHei UI", 9),
            ).pack(side="left", padx=6)

        # 2026-12-06 修：刷新定时链只在这里种一次，之后由 _refresh_loop 自己续；
        # 别处刷新一律调 _refresh_once()，不许再排链。
        self.refresh()
        self.root.after(REFRESH_MS, self._refresh_loop)
        self.douyin_health()
        self.root.after(30000, self.douyin_health_loop)

        # 黑屏：默认关着（2026-11-23 主人要求）。开过之后重启也不会自己黑上来——
        # 「重启后自动黑」听着安全，实际是把自己关在门外：他重启就是为了要回屏幕。
        self._blackout_on = False
        self._cover_up = False
        self._cover_changed_at = 0.0
        self._cover_reassert_at = 0.0
        self._last_screen_activity = 0.0
        self._guard = None
        # 他在面板上点东西的时候也算「有人在用屏幕」，别黑着不让人点
        try:
            self.root.bind_all("<Button-1>", self._touch_screen, add="+")
            self.root.bind_all("<Key>", self._touch_screen, add="+")
        except tk.TclError:
            pass
        self.root.after(500, self._cover_tick)

        # 建完当场量一次；窗口第一次显出来再量一次（after_idle 那次要等 mainloop，
        # 启动瞬间会先闪一个小窗）。200% 屏上少这两次，右上角按钮就会被切。
        self._fit_window()
        self._fit_map_binding = self.root.bind("<Map>", self._fit_on_map, add="+")

    def _fit_on_map(self, event) -> None:
        if event.widget is self.root:
            self.root.unbind("<Map>", self._fit_map_binding)
            self.root.after_idle(self._fit_window)

    # ---------- 窗口位置：别叠在一起 ----------
    #
    # 终端 / 提问 / 记忆 三个窗口以前都开在同一个地方，开两个就看不全。
    # 这里统一管：记住每个窗口最后停在哪，第一次开就顺着排开，撞上了再挪。

    WINDOW_POS_FILE = project("data", "ui-windows.json")

    def _window_positions(self) -> dict:
        try:
            import json

            return json.loads(self.WINDOW_POS_FILE.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _save_window_position(self, key: str, x: int, y: int) -> None:
        try:
            import json

            data = self._window_positions()
            data[key] = [int(x), int(y)]
            self.WINDOW_POS_FILE.parent.mkdir(parents=True, exist_ok=True)
            self.WINDOW_POS_FILE.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
        except Exception:  # noqa: BLE001
            pass

    def _place_console(self, title: str, key: str, width: int, height: int) -> None:
        """给独立进程的控制台窗口摆位置。

        终端是个单独的 cmd 窗口，不是 Tk 控件，只能靠标题找到它再挪。
        找不到就算了——宁可位置乱一点，也不能卡住开窗。
        """
        # MoveWindow 吃的是物理像素：不换算的话 200% 屏上终端只有设计大小的一半
        width, height = _dpi.px(self.root, width), _dpi.px(self.root, height)
        import threading
        import time

        def work() -> None:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            deadline = time.time() + 6
            while time.time() < deadline:
                hits = []

                def cb(hwnd, _extra):
                    length = user32.GetWindowTextLengthW(hwnd)
                    if length and user32.IsWindowVisible(hwnd):
                        buf = ctypes.create_unicode_buffer(length + 1)
                        user32.GetWindowTextW(hwnd, buf, length + 1)
                        if title in buf.value:
                            hits.append(hwnd)
                    return True

                try:
                    user32.EnumWindows(
                        ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(cb), 0
                    )
                except Exception:  # noqa: BLE001
                    return
                if hits:
                    x, y = self._window_xy(key, width, height)
                    try:
                        user32.MoveWindow(hits[0], int(x), int(y), int(width), int(height), True)
                    except Exception:  # noqa: BLE001
                        pass
                    return
                time.sleep(0.25)

        threading.Thread(target=work, daemon=True).start()

    def _window_xy(self, key: str, width: int, height: int) -> tuple[int, int]:
        """算出这个窗口该放哪：记住过就用记住的，没有就按顺序错开。"""
        try:
            screen_w = self.root.winfo_screenwidth()
            screen_h = self.root.winfo_screenheight()
            saved = self._window_positions().get(key)
            if saved and len(saved) == 2:
                x, y = int(saved[0]), int(saved[1])
            else:
                # 第一次开：按固定槽位并排摆，谁也不压谁。
                # 记忆最左、提问中间、终端最右；宽度不够就换到下一行。
                # 这里的数都是 96 DPI 下的设计尺寸，要按屏幕缩放换算——否则 200% 屏上
                # 三个窗口会挤在左上角、只有设计大小的一半（2026-11-30 修）
                gap = _dpi.px(self.root, 24)
                size = {
                    "memory": (_dpi.px(self.root, 880), _dpi.px(self.root, 620)),
                    "turns": (_dpi.px(self.root, 1080), _dpi.px(self.root, 680)),
                    "terminal": (_dpi.px(self.root, 820), _dpi.px(self.root, 520)),
                }
                order = ["memory", "turns", "terminal"]
                cursor_x, cursor_y, line_h = _dpi.px(self.root, 60), _dpi.px(self.root, 80), 0
                x, y = cursor_x, cursor_y
                for name in order:
                    width_n, height_n = size.get(name, (760, 560))
                    if cursor_x + width_n > screen_w - 40:
                        cursor_x = 60
                        cursor_y += line_h + gap
                        line_h = 0
                    if name == key:
                        x, y = cursor_x, cursor_y
                        break
                    cursor_x += width_n + gap
                    line_h = max(line_h, height_n)
            x = min(max(0, x), max(0, screen_w - width - 20))
            y = min(max(0, y), max(0, screen_h - height - 60))
            return x, y
        except Exception:  # noqa: BLE001
            return 60, 60

    def _place_window(self, key: str, win, width: int = 760, height: int = 560) -> None:
        """把一个 Toplevel 放到不挡别人的地方，并记住它。"""
        try:
            width, height = _dpi.px(self.root, width), _dpi.px(self.root, height)
            x, y = self._window_xy(key, width, height)
            win.geometry(f"{int(width)}x{int(height)}+{int(x)}+{int(y)}")

            def remember(_event=None) -> None:
                try:
                    if win.winfo_exists():
                        self._save_window_position(key, win.winfo_x(), win.winfo_y())
                except Exception:  # noqa: BLE001
                    pass

            win.bind("<Configure>", remember, add="+")
        except Exception:  # noqa: BLE001
            pass

    def open_setup(self) -> None:
        """打开首次适配（找 DSH / 微信 / 补依赖）。向导不在也不能把面板拖垮。"""
        try:
            from .setup_wizard import open_wizard
        except Exception as exc:  # noqa: BLE001
            from tkinter import messagebox

            messagebox.showinfo("适配", f"适配向导不可用：{type(exc).__name__}: {exc}")
            return

        def done(ready: bool) -> None:
            if ready:
                self.start()

        open_wizard(self.root, on_done=done)

    def _fit_window(self, *, grow_only: bool = False) -> None:
        """按内容需要的尺寸调整窗口，避免按钮或文字被裁。

        2026-11-28：resizable(False) 会把后面的 geometry 吃掉，窗口就停在
        默认那一小格，200% 屏上字全被切。所以先把 resizable 打开、定好尺寸、再关回去。
        2026-11-30：状态那几行字长短会变（「已退出（code 0）」就比「已暂停」长），
        高度一涨，下面「窗口」那排勾就被压没了。所以刷新时只往大里补，不缩回去。
        """
        try:
            self.root.update_idletasks()
            width = max(int(self.root.winfo_reqwidth()), 1)
            height = max(int(self.root.winfo_reqheight()), 1)
            if grow_only:
                if width <= self.root.winfo_width() and height <= self.root.winfo_height():
                    return  # 装得下就不动——动一次就闪一下
                width = max(width, int(self.root.winfo_width()))
                height = max(height, int(self.root.winfo_height()))
            # 再大也不能出屏
            width = min(width, int(self.root.winfo_screenwidth() * 0.95))
            height = min(height, int(self.root.winfo_screenheight() * 0.92))
            self.root.resizable(True, True)
            self.root.minsize(width, height)
            self.root.geometry(f"{width}x{height}")
            self.root.update_idletasks()
            self.root.resizable(False, False)
        except Exception:  # noqa: BLE001
            pass

    def _touch_screen(self, _event=None) -> None:
        self._last_screen_activity = time.time()

    # ---------- 黑屏 ----------
    #
    # 设计（2026-11-23 重做两轮，主人要求：一个像素都不许亮、点一下开点一下关、
    #                     默认关着、而且绝不能退不出去）
    #
    #   按钮：点一下开，再点一下关（同一个按钮，字会变）
    #   默认：每次启动都是关的。**不做「重启接着黑」**——他重启就是要回屏幕，
    #         自动黑上来等于把自己关在门外。
    #   看门狗：每 500 毫秒一次
    #       1. 盖层没了 → 重建
    #       2. 盖层被压下去 → 重新置顶、提上来
    #       3. 她在干活 → 揭开；干完 3 秒 → 盖上
    #   退出三道门（任何一道能到就行）：
    #       1. 点盖层 / 按键 / Esc
    #       2. 系统级键鼠钩子（不管盖层在不在最上面都能退）
    #       3. 面板右上角那个按钮
    #
    # 为什么不用「让显示器睡」：实测熄屏后截图直接 OSError，她立刻变成瞎子。
    # 盖一层纯黑不挡截图，OLED 上黑像素也不发光，效果一样。

    BUSY_FILE = project("data", "screen", "busy.json")
    BLACKOUT_FILE = project("data", "screen", "blackout.json")
    # 她干完活之后还亮这么久才盖上。太长会白亮着，太短会一直闪。
    # 停手多久才盖回去。1.5 秒太短了——读一条消息还没读完就黑了（2026-11-24 主人骂过）。
    HOLD_SECONDS = 15.0

    def _blackout_state(self) -> bool:
        try:
            value = json.loads(Path(self.BLACKOUT_FILE).read_text("utf-8"))
            return bool(value.get("on")) if isinstance(value, dict) else False
        except Exception:  # noqa: BLE001
            return False

    def _save_blackout(self, on: bool) -> None:
        try:
            path = Path(self.BLACKOUT_FILE)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"on": bool(on), "at": int(time.time())}), "utf-8")
        except Exception:  # noqa: BLE001
            pass

    COOLDOWN_SECONDS = 2.5

    def blackout(self) -> None:
        """盖上全黑。"""
        if getattr(self, "_blackout_on", False):
            return
        # 刚被键鼠叫醒的两秒半里不接「开黑屏」——否则同一次点击会先关后开，
        # 看起来就是「退了三秒又黑」。
        if time.time() < float(getattr(self, "_blackout_cooldown", 0.0)):
            return
        # 开之前那一下点击不能算「有人在用」——否则刚点上就被自己挡住 15 秒。
        self._blackout_armed_at = time.time()
        self._last_screen_activity = 0.0
        self._blackout_on = True
        self._save_blackout(True)
        self._start_guard()
        self._cover_make()
        self._set_black_button(True)

    def end_blackout(self) -> None:
        """退出黑屏。任何异常都不许挡住退出这一步——这是最后一道门。"""
        self._blackout_cooldown = time.time() + self.COOLDOWN_SECONDS
        self._last_screen_activity = time.time()
        self._blackout_on = False
        try:
            self._save_blackout(False)
        except Exception:  # noqa: BLE001
            pass
        self._stop_guard()
        self._cover_destroy()
        try:
            self._set_black_button(False)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.root.lift()
            self.root.focus_force()
        except Exception:  # noqa: BLE001
            pass

    def toggle_blackout(self) -> None:
        """面板上那个按钮：点一下开，再点一下关。"""
        if getattr(self, "_blackout_on", False):
            self.end_blackout()
        else:
            self.blackout()

    def _set_black_button(self, on: bool) -> None:
        button = getattr(self, "btn_black", None)
        if button is None:
            return
        try:
            button.configure(text="唤醒" if on else "休眠")
        except tk.TclError:
            pass

    # ---------- 兜底：全局键鼠钩子 ----------
    #
    # 2026-11-23 出的那次事故：黑了之后点不出来，只能杀进程。
    # 原因是盖层不一定真在最上面（微信那边会周期性地把自己置顶）。
    # 所以再加一道不依赖窗口层级的门：**系统级的键盘/鼠标钩子**，
    # 黑屏期间按任意键、点任意地方，一律退出。

    def _start_guard(self) -> None:
        if getattr(self, "_guard", None) is not None:
            return
        guard = _EscapeGuard(self.root, self.end_blackout)
        if guard.start():
            self._guard = guard
        else:
            self._guard = None

    def _stop_guard(self) -> None:
        guard = getattr(self, "_guard", None)
        self._guard = None
        if guard is not None:
            try:
                guard.stop()
            except Exception:  # noqa: BLE001
                pass

    def _cover_make(self) -> None:
        cover = getattr(self, "_cover", None)
        if cover is not None:
            return
        cover = tk.Toplevel(self.root)
        cover.overrideredirect(True)
        cover.configure(bg="black", cursor="none")
        width = cover.winfo_screenwidth()
        height = cover.winfo_screenheight()
        cover.geometry(f"{width}x{height}+0+0")
        try:
            cover.attributes("-topmost", True)
            cover.attributes("-alpha", 1.0)
        except tk.TclError:
            pass
        self._cover = cover

        # 三路退出，任何一路能到就够了
        for sequence in (
            "<Button-1>",
            "<Button-2>",
            "<Button-3>",
            "<ButtonRelease-1>",
            "<Double-Button-1>",
            "<Key>",
            "<Escape>",
        ):
            try:
                cover.bind(sequence, lambda _e: self.end_blackout())
            except tk.TclError:
                pass
        try:
            cover.lift()
            cover.focus_force()
        except tk.TclError:
            pass

    def _cover_destroy(self) -> None:
        cover = getattr(self, "_cover", None)
        self._cover = None
        if cover is None:
            return
        for action in (cover.grab_release, cover.destroy):
            try:
                action()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _system_idle_seconds() -> float:
        """整台电脑多久没人动了（毫秒级的系统级判断，不依赖焦点、不依赖钩子）。

        2026-11-24 修的那个 bug 就出在这：原来只认「面板自己收到的键鼠事件」，
        可他在微信里打字，那些事件根本不会送到面板——于是盖层认为「没人用」，
        三秒就黑回去，键一停就黑，根本没法用。

        GetLastInputInfo 是系统级的总账：不管哪个窗口在前台，只要有键鼠就有记录。
        """
        try:
            import ctypes
            from ctypes import wintypes

            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

            info = LASTINPUTINFO()
            info.cbSize = ctypes.sizeof(LASTINPUTINFO)
            if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                return 999.0
            tick = ctypes.windll.kernel32.GetTickCount()
            elapsed = (int(tick) - int(info.dwTime)) & 0xFFFFFFFF
            return elapsed / 1000.0
        except Exception:  # noqa: BLE001
            return 999.0

    def _screen_busy_recently(self) -> bool:
        """她现在要用屏幕吗。

        2026-11-24 重做：原来是「发完之后记一笔」，结果**操作的时候屏幕是黑的**，
        黑盖还压在最上面，她的点击全落在盖上——微信根本点不到，看起来就是「她不理人」。

        现在改成**租约**：搬运工在动手之前先写一个「用到什么时候」，
        盖看到租约没过期就让路；租约到期（12 秒没续）就盖回去。
        面板自己的活动也算一份租约。
        """
        now = time.time()
        try:
            lease = json.loads(Path(self.BUSY_FILE).read_text("utf-8"))
            until = float(lease.get("until") or 0.0)
            if until > now:
                return True
        except Exception:  # noqa: BLE001
            pass
        # 老格式（只有 mtime）也认，免得搬运工还没重载就全黑
        try:
            if now - os.path.getmtime(self.BUSY_FILE) < self.HOLD_SECONDS:
                return True
        except OSError:
            pass
        # 系统级有人在用：他在任何窗口打字、动鼠标都算。
        # 只要他还在用，屏就亮着；他停手 HOLD_SECONDS 之后才盖回去。
        # 「开黑屏之前」的输入不算——点按钮那一下不能把刚盖上的盖又顶开。
        armed_at = float(getattr(self, "_blackout_armed_at", 0.0))
        idle = self._system_idle_seconds()
        if idle < self.HOLD_SECONDS and idle < max(0.0, now - armed_at):
            return True
        return now - float(getattr(self, "_last_screen_activity", 0.0)) < self.HOLD_SECONDS

    # 盖层的状态机（2026-11-25 重写）
    #
    # 旧版每 500 毫秒无条件 deiconify + topmost + lift 一遍——屏幕上就是频闪。
    # 而且「亮/黑」每在边界上抖一下就切一次。
    #
    # 现在只认两个状态：盖着、揭开。状态没变就**什么都不做**；
    # 要变也得等 0.8 秒（防抖），切换时只做一次动作。
    COVER_DEBOUNCE = 0.8
    COVER_REASSERT = 5.0

    def _cover_tick(self) -> None:
        try:
            if not getattr(self, "_blackout_on", False):
                return
            now = time.time()
            want_up = self._screen_busy_recently()
            current = bool(getattr(self, "_cover_up", False))
            last_change = float(getattr(self, "_cover_changed_at", 0.0))
            if want_up != current and now - last_change >= self.COVER_DEBOUNCE:
                self._cover_changed_at = now
                self._cover_up = want_up
                cover = getattr(self, "_cover", None)
                if want_up:
                    # 让路：收起来（不销毁，回来快）
                    if cover is not None:
                        try:
                            cover.withdraw()
                        except tk.TclError:
                            self._cover_destroy()
                else:
                    if cover is None:
                        self._cover_make()
                    else:
                        try:
                            cover.deiconify()
                            cover.attributes("-topmost", True)
                            cover.lift()
                        except tk.TclError:
                            self._cover_destroy()
                            self._cover_make()
                    self._cover_reassert_at = now + self.COVER_REASSERT
            elif not want_up:
                # 稳定「盖着」的时候，隔一阵重新压一次置顶（微信会周期性抢顶），
                # 但绝不每个 tick 都 lift——那就是频闪的来源。
                cover = getattr(self, "_cover", None)
                if cover is None:
                    self._cover_make()
                    self._cover_reassert_at = now + self.COVER_REASSERT
                elif now >= float(getattr(self, "_cover_reassert_at", 0.0)):
                    try:
                        cover.attributes("-topmost", True)
                        cover.lift()
                    except tk.TclError:
                        self._cover_destroy()
                        self._cover_make()
                    self._cover_reassert_at = now + self.COVER_REASSERT
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                self.root.after(500, self._cover_tick)
            except Exception:  # noqa: BLE001
                pass

    # ---------- 抖音 ----------

    def _douyin_blocked(self) -> bool:
        """抖音用不了就先说清楚，别让按钮点了没反应。"""
        if getattr(self, "_douyin_ok", True):
            return False
        why = getattr(self, "_douyin_why", "") or "没装抖音采集器"
        messagebox.showinfo("抖音", f"{why}。\n\n这块功能需要单独装采集器，装了再点。", parent=self.root)
        return True

    def _douyin_busy(self) -> bool:
        """登录流程是不是还在跑：以进程为准，它最长要等 420 秒扫码。

        2026-12-06 修：以前只看 _douyin_busy_until（只挂 300 秒）。5 分钟后
        按钮变回「抖音登录」，再点不是取消而是又起一个脚本。
        """
        proc = getattr(self, "_douyin_proc", None)
        if proc is not None and proc.poll() is None:
            return True
        return time.time() < self._douyin_busy_until

    def _douyin_stop_procs(self) -> None:
        """掐掉登录脚本 / 它开的 Edge / 自己那个 powershell（不碰 Tk、不等 RPC）。

        2026-12-06 修：关面板时登录流程可能还要跑几百秒，结束时还会替已经退出的
        面板叫 pin_resume（弹没人点的 UAC）。on_close 和 douyin_cancel 共用这段。
        """
        self._douyin_gen += 1  # 让还在排队的 after 回调全部作废
        proc = getattr(self, "_douyin_proc", None)
        self._douyin_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        # 面板可能跟丢了进程（比如 powershell 又拉起子进程），再兜一遍底
        try:
            douyin_switch.kill_login_scripts()
            douyin_switch.close_edge()
        except Exception:  # noqa: BLE001
            pass
        try:
            (LOG_DIR / "douyin-login.lock").unlink()
        except Exception:  # noqa: BLE001
            pass

    def douyin_toggle(self) -> None:
        if self._douyin_blocked():
            return

        """一个按钮三个用：

        - 正在开 / 正在等扫码 → 点了就是「算了，别开了」：结束进程、关浏览器；
        - 登着 → 点一下退出；
        - 退着 → 点一下登录。

        主人着急的时候会连着点，第二下必须是有用的（取消），不能是没反应。
        """
        if self._douyin_busy():
            self.douyin_cancel()
            return
        if douyin_switch.logged_in():
            self.douyin_logout()
        else:
            self.douyin_login()

    def douyin_cancel(self) -> None:
        """把正在跑的登录流程掐掉：结束 powershell、关浏览器、清锁。"""
        self._douyin_stop_procs()
        self._douyin_busy_until = 0.0
        self._douyin_hold_until = time.time() + 3
        self._douyin_health_text = ("已停掉，浏览器关掉了", "#c60")
        self.douyin_state.config(text="已停掉，浏览器关掉了", fg="#c60")
        # 2026-12-06 修：pin_resume 要过提权搬运工（_rpc 最长等 120 秒），同步调
        # 会把面板冻住、所有 after 都停。扔 daemon 线程，失败只改那行状态字。
        threading.Thread(
            target=self._douyin_pin_resume, daemon=True, name="douyin-pin"
        ).start()

    def _douyin_pin_resume(self) -> None:
        """后台恢复微信置顶；失败时把状态字改成看得懂的一句话。"""
        try:
            result = douyin_switch.pin_resume()
        except Exception:  # noqa: BLE001 - 后台线程不能把异常甩给 Tk
            result = {}
        failed = (
            not isinstance(result, dict)
            or result.get("ok") is False
            or bool(result.get("error"))
        )
        if not failed:
            return
        # 后台线程只改属性，画字交给主线程的 _douyin_paint
        self._douyin_health_text = ("浏览器关了，置顶没恢复", "#c60")
        self._douyin_hold_until = time.time() + 8

    def douyin_logout(self) -> None:
        """点「退出」：停服务、关浏览器、清 cookie。跑在子线程，别卡面板。"""
        self._douyin_busy_until = time.time() + 30
        self.douyin_state.config(text="正在退出…", fg="#999")
        self.root.update_idletasks()

        def work() -> None:
            try:
                summary = douyin_switch.logout()
            except Exception as exc:  # noqa: BLE001
                summary = f"退的时候出错了：{type(exc).__name__}: {exc}"
            self._douyin_busy_until = 0.0
            self._douyin_health_text = (summary, "#0a7")
            # 结论要在面板上停一会儿：健康检查下一次就会把这行改成「服务没起 · 图 0/20」，
            # 不停住的话「已退出」只闪一下就没了。
            self._douyin_hold_until = time.time() + 6

        threading.Thread(target=work, daemon=True).start()

    def douyin_login(self) -> None:
        """点一下：弹出最大化的 Edge 让她扫码，扫完脚本自己接上服务。"""
        if self._douyin_busy():
            return
        script = ROOT / "scripts" / "douyin_login.ps1"
        if not script.exists():
            messagebox.showerror("抖音", f"找不到登录脚本：{script}")
            return
        # 先给回话再开进程：Popen 本身很快，但「点了没反应」就是他上一次踩的坑，
        # 这一行必须在动手之前就把字换掉。
        # 2026-12-06 修：脚本等扫码最长 420 秒，这里挂 450 秒兜底；真正判断
        # 「还在跑」用 _douyin_busy()（看进程），不会再 5 分钟就把按钮放回去。
        self._douyin_busy_until = time.time() + 450
        self.douyin_state.config(text="正在开浏览器…（几秒）", fg="#999")
        self.root.update_idletasks()
        self._douyin_gen += 1
        gen = self._douyin_gen
        try:
            self._douyin_proc = subprocess.Popen(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script),
                    # 一定要带 -Silent：不带的话脚本每走到一步就弹一个模态框等人点确定，
                    # 点之前那个进程一直活着、一直攥着 douyin-login.lock——
                    # 主人再点一次就只能「只把窗口提到前面」，看着像按钮坏了。
                    # 面板自己会把进度显示在下面那行字里，不需要脚本再弹框。
                    "-Silent",
                ],
                cwd=str(ROOT),
                # 关键：DETACHED_PROCESS 下 powershell 会静默不干活（实测脚本一行都没跑），
                # CREATE_NO_WINDOW 才能既不弹黑框又真的执行。
                creationflags=0x08000000,
            )
        except Exception as exc:  # noqa: BLE001
            self._douyin_busy_until = 0.0
            self._douyin_proc = None
            self.douyin_state.config(text="没能打开（看日志）", fg="#c60")
            messagebox.showerror("抖音登录", f"没能打开登录窗口：{exc}")
            return
        # 2026-12-06 修：把登录脚本也塞进面板的作业对象——面板被任务管理器杀掉/
        # 断电时，Windows 会连同它开的 Edge 一起收掉，不留没人管的扫码窗口。
        try:
            from .job import KillOnClose

            if self.job is None:
                self.job = KillOnClose()
            self.job.assign(self._douyin_proc.pid)
        except Exception:  # noqa: BLE001
            pass
        self.root.after(2500, lambda: self._douyin_follow(gen))

    # 脚本跑完时写的这几句，看到就说明这次登录流程结束了
    _DOUYIN_DONE = (
        "不折腾浏览器",
        "浏览器已关掉",
        "浏览器已收掉",
        "这次就到这儿",
        "等到超时也没抓到 cookie",
        "浏览器没起来",
        "起来了又自己退了",
    )

    def _douyin_follow(self, gen: int = 0) -> None:
        """登录流程跑着的时候，把它的日志最后一行搬到面板上。

        没有这一层，主人点完只能干等——脚本十几秒才开出一个浏览器，
        中间面板一动不动，看起来就跟没反应一样。

        gen 是这一次的编号：主人在中途点了「取消」，编号就变了，
        这个还排着队的回调直接作废，不许再把已经停掉的流程捡回来。
        """
        if gen != self._douyin_gen:
            return
        proc = getattr(self, "_douyin_proc", None)
        finished = proc is not None and proc.poll() is not None
        try:
            lines = (LOG_DIR / "douyin-login.log").read_text("utf-8", "replace").splitlines()
            last = lines[-1].strip() if lines else ""
        except Exception:  # noqa: BLE001
            last = ""
        text = last.split("] ", 1)[-1] if "] " in last else last
        if text and any(mark in text for mark in self._DOUYIN_DONE):
            finished = True
        if not finished and text:
            self.douyin_state.config(text=f"登录中：{text}", fg="#0a7")
            self.root.after(2500, lambda: self._douyin_follow(gen))
            return
        # 结束了：把最后一句留住 5 秒再交回健康检查那行，
        # 否则「已经是登录状态」一闪就没了，主人会以为没点到。
        self._douyin_proc = None
        if text:
            self.douyin_state.config(text=text, fg="#0a7")
            self._douyin_busy_until = time.time() + 5
            self.root.after(5000, self._douyin_settle)
        else:
            self._douyin_busy_until = 0.0
            self.douyin_health()

    def _douyin_settle(self) -> None:
        self._douyin_busy_until = 0.0
        self.douyin_health()

    def douyin_health_loop(self) -> None:
        try:
            self.douyin_health()
        finally:
            self.root.after(30000, self.douyin_health_loop)

    def douyin_health(self) -> None:
        """只问 /health（毫秒级），不去问登录态——那一步上游要几十秒，会把面板卡住。

        注意：这里**不能**在子线程里直接碰控件。Tk 的控件只能在主线程动，
        子线程里调 after()/config() 会被 tkinter 拒掉（异常还被 try 吞了），
        结果就是「服务明明起来了，面板一直写着服务没起」。
        所以子线程只把结果放进属性，真正画字交给主线程的 _douyin_paint。
        """

        def work() -> None:
            if time.time() < self._douyin_hold_until:
                return  # 刚退出的结论还挂着，别急着盖掉
            text, color = "服务没起", "#c60"
            try:
                import urllib.request

                with urllib.request.urlopen(
                    "http://127.0.0.1:18080/health", timeout=3
                ) as response:
                    body = response.read().decode("utf-8", "replace")
                if '"ok"' in body or "'ok'" in body:
                    text, color = "服务在跑", "#0a7"
                else:
                    text, color = "服务异常", "#c60"
            except Exception:  # noqa: BLE001
                pass
            # 抖音不再单独限额（走总额度），所以这里只报「今天看了几张图」
            usage = douyin_usage()
            self._douyin_health_text = (f"{text} · 今天看了 {usage['images']} 张图", color)

        threading.Thread(target=work, daemon=True).start()

    def _douyin_paint(self) -> None:
        """主线程每 0.7 秒把子线程算好的结果画上去。"""
        pending = getattr(self, "_douyin_health_text", None)
        now = time.time()
        if pending and not self._douyin_busy() and now >= self._douyin_hold_until:
            self.douyin_state.config(text=pending[0], fg=pending[1])
        self._douyin_set_button()
        self.root.after(700, self._douyin_paint)

    def _douyin_set_button(self) -> None:
        """按钮字跟着登录状态走：登着写「退出」，退着写「登录」。

        流程跑着的时候把按钮按灰——那时候点了也没用，字跳来跳去反而像坏了。
        """
        busy = self._douyin_busy()
        if busy:
            # 跑着的时候按钮不是灰的，是「取消」——主人一着急就会再点一下，
            # 那一下必须真的把这次停掉，而不是什么都不发生。
            if self.btn_douyin.cget("text") != "取消":
                self.btn_douyin.config(text="取消", state="normal")
            return
        if str(self.btn_douyin.cget("state")) != "normal":
            self.btn_douyin.config(state="normal")
        want = "抖音退出" if douyin_switch.logged_in() else "抖音登录"
        if self.btn_douyin.cget("text") != want:
            self.btn_douyin.config(text=want)

    def _edit_quota(self, parent, which: str) -> None:
        """打开改额度的小窗；保存后先关旧的，再刷一张新的。"""
        try:
            from .quota_window import edit_window
        except Exception as exc:  # noqa: BLE001
            from tkinter import messagebox

            messagebox.showerror("修改额度", f"改不了：{type(exc).__name__}: {exc}", parent=parent)
            return

        def done() -> None:
            try:
                parent.destroy()
            finally:
                self._quota_win = None
                self.douyin_settings()

        try:
            edit_window(parent, ROOT, which, done)
        except Exception as exc:  # noqa: BLE001
            from tkinter import messagebox

            messagebox.showerror("修改额度", f"打不开小窗：{type(exc).__name__}: {exc}", parent=parent)

    def douyin_settings(self) -> None:
        """额度窗：一张表 —— 今日花费 / 今日入账 / 今日剩余。"""
        from . import quota
        from .quota_window import chart_window

        win = tk.Toplevel(self.root)
        win.title("额度")
        win.resizable(False, False)
        set_window_icon(win)
        body = tk.Frame(win, padx=18, pady=14)
        body.pack()

        try:
            report = quota.Quota(ROOT).report()
        except Exception as exc:  # noqa: BLE001
            report = {"error": f"{type(exc).__name__}: {exc}"}

        if report.get("error"):
            tk.Label(
                body, text=f"读不到额度：{report['error']}", font=FONT_UI, fg="#b00"
            ).grid(row=0, column=0, sticky="w")
            return

        daily = int(report.get("daily") or 0)
        used = int(report.get("used") or 0)
        carried = int(report.get("carried") or 0)
        bonus = int(report.get("bonus") or 0)

        # 先花日额度，不够再从永久额度扣——这样两行的「花费」加起来就是总计
        daily_in = daily + carried
        daily_spend = min(used, daily_in)
        daily_left = max(0, daily_in - daily_spend)
        bonus_spend = max(0, used - daily_in)
        bonus_left = max(0, bonus - bonus_spend)

        head_font = ("Microsoft YaHei UI", 9, "bold")
        cell = tk.Frame(body)
        cell.grid(row=0, column=0, sticky="nsew")
        side = tk.Frame(body)
        side.grid(row=0, column=1, sticky="n", padx=(18, 0))

        headers = ("", "今日花费", "今日入账", "今日剩余")
        for column, title in enumerate(headers):
            tk.Label(cell, text=title, font=head_font, fg="#555", width=11 if column else 9).grid(
                row=0, column=column, sticky="w", padx=(0, 6), pady=(0, 6)
            )

        rows = (
            ("日额度", daily_spend, daily_in, daily_left),
            ("永久额度", bonus_spend, bonus, bonus_left),
        )
        for index, (name, spend, income, left) in enumerate(rows, start=1):
            tk.Label(cell, text=name, font=FONT_UI, anchor="w").grid(
                row=index, column=0, sticky="w", pady=3, padx=(0, 8)
            )
            tk.Label(
                cell, text=f"{spend:,}", font=FONT_UI, anchor="e"
            ).grid(row=index, column=1, sticky="e", padx=(0, 6), pady=3)
            tk.Label(
                cell, text=f"{income:,}", font=FONT_UI, anchor="e"
            ).grid(row=index, column=2, sticky="e", padx=(0, 6), pady=3)
            tone = "#b00" if left <= 0 else "#080"
            tk.Label(
                cell, text=f"{left:,}", font=FONT_UI, anchor="e", fg=tone
            ).grid(row=index, column=3, sticky="e", pady=3)

        tk.Label(cell, text="今日总计消耗", font=head_font, anchor="w").grid(
            row=3, column=0, sticky="w", pady=(10, 0), padx=(0, 8)
        )
        tk.Label(
            cell, text=f"{used:,}", font=head_font, anchor="e"
        ).grid(row=3, column=1, sticky="e", pady=(10, 0))

        # 疲惫值：额度花得多、夜里、轮次多，她就会累（0 ~ 1）
        try:
            info = quota.Quota(ROOT).fatigue()
            if isinstance(info, dict):
                tired = float(info.get("value") or 0) / 100.0
                hint = str(info.get("mood") or "")
            else:
                tired = float(info)
                hint = str(quota.Quota(ROOT).fatigue_hint() or "")
        except Exception:  # noqa: BLE001
            tired, hint = 0.0, ""
        if tired >= 0.75:
            tired_tone = "#b00"
        elif tired >= 0.45:
            tired_tone = "#b60"
        else:
            tired_tone = "#080"
        tk.Label(cell, text="疲惫值", font=FONT_UI, anchor="w").grid(
            row=4, column=0, sticky="w", pady=(8, 0), padx=(0, 8)
        )
        tk.Label(
            cell,
            text=f"{tired * 100:.0f}%" + (f"（{hint}）" if hint else ""),
            font=FONT_UI,
            anchor="w",
            fg=tired_tone,
            justify="left",
            wraplength=_dpi.px(self.root, 320),
        ).grid(row=4, column=1, columnspan=3, sticky="w", pady=(8, 0))

        tk.Button(
            side, text="近 30 天开销", width=13, command=lambda: chart_window(win)
        ).pack(anchor="w")
        tk.Button(
            side,
            text="修改日额度",
            width=13,
            command=lambda: self._edit_quota(win, "daily"),
        ).pack(anchor="w", pady=(8, 0))
        tk.Button(
            side,
            text="修改永久额度",
            width=13,
            command=lambda: self._edit_quota(win, "bonus"),
        ).pack(anchor="w", pady=(8, 0))
        tk.Button(side, text="关闭", width=13, command=win.destroy).pack(anchor="w", pady=(8, 0))

        self._quota_win = win
        win.protocol("WM_DELETE_WINDOW", lambda: (setattr(self, "_quota_win", None), win.destroy()))
        win.transient(self.root)
        win.grab_set()
        try:
            from . import dpi

            win.update_idletasks()
            dpi.fit(win)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _pid_is_bridge(pid: int) -> bool:
        """这个 pid 活着，而且命令行里确实是桥接。

        PID 会被系统复用：只看 pid_exists 会把别人的进程当成自己的桥接。
        """
        if not pid:
            return False
        try:
            import psutil

            command_line = " ".join(psutil.Process(int(pid)).cmdline())
        except Exception:  # noqa: BLE001
            return False
        return "feiyu.bridge" in command_line

    def _clear_stale_pid(self) -> None:
        """pid 文件里的进程已经不是桥接了（被杀/断电后 PID 被复用）就删掉。

        2026-12-06 修：留着陈旧 pid，start() 会一直弹「已在跑」，可 running()
        按命令行又不认它——启动永远起不来、暂停是灰的，只能手删文件。
        """
        try:
            if not PID_FILE.exists():
                return
            pid = int(PID_FILE.read_text("utf-8").strip() or 0)
            if pid and self._pid_is_bridge(pid):
                return
            PID_FILE.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

    def running(self) -> bool:
        if self.proc is not None and self.proc.poll() is None:
            return True
        # 面板关掉再开：她还活在她自己那个终端窗口里，pid 文件是唯一线索
        try:
            pid = int(PID_FILE.read_text("utf-8").strip() or 0)
        except Exception:
            return False
        # 只看 pid 会误杀：系统可能把同一个号给别人了。命令行里必须有桥接才算。
        return self._pid_is_bridge(pid)

    def start(self) -> None:
        if self.running():
            return
        # 2026-12-06 修：pid 文件在 ≠ 桥接在跑。面板被任务管理器杀掉/断电后，
        # PID 常被系统复用到别的进程上；旧代码只看 pid_exists 就弹「已有桥接
        # 进程」，可 running() 按命令行又不认它——「启动」永远起不来，「暂停」
        # 是灰的，没人删文件。这里跟 running() 用同一把尺子，陈旧 pid 直接清掉。
        self._clear_stale_pid()

        env = dict(os.environ)
        # 2026-12-06 修：写死安装路径会绕过 home()，换机器/改 FEIYU_HOME 就错位
        env["DSH_HOME"] = str(home("DSH_HOME"))
        env.pop("FEIYU_REPLAY_MINUTES", None)

        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with (LOG_DIR / "bridge-live.log").open("a", encoding="utf-8") as handle:
            handle.write(f"\n===== GUI 启动 {datetime.now():%Y-%m-%d %H:%M:%S} =====\n")

        # 桥接的 stdout 被重定向到这个日志文件，子进程默认按系统编码（中文 Windows = GBK）写。
        # 她的话里会出现「¥」（花销）这类字符，GBK 编不出来 → print 直接抛 UnicodeEncodeError，
        # 整轮模型调用就废了（2026-11-19 实测踩到）。强制子进程用 UTF-8。
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"

        # 桥接始终在后台跑：终端窗口只是"看"，关掉它她不停止，只有关面板才停。
        flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        want_console = False
        command = [str(PY), "-u", "-m", "feiyu.bridge", "--wechat", "--live"]
        # 主动性不在这里开关：她说多久醒一次、要不要说，主人在口令菜单里调
        command.append("--proactive")
        command += ["--log-file", str(LOG_DIR / "bridge-live.log")]

        self.proc = subprocess.Popen(
            command,
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )

        # 面板 = 总开关。把它塞进作业：面板怎么死的都行，桥接一定跟着死
        try:
            from .job import KillOnClose

            if self.job is None:
                self.job = KillOnClose()
            self.job.assign(self.proc.pid)
        except Exception:
            pass
        # 先按上次的偏好开窗，再存（顺序反了会把记忆冲掉，变成永远不开）
        prefs = self._load_prefs()
        self._save_prefs()

        if prefs.get("show_bridge", True):
            self.open_terminal()
        if prefs.get("show_turns", False):
            self.open_turns()
        try:
            PID_FILE.parent.mkdir(parents=True, exist_ok=True)
            PID_FILE.write_text(str(self.proc.pid), "utf-8")
        except Exception:
            pass
        # 2026-12-06 修：这里只刷一次，不排新的定时链（链只在 __init__ 排一条）
        self._refresh_once()

    def pause(self) -> None:
        if not self.running():
            # 2026-12-06 修：顺手清陈旧 pid（面板被杀后留下的，会让「启动」误报）
            self._clear_stale_pid()
            return
        # 两个 pid 都要收：一个是面板拉起的入口（venv 的壳），一个是壳里真正干活的。
        # 面板重开过的话自己那个早没了，只剩 pid 文件里的。
        targets: list[int] = []
        if self.proc is not None and self.proc.poll() is None:
            targets.append(self.proc.pid)
        try:
            old = int(PID_FILE.read_text("utf-8").strip() or 0)
            if old and old not in targets:
                targets.append(old)
        except Exception:
            pass
        for pid in targets:
            try:
                import psutil

                parent = psutil.Process(pid)
                for child in parent.children(recursive=True):
                    try:
                        child.terminate()
                    except Exception:
                        pass
                parent.terminate()
                parent.wait(timeout=5)
            except Exception:
                pass
        try:
            with (LOG_DIR / "bridge-live.log").open("a", encoding="utf-8") as handle:
                handle.write(f"===== GUI 暂停 {datetime.now():%Y-%m-%d %H:%M:%S} =====\n")
        except Exception:
            pass
        self.proc = None
        self.log_handle = None
        try:
            PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        # 2026-12-06 修：pause() 也会被关窗线程调用（非主线程），那里不能碰 Tk。
        # 主线程的定时链会自己刷，不需要在这儿再插一条。
        if threading.current_thread() is threading.main_thread():
            self._refresh_once()

    # ---------- 强制唤醒 ----------

    def force_wake(self) -> None:
        """她睡着时点状态栏就强制叫醒：删掉电源文件等于醒，不必记住口令。"""
        try:
            POWER_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        self._refresh_once()

    # ---------- 面板自己的偏好 ----------

    def _load_prefs(self) -> dict:
        try:
            import json

            return json.loads(PANEL_FILE.read_text("utf-8"))
        except Exception:
            return {}

    def _save_prefs(self) -> None:
        try:
            import json

            PANEL_FILE.parent.mkdir(parents=True, exist_ok=True)
            PANEL_FILE.write_text(
                json.dumps(
                    {"show_bridge": bool(self.term_var.get()), "show_turns": bool(self.turns_var.get())},
                    ensure_ascii=False,
                ),
                "utf-8",
            )
        except Exception:
            pass

    # ---------- 管理口令 ----------

    def _quota(self):
        sys.path.insert(0, str(ROOT))
        from feiyu.quota import Quota

        return Quota(ROOT)

    def edit_quota(self) -> None:
        """看额度、改额度。她知道这里能改——主人说这不碍事。"""
        try:
            quota = self._quota()
            info = quota.report()
            fatigue = quota.fatigue()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("额度", f"读不到额度：{exc}", parent=self.root)
            return
        lines = [
            f"今天：{info['day']}",
            f"  每日额度　{_wan(info['daily'])} token",
            f"  今日已用　{_wan(info['used'])} token",
            f"  结转过来　{_wan(info['carried'])} token",
            f"  红包余额　{_wan(info['bonus'])} token",
            f"  现在剩　　{_wan(info['remaining'])} token",
            f"  疲劳值　　{fatigue['value']}/100（{fatigue['mood']}）",
            "",
            "近几天用量：",
        ]
        history = info.get("history") or {}
        for day in sorted(history)[-7:]:
            lines.append(f"  {day}　{_wan(history[day])}")
        messagebox.showinfo("额度", "\n".join(lines), parent=self.root)

        choice = simpledialog.askstring(
            "改额度",
            "要改哪个？输入 D 改每日额度，T 改总额度（结转+红包的上限），直接回车不改：",
            parent=self.root,
        )
        if not choice:
            return
        choice = choice.strip().upper()
        if choice not in {"D", "T"}:
            return
        current = info["daily"] if choice == "D" else info["cap"]
        value = simpledialog.askinteger(
            f"改{'每日' if choice == 'D' else '总'}额度",
            f"现在是 {current:,} token。新的值（直接写数字，单位 token）：",
            parent=self.root,
            minvalue=0,
        )
        if value is None:
            return
        if choice == "D":
            quota.set_daily(value)
        else:
            quota.set_cap(value)
        self._refresh_once()

    # ---------- 模型 / 接口 ----------
    #
    # 2026-11-28 主人要的：点几下就能换接口、密钥、模型。
    # 写进 data/model.json，桥接启动时生成覆盖层（feiyu/modelconfig.py）。
    # 三个按钮：测试（用新配置发一句）、保存、恢复默认。

    def edit_model(self) -> None:
        try:
            from feiyu import modelconfig
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("模型", f"读不到配置：{exc}", parent=self.root)
            return

        data = modelconfig.load()
        window = tk.Toplevel(self.root)
        window.title("模型 / 接口")
        window.transient(self.root)

        body = tk.Frame(window)
        body.pack(fill="both", expand=True, padx=16, pady=(12, 0))

        fields: dict[str, tk.Entry] = {}
        rows = [
            ("provider", "服务商", "opencode-go / dashscope / deepseek-official"),
            ("baseURL", "接口地址", "留空＝用这个服务商默认的地址"),
            ("model", "模型名", "deepseek-v4.1-flash"),
            ("apiKey", "密钥", "只存在本机 data/model.json 里，不进日志"),
        ]
        picker = None
        for key, label, hint in rows:
            line = tk.Frame(body)
            line.pack(fill="x")
            tk.Label(line, text=label, font=FONT_UI, anchor="w").pack(side="left")
            if key == "model":
                # 模型名做成可编辑的下拉框：既能选，也能直接打字
                tk.Button(
                    line, text="获取模型", width=9, command=lambda: fetch_models()
                ).pack(side="right")
            tk.Label(body, text="", height=0).pack_forget()
            if key == "model":
                entry = ttk.Combobox(body, font=FONT_UI)
                picker = entry
            else:
                entry = tk.Entry(body, font=FONT_UI)
            entry.insert(0, str(data.get(key) or ""))
            entry.pack(fill="x", pady=(2, 0))
            fields[key] = entry
            tk.Label(
                body, text=hint, font=("Microsoft YaHei UI", 8), fg="#888", anchor="w"
            ).pack(fill="x", pady=(1, 8))

        status = tk.Label(
            window,
            text="改完先点「测试」，通了再「保存」；保存后要重启服务才生效。",
            font=FONT_UI,
            fg="#666",
            wraplength=760,
            justify="left",
            anchor="w",
        )
        status.pack(fill="x", padx=16, pady=(4, 6))

        def collect() -> dict:
            return {key: entry.get().strip() for key, entry in fields.items()}

        def show(message: str, color: str = "#666") -> None:
            status.configure(text=message, fg=color)
            window.update_idletasks()

        # 后台线程不碰界面：只把结果塞进这个队列，主线程定时取
        inbox: queue.Queue = queue.Queue()

        def poll() -> None:
            try:
                while True:
                    item = inbox.get_nowait()
                    kind = item[0]
                    if kind == "status":
                        show(item[1], item[2])
                    elif kind == "models":
                        models, note = item[1], item[2]
                        if picker is not None:
                            picker["values"] = models
                            if picker.get().strip() not in models:
                                picker.delete(0, "end")
                                picker.insert(0, models[0])
                        show(f"{note}。下拉里挑一个，或者直接打字也行。", "#070")
            except queue.Empty:
                pass
            except Exception:  # noqa: BLE001
                pass
            try:
                if window.winfo_exists():
                    window.after(120, poll)
            except Exception:  # noqa: BLE001
                pass

        window.after(120, poll)

        def fetch_models() -> None:
            values = collect()
            show("正在问这个接口有哪些模型……")
            window.update()

            def work() -> None:
                try:
                    from feiyu import modellist

                    models, note = modellist.list_models(
                        values.get("provider", ""),
                        values.get("baseURL", ""),
                        values.get("apiKey", ""),
                    )
                except Exception as exc:  # noqa: BLE001
                    window.after(0, lambda: show(f"拿不到：{exc}", "#b00"))
                    return
                if not models:
                    inbox.put(("status", f"没拿到模型：{note}", "#b00"))
                    return
                inbox.put(("models", models, note))

            threading.Thread(target=work, daemon=True).start()

        def do_test() -> None:
            values = collect()
            show("正在用这套配置发一句过去……")
            window.update()

            def work() -> None:
                problem = ""
                reply = ""
                try:
                    from feiyu.runtime import Runtime, RuntimeConfig

                    setup = modelconfig.prepare_test(values)
                    runtime = Runtime(
                        RuntimeConfig(
                            extra_args=("--patch", setup["patch"]) if setup.get("patch") else (),
                            extra_env=dict(setup.get("env") or {}),
                        )
                    )
                    try:
                        reply = str(runtime.run("feiyu-modeltest", "回一个字：好") or "").strip()
                    finally:
                        runtime.close()
                except Exception as exc:  # noqa: BLE001
                    problem = f"{type(exc).__name__}: {exc}"
                if problem:
                    inbox.put(("status", f"不通：{problem[:400]}", "#b00"))
                else:
                    inbox.put(("status", f"通了，模型回了：{reply[:80] or '（空）'}", "#070"))

            threading.Thread(target=work, daemon=True).start()

        def do_save() -> None:
            values = collect()
            if not values["model"]:
                show("模型名不能空。", "#b00")
                return
            try:
                modelconfig.save(**values)
            except Exception as exc:  # noqa: BLE001
                show(f"存不下来：{exc}", "#b00")
                return
            show("存好了。要生效就重启服务（暂停 → 启动）。", "#070")
            self._refresh_once()

        def do_default() -> None:
            if not messagebox.askyesno(
                "恢复默认", "把接口配置恢复成默认那套？密钥也会一起清掉。", parent=window
            ):
                return
            try:
                modelconfig.save(
                    **{key: modelconfig.DEFAULT[key] for key in ("provider", "model", "baseURL", "models")}
                )
                modelconfig.save(apiKey=modelconfig._key_from_credentials())
            except Exception as exc:  # noqa: BLE001
                show(f"恢复失败：{exc}", "#b00")
                return
            fresh = modelconfig.load()
            for key, entry in fields.items():
                entry.delete(0, "end")
                entry.insert(0, str(fresh.get(key) or ""))
            show("恢复成默认了，记得重启服务。", "#070")

        bar = tk.Frame(window)
        bar.pack(fill="x", pady=(0, 14))
        tk.Button(bar, text="测试", width=10, command=do_test).pack(side="left", padx=8, expand=True)
        tk.Button(bar, text="保存", width=10, command=do_save).pack(side="left", padx=8, expand=True)
        tk.Button(bar, text="恢复默认", width=12, command=do_default).pack(side="left", padx=8, expand=True)
        tk.Button(bar, text="关闭", width=10, command=window.destroy).pack(side="left", padx=8, expand=True)

        # 尺寸必须最后定：先量再按钮，按钮会掉到窗口外面（2026-11-30 实测）
        _dpi.fit(window, self.root, min_width=560, min_height=300)

    def send_gift(self, tier: str) -> None:
        try:
            from feiyu.quota import TIERS

            amount = TIERS[tier]["amount"]
            if not messagebox.askyesno(
                f"发{tier}",
                f"给 {tier}：{amount:,} token（永久有效，不参与结转衰减）。\n确定发吗？",
                parent=self.root,
            ):
                return
            result = self._quota().gift(tier)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("红包", f"发不出去：{exc}", parent=self.root)
            return
        if not result.get("ok"):
            messagebox.showerror("红包", str(result.get("error")), parent=self.root)
            return
        messagebox.showinfo(
            "红包",
            f"{tier}已经到她账上了：{amount:,} token。\n现在红包余额 {result['bonus']:,}。",
            parent=self.root,
        )
        self._refresh_once()

    def set_password(self) -> None:
        """设管理口令。只存哈希，明文不落盘、不回显。"""
        from .admin import AdminStore

        first = simpledialog.askstring("设口令", "新的管理口令（至少 4 位）：", show="*", parent=self.root)
        if first is None:
            return
        again = simpledialog.askstring("再输一次", "再输一次：", show="*", parent=self.root)
        if again is None:
            return
        if first != again:
            messagebox.showerror("不一致", "两次不一样，没改。")
            return

        store = AdminStore(ADMIN_FILE)
        try:
            store.set_password(first)
        except ValueError as exc:
            messagebox.showerror("设不了", f"口令太短：{exc}")
            return
        messagebox.showinfo(
            "好了",
            "口令已保存（只存哈希，明文不落盘）。\n\n"
            "用法：私聊里单独发这个口令，她会回一张菜单；"
            "按 7A 是让她睡、再按一次是叫醒。",
        )

    # ---------- 窗口（勾 = 开着的）----------

    def _sweep_tails(self, title: str) -> None:
        """把同一个窗口的漏网进程收掉（上一轮没死干净的那种）。"""
        try:
            import psutil

            for proc in psutil.process_iter(["pid", "cmdline"]):
                cmd = " ".join(proc.info.get("cmdline") or [])
                if "feiyu.tail" in cmd and title in cmd:
                    try:
                        for child in proc.children(recursive=True):
                            child.kill()
                        proc.kill()
                    except Exception:
                        pass
        except Exception:
            pass

    def _open_tail(self, path: Path, title: str) -> subprocess.Popen:
        """开一个只看不动的窗口：它跟文件，不占她的命。"""
        self._sweep_tails(title)
        path.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return subprocess.Popen(
            [str(PY), "-u", "-m", "feiyu.tail", str(path), title],
            cwd=str(ROOT),
            env=env,
            creationflags=subprocess.CREATE_NEW_CONSOLE if hasattr(subprocess, "CREATE_NEW_CONSOLE") else 0,
        )

    def _watch_window(self, proc: subprocess.Popen, kind: str) -> None:
        """窗口一关，这个线程立刻醒——不用面板隔几秒去问一次。

        等的是进程句柄（WaitForSingleObject），不占 CPU、不轮询。
        """
        import threading

        def waiter() -> None:
            try:
                proc.wait()
            except Exception:
                pass
            self._window_events.put((kind, proc))
            try:
                # 主循环在跑的话这一下就够了（立刻生效，不用等下一次刷新）
                self.root.after(0, self._drain_window_events)
            except Exception:
                # 主循环没在跑（比如测试里用 update() 驱动）：事件留在队列里，
                # 下一次刷新会取走。不会丢，也不会变成定时轮询。
                pass

        threading.Thread(target=waiter, daemon=True).start()

    def _drain_window_events(self) -> None:
        while True:
            try:
                kind, proc = self._window_events.get_nowait()
            except Exception:
                return
            self._window_gone(kind, proc)

    def _window_gone(self, kind: str, proc: subprocess.Popen) -> None:
        if kind == "term":
            if self.term_window is not proc:
                return  # 已经换了新的，老的那个不算数
            self.term_window = None
            self.term_var.set(False)
        else:
            self._turn_window_closed()
        try:
            self._save_prefs()
        except Exception:
            pass

    def _kill_window(self, proc: subprocess.Popen | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            import psutil

            parent = psutil.Process(proc.pid)
            for child in parent.children(recursive=True):
                child.terminate()
            parent.terminate()
            try:
                parent.wait(timeout=4)
            except Exception:
                for child in parent.children(recursive=True):
                    child.kill()
                parent.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def toggle_terminal(self) -> None:
        if self.term_var.get():
            self.open_terminal()
        else:
            self.close_terminal()

    def toggle_turns(self) -> None:
        if self.turns_var.get():
            self.open_turns()
        else:
            self.close_turns()

    def open_terminal(self) -> None:
        """看她的运行输出。这只是"看"：关掉它她不停止。"""
        if self.term_window is not None and self.term_window.poll() is None:
            from .console import focus_console

            focus_console("鱼 · 终端")
            self.term_var.set(True)
            return
        self.term_window = self._open_tail(LOG_DIR / "bridge-live.log", "鱼 · 终端")
        self.term_var.set(True)
        # 独立控制台：等它把窗口建出来再挪（6 秒内找不到就算了）
        self._place_console("鱼 · 终端", "terminal", 820, 520)
        self._watch_window(self.term_window, "term")
        self._save_prefs()

    def close_terminal(self) -> None:
        proc, self.term_window = self.term_window, None
        self._kill_window(proc)
        self._sweep_tails("鱼 · 终端")
        self.term_var.set(False)

    def open_turns(self) -> None:
        """提问窗：每轮发给 DeepSeek 的提问 + 它返回的东西。

        以前这个位置是「DSH」，跟的是它自己的运行日志——报错能看，但她吃了什么看不见。
        提问是她真正吃进去的原话，比运行日志有用得多。
        文件不存在也照开：桥接第一轮写进来，窗口里就有了。
        """
        if self.turn_window is not None:
            try:
                if self.turn_window.win.winfo_exists():
                    self.turn_window.win.deiconify()
                    self.turn_window.win.lift()
                    self.turns_var.set(True)
                    return
            except Exception:
                self.turn_window = None
        TURNS_FILE.parent.mkdir(parents=True, exist_ok=True)
        self.turn_window = TurnTerminal(self.root, TURNS_FILE, on_close=self._turn_window_closed)
        self._place_window("turns", self.turn_window.win, 1080, 680)
        self.turns_var.set(True)
        self._save_prefs()

    def close_turns(self) -> None:
        window, self.turn_window = self.turn_window, None
        if window is not None:
            try:
                window.win.destroy()
            except Exception:
                pass
        self.turns_var.set(False)
        self._save_prefs()

    def _turn_window_closed(self) -> None:
        """人点了 ×：勾自己弹回去，别让面板显示「开着」其实没了。"""
        self.turn_window = None
        self.turns_var.set(False)
        try:
            self._save_prefs()
        except Exception:
            pass

    def toggle_memory(self) -> None:
        if self.memory_var.get():
            self.open_memory()
        else:
            self.close_memory()

    def open_memory(self) -> None:
        """记忆窗：她的长期记忆 / 中期记忆 / 记忆库 / 日记本，树状看，只读。"""
        if self.memory_window is not None:
            try:
                if self.memory_window.win.winfo_exists():
                    self.memory_window.win.deiconify()
                    self.memory_window.win.lift()
                    self.memory_var.set(True)
                    return
            except Exception:
                self.memory_window = None
        self.memory_window = MemoryTreeWindow(self.root, on_close=self._memory_window_closed)
        self._place_window("memory", self.memory_window.win, 880, 620)
        self.memory_var.set(True)

    def close_memory(self) -> None:
        window, self.memory_window = self.memory_window, None
        if window is not None:
            try:
                window.close()
            except Exception:
                pass
        self.memory_var.set(False)

    def _memory_window_closed(self) -> None:
        """人点了 ×：勾自己弹回去（跟终端/提问一样，不用轮询）。"""
        self.memory_window = None
        self.memory_var.set(False)

    def _busy_line(self) -> str:
        """她这轮在回谁、几条（桥接写的 data\\busy.json）。读不到就说没有。"""
        import json

        try:
            # 2026-12-06 修：写死盘符换个安装位置就读不到她「正在回谁」
            path = ROOT / "data" / "busy.json"
            data = json.loads(path.read_text("utf-8"))
        except Exception:
            return ""
        chat = str(data.get("chat") or "")
        since = float(data.get("since") or 0)
        if not chat or not since:
            return ""
        # 十分钟还没写完，多半是进程没了留下的旧文件，别一直挂着「正在回话」
        if time.time() - since > 600:
            return ""
        batch = int(data.get("batch") or 0)
        took = int(time.time() - since)
        return f"{chat}（{batch} 条，{took}s）"

    def stats(self) -> tuple[str, str]:
        if not DB.exists():
            return "还没有数据", ""
        try:
            conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
            try:
                pending = conn.execute("SELECT COUNT(*) FROM inbox WHERE status='pending'").fetchone()[0]
                failed = conn.execute("SELECT COUNT(*) FROM inbox WHERE status='failed'").fetchone()[0]
                sent = conn.execute("SELECT COUNT(*) FROM outbox WHERE status='sent'").fetchone()[0]
                row = conn.execute(
                    "SELECT text FROM outbox WHERE status='sent' ORDER BY out_id DESC LIMIT 1"
                ).fetchone()
            finally:
                conn.close()
        except Exception:
            return "", ""

        cost = ""
        tired_text = ""
        try:
            sys.path.insert(0, str(ROOT))
            from feiyu.quota import Quota

            quota = Quota(ROOT)
            left = quota.remaining()
            used = quota.used_today()
            cost = f"额度 剩 {_wan(left)} / 日 {_wan(quota.daily)} · 今日用 {_wan(used)}"
            info = quota.fatigue()
            if isinstance(info, dict):
                tired_text = f"疲惫值 {int(info.get('value') or 0)}%（{info.get('mood') or ''}）".replace(
                    "（）", ""
                )
            else:
                tired_text = f"疲惫值 {int(float(info))}%"
        except Exception:
            pass

        # 今日已回：只数今天发出去的
        midnight = int(
            time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d")) * 1000
        )
        try:
            conn_today = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
            try:
                sent_today = conn_today.execute(
                    "SELECT COUNT(*) FROM outbox WHERE status='sent' AND created_at >= ?",
                    (midnight,),
                ).fetchone()[0]
            finally:
                conn_today.close()
        except Exception:
            sent_today = sent

        detail = f"今日已回 {sent_today} ｜ 失败 {failed}"
        if tired_text:
            detail += f" ｜ {tired_text}"
        busy = self._busy_line()
        if busy:
            detail = f"正在回话 · {busy}　" + detail
        # 不截成一小截：面板会自己换行，能看到她上一句整段话
        last = (row[0][:120] + ("…" if len(row[0]) > 120 else "")) if row else ""
        self._quota_line = cost
        return detail, last

    def refresh(self) -> None:
        """手动刷一次界面（不排定时链）。

        2026-12-06 修：以前这里末尾无条件 after(REFRESH_MS, self.refresh)，
        而启动/暂停/叫醒/改额度/发红包/关窗都直接调它——每按一次按钮就多一条
        永不取消的链。现在排链只在 _refresh_loop 里，而它只在 __init__ 种一次。
        """
        self._refresh_once()

    def _refresh_loop(self) -> None:
        """主线程唯一的刷新定时链：刷一次，排下一次。

        2026-12-06 修：把「排下一次」从 refresh() 里拿出来，只在这里续链，
        保证不管按钮怎么点，主线程始终只有这一条 after 链。
        """
        if getattr(self, "_closing", False):
            return  # 关窗后不再续链
        try:
            self._refresh_once()
        except Exception:  # noqa: BLE001
            # 一次刷新失败（某次读库/读文件抛了）不能把整条链断掉——
            # 断了面板就永远停在旧状态，看着像卡死，只有关掉重开。
            pass
        finally:
            if not getattr(self, "_closing", False):
                self.root.after(REFRESH_MS, self._refresh_loop)

    def _refresh_once(self) -> None:
        """刷一次界面，不排下一条定时链。"""
        self._drain_window_events()
        crashed = None
        if self.proc is not None and self.proc.poll() is not None:
            crashed = self.proc.returncode
            self.proc = None
            try:
                PID_FILE.unlink(missing_ok=True)
            except Exception:
                pass

        # 她的电源状态跟进程是否在跑无关，永远先看它
        power = None
        try:
            sys.path.insert(0, str(ROOT))
            from feiyu.power import PowerStore

            power = PowerStore(POWER_FILE).get()
        except Exception:
            pass
        asleep = bool(power is not None and power.asleep)
        minutes = int(power.slept_minutes) if asleep else 0

        alive = self.running()
        if not alive:
            # 2026-12-06 修：顺手清陈旧 pid（PID 被复用给别的进程时，留着只会
            # 让「启动」误报「已在跑」，而「暂停」按钮又是灰的）
            self._clear_stale_pid()
        if alive:
            if asleep:
                # 睡着时才这么写，并且点它就能强制叫醒——忘了口令的兜底
                self.status.config(text=f"睡着（{minutes} 分钟）· 点这里叫醒", fg="#5a4a9f", cursor="hand2")
            else:
                self.status.config(text="运行中", fg="#1a7f37", cursor="")
            self.btn_start.config(state="disabled")
            self.btn_pause.config(state="normal")
        elif crashed is not None:
            text = f"已退出（code {crashed}）" + ("·她睡着（点这里叫醒）" if asleep else "")
            self.status.config(text=text, fg="#b54708", cursor="hand2" if asleep else "")
            self.btn_start.config(state="normal")
            self.btn_pause.config(state="disabled")
        else:
            text = "已暂停" + ("·她睡着（点这里叫醒）" if asleep else "")
            self.status.config(text=text, fg="#b54708", cursor="hand2" if asleep else "")
            self.btn_start.config(state="normal")
            self.btn_pause.config(state="disabled")

        detail, last = self.stats()
        if crashed is not None:
            detail += "｜点「终端」看原因"
        self.detail.config(text=detail or " ")
        self.quota_line.config(text=getattr(self, "_quota_line", "") or " ")
        self.last_line.config(text=f"刚才她回：{last}" if last else " ")

        # 这几行字长短会变：变长了就补高窗口，别让下面「窗口」那排勾被压扁
        self._fit_window(grow_only=True)

    def on_close(self) -> None:
        # 总开关：关掉面板 = 她和她的窗口全停。不弹框问，省得像在跟人商量。
        #
        # 为什么要绕这么一圈：以前这些事都在界面线程上做，桥接那边只要有个调用卡住
        # （搬运工往返能卡到几十秒、DSH 收尾也可能慢），窗口就整个冻住——他按了关闭，
        # 界面不动，也不知道到底退没退。现在窗口先消失，收尾扔到后台线程，
        # 四秒还没收干净就直接退进程：不留一个看不见的窗口在后台转。
        if getattr(self, "_closing", False):
            return  # 连点关闭不重复走
        self._closing = True
        # 盖着黑屏时关面板：先把那层收掉，否则它会顶在最上层，看着像没退
        try:
            self.end_blackout()
        except Exception:
            pass
        self._closed = threading.Event()
        try:
            self.root.withdraw()  # 先让窗口没了，别让人对着冻住的界面等
        except Exception:
            pass

        def work() -> None:
            try:
                # 2026-12-06 修：登录中关面板，powershell 和它开的 Edge 会一直留到
                # 脚本超时（最长 420 秒），结束时还替已经退出的面板叫 pin_resume
                # （弹没人点的 UAC）。先掐进程；pin_resume 要过提权搬运工（最长等
                # 120 秒），扔自己的后台线程，别拖住四秒收尾。
                self._douyin_stop_procs()
                threading.Thread(
                    target=self._douyin_pin_resume, daemon=True, name="douyin-pin-exit"
                ).start()
            except Exception:
                pass
            try:
                self.pause()
            except Exception:
                pass
            try:
                self._stop_helper()
            except Exception:
                pass
            try:
                if self.job is not None:
                    self.job.close()
            except Exception:
                pass
            self._closed.set()

        threading.Thread(target=work, daemon=True, name="_shutdown").start()
        self._close_deadline = time.monotonic() + 4.0
        self._poll_close()

    def _poll_close(self) -> None:
        """等后台收尾，但最多四秒。收不干净就直接退，绝不让窗口僵在那儿。"""
        done = self._closed.is_set()
        if not done and time.monotonic() < self._close_deadline:
            try:
                self.root.after(80, self._poll_close)
                return
            except Exception:
                pass
        for step in (self.close_terminal, self.close_turns):
            try:
                step()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass
        if not done:
            # 还有线程卡在搬运工/DSH 上：直接退，不跟它磨
            try:
                from . import bridge as _bridge_mod  # noqa: F401
            except Exception:
                pass
            os._exit(0)

    def _stop_helper(self) -> None:
        """把搬运工也叫停。

        桥接正常退出时会自己收它，但桥接要是崩了/被强杀，那个提权进程会留下——
        它带着 UIA/OCR 在点鼠标键盘，表现就是「面板关了，微信还在抢电脑」。
        这里再补一刀：连它的 quit 端口说话；连不上就算了，不纠缠。
        """
        try:
            from .transport import WeChatHelperTransport

            port = int(os.environ.get("FEIYU_HELPER_PORT") or 51999)
            # spawn=False：这里只是叫它退，连不上就算了。
            # 以前默认会「连不上就拉起一个」——退出时反而弹一个 UAC 授权框，
            # 没人点，窗口就卡在那儿，看起来就是「关不掉」。
            transport = WeChatHelperTransport(port=port, spawn=False)
            try:
                transport.stop_helper()
            finally:
                transport.close()
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()


def main() -> int:
    import time

    from .single import PANEL_TITLE, SingleInstance, focus_existing, window_responsive

    # 先报身份：任务栏按 AppUserModelID 分组，不报的话它认为这是 pythonw.exe 的窗口，
    # 图标就一直沿用 python 的羽毛，跟窗口自己贴的那张没关系。
    set_app_id()

    # 双击三下就开三个窗口，每个都想当主人——先拿锁，拿不到就把已经开着的拎出来。
    guard = SingleInstance()
    if not guard.acquire():
        # 锁在别人手里，先分清是"真开着一个"还是"上一个正在收尾"。
        if window_responsive(PANEL_TITLE):
            focus_existing(PANEL_TITLE)
            return 0
        # 窗口没了、锁还在：上一个面板正在关（停桥接、叫停搬运工、等线程，
        # 实测 4~9 秒）。以前这里直接退出，人看到的就是「双击没反应」。
        # 等它放手，再自己开一个。
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            time.sleep(0.25)
            if guard.acquire():
                break
            if window_responsive(PANEL_TITLE):
                focus_existing(PANEL_TITLE)
                return 0
        if guard.already_running:
            from tkinter import messagebox

            messagebox.showinfo("已经在跑", "鱼的控制面板已经开着，去任务栏找一下。")
            return 0
    try:
        panel = Panel()
        # 开面板 = 合上总开关，直接开始干活，不弹框问。
        if not panel.running():
            panel.start()
        panel.run()
    finally:
        guard.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
