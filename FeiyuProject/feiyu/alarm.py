"""她的 24 小时闹钟本：可以定好几个，重复的合并，错过了如实告诉她。

awake.json 结构（跟以前兼容）：
    {
      "alarms": [{"id": "a1", "at": 1795910400, "note": "喊沥青起床上课",
                  "set_at": 1795900000, "fired": false}],
      "alarm": {...}          # 老的单个闹钟，读到就并进 alarms
    }

规矩（主人 2026-11-28 定的）：
    - 她想几点醒、醒来干什么，都写在这里
    - 到点系统把她叫起来，把她自己写的提示原样还给她
    - 同一时刻（前后 10 分钟）定两回，合并成一条，别响两次
    - 关机错过的，开机时如实告诉她：房子没开电、原话是什么、现在几点
"""

from __future__ import annotations

import json
import time
from pathlib import Path

#: 同一时刻的定义：两个闹钟差不到这么多秒就算「同一个」，合并
MERGE_WINDOW = 600
#: 过了这么久还没响，就算「错过」
MISSED_GRACE = 90


def load(path: Path) -> list[dict]:
    """读出所有还没响的闹钟（含老格式）。"""
    try:
        raw = json.loads(Path(path).read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(raw, dict):
        return []

    alarms: list[dict] = []
    for item in raw.get("alarms") or []:
        if not isinstance(item, dict):
            continue
        try:
            at = float(item.get("at") or 0)
        except (TypeError, ValueError):
            continue
        if at <= 0 or item.get("fired"):
            continue
        alarms.append(
            {
                "id": str(item.get("id") or f"a{int(at)}"),
                "at": at,
                "note": str(item.get("note") or ""),
                "set_at": float(item.get("set_at") or 0),
            }
        )

    legacy = raw.get("alarm")
    if isinstance(legacy, dict):
        try:
            at = float(legacy.get("at") or 0)
        except (TypeError, ValueError):
            at = 0
        if at > 0:
            alarms.append(
                {
                    "id": f"legacy{int(at)}",
                    "at": at,
                    "note": str(legacy.get("note") or ""),
                    "set_at": 0,
                }
            )

    alarms.sort(key=lambda item: item["at"])
    return alarms


def _merge_notes(old: str, new: str) -> str:
    old = (old or "").strip()
    new = (new or "").strip()
    if not old:
        return new
    if not new or new in old:
        return old
    return f"{old}；{new}"


def add(path: Path, at: float, note: str = "", now: float | None = None) -> dict:
    """加一个闹钟；同一时刻的合并成一条。"""
    path = Path(path)
    now = time.time() if now is None else now
    try:
        raw = json.loads(path.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        raw = {}
    if not isinstance(raw, dict):
        raw = {}

    alarms = [
        item
        for item in (raw.get("alarms") or [])
        if isinstance(item, dict) and not item.get("fired")
    ]

    for item in alarms:
        try:
            diff = abs(float(item.get("at") or 0) - at)
        except (TypeError, ValueError):
            continue
        if diff <= MERGE_WINDOW:
            item["note"] = _merge_notes(str(item.get("note") or ""), note)
            item["at"] = min(float(item.get("at") or at), at)
            raw["alarms"] = alarms
            raw.pop("alarm", None)
            _save(path, raw)
            return {"merged": True, "at": item["at"], "note": item["note"], "count": len(alarms)}

    alarms.append({"id": f"a{int(at)}", "at": at, "note": note, "set_at": now})
    alarms.sort(key=lambda item: float(item.get("at") or 0))
    raw["alarms"] = alarms
    raw.pop("alarm", None)
    _save(path, raw)
    return {"merged": False, "at": at, "note": note, "count": len(alarms)}


def due(path: Path, now: float) -> dict | None:
    """最早那个已经到点的。"""
    for item in load(path):
        if item["at"] <= now:
            return item
    return None


def next_at(path: Path) -> float | None:
    alarms = load(path)
    return alarms[0]["at"] if alarms else None


def remove(path: Path, alarm_id: str) -> None:
    path = Path(path)
    try:
        raw = json.loads(path.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return
    if not isinstance(raw, dict):
        return
    kept = [
        item
        for item in (raw.get("alarms") or [])
        if isinstance(item, dict) and str(item.get("id") or "") != str(alarm_id)
    ]
    raw["alarms"] = kept
    legacy = raw.get("alarm")
    if isinstance(legacy, dict) and f"legacy{int(float(legacy.get('at') or 0))}" == str(alarm_id):
        raw.pop("alarm", None)
    _save(path, raw)


def missed(path: Path, now: float) -> list[dict]:
    """已经过了、但肯定不是「刚过」的——说明这段时间系统没开。"""
    return [item for item in load(path) if item["at"] < now - MISSED_GRACE]


def _save(path: Path, raw: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(path)
