"""谁是谁：把 id 和她该看到的名字对齐。

为什么要有这个文件：
  名字是搬运工从微信窗口上读来的，那是「屏幕上显示什么」——群昵称、改过的昵称、
  偶尔读串一行，都会变成她眼里的「老张」。她按名字记事，名字一错，记忆就跟着错。
  所以本机存一份**权威名单**（data/contacts.json），按 id 认人；窗口上的名字只在
  名单里查不到时才用。

  名单从真微信号的通讯录库（wechatauto_db 里的 contact__contact.db）抄出来，
  抄的时候保留三样：id、叫什么、是什么（好友 / 群 / 自己 / 系统号）。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path


class Contacts:
    """id → 名字。查不到就返回调用方给的名字，绝不编。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._rows: dict[str, dict] = {}
        self._mtime = 0.0
        self._lock = threading.RLock()
        self.reload()

    def reload(self) -> None:
        try:
            stamp = self.path.stat().st_mtime
        except OSError:
            self._rows, self._mtime = {}, 0.0
            return
        if stamp == self._mtime:
            return
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except Exception:  # noqa: BLE001  名单坏了就退回「用窗口上的名字」，不能连累聊天
            self._rows, self._mtime = {}, 0.0
            return
        rows = {}
        for key, value in (data.get("people") or {}).items():
            if isinstance(value, dict):
                rows[str(key)] = value
            else:
                rows[str(key)] = {"name": str(value)}
        # 群单独一节，但查名字时一视同仁：群 id 也要能翻成群名
        for key, value in (data.get("groups") or {}).items():
            name = value.get("name") if isinstance(value, dict) else value
            if name:
                rows[str(key)] = {"name": str(name), "kind": "group"}
        self._rows = rows
        self._mtime = stamp

    def row(self, ident: str) -> dict:
        self.reload()
        return self._rows.get(str(ident or ""), {})

    def name_for(self, ident: str, fallback: str = "") -> str:
        """这个 id 叫什么。名单里有就用名单的，没有就用窗口上读到的。"""
        row = self.row(ident)
        name = str(row.get("name") or "").strip()
        return name or (fallback or "")

    def kind_of(self, ident: str) -> str:
        return str(self.row(ident).get("kind") or "")

    def is_friend(self, ident: str) -> bool:
        return self.kind_of(ident) == "friend"

    def known(self, ident: str) -> bool:
        return bool(self.row(ident))
    # ---------- 认下一个新人 ----------

    def learn(self, ident: str, name: str, kind: str = "person", nick: str = "") -> bool:
        """认识一个新人：写进内存，也落盘（下次启动还认得）。

        什么时候用：收到一个人的消息，名单里没有，但微信通讯录里有——那就当场认下，
        不用等下一次整表重抄。写盘失败只影响下次重启，不影响这一次。
        """
        key = str(ident or "").strip()
        clean = str(name or "").strip()
        if not key or not clean:
            return False
        with self._lock:
            if key in self._rows and str(self._rows[key].get("name") or "") == clean:
                return False
            entry = {"name": clean, "kind": kind or "person"}
            if nick and nick != clean:
                entry["nick"] = nick
            self._rows[key] = entry
            self._save(key, entry)
            return True

    def _save(self, key: str, entry: dict) -> None:
        try:
            data = json.loads(self.path.read_text("utf-8")) if self.path.exists() else {}
        except Exception:  # noqa: BLE001
            data = {}
        if not isinstance(data, dict):
            data = {}
        section = "groups" if entry.get("kind") == "group" else "people"
        bucket = data.get(section)
        if not isinstance(bucket, dict):
            bucket = {}
            data[section] = bucket
        if section == "groups":
            bucket[key] = str(entry.get("name") or "")
        else:
            bucket[key] = entry
        data.setdefault("_note", "从微信号通讯录抄的：id → 她该看到的名字。桥接认人先查这里，查不到才用窗口上的名字。")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")
            tmp.replace(self.path)
            self._mtime = self.path.stat().st_mtime
        except OSError:
            pass
