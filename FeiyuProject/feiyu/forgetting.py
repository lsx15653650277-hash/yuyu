"""遗忘：不是定时清，是「多久没被想起」。

公式（ACT-R 激活 + 我们自己的重要度加成）：

    B  = ln( Σ (t_j) ^ -d )         t_j = 第 j 次想起距现在多少天
    B' = B / (1 + |B|)              压到 -1..1，免得早期次数把分母拉爆
    A  = B' + w × importance        加法，不是乘法（乘法会被 0 掐死）

    p  = 1 / (1 + exp((A - 阈值) / 温度))    越低越容易被忘

三层，每降一级要**连续 K 次**判定才动，一次最多降一级：

    三级详细 --(3次)--> 二级摘要 --(3次)--> 一级标题 --(6次)--> 墓碑

墓碑不是一层，是删掉那块原地留下的标记：正文没了、摘要没了、标题也没了，
只剩「这里曾有过一条记忆」。要彻底不留痕用 service.forget()，那是另一回事。

被换掉的内容当场消失：不进备份、不进回收站。之后 VACUUM 把空间收回来。
"""

from __future__ import annotations

import math
import random
import re
import time
from datetime import datetime
from typing import Any

D = 0.5  # ACT-R 衰减指数
IMPORTANCE_WEIGHT = 0.25  # 重要度能拉多少
THRESHOLD = -0.53  # 低于这条线算「想不起来了」。按「0.5 重要度约 50 天」标定
MARGIN = 0.06  # 滞后：要回到阈值以上这么多才清零，防止在线上抖
TEMPERATURE = 0.08  # 越小越「只有真的很低才会忘」

# 每一级要连续多少次判定才降。跑一轮 = 一天，所以这是「连续多少天想不起来」。
# 越往下越慢：细节没了还能忍，连标题都没了是真的回不来了。
DEMOTE_STREAKS = {3: 7, 2: 14, 1: 90}

_SENTENCE = re.compile(r"[。！？；\n]+")
_CLAUSE = re.compile(r"[，,。！？；\n]")


def _age_days(when_iso: str | None, now_ms: float) -> float:
    if not when_iso:
        return 1.0
    try:
        stamp = datetime.fromisoformat(str(when_iso).replace("Z", "+00:00")).timestamp() * 1000.0
    except Exception:
        return 1.0
    days = max(0.0, (now_ms - stamp) / 86_400_000.0)
    return max(days, 1.0 / 1440.0)  # 一分钟以内按一分钟算，别除零


def activation(memory, now_ms: float | None = None) -> float:
    """一条记忆此刻有多「想得起来」，大致 -0.7 ~ 1.2。"""
    now_ms = now_ms if now_ms is not None else time.time() * 1000.0
    raw_times = (memory.metadata or {}).get("access_times")
    if isinstance(raw_times, str):
        times = [part for part in raw_times.split("|") if part]
    elif isinstance(raw_times, (list, tuple)):
        times = [str(part) for part in raw_times]
    else:
        times = []
    # 2026-12-06 修：reinforce 不再把 access_times 写回 metadata（那会连
    # updated_at 一起刷新、污染召回排序）。最新的「被想起」改从 Engrava 的
    # last_accessed_at 取；老的 access_times 仍然保留，作为历史练习记录。
    last_accessed = getattr(memory, "last_accessed_at", None)
    if last_accessed and str(last_accessed) not in times:
        times.append(str(last_accessed))
    if not times:
        times = [memory.created_at or memory.updated_at]
    base = 0.0
    for stamp in times:
        base += _age_days(stamp, now_ms) ** (-D)
    if base <= 0:
        return -1.0 + IMPORTANCE_WEIGHT * float(memory.importance)
    raw = math.log(base)
    return raw / (1.0 + abs(raw)) + IMPORTANCE_WEIGHT * float(memory.importance)


def degrade_probability(score: float) -> float:
    return 1.0 / (1.0 + math.exp((score - THRESHOLD) / TEMPERATURE))


# ---------------- 压缩（不花钱，不用模型） ----------------


def summarize(text: str, limit: int = 110) -> str:
    """三级 → 二级：第一句必留，再挑带数字/英文的句子。"""
    text = (text or "").strip()
    if len(text) <= 20:
        return text
    parts = [p.strip() for p in _SENTENCE.split(text) if p.strip()]
    if not parts:
        return text[:limit]
    picked = [parts[0]]
    for part in parts[1:]:
        if len("。".join(picked)) >= limit:
            break
        if re.search(r"\d|[A-Za-z]", part):
            picked.append(part)
    summary = "。".join(picked)
    if len(summary) >= len(text) - 5:
        cutoff = max(20, len(text) // 2)
        summary = text[:cutoff].rstrip("，,、 ")
    if not summary.endswith("。"):
        summary += "。"
    return summary[:limit]


def headline(text: str, limit: int = 32) -> str:
    """二级 → 一级：第一个逗号之前那一段。"""
    text = (text or "").strip()
    if not text:
        return "（空）"
    clause = _CLAUSE.split(text)[0].strip() or text
    return clause[:limit].rstrip("，,、。 ")


# ---------------- 一轮遗忘 ----------------


def plan(service, *, now_ms: float | None = None, rng: random.Random | None = None) -> list[dict[str, Any]]:
    """只看不动：算出每条记忆现在多活跃、下一轮会不会降。"""
    now_ms = now_ms if now_ms is not None else time.time() * 1000.0
    rows = []
    for memory in service.all():
        if memory.valid_until or memory.metadata.get("buried"):
            continue
        if memory.metadata.get("pinned"):
            # 2026-12-06 修：cycle() 在算分前就跳过钉住的记忆，plan() 也必须
            # 一致；否则体检报告会把她永远降不了的记忆列进「这一轮会降」。
            continue
        level = int(memory.level or 3)
        score = activation(memory, now_ms)
        streak = int(memory.metadata.get("low_streak") or 0)
        if score < THRESHOLD:
            streak += 1
        elif score > THRESHOLD + MARGIN:
            streak = 0
        need = DEMOTE_STREAKS.get(level, 30)
        rows.append(
            {
                "memory_id": memory.memory_id,
                "level": level,
                "score": round(score, 3),
                "streak": streak,
                "need": need,
                "would": "降一级" if streak >= need else "",
                "preview": memory.text[:44],
            }
        )
    return rows


def cycle(
    service,
    *,
    now_ms: float | None = None,
    dry_run: bool = False,
    rng: random.Random | None = None,
    vacuum: bool = True,
) -> dict[str, Any]:
    """跑一轮：算激活 → 更新连续计数 → 该降的降一级。

    dry_run=True 只报告，一个字节都不写。
    """
    rng = rng or random.Random()
    now_ms = now_ms if now_ms is not None else time.time() * 1000.0

    checked = 0
    demoted: list[dict[str, Any]] = []
    buried: list[dict[str, Any]] = []
    cooled = 0

    for memory in service.all():
        if memory.valid_until or memory.metadata.get("buried"):
            continue
        if memory.metadata.get("pinned"):
            # 钉住的技能记忆不参与遗忘：忘了「微信怎么用」等于让她忘了怎么说话。
            # 这里必须在算分数之前跳过，否则降级到最后一级会被立成墓碑。
            continue
        checked += 1
        level = int(memory.level or 3)
        score = activation(memory, now_ms)
        streak = int(memory.metadata.get("low_streak") or 0)

        if score < THRESHOLD:
            streak += 1
        elif score > THRESHOLD + MARGIN:
            if streak:
                cooled += 1
            streak = 0
        # 阈值附近不动：既不加也不清零，这就是滞后

        need = DEMOTE_STREAKS.get(level, 30)
        fire = streak >= need and rng.random() < degrade_probability(score)

        if dry_run:
            if fire:
                target = "墓碑" if level <= 1 else f"{level - 1} 级"
                demoted.append(
                    {"memory_id": memory.memory_id, "from": level, "to": target,
                     "score": round(score, 3), "preview": memory.text[:40]}
                )
            continue

        if not fire:
            if streak != int(memory.metadata.get("low_streak") or 0):
                service.set_meta(memory.memory_id, low_streak=streak)
            continue

        if level >= 3:
            short = summarize(memory.text)
            service.demote(memory.memory_id, level=2, text=short, cut="原文已删", vacuum=False)
            service.set_meta(memory.memory_id, low_streak=0)  # 降完重新开始数
            demoted.append({"memory_id": memory.memory_id, "from": 3, "to": 2,
                            "score": round(score, 3), "preview": short[:40]})
        elif level == 2:
            short = headline(memory.text)
            service.demote(memory.memory_id, level=1, text=short, cut="摘要已删", vacuum=False)
            service.set_meta(memory.memory_id, low_streak=0)
            demoted.append({"memory_id": memory.memory_id, "from": 2, "to": 1,
                            "score": round(score, 3), "preview": short[:40]})
        else:
            service.tombstone(memory.memory_id, by="system",
                              reason=f"activation={score:.2f}", vacuum=False)
            buried.append({"memory_id": memory.memory_id, "score": round(score, 3),
                           "preview": memory.text[:40]})

    if not dry_run and vacuum and (demoted or buried):
        service.vacuum()

    return {
        "checked": checked,
        "demoted": demoted,
        "buried": buried,
        "cooled": cooled,
        "dry_run": dry_run,
    }