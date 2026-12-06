"""表情库：别人发的表情包按 md5 给一个固定 id，认一次、记一句，以后只报 id。

三条规矩（都是主人定的）：
    1. **看不看由她自己定**。收到表情只报 id，一个字节都不下载；
       她想认识这张，就 sticker_show（这一步要等下载，慢一点），看完写一句意思。
    2. **看过的别浪费**。看完用 sticker_note 把意思写进这条记录，以后同一个 id 再来，
       提示里直接带这句话，不再看图、不再下载。
    3. **发不发看有没有原图**。没原图就只能认、不能发；想留着以后发，就 sticker_save 收藏一次。
       收藏是她的决定，不是系统替她做。

一次性认错怎么办：note 可以改，每次改都进 note_history，旧的说法留档，不会悄悄被覆盖。

目录（都在 media/stickers/ 下）：
    <id>.<ext>      原图（只有收藏过/看过才有）
    catalog.jsonl   一行一个，字段见 _blank_record()
"""

from __future__ import annotations

from .home import home, project

import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any

MEDIA_ROOT = Path(project("media"))
STICKER_DIR = "stickers"
CATALOG_NAME = "catalog.jsonl"
TEMP_DIR = ".tmp"       # 只是看一眼用的临时图，过一会儿就删
TEMP_TTL = 3600       # 临时图最多留 1 小时
IMAGE_EXTS = {".gif", ".png", ".jpg", ".jpeg", ".webp"}
_EXT_BY_MAGIC = [
    (b"GIF8", ".gif"),
    (b"\x89PNG", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"RIFF", ".webp"),
]


def _root(root: str | Path | None = None) -> Path:
    return Path(root) if root else MEDIA_ROOT


def catalog_path(root: str | Path | None = None) -> Path:
    return _root(root) / STICKER_DIR / CATALOG_NAME


def short_id(md5: str) -> str:
    return str(md5 or "").strip().lower()[:8]


def sniff_ext(data: bytes) -> str:
    for magic, ext in _EXT_BY_MAGIC:
        if data.startswith(magic):
            return ext
    return ""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _blank_record(md5: str, chat_id: str = "", sender: str = "") -> dict[str, Any]:
    return {
        "id": short_id(md5),
        "md5": md5,
        "file": "",          # 有原图才有值：stickers/<id>.<ext>
        "url": "",           # 最后一次见到的 cdnurl（可能过期，收藏时试一次）
        "note": "",          # 她写的一句话：这张表情是什么意思
        "note_at": "",
        "note_history": [],  # 改过的都留档：认错了能改，旧说法不会悄悄没了
        "tags": [],
        "first_seen": _now(),
        "last_seen": "",
        "saved_at": "",      # 收藏（下载原图）的时间
        "looked_at": "",     # 她第一次看这张图的时间
        "from_chat": chat_id,
        "from_sender": sender,
        "times": 0,
        "alive": True,
    }


def read_catalog(root: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """id → 记录。坏行跳过，一条坏了不能让整库读不出来。"""
    path = catalog_path(root)
    rows: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return rows
    try:
        for line in path.read_text("utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = str(row.get("id") or "")
            if key:
                rows[key] = {**_blank_record(str(row.get("md5") or "")), **row}
    except OSError:
        return rows
    return rows


def _write_catalog(rows: dict[str, dict[str, Any]], root: str | Path | None = None) -> None:
    """整份重写：表情库不大（几百条），重写比原地改安全，不会写坏半行。"""
    path = catalog_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows.values()), "utf-8"
    )
    os.replace(tmp, path)


def existing_file(sticker_id: str, root: str | Path | None = None) -> Path | None:
    folder = _root(root) / STICKER_DIR
    if not folder.is_dir():
        return None
    for item in folder.iterdir():
        if item.is_file() and item.suffix.lower() in IMAGE_EXTS and item.stem.lower() == sticker_id.lower():
            return item
    return None


def download(url: str, timeout: float = 20.0) -> tuple[bytes, str]:
    """把表情原图拉下来，返回（字节, 错误）。失败返回（b"", 原因）。"""
    target = str(url or "").strip()
    if not target:
        return b"", "没有下载地址"
    try:
        request = urllib.request.Request(target, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(4 * 1024 * 1024)
    except Exception as exc:  # noqa: BLE001
        return b"", f"{type(exc).__name__}: {exc}"
    if not data:
        return b"", "下载回来是空的"
    if not sniff_ext(data):
        return b"", "下回来的不是图片"
    return data, ""


def ensure(
    md5: str,
    *,
    url: str = "",
    chat_id: str = "",
    sender: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    """登记一个表情（**不下载**）。同 md5 再来只更新次数和最后一次的地址。

    返回 {ok, id, known, has_file, note, error}
    """
    md5 = str(md5 or "").strip().lower()
    if len(md5) < 8:
        return {"ok": False, "error": f"不像 md5：{md5!r}"}
    sticker_id = short_id(md5)
    rows = read_catalog(root)
    row = rows.get(sticker_id)
    if row is None:
        row = _blank_record(md5, chat_id, sender)
    row["times"] = int(row.get("times") or 0) + 1
    row["last_seen"] = _now()
    if url:
        row["url"] = url
    if chat_id and not row.get("from_chat"):
        row["from_chat"] = chat_id
    if sender and not row.get("from_sender"):
        row["from_sender"] = sender
    rows[sticker_id] = row
    try:
        _write_catalog(rows, root)
        error = ""
    except OSError as exc:
        error = f"目录写不进去：{exc}"
    found = existing_file(sticker_id, root)
    return {
        "ok": True,
        "id": sticker_id,
        "known": bool(row.get("note")),
        "has_file": bool(found),
        "note": row.get("note") or "",
        "error": error,
    }


def temp_dir(root: str | Path | None = None) -> Path:
    return _root(root) / STICKER_DIR / TEMP_DIR


def cleanup_temp(root: str | Path | None = None, ttl: int = TEMP_TTL) -> int:
    """删掉放太久的临时图。看一眼用的东西不该在硬盘上过夜。"""
    folder = temp_dir(root)
    if not folder.is_dir():
        return 0
    cutoff = time.time() - max(60, int(ttl))
    removed = 0
    for item in folder.iterdir():
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def temp_file(sticker_id: str, root: str | Path | None = None) -> Path | None:
    folder = temp_dir(root)
    if not folder.is_dir():
        return None
    for item in folder.iterdir():
        if item.is_file() and item.suffix.lower() in IMAGE_EXTS and item.stem.lower() == sticker_id.lower():
            return item
    return None


def fetch(sticker_id: str, *, root: str | Path | None = None, temp: bool = False) -> dict[str, Any]:
    """把这张表情的原图下下来。

    temp=False（收藏）：下到 media/stickers/<id>，留着以后发；
    temp=True（只看一眼）：下到 media/stickers/.tmp/，看完全靠过期清理，不占库。
    库里有图时直接返回，不重复下载。

    返回 {ok, id, path, abs, already, error}
    """
    key = str(sticker_id or "").strip().lower()
    if len(key) >= 8 and key[:8] in read_catalog(root):
        key = key[:8]
    rows = read_catalog(root)
    row = rows.get(key)
    if row is None:
        return {"ok": False, "error": f"没有 id={sticker_id} 这个表情（它还没出现过？）"}
    found = existing_file(key, root)
    if found:
        return {"ok": True, "id": key, "path": f"{STICKER_DIR}/{found.name}", "abs": str(found),
                "already": True, "temp": False, "error": ""}

    # 收藏时：临时目录里刚看过的那张直接搬进库，不用再下一次
    if not temp:
        pending = temp_file(key, root)
        if pending is not None:
            folder = _root(root) / STICKER_DIR
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / pending.name
            os.replace(pending, target)
            row["file"] = f"{STICKER_DIR}/{target.name}"
            row["saved_at"] = _now()
            rows[key] = row
            _write_catalog(rows, root)
            return {"ok": True, "id": key, "path": row["file"], "abs": str(target),
                    "already": False, "temp": False, "moved": True, "error": ""}

    data, error = download(str(row.get("url") or ""))
    if not data:
        return {"ok": False, "id": key, "error": error or "下载失败"}
    ext = sniff_ext(data)
    folder = temp_dir(root) if temp else _root(root) / STICKER_DIR
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{key}{ext}"
    target.write_bytes(data)
    if temp:
        row["looked_at"] = _now()
        rows[key] = row
        try:
            _write_catalog(rows, root)
        except OSError:
            pass
        return {"ok": True, "id": key,
                "path": f"{STICKER_DIR}/{TEMP_DIR}/{target.name}", "abs": str(target),
                "already": False, "temp": True, "error": ""}
    row["file"] = f"{STICKER_DIR}/{target.name}"
    row["saved_at"] = _now()
    rows[key] = row
    try:
        _write_catalog(rows, root)
    except OSError as exc:
        return {"ok": False, "id": key, "error": f"图下来了但目录写不进去：{exc}"}
    return {"ok": True, "id": key, "path": row["file"], "abs": str(target),
            "already": False, "temp": False, "error": ""}


def frame_count(path: str | Path) -> int:
    """这张图有几帧。不是图/打不开就返回 0。"""
    try:
        from PIL import Image

        with Image.open(path) as image:
            return int(getattr(image, "n_frames", 1) or 1)
    except Exception:  # noqa: BLE001
        return 0


def frames(
    sticker_id: str,
    count: int = 1,
    *,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """要看这张表情：给 count 帧（动图才拆，静态就一张）。

    帧数由她定：1 帧最省，认得出就不用多要；觉得不像再要 2～4 帧。
    多帧会**拼成一张长条**（从左到右就是时间顺序）——她只需要看一次，
    不用连调三次 read_image、也不用把整轮对话拖长。临时文件跟临时图一样过期就删。

    返回 {ok, id, total, frames: [abs...], temp: bool, error}
    """
    key = str(sticker_id or "").strip().lower()
    if len(key) >= 8 and key[:8] in read_catalog(root):
        key = key[:8]
    want = max(1, min(8, int(count or 1)))

    found = existing_file(key, root) or temp_file(key, root)
    if found is None:
        got = fetch(key, root=root, temp=True)
        if not got.get("ok"):
            return {"ok": False, "id": key, "error": got.get("error", "取不到图")}
        found = Path(got["abs"])

    total = frame_count(found)
    if total <= 1 or want <= 1:
        return {"ok": True, "id": key, "total": max(1, total), "frames": [str(found)],
                "temp": found.parent.name == TEMP_DIR, "error": ""}

    try:
        from PIL import Image

        picks: list[int] = []
        if want >= total:
            picks = list(range(total))
        else:
            step = (total - 1) / max(1, want - 1)
            picks = sorted({int(round(index * step)) for index in range(want)})
        folder = temp_dir(root)
        folder.mkdir(parents=True, exist_ok=True)
        tiles = []
        with Image.open(found) as image:
            for index in picks:
                image.seek(index)
                tiles.append(image.convert("RGBA").copy())
        # 拼成一张长条：一次 read_image 就够，别让她调用三次、等三遍
        height = max(tile.height for tile in tiles)
        width = sum(max(1, int(round(tile.width * height / tile.height))) for tile in tiles)
        canvas = Image.new("RGBA", (width, height), (255, 255, 255, 0))
        cursor = 0
        for tile in tiles:
            scaled = tile.resize((max(1, int(round(tile.width * height / tile.height))), height))
            canvas.paste(scaled, (cursor, 0))
            cursor += scaled.width
        target = folder / f"{key}-x{len(tiles)}.png"
        canvas.save(target)
    except Exception as exc:  # noqa: BLE001
        return {"ok": True, "id": key, "total": total, "frames": [str(found)],
                "temp": True, "strip": False,
                "error": f"拼帧失败（{type(exc).__name__}），就给第一帧"}
    return {"ok": True, "id": key, "total": total, "frames": [str(target)],
            "temp": True, "strip": True, "picked": picks, "error": ""}


def set_note(query: str, note: str, root: str | Path | None = None) -> dict[str, Any]:
    """写/改这张表情的意思。旧说法进 note_history，认错了能改回来。"""
    rows = read_catalog(root)
    key = _resolve_key(query, rows, root)
    if not key:
        return {"ok": False, "error": f"没找到「{query}」这个表情"}
    row = rows[key]
    text = str(note or "").strip()[:200]
    if not text:
        return {"ok": False, "error": "要写一句它是什么意思（空的我记不住）"}
    if row.get("note") and row.get("note") != text:
        history = list(row.get("note_history") or [])
        history.append({"at": row.get("note_at") or _now(), "note": row.get("note")})
        row["note_history"] = history[-20:]
    row["note"] = text
    row["note_at"] = _now()
    rows[key] = row
    try:
        _write_catalog(rows, root)
    except OSError as exc:
        return {"ok": False, "error": f"写不进去：{exc}"}
    return {"ok": True, "id": key, "note": text, "replaced": bool(row.get("note_history"))}


def _resolve_key(query: str, rows: dict[str, dict[str, Any]], root: str | Path | None = None) -> str:
    """id（8 位或完整 md5）或备注里的词 → 库里的 key；找不到返回空串。"""
    wanted = str(query or "").strip().lower()
    if not wanted:
        return ""
    if wanted in rows:
        return wanted
    if len(wanted) >= 8 and wanted[:8] in rows:
        return wanted[:8]
    for key, row in rows.items():
        if wanted in str(row.get("note") or "").lower():
            return key
    return ""


def describe(sticker_id: str, root: str | Path | None = None) -> str:
    """给提示用的一句话。没记过的返回空串（提示里就只留 id，不啰嗦）。"""
    row = read_catalog(root).get(str(sticker_id or "").lower()[:8])
    if not row or not row.get("note"):
        return ""
    return f"你认识这个表情：{row['note']}"


def find(query: str, root: str | Path | None = None) -> dict[str, Any]:
    """发之前找图：只有真收藏过（有原图）才算找得到。"""
    rows = read_catalog(root)
    key = _resolve_key(query, rows, root)
    if not key:
        folder = _root(root) / STICKER_DIR
        if folder.is_dir():
            bare = Path(str(query or "")).stem.lower()
            for item in folder.iterdir():
                if item.is_file() and item.suffix.lower() in IMAGE_EXTS and item.stem.lower() == bare:
                    return {"ok": True, "id": bare[:8], "path": f"{STICKER_DIR}/{item.name}",
                            "abs": str(item), "note": ""}
        known = "、".join(list(rows)[:8])
        return {"ok": False, "error": f"没有「{query}」这个表情。记过的 id：{known or '（还没有）'}"}
    found = existing_file(key, root) or temp_file(key, root)
    if not found:
        return {
            "ok": False,
            "id": key,
            "need_save": True,
            "error": f"id={key} 认得，但没收藏原图，发不出去（要发就先收藏一次）",
        }
    return {"ok": True, "id": key, "path": f"{STICKER_DIR}/{found.name}", "abs": str(found),
            "note": rows[key].get("note") or ""}


def listing(root: str | Path | None = None, limit: int = 20) -> list[dict[str, Any]]:
    rows = read_catalog(root)
    ordered = sorted(rows.values(), key=lambda row: str(row.get("last_seen") or ""), reverse=True)
    return ordered[: max(1, int(limit))]