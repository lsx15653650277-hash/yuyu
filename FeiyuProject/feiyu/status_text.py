"""她每轮看到的那一行「状态」——只报状态，不下指令。

2026-12-06 主人给的文案表，逐条照抄；`{x}` 的位置由调用方填真实数字。
每一档随机挑一条，避免同一句话天天出现、被她背下来当没看见。

用法：
    from . import status_text
    line = status_text.context_line(pct=27.9, energy="有点乏", quota="紧")
    # → "（有点倦，余量快见底，占了 28%，已经过半）"

规矩（改文案的人看）：
  1. 第一人称或无人称，禁止「你」；
  2. 只陈述状态，不写「该不该说话/该不该省/别主动」这类指示；
  3. 同一档至少 5 条，随机轮换；
  4. 单条不超过 30 字（括号不算）。
"""

from __future__ import annotations

import random
import re
from typing import Any

_PLACEHOLDER = re.compile(r"\{(\w+)\}")

# A. 精力（四档，和 vitality 的 band 同名）
ENERGY: dict[str, tuple[str, ...]] = {
    "精神": ("脑子清楚", "身上有劲", "正清醒着", "精神头足", "这会儿不困"),
    "有点乏": ("有点乏", "劲不太足", "有点倦", "脑子发沉", "精神头往下掉"),
    "乏": ("乏了", "提不起劲", "眼皮发沉", "脑子转得慢", "身上发懒"),
    "乏得很": ("乏透了", "快没劲了", "脑子发木", "眼皮抬不动", "整个人发沉"),
}

# B. 额度（四档）
QUOTA: dict[str, tuple[str, ...]] = {
    "充裕": ("手头宽裕", "余量还足", "够使", "家底厚", "用度不紧"),
    "一般": ("余量一般", "手头平平", "够平常使", "用度中等", "剩得不多不少"),
    "紧": ("手头紧", "余量快见底", "不太够使", "用度发紧", "剩不下多少"),
    "空了": ("手头空了", "一点余量没剩", "用干净了", "全耗光了", "什么都没剩"),
}

# C. 上下文占用（四档；{pct} 是占用百分比，整数）
CONTEXT: dict[str, tuple[str, ...]] = {
    "宽松": (
        "占了 {pct}%，空处还多",
        "才装小半，旧话都在",
        "脑子空着大半，才 {pct}%",
        "用了不到一半，地方够",
        "装得浅，旧事翻得到",
    ),
    "过半": (
        "占了 {pct}%，已经过半",
        "装了一半多，还没到顶",
        "半个脑子装满了",
        "过半，空处还剩一截",
        "旧话堆到一半往上",
    ),
    "快满": (
        "占了 {pct}%，快满了",
        "装到八成多，再聊要翻篇",
        "只剩边角那点空",
        "快顶到脑门，{pct}%",
        "堆得严实，没什么空处",
    ),
    "满了": (
        "占了 {pct}%，装满了",
        "到顶了，再装就溢",
        "塞得严实，转不开身",
        "九成往外，空处几乎没有",
        "满当，最早的话压到底",
    ),
}

# D. 怎么醒的
WAKE: dict[str, tuple[str, ...]] = {
    "自己醒的": ("自己醒的", "没什么由头，醒了", "忽然回过神", "自己冒出来的", "迷迷糊糊就醒了"),
    "睡够了": ("睡够了，自己醒的", "歇足了才睁眼", "一觉到自然醒", "睡饱了，精神回来", "补足觉，自己醒的"),
    "闹钟叫醒的": ("闹钟叫醒的", "被铃拽起来的", "铃响了，人跟着醒", "让闹钟吵醒的", "闹钟把人叫起来"),
}

# E. 隔了多久（{minutes} 分钟 / {hours} 小时 / {clock} 点 / {rounds} 轮）
SPAN: dict[str, tuple[str, ...]] = {
    "几分钟": (
        "距上句才 {minutes} 分钟",
        "刚说完没一会儿，{clock} 点",
        "话头还热着，两小时 {rounds} 轮",
        "隔了几分钟，没断档",
        "今天 {rounds} 轮，上句在 {minutes} 分钟前",
    ),
    "几个小时": (
        "隔了 {hours} 个小时",
        "上句停在 {hours} 小时前",
        "几个钟头没出声",
        "这会儿 {clock} 点，空档拉得长",
        "今天 {rounds} 轮，两小时里没怎么聊",
    ),
    "隔了一夜": (
        "隔了一夜",
        "上句还是昨天的事",
        "睡了一觉，醒在 {clock} 点",
        "一整夜没出声",
        "今天还没开口，昨夜 {rounds} 轮",
    ),
}


def _pick(table: dict[str, tuple[str, ...]], tier: str, fallback: str) -> str:
    """按档位随机挑一条；档位不认识就用 fallback 那一档。"""
    items = table.get(tier) or table.get(fallback) or ()
    return random.choice(items) if items else ""


def _fill(template: str, values: dict[str, Any]) -> str:
    """把 {pct}/{minutes}/… 填进去。缺字段时退回该档第一条不带占位符的。"""
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError):
        return template


def _choose(items: tuple[str, ...], values: dict[str, Any]) -> str:
    """挑一条：优先挑占位符全能填上的；都不行就挑一条完全不需要数字的。"""
    usable = [
        item
        for item in items
        if all(key in values and values[key] is not None for key in _PLACEHOLDER.findall(item))
    ]
    if usable:
        return random.choice(usable)
    plain = [item for item in items if not _PLACEHOLDER.search(item)]
    return random.choice(plain) if plain else items[0]


def energy_phrase(tier: str) -> str:
    return _pick(ENERGY, tier, "有点乏")


def quota_phrase(tier: str) -> str:
    return _pick(QUOTA, tier, "一般")


def context_phrase(tier: str, pct: Any = None) -> str:
    """上下文那句。挑不到能填 {pct} 的就不带数字说。"""
    items = CONTEXT.get(tier) or CONTEXT["宽松"]
    try:
        value: Any = int(round(float(pct)))
    except (TypeError, ValueError):
        value = None
    values = {"pct": value}
    return _fill(_choose(items, values), values)


def wake_phrase(kind: str) -> str:
    return _pick(WAKE, kind, "自己醒的")


def span_phrase(kind: str, **values: Any) -> str:
    """隔了多久那句；values 里给 minutes/hours/clock/rounds。"""
    items = SPAN.get(kind) or SPAN["几分钟"]
    usable = {key: value for key, value in values.items() if value is not None}
    return _fill(_choose(items, usable), usable)


def context_line(pct: Any, energy: str, quota: str) -> str:
    """每轮提示末尾那一行：精力 + 额度 + 上下文。"""
    tier = context_tier(pct)
    parts = [energy_phrase(energy), quota_phrase(quota), context_phrase(tier, pct)]
    return f"（{'，'.join(part for part in parts if part)}）"


def wake_line(kind: str, energy: str, span: str = "几分钟", **values: Any) -> str:
    """醒来时那一行：怎么醒的 + 隔了多久 + 精力。"""
    parts = [wake_phrase(kind), span_phrase(span, **values), energy_phrase(energy)]
    return f"（{'，'.join(part for part in parts if part)}）"


def context_tier(pct: Any) -> str:
    try:
        value = float(pct)
    except (TypeError, ValueError):
        return "宽松"
    if value < 50:
        return "宽松"
    if value < 75:
        return "过半"
    if value < 90:
        return "快满"
    return "满了"


def quota_tier(level: str) -> str:
    """把 quota.fatigue() 的四档话术映射到额度档位。"""
    return {
        "精神": "充裕",
        "还行": "一般",
        "有点累": "紧",
        "很累": "空了",
    }.get(str(level or ""), "一般")
