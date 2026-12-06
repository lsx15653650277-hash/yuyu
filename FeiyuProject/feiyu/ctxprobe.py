"""量一个模型到底能装多少上下文——换模型之后必须重新量一次。

为什么要这个（2026-11-26 的教训）：配置里写 `contextWindow: 1000000`，
实际 26 万就开始拒绝。压缩阈值按 100 万算，结果提醒永远不触发，一路撞墙报错。

量法：从小的开始翻倍，撞墙了再二分，最后给一个「保守值」（取成功那档往下取整）。
每次请求都用**独立会话**（`feiyu-ctx…`），否则历史越堆越多，量出来的是累计值而不是本次输入。

钱：一次 20 万 token 的请求大约几毛钱，一轮下来（6~8 次）一两块。
"""

from __future__ import annotations

from .home import home, project

import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

LEDGER = Path(project("data", "wallet.jsonl"))
FILLER = "这是一段用来占位置的文字，目的只是把上下文撑大，不需要理解它的意思。"
#: 中文实测：1 个汉字约 0.585 token，也就是 1 token ≈ 1.71 字
CHARS_PER_TOKEN = 1.71


def _rows_now() -> list[dict]:
    try:
        return [json.loads(line) for line in LEDGER.read_text("utf-8").splitlines() if line.strip()]
    except Exception:  # noqa: BLE001
        return []


def _attempt(run: Callable[[str, str], Any], target_tokens: int) -> tuple[bool, int, str]:
    """发一次，返回 (成功吗, 本次真实输入 token, 说明)。"""
    chars = int(target_tokens * CHARS_PER_TOKEN)
    padding = FILLER * max(1, chars // len(FILLER))
    prompt = f"{padding}\n\n上面那段是填充文本，不用读。只回答一个字：好"
    session = f"feiyu-ctx{uuid.uuid4().hex[:8]}"
    before = len(_rows_now())
    try:
        reply = run(session, prompt)
        detail = str(reply or "").strip()[:20]
        ok = True
    except Exception as exc:  # noqa: BLE001
        detail = f"{type(exc).__name__}: {str(exc)[:100]}"
        ok = False
    mine = [row for row in _rows_now()[before:] if str(row.get("session")) == session]
    tokens = sum(int(row.get("hit") or 0) + int(row.get("miss") or 0) for row in mine)
    return ok, tokens, detail


def measure(
    run: Callable[[str, str], Any],
    *,
    start: int = 60_000,
    ceiling: int = 1_200_000,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """量出「最大能成功的大约多少 token」。返回 {ok, limit, samples, cost_seconds}。"""
    say = log or (lambda message: None)
    samples: list[tuple[int, bool, int]] = []
    began = time.time()

    # 第一阶段：翻倍找到「能过」和「过不去」的边界
    low_ok = 0
    high_bad = 0
    target = max(10_000, int(start))
    while target <= ceiling:
        ok, tokens, detail = _attempt(run, target)
        samples.append((target, ok, tokens))
        say(f"[{'通' if ok else '不通'}] 目标 {target:,} → 实际 {tokens:,} token · {detail}")
        if ok:
            low_ok = tokens or target
            target = min(ceiling, target * 2)
            if target == ceiling and low_ok:
                break
        else:
            high_bad = tokens or target
            break
    if not low_ok:
        return {"ok": False, "limit": 0, "samples": samples, "seconds": round(time.time() - began, 1)}
    if not high_bad:
        return {"ok": True, "limit": low_ok, "samples": samples, "seconds": round(time.time() - began, 1)}

    # 第二阶段：在 (low_ok, high_bad) 之间二分，最多 4 次
    for _ in range(4):
        if high_bad - low_ok <= max(20_000, int(low_ok * 0.15)):
            break
        middle = (low_ok + high_bad) // 2
        ok, tokens, detail = _attempt(run, middle)
        samples.append((middle, ok, tokens))
        say(f"[{'通' if ok else '不通'}] 二分 {middle:,} → 实际 {tokens:,} token · {detail}")
        if ok:
            low_ok = tokens or middle
        else:
            high_bad = tokens or middle

    # 保守值：取成功那档，再往下留 5% 余量
    limit = int(low_ok * 0.95)
    return {
        "ok": True,
        "limit": limit,
        "measured": low_ok,
        "failed_at": high_bad,
        "samples": samples,
        "seconds": round(time.time() - began, 1),
    }
