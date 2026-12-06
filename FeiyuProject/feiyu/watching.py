"""她自己的收件选择：允许看，不等于必须看。

主人给的是钥匙，不是枷锁。权限网关决定「能不能」，这个模块决定「她要看不看」：
- 主人的私聊是硬权限，永远进得来，这条不可改；
- 别的聊天（群、别人的私聊），她可以自己选「先不看」。

不看的时候，内容一个字都不进她的历史——只记一份统计：
收到多少条、谁发的、群里有多少条 @ 她。这样她事后想知道「我错过了什么」，
看得到量的部分，看不到内容。这是她的选择，也是她的判断依据。

文件都在她自己的目录下（serene/state），她写、桥接读：
  watching.json  她的选择    {"chats": {"<chat_id>": {"chat_name", "see": false, "since", "note"}}}
  missed.json    桥接的统计  {"chats": {"<chat_id>": {"chat_name", "count", "at_me", "senders", "first", "last"}}}
"""

from __future__ import annotations

from .home import home, project

import json
import threading
import time
from pathlib import Path

DEFAULT_WATCH_FILE = Path(home("serene", "state", "watching.json"))
DEFAULT_MISSED_FILE = Path(home("serene", "state", "missed.json"))


class Watching:
    """读写她的收件选择，以及「她没看的时候收到了什么」的统计。"""

    def __init__(
        self,
        watch_file: Path | str = DEFAULT_WATCH_FILE,
        missed_file: Path | str = DEFAULT_MISSED_FILE,
    ) -> None:
        self.watch_file = Path(watch_file)
        self.missed_file = Path(missed_file)
        self._lock = threading.Lock()

    # ---------- 底层读写 ----------

    @staticmethod
    def _load(path: Path) -> dict:
        try:
            with path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                data.setdefault("chats", {})
                return data
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass
        return {"chats": {}}

    @staticmethod
    def _save(path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        tmp.replace(path)

    # ---------- 她要看不看 ----------

    def see(self, chat_id: str) -> bool:
        """默认看。只有她自己明确写了不看，才不看。"""
        entry = self._load(self.watch_file)["chats"].get(chat_id)
        if not isinstance(entry, dict):
            return True
        return bool(entry.get("see", True))

    def remember_chat(self, chat_id: str, chat_name: str) -> None:
        """把「这个 id 对应哪个名字」记下来，她才能用名字选「看不看」。

        只在第一次见到某个聊天时写一次，别每条消息都落盘。
        """
        with self._lock:
            data = self._load(self.watch_file)
            known = data.setdefault("known", {})
            label = chat_name or chat_id
            if known.get(chat_id) == label:
                return
            known[chat_id] = label
            self._save(self.watch_file, data)

    def set_owner(self, chat_id: str) -> None:
        """记下「哪个聊天是主人」，插件据此拒绝「把主人设成不看」。"""
        if not chat_id:
            return
        with self._lock:
            data = self._load(self.watch_file)
            if data.get("owner_chat_id") == chat_id:
                return
            data["owner_chat_id"] = chat_id
            self._save(self.watch_file, data)

    def choices(self) -> dict[str, dict]:
        return self._load(self.watch_file)["chats"]

    def known(self) -> dict[str, str]:
        """见过面的聊天：chat_id → 名字（她自己也拿这份挑地方开口）。"""
        return dict(self._load(self.watch_file).get("known") or {})

    # ---------- 她没看的时候，收到了什么 ----------

    def note_missed(self, chat_id: str, chat_name: str, sender_name: str, *, at_me: bool = False) -> None:
        with self._lock:
            data = self._load(self.missed_file)
            entry = data["chats"].setdefault(
                chat_id,
                {
                    "chat_name": chat_name,
                    "count": 0,
                    "at_me": 0,
                    "senders": {},
                    "first": 0,
                    "last": 0,
                },
            )
            now = int(time.time() * 1000)
            entry["chat_name"] = chat_name or entry.get("chat_name") or chat_id
            entry["count"] = int(entry.get("count", 0)) + 1
            if at_me:
                entry["at_me"] = int(entry.get("at_me", 0)) + 1
            senders = entry.setdefault("senders", {})
            who = sender_name or "某人"
            senders[who] = int(senders.get(who, 0)) + 1
            if not entry.get("first"):
                entry["first"] = now
            entry["last"] = now
            self._save(self.missed_file, data)

    def missed(self) -> dict[str, dict]:
        return self._load(self.missed_file)["chats"]

    def take_missed(self, chat_id: str) -> dict | None:
        """把某个聊天积下的统计取走（取完清零），用于「你现在可以看了」时的一句话交代。"""
        with self._lock:
            data = self._load(self.missed_file)
            entry = data["chats"].pop(chat_id, None)
            if entry is None:
                return None
            self._save(self.missed_file, data)
            return entry

    # ---------- 给模型看的说法 ----------

    @staticmethod
    def describe(entry: dict) -> str:
        count = int(entry.get("count", 0))
        if not count:
            return ""
        who = entry.get("senders") or {}
        top = sorted(who.items(), key=lambda item: -item[1])[:4]
        names = "、".join(f"{name}" for name, _ in top) or "有人"
        extra = f"，其中 {entry['at_me']} 条 @ 了你" if entry.get("at_me") else ""
        return f"收到 {count} 条{extra}；说话的有 {names}。"