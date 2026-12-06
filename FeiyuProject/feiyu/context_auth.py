"""她想大改核心区时，请你点头的那一段。

**密钥就是管理员那把**（2026-11-22 主人定）：不要另造一串数字。
你在面板里设的那个密钥，既能开管理员通道，也能放行她的大改——同一个东西。

流程只有一条：

  她提交大改（插件写 data/context/requests/*.json）
      ↓
  改动量 ≥15% → 不执行，桥接发你一条微信：动了百分之几、她说的理由
      ↓
  你回那把密钥 → 放行，改一次
  你回「拒绝」→ 丢掉
  你回别的 → 当普通聊天，什么都不变

几条硬规矩：
  - 一次放行只换一次修改，改完就作废
  - 30 分钟没回就过期，过期不占额度
  - 24 小时最多放行 10 次
  - 只认你私聊里发的，别人发的一律不算

为什么密钥那一行必须在这里被吃掉、不能漏给她：
它要是进了她的对话历史，就等于把密码写进了她的记忆和日志里。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

AUTH_TTL_SECONDS = 1800
QUOTA_PER_24H = 10
REFUSE_WORDS = {"拒绝", "别改", "不许改", "不同意", "不改"}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _read_json(path: Path, fallback: Any = None) -> Any:
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return fallback


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), "utf-8")
    temporary.replace(path)


class ContextAuth:
    """把「她想大改」变成「主人说可以」的那一段。"""

    def __init__(
        self,
        *,
        root: str | Path,
        owner_chat_id: str | None,
        compactor: Any,
        send: Callable[[str, str], Any],
        verify_key: Callable[[str], bool] | None = None,
        log: Callable[..., None] = lambda *a, **k: None,
    ) -> None:
        self.root = Path(root)
        self.dir = self.root / "data" / "context"
        self.pending_path = self.dir / "auth-pending.json"
        self.quota_path = self.dir / "auth-quota.json"
        self.owner_chat_id = owner_chat_id or ""
        self.compactor = compactor
        self.send = send
        # 校验用的就是管理员那把密钥，这里只拿一个回调，不碰它的存储
        self.verify_key = verify_key
        self.log = log
        self.dir.mkdir(parents=True, exist_ok=True)

    # ---------- 额度 ----------

    def _quota_used(self) -> int:
        value = _read_json(self.quota_path, {})
        rows = value.get("replies") if isinstance(value, dict) else None
        if not isinstance(rows, list):
            return 0
        cutoff = _now_ms() - 24 * 3600 * 1000
        return len([row for row in rows if isinstance(row, (int, float)) and row >= cutoff])

    def _quota_note(self) -> None:
        value = _read_json(self.quota_path, {})
        rows = value.get("replies") if isinstance(value, dict) else []
        rows = rows if isinstance(rows, list) else []
        now = _now_ms()
        rows = [row for row in rows if isinstance(row, (int, float)) and row >= now - 24 * 3600 * 1000]
        rows.append(now)
        _write_json(self.quota_path, {"replies": rows})

    # ---------- 等回话的状态 ----------

    def waiting(self) -> dict[str, Any] | None:
        """有没有一条还没回的大改（没过期、对应的大改还挂着）。"""
        record = _read_json(self.pending_path, None)
        if not isinstance(record, dict):
            return None
        if record.get("quota_noted"):
            # 额度用完时写的那条只是「已经告诉你一声」的记号，不在等回话
            return None
        if int(record.get("expires_at") or 0) <= _now_ms():
            return None
        return record

    def _clear(self) -> None:
        try:
            self.pending_path.unlink()
        except Exception:
            pass

    # ---------- 发通知 ----------

    def announce(self) -> bool:
        """有新的大改挂着、还没通知过，就发一条。返回是否发了。"""
        if not self.owner_chat_id or self.compactor is None:
            return False
        try:
            pending = self.compactor.pending_auth()
        except Exception:
            return False
        if not pending:
            self._clear()
            return False

        existing = _read_json(self.pending_path, None)
        if isinstance(existing, dict) and existing.get("pending_id") == pending.get("id"):
            if int(existing.get("expires_at") or 0) > _now_ms():
                return False

        pct = round(float(pending.get("ratio") or 0) * 100)

        if self._quota_used() >= QUOTA_PER_24H:
            _write_json(
                self.pending_path,
                {"quota_noted": True, "pending_id": pending.get("id"), "expires_at": _now_ms() + 60_000},
            )
            self.send(
                self.owner_chat_id,
                f"她想大改核心区（动 {pct}%），但今天 10 次已经放行完了，先挂在这儿。",
            )
            return True

        _write_json(
            self.pending_path,
            {
                "pending_id": pending.get("id"),
                "created_at": _now_ms(),
                "expires_at": _now_ms() + AUTH_TTL_SECONDS * 1000,
            },
        )
        reason = str(pending.get("reason") or "").strip()
        lines = [f"她想大改核心区（动了 {pct}%）。"]
        if reason:
            lines.append(f"她说的理由：{reason}")
        lines.append("要放行就回你的管理密钥（就是开机用的那个）。")
        lines.append("不想让她改就回「拒绝」；回别的当没这回事。30 分钟内有效。")
        self.send(self.owner_chat_id, "\n".join(lines))
        self.log("授权", f"已通知主人（动 {pct}%，pending={pending.get('id')}）")
        return True

    # ---------- 接主人的回话 ----------

    def handle(self, *, chat_id: str, sender_id: str, text: str) -> str | None:
        """只有「正在等回话」的时候才拦消息，其它时候一个字都不碰。"""
        if not self.owner_chat_id or chat_id != self.owner_chat_id:
            return None
        if self.waiting() is None:
            # 没在等回话：密钥该去开管理员通道就去，别在这儿被截胡
            return None
        value = str(text or "").strip()
        if not value:
            return None
        if value in REFUSE_WORDS:
            return self._refuse()
        if self.verify_key is not None and self.verify_key(value):
            return self._approve()
        # 其余的当普通聊天放行——她该怎么答怎么答
        return None

    def _approve(self) -> str:
        self._quota_note()
        try:
            result = self.compactor.resolve_auth(True) if self.compactor else {"ok": False}
        except Exception as exc:  # noqa: BLE001
            self.log("授权", f"放行时出错：{type(exc).__name__}: {exc}")
            return f"我这边放行出错了：{exc}"
        self._clear()
        if not result.get("ok"):
            return "已经没有挂着的改动了。"
        applied = (result.get("result") or {}).get("status")
        if applied == "applied":
            self.log("授权", "主人放行，重写已执行")
            return "放行了，我改完了。"
        self.log("授权", f"放行但没执行：{applied}")
        return "放行了，但这次没改成，我再看看。"

    def _refuse(self) -> str:
        try:
            result = self.compactor.resolve_auth(False) if self.compactor else {"ok": False}
        except Exception as exc:  # noqa: BLE001
            return f"我这边出错了：{exc}"
        self._clear()
        if not result.get("ok"):
            return "现在没有等我授权的改动。"
        self.log("授权", "主人拒绝，重写已丢弃")
        return "好，那我先不改。"
