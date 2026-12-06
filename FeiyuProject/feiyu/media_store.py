"""图片存档：收到的图不再三天就没了，按月归档、带一条索引，能翻能发。

和 media/inbound 的区别：
    inbound  微信发来的原图，桥接每小时扫，超过 3 天就删（怕撑盘）
    saved    她自己/主人要留的，**永不自动删**，按 年-月 分目录，索引一行一条

索引里只记路径和元信息，不存图片内容；查的时候按关键词扫索引。
所有路径都限制在 media 根下面，越界（`..`、绝对路径、别的盘）一律拒绝。
"""

from __future__ import annotations

from .home import home, project

import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

MEDIA_ROOT = Path(project("media"))
INDEX_NAME = "index.jsonl"
STICKER_DIR = "stickers"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}


def _root(root: str | Path | None = None) -> Path:
    return Path(root) if root else MEDIA_ROOT


def _index_path(root: Path) -> Path:
    return root / "saved" / INDEX_NAME


def md5_of(path: str | Path) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(262144), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relative(relative: str, root: str | Path | None = None) -> str | None:
    """相对路径 → 规整过的相对路径；越界或不是文件就 None。"""
    base = os.path.realpath(_root(root))
    try:
        target = os.path.realpath(os.path.join(base, str(relative or "").strip()))
    except Exception:
        return None
    if target == base or not os.path.isfile(target):
        return None
    try:
        if os.path.commonpath([base, target]) != base:
            return None
    except ValueError:
        return None
    return os.path.relpath(target, base).replace("\\", "/")


def read_index(root: str | Path | None = None) -> list[dict[str, Any]]:
    path = _index_path(_root(root))
    if not path.is_file():
        return []
    items: list[dict[str, Any]] = []
    try:
        for line in path.read_text("utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    return items


def save_image(
    source: str | Path,
    *,
    chat_id: str = "",
    sender: str = "",
    note: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    """把一张图存进 saved/。同一张图（内容一样）只存一份。

    返回 {ok, path（相对 media 的路径）, abs, duplicated, error}
    """
    base = _root(root)
    src = Path(source)
    if not src.is_file():
        return {"ok": False, "error": f"没有这个文件：{source}"}
    if src.suffix.lower() not in IMAGE_EXTS:
        return {"ok": False, "error": f"不是能存的图片格式：{src.suffix}"}

    try:
        digest = md5_of(src)
    except OSError as exc:
        return {"ok": False, "error": f"读不了这张图：{exc}"}

    for item in read_index(base):
        if item.get("md5") == digest:
            return {
                "ok": True,
                "path": item.get("path", ""),
                "abs": str(base / str(item.get("path", ""))),
                "duplicated": True,
            }

    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    month = time.strftime("%Y-%m")
    folder = base / "saved" / month
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{time.strftime('%Y%m%d-%H%M%S')}-{(chat_id or 'x')[-8:]}-{digest[:8]}{src.suffix.lower()}"
    target = folder / name
    try:
        shutil.copy2(src, target)
    except OSError as exc:
        return {"ok": False, "error": f"存不进去：{exc}"}
    if not target.is_file():
        return {"ok": False, "error": "复制返回了，但文件不在"}

    relative = f"saved/{month}/{name}"
    row = {
        "at": stamp,
        "path": relative,
        "md5": digest,
        "bytes": target.stat().st_size,
        "chat_id": chat_id,
        "sender": sender,
        "note": (note or "").strip(),
        "source": str(src),
    }
    index = _index_path(base)
    index.parent.mkdir(parents=True, exist_ok=True)
    try:
        with index.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass  # 索引写不进去也算存住了，图还在
    return {"ok": True, "path": relative, "abs": str(target), "duplicated": False}


def find_images(
    keyword: str = "", *, limit: int = 10, root: str | Path | None = None
) -> list[dict[str, Any]]:
    """按关键词翻归档：查备注、聊天、路径、日期。空关键词=最近几张。"""
    base = _root(root)
    items = read_index(base)
    needle = (keyword or "").strip().lower()
    picked: list[dict[str, Any]] = []
    for item in reversed(items):
        blob = " ".join(
            str(item.get(key, "")) for key in ("note", "chat_id", "sender", "path", "at")
        ).lower()
        if needle and needle not in blob:
            continue
        path = base / str(item.get("path", ""))
        if not path.is_file():
            continue  # 索引里有、文件没了：不返回假路径
        picked.append(dict(item, abs=str(path)))
        if len(picked) >= max(1, int(limit)):
            break
    return picked


def sticker_dir(root: str | Path | None = None) -> Path:
    return _root(root) / STICKER_DIR


def find_sticker(name: str, *, root: str | Path | None = None) -> dict[str, Any]:
    """找一张收藏的表情包图片。名字不带扩展名也行，大小写不敏感。"""
    folder = sticker_dir(root)
    wanted = (name or "").strip()
    if not wanted or not folder.is_dir():
        return {"ok": False, "error": "没给名字，或者还没有表情包目录"}
    bare = Path(wanted).stem.lower()
    for item in sorted(folder.iterdir()):
        if not item.is_file() or item.suffix.lower() not in IMAGE_EXTS:
            continue
        if item.stem.lower() == bare:
            return {"ok": True, "path": f"{STICKER_DIR}/{item.name}", "abs": str(item)}
    names = [p.stem for p in sorted(folder.iterdir()) if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
    hint = "、".join(names[:12]) if names else "（目录是空的，把 gif/png 丢进 media/stickers 就有）"
    return {"ok": False, "error": f"没有叫「{wanted}」的表情包。现有：{hint}"}