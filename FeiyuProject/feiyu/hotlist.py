"""每日热榜：把抖音热词和 B站热门攒成一份清单，放在 notes\\热榜\\ 里等她来翻。

为什么不让她自己去刷抖音：那要 cookie、要签名、要浏览器自动化，抖音一改版就挂。
热榜是公开接口，标准库就能拿，零依赖、零登录。她要的是「知道这段时间大家在聊什么」，
不是「真的在刷视频」——清单能到的事，就别上爬虫。

攒着一次给：清单只放今天这一份（她一天看一两次正好），不常驻进提示词。
按需读比每轮塞便宜二十倍以上。
"""

from __future__ import annotations

from .home import home, project

import json
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(project())
HOTLIST_ROOT = ROOT / "notes" / "热榜"
ARCHIVE_ROOT = HOTLIST_ROOT / "归档"
STATE_FILE = ROOT / "data" / "hotlist.json"

DOUYIN_URL = "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/"
BILIBILI_URL = "https://api.bilibili.com/x/web-interface/popular?ps=30&pn=1"

DOUYIN_TOP = 50
BILI_TOP = 20

SLOTS = (12, 21)  # 每天这两个整点去拿一次
MIN_GAP_SEC = 5 * 3600  # 拿得太勤没意义，还容易被限

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
TIMEOUT_SEC = 12


# ---------- 拿数据 ----------


def _get_json(url: str, timeout: float = TIMEOUT_SEC) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def fetch_douyin(timeout: float = TIMEOUT_SEC) -> list[dict]:
    """抖音热词榜。返回 [{'word','hot','label','rank'}]，按榜位排好。"""
    data = _get_json(DOUYIN_URL, timeout)
    words = data.get("word_list") or []
    items = []
    for index, item in enumerate(words[:DOUYIN_TOP], start=1):
        word = str(item.get("word") or "").strip()
        if not word:
            continue
        items.append(
            {
                "word": word,
                "hot": int(item.get("hot_value") or 0),
                "label": str(item.get("label") or "").strip(),
                "rank": index,
            }
        )
    return items


def fetch_bilibili(timeout: float = TIMEOUT_SEC) -> list[dict]:
    """B站热门。只要标题、分区、作者、简介头一句。"""
    data = _get_json(BILIBILI_URL, timeout)
    videos = ((data.get("data") or {}).get("list")) or []
    items = []
    for index, video in enumerate(videos[:BILI_TOP], start=1):
        title = str(video.get("title") or "").strip()
        if not title:
            continue
        items.append(
            {
                "title": title,
                "desc": str(video.get("desc") or "").strip(),
                "owner": str((video.get("owner") or {}).get("name") or "").strip(),
                "tname": str(video.get("tname") or "").strip(),
                "score": int((video.get("stat") or {}).get("view") or 0),
                "rank": index,
            }
        )
    return items


# ---------- 写成她能读的一份 ----------


def _hot_text(hot: int) -> str:
    if hot >= 10000:
        return f"{hot / 10000:.0f} 万"
    return str(hot)


def _clip(text: str, limit: int = 60) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def render(douyin: list[dict], bilibili: list[dict], now: datetime | None = None) -> str:
    """把两份榜拼成一篇给人看的清单。谁热、什么平台、第几名，都摆明。"""
    now = now or datetime.now()
    lines = [f"# 热榜 · {now:%m-%d %H:%M}", ""]
    if douyin:
        lines.append(f"## 抖音热词（{len(douyin)} 条）")
        lines.append("")
        for item in douyin:
            # label 现在返回来是个数字编号（3、16 那种），拼上去只是噪音；只有真给了字样才留
            label = str(item.get("label") or "").strip()
            label = f"　[{label}]" if label and not label.isdigit() else ""
            lines.append(f"{item['rank']}. {item['word']}　·　{_hot_text(item['hot'])}{label}")
        lines.append("")
    if bilibili:
        lines.append(f"## B站热门（{len(bilibili)} 条）")
        lines.append("")
        for item in bilibili:
            tail = "　·　".join(part for part in (item.get("tname"), item.get("owner")) if part)
            lines.append(f"{item['rank']}. {item['title']}" + (f"　·　{tail}" if tail else ""))
            if item.get("desc"):
                lines.append(f"   {_clip(item['desc'], 60)}")
        lines.append("")
    if not douyin and not bilibili:
        lines.append("（这次两条都没拿到，下次再看。）")
        lines.append("")
    return "\n".join(lines)


# ---------- 落盘：今天 / 昨天 / 归档 ----------


def today_path(root: Path | None = None) -> Path:
    return (root or HOTLIST_ROOT) / "今天.md"


def _rotate(root: Path, now: datetime) -> None:
    """跨天了：今天变昨天，昨天进归档。只留两份，别把 notes 堆成山。"""
    today = root / "今天.md"
    yesterday = root / "昨天.md"
    if not today.exists():
        return
    try:
        stamp = datetime.fromtimestamp(today.stat().st_mtime)
    except OSError:
        return
    if stamp.date() == now.date():
        return
    archive = root / "归档"
    archive.mkdir(parents=True, exist_ok=True)
    if yesterday.exists():
        try:
            yesterday.replace(archive / f"{stamp:%Y-%m-%d}.md")
        except OSError:
            pass
    try:
        today.replace(yesterday)
    except OSError:
        pass


def write(douyin: list[dict], bilibili: list[dict], root: Path | None = None, now: datetime | None = None) -> Path:
    """写今天.md，顺手把当天那份也存进归档（同一天覆盖，不留一堆半截）。"""
    now = now or datetime.now()
    root = root or HOTLIST_ROOT
    root.mkdir(parents=True, exist_ok=True)
    _rotate(root, now)
    text = render(douyin, bilibili, now)
    target = root / "今天.md"
    target.write_text(text, "utf-8")
    archive = root / "归档" / f"{now:%Y-%m-%d}.md"
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_text(text, "utf-8")
    return target


# ---------- 什么时候去拿 ----------


def _read_state(state_file: Path) -> dict:
    try:
        data = json.loads(state_file.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 坏了当没有，最多多拿一次
        return {}


def _write_state(state_file: Path, data: dict) -> None:
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    except Exception:  # noqa: BLE001
        pass


def due(now: datetime | None = None, state_file: Path | None = None) -> bool:
    """现在该不该去拿：到点（12 点、21 点那一小时里）、且距上次够久。"""
    now = now or datetime.now()
    if now.hour not in SLOTS:
        return False
    state = _read_state(state_file or STATE_FILE)
    try:
        last = float(state.get("last_run") or 0)
    except (TypeError, ValueError):
        last = 0.0
    if time.time() - last < MIN_GAP_SEC:
        return False
    return True


def tick(root: Path | None = None, now: datetime | None = None, state_file: Path | None = None) -> str | None:
    """桥接每十分钟问它一次：该拿就拿，拿完返回一句给人看的话；不该拿返回 None。"""
    now = now or datetime.now()
    if not due(now, state_file):
        return None
    douyin: list[dict] = []
    bilibili: list[dict] = []
    problems = []
    try:
        douyin = fetch_douyin()
    except Exception as exc:  # noqa: BLE001 - 一条源挂了不耽误另一条
        problems.append(f"抖音 {type(exc).__name__}")
    try:
        bilibili = fetch_bilibili()
    except Exception as exc:  # noqa: BLE001
        problems.append(f"B站 {type(exc).__name__}")
    if not douyin and not bilibili:
        return "热榜没拿到：" + "、".join(problems)
    target = write(douyin, bilibili, root=root, now=now)
    _write_state(state_file or STATE_FILE, {"last_run": time.time(), "at": f"{now:%Y-%m-%d %H:%M}"})
    line = f"热榜更新：抖音 {len(douyin)} 条、B站 {len(bilibili)} 条 → {target.name}"
    if problems:
        line += "（" + "、".join(problems) + " 没拿到）"
    return line


if __name__ == "__main__":
    print(tick() or "还没到点")