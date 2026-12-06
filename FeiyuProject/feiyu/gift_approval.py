"""发红包要过一道确认：A 同意 / B 拒绝。

2026-11-23 主人定：
  · 不再用密钥绑定那套，发完红包直接问一句「A 同意 / B 拒绝」
  · 连着发的时候，5 分钟内最多前 5 张生效，多的直接拒（防手滑、防别人拿手机连点）

为什么要有上限：表情和一句话都能一键触发发钱。
一连串发出去时，宁可少发几张让你重发，也不能一口气把额度堆上天。
"""

from __future__ import annotations

from .home import home, project

import json
import time
from pathlib import Path
from typing import Any

STATE = Path(project("data", "quota", "approval.json"))

# 连着发的判定窗口与上限
WINDOW_SECONDS = 300.0
MAX_IN_WINDOW = 5
# 等 A/B 最多等多久，超了就作废（免得半个月后一个 A 突然生效）
PENDING_TTL_SECONDS = 600.0

A_WORDS = {"a", "A", "同意", "发", "发吧", "给", "是"}
B_WORDS = {"b", "B", "拒绝", "不发", "算了", "不要", "否"}


def _now() -> float:
    return time.time()


class GiftApproval:
    """红包的排队、确认、限流。"""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path or STATE)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.state: dict[str, Any] = self._load()

    # ---------- 存盘 ----------

    def _load(self) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text("utf-8"))
        except Exception:
            value = {}
        if not isinstance(value, dict):
            value = {}
        value.setdefault("pending", None)
        recent = value.get("recent")
        value["recent"] = [float(item) for item in recent] if isinstance(recent, list) else []
        return value

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps(self.state, ensure_ascii=False), "utf-8")
        except Exception:
            pass

    # ---------- 限流 ----------

    def _trim(self) -> list[float]:
        cutoff = _now() - WINDOW_SECONDS
        recent = [item for item in self.state.get("recent", []) if item >= cutoff]
        self.state["recent"] = recent
        return recent

    def blocked(self) -> bool:
        """这 5 分钟里是不是已经发满 5 张了。"""
        return len(self._trim()) >= MAX_IN_WINDOW

    def window_count(self) -> int:
        return len(self._trim())

    # ---------- 待确认 ----------

    @property
    def pending(self) -> dict[str, Any] | None:
        value = self.state.get("pending")
        if not isinstance(value, dict):
            return None
        if _now() - float(value.get("at") or 0) > PENDING_TTL_SECONDS:
            self.state["pending"] = None
            self._save()
            return None
        return value

    def offer(self, tier: str, amount: int) -> dict[str, Any]:
        """有人要发一张：先记下，等 A/B。"""
        if self.pending:
            return {"ok": False, "why": "pending", "tier": self.pending.get("tier")}
        if self.blocked():
            return {"ok": False, "why": "limit", "count": self.window_count()}
        self.state["pending"] = {"tier": str(tier), "amount": int(amount), "at": _now()}
        self._save()
        return {"ok": True, "tier": tier, "amount": amount}

    def approve(self) -> dict[str, Any] | None:
        """A：这张生效。"""
        pending = self.pending
        if not pending:
            return None
        self.state["pending"] = None
        self._trim()
        self.state["recent"].append(_now())
        self._save()
        return {"tier": pending["tier"], "amount": int(pending.get("amount") or 0)}

    def reject(self) -> dict[str, Any] | None:
        """B：这张不要。"""
        pending = self.pending
        if not pending:
            return None
        self.state["pending"] = None
        self._save()
        return {"tier": pending["tier"]}

    # ---------- 她那边读得懂的两种回复 ----------

    @staticmethod
    def is_approve(text: str) -> bool:
        return str(text or "").strip() in A_WORDS

    @staticmethod
    def is_reject(text: str) -> bool:
        return str(text or "").strip() in B_WORDS
