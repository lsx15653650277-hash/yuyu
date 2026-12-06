"""鱼的持久化层：会话映射、消息队列、发件箱。

设计上只有一条铁律：**先落盘，再处理**。
进程任何时候被杀，重启后都能从磁盘恢复出「哪些消息没处理完、哪些回复没发出去」。

三张表：
    sessions  聊天对象 → 稳定的 session_id（好友 A 永远是同一个 id）
    inbox     收到的消息（去重靠 msg_id，处理状态用 status 表达）
    outbox    待发的回复（发送失败可重试，不会重复发）

全部用 SQLite，WAL 模式，单文件，可以直接用任何工具打开看。
"""

from __future__ import annotations

from .home import home, project

import json
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_DB = Path(project("data", "bridge.sqlite"))

STATUS_PENDING = "pending"
STATUS_PROCESSING = "processing"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
# 她睡着时收到的消息：不处理、不回、不花 token，但留个记录，
# 醒来时告诉她「睡的时候有 N 条」——不然她会对这段时间一无所知。
STATUS_ASLEEP = "asleep"
STATUS_SKIPPED = "skipped"


@dataclass(slots=True)
class Message:
    msg_id: str
    chat_id: str
    sender_id: str
    sender_name: str
    text: str
    at: int
    attempts: int = 0
    chat_type: str = "private"
    chat_name: str = ""
    kind: str = "text"
    local_id: int = 0
    quote_text: str = ""
    quote_from: str = ""
    quote_mine: bool = False

    @property
    def session_id(self) -> str:
        return f"feiyu-{self.chat_id}"


@dataclass(slots=True)
class Outgoing:
    out_id: int
    chat_id: str
    text: str
    attempts: int = 0
    # 要引用哪一句（空 = 普通发送）。引用失败时发送方会退回普通发送，不丢话
    quote_text: str = ""


class Store:
    """所有落盘操作的唯一入口。线程安全（一把大锁，量小够用）。"""

    def __init__(self, path: Path | str = DEFAULT_DB) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._create()

    # ---------- 建表 ----------

    def _create(self) -> None:
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                chat_id    TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                last_seen  INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS inbox (
                msg_id      TEXT PRIMARY KEY,
                chat_id     TEXT NOT NULL,
                sender_id   TEXT NOT NULL,
                sender_name TEXT NOT NULL DEFAULT '',
                text        TEXT NOT NULL,
                at          INTEGER NOT NULL,
                chat_type   TEXT NOT NULL DEFAULT 'private',
                chat_name   TEXT NOT NULL DEFAULT '',
                kind        TEXT NOT NULL DEFAULT 'text',
                local_id    INTEGER NOT NULL DEFAULT 0,
                quote_text  TEXT NOT NULL DEFAULT '',
                quote_from  TEXT NOT NULL DEFAULT '',
                quote_mine  INTEGER NOT NULL DEFAULT 0,
                status      TEXT NOT NULL DEFAULT 'pending',
                attempts    INTEGER NOT NULL DEFAULT 0,
                error       TEXT,
                created_at  INTEGER NOT NULL,
                processing_since INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_inbox_chat_status ON inbox(chat_id, status, at);

            CREATE TABLE IF NOT EXISTS outbox (
                out_id     INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id    TEXT NOT NULL,
                text       TEXT NOT NULL,
                status     TEXT NOT NULL DEFAULT 'pending',
                attempts   INTEGER NOT NULL DEFAULT 0,
                error      TEXT,
                quote_text TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                next_at    INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, out_id);

            CREATE TABLE IF NOT EXISTS notices (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id    TEXT NOT NULL,
                text       TEXT NOT NULL,
                kind       TEXT NOT NULL DEFAULT 'lost',
                created_at INTEGER NOT NULL,
                taken      INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        self._migrate()

    def _migrate(self) -> None:
        """老库加字段：不能因为老文件就崩。"""
        columns = {row["name"] for row in self._db.execute("PRAGMA table_info(inbox)")}
        if "chat_type" not in columns:
            self._db.execute("ALTER TABLE inbox ADD COLUMN chat_type TEXT NOT NULL DEFAULT 'private'")
        if "kind" not in columns:
            self._db.execute("ALTER TABLE inbox ADD COLUMN kind TEXT NOT NULL DEFAULT 'text'")
        if "chat_name" not in columns:
            self._db.execute("ALTER TABLE inbox ADD COLUMN chat_name TEXT NOT NULL DEFAULT ''")
        notice_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(notices)")}
        if "kind" not in notice_columns:
            self._db.execute("ALTER TABLE notices ADD COLUMN kind TEXT NOT NULL DEFAULT 'lost'")
        if "local_id" not in columns:
            self._db.execute("ALTER TABLE inbox ADD COLUMN local_id INTEGER NOT NULL DEFAULT 0")
        # 引用回复：她得知道这条在回谁的哪句话
        if "quote_text" not in columns:
            self._db.execute("ALTER TABLE inbox ADD COLUMN quote_text TEXT NOT NULL DEFAULT ''")
        if "quote_from" not in columns:
            self._db.execute("ALTER TABLE inbox ADD COLUMN quote_from TEXT NOT NULL DEFAULT ''")
        if "quote_mine" not in columns:
            self._db.execute("ALTER TABLE inbox ADD COLUMN quote_mine INTEGER NOT NULL DEFAULT 0")
        # 2026-12-06 修：记下「什么时候被领走」。运行中回收陈旧 processing 要靠它；
        # 用 created_at 的话，积压很久的消息刚被领走就会被当成卡死回收、回两遍。
        if "processing_since" not in columns:
            try:
                self._db.execute(
                    "ALTER TABLE inbox ADD COLUMN processing_since INTEGER NOT NULL DEFAULT 0"
                )
            except sqlite3.Error:
                pass
        out_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(outbox)")}
        if "quote_text" not in out_columns:
            self._db.execute("ALTER TABLE outbox ADD COLUMN quote_text TEXT NOT NULL DEFAULT ''")
        # 2026-12-06 修：发送失败要退避，next_at 之前不捞；老库补一列
        if "next_at" not in out_columns:
            try:
                self._db.execute("ALTER TABLE outbox ADD COLUMN next_at INTEGER NOT NULL DEFAULT 0")
            except sqlite3.Error:
                pass

    # ---------- 会话映射 ----------

    def session_for(self, chat_id: str, now: int | None = None) -> str:
        """一个聊天对象 → 一个稳定的 session_id，第一次见面时分配。"""
        stamp = now or int(time.time() * 1000)
        with self._lock:
            row = self._db.execute(
                "SELECT session_id FROM sessions WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            if row:
                self._db.execute(
                    "UPDATE sessions SET last_seen = ? WHERE chat_id = ?", (stamp, chat_id)
                )
                return str(row["session_id"])
            session_id = f"feiyu-{chat_id}"
            self._db.execute(
                "INSERT INTO sessions (chat_id, session_id, created_at, last_seen) VALUES (?,?,?,?)",
                (chat_id, session_id, stamp, stamp),
            )
            return session_id

    # ---------- 收件箱 ----------

    def add_incoming(
        self,
        *,
        msg_id: str,
        chat_id: str,
        sender_id: str,
        sender_name: str,
        text: str,
        at: int,
        chat_type: str = "private",
        chat_name: str = "",
        kind: str = "text",
        local_id: int = 0,
        quote_text: str = "",
        quote_from: str = "",
        quote_mine: bool = False,
        status: str = STATUS_PENDING,
    ) -> bool:
        """写入一条收到的消息。已存在（同 msg_id）返回 False，表示重复投递。

        status 可以一进来就不是 pending——她睡着时的消息直接记为 asleep，
        调度器只会取 pending，所以那些消息永远不会被送进模型。
        """
        if not msg_id:
            msg_id = f"{chat_id}:{at}:{uuid.uuid4().hex[:8]}"
        with self._lock:
            try:
                self._db.execute(
                    """INSERT INTO inbox
                       (msg_id, chat_id, sender_id, sender_name, text, at, chat_type, chat_name,
                        kind, local_id, quote_text, quote_from, quote_mine, status, attempts,
                        created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)""",
                    (
                        msg_id,
                        chat_id,
                        sender_id,
                        sender_name,
                        text,
                        at,
                        chat_type,
                        chat_name,
                        kind,
                        int(local_id or 0),
                        quote_text,
                        quote_from,
                        1 if quote_mine else 0,
                        status,
                        int(time.time() * 1000),
                    ),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def claim_next(self, chat_id: str) -> Message | None:
        with self._lock:
            row = self._db.execute(
                """SELECT * FROM inbox
                   WHERE chat_id = ? AND status = 'pending'
                   ORDER BY at ASC, created_at ASC LIMIT 1""",
                (chat_id,),
            ).fetchone()
            if not row:
                return None
            updated = self._db.execute(
                "UPDATE inbox SET status = 'processing', processing_since = ? "
                "WHERE msg_id = ? AND status = 'pending'",
                (int(time.time() * 1000), row["msg_id"]),
            ).rowcount
            if updated != 1:
                return None
            return Message(
                msg_id=row["msg_id"],
                chat_id=row["chat_id"],
                sender_id=row["sender_id"],
                sender_name=row["sender_name"],
                text=row["text"],
                at=row["at"],
                attempts=row["attempts"],
                chat_type=str(row["chat_type"] or "private"),
                chat_name=str(row["chat_name"] or ""),
                kind=str(row["kind"] or "text"),
                local_id=int(row["local_id"] or 0),
                quote_text=str(row["quote_text"] or ""),
                quote_from=str(row["quote_from"] or ""),
                quote_mine=bool(row["quote_mine"]),
            )

    def claim_batch(self, chat_id: str, limit: int = 20) -> list[Message]:
        """一次把该会话积压的待处理消息全取出来（最多 limit 条），一起交给她。

        为什么成批：他会连着发好几条，一条条回就是「死人感」——
        她答第 1 条的时候第 2、3 条已经在他屏幕上了，显得她在自说自话。
        一次全给她，她就能把几件事放在一起理解、回一次。
        """
        wanted = max(1, int(limit))
        with self._lock:
            rows = self._db.execute(
                """SELECT * FROM inbox
                   WHERE chat_id = ? AND status = 'pending'
                   ORDER BY at ASC, created_at ASC LIMIT ?""",
                (chat_id, wanted),
            ).fetchall()
            if not rows:
                return []
            ids = [row["msg_id"] for row in rows]
            placeholders = ",".join("?" for _ in ids)
            self._db.execute(
                f"UPDATE inbox SET status = 'processing', processing_since = ?"
                f" WHERE status = 'pending' AND msg_id IN ({placeholders})",
                [int(time.time() * 1000), *ids],
            )
            return [
                Message(
                    msg_id=row["msg_id"],
                    chat_id=row["chat_id"],
                    sender_id=row["sender_id"],
                    sender_name=row["sender_name"],
                    text=row["text"],
                    at=row["at"],
                    attempts=row["attempts"],
                    chat_type=str(row["chat_type"] or "private"),
                    chat_name=str(row["chat_name"] or ""),
                    kind=str(row["kind"] or "text"),
                    local_id=int(row["local_id"] or 0),
                    quote_text=str(row["quote_text"] or ""),
                    quote_from=str(row["quote_from"] or ""),
                    quote_mine=bool(row["quote_mine"]),
                )
                for row in rows
            ]

    def count_pending(self, chat_id: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) AS n FROM inbox WHERE chat_id = ? AND status = 'pending'",
                (chat_id,),
            ).fetchone()
            return int(row["n"] if row else 0)

    def count_recent(self, chat_id: str, seconds: float = 60.0) -> int:
        """这个聊天最近多少秒进来了几条（不管处理没处理）。

        用来判断他是不是正在连着发：连着发的时候要多等一会儿攒成一批，
        只发一句的时候不该让他干等。
        """
        cutoff = int(time.time() - seconds) * 1000
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) AS n FROM inbox WHERE chat_id = ? AND at >= ?",
                (chat_id, cutoff),
            ).fetchone()
            return int(row["n"] if row else 0)

    def mark_done(self, msg_id: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE inbox SET status = 'done', processing_since = 0 WHERE msg_id = ?",
                (msg_id,),
            )

    def pending_messages(self, chat_id: str, limit: int = 200) -> list[Message]:
        """只读：把某个会话还没处理的消息拿出来看一眼，不改状态。

        她要「看全部」或者「只看某个群」时用这个——摊开给她看，
        不等于把这些消息算处理完，该谁回还是谁回。
        """
        with self._lock:
            rows = self._db.execute(
                """SELECT * FROM inbox
                   WHERE chat_id = ? AND status = 'pending'
                   ORDER BY at ASC, created_at ASC LIMIT ?""",
                (chat_id, max(1, int(limit))),
            ).fetchall()
            return [
                Message(
                    msg_id=row["msg_id"],
                    chat_id=row["chat_id"],
                    sender_id=row["sender_id"],
                    sender_name=row["sender_name"],
                    text=row["text"],
                    at=row["at"],
                    attempts=row["attempts"],
                    chat_type=str(row["chat_type"] or "private"),
                    chat_name=str(row["chat_name"] or ""),
                    kind=str(row["kind"] or "text"),
                    local_id=int(row["local_id"] or 0),
                    quote_text=str(row["quote_text"] or ""),
                    quote_from=str(row["quote_from"] or ""),
                    quote_mine=bool(row["quote_mine"]),
                )
                for row in rows
            ]

    def pending_chats(self) -> list[dict[str, Any]]:
        """哪些会话还有没处理的消息，各多少条（只读）。"""
        with self._lock:
            rows = self._db.execute(
                """SELECT chat_id, MAX(chat_name) AS chat_name, COUNT(*) AS n
                   FROM inbox WHERE status = 'pending'
                   GROUP BY chat_id ORDER BY MAX(at) DESC"""
            ).fetchall()
            return [
                {"chat_id": row["chat_id"], "chat_name": str(row["chat_name"] or ""), "n": int(row["n"])}
                for row in rows
            ]

    def mark_retry(self, msg_id: str, error: str, *, max_attempts: int = 3) -> str:
        """处理失败：没到上限就退回 pending，到了就标 failed。返回新状态。"""
        with self._lock:
            row = self._db.execute(
                "SELECT attempts, status FROM inbox WHERE msg_id = ?", (msg_id,)
            ).fetchone()
            # 2026-12-06 修：只退回还卡在 processing 的。worker 后半段已经 mark_done
            # 的消息，不能因为之后拼提示/入队出错又被捞回来重答一遍。
            if row and str(row["status"] or "") != STATUS_PROCESSING:
                return str(row["status"] or "")
            attempts = (row["attempts"] if row else 0) + 1
            status = STATUS_FAILED if attempts >= max_attempts else STATUS_PENDING
            self._db.execute(
                "UPDATE inbox SET status = ?, attempts = ?, error = ?, processing_since = 0"
                " WHERE msg_id = ? AND status = ?",
                (status, attempts, error[:500], msg_id, STATUS_PROCESSING),
            )
            return status

    def recover(self) -> int:
        """启动时把「处理中」的退回「待处理」——上次就是这么被杀的。"""
        with self._lock:
            count = self._db.execute(
                "UPDATE inbox SET status = 'pending', processing_since = 0 WHERE status = 'processing'"
            ).rowcount
            self._db.execute("UPDATE outbox SET status = 'pending' WHERE status = 'sending'")
            return count

    def recover_stale(self, minutes: float = 10.0) -> int:
        """运行中把卡太久的「处理中」退回「待处理」，返回退回几条。

        2026-12-06 修：worker 从 claim 到 mark_done 之间只要抛一次异常，这批消息就
        永远停在 processing；chats_with_pending() 只看 pending，之后再也没有 worker
        会来领它们。判据用领取时刻，不用 created_at——积压很久的消息刚被领走时
        不该被当成卡死，否则会被回收再领一遍、回两遍。
        """
        cutoff = int(time.time() * 1000) - max(0.0, float(minutes)) * 60_000
        with self._lock:
            return self._db.execute(
                "UPDATE inbox SET status = 'pending', processing_since = 0 "
                "WHERE status = 'processing' AND processing_since > 0 AND processing_since <= ?",
                (cutoff,),
            ).rowcount

    def chats_with_pending(self) -> list[str]:
        with self._lock:
            rows = self._db.execute(
                "SELECT DISTINCT chat_id FROM inbox WHERE status = 'pending'"
            ).fetchall()
            return [str(row["chat_id"]) for row in rows]

    # ---------- 睡着时攒下的 ----------

    def drain_asleep(self, chat_id: str | None = None) -> tuple[int, str]:
        """结算她睡着期间收到的消息：返回（条数, 最后一条的摘要），并把它们标成 skipped。

        为什么要「结算」而不是一直留着：留着的话，她一醒就会被几十条旧消息
        同时触发，逐条回一遍既没意义又烧钱。告诉她「有这回事」就够了。

        chat_id 传 None 表示所有会话一起结算——计数要算全，
        否则「这期间有 3 条没回」只数主人这一条线，等于骗她。
        """
        with self._lock:
            if chat_id is None:
                rows = self._db.execute(
                    "SELECT text FROM inbox WHERE status = ? ORDER BY at ASC",
                    (STATUS_ASLEEP,),
                ).fetchall()
                if rows:
                    self._db.execute(
                        "UPDATE inbox SET status = ? WHERE status = ?",
                        (STATUS_SKIPPED, STATUS_ASLEEP),
                    )
            else:
                rows = self._db.execute(
                    "SELECT text FROM inbox WHERE chat_id = ? AND status = ? ORDER BY at ASC",
                    (chat_id, STATUS_ASLEEP),
                ).fetchall()
                if rows:
                    self._db.execute(
                        "UPDATE inbox SET status = ? WHERE chat_id = ? AND status = ?",
                        (STATUS_SKIPPED, chat_id, STATUS_ASLEEP),
                    )
            if not rows:
                return 0, ""
            last = str(rows[-1]["text"] or "").strip()
            return len(rows), last

    # ---------- 发件箱 ----------

    def enqueue_outgoing(self, chat_id: str, text: str, *, quote_text: str = "") -> int:
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO outbox (chat_id, text, status, quote_text, created_at) VALUES (?,?,?,?,?)",
                (chat_id, text, STATUS_PENDING, quote_text or "", int(time.time() * 1000)),
            )
            return int(cursor.lastrowid)

    def claim_outgoing(self) -> Outgoing | None:
        with self._lock:
            # 2026-12-06 修：失败过的那条要等到 next_at，别 0.2 秒后又立刻捞回来
            now = int(time.time() * 1000)
            row = self._db.execute(
                "SELECT * FROM outbox WHERE status = 'pending' AND next_at <= ?"
                " ORDER BY out_id ASC LIMIT 1",
                (now,),
            ).fetchone()
            if not row:
                return None
            updated = self._db.execute(
                "UPDATE outbox SET status = 'sending' WHERE out_id = ? AND status = 'pending'",
                (row["out_id"],),
            ).rowcount
            if updated != 1:
                return None
            return Outgoing(
                out_id=int(row["out_id"]),
                chat_id=str(row["chat_id"]),
                text=str(row["text"]),
                attempts=int(row["attempts"]),
                quote_text=str(row["quote_text"] or ""),
            )

    def mark_out_sent(self, out_id: int) -> None:
        with self._lock:
            self._db.execute("UPDATE outbox SET status = 'sent' WHERE out_id = ?", (out_id,))

    def mark_out_retry(self, out_id: int, error: str, *, max_attempts: int = 3) -> str:
        """发送失败：没到上限就重试，到了就标 failed。返回新状态。"""
        with self._lock:
            row = self._db.execute(
                "SELECT attempts FROM outbox WHERE out_id = ?", (out_id,)
            ).fetchone()
            attempts = (row["attempts"] if row else 0) + 1
            status = "failed" if attempts >= max_attempts else "pending"
            # 2026-12-06 修：失败后退避（5 秒、20 秒、80 秒…）。以前改回 pending 后
            # 发送循环 0.2 秒就捞回来，三次十几秒打完——微信被收进托盘这种几十秒
            # 就恢复的故障会被判成永久失败。
            delay = 5 * (4 ** max(0, attempts - 1))
            next_at = int(time.time() * 1000) + delay * 1000
            self._db.execute(
                "UPDATE outbox SET status = ?, attempts = ?, error = ?, next_at = ? WHERE out_id = ?",
                (status, attempts, error[:500], next_at, out_id),
            )
            return status

    def update_out_text(self, out_id: int, text: str) -> None:
        """把一条待发正文改掉。

        2026-12-06 修：[[img:...]] 的图在第一次尝试时已经单独发过；标记必须从库里
        摘掉，否则发送失败重试时会重新解析正文、把同一张图再发一遍。
        """
        with self._lock:
            self._db.execute(
                "UPDATE outbox SET text = ? WHERE out_id = ?", (str(text), int(out_id))
            )

    # ---------- 未送达通知 ----------

    def add_notice(self, chat_id: str, text: str, *, kind: str = "lost") -> None:
        """记下一条要告诉她的事。

        kind='lost'：这句话没发出去——下一轮得说清楚，否则她会以为对方在无视她。
        kind='info'：一件与她有关的事实（例如她睡了多久），不是她说过的话。
        两种措辞完全不能混：把「你睡着了 90 分钟」说成「你刚才说的…没发出去」，
        她会以为自己失忆了。
        """
        with self._lock:
            self._db.execute(
                "INSERT INTO notices (chat_id, text, kind, created_at) VALUES (?,?,?,?)",
                (chat_id, text, kind, int(time.time() * 1000)),
            )

    def take_notices(self, chat_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, text, kind FROM notices WHERE chat_id = ? AND taken = 0 ORDER BY id ASC",
                (chat_id,),
            ).fetchall()
            if not rows:
                return []
            self._db.executemany(
                "UPDATE notices SET taken = 1 WHERE id = ?", [(row["id"],) for row in rows]
            )
            return [{"kind": str(row["kind"] or "lost"), "text": str(row["text"])} for row in rows]

    def take_all_notices(self, exclude_chat: str = "") -> list[dict]:
        """别处没发出去的话也要让她知道：她在哪个聊天开口都能听到。

        以前只取当前会话的提醒，结果她在群里说话时，私聊那句没发出去的事
        永远没人告诉她——她以为发出去了。
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT id, chat_id, text, kind FROM notices WHERE taken = 0 AND chat_id <> ? ORDER BY id ASC",
                (exclude_chat,),
            ).fetchall()
            if not rows:
                return []
            self._db.executemany(
                "UPDATE notices SET taken = 1 WHERE id = ?", [(row["id"],) for row in rows]
            )
            return [
                {
                    "kind": str(row["kind"] or "lost"),
                    "text": str(row["text"]),
                    "chat_id": str(row["chat_id"]),
                }
                for row in rows
            ]

    def recent_incoming(self, chat_id: str, limit: int = 50) -> list[Message]:
        """最近收到的消息（只读，倒序给我，调用方自己转正序也行）。

        她要引用某句话时用：按几个字回库里找原话，不靠猜。
        """
        with self._lock:
            rows = self._db.execute(
                """SELECT * FROM inbox WHERE chat_id = ?
                   ORDER BY at DESC, created_at DESC LIMIT ?""",
                (chat_id, max(1, int(limit))),
            ).fetchall()
            return [
                Message(
                    msg_id=row["msg_id"],
                    chat_id=row["chat_id"],
                    sender_id=row["sender_id"],
                    sender_name=row["sender_name"],
                    text=row["text"],
                    at=row["at"],
                    attempts=row["attempts"],
                    chat_type=str(row["chat_type"] or "private"),
                    chat_name=str(row["chat_name"] or ""),
                    kind=str(row["kind"] or "text"),
                    local_id=int(row["local_id"] or 0),
                    quote_text=str(row["quote_text"] or ""),
                    quote_from=str(row["quote_from"] or ""),
                    quote_mine=bool(row["quote_mine"]),
                )
                for row in rows
            ]

    # ---------- 观测 ----------

    def last_inbound_at(self, chat_id: str) -> int:
        """这个会话里，对方最后一次说话是什么时候（毫秒）。没有就 0。

        主动性靠它判断「他多久没理我了」——不能靠猜。
        """
        with self._lock:
            row = self._db.execute(
                "SELECT MAX(at) AS latest FROM inbox WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        return int(row["latest"] or 0) if row else 0

    def has_pending(self, chat_id: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM inbox WHERE chat_id = ? AND status IN ('pending','processing') LIMIT 1",
                (chat_id,),
            ).fetchone()
        return row is not None

    def stats(self) -> dict[str, Any]:
        with self._lock:
            def count(table: str, where: str = "") -> int:
                sql = f"SELECT COUNT(*) AS n FROM {table} {where}"
                return int(self._db.execute(sql).fetchone()["n"])

            return {
                "sessions": count("sessions"),
                "inbox_pending": count("inbox", "WHERE status='pending'"),
                "inbox_done": count("inbox", "WHERE status='done'"),
                "inbox_failed": count("inbox", "WHERE status='failed'"),
                "inbox_asleep": count("inbox", "WHERE status='asleep'"),
                "inbox_skipped": count("inbox", "WHERE status='skipped'"),
                "outbox_pending": count("outbox", "WHERE status='pending'"),
                "outbox_sent": count("outbox", "WHERE status='sent'"),
            }

    def dump_inbox(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT msg_id, chat_id, text, status, attempts, error FROM inbox ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    def dump_outbox(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT out_id, chat_id, text, status, attempts, error FROM outbox ORDER BY out_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    def close(self) -> None:
        with self._lock:
            self._db.close()


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
