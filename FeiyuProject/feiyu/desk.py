"""二级菜单：除了主人，别人都只进「通知」，不进她的脑子。

为什么要这个东西：微信里每来一条消息，原文就永久进了她的上下文。
群里一天几百条"哈哈哈"，她全都记得，压缩都压不干净，还每轮都要为这些
垃圾付缓存费。真实的人在微信里不是这么活的——人看的是列表、红点、有没有人
@ 自己，想知道细节才点进去。

所以这里照抄微信：

  【一层】主人          —— 永远原文、立刻、完整
  【二层】其他所有人    —— 只给一行通知（谁、几条、有没有 @ 你）

几个硬规矩：
  - 她自己点开某个聊天，那个聊天才恢复"原文进来"；点开期间不再给它发通知
  - 免打扰的聊天不主动推通知，只攒着；但她去看列表时仍然看得到（含 @ 标记）
  - 「忽略这轮」只忽略当前这一段，十分钟没新消息就算这一段结束了
  - 每次点开都要说「退出」，五分钟不说话会提醒一次，十分钟自动退出

状态全在 data/desk/state.json 里，随时可以手改，改完重启桥接就生效。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Iterable

# 点开之后多久不说话就提醒她关掉
IDLE_REMIND_SECONDS = 300.0
# 提醒了还不关，多久自动关（兜底：不然所有群会一直全文进来）
IDLE_CLOSE_SECONDS = 600.0
# 同一段对话多久没有新消息就算「这一轮结束」，忽略只在这一段里有效
ROUND_GAP_SECONDS = 600.0
# 通知最多列几行，多的合并成一句
NOTICE_MAX_LINES = 5


def _now() -> float:
    return time.time()


class Desk:
    """谁打开了、谁免打扰、谁攒了多少——都在这儿。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.path = self.root / "data" / "desk" / "state.json"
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
        value.setdefault("muted", {})
        value.setdefault("open", {})
        value.setdefault("ignored", {})
        return value

    def save(self) -> None:
        try:
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=1), "utf-8"
            )
            temporary.replace(self.path)
        except Exception:
            pass

    # ---------- 免打扰 ----------

    def is_muted(self, chat_id: str, chat_type: str) -> bool:
        """默认值：群免打扰，别人的私聊不免。

        群太吵，默认别吵她；单聊消息少，值得让她知道。
        主人不在这个体系里（调用方自己排除）。
        """
        saved = self.state.get("muted") or {}
        if chat_id in saved:
            return bool(saved[chat_id])
        return chat_type == "group"

    def set_muted(self, chat_id: str, muted: bool) -> None:
        self.state.setdefault("muted", {})[chat_id] = bool(muted)
        self.save()

    # ---------- 打开 / 退出 ----------

    def is_open(self, chat_id: str) -> bool:
        return chat_id in (self.state.get("open") or {})

    def opened(self) -> list[str]:
        return list((self.state.get("open") or {}).keys())

    def open_chat(self, chat_id: str) -> None:
        entry = self.state.setdefault("open", {}).setdefault(chat_id, {})
        entry["since"] = entry.get("since") or _now()
        entry["last_at"] = _now()
        self.save()

    def touch_open(self, chat_id: str) -> None:
        entry = (self.state.get("open") or {}).get(chat_id)
        if entry is not None:
            entry["last_at"] = _now()
            self.save()

    def close_chat(self, chat_id: str) -> None:
        if (self.state.get("open") or {}).pop(chat_id, None) is not None:
            self.save()

    def close_all(self) -> list[str]:
        opened = self.opened()
        self.state["open"] = {}
        self.save()
        return opened

    # ---------- 忽略这一轮 ----------

    def ignore_round(self, chat_id: str) -> None:
        self.state.setdefault("ignored", {})[chat_id] = _now() + ROUND_GAP_SECONDS
        self.save()

    def is_ignored(self, chat_id: str, last_message_at: float | None = None) -> bool:
        until = float((self.state.get("ignored") or {}).get(chat_id) or 0)
        if not until:
            return False
        # 这一段里又有新消息进来，说明下一轮开始了，忽略自动失效
        if last_message_at is not None and last_message_at > until - ROUND_GAP_SECONDS:
            return False
        return _now() < until

    # ---------- 该不该让她看 ----------

    def is_mentioned(self, text: str) -> bool:
        return is_mentioned(text)

    def should_wake(self, chat_id: str, chat_type: str, text: str = "") -> tuple[bool, str]:
        """这条消息要不要真的叫醒她。返回 (要不要, 原因)。"""
        if self.is_open(chat_id):
            return True, "open"
        if self.is_ignored(chat_id):
            return False, "ignored"
        if is_mentioned(text):
            return True, "mention"
        return False, "menu" if self.is_muted(chat_id, chat_type) else "menu-loud"

    # ---------- 通知 ----------

    def notice_lines(
        self,
        pending: Iterable[dict[str, Any]],
    ) -> tuple[str, int]:
        """把攒着的情况写成一两行通知。返回 (正文, 还有几个地方没列)。"""
        rows = [row for row in pending if int(row.get("count") or 0) > 0]
        if not rows:
            return "", 0
        rows.sort(key=lambda row: (not row.get("mention"), -int(row.get("count") or 0)))
        lines = []
        for row in rows[:NOTICE_MAX_LINES]:
            where = row.get("label") or row.get("chat_id")
            count = int(row.get("count") or 0)
            tail = f" · {row['mention']} @ 了你" if row.get("mention") else ""
            lines.append(f"· {where} +{count} 条{tail}")
        extra = max(0, len(rows) - NOTICE_MAX_LINES)
        body = "\n".join(lines)
        if extra:
            body += f"\n· 另外还有 {extra} 个地方有动静"
        return body, extra


# ---------- 有没有人 @ 她 ----------

# 她在微信里的显示名。@ 判定就是找这几个字样。
HER_NAMES = ("小蓝", "鱼娘", "鱼")


def is_mentioned(text: str) -> bool:
    value = str(text or "")
    if "@" not in value:
        return False
    for name in HER_NAMES:
        if "@" + name in value or f"@{name} " in value:
            return True
    return False
