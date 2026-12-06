"""长期记忆库：Engrava 存，我们自己召回。

为什么这么分工：
- Engrava 的 FTS5 用 unicode61 分词，中文整句才是一个 token，
  查「沥青」「危化品」全空。实测过，不能指望它做中文检索。
- 所以检索用我们自己的中文打分（和原来 serene 那套同一套公式），
  Engrava 只负责它擅长的事：取代（valid-time）、失效、归档、真删、审计、关系边。

对外全部同步。异步藏在内部一个专属事件循环线程里，不往桥接里渗。
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .home import project

# 召回用的常数（和原来 serene 的 recall 保持一致，别让人感觉换了个人）
HALF_LIFE_DAYS = 45.0
KIND_WEIGHTS = {
    "summary": 1.45,
    "promise": 1.30,
    "opinion": 1.20,
    "preference": 1.10,
    "fact": 1.05,
    "event": 1.00,
}
DEFAULT_KIND_WEIGHT = 1.00

_CJK = re.compile(r"[\u4e00-\u9fff]")

# 查询里的虚词，切出来的二元组基本没有信息量，还会把真答案挤下去。
# 「我在做什么课题」曾经因为「在做」两个字把项目记忆顶到第一。
FUNC_CHARS = set("的了着过是在有和与就都也还这那我你他她它很太什么吗呢吧啊呀把被给对从向跟")
STOP_BIGRAMS = {"在做", "做了", "我的", "你的", "他的", "什么", "怎么", "怎样", "为什", "么样", "这个", "那个", "一个", "不是", "可以", "没有"}

# 问法 → 记忆里的用词。字面对不上但人一听就懂的，全靠这张表。
# 只收多字的：单字在当前二元组切法下永远匹配不到，写了也白写。
# 扩展出来的词一律打 0.5 折（ALIAS_DISCOUNT）——它们是猜测，不能和原词同权。
ALIASES: dict[str, tuple[str, ...]] = {
    "多大": ("出生", "年生", "年龄"),
    "几岁": ("出生", "年生", "年龄"),
    "年龄": ("出生", "年生", "年龄"),
    "哪年生的": ("出生", "年生"),
    "哪年出生": ("出生", "年生"),
    "生日": ("出生", "生日", "年生"),
    "小说": ("科幻", "长篇", "写作", "稿"),
    "写到哪": ("写作", "进度", "稿"),
    "学校": ("大学", "本科", "读研", "研究生"),
    "读研": ("大学", "本科", "读研", "研究生"),
    "研究生": ("读研", "研究生", "大学"),
    "上学": ("大学", "本科", "读研"),
    "带学生": ("带教", "学生", "实验室"),
    "带教": ("带教", "学生"),
    "工地": ("实习", "工地", "中铁"),
    "打工": ("实习", "工地", "工作"),
    "实习": ("实习", "中铁", "工地"),
    "叫我": ("叫", "称呼"),
    "怎么叫": ("叫", "称呼"),
    "称呼": ("称呼", "叫", "名字"),
    "好话": ("附和", "好话", "顺着"),
    "夸我": ("附和", "夸", "好话"),
    "附和": ("附和", "顺着", "好话"),
    "家在哪": ("住", "常驻", "城市"),
    "哪个城市": ("住", "常驻", "城市"),
    "常住": ("住", "常驻", "城市"),
    "课题": ("课题", "研究", "方向", "论文"),
    "研究": ("课题", "研究", "方向"),
    "方向": ("课题", "研究", "方向"),
    "项目": ("项目", "课题", "在做"),
    "在做": ("项目", "课题", "在做"),
    "性格": ("性格", "脾气", "不喜欢"),
    "脾气": ("性格", "脾气"),
    "什么样的人": ("性格", "脾气", "不喜欢"),
    "爱好": ("喜欢", "爱好", "兴趣"),
    "喜欢什么": ("喜欢", "爱好", "兴趣"),
    "群里": ("群", "群聊"),
    "实验": ("实验", "训练", "模型"),
    "训练": ("训练", "模型", "实验"),
    "车辆": ("车", "车辆", "危化"),
    "加班": ("加班", "忙", "累"),
    "食堂": ("吃", "饭", "食堂"),
    "朋友": ("朋友", "兄弟"),
}

ALIAS_DISCOUNT = 0.5

# 召回引擎开关：默认 v2（三层排序）。要退回老逻辑设 FEIYU_RECALL=v1。
# 2026-11-19 实测（27 条库、25 个查询）：v1 hit@1 84% / hit@3 100%，
# v2 hit@1 88% / hit@3 100%，空召回都是 0。v2 的分数尺度不同（~2.0 vs ~0.26），
# 但没有任何地方拿分数比阈值（唯一的是 recall_v2 自己的 MIN_SCORE），所以换尺度不会漏召回。
# 取值只认 v1 / v2，其他值不抛异常，按 v2 回退并给一条警告。
RECALL_ENGINE = os.environ.get("FEIYU_RECALL", "v2")
if RECALL_ENGINE not in ("v1", "v2"):
    import warnings

    warnings.warn(f"未知 FEIYU_RECALL={RECALL_ENGINE!r}，按 v2 处理", RuntimeWarning)
    RECALL_ENGINE = "v2"


def _bigrams(text: str) -> set[str]:
    """中文按二元组切，英文数字按词切。"""
    text = (text or "").lower()
    grams: set[str] = set()
    for chunk in re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", text):
        if _CJK.search(chunk):
            if len(chunk) == 1:
                grams.add(chunk)
            else:
                grams.update(chunk[i : i + 2] for i in range(len(chunk) - 1))
        else:
            grams.add(chunk)
    return grams


def _is_stop(gram: str) -> bool:
    """两个字符都是虚词，或者整个二元组在停用表里，就当它没信息量。"""
    if gram in STOP_BIGRAMS:
        return True
    return len(gram) == 2 and all(char in FUNC_CHARS for char in gram)


def _query_weights(query: str) -> dict[str, float]:
    """查询 → 带权的二元组。

    原词权 1.0；别名扩展出来的词权 0.5。分母也把这些扩展词算进去，
    所以扩展不会把分数整体抬高，只是把「另一种说法」的命中补进来。
    """
    grams = _bigrams(query)
    weights = {gram: 1.0 for gram in grams if not _is_stop(gram)}
    if not weights:  # 整句都是虚词，退回原样，别把查询清空
        weights = {gram: 1.0 for gram in grams}
    lowered = (query or "").lower()
    for key, words in ALIASES.items():
        if key not in lowered:
            continue
        for word in words:
            for gram in _bigrams(word):
                if gram not in weights:
                    weights[gram] = ALIAS_DISCOUNT
    return weights


def _cue_weighted(weights: dict[str, float], target: str) -> float:
    """加权覆盖率：查询侧有权重的二元组，有多少落在记忆里。"""
    if not weights:
        return 0.0
    t = _bigrams(target)
    if not t:
        return 0.0
    total = sum(weights.values())
    if total <= 0:
        return 0.0
    return sum(weight for gram, weight in weights.items() if gram in t) / total


def _cue(query: str, target: str) -> float:
    """词面匹配度：查询的二元组有多少比例出现在记忆里（不含别名扩展）。"""
    q = _bigrams(query)
    if not q:
        return 0.0
    t = _bigrams(target)
    if not t:
        return 0.0
    return len(q & t) / len(q)


def _recency(updated_at_ms: float, now_ms: float) -> float:
    age_days = max(0.0, (now_ms - updated_at_ms) / 86_400_000.0)
    return 0.5 ** (age_days / HALF_LIFE_DAYS)


def _iso_to_ms(value: str | None) -> float:
    if not value:
        return 0.0
    text = str(value).replace("Z", "+00:00")
    try:
        from datetime import datetime

        return datetime.fromisoformat(text).timestamp() * 1000.0
    except Exception:
        return 0.0


# 保真度（一条轴，数字越大越详细）：3 详细（原文）→ 2 摘要 → 1 标题（一句高浓缩）。
# 墓碑不是第四层：它是某一块被删掉之后原地留下的标记，挂在 metadata 里。
LEVEL_FULL = 3
LEVEL_SUMMARY = 2
LEVEL_HEADLINE = 1


def _sync_times(value: Any) -> list[str]:
    """Engrava 的 metadata 只收标量，所以访问时间线用 | 串起来存。"""
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if v]
    if isinstance(value, str) and value:
        return [part for part in value.split("|") if part]
    return []


def _join_times(times: list[str], keep: int = 20) -> str:
    return "|".join(str(t) for t in times[-keep:])


def _mark(metadata: dict[str, Any], cut: str) -> None:
    """在 metadata 里追加一条墓碑标记（Engrava 不收列表，所以用字符串）。"""
    log = str(metadata.get("tombstones") or "")
    entry = f"{cut}@{_now_iso()}"
    parts = [p for p in log.split("；") if p] + [entry]
    metadata["tombstones"] = "；".join(parts[-6:])


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class Memory:
    """一条记忆，给她和桥接看的形状。"""

    memory_id: str
    text: str
    kind: str = "fact"
    subject: str = "owner"
    importance: float = 0.5
    level: int = 1
    valid_from: str | None = None
    valid_until: str | None = None
    source: str = ""
    access_count: int = 0
    # 2026-12-06 修：Engrava 的 record_access 只把它写成「最近一次被想起」，
    # 不碰 updated_at。召回练习和遗忘激活都该看这个，不该看 updated_at。
    last_accessed_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    score: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "text": self.text,
            "kind": self.kind,
            "subject": self.subject,
            "importance": self.importance,
            "level": self.level,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "source": self.source,
            "access_count": self.access_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "score": round(self.score, 4),
            "deleted_tag": str(self.metadata.get("deleted_tag") or ""),
            "buried": bool(self.metadata.get("buried")),
        }


class MemoryService:
    """同步门面。所有方法阻塞到结果返回，内部是 async。"""

    def __init__(
        self,
        data_dir: str | Path,
        service_name: str = "feiyu",
    ) -> None:
        self._data_dir = Path(data_dir)
        self._service_name = service_name
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._manager = None
        self._store = None
        self._start_lock = threading.Lock()
        self._started = False

    # ---------------- 生命周期 ----------------

    def start(self) -> "MemoryService":
        with self._start_lock:
            if self._started:
                return self
            # SQLite 删除/回滚时要写临时文件。默认 TEMP 在某些受限令牌下不可写，
            # 报出来是「unable to open database file」——看着像库坏了，其实是临时目录。
            # 所以固定用项目自己的临时目录，不猜系统那个能不能写。
            import os

            tmp_dir = self._data_dir.parent / "tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            os.environ["TMP"] = str(tmp_dir)
            os.environ["TEMP"] = str(tmp_dir)
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(
                target=self._loop.run_forever, name="memory-loop", daemon=True
            )
            self._thread.start()
            self._run(self._open())
            self._started = True
            return self

    async def _open(self) -> None:
        from engrava import EngravaManager

        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._manager = EngravaManager(data_dir=self._data_dir)
        await self._manager.__aenter__()
        self._store = await self._manager.get_store(self._service_name)

    def _run(self, coro):
        if self._loop is None:
            raise RuntimeError("MemoryService 还没 start()")
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    def close(self) -> None:
        if not self._started:
            return
        try:
            self._run(self._close())
        finally:
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._loop.stop)
            self._started = False

    async def _close(self) -> None:
        if self._manager is not None:
            await self._manager.__aexit__(None, None, None)
        self._manager = None
        self._store = None

    # ---------------- 内部工具 ----------------

    @staticmethod
    def _to_memory(record, score: float = 0.0) -> Memory:
        meta = dict(getattr(record, "metadata", None) or {})
        try:
            importance = float(meta.get("importance", 0.5))
        except (TypeError, ValueError):
            importance = 0.5
        try:
            level = int(meta.get("level", 1))
        except (TypeError, ValueError):
            level = 1
        return Memory(
            memory_id=str(getattr(record, "thought_id", "")),
            text=str(getattr(record, "content", "") or getattr(record, "essence", "")),
            kind=str(meta.get("kind", "fact")),
            subject=str(meta.get("subject", "owner")),
            importance=importance,
            level=level,
            valid_from=getattr(record, "valid_from", None),
            valid_until=getattr(record, "valid_until", None),
            source=str(getattr(record, "source", "") or ""),
            access_count=int(getattr(record, "access_count", 0) or 0),
            last_accessed_at=getattr(record, "last_accessed_at", None),
            created_at=getattr(record, "created_at", None),
            updated_at=getattr(record, "updated_at", None),
            score=score,
            metadata=meta,
        )

    # ---------------- 写 ----------------

    def remember(
        self,
        text: str,
        *,
        kind: str = "fact",
        subject: str = "owner",
        importance: float = 0.5,
        source: str = "",
        valid_from: str | None = None,
        supersedes: str | None = None,
        deduplicate: bool = True,
    ) -> Memory:
        """记一件事。返回落库后的记忆。

        supersedes 给了就先让旧那条失效（不并存、也不删），
        这是「同一件事有新说法」的唯一正确写法。
        """
        return self._run(
            self._remember(
                text,
                kind=kind,
                subject=subject,
                importance=importance,
                source=source,
                valid_from=valid_from,
                supersedes=supersedes,
                deduplicate=deduplicate,
            )
        )

    async def _remember(self, text, *, kind, subject, importance, source, valid_from, supersedes, deduplicate):
        clean = (text or "").strip()
        if not clean:
            raise ValueError("记忆内容不能为空")
        # 纯标点、纯符号过得了 strip，但切不出任何可检索的片段：
        # 写进去永远召回不到，只是白占一个位置。这种直接拒。
        if not _bigrams(clean):
            raise ValueError("这句话里没有能记住的字（只有标点或符号）")

        now = _now_iso()
        if supersedes:
            try:
                await self._store.invalidate_thought(supersedes, now)
            except Exception:
                pass  # 旧的那条找不到也要把新的写进去

        metadata = {
            "kind": kind,
            "subject": subject,
            "importance": float(importance),
            "level": LEVEL_FULL,
            # ACT-R 要的是「历次被想起的时间点」，不是次数。
            # 只留最近 20 个，够算激活，也不让元数据无限膨胀。
            "access_times": now,
        }
        if supersedes:
            metadata["supersedes"] = supersedes

        record = await self._store.remember(
            clean,
            metadata=metadata,
            deduplicate=bool(deduplicate),
        )
        # valid_from 单独补，Engrava 的 remember() 不收这个参数
        if valid_from:
            try:
                record = await self._store.update_thought(
                    record.thought_id, valid_from=valid_from
                )
            except Exception:
                pass
        return self._to_memory(record)

    def reinforce(self, memory_id: str) -> None:
        """想起一次。ACT-R 的访问时间线就靠这个。"""
        self._run(self._reinforce(memory_id))

    async def _reinforce(self, memory_id: str) -> None:
        # 2026-12-06 修：只调 record_access，不再 update_thought 改 metadata。
        # Engrava 的 update_thought 会把 updated_at 重写成现在（它自己写明
        # 「updated_at is always owned」），而召回排序按 updated_at 算新鲜度——
        # 被问过的记忆就永远浮在最上面，从没被问过的重要记忆反而沉底。
        # record_access 只动 access_count / last_accessed_at，不碰 updated_at。
        await self._store.record_access(memory_id)

    def update(self, memory_id: str, **changes: Any) -> Memory:
        """改一条（等级、重要度、正文）。"""
        return self._run(self._update(memory_id, changes))

    async def _update(self, memory_id: str, changes: dict[str, Any]) -> Memory:
        record = await self._store.get_thought(memory_id)
        if record is None:
            raise KeyError(f"没有这条记忆：{memory_id}")
        metadata = dict(record.metadata or {})
        patch: dict[str, Any] = {}
        for key in ("level", "kind", "subject", "importance"):
            if key in changes:
                metadata[key] = changes[key]
        if "text" in changes:
            text = str(changes["text"]).strip()
            patch["content"] = text
            patch["essence"] = text[:200]
        if "valid_until" in changes:
            patch["valid_until"] = changes["valid_until"]
        patch["metadata"] = metadata
        record = await self._store.update_thought(memory_id, **patch)
        return self._to_memory(record)

    def forget(self, memory_id: str) -> bool:
        """真删（连墓碑都不留，只在日志里留痕）。

        删完必须收尾：不 optimize + VACUUM 的话，整句原文还躺在空闲页和
        FTS 段里——关掉库用字节搜索照样能捞出来（取证结果，见 STATUS 坑 36）。

        钉住的（技能类）不许删：她的能力说明要是能被删掉，她就真的不会了。
        """
        if self.is_pinned(memory_id):
            return False
        removed = bool(self._run(self._store.delete_thought(memory_id)))
        if removed:
            try:
                self.vacuum()
            except Exception:
                pass  # 删已经成功了，收尾失败不能反过来报"没删掉"
        return removed

    # ---------------- 钉住的记忆（技能） ----------------

    def pin(self, memory_id: str, on: bool = True) -> Memory:
        """给一条记忆上钉/拔钉。

        技能类的东西（微信这边怎么引用、怎么看全部、有哪些工具）钉住之后：
        她自己删不掉、系统遗忘也不碰——忘了技能等于残废。
        """
        return self.set_meta(memory_id, pinned=bool(on))

    def is_pinned(self, memory_id: str) -> bool:
        memory = self.get(memory_id)
        return bool(memory and memory.metadata.get("pinned"))

    # ---------------- 遗忘 ----------------

    def demote(
        self,
        memory_id: str,
        *,
        level: int,
        text: str,
        cut: str = "",
        vacuum: bool = True,
    ) -> Memory:
        """降一级：正文换成更短的那版，被换掉的原文就此消失。

        cut 是墓碑文字（「原文已删」/「摘要已删」），记进 metadata，
        以后看审计时能知道哪一块是被忘掉的——但那一块的内容找不回来了。

        vacuum=False 给遗忘引擎用：它一轮要降很多条，自己在最后收一次尾就行，
        不必每降一条就 VACUUM 一遍。
        """
        return self._run(
            self._demote(memory_id, level=level, text=text, cut=cut, vacuum=vacuum)
        )

    async def _demote(
        self,
        memory_id: str,
        *,
        level: int,
        text: str,
        cut: str,
        vacuum: bool = True,
    ) -> Memory:
        record = await self._store.get_thought(memory_id)
        if record is None:
            raise KeyError(f"没有这条记忆：{memory_id}")
        metadata = dict(record.metadata or {})
        if metadata.get("pinned"):
            # 钉住的技能记忆不压缩：压成标题就只剩一句「微信怎么用」，等于没了
            return self._to_memory(record)
        metadata["level"] = int(level)
        metadata["demoted_at"] = _now_iso()
        if cut:
            _mark(metadata, cut)
        clean = str(text).strip() or "（已压缩）"
        original = str(getattr(record, "content", "") or "")
        record = await self._store.update_thought(
            memory_id, content=clean, essence=clean[:200], metadata=metadata
        )
        # 被换掉的原文也算销毁了，顺手把库文件里的空档填掉
        # （await _vacuum：这段代码本身就在记忆库事件循环上，同步版会自己等自己）
        if original and original != clean and vacuum:
            try:
                await self._vacuum()
            except Exception:
                pass
        return self._to_memory(record)

    def self_forget(self, memory_id: str) -> Memory:
        """她自己说「这条我不要了」。

        权限边界：正文和摘要可以删，**那一句标题删不掉**——它是这条记忆
        存在过的索引。标签记成「主动删除」，和系统遗忘区分开。
        """
        return self._run(self._self_forget(memory_id))

    async def _self_forget(self, memory_id: str) -> Memory:
        from .forgetting import headline

        record = await self._store.get_thought(memory_id)
        if record is None:
            raise KeyError(f"没有这条记忆：{memory_id}")
        metadata = dict(record.metadata or {})
        if metadata.get("pinned"):
            # 技能记忆她也不能自己删：可以不用，不能不会
            raise PermissionError("这条钉住了（技能类记忆），删不掉；要用不上就留着当说明书。")
        source_text = str(getattr(record, "content", "") or getattr(record, "essence", ""))
        short = headline(source_text)
        metadata["level"] = LEVEL_HEADLINE
        metadata["deleted_by"] = "self"
        metadata["deleted_at"] = _now_iso()
        metadata["deleted_tag"] = "主动删除"
        _mark(metadata, "她自己删掉了正文和摘要")
        record = await self._store.update_thought(
            memory_id, content=short, essence=short[:200], metadata=metadata
        )
        # 正文被销毁了，把库里那块空档填掉。
        # 注意必须 await self._vacuum()：这里本身就跑在记忆库那个事件循环线程上，
        # 调同步版 vacuum() 会自己等自己，卡死（2026-11-19 踩过）
        if source_text and source_text.strip() != short.strip():
            try:
                await self._vacuum()
            except Exception:
                pass
        return self._to_memory(record)

    def tombstone(
        self, memory_id: str, *, by: str = "system", reason: str = "", vacuum: bool = True
    ) -> Memory:
        """连标题也抹掉，整条只剩墓碑：谁删的、什么时候、为什么。

        语义为零——召回永远看不到，但库里有据可查。
        vacuum=False 给遗忘引擎用：那一轮末尾它会自己收一次尾。
        """
        return self._run(self._tombstone(memory_id, by=by, reason=reason, vacuum=vacuum))

    async def _tombstone(
        self, memory_id: str, *, by: str, reason: str, vacuum: bool = True
    ) -> Memory:
        record = await self._store.get_thought(memory_id)
        if record is None:
            raise KeyError(f"没有这条记忆：{memory_id}")
        metadata = dict(record.metadata or {})
        if metadata.get("pinned"):
            # 立墓碑是不可逆的：钉住的技能记忆连这一步也不许
            raise PermissionError("这条钉住了（技能类记忆），不能立墓碑。")
        _mark(metadata, "标题已删")
        original = str(getattr(record, "content", "") or "")
        metadata.update(
            {
                "buried": True,
                # 2026-12-06 修：墓碑也是一级（0 级）。原来只写 buried，
                # level 还停在 1，界面「墓碑 N 条」就永远是 0。
                "level": 0,
                "buried_by": by,
                "buried_at": _now_iso(),
                "bury_reason": reason,
            }
        )
        record = await self._store.update_thought(
            memory_id,
            content="（已遗忘）",
            essence="（已遗忘）",
            valid_until=_now_iso(),
            metadata=metadata,
        )
        # 正文已经销毁，把库里那块空档填掉（这里在同一事件循环上，见 _self_forget 的注释）
        if vacuum and original and original.strip() not in ("", "（已遗忘）"):
            try:
                await self._vacuum()
            except Exception:
                pass
        return self._to_memory(record)

    def vacuum(self) -> dict[str, Any]:
        """把删掉的内容真正从文件里挤出去（optimize + VACUUM + checkpoint）。"""
        return dict(self._run(self._vacuum()) or {})

    async def _vacuum(self) -> dict[str, Any]:
        db = getattr(self._store, "_db", None)
        if db is None:
            return {}
        # 1) FTS5 的段是懒合并的：正文改了，旧词条还躺在 thought_fts_data 里。
        #    不 optimize 的话，文件里仍然搜得到已经删掉的原话。
        try:
            async with db.execute(
                "INSERT INTO thought_fts(thought_fts) VALUES('optimize')"
            ) as cursor:
                await cursor.fetchall()
            await db.commit()
        except Exception:
            pass  # 没有 FTS 表也不该让整步失败
        # 2) 重建库文件，把空闲页丢掉
        async with db.execute("VACUUM") as cursor:
            await cursor.fetchall()
        await db.commit()
        # 3) 再 checkpoint，把重建结果写回主文件（顺序反了就白做）
        async with db.execute("PRAGMA wal_checkpoint(TRUNCATE)") as cursor:
            await cursor.fetchall()
        await db.commit()
        stats: dict[str, Any] = {}
        try:
            async with db.execute("PRAGMA page_count") as cursor:
                stats["pages"] = (await cursor.fetchone())[0]
            async with db.execute("PRAGMA freelist_count") as cursor:
                stats["free_pages"] = (await cursor.fetchone())[0]
        except Exception:
            pass
        return stats

    # ---------------- 读 ----------------

    def get(self, memory_id: str) -> Memory | None:
        record = self._run(self._store.get_thought(memory_id))
        return None if record is None else self._to_memory(record)

    def all(self, *, include_expired: bool = False, include_buried: bool = False, limit: int = 5000) -> list[Memory]:
        records = self._run(
            self._store.list_thoughts(include_expired=include_expired, limit=limit)
        )
        rows = [self._to_memory(r) for r in records]
        if not include_buried:
            rows = [m for m in rows if not m.metadata.get("buried")]
        if not include_expired:
            # Engrava 的 list_thoughts(include_expired=) 看的是 expires_at，
            # 不看 valid_until——被新说法取代的、已被墓碑的，都得自己再滤一遍。
            rows = [m for m in rows if not m.valid_until]
        return rows

    def recall(self, query: str, k: int = 5) -> list[Memory]:
        """中文召回：自己的打分，不靠 Engrava 的 FTS。"""
        query = (query or "").strip()
        if not query:
            return []
        if RECALL_ENGINE == "v2":
            return self._recall_v2(query, k)
        now_ms = time.time() * 1000.0
        weights = _query_weights(query)
        scored: list[Memory] = []
        for memory in self.all():
            if memory.valid_until:  # 已失效的不进结果
                continue
            cue = _cue_weighted(weights, memory.text)
            if cue <= 0:
                continue
            weight = KIND_WEIGHTS.get(memory.kind, DEFAULT_KIND_WEIGHT)
            # 2026-12-06 修：排序锚点用 created_at，不用 updated_at。
            # reinforce 已经不再刷 updated_at，但遗忘引擎写 low_streak 仍会
            # 重写它；拿它算新鲜度等于「谁被系统处理过谁就浮上来」。
            recency = _recency(_iso_to_ms(memory.created_at or memory.updated_at), now_ms)
            score = cue * (0.55 + 0.45 * recency) * (0.7 + 0.3 * memory.importance) * weight
            memory.score = score
            scored.append(memory)
        # 同分时先看谁更被在乎，再让类型权重决定——否则「项目要求」会靠 preference
        # 的 1.10 压过真正讲项目的那条 fact。
        scored.sort(key=lambda m: (m.score, m.importance), reverse=True)
        top = scored[: max(1, int(k))]
        # 被想起一次就该算一次：这是 ACT-R 的「练习」，也是不让记忆白死的关键。
        for memory in top:
            try:
                self.reinforce(memory.memory_id)
            except Exception:
                pass
        return top

    def _recall_v2(self, query: str, k: int) -> list[Memory]:
        """v2 三层排序（字面 + 别称 + 数字），返回仍是 Memory 列表。

        recall_v2 顶层反向 import 本模块，所以这里必须惰性导入，避免循环导入。
        排序结果按 memory_id 映射回 Memory 并回填 score；召回即练习的 reinforce 保留。
        """
        from feiyu.recall_v2 import recall_v2

        memories = self.all()
        by_id = {memory.memory_id: memory for memory in memories}
        limit = max(1, int(k))
        # 2026-12-06 修：排序的时间锚点换成 created_at。recall_v2 读的是
        # row["updated_at"]，而 updated_at 会被遗忘引擎的 low_streak 写回刷新，
        # 导致「刚被系统处理过」被误当成「刚被想起」。reinforce 已不再碰
        # updated_at；这里再把排序锚点固定到创建时间，彻底断开回授。
        rows = []
        for memory in memories:
            row = memory.as_dict()
            row["updated_at"] = memory.created_at or memory.updated_at
            rows.append(row)
        ranked = recall_v2(query, rows, k=limit)
        debug = os.environ.get("FEIYU_RECALL_DEBUG") == "1"
        top: list[Memory] = []
        for memory_id, score, reason in ranked:
            memory = by_id.get(memory_id)
            if memory is None:
                continue
            memory.score = score
            if debug:
                print(f"[recall-v2] {memory_id} score={score:.4f} 理由：{reason}")
            top.append(memory)
        # 与 v1 一致：被想起一次就练习一次，异常照样吞掉，不让召回失败。
        for memory in top:
            try:
                self.reinforce(memory.memory_id)
            except Exception:
                pass
        return top

    def count(self) -> int:
        return int(self._run(self._store.count_thoughts()))

    def set_meta(self, memory_id: str, **values: Any) -> Memory:
        """只改元数据。遗忘引擎记「连续几次判定要忘」就靠它。"""
        return self._run(self._set_meta(memory_id, values))

    async def _set_meta(self, memory_id: str, values: dict[str, Any]) -> Memory:
        record = await self._store.get_thought(memory_id)
        if record is None:
            raise KeyError(f"没有这条记忆：{memory_id}")
        metadata = dict(record.metadata or {})
        metadata.update(values)
        record = await self._store.update_thought(memory_id, metadata=metadata)
        return self._to_memory(record)

    def audit(self, memory_id: str) -> dict[str, Any]:
        """一条记忆的来龙去脉。"""
        memory = self.get(memory_id)
        if memory is None:
            return {}
        edges = self._run(self._store.get_edges(memory_id))
        return {
            "memory": memory.as_dict(),
            "edges": [getattr(e, "edge_type", "") for e in edges],
        }


# 2026-12-06 开源：路径改由 home() 推导
def open_service(data_dir: str | Path = str(project("data", "memory"))) -> MemoryService:
    return MemoryService(data_dir).start()


if __name__ == "__main__":
    # 2026-12-06 开源：路径改由 home() 推导
    service = open_service(str(project("data", "memory-smoke")))
    print("现有：", service.count())
    for item in service.recall("他叫什么", 3):
        print(f"  {item.score:.3f} {item.text[:40]}")
    service.close()