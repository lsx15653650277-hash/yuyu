"""红包绑固定表情包：他发那个表情，就等于发红包。

为什么用表情包而不是图片（2026-11-23 主人定）：
  微信的表情包有一条稳定编号（消息里就是 `（对方发来一个表情包 id=3dff2c2a）`），
  同一张表情发一万次编号都不变，认起来百分百准。
  图片就得算哈希，还怕压缩、怕重发变成新文件。

怎么绑（一次就够）：把那个表情发过来，配一句「绑定红包 大红包」。
以后只发表情，就按那一档发钱。
"""

from __future__ import annotations

from .home import home, project

import json
from pathlib import Path
from typing import Any

STORE = Path(project("data", "quota", "redpacket.json"))


class RedPacketStickers:
    """哪张表情对应哪一档红包。"""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path or STORE)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.index: dict[str, str] = self._load()

    def _load(self) -> dict[str, str]:
        try:
            value = json.loads(self.path.read_text("utf-8"))
            return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}
        except Exception:
            return {}

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps(self.index, ensure_ascii=False, indent=1), "utf-8")
        except Exception:
            pass

    # ---------- 认 ----------

    def tier_of(self, sticker_id: str) -> str | None:
        return self.index.get(str(sticker_id).strip()) or None

    # ---------- 绑 ----------

    def bind(self, tier: str, sticker_id: str) -> dict[str, Any]:
        key = str(sticker_id).strip()
        if not key:
            return {"ok": False, "error": "没认出这个表情包的编号"}
        # 一张表情只能绑一档：改绑就把旧的覆盖掉
        self.index[key] = tier
        self._save()
        return {"ok": True, "tier": tier, "id": key}

    def unbind(self, tier: str) -> int:
        removed = [key for key, value in self.index.items() if value == tier]
        for key in removed:
            self.index.pop(key, None)
        if removed:
            self._save()
        return len(removed)

    def bound(self) -> dict[str, int]:
        result: dict[str, int] = {}
        for tier in self.index.values():
            result[tier] = result.get(tier, 0) + 1
        return result
