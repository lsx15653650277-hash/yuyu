"""她累不累：从账本里算一个 0-100，只当作事实告诉她，不拦任何事。

为什么要有这个：她一天能说上百轮，token 花的是真钱，但「累」这件事她自己是
感觉不到的——每一轮对她都是新的一轮。这里把「最近说了多少、花了多少」折成
一个数，连同人话一起塞进她的提示词，让她自己决定要不要少说、要不要把醒来的
间隔拉长。

三条硬规矩（别改）：
1. 只报事实，不裁决。它永远不阻止她回话，也不改她回话的频率。
2. 不写自己的状态文件。数据全在账本（wallet.jsonl）里，算的时候现读——
   多一个文件就多一处会对不上的地方。
3. 算不出来就当没这回事（返回空字符串），不能让记账坏了把回话拖下水。
"""

from __future__ import annotations

from .home import home, project

import json
import random
import time
from pathlib import Path

DEFAULT_LEDGER = Path(project("data", "wallet.jsonl"))
DEFAULT_EMOTION = Path(project("data", "mood_report.json"))
USD_TO_CNY = 7.2

SHORT_WINDOW = 2 * 3600  # 最近两小时：这个是「这会儿有多累」的主项
DAY_WINDOW = 24 * 3600

# 情绪记录超过这么久没更新，就当它已经平了（她没再说话，情绪早该散）。
# 直接拿隔夜的脸色算今天的体力，等于给她扣一顶假帽子。
# 12 小时：情绪是「她自己调 serene_event 才更新」，可能半天才动一次，
# 窗口太短等于这条永远不生效；太长又把昨天的脾气算到今天的身上。
MOOD_STALE = 12 * 3600

# 每天随机给的底子/恢复力，围绕 1.0 上下摆这么多（同一天内固定）
DAILY_SPREAD = 0.15

# 权重是拍的（2026-11-20 用真实账本校过）：
# 平时一天 140-270 次调用、两小时 10-20 次。两小时 40 次往上才算「乏得很」，
# 所以两小时的权重定 2.5；一天那条最多补 40，免得「从早聊到晚」这一个人量就顶满。
W_SHORT = 2.5
W_DAY = 0.08
DAY_CAP = 40.0


def _rows(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:  # noqa: BLE001 - 坏行跳过，不因为一行坏了就不算
                    continue
                if isinstance(row, dict):
                    out.append(row)
    except FileNotFoundError:
        return []
    except Exception:  # noqa: BLE001
        return []
    return out


def _wan(tokens: int) -> str:
    """把 token 数写成一眼看得懂的样子：320 万 / 1.2 亿。"""
    try:
        value = int(tokens)
    except Exception:  # noqa: BLE001
        return "?"
    if value >= 100_000_000:
        return f"{value / 100_000_000:.2f} 亿"
    if value >= 10_000:
        return f"{value / 10_000:.0f} 万"
    return str(value)


def _daily(day: str, salt: str) -> float:
    """同一天固定、换一天就变的随机数（1±DAILY_SPREAD）。

    用日期当种子而不是真随机：同一天里查两次结果必须一样，
    否则她会觉得这个「状态」在乱跳，进而不再信它。
    """
    rng = random.Random(f"fish|{day}|{salt}")
    return 1.0 + rng.uniform(-DAILY_SPREAD, DAILY_SPREAD)


def _mood(moment: float, path: Path) -> tuple[float | None, float]:
    """读她自己的那句话：现在心情几成（0-10），折成 0-100。

    为什么不从 serene 的情绪层算：那套情绪只在她说「我有点烦」这类话时、
    由她自己调工具才更新，一天可能一次都不动——拿它算体力等于拿隔夜脸色
    算今天的劲儿。改成她自己报：醒来那会儿顺口说一句，比什么都准。

    返回 (心情 0-100 或 None, 还算不算数 0-1)。旧了就算数越来越少。
    """
    try:
        raw = json.loads(path.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return None, 0.0
    if not isinstance(raw, dict):
        return None, 0.0
    try:
        value = float(raw.get("value"))
    except (TypeError, ValueError):
        return None, 0.0
    mood = max(0.0, min(100.0, value * 10.0))

    try:
        stamp = float(raw.get("at") or 0) / 1000.0
    except (TypeError, ValueError):
        stamp = 0.0
    if not stamp:
        return mood, 0.0
    age = max(0.0, moment - stamp)
    weight = max(0.0, 1.0 - age / MOOD_STALE)
    return mood, weight


def measure(
    path: Path | str | None = None,
    now: float | None = None,
    emotion: Path | str | None = None,
) -> dict:
    """算一次。返回 score / band / 计数 / 一句人话；出错就是空的一句话。"""
    ledger = Path(path) if path else DEFAULT_LEDGER
    emotion_path = Path(emotion) if emotion else DEFAULT_EMOTION
    moment = float(now) if now is not None else time.time()
    if not ledger.exists():
        # 账本不在：不是「一点不累」，是「不知道」。宁可不说，也不给她假事实。
        return {"score": 0, "band": "未知", "runs_short": 0, "runs_day": 0, "cost_day": 0.0, "line": ""}
    rows = _rows(ledger)

    runs_short = 0
    runs_day = 0
    cost_day = 0.0
    for row in rows:
        try:
            at = float(row.get("at") or 0) / 1000.0
        except (TypeError, ValueError):
            continue
        if not at or at > moment:
            continue
        age = moment - at
        if age <= SHORT_WINDOW:
            runs_short += 1
        if age <= DAY_WINDOW:
            runs_day += 1
            try:
                # 2026-11-28：只数 token，不再折算成钱。
                # 按那一行的模型算倍率——换模型之后这个数也跟得上。
                from .quota import Quota

                cost_day += Quota._billable(
                    int(row.get("hit") or 0),
                    int(row.get("miss") or 0),
                    int(row.get("out") or 0),
                    row.get("model"),
                )
            except Exception:  # noqa: BLE001
                pass

    score_raw = W_SHORT * runs_short + min(DAY_CAP, W_DAY * runs_day)

    # 每一天的「底子」和「恢复力」都是随机给的，但同一天里固定——
    # 不然同一天里查两次分数都不一样，她会以为自己在乱抖。
    day = time.strftime("%Y-%m-%d", time.localtime(moment))
    body = _daily(day, "体质")  # 今天更容易累 / 更皮实
    rec_random = _daily(day, "恢复")  # 今天回血快 / 慢

    # 恢复速度还跟情绪绑：心情好回血快，心情沉就慢。
    # 情绪记录太旧（她没在说话，情绪早该平了）就淡化到中性，别拿隔夜的脸色算今天的。
    mood, weight = _mood(moment, emotion_path)
    if mood is None:
        rec_mood = 1.0
    else:
        rec_mood = 1.0 + ((0.75 + mood / 100.0 * 0.5) - 1.0) * weight

    recovery = max(0.5, rec_random * rec_mood)
    score = round(min(100.0, score_raw * body / recovery))
    if score <= 20:
        band = "精神"
    elif score <= 50:
        band = "有点乏"
    elif score <= 75:
        band = "乏"
    else:
        band = "乏得很"

    tokens = int(cost_day)
    head = f"最近两小时说了 {runs_short} 轮，今天 {runs_day} 轮，用了 {_wan(tokens)} token"
    # 2026-12-06 主人定：只报当前状态，不写「能不能主动说话」之类的引导语。
    # 以前每种状态后面都挂着「乏不耽误我回话」「真想歇就把间隔拉长」——
    # 那是在替她拿主意，读起来还像在暗示「你现在不该开口」。
    if band == "精神":
        line = f"（状态：{head}。还精神。）"
    elif band == "有点乏":
        line = f"（状态：{head}。有点乏。）"
    elif band == "乏":
        line = f"（状态：{head}。乏了。）"
    else:
        line = f"（状态：{head}。乏得很。）"
    return {
        "score": score,
        "band": band,
        "runs_short": runs_short,
        "runs_day": runs_day,
        "tokens_day": tokens,
        "body": round(body, 3),
        "recovery": round(recovery, 3),
        "mood": None if mood is None else round(mood, 1),
        "mood_weight": round(weight, 2),
        "line": line,
    }


def line(
    path: Path | str | None = None,
    now: float | None = None,
    emotion: Path | str | None = None,
) -> str:
    """只要那一句话。算不出来就是空字符串（调用方当没这回事）。"""
    try:
        return str(measure(path=path, now=now, emotion=emotion).get("line") or "")
    except Exception:  # noqa: BLE001
        return ""


def main() -> int:
    got = measure()
    print(f"乏度 {got['score']}/100（{got['band']}）")
    print(
        f"今天的底子 {got['body']}｜恢复 {got['recovery']}"
        f"｜心情 {got['mood']}（算数程度 {got['mood_weight']}）"
    )
    print(got["line"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())