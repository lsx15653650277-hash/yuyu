"""屏幕占用租约：她要用微信的那一刻，先把黑盖掀开。

2026-11-24 主人骂得对：原来的做法是「发完之后记一笔」，等于**操作的时候屏幕是黑的**，
盖还压在最上面——她的点击落到盖上，微信根本点不到。

现在反过来：**动手之前先租**。谁要操作微信，就先 touch 一下，租约 12 秒；
操作完不再 touch，12 秒后自动到期，屏幕回到黑。
"""

from __future__ import annotations

from .home import home, project

import json
import time
from pathlib import Path

BUSY_FILE = Path(project("data", "screen", "busy.json"))
LEASE_SECONDS = 12.0


def touch(seconds: float = LEASE_SECONDS, why: str = "") -> None:
    """续租。出错一律咽掉——屏幕亮不亮不能影响她干活。"""
    try:
        BUSY_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {"until": time.time() + float(seconds), "why": why}
        temporary = BUSY_FILE.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload), "utf-8")
        temporary.replace(BUSY_FILE)
    except Exception:  # noqa: BLE001
        pass


def busy() -> bool:
    """租约还没到期吗。"""
    try:
        data = json.loads(BUSY_FILE.read_text("utf-8"))
        return float(data.get("until") or 0.0) > time.time()
    except Exception:  # noqa: BLE001
        return False
