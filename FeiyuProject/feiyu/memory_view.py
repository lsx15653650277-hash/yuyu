r"""记忆窗：她记得什么、哪条快被忘掉、哪几条已经被压成了标题。

为什么要有它：
  记忆库平时只在命令行里看得见（python -m feiyu.memory_audit）。主人想知道
  「她还记着我什么」，就得开终端、翻日志。这个窗挂在面板上，勾一下就能看。

三条不许破的规矩：
  1. 只读。库是她的进程正在写的活库，这里用 mode=ro 打开、查完立刻关连接，
     不持锁、不写一个字节，也不给任何「删/降/改」的按钮——它是一面镜子。
  2. 不另算一套。级别、活跃分、会不会降级全来自 forgetting.plan() 和
     memory_audit.collect()；这里只做「把数字翻成人话」，一个公式都不重写。
  3. 不卡界面。读库在后台线程，读完用 after() 回主线程画（34 条时看不出，
     按 5000 条设计）。

逻辑函数都放在类外面：测试要能单独 import 它们，不必开窗口。
"""

from __future__ import annotations

from .home import home, project

import json
import queue
import re
import sqlite3
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from tkinter import ttk

from . import forgetting, memory_audit

ROOT = Path(project())
MEMORY_DIR = ROOT / "data" / "memory"
DB_PATH = MEMORY_DIR / "feiyu.db"
# 窗口上次的位置记在这里；文件坏了就当没记住，绝不因此打不开窗
STATE_FILE = ROOT / "data" / "ui-memory.json"

# 级别中文跟体检用的是同一张表：两处写不一样，主人一对照就露馅了
LEVEL_NAMES = dict(memory_audit.LEVEL_NAMES)
LEVEL_UNKNOWN = "未知"
LEVEL_CHOICES = ("全部", "详细", "摘要", "标题", "墓碑")

KIND_LABELS = {
    "fact": "事实",
    "preference": "偏好",
    "event": "事件",
    "opinion": "看法",
    "summary": "概括",
    "promise": "约定",
}
SOURCE_LABELS = {
    "remember": "记下",
    "owner": "主人",
    "tidy": "整理",
    "system": "系统",
    "self": "她自己",
}

PLACEHOLDER = "点上面任意一行，看她的原话和判定。"
CLIP_LIMIT = 40  # 表格里一行最多这么多字，再多就截（中文按字符算）
ELLIPSIS = "…"
FOCUS_GAP = 5.0  # 窗口获得焦点时的自动刷新，最少隔这么久
POLL_MS = 120  # 后台读完以后，主线程多久来看一眼
SAVE_DELAY_MS = 600  # 拖窗口停手这么久才记位置，免得一路写盘
SEARCH_DELAY_MS = 220  # 打字停手才筛选，不然每敲一个字都重排一遍

VERDICT_COLORS = {
    "pinned": "#1a7f37",  # 绿：钉住，永不降级
    "bad": "#c0392b",  # 红：这一轮就要降
    "warn": "#b54708",  # 橙：快撑不住了
    "quiet": "#555555",  # 灰：稳定
}


class MemoryViewError(Exception):
    """读不了库时抛这个：消息本身就能直接给人看，不带 traceback。"""


@dataclass
class MemoryRow:
    """一条记忆在界面上的样子。

    字段名字照着 forgetting.plan() / activation() 的用法起：它们只认
    .text / .level / .importance / .metadata / .valid_until / .created_at，
    所以这里可以直接交给 plan()，不必自己再算一遍活跃度。
    """

    memory_id: str
    essence: str
    content: str
    kind: str = "fact"
    subject: str = "owner"
    importance: float = 0.5
    level: int = 3
    source: str = ""
    valid_until: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    access_count: int = 0
    last_accessed_at: str | None = None
    pinned: bool = False
    metadata: dict = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.content or self.essence or ""


class _RowSource:
    """给 forgetting.plan() 用的只读壳：它只要一个 .all()，不会写任何东西。"""

    def __init__(self, rows: list[MemoryRow]) -> None:
        self._rows = rows

    def all(self, **_kwargs) -> list[MemoryRow]:
        return self._rows


# ---------------------------------------------------------------- 纯逻辑（测试直接调）


def level_name(level) -> str:
    """3 → 详细、0 → 墓碑。认不出来的值不许崩，也不许显示成数字。"""
    try:
        value = int(level)
    except (TypeError, ValueError):
        return LEVEL_UNKNOWN
    return LEVEL_NAMES.get(value, LEVEL_UNKNOWN)


def clip(text, limit: int = CLIP_LIMIT) -> str:
    """超过 limit 个字就截断加省略号。中文一个字算一个，不按字节。"""
    clean = str(text or "").strip().replace("\r", "").replace("\n", " ")
    if len(clean) <= limit:
        return clean
    return clean[:limit] + ELLIPSIS


def fmt_num(value, empty: str = "—") -> str:
    """0.9 不要写成 0.90，0.85 也别被抹成 0.9。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return empty
    return f"{number:.2f}".rstrip("0").rstrip(".")


def score_tone(score, threshold: float = forgetting.THRESHOLD) -> str:
    """活跃分怎么染色：低于阈值是红色（真要被忘了），负数是灰色，其他不染。

    为什么负数单独一档：负分说明「很久没被想起」但还没到线，看一眼心里有数，
    红成一片反而分不出轻重。
    """
    if score is None:
        return ""
    try:
        value = float(score)
    except (TypeError, ValueError):
        return ""
    if value < float(threshold):
        return "cold"
    if value < 0:
        return "neg"
    return ""


def verdict(level, score, streak, need, pinned) -> tuple[str, str]:
    """一句话判定 + 颜色档（pinned / bad / warn / quiet）。

    顺序有讲究：钉住优先（钉住的连遗忘引擎都跳过），然后是墓碑，
    再才是「这一轮就降」和「快撑不住」。
    """
    if pinned:
        return "钉住，永不降级", "pinned"
    try:
        current = int(level)
    except (TypeError, ValueError):
        current = 3
    if current <= 0:
        return "已经是墓碑，想不起来了", "quiet"
    try:
        gap = int(need) - int(streak)
    except (TypeError, ValueError):
        gap = 0
    if gap <= 0:
        return "这一轮会降级", "bad"
    try:
        counted = int(streak)
    except (TypeError, ValueError):
        counted = 0
    if counted > 0:
        return f"还差 {gap} 次判定就要降级", "warn"
    return "稳定", "quiet"


def _parse_iso(value) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        # 老记录有的不带时区，按 UTC 算（库里存的就是 UTC），别当成本地时间
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def format_time(value) -> str:
    """表格里的「最后想起」：MM-DD HH:MM；从来没被想起过就写「从没」。"""
    stamp = value if isinstance(value, datetime) else _parse_iso(value)
    if stamp is None:
        return "从没"
    return stamp.astimezone().strftime("%m-%d %H:%M")


def format_day(value) -> str:
    stamp = value if isinstance(value, datetime) else _parse_iso(value)
    if stamp is None:
        return "—"
    return stamp.astimezone().strftime("%Y-%m-%d %H:%M")


def last_moment(row: MemoryRow) -> datetime | None:
    """最近一次真被想起：只认 last_accessed_at。

    为什么不拿 metadata 里的 access_times 兜底：那条时间线第一条是「写进来」的时刻，
    从没被想起过的记忆也有一条，显示成「最后想起」会骗人。空着就写「从没」。
    """
    return _parse_iso(row.last_accessed_at)


def ago_text(stamp, now: float | None = None) -> str:
    if stamp is None:
        return "刚刚"
    gap = max(0.0, (now if now is not None else time.monotonic()) - float(stamp))
    if gap < 60:
        return "刚刚"
    if gap < 3600:
        return f"{int(gap // 60)} 分钟前"
    return f"{int(gap // 3600)} 小时前"


def visible_rows(
    rows: list[MemoryRow],
    query: str = "",
    level_label: str = "全部",
    only_pinned: bool = False,
) -> list[MemoryRow]:
    """按搜索词/级别/只看钉住筛一遍。纯函数，窗口和测试都走它。"""
    needle = (query or "").strip().lower()
    wanted: int | None = None
    if level_label and level_label != "全部":
        for value, name in LEVEL_NAMES.items():
            if name == level_label:
                wanted = int(value)
                break
        else:
            # 下拉里出现了没见过的级别名：宁可全显示，也不要一片空白
            wanted = None
    picked: list[MemoryRow] = []
    for row in rows:
        if only_pinned and not row.pinned:
            continue
        if wanted is not None:
            try:
                if int(row.level) != wanted:
                    continue
            except (TypeError, ValueError):
                continue
        if needle:
            haystack = f"{row.essence} {row.content}".lower()
            if needle not in haystack:
                continue
        picked.append(row)
    return picked


def summary_lines(
    report: dict | None,
    pinned: int,
    loaded_at: float | None = None,
    now: float | None = None,
) -> tuple[str, str]:
    """顶部两行摘要。数字全来自 memory_audit.collect()，这里只负责拼句子。"""
    if not report:
        return "记忆 — 条　读不到记忆库", "刷新失败，先把库找回来"

    levels = report.get("by_level") or {}
    total = report.get("total_all")
    if total is None:
        total = report.get("total_alive") or 0
    first = (
        f"记忆 {total} 条　"
        f"详细 {levels.get('详细', 0)} · 摘要 {levels.get('摘要', 0)} · "
        f"标题 {levels.get('标题', 0)} · 墓碑 {levels.get('墓碑', 0)}"
        f"　｜　钉住 {pinned}"
    )

    demote = len(report.get("demote_now") or [])
    head = f"这一轮会降 {demote} 条" if demote else "无人会被降级"
    near = len(report.get("near_demote") or [])
    context = (report.get("tidy") or {}).get("context_pct")
    context_text = f"上下文 {context}%" if context is not None else "上下文 —"
    second = f"{head}　｜　快撑不住 {near} 条　｜　{context_text}　｜　刷新 {ago_text(loaded_at, now)}"
    return first, second


# ---------------------------------------------------------------- 读库（只读）


_SELECT = """
    SELECT thought_id, essence, content, source, access_count, last_accessed_at,
           created_at, updated_at, valid_until, metadata_json, pinned
    FROM thought
    ORDER BY created_at, thought_id
"""


def _load_meta(raw) -> dict:
    try:
        meta = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def read_rows(db_path=None) -> list[MemoryRow]:
    """只读打开库，读完立刻关连接。

    库同时被她的进程写着，所以：mode=ro、超时给两秒、错误翻成人话。
    这里绝不建库、绝不改表——文件不在了就直接报「读不到」。
    """
    path = Path(db_path) if db_path else DB_PATH
    if not path.is_file():
        raise MemoryViewError(f"读不到记忆库：找不到文件 {path}")

    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error as exc:
        raise MemoryViewError(f"读不到记忆库：{exc}") from None

    try:
        conn.row_factory = sqlite3.Row
        records = conn.execute(_SELECT).fetchall()
    except sqlite3.Error as exc:
        # 被她的进程锁着、文件被临时改名、schema 不对——都从这里出去，不带 traceback
        raise MemoryViewError(f"读不到记忆库：{exc}") from None
    finally:
        conn.close()

    rows: list[MemoryRow] = []
    for record in records:
        meta = _load_meta(record["metadata_json"])
        try:
            importance = float(meta.get("importance", 0.5))
        except (TypeError, ValueError):
            importance = 0.5
        try:
            level = int(meta.get("level", 3))
        except (TypeError, ValueError):
            level = 3  # 老记录没有 level，就是最详细那一级
        try:
            pinned_column = bool(int(record["pinned"] or 0))
        except (TypeError, ValueError):
            pinned_column = False
        rows.append(
            MemoryRow(
                memory_id=str(record["thought_id"]),
                essence=str(record["essence"] or ""),
                content=str(record["content"] or ""),
                kind=str(meta.get("kind", "fact")),
                subject=str(meta.get("subject", "owner")),
                importance=importance,
                level=level,
                source=str(record["source"] or ""),
                valid_until=record["valid_until"],
                created_at=record["created_at"],
                updated_at=record["updated_at"],
                access_count=int(record["access_count"] or 0),
                last_accessed_at=record["last_accessed_at"],
                # 钉住的写法有两处：她自己的 pin() 只写 metadata，表里的 pinned 列一直是 0。
                # 两处都认，不然明明是钉住的技能记忆，界面上会显示成「稳定」，主人会误会。
                pinned=bool(meta.get("pinned")) or pinned_column,
                metadata=meta,
            )
        )
    return rows


def load_snapshot(db_path=None, now_ms: float | None = None) -> dict:
    """读一次完整快照：条目 + 每条的活跃分 + 体检摘要。

    特别注意：库文件不在时**不**再去开 MemoryService——它会在空目录里新建一个库，
    那就变成了写操作。返回的字典永远不带异常，窗口和测试都按这一条走。
    """
    moment = now_ms if now_ms is not None else time.time() * 1000.0
    path = Path(db_path) if db_path else DB_PATH
    snapshot: dict = {"rows": [], "plans": {}, "report": None, "error": ""}

    try:
        snapshot["rows"] = read_rows(path)
    except MemoryViewError as exc:
        snapshot["error"] = str(exc)
        return snapshot
    except Exception as exc:  # noqa: BLE001 - 界面不许因为读库崩
        snapshot["error"] = f"读不到记忆库：{exc}"
        return snapshot

    try:
        # 2026-12-06 修：collect 不再自己开库，直接吃上面用 mode=ro 读好的行。
        # 原来它内部 open_service() 会在活库上开第二个可写 store，撞 database is locked。
        snapshot["report"] = memory_audit.collect(
            memory_dir=path.parent, now_ms=moment, rows=snapshot["rows"]
        )
    except Exception as exc:  # noqa: BLE001
        snapshot["error"] = f"读不到记忆库：{exc}"

    try:
        plans = forgetting.plan(_RowSource(snapshot["rows"]), now_ms=moment)
    except Exception:  # noqa: BLE001 - 算分失败也不能让表空着
        plans = []
    snapshot["plans"] = {str(row.get("memory_id")): row for row in plans}
    return snapshot


# ---------------------------------------------------------------- 窗口


class MemoryWindow:
    """鱼 · 记忆：上面两行摘要，中间一张表，下面那条的原文和判定。

    行为跟「终端」「提问」一样：勾上弹出来，点 × 自动弹回勾，面板关了它跟着没。
    """

    def __init__(self, master, on_close=None, db_path=None, state_file=None) -> None:
        self.db_path = Path(db_path) if db_path else DB_PATH
        self.state_file = Path(state_file) if state_file else STATE_FILE
        self.on_close = on_close

        self._rows: list[MemoryRow] = []
        self._plans: dict = {}
        self._report: dict | None = None
        self._error = ""
        self._loaded_at: float | None = None
        self._loading = False
        self._loading_since = 0.0
        self._results: queue.Queue = queue.Queue()
        self._closed = False
        self._populating = False
        self._search_job = None
        self._save_job = None

        # 字号、图标都借面板那套：两个窗放一起得像一家的
        try:
            from .gui import FONT_UI, set_window_icon
        except Exception:  # noqa: BLE001 - 单独跑窗口时也不能因此开不起来
            FONT_UI = ("Microsoft YaHei UI", 9)
            set_window_icon = None

        self.font = FONT_UI
        self.win = tk.Toplevel(master)
        if set_window_icon is not None:
            try:
                set_window_icon(self.win)  # 不贴的话任务栏是 python 的羽毛
            except Exception:  # noqa: BLE001
                pass
        self.win.title("鱼 · 记忆")
        # 尺寸按「逻辑点」算：这台机器是 200% 缩放，Tk 里 1 点就是 2.67 个像素，
        # 照死写 760x560 的话窗口只有半个巴掌大、字挤成一团。所以拿 96 DPI 的
        # scaling（1.3333）当 100% 的基准，窗口跟字号一起放大。
        self.ui_scale = self._dpi_scale()
        self.win.geometry(
            self._remembered_geometry() or f"{int(760 * self.ui_scale)}x{int(560 * self.ui_scale)}"
        )
        self.win.minsize(int(560 * self.ui_scale), int(420 * self.ui_scale))
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.bind("<FocusIn>", self._on_focus)
        self.win.bind("<Configure>", self._on_configure)
        self.win.columnconfigure(0, weight=1)
        self.win.rowconfigure(3, weight=1)

        self._build_head()
        self._build_filters()
        self._build_body()

        self.refresh(forced=True)

    # ---------- 画界面 ----------

    def _build_head(self) -> None:
        head = tk.Frame(self.win, padx=10, pady=6)
        head.grid(row=0, column=0, sticky="ew")
        self.line1 = tk.Label(head, text="正在读记忆…", font=self.font, anchor="w", justify="left")
        self.line1.pack(fill="x")
        self.line2 = tk.Label(head, text="", font=self.font, fg="#555555", anchor="w", justify="left")
        self.line2.pack(fill="x")

    def _build_filters(self) -> None:
        bar = tk.Frame(self.win, padx=10, pady=4)
        bar.grid(row=1, column=0, sticky="ew")

        tk.Label(bar, text="搜索", font=self.font).pack(side="left")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_args: self._schedule_filter())
        tk.Entry(bar, textvariable=self.search_var, width=18, font=self.font).pack(
            side="left", padx=(4, 12)
        )

        tk.Label(bar, text="级别", font=self.font).pack(side="left")
        self.level_var = tk.StringVar(value="全部")
        self.level_combo = ttk.Combobox(
            bar,
            state="readonly",
            width=6,
            font=self.font,
            values=list(LEVEL_CHOICES),
            textvariable=self.level_var,
        )
        self.level_combo.pack(side="left", padx=(4, 12))
        # 用 trace 而不是 <<ComboboxSelected>>：下拉是点出来的，但代码里改值也要跟着筛
        self.level_var.trace_add("write", lambda *_args: self._fill_table())

        self.pin_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            bar, text="只看钉住", variable=self.pin_var, command=self._fill_table, font=self.font
        ).pack(side="left", padx=(0, 12))

        tk.Button(bar, text="刷新", width=6, font=self.font, command=lambda: self.refresh(forced=True)).pack(
            side="left"
        )

        # 出错/空库都写在这条上：窗口照常开着，只是先告诉你为什么没东西
        self.note = tk.Label(bar, text="", font=self.font, fg="#b54708", anchor="w")
        self.note.pack(side="left", padx=8, fill="x", expand=True)

    def _build_body(self) -> None:
        self.panes = tk.PanedWindow(
            self.win, orient="vertical", sashwidth=6, sashrelief="flat", bd=0, background="#d9d9d9"
        )
        self.panes.grid(row=3, column=0, sticky="nsew", padx=10, pady=(2, 10))

        table = tk.Frame(self.panes)
        self.panes.add(table, stretch="always", minsize=int(140 * self.ui_scale))

        detail = tk.Frame(self.panes)
        self.panes.add(detail, stretch="never", minsize=int(150 * self.ui_scale))
        self._table_pane = table
        self._detail_pane = detail
        self._last_size = (0, 0)

        style = ttk.Style(self.win)
        # 行高按字的实际高矮算：写死 22 在 200% 缩放下会压成一行叠一行
        self.ui_font = tkfont.Font(root=self.win, font=self.font)
        line_height = int(self.ui_font.metrics("linespace") or 16)
        style.configure("Memory.Treeview", font=self.font, rowheight=line_height + max(6, line_height // 4))
        style.configure("Memory.Treeview.Heading", font=self.font)

        columns = ("level", "text", "importance", "score", "streak", "last")
        # 宽度也是逻辑点：100% 时正好是任务书那组（58/420/62/62/50/108 里留了点余量给竖向滚动条）
        headings = {
            "level": ("级别", 38, "center", False),
            "text": ("内容", 420, "w", True),
            "importance": ("重要度", 48, "center", False),
            "score": ("活跃", 40, "center", False),
            "streak": ("连续", 34, "center", False),
            "last": ("最后想起", 76, "center", False),
        }
        self.tree = ttk.Treeview(
            table,
            columns=columns,
            show="headings",
            style="Memory.Treeview",
            selectmode="browse",
        )
        for key, (title, width, anchor, stretch) in headings.items():
            self.tree.heading(key, text=title, anchor=anchor)
            self.tree.column(
                key,
                width=int(width * self.ui_scale),
                minwidth=int(40 * self.ui_scale),
                anchor=anchor,
                stretch=stretch,
            )

        # 负数灰、低于阈值红；颜色只加在字上，不整行铺底色，看久了不闹
        self.tree.tag_configure("neg", foreground="#777777")
        self.tree.tag_configure("cold", foreground="#c0392b")

        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.show_detail)

        self.verdict = tk.Label(
            detail,
            text="点一行看她的原话",
            font=(self.font[0], 10, "bold"),
            fg="#555555",
            anchor="w",
        )
        self.verdict.pack(fill="x", padx=8, pady=(8, 0))

        self.meta = tk.Label(detail, text="", font=self.font, fg="#555555", anchor="w", justify="left")
        self.meta.pack(fill="x", padx=8, pady=(2, 4))

        body = tk.Frame(detail)
        body.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.body = tk.Text(
            body,
            height=6,
            font=self.font,
            wrap="word",
            relief="solid",
            borderwidth=1,
            padx=6,
            pady=4,
            state="disabled",
        )
        body_scroll = ttk.Scrollbar(body, orient="vertical", command=self.body.yview)
        self.body.configure(yscrollcommand=body_scroll.set)
        body_scroll.pack(side="right", fill="y")
        self.body.pack(side="left", fill="both", expand=True)
        self.body.tag_configure("hint", foreground="#999999")
        self._set_placeholder()

    # ---------- 位置记忆 ----------

    _GEOMETRY = re.compile(r"\d+x\d+(\+-?\d+\+-?\d+)?")

    def _dpi_scale(self) -> float:
        """屏幕缩放比例（100% = 1.0）。Tk 在 96 DPI 下 scaling 是 1.3333（1 点 = 1.33 像素）。"""
        try:
            scaling = float(self.win.tk.call("tk", "scaling"))
        except Exception:  # noqa: BLE001 - 量不出来就当 100%，总比开不出来强
            return 1.0
        return max(1.0, scaling / 1.3333)

    def _remembered_geometry(self) -> str:
        try:
            data = json.loads(self.state_file.read_text("utf-8"))
            geo = str(data.get("geometry") or "")
        except Exception:  # noqa: BLE001 - 文件坏了、没了都当没记住
            return ""
        return geo if self._GEOMETRY.fullmatch(geo) else ""

    def _save_geometry(self) -> None:
        self._save_job = None
        try:
            geo = self.win.geometry()
        except Exception:  # noqa: BLE001
            return
        if not self._GEOMETRY.fullmatch(geo):
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps({"geometry": geo}, ensure_ascii=False), "utf-8")
        except Exception:  # noqa: BLE001 - 记不住位置不算错，别影响看记忆
            pass

    def _on_configure(self, event) -> None:
        if event.widget is not self.win:
            return
        size = (self.win.winfo_width(), self.win.winfo_height())
        if size != self._last_size:
            self._last_size = size
            if getattr(self, "_snap_job", None) is not None:
                try:
                    self.win.after_cancel(self._snap_job)
                except Exception:  # noqa: BLE001
                    pass
            self._snap_job = self.win.after(120, self._snap_rows)
        if self._save_job is not None:
            try:
                self.win.after_cancel(self._save_job)
            except Exception:  # noqa: BLE001
                pass
        self._save_job = self.win.after(SAVE_DELAY_MS, self._save_geometry)

    # ---------- 读数据（后台线程 → after 回主线程）----------

    def refresh(self, *, forced: bool = False) -> None:
        """重新读一遍。forced=True 是主人点「刷新」，绕过 5 秒节流。"""
        try:
            if not self.win.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        if self._loading:
            # 卡住超过十秒（线程被系统掐了之类）就放行，别让刷新按钮再也点不动
            if time.monotonic() - self._loading_since < 10.0:
                return
        if not forced and self._loaded_at is not None and time.monotonic() - self._loaded_at < FOCUS_GAP:
            return

        self._loading = True
        self._loading_since = time.monotonic()
        self._set_note("正在读…")
        threading.Thread(target=self._gather, name="memory-view-read", daemon=True).start()
        self.win.after(POLL_MS, self._poll)

    def _gather(self) -> None:
        try:
            snapshot = load_snapshot(self.db_path, now_ms=time.time() * 1000.0)
        except Exception as exc:  # noqa: BLE001 - load_snapshot 不该抛，这里再兜一层
            snapshot = {"rows": [], "plans": {}, "report": None, "error": f"读不到记忆库：{exc}"}
        self._results.put(snapshot)

    def _poll(self) -> None:
        try:
            if not self.win.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        try:
            snapshot = self._results.get_nowait()
        except queue.Empty:
            self.win.after(POLL_MS, self._poll)
            return
        self._loading = False
        self._apply(snapshot)

    def _apply(self, snapshot: dict) -> None:
        self._rows = list(snapshot.get("rows") or [])
        self._plans = dict(snapshot.get("plans") or {})
        self._report = snapshot.get("report")
        self._error = str(snapshot.get("error") or "")
        self._loaded_at = None if self._error else time.monotonic()

        pinned = sum(1 for row in self._rows if row.pinned)
        first, second = summary_lines(self._report, pinned, self._loaded_at, time.monotonic())
        self.line1.config(text=first)
        self.line2.config(text=second)
        self._fill_table()

    def _set_note(self, text: str) -> None:
        try:
            self.note.config(text=text)
        except Exception:  # noqa: BLE001
            pass

    # ---------- 表格 ----------

    def _schedule_filter(self) -> None:
        if self._search_job is not None:
            try:
                self.win.after_cancel(self._search_job)
            except Exception:  # noqa: BLE001
                pass
        self._search_job = self.win.after(SEARCH_DELAY_MS, self._fill_table)

    def selected_id(self) -> str:
        picked = self.tree.selection()
        return str(picked[0]) if picked else ""

    def _fill_table(self) -> None:
        self._search_job = None
        if not hasattr(self, "tree"):  # 界面还没搭完就被变量 trace 叫到，先不画
            return
        try:
            if not self.win.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return

        keep = self.selected_id()
        shown = visible_rows(
            self._rows,
            self.search_var.get(),
            self.level_var.get(),
            self.pin_var.get(),
        )

        self._populating = True
        self.tree.delete(*self.tree.get_children())
        for row in shown:
            plan = self._plans.get(row.memory_id) or {}
            score = plan.get("score")
            tone = score_tone(score)
            self.tree.insert(
                "",
                "end",
                iid=row.memory_id,
                values=(
                    level_name(row.level),
                    clip(row.essence or row.content),
                    fmt_num(row.importance),
                    "—" if score is None else f"{float(score):.2f}",
                    "—" if not plan else str(plan.get("streak", 0)),
                    format_time(last_moment(row)),
                ),
                tags=(tone,) if tone else (),
            )
        self._populating = False

        if self._error:
            self._set_note(self._error)
        elif not self._rows:
            self._set_note("还没有记忆")
        elif not shown:
            self._set_note("没有符合的，换个搜索词或级别试试")
        else:
            self._set_note("")

        if keep and self.tree.exists(keep):
            self.tree.selection_set(keep)
            self.tree.see(keep)
        else:
            self.show_detail()

    # ---------- 详情 ----------

    def show_detail(self, _event=None) -> None:
        if self._populating:
            return
        memory_id = self.selected_id()
        row = next((item for item in self._rows if item.memory_id == memory_id), None)
        if row is None:
            self.verdict.config(text="点一行看她的原话", fg=VERDICT_COLORS["quiet"])
            self.meta.config(text="")
            self._set_placeholder()
            return

        plan = self._plans.get(row.memory_id) or {}
        score = plan.get("score")
        streak = plan.get("streak")
        if streak is None:
            streak = row.metadata.get("low_streak") or 0
        need = plan.get("need") or forgetting.DEMOTE_STREAKS.get(int(row.level or 3), 30)

        text, tone = verdict(row.level, score, streak, need, row.pinned)
        self.verdict.config(text=text, fg=VERDICT_COLORS.get(tone, VERDICT_COLORS["quiet"]))

        bits = [
            f"类型 {KIND_LABELS.get(row.kind, row.kind or '未知')}",
            f"来源 {SOURCE_LABELS.get(row.source, row.source or '未知')}",
            f"重要度 {fmt_num(row.importance)}",
            f"被想起 {row.access_count} 次",
            f"创建 {format_day(row.created_at)}",
            f"最后想起 {format_time(last_moment(row))}",
        ]
        if row.valid_until:
            bits.append("已失效")
        self.meta.config(text="　｜　".join(bits))

        self._set_body(row.content or row.essence or "（这一条没有正文了）")

    def _set_body(self, text: str) -> None:
        self.body.configure(state="normal")
        self.body.delete("1.0", "end")
        self.body.insert("1.0", text)
        self.body.configure(state="disabled")

    def _set_placeholder(self) -> None:
        """啥都没选的时候，框里也得有话说——空着像坏了。"""
        self.body.configure(state="normal")
        self.body.delete("1.0", "end")
        self.body.insert("1.0", PLACEHOLDER, "hint")
        self.body.configure(state="disabled")

    def _snap_rows(self) -> None:
        """把表格高度对齐到整行。

        Treeview 不这么做，最后一行永远被切掉一半，看着像被人剪了一刀。
        只在窗口大小变了的时候对齐：拖分隔条重算会跟人打架。
        """
        self._snap_job = None
        try:
            if not self.win.winfo_exists():
                return
            self.win.update_idletasks()
            style = ttk.Style(self.win)
            row_h = int(style.lookup("Memory.Treeview", "rowheight") or 22)
            kids = self.tree.get_children()
            head_h = 0
            if kids:
                box = self.tree.bbox(kids[0])
                if box:
                    head_h = int(box[1])
            if head_h <= 0:
                head_h = int(26 * self.ui_scale)
            total = self.panes.winfo_height()
            detail_min = int(150 * self.ui_scale)
            usable = total - detail_min
            if usable <= head_h + row_h:
                return
            rows = max(3, (usable - head_h) // row_h)
            height = head_h + rows * row_h
            if int(self._table_pane.winfo_height()) == height:
                return
            self.panes.sash_place(0, 0, height)
        except Exception:  # noqa: BLE001 - 对齐失败不影响看，别为好看崩窗口
            pass

    # ---------- 焦点 / 关闭 ----------

    def _on_focus(self, _event=None) -> None:
        """窗口被点回来时顺手刷一遍——她的记忆一直在变，别让人看旧数。"""
        try:
            self.win.after(300, lambda: self.refresh())
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        """点 × 关窗：先记住位置，再销毁，最后通知面板把勾弹回去。"""
        if self._closed:
            return
        self._closed = True
        self._save_geometry()
        try:
            self.win.destroy()
        except Exception:  # noqa: BLE001
            pass
        if self.on_close is not None:
            try:
                self.on_close()
            except Exception:  # noqa: BLE001
                pass
