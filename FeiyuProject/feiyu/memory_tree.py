"""鱼 · 记忆树：只读的一棵记忆全景。

为什么要重做：原来的「记忆」窗口是一张表，讲的是「这条记多少分、会不会被想起来」——
那是我调参看的。主人要看的是**她脑子里到底有什么**：长期记忆有哪些、中期记忆在讲什么、
记忆库里存着什么、日记写了几天。

这里只读：
    - 长期记忆   serene\\state\\memories.jsonl（带时间）
    - 中期记忆   FeiyuProject\\data\\context\\midterm.json
    - 记忆库     FeiyuProject\\data\\memory\\feiyu.db（会尽量读，读不到就说明没开）
    - 日记本     serene\\state\\diary\\*.md，按月分组

左边树、右边正文，点节点看内容。
"""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from tkinter import font as tkfont

from .home import PROJECT, SERENE

# ---------- 数据源 ----------

MEMORIES = SERENE / "state" / "memories.jsonl"
MIDTERM = PROJECT / "data" / "context" / "midterm.json"
CORE = PROJECT / "data" / "context" / "core.json"
NOTEBOOK = PROJECT / "data" / "context" / "notebook.jsonl"
DIARY = SERENE / "state" / "diary"
MEMORY_DB = PROJECT / "data" / "memory" / "feiyu.db"


def _stamp(ms: float | int | None) -> str:
    """时间戳 → 2026-11-28 15:04。

    兼容三种：毫秒（现在用的）、秒（老文件）、缺失（返回空串）。
    缺了就返回空串，别硬算成 1970——那看着像数据坏了。
    """
    try:
        raw = float(ms or 0)
    except Exception:  # noqa: BLE001
        return ""
    if raw <= 0:
        return ""
    # 小于 1e11 的是「秒」，乘以一千；再小（比如 1e9 以下）也要兜住
    if raw < 1e11:
        raw *= 1000.0
    try:
        return _dt.datetime.fromtimestamp(raw / 1000.0).strftime("%Y-%m-%d %H:%M")
    except Exception:  # noqa: BLE001
        return ""


def load_memories() -> list[dict]:
    if not MEMORIES.exists():
        return []
    rows = []
    for line in MEMORIES.read_text("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        rows.append(
            {
                "text": str(row.get("text") or ""),
                "when": _stamp(row.get("createdAt") or row.get("updatedAt")),
                "tags": [str(t) for t in (row.get("tags") or [])],
                "kind": str(row.get("kind") or ""),
                "importance": row.get("importance"),
            }
        )
    rows.sort(key=lambda r: r["when"], reverse=True)
    return rows


def load_midterm() -> str:
    if not MIDTERM.exists():
        return ""
    try:
        data = json.loads(MIDTERM.read_text("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return MIDTERM.read_text("utf-8", errors="replace")
    if isinstance(data, dict):
        for key in ("text", "body", "content"):
            if data.get(key):
                return str(data[key])
        return json.dumps(data, ensure_ascii=False, indent=2)
    return str(data)


def load_core() -> list[dict]:
    if not CORE.exists():
        return []
    try:
        data = json.loads(CORE.read_text("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return []
    rows = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if isinstance(row, dict):
            out.append(
                {
                    "text": str(row.get("text") or row.get("content") or ""),
                    "when": _stamp(
                        row.get("at")
                        or row.get("updated_at")
                        or row.get("created_at")
                        or row.get("createdAt")
                    ),
                }
            )
    return out


def load_notebook() -> list[dict]:
    if not NOTEBOOK.exists():
        return []
    out = []
    for line in NOTEBOOK.read_text("utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        out.append({"text": str(row.get("text") or ""), "when": _stamp(row.get("at"))})
    return out


def load_diary() -> dict[str, list[tuple[str, str]]]:
    """按月份分组：{"2026-11": [(日期, 正文), …]}"""
    if not DIARY.exists():
        return {}
    months: dict[str, list[tuple[str, str]]] = {}
    for path in sorted(DIARY.glob("*.md")):
        day = path.stem
        month = day[:7] if len(day) >= 7 else "其他"
        try:
            body = path.read_text("utf-8", errors="replace")
        except OSError:
            continue
        months.setdefault(month, []).append((day, body))
    for key in months:
        months[key].sort(reverse=True)
    return dict(sorted(months.items(), reverse=True))


def load_memory_library() -> list[dict]:
    """记忆库：一条条真记忆（thought 表），带时间和类型。"""
    if not MEMORY_DB.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{MEMORY_DB}?mode=ro", uri=True, timeout=2)
        try:
            rows = list(
                conn.execute(
                    "SELECT essence, content, thought_type, created_at, pinned, access_count "
                    "FROM thought ORDER BY created_at DESC"
                )
            )
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return []

    out = []
    for essence, content, thought_type, created_at, pinned, access_count in rows:
        text_value = str(essence or content or "").strip()
        if not text_value:
            continue
        out.append(
            {
                "text": text_value,
                "full": str(content or essence or ""),
                "when": _iso_to_local(created_at),
                "kind": str(thought_type or ""),
                "pinned": bool(pinned),
                "access": int(access_count or 0),
            }
        )
    return out


def _iso_to_local(value) -> str:
    """2026-11-28T08:33:20.166937+00:00（UTC）→ 本地 2026-11-28 16:33。"""
    if not value:
        return ""
    try:
        stamp = str(value).replace("Z", "+00:00")
        moment = _dt.datetime.fromisoformat(stamp)
        if moment.tzinfo is not None:
            moment = moment.astimezone()
        return moment.strftime("%Y-%m-%d %H:%M")
    except Exception:  # noqa: BLE001
        return str(value)[:16].replace("T", " ")


def load_memory_db() -> tuple[int, str]:
    """记忆库（向量库）：只数条数、给一句说明。读不到也不报错。"""
    if not MEMORY_DB.exists():
        return 0, "记忆库还没建（她还没记过东西）"
    try:
        conn = sqlite3.connect(f"file:{MEMORY_DB}?mode=ro", uri=True, timeout=2)
        try:
            names = [
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            ]
            total = 0
            for name in names:
                try:
                    total += int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
                except Exception:  # noqa: BLE001
                    continue
            return total, f"库里有 {len(names)} 张表"
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        return 0, f"打不开记忆库（{type(exc).__name__}）"


# ---------- 界面 ----------

class MemoryTreeWindow:
    """鱼 · 记忆树。只读，用面板上那个「记忆」按钮打开。"""

    def __init__(self, master, on_close=None) -> None:
        self.on_close = on_close
        try:
            from .gui import FONT_UI, set_window_icon
        except Exception:  # noqa: BLE001
            FONT_UI = ("Microsoft YaHei UI", 9)
            set_window_icon = None

        self.font = FONT_UI
        self.win = tk.Toplevel(master)
        self.win.title("鱼 · 记忆")
        if set_window_icon is not None:
            try:
                set_window_icon(self.win)
            except Exception:  # noqa: BLE001
                pass

        try:
            from . import dpi

            scale = max(1.0, self.win.winfo_fpixels("1i") / 96.0)
        except Exception:  # noqa: BLE001
            scale = 1.0
        self.scale = scale
        self.win.geometry(f"{int(880 * scale)}x{int(620 * scale)}")
        self.win.minsize(int(680 * scale), int(460 * scale))
        self.win.protocol("WM_DELETE_WINDOW", self.close)

        self.win.columnconfigure(0, weight=0, minsize=int(300 * scale))
        self.win.columnconfigure(1, weight=1)
        self.win.rowconfigure(0, weight=1)

        self._build_tree()
        self._build_text()
        self.refresh()

    # ---------- 左：树 ----------

    def _build_tree(self) -> None:
        frame = ttk.Frame(self.win, padding=(8, 8, 4, 8))
        frame.grid(row=0, column=0, sticky="nsew")
        frame.rowconfigure(1, weight=1)
        frame.columnconfigure(0, weight=1)

        head = ttk.Frame(frame)
        head.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        head.columnconfigure(0, weight=1)
        ttk.Label(head, text="她的记忆", font=self.font).grid(row=0, column=0, sticky="w")
        ttk.Button(head, text="刷新", width=6, command=self.refresh).grid(row=0, column=1)

        # 行高必须跟着缩放走，否则 200% 屏上字会叠在一起（只看得到半行）
        style = ttk.Style(self.win)
        try:
            base = tkfont.nametofont("TkDefaultFont")
            size = int(base.cget("size"))
        except Exception:  # noqa: BLE001
            size = 9
        row_height = max(22, int(abs(size) * self.scale * 1.6))
        style.configure(
            "Memory.Treeview",
            font=(str(self.font[0]), max(9, int(size))),
            rowheight=row_height,
        )
        self.tree = ttk.Treeview(
            frame, show="tree", selectmode="browse", style="Memory.Treeview"
        )
        self.tree.grid(row=1, column=0, sticky="nsew")
        bar = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        bar.grid(row=1, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

    # ---------- 右：正文 ----------

    def _build_text(self) -> None:
        frame = ttk.Frame(self.win, padding=(4, 8, 8, 8))
        frame.grid(row=0, column=1, sticky="nsew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)

        self.text = tk.Text(
            frame,
            wrap="word",
            font=self.font,
            relief="flat",
            padx=10,
            pady=8,
            background="#fbfbfb",
        )
        self.text.grid(row=0, column=0, sticky="nsew")
        bar = ttk.Scrollbar(frame, orient="vertical", command=self.text.yview)
        bar.grid(row=0, column=1, sticky="ns")
        self.text.configure(yscrollcommand=bar.set)
        self.text.configure(state="disabled")

    def _show(self, title: str, body: str) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", f"{title}\n\n{body}".strip())
        self.text.configure(state="disabled")

    # ---------- 装数据 ----------

    def refresh(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self._bodies: dict[str, str] = {}

        # 长期记忆
        memories = load_memories()
        root_long = self.tree.insert("", "end", text=f"长期记忆（{len(memories)} 条）", open=False)
        for index, row in enumerate(memories):
            label = f"{row['when']} · {row['text'][:34]}"
            node = self.tree.insert(root_long, "end", text=label)
            tags = "、".join(row["tags"]) or "无"
            self._bodies[node] = (
                f"{row['text']}\n\n——\n记录时间：{row['when'] or '未知'}\n"
                f"标签：{tags}\n类型：{row['kind'] or '未分类'}"
            )

        # 记忆库（真记忆，带时间）
        library = load_memory_library()
        root_lib = self.tree.insert(
            "", "end", text=f"记忆库（{len(library)} 条）", open=False
        )
        for row in library:
            mark = "★ " if row["pinned"] else ""
            node = self.tree.insert(
                root_lib,
                "end",
                text=f"{row['when']} · {mark}{row['text'][:30]}",
            )
            self._bodies[node] = (
                f"{row['full']}\n\n——\n记录时间：{row['when'] or '未知'}\n"
                f"类型：{row['kind'] or '未分类'}\n被想起过：{row['access']} 次"
            )

        # 中期记忆
        midterm = load_midterm()
        root_mid = self.tree.insert(
            "", "end", text=f"中期记忆（{len(midterm)} 字）", open=False
        )
        node = self.tree.insert(root_mid, "end", text="当前主题的来龙去脉")
        self._bodies[node] = midterm or "（还是空的）"

        # 核心区
        core = load_core()
        if core:
            root_core = self.tree.insert("", "end", text=f"核心记忆（{len(core)} 条）", open=False)
            for row in core:
                when = row["when"] or "没记时间"
                node = self.tree.insert(
                    root_core, "end", text=f"{when} · {row['text'][:34]}"
                )
                self._bodies[node] = f"{row['text']}\n\n——\n记录时间：{row['when'] or '未知'}"

        # 日记
        diary = load_diary()
        days = sum(len(items) for items in diary.values())
        root_diary = self.tree.insert("", "end", text=f"日记本（{days} 天）", open=False)
        for month, items in diary.items():
            month_node = self.tree.insert(root_diary, "end", text=f"{month}（{len(items)} 天）")
            for day, body in items:
                node = self.tree.insert(month_node, "end", text=day)
                self._bodies[node] = body

        self.tree.item(root_long, open=False)
        self._show(
            "她脑子里有什么",
            "左边五棵树：记忆库、长期记忆、中期记忆、核心记忆、日记本。\n"
            "点开任意一条，这里显示原文。\n\n只读——改记忆还得她自己来。",
        )

    def _on_select(self, _event=None) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        node = selection[0]
        body = getattr(self, "_bodies", {}).get(node)
        if body is None:
            return
        title = self.tree.item(node, "text")
        self._show(title, body)

    def close(self) -> None:
        try:
            self.win.destroy()
        finally:
            if callable(self.on_close):
                self.on_close()
