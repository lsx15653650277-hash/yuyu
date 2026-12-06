"""文件库：微信收到的文件（docx/xlsx/pdf/txt…）落一份，顺手把字抽出来给她看。

为什么这么绕：微信 4.x 收到的文件躺在
``D:\\微信聊天记录\\xwechat_files\\<账号>\\msg\\file\\<年-月>\\<uuid>.docx``，
盘上是 UUID 名字，库里又查不到原始文件名（消息正文是压缩过的）。所以：

1. 盯那个目录，盘上出现新文件就收进 ``media\\files\\``（按时间+uuid 起名，留痕）；
2. 用标准库把正文抽成同名 ``.txt``——docx/xlsx/pptx 本来就是 zip，不需要装任何库；
3. 一行一条写进 ``media\\files\\index.jsonl``（跟图片、表情包一个套路）；
4. 聊天是谁发的对不上没关系，能对上就记上（按「刚才谁发了文件消息」配对），对不上就空着。

她自己用 ``file_list`` / ``file_read`` / ``file_forget`` 动这个库，删了进回收站。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import zipfile
from dataclasses import dataclass, asdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MEDIA = PROJECT_ROOT / "media"
FILES = MEDIA / "files"
TRASH = MEDIA / ".trash"
INDEX = FILES / "index.jsonl"
STATE = PROJECT_ROOT / "data" / "filelib_state.json"

# 微信文件落盘的地方（多个账号就是多个目录）。
# 2026-12-06 开源：不再写死维护者的 D 盘布局；要加自己的目录，设环境变量
# FEIYU_WECHAT_FILES（分号分隔的 glob），或直接改下面这一行。
WATCH_GLOBS = tuple(
    [item for item in (os.environ.get("FEIYU_WECHAT_FILES") or "").split(";") if item.strip()]
) + (
    r"C:\Users\*\Documents\xwechat_files\*\msg\file\*\*",
)

MAX_BYTES = 40 * 1024 * 1024      # 40MB 以上不收（撑爆库、也没人看得完）
TEXT_CAP = 400_000                # 抽出来的文本最多留这么多字
TEXT_EXT = {".txt", ".md", ".csv", ".json", ".log", ".ini", ".yml", ".yaml",
            ".py", ".js", ".mjs", ".ts", ".html", ".xml", ".sql"}
ZIP_TEXT = {".docx", ".xlsx", ".pptx"}


# ---------------------------------------------------------------- 抽文本

def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\u3000]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf-8", "replace")
    # 段落换行、表格单元格留个空格，其余标签全去掉
    xml = xml.replace("</w:p>", "\n").replace("</w:tc>", " ")
    return _clean(re.sub(r"<[^>]+>", "", xml))


def _xlsx_text(path: Path) -> str:
    out: list[str] = []
    with zipfile.ZipFile(path) as z:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            raw = z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
            for si in re.findall(r"<si>(.*?)</si>", raw, re.S):
                shared.append(_clean(re.sub(r"<[^>]+>", "", si)))
        sheets = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        for sheet in sheets:
            raw = z.read(sheet).decode("utf-8", "replace")
            out.append(f"〔{sheet}〕")
            for row in re.findall(r"<row[^>]*>(.*?)</row>", raw, re.S):
                cells: list[str] = []
                for cell in re.findall(r"<c[^>]*?(?:/>|>.*?</c>)", row, re.S):
                    value = re.search(r"<v>(.*?)</v>", cell, re.S)
                    if not value:
                        continue
                    text = value.group(1)
                    if 't="s"' in cell:
                        try:
                            text = shared[int(text)]
                        except (ValueError, IndexError):
                            pass
                    cells.append(text)
                if cells:
                    out.append(" | ".join(cells))
    return _clean("\n".join(out))


def _pptx_text(path: Path) -> str:
    out: list[str] = []
    with zipfile.ZipFile(path) as z:
        slides = sorted(
            (n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
            key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[-1]).group(1)),
        )
        for i, slide in enumerate(slides, 1):
            raw = z.read(slide).decode("utf-8", "replace")
            paras = [_clean(re.sub(r"<[^>]+>", "", p)) for p in re.findall(r"<a:p>(.*?)</a:p>", raw, re.S)]
            text = "\n".join(p for p in paras if p)
            if text:
                out.append(f"〔第 {i} 页〕\n{text}")
    return _clean("\n\n".join(out))


def _plain_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return _clean(raw.decode(encoding))
        except UnicodeDecodeError:
            continue
    return ""


def extract_text(path: Path) -> tuple[str, str]:
    """返回 (文本, 说明)。抽不出来不报错——文件照样留着，她只是看不到正文。"""
    ext = path.suffix.lower()
    try:
        if ext in ZIP_TEXT:
            text = {".docx": _docx_text, ".xlsx": _xlsx_text, ".pptx": _pptx_text}[ext](path)
        elif ext in TEXT_EXT:
            text = _plain_text(path)
        elif ext == ".pdf":
            return "", "pdf 还没本事读，要看得让小工拿专门工具"
        else:
            return "", f"{ext or '这种'}格式读不了正文"
    except (zipfile.BadZipFile, KeyError, OSError, ValueError) as exc:
        return "", f"打开失败（{type(exc).__name__}）"
    if not text:
        return "", "里面没什么字（可能是图）"
    clipped = text[:TEXT_CAP]
    note = "" if len(text) <= TEXT_CAP else f"太长，只留了前 {TEXT_CAP} 字"
    return clipped, note


# ---------------------------------------------------------------- 索引

def _read_index() -> list[dict]:
    if not INDEX.exists():
        return []
    rows: list[dict] = []
    for line in INDEX.read_text("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _append_index(entry: dict) -> None:
    FILES.mkdir(parents=True, exist_ok=True)
    with INDEX.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def set_chat(entry_id: str, chat: str, chat_name: str = "") -> bool:
    """补上「这是谁发的」。文件在盘上没有所属会话，只能靠刚才那条文件消息配对。"""
    rows = _read_index()
    hit = False
    for row in rows:
        if row.get("id") == entry_id:
            row["chat"] = chat
            row["chat_name"] = chat_name
            hit = True
    if hit:
        INDEX.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), "utf-8")
    return hit


def list_entries() -> list[dict]:
    alive = []
    for entry in _read_index():
        path = MEDIA / str(entry.get("file") or "")
        if path.exists():
            alive.append(entry)
    return alive


# ---------------------------------------------------------------- 盯目录

def _watch_files() -> list[Path]:
    import glob as globmod

    found: list[Path] = []
    for pattern in WATCH_GLOBS:
        for raw in globmod.glob(pattern):
            path = Path(raw)
            if path.is_file() and not path.name.startswith("."):
                found.append(path)
    return found


def _load_state() -> dict:
    try:
        return json.loads(STATE.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"seen": {}, "first_scan": None}


def _save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False), "utf-8")


def _stamp(path: Path) -> str:
    return f"{path.stat().st_size}:{int(path.stat().st_mtime)}"


@dataclass
class Ingested:
    id: str
    name: str
    file: str
    text: str
    chars: int
    bytes: int
    at: str
    chat: str = ""
    chat_name: str = ""
    note: str = ""


def _slug(path: Path) -> str:
    stem = re.sub(r"[^0-9A-Za-z]", "", path.stem)[:8] or "file"
    ext = path.suffix.lower().lstrip(".") or "bin"
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(path.stat().st_mtime))
    return f"{stamp}-{stem}.{ext}"


def ingest(path: Path, chat: str = "", chat_name: str = "") -> Ingested | None:
    """把一个盘上的文件收进库：复制原件、抽文本、写索引。"""
    if path.stat().st_size > MAX_BYTES:
        return None
    FILES.mkdir(parents=True, exist_ok=True)
    target = FILES / _slug(path)
    if target.exists():  # 同秒同名（同一个月里撞车很罕见）：加个后缀，别覆盖
        target = target.with_name(f"{target.stem}-{os.urandom(2).hex()}{target.suffix}")
    shutil.copy2(path, target)

    text, note = extract_text(target)
    text_rel = ""
    if text:
        text_path = target.with_suffix(".txt")
        # 原件本身就是 txt 的话，别覆盖原件
        if text_path == target:
            text_path = target.with_name(target.stem + ".extract.txt")
        text_path.write_text(text, encoding="utf-8")
        text_rel = str(text_path.relative_to(MEDIA)).replace("\\", "/")

    entry = Ingested(
        id=f"f-{time.strftime('%Y%m%d%H%M%S', time.localtime(target.stat().st_mtime))}-{os.urandom(2).hex()}",
        name=path.name,
        file=str(target.relative_to(MEDIA)).replace("\\", "/"),
        text=text_rel,
        chars=len(text),
        bytes=target.stat().st_size,
        at=time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(target.stat().st_mtime)),
        chat=chat,
        chat_name=chat_name,
        note=note,
    )
    _append_index(asdict(entry))
    return entry


def scan_new(import_existing: bool = False) -> list[Ingested]:
    """扫一遍盘上有没有新文件。第一次跑只记账不收（免得把历史文件全灌进来）。"""
    state = _load_state()
    seen: dict = state.setdefault("seen", {})
    first = state.get("first_scan") is None
    if first:
        state["first_scan"] = time.time()

    got: list[Ingested] = []
    for path in _watch_files():
        key = str(path)
        try:
            stamp = _stamp(path)
        except OSError:
            continue
        if seen.get(key) == stamp:
            continue
        seen[key] = stamp
        if first and not import_existing:
            continue
        entry = ingest(path)
        if entry:
            got.append(entry)

    _save_state(state)
    return got


def forget(entry_id: str) -> dict:
    """删掉一条：进回收站（三十天后 purge 才真没）。"""
    rows = _read_index()
    keep: list[dict] = []
    hit: dict | None = None
    for row in rows:
        if row.get("id") == entry_id and hit is None:
            hit = row
        else:
            keep.append(row)
    if hit is None:
        return {"ok": False, "error": f"库里没有 {entry_id}"}
    TRASH.mkdir(parents=True, exist_ok=True)
    for key in ("file", "text"):
        rel = str(hit.get(key) or "")
        if not rel:
            continue
        src = MEDIA / rel
        if src.exists():
            shutil.move(str(src), str(TRASH / src.name))
    INDEX.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep), "utf-8")
    return {"ok": True, "id": entry_id, "name": hit.get("name")}


def purge_old(days: int = 30) -> int:
    """（已停用）过期自动清理。

    2026-11-28 主人定：文件库跟她自己的东西一样，**只由她删，不会自己消失**。
    这个函数留着是因为可能还有旧脚本调用；正常流程里没人调它。
    """
    if days <= 0 or not INDEX.exists():
        return 0
    deadline = time.time() - days * 86400
    rows = list_entries()
    kept: list[dict] = []
    gone = 0
    for row in rows:
        if row.get("keep"):
            kept.append(row)
            continue
        try:
            stamp = time.mktime(time.strptime(str(row.get("at") or "")[:19], "%Y-%m-%dT%H:%M:%S"))
        except Exception:  # noqa: BLE001
            kept.append(row)
            continue
        if stamp >= deadline:
            kept.append(row)
            continue
        for key in ("file", "text"):
            target = MEDIA / str(row.get(key) or "")
            try:
                if row.get(key) and target.exists():
                    target.unlink()
            except OSError:
                pass
        gone += 1
    if gone:
        INDEX.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept), "utf-8"
        )
    return gone


def purge_trash(days: int = 30) -> int:
    if not TRASH.exists():
        return 0
    deadline = time.time() - days * 86400
    gone = 0
    for path in TRASH.iterdir():
        try:
            if path.stat().st_mtime < deadline:
                path.unlink()
                gone += 1
        except OSError:
            continue
    return gone


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="feiyu.filelib")
    parser.add_argument("--scan", action="store_true", help="扫一遍盘上的新文件")
    parser.add_argument("--import-existing", action="store_true", help="第一次跑也把历史文件收进来")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--add", help="直接把一个文件收进库（调试用）")
    args = parser.parse_args(argv)

    if args.add:
        entry = ingest(Path(args.add))
        print(json.dumps(asdict(entry), ensure_ascii=False) if entry else "太大，没收")
        return 0
    if args.list:
        for entry in list_entries():
            print(f"{entry['id']}  {entry['name']}  {entry['chars']} 字  {entry.get('chat_name') or entry.get('chat') or '—'}")
        return 0
    got = scan_new(import_existing=args.import_existing)
    for entry in got:
        print(f"收到 {entry.name} → {entry.file}（{entry.chars} 字）")
    print(f"新收 {len(got)} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())