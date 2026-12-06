"""二级菜单和桥接之间的那层壳。

为什么不直接写在 bridge 里：`bridge.py` 已经三千多行，什么都往里塞就会变成石山。
这块的职责很清楚——「谁来了消息、她要不要看、她说了什么指令」，
和收发消息本身没关系，所以单独放一个文件。

它认识的东西只有三样：消息库（谁攒了多少）、菜单状态（谁开着、谁免打扰）、
以及一个能把话带给她的回调。不认识微信、不认识模型。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

from .desk import Desk
from .home import project


class DeskPort:
    """把「通知」和「她的指令」都收在这儿。"""

    def __init__(
        self,
        *,
        store: Any,
        desk: Desk,
        owner_chat_id: str | None = None,
        log: Callable[[str, str], None] | None = None,
        # 2026-12-06 开源：路径改由 home() 推导
        data_dir: str | Path = str(project("notes", "群摘要")),
    ) -> None:
        self.store = store
        self.desk = desk
        self.owner_chat_id = owner_chat_id or ""
        self.log = log or (lambda tag, message: None)
        self.data_dir = Path(data_dir)
        # 上次报到第几条：只报增量，同一批不重复占她上下文
        self._mark: dict[str, int] = {}
        # 上次推通知的时刻：群 15 秒、私聊 10 秒
        self._pushed: dict[str, float] = {}

    # ---------- 通知 ----------

    def notice(self, current_chat: str) -> str:
        """别处有没有新动静，写成一两行。报过的就不再报。"""
        if self.store is None:
            return ""
        try:
            rows = []
            for row in self.store.pending_chats():
                chat_id = str(row.get("chat_id") or "")
                if not chat_id or chat_id == current_chat:
                    continue
                if self.owner_chat_id and chat_id == self.owner_chat_id:
                    continue
                if self.desk.is_open(chat_id):
                    continue
                count = int(row.get("n") or 0)
                if count <= self._mark.get(chat_id, 0):
                    continue
                rows.append(
                    {
                        "chat_id": chat_id,
                        "label": row.get("chat_name") or chat_id,
                        "count": count,
                        "mention": self._has_mention(chat_id),
                    }
                )
            body, _extra = self.desk.notice_lines(rows)
            if not body:
                return ""
            for row in rows:
                self._mark[row["chat_id"]] = row["count"]
            return (
                "（别处有新消息，你没点开所以只有这些）\n"
                + body
                + "\n想接哪个就说「看群 <名字>」，不想管就先聊你的。"
            )
        except Exception as exc:  # noqa: BLE001
            self.log("通知", f"算通知出错：{type(exc).__name__}: {exc}")
            return ""

    def listing(self) -> str:
        """她能看的那张列表：谁攒了几条、有没有人 @ 她、免打扰的也列出来。

        为什么免打扰也要列：免打扰是「别吵我」，不是「别让我知道」。
        真要连列表都看不见，她就永远不知道有人在等她。
        """
        if self.store is None:
            return "现在没有别的聊天。"
        try:
            rows = self.store.pending_chats()
        except Exception:  # noqa: BLE001
            return "列表打不开，等会再看。"
        rows = [row for row in rows if str(row.get("chat_id") or "") != self.owner_chat_id]
        if not rows:
            return "列表是空的，别处没人说话。"
        lines = []
        for row in rows:
            chat_id = str(row.get("chat_id") or "")
            chat_type = "group" if chat_id.endswith("@chatroom") else "private"
            name = row.get("chat_name") or chat_id
            tags = []
            if self.desk.is_muted(chat_id, chat_type):
                tags.append("免打扰")
            if self.desk.is_open(chat_id):
                tags.append("开着")
            if self._has_mention(chat_id):
                tags.append("有人 @ 你")
            tail = f"（{'、'.join(tags)}）" if tags else ""
            lines.append(f"· {name} +{int(row.get('n') or 0)} 条{tail}")
        return "\n".join(lines)

    def _has_mention(self, chat_id: str) -> bool:
        try:
            return any(
                self.desk.is_mentioned(message.text)
                for message in self.store.pending_messages(chat_id, limit=20)
            )
        except Exception:  # noqa: BLE001
            return False

    def due_pushes(self) -> list[dict[str, Any]]:
        """哪些聊天现在该单独推一条通知（群 15 秒、私聊 10 秒各一次）。"""
        if self.store is None:
            return []
        due = []
        now = time.time()
        try:
            rows = self.store.pending_chats()
        except Exception:  # noqa: BLE001
            return []
        for row in rows:
            chat_id = str(row.get("chat_id") or "")
            if not chat_id or chat_id == self.owner_chat_id:
                continue
            if self.desk.is_open(chat_id) or self.desk.is_ignored(chat_id):
                continue
            chat_type = "group" if chat_id.endswith("@chatroom") else "private"
            if self.desk.is_muted(chat_id, chat_type):
                continue
            count = int(row.get("n") or 0)
            if count <= self._mark.get(chat_id, 0):
                continue
            gap = 15.0 if chat_type == "group" else 10.0
            if now - float(self._pushed.get(chat_id, 0)) < gap:
                continue
            mention = self._has_mention(chat_id)
            self._pushed[chat_id] = now
            self._mark[chat_id] = count
            due.append(
                {
                    "chat_id": chat_id,
                    "label": row.get("chat_name") or chat_id,
                    "count": count,
                    "mention": mention,
                }
            )
        return due

    @staticmethod
    def push_prompt(row: dict[str, Any]) -> str:
        line = f"· {row['label']} +{row['count']} 条"
        if row.get("mention"):
            line += " · 有人 @ 了你"
        return (
            "（不是他找你，是别处有新消息，只给你一行）\n"
            f"{line}\n"
            "想接就说「看群 <名字>」；不想管就只输出 [[不看]]，别的话别说。"
        )

    # ---------- 开着的聊天别一直开着 ----------

    def idle_check(self, remind_after: float = 300.0, close_after: float = 600.0) -> list[str]:
        """五分钟提醒一次，十分钟自动退出。返回提示语，调用方决定怎么告诉她。"""
        messages = []
        now = time.time()
        for chat_id in self.desk.opened():
            entry = (self.desk.state.get("open") or {}).get(chat_id) or {}
            last = float(entry.get("last_at") or 0)
            if not last:
                continue
            idle = now - last
            if idle >= close_after:
                self.desk.close_chat(chat_id)
                messages.append(f"{chat_id} 十分钟没说话，自己退出了")
                continue
            if idle >= remind_after and not entry.get("reminded"):
                entry["reminded"] = True
                self.desk.save()
                messages.append(f"{chat_id} 五分钟没动静，提醒她退出")
        return messages

    # ---------- 她的指令 ----------

    def command(self, reply: str) -> str | None:
        """她那句话是不是在指挥二级菜单。认出来就照做，不再当话发出去。"""
        text = str(reply or "").strip()
        if not text or len(text) > 40:
            return None
        if text in {"看列表", "列表", "微信列表", "看微信列表"}:
            return self.listing()
        if text in {"退出", "退出来", "退出了"}:
            closed = self.desk.close_all()
            return f"退出了：{'、'.join(closed)}" if closed else "本来就没开着哪个聊天。"
        for prefix in ("看群", "看聊天", "打开"):
            if text.startswith(prefix):
                target = text[len(prefix) :].strip(" ：:，,")
                if not target:
                    return "看哪个？说「看群 车+干=轩」这种。"
                match = self.match_chat(target)
                if not match:
                    return f"没找到「{target}」这个聊天。"
                self.desk.open_chat(match)
                return f"打开了：{match}"
        for prefix in ("免打扰", "静音"):
            if text.startswith(prefix):
                target = text[len(prefix) :].strip(" ：:，,")
                match = self.match_chat(target) if target else ""
                if not match:
                    return "要免打扰哪个？说「免打扰 车+干=轩」这种。"
                self.desk.set_muted(match, True)
                return f"好，{match} 以后不吵我了。"
        for prefix in ("解除免打扰", "取消免打扰"):
            if text.startswith(prefix):
                target = text[len(prefix) :].strip(" ：:，,")
                match = self.match_chat(target) if target else ""
                if not match:
                    return "要解除哪个？"
                self.desk.set_muted(match, False)
                return f"好，{match} 又有动静就告诉我。"
        for prefix in ("忽略这轮", "这轮不看了"):
            if text.startswith(prefix):
                target = text[len(prefix) :].strip(" ：:，,")
                match = self.match_chat(target) if target else ""
                if not match and len(self.desk.opened()) == 1:
                    match = self.desk.opened()[0]
                if not match:
                    return "忽略哪个？说「忽略这轮 车+干=轩」这种。"
                self.desk.ignore_round(match)
                return f"好，{match} 这一轮先不看，下一轮再说。"
        return None

    def match_chat(self, keyword: str) -> str:
        wanted = str(keyword or "").strip()
        if not wanted or self.store is None:
            return ""
        try:
            for row in self.store.pending_chats():
                name = str(row.get("chat_name") or "")
                chat_id = str(row.get("chat_id") or "")
                if wanted in name or wanted == name or wanted == chat_id:
                    return chat_id
        except Exception:  # noqa: BLE001
            return ""
        return ""

    # ---------- 小工读原文写摘要 ----------

    def summarize(self, chat_id: str, dispatch: Callable[..., dict], limit: int = 300) -> str:
        """让小工读原文写摘要：她要的是「他们在聊什么」，不是三百条原话。"""
        try:
            messages = self.store.pending_messages(chat_id, limit=limit)
        except Exception as exc:  # noqa: BLE001
            return f"取消息出错了：{type(exc).__name__}"
        if not messages:
            return "那边现在没有攒着的消息。"
        lines = [
            f"{(message.sender_name or message.sender_id)}：{(message.text or '').strip()}"
            for message in messages
        ]
        # 小工看不了图，但得让它知道有几张——不然摘要里会漏掉「他发了个图」这件事
        pictures = sum(1 for message in messages if str(getattr(message, "kind", "text")) == "image")
        if pictures:
            lines.append(f"（另有 {pictures} 张图片/表情包，摘要里看不到内容，只能告诉你数量）")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.data_dir / f"摘要-{abs(hash(chat_id)) % 100000}.txt"
        try:
            path.write_text("\n".join(lines), "utf-8")
        except Exception as exc:  # noqa: BLE001
            return f"写临时文件失败：{type(exc).__name__}"
        try:
            result = dispatch(
                chat=self.owner_chat_id or chat_id,
                task=(
                    "这是一段微信聊天记录。用中文写一段摘要，说清楚：谁在聊什么、"
                    "有没有事找『小蓝』、有没有需要回的话。150 字以内，别复述原句。"
                ),
                files=[str(path)],
                max_chars=600,
            )
        except Exception as exc:  # noqa: BLE001
            return f"叫小工出错了：{type(exc).__name__}: {exc}"
        if not result.get("ok"):
            return f"小工没接这个活：{result.get('text') or result.get('why')}"
        # 交出去了才算消费掉：小工跑了之后她不该再被这些消息叫醒
        for message in messages:
            try:
                self.store.mark_done(message.msg_id)
            except Exception:  # noqa: BLE001
                pass
        return f"交给小工了（{len(messages)} 条），读完我把它的话带给你。"
