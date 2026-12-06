"""中文召回 v2：字面（= 现有基线）+ 别称 + 数字，三层叠加，不依赖向量。

先说清楚现在到底是什么（这决定了「字面层」怎么接）：
feiyu/memory_service.py 的 recall() 并不是纯二元组匹配。它的 cue 来自
_query_weights() + _cue_weighted()（memory_service.py:117-148），里面已经有一张
41 条的 ALIASES 表（memory_service.py:46-90），扩展词打 0.5 折（ALIAS_DISCOUNT）。
所以「我多大」其实不是零命中：它靠 多大→(出生/年生/年龄) 拿到约 0.11 的 cue，
只是被 0.5 折 + 分母变大稀释到很低，常常排不过别的噪声。

因此本模块的分层是这样接的：
- 字面层：直接调用基线的 _query_weights / _cue_weighted，分数与 recall() 逐位一致。
  这一层不给任何「改造」，原样当一个带底分的基础项。
- 别称层：内置 50 组中文概念映射（比基线的 ALIASES 粗一档、但按概念对齐），
  查询与记忆各自命中概念，按「查询概念被记忆覆盖的比例」加分。
  作用是补基线那张小表覆盖不到的概念（睡眠/情绪/财务/计划/未来/服务器/数据/指标……）。
- 数字层：查询问年龄时从记忆里抽出生年份，按系统当前年份算年龄加分；
  问「哪一年」时做年份比对。

排序约定：字面命中（基线 cue > 0）一律带 1.7 底分，恒高于任何纯语义命中
（纯语义理论上限 1.45）。这条是为了让「回归」成为结构性保证而不是碰运气：
只要基线能召回，v2 一定召回，且排在新补的语义命中前面。代价是精度优先、
宁可少给。

对外：recall_v2(query, memories, k=None, now_year=None) -> [(memory_id, score, 理由)]
辅助：baseline_cue(query, text) 供测试逐对核对「字面层与基线完全一致」。

不做什么：不写库、不改记忆、不做向量、不做概念表之外的语义泛化。
"""

from __future__ import annotations

import re
import time
from datetime import date
from functools import lru_cache
from typing import Any, Iterable

# 基线原件：字面层必须是它，不能是复刻版。
from feiyu.memory_service import (
    DEFAULT_KIND_WEIGHT,
    KIND_WEIGHTS,
    _cue_weighted,
    _iso_to_ms,
    _query_weights,
    _recency,
)

# ---------------------------------------------------------------- 分层权重
#: 字面命中底分。纯语义命中上限 = (ALIAS_WEIGHT + NUM_WEIGHT) * max(factor)
#: = (0.55 + 0.45) * 1.45 = 1.45。取 1.7 留 0.25 余量。
LITERAL_TIER = 1.7
#: 字面层内部只允许别名/数字做很小的 tie-break（系数 0.10 → 上限 0.145），
#: 不让新层改写基线内部的相对顺序，只在近似同分时起作用。
LITERAL_TIER_EXTRA = 0.10
#: 别称层最大贡献。
ALIAS_WEIGHT = 0.55
#: 数字层最大贡献。
NUM_WEIGHT = 0.45

MIN_SCORE = 1e-9

# ---------------------------------------------------------------- 别称层
# 50 组概念。规则：
# - 每个词组只归一组；同一字符串出现在两组里视为配置错误，导入即抛。
# - 全部长度 >= 2，避免单字满世界误命中。
# - 组内是「同一概念的不同说法」，不是近义泛化：宁可少收，不要乱收。
ALIAS_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("年龄", ("年龄", "多大", "几岁", "岁数", "年岁", "贵庚", "出生", "生于", "年生", "出生年", "生辰", "属相")),
    ("课题", ("课题", "研究", "方向", "科研", "项目", "研究方向", "课题方向", "子课题")),
    ("称呼", ("称呼", "叫什么", "名字", "姓名", "怎么叫", "昵称", "叫啥")),
    ("家庭", ("家里", "家庭", "父母", "爸妈", "家人", "老家", "亲属", "老人")),
    ("工作单位", ("公司", "单位", "上班", "工作", "就职", "任职", "所在单位", "雇主")),
    ("学校", ("学校", "大学", "院校", "母校", "上学", "读书", "就读")),
    ("专业", ("专业", "学科", "学院", "系所", "本科专业")),
    ("土木交通", ("土木", "交通", "道路", "公路", "桥梁", "路侧")),
    ("论文", ("论文", "文章", "稿子", "初稿", "投稿", "期刊", "审稿", "小论文")),
    ("导师", ("导师", "老师", "老板", "导师组", "指导教师", "教授")),
    ("恋人", ("女朋友", "女友", "对象", "恋人", "媳妇")),
    ("兴趣", ("爱好", "兴趣", "喜欢", "偏爱", "爱看", "爱玩")),
    ("居住", ("住址", "住在", "住处", "宿舍", "家在哪", "居家", "驻地", "住在哪")),
    ("城市", ("城市", "在哪个城市", "哪座城", "西安", "咸阳")),
    ("手机", ("电话", "手机", "号码", "联系方式", "手机号", "电话号")),
    ("邮箱", ("邮箱", "邮件", "email", "mail", "电子邮箱")),
    ("会议", ("会议", "例会", "开会", "组会", "周会", "讨论班")),
    ("时间", ("什么时候", "几点", "哪天", "时间", "日期", "时段")),
    ("地点", ("地点", "在哪", "位置", "场所", "会议室")),
    ("实习", ("实习", "打工", "社会实践", "见习", "工地")),
    ("经历", ("经历", "履历", "简历", "干过", "做过")),
    ("考试", ("考试", "考研", "考博", "备考", "复习", "笔试", "面试")),
    ("答辩", ("答辩", "开题", "预答辩", "毕业答辩", "中期检查")),
    ("技术", ("技术", "方法", "算法", "技术路线", "方案", "做法", "流程")),
    ("模型", ("模型", "网络", "检测器", "网络结构", "yolo", "注意力")),
    ("数据", ("数据", "数据集", "样本", "标注", "标签", "anylabeling", "标注数据")),
    ("实验", ("实验", "试验", "跑实验", "测试", "复现", "实验结果", "消融")),
    ("指标", ("结果", "精度", "指标", "准确率", "效果", "性能", "map值", "召回率")),
    ("代码", ("代码", "脚本", "程序", "源码", "仓库", "git", "调试")),
    ("系统", ("系统", "工程", "平台", "服务", "模块", "接口")),
    ("表情包", ("表情包", "表情", "贴图", "斗图", "梗图")),
    ("微信", ("微信", "企微", "消息", "发消息", "聊天记录", "群聊")),
    ("图片", ("照片", "图片", "截图", "图像", "相片")),
    ("睡眠", ("睡眠", "睡觉", "作息", "几点睡", "失眠", "熬夜")),
    ("饮食", ("饮食", "吃饭", "爱吃", "口味", "外卖", "下馆子", "想吃", "吃点")),
    ("咖啡", ("咖啡", "拿铁", "美式", "咖啡因", "星巴克", "提神")),
    ("运动", ("运动", "跑步", "健身", "锻炼", "打球")),
    ("健康", ("身体", "健康", "生病", "不舒服", "体检", "颈椎")),
    ("情绪", ("情绪", "心情", "开心", "难过", "焦虑", "压力")),
    ("性格", ("性格", "脾气", "个性", "为人", "人格")),
    ("计划", ("计划", "打算", "安排", "准备", "规划", "下一步")),
    ("日程", ("日程", "行程", "待办", "任务", "清单")),
    ("财务", ("花费", "预算", "工资", "收入", "报销", "开销")),
    ("车辆", ("车辆", "汽车", "开车", "车牌", "运输", "危化品")),
    ("未来", ("未来", "以后", "将来", "长期", "长远")),
    ("创新", ("创新", "创新点", "贡献", "新颖性", "新意", "novelty")),
    ("训练", ("训练", "微调", "收敛", "迭代", "epoch", "调参")),
    ("服务器", ("服务器", "显卡", "gpu", "算力", "机器")),
    ("网络设备", ("网卡", "断网", "联网", "网络连接", "路由器")),
    ("小说", ("小说", "长篇", "科幻", "角色", "主角", "剧情", "故事")),
)


def _build_alias_index() -> tuple[dict[str, int], list[str]]:
    """字符串 -> 组号。同一字符串出现在两组里属于配置错误，直接抛。"""
    index: dict[str, int] = {}
    names: list[str] = []
    for gid, (name, forms) in enumerate(ALIAS_GROUPS):
        names.append(name)
        for form in forms:
            key = form.lower()
            if len(key) < 2:
                raise ValueError(f"别称词太短（会误命中）：{name}/{form}")
            if key in index and index[key] != gid:
                raise ValueError(
                    f"别称词重复：{form!r} 同时属于「{names[index[key]]}」与「{name}」"
                )
            index[key] = gid
    return index, names


_FORM_INDEX, _CONCEPT_NAMES = _build_alias_index()

#: 供测试断言「至少 40 组」。
ALIAS_GROUP_COUNT = len(ALIAS_GROUPS)

# ---------------------------------------------------------------- 数字层
_AGE_INTENT = re.compile(r"多大|几岁|年龄|岁数|贵庚|多少岁")
_YEAR_INTENT = re.compile(r"哪一?年|什么时候|年份|几几年")
_BIRTH_YEAR = re.compile(
    r"(19\d{2}|20\d{2})\s*年\s*(?:出生|生)|出生(?:于|在|年份)?\s*(19\d{2}|20\d{2})|生于\s*(19\d{2}|20\d{2})"
)
_YEAR = re.compile(r"(19\d{2}|20\d{2})\s*年")
_AGE_STATED = re.compile(r"(\d{1,3})\s*岁")


def _first_year(text: str) -> int | None:
    for m in _BIRTH_YEAR.finditer(text):
        for g in m.groups():
            if g:
                return int(g)
    return None


@lru_cache(maxsize=4096)
def _text_year_set(text: str) -> frozenset[int]:
    return frozenset(int(y) for y in _YEAR.findall(text or ""))


def _numeric_score(query: str, text: str, now_year: int) -> tuple[float, str]:
    """数字层：返回 (0~1, 说明)。只在查询确实问数字时才给分。"""
    q = query or ""
    t = text or ""
    age_intent = bool(_AGE_INTENT.search(q))
    year_intent = bool(_YEAR_INTENT.search(q))
    q_years = _text_year_set(q)
    m_years = _text_year_set(t)

    if age_intent:
        birth = _first_year(t)
        if birth is not None:
            age = now_year - birth
            if 0 <= age <= 120:
                return 1.0, f"{birth}→{age}岁"
        stated = _AGE_STATED.search(t)
        if stated:
            return 0.9, f"直接写了{stated.group(1)}岁"

    if q_years and m_years:
        shared = q_years & m_years
        if shared:
            return 0.8, f"年份对上{'/'.join(str(y) for y in sorted(shared))}"

    if year_intent and m_years:
        return 0.6, f"记忆有年份{'/'.join(str(y) for y in sorted(m_years))}"

    return 0.0, ""


# ---------------------------------------------------------------- 文本层
@lru_cache(maxsize=8192)
def _grams(text: str) -> frozenset[str]:
    """与 _bigrams 同一算法，只是缓存一份（27 条记忆 × 30 查询会重复调用很多次）。"""
    from feiyu.memory_service import _bigrams

    return frozenset(_bigrams(text or ""))


@lru_cache(maxsize=8192)
def _concepts(text: str) -> tuple[int, ...]:
    """命中的概念组号（升序）。子串匹配，全部小写。"""
    low = (text or "").lower()
    if not low:
        return ()
    hit = {gid for form, gid in _FORM_INDEX.items() if form in low}
    return tuple(sorted(hit))


def _weighted_cue(weights: dict[str, float], t_grams: frozenset[str]) -> float:
    """与 _cue_weighted 同式，只是目标侧用缓存好的二元组。"""
    if not weights or not t_grams:
        return 0.0
    total = sum(weights.values())
    if total <= 0:
        return 0.0
    return sum(w for gram, w in weights.items() if gram in t_grams) / total


def baseline_cue(query: str, target: str) -> float:
    """字面层单条打分，等价于 memory_service._cue_weighted(_query_weights(q), t)。

    测试用它逐对断言「v2 的字面层和基线一模一样」。
    """
    return _cue_weighted(_query_weights(query or ""), target or "")


def _prep_memories(memories: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 dict 归一成内部结构。不修改入参。"""
    rows: list[dict[str, Any]] = []
    for raw in memories:
        mid = str(raw.get("memory_id") or raw.get("id") or "")
        text = str(raw.get("text") or raw.get("content") or "")
        if not mid or not text:
            continue
        meta = raw.get("metadata") or {}
        # 与 recall() 的过滤口径一致：已失效、已埋、已墓碑都不进召回。
        if raw.get("valid_until"):
            continue
        if raw.get("buried") or meta.get("buried"):
            continue
        if raw.get("deleted_tag") or meta.get("deleted_tag"):
            continue
        rows.append(
            {
                "memory_id": mid,
                "text": text,
                "kind": str(raw.get("kind") or "fact"),
                "importance": float(raw.get("importance") or 0.5),
                "updated_at_ms": _iso_to_ms(raw.get("updated_at") or raw.get("created_at")),
            }
        )
    return rows


def recall_v2(
    query: str,
    memories: Iterable[dict[str, Any]],
    k: int | None = None,
    *,
    now_year: int | None = None,
    now_ms: float | None = None,
) -> list[tuple[str, float, str]]:
    """三层召回。返回 [(memory_id, score, 命中理由)]，分数降序、同分按 id 升序。

    Args:
        query: 用户原话，不做任何改写。
        memories: Memory.as_dict() 形状的 dict 列表。
        k: 取前 k 条；None 表示返回所有得分 > 0 的。
        now_year: 算年龄用的当前年份；None 走系统时间。
        now_ms: 算时间衰减用的当前毫秒；None 走系统时间（测试可固定）。
    """
    q = (query or "").strip()
    if not q:
        return []

    year_now = now_year if now_year is not None else date.today().year
    now = now_ms if now_ms is not None else time.time() * 1000.0
    rows = _prep_memories(memories)

    weights = _query_weights(q)  # 基线原件，每个查询只算一次
    q_concepts = set(_concepts(q))

    scored: list[tuple[float, str, str]] = []
    for row in rows:
        text = row["text"]
        t_grams = _grams(text)
        t_concepts = set(_concepts(text))

        literal = _weighted_cue(weights, t_grams)
        alias = 0.0
        shared_concepts: set[int] = set()
        if q_concepts and t_concepts:
            shared_concepts = q_concepts & t_concepts
            alias = len(shared_concepts) / len(q_concepts)

        num, num_note = _numeric_score(q, text, year_now)
        if literal <= 0 and alias <= 0 and num <= 0:
            continue

        factor = (
            (0.55 + 0.45 * _recency(row["updated_at_ms"], now))
            * (0.7 + 0.3 * row["importance"])
            * KIND_WEIGHTS.get(row["kind"], DEFAULT_KIND_WEIGHT)
        )
        semantic = (ALIAS_WEIGHT * alias + NUM_WEIGHT * num) * factor

        parts: list[str] = []
        if literal > 0:
            score = LITERAL_TIER + literal * factor + LITERAL_TIER_EXTRA * semantic
            shared = sorted(set(weights) & t_grams)[:3]
            parts.append(f"字面{literal:.2f}({'|'.join(shared)})")
        else:
            score = semantic
        if alias > 0:
            names = "/".join(_CONCEPT_NAMES[g] for g in sorted(shared_concepts))
            parts.append(f"别称「{names}」")
        if num > 0:
            parts.append(f"数字{num_note}")

        if score <= MIN_SCORE:
            continue
        scored.append((score, row["memory_id"], " ".join(parts)))

    scored.sort(key=lambda item: (-item[0], item[1]))
    result = [(mid, round(score, 4), reason) for score, mid, reason in scored]
    if k is not None:
        return result[: max(0, int(k))]
    return result


__all__ = [
    "ALIAS_GROUPS",
    "ALIAS_GROUP_COUNT",
    "ALIAS_WEIGHT",
    "LITERAL_TIER",
    "NUM_WEIGHT",
    "baseline_cue",
    "recall_v2",
]
