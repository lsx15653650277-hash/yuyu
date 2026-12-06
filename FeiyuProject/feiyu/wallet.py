"""鱼的记账本：把她每次模型请求的真实 token 消耗记下来，并按 DeepSeek 官方价折算。

只统计 session_id 以 ``feiyu-`` 开头的会话——这个前缀是「鱼的家」自己的会话，
这样主人在 DSH 里自己写代码烧的 token 不会被算到她头上。

官方价格（USD / 1M tokens，2026-11 抓取自 api-docs.deepseek.com/quick_start/pricing）：

    deepseek-flash        峰时 / 谷时
      input (cache hit)   $0.006 / $0.003
      input (cache miss)  $0.300 / $0.150
      output              $1.200 / $0.600

    deepseek-v4-pro
      input (cache hit)   $0.044 / $0.022
      input (cache miss)  $1.320 / $0.660
      output              $3.960 / $1.980

峰时 = UTC 01:00-04:00 与 06:00-10:00（周一至周五，中国法定节假日除外）
     = 北京时间 09:00-12:00 与 14:00-18:00。其余时间为谷时（半价）。

注意：这里只算「花了多少」，不推算「还剩多少」——余额得去平台后台看。
"""

from __future__ import annotations

from .home import home, project

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

SESSION_PREFIX = "feiyu-"
DEFAULT_LEDGER = Path(project("data", "wallet.jsonl"))
USD_TO_CNY = 7.2

# 价格单位：美元 / 百万 token
PRICES: dict[str, dict[str, dict[str, float]]] = {
    "flash": {
        "peak": {"hit": 0.006, "miss": 0.300, "out": 1.200},
        "offpeak": {"hit": 0.003, "miss": 0.150, "out": 0.600},
    },
    "pro": {
        "peak": {"hit": 0.044, "miss": 1.320, "out": 3.960},
        "offpeak": {"hit": 0.022, "miss": 0.660, "out": 1.980},
    },
}

# UTC 小时区间 [start, end)
PEAK_WINDOWS_UTC = ((1, 4), (6, 10))
# 中国法定节假日（UTC 日期，YYYY-MM-DD）。留空则只按周末判断。
CN_HOLIDAYS: set[str] = set()


def price_family(model: str | None) -> str:
    name = (model or "").lower()
    return "pro" if "pro" in name else "flash"


def prices_for(model: str | None) -> dict[str, float]:
    """这个模型的峰时价（美元/百万 token）。

    先看 model.json 里有没有单独配；没有就退回原来那张 flash / pro 表。
    """
    try:
        from .modelconfig import model_prices

        custom = model_prices(model)
        if custom:
            return custom
    except Exception:  # noqa: BLE001
        pass
    return dict(PRICES[price_family(model)]["peak"])


def weights_for(model: str | None) -> tuple[float, float]:
    """(命中倍率, 输出倍率)，以「未命中」为 1。

    计费 token 就是拿这个算的：hit×h + miss + out×o。
    价格一变，这里跟着变——所以换模型之后额度消耗口径自动对齐。
    """
    table = prices_for(model)
    miss = float(table.get("miss") or 0) or 1.0
    return float(table.get("hit") or 0) / miss, float(table.get("out") or 0) / miss


def is_peak(at_seconds: float) -> bool:
    moment = datetime.fromtimestamp(at_seconds, tz=timezone.utc)
    if moment.weekday() >= 5:  # 周六、周日全谷时
        return False
    if moment.strftime("%Y-%m-%d") in CN_HOLIDAYS:
        return False
    return any(start <= moment.hour < end for start, end in PEAK_WINDOWS_UTC)


def resolve_model(model: str | None) -> str:
    """这一轮用的是哪个模型：调用方给的 > 面板配的 > 环境变量 > 默认。"""
    if model:
        return str(model)
    try:
        from .modelconfig import load as _load_model

        configured = str(_load_model().get("model") or "")
        if configured:
            return configured
    except Exception:  # noqa: BLE001
        pass
    return os.environ.get("FEIYU_MODEL") or "deepseek-v4.1-flash"


def extract_usages(events: Iterable[dict[str, Any]]) -> Iterator[tuple[int, dict[str, Any]]]:
    """从一次 run 的 session 事件里取出每轮模型调用的 usage。"""
    for event in events:
        data = event.get("data") or {}
        message = data.get("message") or {}
        usage = message.get("usage") or data.get("usage")
        if isinstance(usage, dict) and ("inputTokens" in usage or "outputTokens" in usage):
            stamp = event.get("time") or int(time.time() * 1000)
            yield int(stamp), usage


@dataclass(slots=True)
class Cost:
    hit: int
    miss: int
    out: int
    usd: float
    peak: bool


def compute_cost(usage: dict[str, Any], model: str | None, at_ms: int) -> Cost:
    peak = is_peak(at_ms / 1000)
    table = dict(prices_for(model))
    if not peak:
        # 谷时：自定义价格给了 offpeak 系数就用它，没给就按官方惯例打五折
        factor = float(table.pop("offpeak", 0.0) or 0.5)
        table = {key: value * factor for key, value in table.items()}
    hit = int(usage.get("cacheReadTokens") or 0)
    miss = int(usage.get("inputTokens") or 0)
    out = int(usage.get("outputTokens") or 0)
    usd = (hit * table["hit"] + miss * table["miss"] + out * table["out"]) / 1_000_000
    return Cost(hit=hit, miss=miss, out=out, usd=usd, peak=peak)


def record_run(result: Any, *, ledger: Path | None = None, session_id: str | None = None) -> int:
    """把一次 RunResult 的用量写进账本，返回写入条数。"""
    sid = session_id or getattr(result, "session_id", "")
    if not str(sid).startswith(SESSION_PREFIX):
        return 0
    path = Path(ledger or DEFAULT_LEDGER)
    path.parent.mkdir(parents=True, exist_ok=True)
    model = resolve_model(None)
    written = 0
    with path.open("a", encoding="utf-8") as handle:
        for at_ms, usage in extract_usages(getattr(result, "events", []) or []):
            cost = compute_cost(usage, model, at_ms)
            handle.write(json.dumps({
                "at": at_ms,
                "session": sid,
                "model": model,
                "hit": cost.hit,
                "miss": cost.miss,
                "out": cost.out,
                "usd": round(cost.usd, 8),
                "peak": cost.peak,
            }, ensure_ascii=False) + "\n")
            written += 1
    return written


def read_ledger(path: Path | None = None) -> list[dict[str, Any]]:
    target = Path(path or DEFAULT_LEDGER)
    if not target.exists():
        return []
    rows: list[dict[str, Any]] = []
    with target.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def summarize(path: Path | None = None) -> dict[str, Any]:
    rows = read_ledger(path)
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")

    def bucket(items: list[dict[str, Any]]) -> dict[str, float]:
        return {
            "requests": len(items),
            "hit": sum(int(row.get("hit") or 0) for row in items),
            "miss": sum(int(row.get("miss") or 0) for row in items),
            "out": sum(int(row.get("out") or 0) for row in items),
            "usd": sum(float(row.get("usd") or 0) for row in items),
        }

    today_rows = [
        row for row in rows
        if datetime.fromtimestamp(int(row.get("at") or 0) / 1000).strftime("%Y-%m-%d") == today
    ]
    last = rows[-1] if rows else {}
    return {
        "today": bucket(today_rows),
        "all": bucket(rows),
        "last_at": last.get("at"),
        "sessions": len({row.get("session") for row in rows}),
    }


def format_summary(summary: dict[str, Any]) -> str:
    def line(label: str, item: dict[str, float]) -> str:
        tokens = int(item["hit"] + item["miss"] + item["out"])
        usd = float(item["usd"])
        return (
            f"{label}：{tokens:,} token（输入 {int(item['miss']):,} / "
            f"缓存 {int(item['hit']):,} / 输出 {int(item['out']):,}），"
            f"约 ${usd:.4f}（≈ ¥{usd * USD_TO_CNY:.3f}），{int(item['requests'])} 次请求"
        )

    parts = [line("今天", summary["today"]), line("累计", summary["all"])]
    return "\n".join(parts)


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else [])
    path = DEFAULT_LEDGER
    if "--ledger" in args:
        index = args.index("--ledger")
        if index + 1 < len(args):
            path = Path(args[index + 1])
    summary = summarize(path)
    print(format_summary(summary))
    print("（只统计 feiyu- 开头的会话；余额不在这里，去平台后台看）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
