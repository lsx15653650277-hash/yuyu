"""日记本：看她哪一天还没写，适时说一句。

规矩（主人定的）：
    - 每天晚上 11 点写；写不了就第二天有空补
    - 提一句就够，别催成闹钟
    - 提不提都属于她，所以这行只报事实，不说「你必须写」

落地：
    日记本在 serene/state/diary/YYYY-MM-DD.md（一天一个，插件那边写的）。
    这里只读不写，唯一的写是自己那句「什么时候提醒过」的记账文件，
    免得同一件事一小时里说三遍。
"""

from __future__ import annotations

from .home import home, project

import json
import time
from datetime import date, datetime, timedelta
from pathlib import Path

DEFAULT_DIARY = Path(home("serene", "state", "diary"))
DEFAULT_STATE = Path(project("data", "diary_nudge.json"))

# 晚上几点之后算「今天该写了」
WRITE_HOUR = 23
# 往前看几天：太久的就不提了，翻旧账没意义
LOOKBACK_DAYS = 3
# 同一套提醒，间隔多久才再说一次
MIN_GAP = 6 * 3600


def _day_file(diary_dir: Path, day: date) -> Path:
    return diary_dir / f"{day.isoformat()}.md"


def _written(diary_dir: Path, day: date) -> bool:
    try:
        path = _day_file(diary_dir, day)
        return path.is_file() and path.stat().st_size > 0
    except Exception:  # noqa: BLE001
        return False


def missing(diary_dir: Path | str | None = None, now: datetime | None = None) -> list[str]:
    """哪几天该写没写，新的在后。今天的只在 23 点以后才算。"""
    moment = now or datetime.now()
    root = Path(diary_dir) if diary_dir else DEFAULT_DIARY
    today = moment.date()

    gaps: list[str] = []
    for offset in range(LOOKBACK_DAYS, -1, -1):
        day = today - timedelta(days=offset)
        if day == today and moment.hour < WRITE_HOUR:
            continue
        if not _written(root, day):
            gaps.append(day.isoformat())
    return gaps


def _state(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text("utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_state(path: Path, gaps: list[str], moment: float) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"shown_at": moment, "gaps": gaps}, ensure_ascii=False),
            "utf-8",
        )
    except Exception:  # noqa: BLE001
        pass


def _describe(gaps: list[str], today: date) -> str:
    """把缺的日子说成人话：今天、昨天、还是几号。"""
    parts: list[str] = []
    for item in gaps:
        try:
            day = date.fromisoformat(item)
        except ValueError:
            continue
        gap_days = (today - day).days
        if gap_days == 0:
            parts.append("今天还没写")
        elif gap_days == 1:
            parts.append("昨天空着")
        else:
            parts.append(f"{gap_days} 天前那次也空着")
    return "，".join(parts)


def hint(
    diary_dir: Path | str | None = None,
    now: datetime | None = None,
    state_path: Path | str | None = None,
    gap_seconds: int = MIN_GAP,
) -> str:
    """要不要提一句。不说话时返回空字符串。"""
    moment = now or datetime.now()
    stamp = moment.timestamp()
    gaps = missing(diary_dir, moment)
    if not gaps:
        return ""
    where = Path(state_path) if state_path else DEFAULT_STATE
    state = _state(where)
    try:
        shown_at = float(state.get("shown_at") or 0)
    except (TypeError, ValueError):
        shown_at = 0.0
    if state.get("gaps") == gaps and stamp - shown_at < gap_seconds:
        return ""
    text = _describe(gaps, moment.date())
    if not text:
        return ""
    _save_state(where, gaps, stamp)
    return f"（日记：{text}。想写就 diary_write，不想写就算了，这是我自己的本子。）"


def main() -> int:
    print(hint() or "（没什么要提的）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())