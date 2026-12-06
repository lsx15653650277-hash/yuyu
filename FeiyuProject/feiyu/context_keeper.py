"""上下文的总管家。

为什么要有这一层：2026-11-22 之前，「上下文太大怎么办」这件事散在四个地方——

  1. `tidy_gate`           她自己交一份摘要（serene_tidy 写的请求）
  2. `context_compaction`  核心区、补丁、快照、停车、授权、额度
  3. DSH 自动压缩          在 profile 里配的，桥接完全看不见
  4. `/compact`            上面那些都协调不好时的一脚油门

四套互不知道对方在干嘛。昨晚「一次压掉十万 token」就是它们打架打出来的：
2 号和 4 号各压各的，3 号还在旁边按自己的节奏插一脚。

现在桥接只认识这一个类，只调三个口：

    prepare()        这一轮要不要贴提示、要不要压、要不要停车
    status()         现在多满、什么状态、挂了几个补丁
    owner_command()  主人在微信里发的那些指令（整理开关、大修放行）

底下是谁在干活、有几套，桥接不需要知道。以后换压缩后端、加中期记忆，
都只动这个文件——这是给后面那几件事（换压缩、语音、token 额度）留的通道。

不发脾气、不猜、不替她做决定：这里只做协调和记账。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable

from .context_auth import ContextAuth
from .context_compaction import ContextCompactor
from .tidy_gate import TidyGate


class ContextKeeper:
    """上下文的唯一入口。"""

    def __init__(
        self,
        *,
        root: str | Path,
        session_id: str,
        live_turn_file: str | Path,
        session_file: str | Path | None = None,
        owner_chat_id: str | None = None,
        store: Any = None,
        on_execute: Callable[[dict], None] | None = None,
        verify_key: Callable[[str], bool] | None = None,
        send: Callable[[str, str], Any] | None = None,
        log: Callable[..., None] = lambda *a, **k: None,
    ) -> None:
        self.root = Path(root)
        self.session_id = session_id
        self.log = log
        self.compactor = ContextCompactor(
            root=self.root,
            session_id=session_id,
            live_turn_file=live_turn_file,
            session_file=session_file,
        )
        # 她自己整理：写完摘要 → 记忆库 → 真压一次
        self.tidy = (
            TidyGate(
                root=self.root,
                owner_chat_id=owner_chat_id or "",
                store=store,
                log=log,
                session_id=session_id,
                on_execute=on_execute,
            )
            if (owner_chat_id and store is not None)
            else None
        )
        # 大改核心区要不要主人点头
        self.auth = (
            ContextAuth(
                root=self.root,
                owner_chat_id=owner_chat_id,
                compactor=self.compactor,
                send=send or (lambda chat, text: None),
                verify_key=verify_key,
                log=log,
            )
            if owner_chat_id
            else None
        )
        # 这一轮要不要真压一次（由 prepare 决定，桥接执行完这一轮再动手）
        self._compress_pending = False

    # ---------- 三个口 ----------

    def prepare(self, *, reason: str = "turn") -> dict[str, Any]:
        """这一轮该怎么贴提示。桥接只读返回值，不关心怎么算出来的。"""
        outcome = self.compactor.prepare(reason=reason)
        # 停车已经取消（2026-11-23）：DSH 的自动压缩已经关掉，不需要把她关起来。
        # 但她可以自己按一脚油门（2026-11-24）：context_compact 写一条请求，这里翻牌子。
        self._compress_pending = bool(outcome.get("compact"))
        return outcome

    def status(self) -> dict[str, Any]:
        return self.compactor.status()

    def auto_compact_due(self) -> bool:
        """真实占用到 90% 了没有——到了就由我们自己压，不等 DSH 撞墙。"""
        try:
            return bool(self.compactor.auto_compact_due())
        except Exception:  # noqa: BLE001
            return False

    def needs_compress(self) -> bool:
        """上一轮 prepare 之后，是不是该真压一次了。取完就清。"""
        want = self._compress_pending
        self._compress_pending = False
        return want

    # ---------- 主人在微信里发的指令 ----------

    def owner_command(self, *, chat_id: str, sender_id: str, text: str) -> str | None:
        """整理开关 / 大修放行 都在这儿。不是这类指令就返回 None。

        顺序有讲究：先问整理（它认「整理 关」这种），再问大修放行（它认密钥）。
        两套都只认主人的私聊，别人发的走不通。
        """
        if self.tidy is not None:
            reply = self.tidy.handle(chat_id=chat_id, sender_id=sender_id, text=text)
            if reply:
                return reply
        if self.auth is not None:
            reply = self.auth.handle(chat_id=chat_id, sender_id=sender_id, text=text)
            if reply:
                return reply
        return None

    # ---------- 后台线程 ----------

    def loop(self, stop_event: Any, *, run: Callable[[str, str], str] | None = None) -> None:
        """一个线程干两件事：整理轮询、大改放行的通知。"""
        last_auth = 0.0
        while not (stop_event is not None and stop_event.is_set()):
            try:
                if self.tidy is not None:
                    self.tidy.poll()
            except Exception as exc:  # noqa: BLE001
                self.log("整理", f"轮询出错：{type(exc).__name__}: {exc}")
            if self.auth is not None and time.time() - last_auth > 20:
                last_auth = time.time()
                try:
                    self.auth.announce()
                except Exception as exc:  # noqa: BLE001
                    self.log("授权", f"通知出错：{type(exc).__name__}: {exc}")
            time.sleep(5)

    def start(self, stop_event: Any, *, run: Callable[[str, str], str] | None = None) -> threading.Thread:
        thread = threading.Thread(
            target=self.loop, kwargs={"stop_event": stop_event, "run": run},
            daemon=True, name="_context_keeper",
        )
        thread.start()
        return thread

    # ---------- 真压一次 ----------

    def snapshot_before_compaction(self) -> dict:
        try:
            return self.compactor.snapshot_before_compaction()
        except Exception:  # noqa: BLE001
            return {"saved": False}

    def compress_now(self, run: Callable[[str, str], str]) -> str:
        """让 DSH 真把会话收短。摘要已经在记忆里了，压崩了也不影响。

        为什么必须走这一步：`serene_tidy` 只写文件（摘要进记忆 + 通知主人），
        它本身一条消息都不删。DSH 的自动压缩已经关掉，真到该压的时候
        还是得有人叫一声，不然她会以为压了、实际没压。
        """
        try:
            reply = run(self.session_id, "/compact")
        except Exception as exc:  # noqa: BLE001
            self.log("整理", f"没压成（摘要已经进记忆，不影响）：{type(exc).__name__}: {exc}")
            return ""
        text = str(reply or "").strip()
        self.log("整理", f"真压了：{text[:80] or '（DSH 没回话）'}")
        return text
