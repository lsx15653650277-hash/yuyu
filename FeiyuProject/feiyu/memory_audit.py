r"""记忆体检：她现在的记忆是怎么被「清理」的，清对了没有。

这里说的清理有两条路，别混：

    1. 整理对话（tidy）——她提申请（理由 + 留什么 + 一段第一人称摘要），
       桥接看到就落，不再问主人。留痕：data/tidy/requests、snapshots、tidy-log.jsonl。

    2. 长期记忆的遗忘（forgetting）——不是定时删，是「多久没被想起」。
       按 ACT-R 激活值算，三级（详细）→ 二级（摘要）→ 一级（标题）→ 墓碑，
       每一级要连续 7 / 14 / 90 天判定为「想不起来」才降。被换掉的内容当场消失。

本脚本只读：不降级、不删、不写库。它回答三个问题：
    - 库里现在什么状况（几条、几级、几条是墓碑）
    - 这一轮谁会被降级、谁快撑不住了（planned，不动手）
    - 整理那边有没有卡住的申请、当前摘要是什么时候的、有没有快照能回滚

用法：
    python -m feiyu.memory_audit
    python -m feiyu.memory_audit --json
"""

from __future__ import annotations

from .home import home, project

import json
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import forgetting

DEFAULT_MEMORY = Path(project("data", "memory"))
DEFAULT_TIDY = Path(project("data", "tidy"))

LEVEL_NAMES = {3: "详细", 2: "摘要", 1: "标题", 0: "墓碑"}

# 只读查询：字段和 memory_view.read_rows() 保持同一套，别一边查得到、一边查不到。
# 2026-12-06 修：体检不再走 MemoryService（第二个可写 store），直接 mode=ro。
_SELECT = """
    SELECT thought_id, essence, content, metadata_json, valid_until,
           created_at, updated_at, last_accessed_at
    FROM thought
    ORDER BY created_at, thought_id
"""


@dataclass
class _AuditRow:
    """forgetting.plan() 只需要这几个字段，别为了体检再开一个 MemoryService。"""

    memory_id: str
    text: str
    level: int = 3
    importance: float = 0.5
    valid_until: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    last_accessed_at: str | None = None
    metadata: dict = field(default_factory=dict)


class _RowSource:
    """plan() 只认 .all()，这里给个只读壳。"""

    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self, **_kwargs) -> list:
        return self._rows


def _read_rows(memory_dir: Path) -> list[_AuditRow]:
    """用 mode=ro 读活库。库不在就报错，绝不新建。"""
    path = memory_dir / "feiyu.db"
    if not path.is_file():
        raise FileNotFoundError(f"找不到记忆库 {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    try:
        conn.row_factory = sqlite3.Row
        records = conn.execute(_SELECT).fetchall()
    finally:
        conn.close()

    rows: list[_AuditRow] = []
    for record in records:
        try:
            meta = json.loads(record["metadata_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        try:
            importance = float(meta.get("importance", 0.5))
        except (TypeError, ValueError):
            importance = 0.5
        try:
            level = int(meta.get("level", 3))
        except (TypeError, ValueError):
            level = 3  # 与 memory_view 一致：老记录没有 level 就是最详细那一级
        rows.append(
            _AuditRow(
                memory_id=str(record["thought_id"]),
                text=str(record["content"] or record["essence"] or ""),
                level=level,
                importance=importance,
                valid_until=record["valid_until"],
                created_at=record["created_at"],
                updated_at=record["updated_at"],
                last_accessed_at=record["last_accessed_at"],
                metadata=meta,
            )
        )
    return rows


def _read_json(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text("utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _tidy_state(tidy_dir: Path) -> dict:
    requests = []
    req_dir = tidy_dir / "requests"
    if req_dir.is_dir():
        for item in sorted(req_dir.glob("*.json")):
            body = _read_json(item)
            requests.append(
                {
                    "id": item.stem,
                    "at": body.get("at") or "",
                    "reason": (body.get("reason") or "")[:60],
                    "bytes": item.stat().st_size,
                }
            )
    current = _read_json(tidy_dir / "current.json")
    snapshots = sorted((tidy_dir / "snapshots").glob("*.json")) if (tidy_dir / "snapshots").is_dir() else []
    context = _read_json(tidy_dir / "context.json")
    log_tail: list[str] = []
    log = tidy_dir.parent / "tidy-log.jsonl"
    if log.is_file():
        try:
            lines = log.read_text("utf-8").strip().splitlines()[-5:]
            log_tail = [line[:110] for line in lines]
        except Exception:  # noqa: BLE001
            log_tail = []
    return {
        "pending": requests,
        "current_at": current.get("at") or current.get("updated_at") or "",
        "current_chars": len(str(current.get("summary") or current.get("text") or "")),
        "snapshots": len(snapshots),
        "newest_snapshot": snapshots[-1].name if snapshots else "",
        "context_pct": context.get("pct"),
        "context_at": context.get("at"),
        "log_tail": log_tail,
    }


def collect(
    memory_dir: Path | str | None = None,
    tidy_dir: Path | str | None = None,
    now_ms: float | None = None,
    rows: list | None = None,
) -> dict:
    """把现状读出来。只读，不改任何东西。

    2026-12-06 修：不再 open_service()。那会在活库上开第二个可写 Engrava
    store（migrate=True、ensure_schema、还改进程级 TMP/TEMP），Engrava 自己
    注明第二个 store 不在锁保护内，会撞 database is locked，也会让她的
    wal_checkpoint 返回 busy。这里只走 sqlite3 的 mode=ro；memory_view 已经
    用只读连接读好了行，直接传 rows 进来，连第二次连接都省。
    """
    where = Path(memory_dir) if memory_dir else DEFAULT_MEMORY
    tidy = Path(tidy_dir) if tidy_dir else DEFAULT_TIDY
    moment = now_ms if now_ms is not None else time.time() * 1000.0

    if rows is None:
        rows = _read_rows(where)
    else:
        rows = list(rows)
    alive = [
        row for row in rows
        if not row.valid_until and not (row.metadata or {}).get("buried")
    ]
    every = rows
    plans = forgetting.plan(_RowSource(rows), now_ms=moment)

    levels: dict[str, int] = {}
    for memory in every:
        name = LEVEL_NAMES.get(int(memory.level if memory.level is not None else 3), "?")
        levels[name] = levels.get(name, 0) + 1

    demote = [row for row in plans if row["would"]]
    near = sorted(
        [row for row in plans if 0 < row["streak"] < row["need"]],
        key=lambda r: (r["streak"] / max(1, r["need"])),
        reverse=True,
    )[:5]
    coldest = sorted(plans, key=lambda r: r["score"])[:5]

    return {
        "memory_dir": str(where),
        "total_alive": len(alive),
        "total_all": len(every),
        "by_level": levels,
        "planned": len(plans),
        "demote_now": demote,
        "near_demote": near,
        "coldest": coldest,
        "threshold": forgetting.THRESHOLD,
        "margin": forgetting.MARGIN,
        "streaks": dict(forgetting.DEMOTE_STREAKS),
        "tidy": _tidy_state(tidy),
    }


def render(report: dict) -> str:
    lines: list[str] = []
    levels = "、".join(f"{name} {count} 条" for name, count in sorted(report["by_level"].items()))
    lines.append(f"记忆库：活着 {report['total_alive']} 条（含墓碑共 {report['total_all']} 条）｜{levels}")
    lines.append(
        f"遗忘曲线：阈值 {report['threshold']}，滞后 {report['margin']}；"
        f"降级要连续 {report['streaks'].get(3)}/{report['streaks'].get(2)}/{report['streaks'].get(1)} 次"
        f"（详细/摘要/标题）"
    )

    if report["demote_now"]:
        lines.append(f"\n这一轮会被降级：{len(report['demote_now'])} 条")
        for row in report["demote_now"]:
            lines.append(f"  · [{LEVEL_NAMES.get(row['level'], '?')}] {row['preview']}（活跃 {row['score']}）")
    else:
        lines.append("\n这一轮没有谁会被降级。")

    if report["near_demote"]:
        lines.append("\n快到线了（还差几次判定）：")
        for row in report["near_demote"]:
            lines.append(f"  · {row['streak']}/{row['need']} 次  {row['preview']}")

    tidy = report["tidy"]
    lines.append("\n整理（对话摘要）：")
    lines.append(f"  · 已提交待执行的申请：{len(tidy['pending'])} 条")
    for item in tidy["pending"][:3]:
        lines.append(f"      {item['id']}  {item['reason']}")
    if tidy["current_at"]:
        lines.append(f"  · 当前摘要：{tidy['current_chars']} 字（{tidy['current_at']}）")
    else:
        lines.append("  · 当前摘要：还没有（她从没整理过）")
    lines.append(f"  · 能回滚的快照：{tidy['snapshots']} 份" + (f"，最新 {tidy['newest_snapshot']}" if tidy["newest_snapshot"] else ""))
    if tidy["context_pct"] is not None:
        lines.append(f"  · 上下文占用：{tidy['context_pct']}%")
    for line in tidy["log_tail"]:
        lines.append(f"      {line}")

    lines.append("\n判据：")
    lines.append("  · 「该记住的还在」→ 用 serene_recall 查那件事，查得到就算在")
    lines.append("  · 「该忘的忘了」→ 上面 demote_now 里有没有你不想它降的；有就用 pin 钉住")
    lines.append("  · 「整理有没有乱来」→ 看 pending 有没有你没批准的、current 摘要是不是她的口吻")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    as_json = "--json" in argv
    try:
        report = collect()
    except Exception as exc:  # noqa: BLE001 - 只读体检读不到库就报一句，不建新库
        print(f"读不到记忆库：{exc}")
        return 1
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))