"""自动召回：每轮先把相关记忆捞出来，别等她想起「我还有个记忆库」。

2026-11-25 查出来的事实：她一周一次都没调用过 serene_recall（日志里 0 次），
而基准测出召回质量其实有 hit@1 68% / hit@3 88%。所以问题不是「搜不准」，
是「根本没搜」。这个模块让桥接在拼提示时替她搜一遍，结果贴在提示里；
她照旧可以自己再调工具搜得更深。

三条纪律：
  1. 只在分数够的时候贴，够不着就一个字都不贴——宁可没有，不要塞噪声；
  2. 最多 3 条、每条截断，整个块 300 字封顶；
  3. 出任何异常都只是「不贴」，绝不能拖慢或打断这一轮对话。
"""

from __future__ import annotations

from typing import Any, Iterable

#: 低于这个分数就当没搜到。v2 里字面命中的底分是 1.7，纯语义上限 1.45，
#: 所以 1.5 正好卡在「有点关系」和「字面对上」之间。
MIN_SCORE = 1.5
#: 向量通道总开关（默认开）。哪天它惹麻烦，设 FEIYU_SEMANTIC=0 就不用改代码。
import os as _os

SEMANTIC_ON = _os.environ.get("FEIYU_SEMANTIC", "1").strip() not in {"0", "off", "false"}
#: 最多贴几条。
MAX_ITEMS = 3
#: 每条截到多少字。
ITEM_CHARS = 70
#: 整个块最多多少字。
BLOCK_CHARS = 300
#: 语义相似度低于这个值不算「沾边」。实测：真正相关的约 0.38-0.50，
#: 不相关的大多在 0.15-0.30，取 0.36 卡在中间。
SEMANTIC_MIN = 0.36
#: 语义相似度怎么换成加分：(sim - SEMANTIC_MIN) * 这个系数。
#: 0.50 → 加 0.7 分，够把一条纯语义命中顶到 0.7（字面命中是 1.7 起）。
SEMANTIC_GAIN = 5.0


def _query_of(texts: Iterable[Any]) -> str:
    """用这一轮进来的话当查询词。"""
    parts: list[str] = []
    for message in texts:
        value = str(getattr(message, "text", "") or "").strip()
        if value:
            parts.append(value)
    return " ".join(parts)[:200]



def _semantic_scores(service: Any, query: str, memories: Iterable[Any]) -> dict[str, float]:
    """给每条记忆算一个语义加分。模型不在、出错，都返回空表。"""
    if not SEMANTIC_ON:
        return {}
    try:
        from . import semantic, semantic_store
    except Exception:  # noqa: BLE001
        return {}
    if not semantic.available():
        return {}
    try:
        pool = list(service.all()) if hasattr(service, "all") else list(memories)
        vectors = semantic_store.ensure(pool)
        if not vectors:
            return {}
        encoded = semantic.encode([query])
        if not encoded:
            return {}
        query_vector = encoded[0]
        scores: dict[str, float] = {}
        for memory_id, vector in vectors.items():
            sim = semantic.cosine(query_vector, vector)
            if sim >= SEMANTIC_MIN:
                scores[memory_id] = (sim - SEMANTIC_MIN) * SEMANTIC_GAIN
        return scores
    except Exception:  # noqa: BLE001
        return {}

def recall_block(service: Any, texts: Iterable[Any]) -> str:
    """搜一遍，返回要贴进提示的那段话；没把握就返回空串。"""
    service = service if service is not None else None
    if service is None:
        return ""
    query = _query_of(texts)
    if len(query) < 2:
        return ""
    try:
        memories = service.recall(query, k=MAX_ITEMS) or []
    except Exception:  # noqa: BLE001
        return ""

    # 语义通道：字面搜不到的，用向量补。模型不在就什么都不发生。
    semantic_scores = _semantic_scores(service, query, memories)

    lines: list[str] = []
    total = 0
    for memory in memories:
        try:
            score = float(getattr(memory, "score", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            continue
        bonus = semantic_scores.get(str(getattr(memory, "memory_id", "") or ""), 0.0)
        if score < MIN_SCORE and bonus <= 0:
            continue
        text = str(getattr(memory, "text", "") or "").strip().replace("\n", " ")
        if not text:
            continue
        if len(text) > ITEM_CHARS:
            text = text[:ITEM_CHARS] + "…"
        candidate = f"· {text}"
        if total + len(candidate) > BLOCK_CHARS:
            break
        lines.append(candidate)
        total += len(candidate)

    if not lines:
        return ""
    return "（我记得的几条，不一定都说，用得着就用：\n" + "\n".join(lines) + "）"
