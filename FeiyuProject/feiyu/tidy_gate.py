"""她自己的清理（压缩上下文）：她自己定，只告知主人，不请示。

设计见 E:\\鱼空间\\她自己的清理-设计.md。这里只做桥接这一侧：

  她提交（插件写 data/tidy/requests/*.json）
      ↓
  桥接 5 秒内看到，直接执行：摘要进长期记忆、写 current.json
      ↓
  给主人发一条「我整理完了，摘要是这样」的告知（不是问句）

2026-11-22 主人改的规矩（以前是「回两次同意才执行」）：
  **压缩是她的自由，不设授权。** 主人原话：「你自己决定压缩呀…你压缩不用和我说」
  「不应该有权限的」。所以这里不再有两步确认，主人回「同意」也不再是通行证。

还留着的：
  - 撤销整理（回滚到上一份摘要）
  - 整理 关 / 整理 开 / 整理 每天最多 N（管理员开关，插件那边读 admin.json 拒绝提交）
  - 超过 10 分钟没执行掉的请求作废，不补做（桥接停过一阵的话，别翻出几天前的摘要）
  - 只认主人私聊，别人说的不算
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

STEP_SECONDS = 300
# 一个请求最多等多久还没被执行掉。正常情况下 5 秒内就跑完了，这个上限只为
# 「桥接停了一晚上」兜底：别在第二天早上翻出昨晚那份摘要替她做决定。
STALE_SECONDS = 600
CONTEXT_WINDOW = 262144


def _now_ms() -> int:
    return int(time.time() * 1000)


def _created_ms(item: dict) -> int:
    """请求是什么时候提交的（毫秒）。

    为什么不能直接读 createdAtMs：插件当时只写了 ISO 格式的 createdAt，
    `int(item.get("createdAtMs") or 0)` 就得到 0，`now - 0` 永远大于超时线，
    于是请求刚落地就被判「超时作废」——2026-11-22 00:03 那次就是这么灭的：
    主人的「同意」全打在空气上，她只能说「没有在等确认的整理」。
    所以这里按 显式毫秒 → ISO → 文件修改时间 的顺序兜底，一个都不信 0。
    """
    raw = item.get("createdAtMs")
    try:
        value = int(raw)
        if value > 0:
            return value
    except (TypeError, ValueError):
        pass
    text = str(item.get("createdAt") or "").strip()
    if text:
        try:
            return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            pass
    path = item.get("_path")
    if path:
        try:
            return int(Path(path).stat().st_mtime * 1000)
        except OSError:
            pass
    return _now_ms()


def _stamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%m-%d %H:%M")


class TidyGate:
    def __init__(
        self,
        *,
        root: str | Path,
        owner_chat_id: str,
        store,
        log: Callable[[str, str], None] | None = None,
        step_seconds: int = STEP_SECONDS,
        context_window: int = CONTEXT_WINDOW,
        session_id: str = "",
        on_execute: Callable[[dict], None] | None = None,
    ) -> None:
        self.root = Path(root)
        self.dir = self.root / "data" / "tidy"
        self.requests_dir = self.dir / "requests"
        self.snapshots_dir = self.dir / "snapshots"
        self.owner_chat_id = owner_chat_id
        self.store = store
        self.log = log or (lambda tag, message: None)
        self.step_ms = step_seconds * 1000
        self.context_window = context_window
        # 只认她自己那条命的账：测试会话、别的会话的行都不算（否则占用会算成 1%）
        self.session_id = session_id
        # 授权通过之后做的事：把她的摘要写进长期记忆（桥接那边接上记忆库）
        self.on_execute = on_execute
        for path in (self.requests_dir, self.snapshots_dir):
            path.mkdir(parents=True, exist_ok=True)

    # ---------- 文件 ----------

    def _read(self, path: Path, fallback: Any = None) -> Any:
        try:
            return json.loads(path.read_text("utf-8"))
        except Exception:
            return fallback

    def _write(self, path: Path, value: Any) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(path)

    def _items(self) -> list[dict]:
        items = []
        for path in self.requests_dir.glob("*.json"):
            item = self._read(path)
            if isinstance(item, dict):
                item["_path"] = str(path)
                items.append(item)
        items.sort(key=lambda item: str(item.get("createdAt", "")))
        return items

    def _save(self, item: dict) -> None:
        path = Path(item.pop("_path"))
        self._write(path, item)
        item["_path"] = str(path)

    def _append_log(self, entry: dict) -> None:
        try:
            with (self.root / "data" / "tidy-log.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _admin_path(self) -> Path:
        return self.dir / "admin.json"

    def _admin(self) -> dict:
        value = self._read(self._admin_path(), {})
        return value if isinstance(value, dict) else {}

    # ---------- 上下文占用 ----------

    def refresh_context(self) -> float | None:
        """从账本最后一笔算出「记事本多满」：prompt token / 窗口。

        账本每行是 hit + miss（缓存命中 + 未命中的输入），加起来就是这一轮发出去的 prompt 大小。
        """
        ledger = self.root / "data" / "wallet.jsonl"
        try:
            lines = ledger.read_text("utf-8").splitlines()
        except Exception:
            return None
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except Exception:
                continue
            if not str(row.get("session", "")).startswith("feiyu-"):
                continue
            if self.session_id and row.get("session") != self.session_id:
                continue
            prompt = int(row.get("hit") or 0) + int(row.get("miss") or 0)
            if prompt <= 0:
                continue
            pct = min(100.0, prompt / self.context_window * 100.0)
            try:
                self._write(
                    self.dir / "context.json",
                    {"pct": round(pct, 1), "promptTokens": prompt, "at": _now_ms()},
                )
            except Exception:
                return None
            return pct
        # 她还没说过话（或者账本里只有测试会话）：占用就是「还不知道」，
        # 不要留一个上次算出来的旧值骗她自己。
        try:
            self._write(
                self.dir / "context.json",
                {"pct": None, "promptTokens": 0, "at": _now_ms()},
            )
        except Exception:
            pass
        return None

    # ---------- 发消息 ----------

    def _tell_owner(self, text: str) -> None:
        if not self.owner_chat_id:
            return
        try:
            self.store.enqueue_outgoing(self.owner_chat_id, text)
            self.log("整理", f"已排队发给主人：{text.splitlines()[0][:40]}")
        except Exception as exc:  # noqa: BLE001
            self.log("整理", f"发不出去：{type(exc).__name__}: {exc}")

    # ---------- 轮询 ----------

    def poll(self) -> None:
        self.refresh_context()
        now = _now_ms()
        for item in self._items():
            # 新的请求只有这一种状态；done / cancelled / expired 都跳过
            if item.get("stage") != "awaiting-1st-approval":
                continue
            if item.get("askedAt"):
                continue
            if now - _created_ms(item) > STALE_SECONDS * 1000:
                item["stage"] = "expired"
                item["expiredAt"] = now
                self._save(item)
                self.log("整理", f"请求 {item.get('id')} 放太久，作废不补做")
                continue
            # 她说要整理就直接整理：不请示，也不通报
            # （主人 2026-11-22：「不用给我每次说压碎了啥」）
            self._execute(item)
            item["askedAt"] = now
            item["stageAt"] = now
            self._save(item)

    def loop(self, stop_event=None) -> None:
        while True:
            if stop_event is not None and stop_event.is_set():
                return
            try:
                self.poll()
            except Exception as exc:  # noqa: BLE001
                self.log("整理", f"轮询出错：{type(exc).__name__}: {exc}")
            time.sleep(5)

    # ---------- 主人这一侧 ----------

    def handle(self, chat_id: str, sender_id: str, text: str) -> str | None:
        """主人私聊里的指令。返回要回的文本；不是我们的指令就返回 None。"""
        if not self.owner_chat_id or chat_id != self.owner_chat_id:
            return None
        word = str(text or "").strip()
        if not word:
            return None

        admin = self._admin()

        # 管理员开关
        for prefix in ("整理 关", "整理关", "整理 开", "整理开"):
            if word.startswith(prefix):
                enabled = "关" not in prefix
                admin["enabled"] = enabled
                self._write(self._admin_path(), admin)
                self._append_log({"at": _now_ms(), "event": "admin", "enabled": enabled})
                return "整理已经关掉了。她再提，工具会直接拒绝。" if not enabled else "整理开回来了。"
        if word.startswith("整理 每天最多") or word.startswith("整理每天最多"):
            digits = "".join(ch for ch in word if ch.isdigit())
            admin["dailyMax"] = int(digits) if digits else 0
            self._write(self._admin_path(), admin)
            return f"好，每天最多 {admin['dailyMax']} 次。" if admin["dailyMax"] else "好，不限次数。"

        if word.startswith("撤销整理"):
            return self._undo()

        # 「同意」不再是通行证：压缩是她自己的事，这里一个字都不回，
        # 让它当成普通聊天落到她那儿，她怎么答是她自己的事。
        return None

    def _execute(self, item: dict) -> str:
        now = _now_ms()
        summary = str(item.get("summary", "")).strip()
        current = {
            "id": item.get("id"),
            "summary": summary,
            "keep": item.get("keep", ""),
            "reason": item.get("reason", ""),
            "approvedAt": now,
            "snapshot": item.get("snapshot"),
        }
        self._write(self.dir / "current.json", current)
        item["stage"] = "done"
        item["doneAt"] = now
        self._save(item)
        self._append_log({"at": now, "event": "executed", "id": item.get("id")})

        # 她写下的摘要进长期记忆：压缩以后这段历史不在了，但「她记得」这件事还在。
        # 写不进去不算失败——整理本身已经生效，记忆少一条不影响她继续说话。
        if self.on_execute is not None:
            try:
                self.on_execute(current)
            except Exception as exc:  # noqa: BLE001
                self._append_log(
                    {"at": now, "event": "memory-failed", "error": f"{type(exc).__name__}: {exc}"}
                )
                self.log("整理", f"摘要没写进记忆（不影响整理）：{type(exc).__name__}: {exc}")

        head = summary if len(summary) <= 120 else summary[:120] + "…"
        return (
            "她整理完了。\n\n"
            f"摘要开头：\n「{head}」\n\n"
            "原始记录还在，要看我能翻给你。不满意回「撤销整理」。"
        )

    def _undo(self) -> str:
        current = self.dir / "current.json"
        if not current.exists():
            return "现在没有生效的整理，没得撤销。"
        snaps = sorted(self.snapshots_dir.glob("*.json"))
        if not snaps:
            return "没有更早的版本可退回。"
        latest = snaps[-1]
        try:
            self._write(current, self._read(latest, {}))
            latest.unlink()
        except Exception as exc:  # noqa: BLE001
            return f"撤销失败：{type(exc).__name__}: {exc}"
        self._append_log({"at": _now_ms(), "event": "undone"})
        return "退回去了，恢复到上一次的整理结果。"