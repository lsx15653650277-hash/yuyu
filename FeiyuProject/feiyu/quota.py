"""额度：按 token 记账，不按钱。

为什么改成 token（2026-11-23 主人定）：
钱是抽象单位，她看不懂「¥0.06」是多少；token 是具体的——「今天还能处理三千万字」，
她自己能算还剩多少、要不要省着点。

三个来源：
  1. **每日额度**：每天重置。用不完可以结转到明天，但按对数衰减——
     省得越多，带过去越少，防止「天天省着用、攒一堆用不掉」。
  2. **结转**：昨天没用完的一小部分，过期作废。
  3. **红包**：主人发的，永久有效，不参与衰减、不跟着日子清零。

记账口径：一轮的 token 消耗 = 命中 + 未命中 + 输出，全部计入。
为什么把命中算进去：她的上下文越大，每一轮付的钱越多，命中就是那笔钱——
只算「新 token」会把「抱着 15 万字上下文聊天」这件事算成免费，那就失真了。

跟钱的关系：这个模块只数 token，不换算价格。价格在 wallet.py 那边。
"""

from __future__ import annotations

import json
import random
import math
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

# 每日额度，单位是「计费 token」，不是原始 token。
#
# 一个计费 token = 一个「未命中缓存的输入 token」的价钱。折算方法见 _billable()：
#   命中 × 0.02 ＋ 未命中 × 1 ＋ 输出 × 4
# 这样 计费token × 未命中单价 就是真实花费，误差只剩峰谷价差（低谷打五折）。
#
# 2026-11-24 主人定：日额度 500 万计费 token，红包四档 1 万 / 10 万 / 100 万 / 500 万。
DEFAULT_DAILY = 5_000_000

# 结转衰减：带过去的量 = 日额度 × ln(1 + 没用完/日额度) × 这个系数
# 系数 0.5 的效果：省下 1 天 → 带过去约 0.35 天；省下 5 天 → 约 0.9 天；再多也就 1 天出头
CARRY_FACTOR = 0.5

# 红包四档。最大一档正好一天的额度，最小的是它的千分之一。
# 按「天」的分数算：主人改了日额度，红包跟着变。
# 现在日额度 500 万，所以四档正好是 1 万 / 10 万 / 100 万 / 500 万。
TIER_FRACTIONS: dict[str, tuple[float, str]] = {
    "小红包": (0.002, "够说几句"),
    "中红包": (0.02, "够聊一阵"),
    "大红包": (0.2, "够用半天"),
    "特大红包": (1.0, "够用一整天"),
}

# 给外面读的：一档多少钱，按当前日额度算（只读展示用）
TIERS: dict[str, dict[str, Any]] = {
    name: {"amount": int(DEFAULT_DAILY * frac), "note": note}
    for name, (frac, note) in TIER_FRACTIONS.items()
}

# 额度空了之后还允许做的事：跟主人说话永远不卡（不然额度一空她就变哑巴，那是死锁）
ALWAYS_ALLOWED = {"owner_chat"}

# 疲劳值的权重。剩余额度、今日消耗这两项占大头，其余是陪衬。
FATIGUE_WEIGHTS = {
    "remaining": 0.40,
    "today_used": 0.30,
    "carried_zero": 0.10,   # 结转和红包都见底了
    "night": 0.10,          # 深夜还在干活
    "turns": 0.10,          # 今天说了多少句
}


def _today() -> str:
    return date.today().isoformat()


def _now_ms() -> int:
    return int(time.time() * 1000)


class Quota:
    """她今天还能处理多少 token。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.path = self.root / "data" / "quota" / "state.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ledger = self.root / "data" / "wallet.jsonl"
        self.turns_path = self.root / "data" / "quota" / "turns.jsonl"
        self.state = self._load()
        self._rollover()

    # ---------- 存盘 ----------

    def _load(self) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text("utf-8"))
        except Exception:
            value = {}
        if not isinstance(value, dict):
            value = {}
        value.setdefault("daily", DEFAULT_DAILY)
        value.setdefault("cap", DEFAULT_DAILY * 3)   # 结转 + 红包 最多攒这么多
        value.setdefault("carried", 0)
        value.setdefault("carried_day", "")
        value.setdefault("bonus", 0)
        value.setdefault("gifts", [])
        value.setdefault("history", {})
        # 活力指数：{"day": 日期, "capacity": 当天活力上限, "energy": 0~1, "at": 上次结算时间}
        if not isinstance(value.get("vitality"), dict):
            value["vitality"] = {}
        return value

    def save(self) -> None:
        try:
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), "utf-8")
            temporary.replace(self.path)
        except Exception:
            pass

    # ---------- 一天一次：结转 ----------

    def _rollover(self) -> None:
        """跨天了就把昨天没用完的一小部分带过来。"""
        today = _today()
        if self.state.get("carried_day") == today:
            return
        yesterday = self.state.get("carried_day") or ""
        daily = int(self.state.get("daily") or DEFAULT_DAILY)
        if yesterday:
            # 昨天实际用了多少，从账本里数
            used = self._used_on(yesterday)
            unused = max(0, daily - used)
            carried = self._carry_amount(unused, daily)
            cap = int(self.state.get("cap") or daily * 3)
            # 结转不能超过上限（红包另算，红包是永久额度）
            self.state["carried"] = min(carried, max(0, cap - int(self.state.get("bonus") or 0)))
            self.state["carried_from"] = yesterday
            self.state["carried_unused"] = unused
        else:
            self.state["carried"] = 0
        self.state["carried_day"] = today
        self.save()

    @staticmethod
    def _carry_amount(unused: int, daily: int) -> int:
        """对数衰减：省得越多，带的越不成比例。"""
        if unused <= 0 or daily <= 0:
            return 0
        return int(daily * math.log(1 + unused / daily) * CARRY_FACTOR)

    # ---------- 用量（从账本数，不另存计数器） ----------

    # 兜底系数（价格表读不到时用）：命中便宜 50 倍、输出贵 4 倍
    HIT_WEIGHT = 0.02
    OUT_WEIGHT = 4.0

    @classmethod
    def _weights(cls, model: str | None) -> tuple[float, float]:
        """按这个模型的价格算倍率。换模型之后自动跟着变。"""
        try:
            from .wallet import weights_for

            hit_weight, out_weight = weights_for(model)
            if hit_weight > 0 and out_weight > 0:
                return hit_weight, out_weight
        except Exception:  # noqa: BLE001
            pass
        return cls.HIT_WEIGHT, cls.OUT_WEIGHT

    @classmethod
    def _billable(cls, hit: int, miss: int, out: int, model: str | None = None) -> int:
        """把一轮的原始 token 折成「计费 token」。

        2026-11-28 改：逐行按那一行实际用的模型算，不再全表一个固定系数。
        账本里换过模型也照样对得上。
        """
        hit_weight, out_weight = cls._weights(model)
        return int(hit * hit_weight + miss + out * out_weight)

    def _used_on(self, day: str) -> int:
        """某一天她一共花了多少计费 token（所有轮次都算，含跟主人聊天的）。"""
        total = 0
        try:
            lines = self.ledger.read_text("utf-8").splitlines()
        except Exception:
            return 0
        for line in lines:
            try:
                row = json.loads(line)
            except Exception:
                continue
            at = row.get("at") or 0
            if not at:
                continue
            if datetime.fromtimestamp(at / 1000).date().isoformat() != day:
                continue
            total += self._billable(
                int(row.get("hit") or 0),
                int(row.get("miss") or 0),
                int(row.get("out") or 0),
                row.get("model"),
            )
        return total

    def used_today(self) -> int:
        return self._used_on(_today())

    def turns_today(self) -> int:
        count = 0
        try:
            lines = self.ledger.read_text("utf-8").splitlines()
        except Exception:
            return 0
        today = _today()
        for line in lines:
            try:
                row = json.loads(line)
            except Exception:
                continue
            at = row.get("at") or 0
            if at and datetime.fromtimestamp(at / 1000).date().isoformat() == today:
                count += 1
        return count

    # ---------- 余额 ----------

    @property
    def daily(self) -> int:
        return int(self.state.get("daily") or DEFAULT_DAILY)

    @property
    def bonus(self) -> int:
        return int(self.state.get("bonus") or 0)

    @property
    def carried(self) -> int:
        return int(self.state.get("carried") or 0)

    def remaining(self) -> int:
        """今天还能用多少（每日剩余 + 结转 + 红包）。"""
        return max(0, self.daily - self.used_today()) + self.carried + self.bonus

    def ratio_left(self) -> float:
        total = self.daily + self.carried + self.bonus
        if total <= 0:
            return 0.0
        return max(0.0, min(1.0, self.remaining() / total))

    def report(self) -> dict[str, Any]:
        used = self.used_today()
        history = self.state.get("history") or {}
        history[_today()] = used
        # 只留最近 31 天
        keys = sorted(history)[-31:]
        self.state["history"] = {key: history[key] for key in keys}
        data = {
            "day": _today(),
            "daily": self.daily,
            "used": used,
            "carried": self.carried,
            "bonus": self.bonus,
            "remaining": self.remaining(),
            "cap": int(self.state.get("cap") or 0),
            "history": self.state["history"],
            "gifts": (self.state.get("gifts") or [])[-10:],
        }
        # 给插件和面板看的一份：插件是 JS，读不了 Python 的账本
        try:
            status = self.root / "data" / "quota" / "status.json"
            status.write_text(
                json.dumps(
                    {
                        "day": data["day"],
                        "daily": data["daily"],
                        "used": data["used"],
                        "remaining": data["remaining"],
                        "allow": data["remaining"] > 0,
                        "at": _now_ms(),
                    },
                    ensure_ascii=False,
                ),
                "utf-8",
            )
        except Exception:
            pass
        return data

    # ---------- 能不能干这件事 ----------

    def allowed(self, feature: str = "feature") -> bool:
        """主人私聊永远放行；别的功能额度见底就拦。"""
        if feature in ALWAYS_ALLOWED:
            return True
        return self.remaining() > 0

    def refuse_text(self) -> str:
        return "额度空了，今天先到这儿。等明天吧——想跟我说话随时都行，那个不算。"

    # ---------- 主人改额度 ----------

    def set_daily(self, amount: int) -> dict[str, Any]:
        self.state["daily"] = max(0, int(amount))
        self.save()
        return self.report()

    def set_cap(self, amount: int) -> dict[str, Any]:
        self.state["cap"] = max(0, int(amount))
        self.save()
        return self.report()

    def gift(self, tier: str) -> dict[str, Any]:
        if tier not in TIER_FRACTIONS:
            return {"ok": False, "error": f"没有「{tier}」这一档"}
        amount = int(self.daily * TIER_FRACTIONS[tier][0])
        self.state["bonus"] = self.bonus + amount
        gifts = self.state.setdefault("gifts", [])
        gifts.append({"at": _now_ms(), "tier": tier, "amount": amount})
        self.state["gifts"] = gifts[-50:]
        # 红包算「新额度到账」：活力立刻回一截（最多回到满格）
        state_v = self.state.setdefault("vitality", {})
        if state_v:
            state_v["energy"] = min(1.0, float(state_v.get("energy") or 1.0) + 0.20)
            # 也把当天上限抬高，别让活力被旧上限卡死
            state_v["capacity"] = int(state_v.get("capacity") or self.daily) + amount
            state_v["at"] = _now_ms()
        self.save()
        return {"ok": True, "tier": tier, "amount": amount, "bonus": self.bonus}

    # ---------- 疲劳 ----------

    def vitality(self) -> dict[str, Any]:
        """活力指数：干活掉、歇着回、红包回血。

        和账单绑定的做法：
            上限 = 日额度 × 当天随机（同一天固定，不会每次刷新都跳）
            花掉的 token ÷ 上限 = 掉了多少
            歇的时间越长回来一点，但「今天已经花了多少」会压低回升速率和天花板
        """
        import random

        today = _today()
        state = self.state.setdefault("vitality", {})

        # 跨天：重新摇一个当天的上限，活力满格
        if state.get("day") != today:
            seed = sum(ord(ch) for ch in today)
            rng = random.Random(seed)  # 同一天永远是同一个数，刷新面板不会变
            factor = 0.85 + rng.random() * 0.30
            state.update(
                {
                    "day": today,
                    "capacity": max(1, int(self.daily * factor)),
                    "energy": 1.0,
                    "at": _now_ms(),
                }
            )

        # 上限 = 日额度 × 当天随机 + 永久额度（红包是实打实的新额度）
        capacity = max(1, int(state.get("capacity") or self.daily) + int(self.bonus))
        spent = int(self.used_today())

        # 花费带来的下降
        spent_ratio = min(1.0, spent / capacity)

        # 歇着回来多少：越累回得越慢（闲着 10 分钟回 0.4%×(1-花费比)）
        last_at = int(state.get("at") or _now_ms())
        idle_minutes = max(0.0, (_now_ms() - last_at) / 60000.0)
        recover_rate = 0.004 * max(0.1, 1.0 - spent_ratio)  # 每分钟
        recovered = min(0.30, idle_minutes * recover_rate)

        # 天花板：花得多就封得低（花满就基本回不来）
        ceiling = max(0.05, 1.0 - spent_ratio * 0.95)
        raw = (1.0 - spent_ratio) + recovered
        energy = max(0.02, min(ceiling, raw))

        state["energy"] = energy
        state["at"] = _now_ms()

        return {
            "energy": round(energy, 3),
            "capacity": capacity,
            "spent": spent,
            "spent_ratio": round(spent_ratio, 3),
            "ceiling": round(ceiling, 3),
        }

    def fatigue(self) -> dict[str, Any]:
        """0~100，越大越累。现在完全挂在活力指数上。"""
        info = self.vitality()
        energy = float(info["energy"])
        value = int(round(max(0, min(100, (1.0 - energy) * 100))))
        if value >= 80:
            mood = "很累"
        elif value >= 60:
            mood = "有点累"
        elif value >= 35:
            mood = "还行"
        else:
            mood = "精神"
        return {
            "value": value,
            "mood": mood,
            "energy": round(energy, 3),
            "capacity": info["capacity"],
            "spent_ratio": info["spent_ratio"],
            "left_ratio": round(self.ratio_left(), 3),
            "turns": self.turns_today(),
        }

    #: 形容「现在多累」的话，不说数字。
    #: 同一档里换着说，每次读到的措辞不完全一样——她就不会背下来了。
    _TIRED_WORDS: dict[str, tuple[str, ...]] = {
        "精神": ("眼下挺精神", "还有劲", "状态不错", "这会儿很清楚"),
        "还行": ("有点乏，但不碍事", "还行，能撑", "略累，还转得动"),
        "有点累": ("有点累了", "倦了", "脑子开始钝", "想少说两句"),
        "很累": ("很累", "快撑不住", "脑子发木", "只想躺着"),
    }

    def fatigue_hint(self) -> str:
        """贴给她的一句：只报状态，不给行为指示。

        2026-12-06 主人定：不要暗示「你现在不该主动说话」。以前这四档后面跟着
        「该回的回，别硬撑」「话短一点」「能少说就少说，别主动找事」——那是替她
        拿主意；状态是什么就说什么，怎么用她自己的事。
        """
        info = self.fatigue()
        level = info.get("mood") or "还行"
        words = self._TIRED_WORDS.get(level) or self._TIRED_WORDS["还行"]
        said = random.choice(words)
        return f"（你{said}。以最新为准）"
