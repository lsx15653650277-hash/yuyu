"""记忆向量：谁变了就重算谁的，没变的用存的。

47 条记忆每条编码要 20 毫秒左右——每轮把全部重算一遍就把对话拖死了。
所以按「文本指纹」缓存：指纹没变就不动，变了才编码，结果落在
`data/memory/vectors.json`。一轮对话里只剩「编码查询词」这一件事，
大约 20~40 毫秒。
"""

from __future__ import annotations

from .home import home, project

import hashlib
import json
import threading
from pathlib import Path
from typing import Any, Iterable

DEFAULT_PATH = Path(project("data", "memory", "vectors.json"))
_lock = threading.Lock()


def _fingerprint(text: str) -> str:
    return hashlib.md5(str(text or "").encode("utf-8")).hexdigest()[:16]


def _load(path: Path) -> dict[str, dict]:
    try:
        data = json.loads(path.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save(path: Path, data: dict[str, dict]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
        temporary.replace(path)
    except Exception:  # noqa: BLE001
        pass


def ensure(memories: Iterable[Any], path: Path | str = DEFAULT_PATH) -> dict[str, list[float]]:
    """保证每条记忆都有向量，返回 {记忆 id: 向量}。"""
    from . import semantic

    if not semantic.available():
        return {}
    path = Path(path)
    with _lock:
        stored = _load(path)
        wanted: dict[str, str] = {}
        texts: dict[str, str] = {}
        for memory in memories:
            memory_id = str(getattr(memory, "memory_id", "") or "")
            text = str(getattr(memory, "text", "") or "")
            if not memory_id or not text:
                continue
            fingerprint = _fingerprint(text)
            wanted[memory_id] = fingerprint
            texts[memory_id] = text

        missing = [
            memory_id
            for memory_id, fingerprint in wanted.items()
            if (stored.get(memory_id) or {}).get("fp") != fingerprint
        ]
        alive = set(wanted)
        stored = {key: value for key, value in stored.items() if key in alive}
        if missing:
            vectors = semantic.encode([texts[memory_id] for memory_id in missing])
            if vectors:
                for memory_id, vector in zip(missing, vectors):
                    stored[memory_id] = {"fp": wanted[memory_id], "vec": vector}
                _save(path, stored)

        # 2026-12-06 修：编码失败时 vectors 为空，stored 里留下的还是删改前的
        # 旧向量。只查 key in alive 会把它当成本轮的向量发出去；必须再核指纹，
        # 指纹对不上就说明这条没编码成功，宁可不给向量（召回退回字面匹配）。
        # alive 过滤移到编码分支外，否则 encode 失败时旧 id 也清不掉。
        return {
            key: value["vec"]
            for key, value in stored.items()
            if isinstance(value.get("vec"), list) and value.get("fp") == wanted[key]
        }
