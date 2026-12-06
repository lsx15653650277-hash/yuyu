"""抖音阅读的本地账本：看过什么、编号对应谁、缓存、图片额度。

一个独立的 SQLite 文件：``data/douyin/douyin.sqlite``。
不碰 ``data/memory/feiyu.db``，也不碰 ``data/bridge.sqlite``——新模块自己一层，
出问题删掉这个文件就能回到「什么都没看过」。
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import DATA_DIR

DB_PATH = DATA_DIR / "douyin.sqlite"

# 默认用 DELETE 日志（最稳）。测试机上有一种「删不掉 journal」的运行环境，
# 那种情况下 sqlite 每次事务都会回滚，表现为表建了又没建。留一个开关给测试用。
JOURNAL_MODE = os.environ.get("FEIYU_DOUYIN_JOURNAL", "").strip().upper()


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_key() -> str:
    return datetime.now().strftime("%Y-%m-%d")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS works (
    aweme_id        TEXT PRIMARY KEY,
    author          TEXT,
    kind            TEXT,
    title           TEXT,
    text_len        INTEGER,
    digg            INTEGER,
    comment_count   INTEGER,
    image_count     INTEGER,
    first_seen_at   TEXT,
    last_seen_at    TEXT,
    read_at         TEXT
);
CREATE TABLE IF NOT EXISTS catalog (
    batch_id   TEXT,
    seq        INTEGER,
    aweme_id   TEXT,
    created_at TEXT,
    PRIMARY KEY (batch_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_catalog_seq ON catalog(seq);
CREATE TABLE IF NOT EXISTS detail_cache (
    aweme_id   TEXT PRIMARY KEY,
    detail     TEXT,
    fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS comments_cache (
    aweme_id   TEXT PRIMARY KEY,
    comments   TEXT,
    limit_n    INTEGER,
    fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS image_cache (
    cache_key   TEXT PRIMARY KEY,
    aweme_id    TEXT,
    idx         INTEGER,
    url         TEXT,
    file_path   TEXT,
    description TEXT,
    mode        TEXT,
    day         TEXT,
    created_at  TEXT
);
CREATE TABLE IF NOT EXISTS usage_counter (
    day  TEXT,
    kind TEXT,
    n    INTEGER,
    PRIMARY KEY (day, kind)
);
CREATE TABLE IF NOT EXISTS scan_state (
    id            INTEGER PRIMARY KEY,
    cursor        TEXT,
    refresh_index INTEGER,
    source        TEXT,
    author        TEXT,
    updated_at    TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    at     TEXT,
    kind   TEXT,
    detail TEXT
);
"""


class DouyinStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path or DB_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        self.conn.execute("PRAGMA busy_timeout=5000")
        if JOURNAL_MODE:
            try:
                self.conn.execute(f"PRAGMA journal_mode={JOURNAL_MODE}")
            except sqlite3.Error:
                pass
        self.conn.executescript(_SCHEMA)

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "DouyinStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---------- 事件 ----------

    def log_event(self, kind: str, detail: str) -> None:
        """本地留痕：额度、失败、拦截都记一笔，不依赖 DSH 日志。"""
        try:
            self.conn.execute(
                "INSERT INTO events (at, kind, detail) VALUES (?,?,?)", (now_text(), kind, detail[:500])
            )
        except Exception:  # noqa: BLE001
            pass

    # ---------- 作品 ----------

    def seen_recently(self, aweme_id: str, window_hours: int) -> bool:
        row = self.conn.execute(
            "SELECT last_seen_at FROM works WHERE aweme_id=?", (aweme_id,)
        ).fetchone()
        if not row or not row[0]:
            return False
        try:
            stamp = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return False
        return stamp >= datetime.now() - timedelta(hours=max(0, window_hours))

    def get_work(self, aweme_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT title, author FROM works WHERE aweme_id = ?", (str(aweme_id),)
        ).fetchone()
        if not row:
            return None
        return {"title": row[0], "author": row[1]}

    def remember_work(self, item: dict[str, Any]) -> None:
        aweme_id = item["aweme_id"]
        at = now_text()
        self.conn.execute(
            """
            INSERT INTO works (aweme_id, author, kind, title, text_len, digg, comment_count,
                               image_count, first_seen_at, last_seen_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(aweme_id) DO UPDATE SET
                author=excluded.author, kind=excluded.kind, title=excluded.title,
                text_len=excluded.text_len, digg=excluded.digg,
                comment_count=excluded.comment_count, image_count=excluded.image_count,
                last_seen_at=excluded.last_seen_at
            """,
            (
                aweme_id,
                item.get("author"),
                item.get("kind"),
                item.get("title"),
                item.get("text_len"),
                item.get("digg"),
                item.get("comment_count"),
                item.get("image_count"),
                at,
                at,
            ),
        )

    def mark_read(self, aweme_id: str) -> None:
        self.conn.execute(
            "UPDATE works SET read_at=? WHERE aweme_id=? AND read_at IS NULL", (now_text(), aweme_id)
        )

    def unread(self, limit: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT aweme_id, title FROM works WHERE read_at IS NULL ORDER BY last_seen_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [{"aweme_id": row[0], "title": row[1]} for row in rows]

    # ---------- 目录编号 ----------

    def new_batch(self, batch_id: str) -> None:
        self.conn.execute("DELETE FROM catalog WHERE batch_id<>?", (batch_id,))

    def add_catalog(self, batch_id: str, seq: int, aweme_id: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO catalog (batch_id, seq, aweme_id, created_at) VALUES (?,?,?,?)",
            (batch_id, seq, aweme_id, now_text()),
        )

    def resolve(self, token: str) -> str | None:
        """把「001」或完整的 aweme_id 换成作品 ID。过期编号返回 None。"""
        token = token.strip()
        if not token:
            return None
        if token.isdigit() and len(token) >= 15:
            return token
        if token.isdigit():
            row = self.conn.execute(
                "SELECT aweme_id FROM catalog WHERE seq=? ORDER BY created_at DESC LIMIT 1",
                (int(token),),
            ).fetchone()
            return row[0] if row else None
        return None

    def seq_of(self, aweme_id: str) -> int | None:
        """反查它在最近一批目录里的编号，深读时好让她对得上。"""
        row = self.conn.execute(
            "SELECT seq FROM catalog WHERE aweme_id=? ORDER BY created_at DESC LIMIT 1",
            (aweme_id,),
        ).fetchone()
        return int(row[0]) if row else None

    # ---------- 缓存 ----------

    def cached_detail(self, aweme_id: str, ttl_minutes: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT detail, fetched_at FROM detail_cache WHERE aweme_id=?", (aweme_id,)
        ).fetchone()
        if not row or _stale(row[1], ttl_minutes):
            return None
        try:
            data = json.loads(row[0])
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            return None

    def cache_detail(self, aweme_id: str, detail: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO detail_cache (aweme_id, detail, fetched_at) VALUES (?,?,?)",
            (aweme_id, json.dumps(detail, ensure_ascii=False), now_text()),
        )

    def cached_comments(self, aweme_id: str, limit: int, ttl_minutes: int) -> list[dict[str, Any]] | None:
        row = self.conn.execute(
            "SELECT comments, limit_n, fetched_at FROM comments_cache WHERE aweme_id=?", (aweme_id,)
        ).fetchone()
        if not row or _stale(row[2], ttl_minutes):
            return None
        if int(row[1] or 0) < limit:
            return None  # 上次拿得比这次少，不够用
        try:
            data = json.loads(row[0])
            return data if isinstance(data, list) else None
        except json.JSONDecodeError:
            return None

    def cache_comments(self, aweme_id: str, comments: list[dict[str, Any]], limit: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO comments_cache (aweme_id, comments, limit_n, fetched_at) VALUES (?,?,?,?)",
            (aweme_id, json.dumps(comments, ensure_ascii=False), int(limit), now_text()),
        )

    def cached_image(self, cache_key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT file_path, description, mode FROM image_cache WHERE cache_key=?", (cache_key,)
        ).fetchone()
        if not row:
            return None
        return {"file_path": row[0], "description": row[1], "mode": row[2]}

    def cache_image(self, cache_key: str, aweme_id: str, idx: int, url: str, *,
                    file_path: str = "", description: str = "", mode: str = "") -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO image_cache
                (cache_key, aweme_id, idx, url, file_path, description, mode, day, created_at)
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (cache_key, aweme_id, idx, url, file_path, description, mode, today_key(), now_text()),
        )

    # ---------- 额度 ----------

    def used(self, kind: str, day: str | None = None) -> int:
        row = self.conn.execute(
            "SELECT n FROM usage_counter WHERE day=? AND kind=?", (day or today_key(), kind)
        ).fetchone()
        return int(row[0]) if row else 0

    def consume(self, kind: str, n: int, limit: int) -> tuple[bool, int]:
        """先扣额度再干活。返回 (是否通过, 今天已用)。"""
        if n <= 0:
            return True, self.used(kind)
        day = today_key()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT n FROM usage_counter WHERE day=? AND kind=?", (day, kind)
            ).fetchone()
            used = int(row[0]) if row else 0
            if used + n > limit:
                self.conn.execute("ROLLBACK")
                return False, used
            if row:
                self.conn.execute(
                    "UPDATE usage_counter SET n=? WHERE day=? AND kind=?", (used + n, day, kind)
                )
            else:
                self.conn.execute(
                    "INSERT INTO usage_counter (day, kind, n) VALUES (?,?,?)", (day, kind, used + n)
                )
            self.conn.execute("COMMIT")
            return True, used + n
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def bump(self, kind: str, n: int = 1) -> int:
        """只记一笔用量，不设上限（扫描/深读不限额，留个数看流水）。返回今天累计。"""
        if n <= 0:
            return self.used(kind)
        day = today_key()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT n FROM usage_counter WHERE day=? AND kind=?", (day, kind)
            ).fetchone()
            used = int(row[0]) if row else 0
            if row:
                self.conn.execute(
                    "UPDATE usage_counter SET n=? WHERE day=? AND kind=?", (used + n, day, kind)
                )
            else:
                self.conn.execute(
                    "INSERT INTO usage_counter (day, kind, n) VALUES (?,?,?)", (day, kind, used + n)
                )
            self.conn.execute("COMMIT")
            return used + n
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def refund(self, kind: str, n: int = 1) -> None:
        """没干成就把额度退回去——不能因为一次下载失败让她白少一张。"""
        if n <= 0:
            return
        day = today_key()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT n FROM usage_counter WHERE day=? AND kind=?", (day, kind)
            ).fetchone()
            if row:
                self.conn.execute(
                    "UPDATE usage_counter SET n=? WHERE day=? AND kind=?",
                    (max(0, int(row[0]) - n), day, kind),
                )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    # ---------- 扫描水位 ----------

    def next_refresh_index(self, source: str, author: str | None) -> int:
        row = self.conn.execute(
            "SELECT refresh_index FROM scan_state WHERE id=1 AND source=? AND author IS ?",
            (source, author),
        ).fetchone()
        base = int(row[0]) if row else 0
        return base + 1

    def save_refresh_index(self, source: str, author: str | None, index: int) -> None:
        self.conn.execute(
            """
            INSERT INTO scan_state (id, cursor, refresh_index, source, author, updated_at)
            VALUES (1, '', ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET refresh_index=excluded.refresh_index,
                source=excluded.source, author=excluded.author, updated_at=excluded.updated_at
            """,
            (int(index), source, author, now_text()),
        )


def _stale(stamp: str | None, ttl_minutes: int) -> bool:
    if not stamp:
        return True
    if ttl_minutes <= 0:
        return True
    try:
        parsed = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return True
    return parsed < datetime.now() - timedelta(minutes=ttl_minutes)
