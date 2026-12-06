"""收拾日志：长大了就归档，别让它一口气涨到几百兆。

现在的规矩：
    - 单个日志超过 2 MB → 挪进 logs/archive/，起个带时间戳的名字，原文件留空的
    - 同一个日志最多留 5 份归档，多的按时间删掉最旧的
    - 归档超过 30 天的一律删

为什么按大小而不是按天：她有时候一晚上什么也不说（日志几百字节），
有时候连着发消息、搬运工还慢（一天几兆）。按天切会切出一堆空文件，
按大小切才正好卡住「别爆炸」这条要求。
"""

from __future__ import annotations

from .home import home, project

import time
from pathlib import Path

DEFAULT_LOGS = Path(project("logs"))
ARCHIVE_NAME = "archive"
MAX_BYTES = 2 * 1024 * 1024
KEEP_PER_LOG = 5
ARCHIVE_DAYS = 30


def _stamp(moment: float | None = None) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(moment or time.time()))


def tidy(
    logs_dir: Path | str | None = None,
    max_bytes: int = MAX_BYTES,
    keep: int = KEEP_PER_LOG,
    days: int = ARCHIVE_DAYS,
    now: float | None = None,
) -> dict:
    """该归档的归档、该删的删。返回发生了什么的计数。"""
    root = Path(logs_dir) if logs_dir else DEFAULT_LOGS
    archive = root / ARCHIVE_NAME
    result = {"rotated": 0, "purged": 0, "bytes_freed": 0, "skipped": 0}
    moment = now or time.time()

    if not root.is_dir():
        return result

    for path in sorted(root.glob("*.log")):
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size <= max_bytes:
            result["skipped"] += 1
            continue
        try:
            archive.mkdir(parents=True, exist_ok=True)
            target = archive / f"{path.stem}.{_stamp(moment)}.log"
            path.replace(target)
            path.write_text("", "utf-8")
            result["rotated"] += 1
            result["bytes_freed"] += size
        except OSError:
            continue

    if archive.is_dir():
        # 每个日志最多留 keep 份
        groups: dict[str, list[Path]] = {}
        for item in archive.glob("*.log"):
            key = item.name.split(".")[0]
            groups.setdefault(key, []).append(item)
        for items in groups.values():
            items.sort(key=lambda p: p.name)
            for stale in items[:-keep] if len(items) > keep else []:
                try:
                    result["bytes_freed"] += stale.stat().st_size
                    stale.unlink()
                    result["purged"] += 1
                except OSError:
                    continue

        # 太老的归档全删
        cutoff = moment - days * 86400
        for item in archive.glob("*.log"):
            try:
                if item.stat().st_mtime < cutoff:
                    result["bytes_freed"] += item.stat().st_size
                    item.unlink()
                    result["purged"] += 1
            except OSError:
                continue

    return result


def summary(result: dict) -> str:
    if not any(result.get(key) for key in ("rotated", "purged")):
        return ""
    freed = result.get("bytes_freed", 0) / 1024 / 1024
    return f"归档 {result['rotated']} 个、清掉 {result['purged']} 个，腾出 {freed:.1f} MB"


def main() -> int:
    result = tidy()
    print(summary(result) or "日志都还小，不用动")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())