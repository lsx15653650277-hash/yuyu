"""额度用的两个小窗：近 30 天消耗图、改额度。

单独一个文件，别把 gui.py 又撑大。
"""

from __future__ import annotations

import datetime as _dt
import json
import tkinter as tk
from tkinter import messagebox
from pathlib import Path

from .home import PROJECT

LEDGER = PROJECT / "data" / "wallet.jsonl"

try:  # 权重跟额度那边保持同一套，别各算各的
    from .quota import Quota as _Q

    HIT_WEIGHT = float(_Q.HIT_WEIGHT)
    OUT_WEIGHT = float(_Q.OUT_WEIGHT)
except Exception:  # noqa: BLE001
    HIT_WEIGHT, OUT_WEIGHT = 0.02, 4.0


def _font() -> tuple:
    try:
        from .gui import FONT_UI

        return FONT_UI
    except Exception:  # noqa: BLE001
        return ("Microsoft YaHei UI", 9)


def _icon(win) -> None:
    try:
        from .gui import set_window_icon

        set_window_icon(win)
    except Exception:  # noqa: BLE001
        pass


def daily_usage(days: int = 30) -> list[tuple[str, int]]:
    """从账本里按天汇总用过多少 token。返回 [(2026-11-28, 5035635), …]"""
    totals: dict[str, int] = {}
    if not LEDGER.exists():
        return []
    today = _dt.date.today()
    floor = today - _dt.timedelta(days=days - 1)

    for line in LEDGER.read_text("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        # 账本一行：{"at": 毫秒时间戳, "hit": …, "miss": …, "out": …}
        raw_at = row.get("at") or row.get("time")
        try:
            when = _dt.datetime.fromtimestamp(float(raw_at) / 1000.0).date()
        except Exception:  # noqa: BLE001
            day_text = str(raw_at or "")[:10]
            try:
                when = _dt.date.fromisoformat(day_text)
            except Exception:  # noqa: BLE001
                continue
        if when < floor:
            continue
        # 按「计费口径」算：缓存命中只算 0.02 倍，输出算 4 倍。
        # 直接把 hit+miss+out 加起来是一天几千万的原始 token，那不是额度。
        amount = int(row.get("billable") or 0)
        if not amount:
            hit = int(row.get("hit") or 0)
            miss = int(row.get("miss") or 0)
            out = int(row.get("out") or 0)
            amount = int(round(hit * HIT_WEIGHT + miss + out * OUT_WEIGHT))
        day = when.isoformat()
        totals[day] = totals.get(day, 0) + amount

    # 补齐没有记录的空白天，图上才看得出「那天没用」
    out: list[tuple[str, int]] = []
    for offset in range(days):
        day = (floor + _dt.timedelta(days=offset)).isoformat()
        out.append((day, totals.get(day, 0)))
    return out


def chart_window(parent, root_dir=None) -> None:
    """近 30 天消耗柱状图（独立窗口）。"""
    font = _font()
    win = tk.Toplevel(parent)
    win.title("近 30 天消耗")
    _icon(win)

    data = daily_usage(30)
    total = sum(value for _, value in data)
    peak = max((value for _, value in data), default=0)

    head = tk.Frame(win, padx=16, pady=10)
    head.pack(fill="x")
    tk.Label(head, text="近 30 天消耗", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w")
    tk.Label(
        head,
        text=f"合计 {total:,} token ｜ 最高一天 {peak:,}",
        font=font,
        fg="#666",
    ).pack(anchor="w")

    width, height = 760, 300
    canvas = tk.Canvas(win, width=width, height=height, background="#fff", highlightthickness=0)
    canvas.pack(padx=16, pady=(0, 6))

    left, bottom, top = 56, height - 42, 16
    usable = bottom - top
    bar_gap = 3
    bar_width = max(6, int((width - left - 12) / max(1, len(data))) - bar_gap)

    # 横轴基线
    canvas.create_line(left - 6, bottom, width - 10, bottom, fill="#ddd")

    for index, (day, value) in enumerate(data):
        x = left + index * (bar_width + bar_gap)
        if peak:
            bar_h = int(usable * value / peak)
        else:
            bar_h = 0
        y = bottom - bar_h
        color = "#2f7fd8" if value else "#e8e8e8"
        canvas.create_rectangle(x, y if bar_h else bottom - 2, x + bar_width, bottom, fill=color, outline="")
        if value and bar_h > 14:
            canvas.create_text(
                x + bar_width / 2,
                y - 8,
                text=f"{value / 10000:.0f}w" if value >= 10000 else str(value),
                font=(font[0], max(7, font[1] - 2)),
                fill="#555",
            )
        # 日期只标 1 号 / 每 5 天，免得挤成一团
        if index % 5 == 0 or index == len(data) - 1:
            canvas.create_text(
                x + bar_width / 2,
                bottom + 12,
                text=day[5:],
                font=(font[0], max(7, font[1] - 2)),
                fill="#888",
            )

    tk.Button(win, text="关闭", width=8, command=win.destroy).pack(pady=(0, 12))
    win.transient(parent)
    try:
        from . import dpi

        win.update_idletasks()
        dpi.fit(win)
    except Exception:  # noqa: BLE001
        pass


def edit_window(parent, root_dir, which: str, on_saved=None) -> None:
    """改日额度 / 改基础额度。which = "daily" 或 "cap"。"""
    from . import quota

    font = _font()
    titles = {"daily": "修改日额度", "bonus": "修改永久额度", "cap": "修改基础额度"}
    title = titles.get(which, "修改额度")

    win = tk.Toplevel(parent)
    win.title(title)
    win.resizable(False, False)
    _icon(win)
    body = tk.Frame(win, padx=18, pady=14)
    body.pack()

    try:
        box = quota.Quota(Path(root_dir) if root_dir else PROJECT)
        if which == "daily":
            current = int(box.daily)
        elif which == "cap":
            current = int(box.cap)
        else:  # bonus：红包攒的永久额度，在 state 里
            current = int((box.state or {}).get("bonus") or 0)
    except Exception:  # noqa: BLE001
        box = None
        current = 0

    tk.Label(body, text=title, font=font).grid(row=0, column=0, sticky="w")
    entry = tk.Entry(body, width=14, font=font, justify="right")
    entry.insert(0, f"{current}")
    entry.grid(row=0, column=1, padx=(10, 0), pady=6)
    tk.Label(body, text="token", font=font, fg="#999").grid(row=0, column=2, padx=(6, 0))

    def save() -> None:
        raw = entry.get().strip().replace(",", "").replace("_", "")
        try:
            value = int(raw)
        except ValueError:
            messagebox.showerror(title, "只能填整数。", parent=win)
            return
        if value < 0:
            messagebox.showerror(title, "不能是负数。", parent=win)
            return
        if box is None:
            messagebox.showerror(title, "打不开额度文件。", parent=win)
            return
        try:
            if which == "daily":
                box.set_daily(value)
            elif which == "cap":
                box.set_cap(value)
            else:
                # 永久额度没有 setter：按它自己的 state 格式改，再 save
                box.state = dict(box.state or {})
                box.state["bonus"] = int(value)
                box.save()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(title, f"没存进去：{exc}", parent=win)
            return
        win.destroy()
        if callable(on_saved):
            try:
                on_saved()
            except Exception:  # noqa: BLE001
                pass

    buttons = tk.Frame(body)
    buttons.grid(row=2, column=0, columnspan=3, pady=(12, 0))
    tk.Button(buttons, text="保存", width=8, command=save).pack(side="left", padx=6)
    tk.Button(buttons, text="取消", width=8, command=win.destroy).pack(side="left", padx=6)

    win.transient(parent)
    win.grab_set()
