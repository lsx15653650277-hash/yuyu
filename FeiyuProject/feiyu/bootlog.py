"""开机记录：这房子什么时候上过电。

为什么要有它（2026-12-01 主人提的）：她醒来时说不清「我睡了多久」——
因为没人记「上一次这房子是什么时候开的」。文件很小，只留最近 20 次。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

KEEP = 20


def record(path: Path | str, now: float | None = None) -> tuple[float, float]:
    """记一次开机，返回（这次开机时间, 上一次开机时间；第一次启动时上一次为 0）。"""
    path = Path(path)
    moment = time.time() if now is None else float(now)
    stamps: list[float] = []
    try:
        raw = json.loads(path.read_text("utf-8"))
        stamps = [float(item) for item in (raw.get("boots") or []) if float(item) > 0]
    except Exception:  # noqa: BLE001 - 文件坏了就当第一次启动
        stamps = []
    previous = stamps[-1] if stamps else 0.0
    stamps.append(moment)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"boots": stamps[-KEEP:]}, ensure_ascii=False), "utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - 记不下来不能拦住启动
        pass
    return moment, previous


def gap_text(seconds: float) -> str:
    """人话的时长：40 秒 / 12 分钟 / 3 小时 20 分 / 2 天 7 小时。"""
    value = max(0, int(seconds))
    if value < 90:
        return f"{value} 秒"
    minutes = value // 60
    if minutes < 90:
        return f"{minutes} 分钟"
    hours, rest = divmod(minutes, 60)
    if hours < 36:
        return f"{hours} 小时" + (f" {rest} 分" if rest else "")
    days, rest_hours = divmod(hours, 24)
    return f"{days} 天" + (f" {rest_hours} 小时" if rest_hours else "")
