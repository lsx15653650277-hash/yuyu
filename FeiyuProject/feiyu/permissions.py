"""五个社交开关：发任何消息之前，都必须过这一关。

设计原则（对应总体架构第四节）：
  - 权限独立于模型：她说什么由模型决定，**能不能发**由这里决定；
  - 拦在两侧：私聊入口拦（开关 3），发送出口拦（开关 1/2/4/5）；
  - 默认保守：任何拿不准的情况一律不放行，并且留痕。

开关编号严格对应主人定的顺序，不增不减：
  1 群聊对话       —— 能不能回群里的消息
  2 群聊主动回复   —— 没被 @ 能不能自己插话
  3 非主人私聊功能 —— 别人能不能触发她
  4 非主人主动     —— 能不能主动找别人
  5 主人主动回复   —— 能不能主动找主人
"""

from __future__ import annotations

from .home import home, project

import json
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

DEFAULT_STATE = Path(project("data", "permissions.json"))
DEFAULT_AUDIT = Path(project("logs", "gate.jsonl"))

SWITCHES: dict[int, str] = {
    1: "group_reply",
    2: "group_proactive",
    3: "other_private",
    4: "other_proactive",
    5: "owner_proactive",
}

MENU_TITLES: dict[int, str] = {
    1: "群聊对话",
    2: "群聊主动回复",
    3: "非主人私聊功能",
    4: "非主人主动聊天",
    5: "主人主动回复",
}


@dataclass
class Permissions:
    group_reply: bool = True
    group_proactive: bool = False
    other_private: bool = True
    other_proactive: bool = False
    owner_proactive: bool = True

    def get(self, key: str) -> bool:
        return bool(getattr(self, key))

    def set(self, key: str, value: bool) -> None:
        if key not in SWITCHES.values():
            raise KeyError(f"没有这个开关：{key}")
        setattr(self, key, bool(value))


class PermissionStore:
    """开关状态的落盘（原子写：临时文件 + rename）。"""

    def __init__(self, path: Path | str = DEFAULT_STATE) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._state = self._load()

    def _load(self) -> Permissions:
        if not self.path.exists():
            return Permissions()
        try:
            raw = json.loads(self.path.read_text("utf-8"))
            state = Permissions()
            for key in SWITCHES.values():
                if key in raw:
                    setattr(state, key, bool(raw[key]))
            return state
        except Exception:
            # 配置坏了不能让她彻底失声，回到默认值并保留原文件供排查
            try:
                self.path.with_suffix(".broken").write_text(self.path.read_text("utf-8"), "utf-8")
            except Exception:
                pass
            return Permissions()

    def snapshot(self) -> Permissions:
        with self._lock:
            return Permissions(**asdict(self._state))

    def apply(self, changes: dict[int, bool]) -> Permissions:
        """一次性应用多条变更（要么全成功，要么一条都不动）。"""
        with self._lock:
            candidate = Permissions(**asdict(self._state))
            for number, value in changes.items():
                key = SWITCHES.get(int(number))
                if key is None:
                    raise KeyError(f"不存在的开关编号：{number}")
                candidate.set(key, value)
            self._save(candidate)
            self._state = candidate
            return Permissions(**asdict(candidate))

    def _save(self, state: Permissions) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(f".{os.getpid()}.tmp")
        temp.write_text(json.dumps(asdict(state), ensure_ascii=False, indent=2), "utf-8")
        temp.replace(self.path)


class Gate:
    """所有发送/接收决策的唯一入口。"""

    def __init__(
        self,
        store: PermissionStore,
        *,
        owner_id: str,
        audit_path: Path | str | None = DEFAULT_AUDIT,
    ) -> None:
        self.store = store
        self.owner_id = str(owner_id or "")
        self.audit_path = Path(audit_path) if audit_path else None
        self._lock = threading.Lock()

    # ---------- 身份 ----------

    def is_owner(self, sender_id: str) -> bool:
        return bool(self.owner_id) and str(sender_id) == self.owner_id

    # ---------- 入口 ----------

    def allow_incoming(self, *, chat_type: str, sender_id: str) -> tuple[bool, str]:
        """开关 3 在入口拦：别人的私聊能不能把她叫醒。"""
        if self.is_owner(sender_id):
            return True, "owner"
        if str(chat_type) == "group":
            # 群聊的入口不受开关 3 管，是否回复由出口的开关 1/2 决定
            return True, "group-入口放行"
        if self.store.snapshot().other_private:
            return True, "other_private=on"
        return self._deny("allow_incoming", "other_private=off", chat_type=chat_type, sender_id=sender_id)

    # ---------- 出口 ----------

    def allow_reply(self, *, chat_type: str, sender_id: str) -> tuple[bool, str]:
        """普通回复：群聊看开关 1；私聊主人永远可以。"""
        if self.is_owner(sender_id):
            return True, "owner"
        if str(chat_type) == "group":
            if self.store.snapshot().group_reply:
                return True, "group_reply=on"
            return self._deny("allow_reply", "group_reply=off", chat_type=chat_type, sender_id=sender_id)
        if self.store.snapshot().other_private:
            return True, "other_private=on"
        return self._deny("allow_reply", "other_private=off", chat_type=chat_type, sender_id=sender_id)

    def allow_proactive(self, *, chat_type: str, peer_id: str) -> tuple[bool, str]:
        """主动开口：主人看开关 5，群看 2，其他人看 4。"""
        state = self.store.snapshot()
        if self.is_owner(peer_id):
            if state.owner_proactive:
                return True, "owner_proactive=on"
            return self._deny("allow_proactive", "owner_proactive=off", chat_type=chat_type, peer_id=peer_id)
        if str(chat_type) == "group":
            if state.group_proactive:
                return True, "group_proactive=on"
            return self._deny("allow_proactive", "group_proactive=off", chat_type=chat_type, peer_id=peer_id)
        if state.other_proactive:
            return True, "other_proactive=on"
        return self._deny("allow_proactive", "other_proactive=off", chat_type=chat_type, peer_id=peer_id)

    # ---------- 留痕 ----------

    def _deny(self, action: str, reason: str, **extra: Any) -> tuple[bool, str]:
        self.audit({"action": action, "decision": "deny", "reason": reason, **extra})
        return False, reason

    def audit(self, record: dict[str, Any]) -> None:
        if not self.audit_path:
            return
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({"at": int(time.time() * 1000), **record}, ensure_ascii=False)
            with self._lock, self.audit_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception:
            # 审计写不进去也不能阻挡业务
            pass


def menu_text(state: Permissions, asleep: bool | None = None) -> str:
    """菜单。每一行的形状都一样：编号、名称、A 干什么、B 干什么、现在是什么状态。

    以前 1~5 只写「A开」或「B关」——那只表示当前状态，不表示 A/B 分别是什么意思；
    6 只有 A，7 又写成别的格式。同一个菜单三种写法，看着就像缺了东西。
    """
    lines = ["管理员设置菜单（10 分钟内有效）："]
    for number, key in SWITCHES.items():
        now_on = state.get(key)
        current = "开" if now_on else "关"
        lines.append(f"{number}. {MENU_TITLES[number]}：A开 / B关　现在：{current}")
    lines.append("6. 退出设置：A退出（单指令，没有 B）")
    if asleep is None:
        lines.append("7. 让她睡：A睡（单指令，没有 B）")
    else:
        lines.append(f"7. 让她睡：A睡（单指令，没有 B）　现在：{'睡着' if asleep else '醒着'}")
    return "\n".join(lines)
