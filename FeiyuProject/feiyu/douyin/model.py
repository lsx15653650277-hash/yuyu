"""把抖音原始 JSON 收成「只留文字和计数」的形状。

上游字段变来变去，这里的原则是：
- 有的字段用起来；
- 没有的字段记成 ``None``，打印时是「?」，绝不补一个看起来像真的数字；
- 视频的播放地址、下载地址一律不进返回值——它们从第一步就被丢掉。

作品类型只有三种：纯文字 / 图文 / 视频。判定顺序：
有 ``images`` 且非空 → 图文；否则有 ``video`` → 视频；否则 → 纯文字。
"""

from __future__ import annotations

import json
import re
from typing import Any

MAX_TITLE = 40


def _as_dict(value: Any) -> dict[str, Any] | None:
    """上游有时把作品塞成 JSON 字符串（推荐流的 ``cards[].aweme`` 就是）。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def items_from_page(page: Any) -> list[dict[str, Any]]:
    """从任意形状的响应里捞出作品列表。

    见过这些形状：
    - ``{"aweme_list": [...]}``（用户作品）
    - ``{"data": [...]}``（部分接口）
    - ``{"cards": [{"aweme": "{...json...}"}]}``（推荐流 /feed，aweme 是字符串）
    """
    if not isinstance(page, dict):
        return []
    out: list[dict[str, Any]] = []
    for key in ("aweme_list", "data", "items", "list"):
        value = page.get(key)
        if isinstance(value, list) and value:
            for entry in value:
                item = _as_dict(entry)
                if item:
                    out.append(item)
            if out:
                return out
    cards = page.get("cards")
    if isinstance(cards, list):
        for card in cards:
            if not isinstance(card, dict):
                continue
            item = _as_dict(card.get("aweme"))
            if item:
                out.append(item)
                continue
            # 有的卡片把作品字段平铺在自己身上
            if aweme_id_of(card):
                out.append(card)
    return out


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def aweme_id_of(aweme: dict[str, Any]) -> str:
    for key in ("aweme_id", "awemeId", "item_id", "id"):
        value = _text(aweme.get(key))
        if value:
            return value
    return ""


def image_urls(aweme: dict[str, Any]) -> list[str]:
    """图文作品的图片地址。只读 ``url_list`` 里的原图，不碰视频。"""
    urls: list[str] = []
    for image in aweme.get("images") or []:
        if not isinstance(image, dict):
            continue
        candidates = image.get("url_list") or []
        if isinstance(candidates, str):
            candidates = [candidates]
        picked = ""
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.startswith("http"):
                picked = candidate
                break
        urls.append(picked)
    return urls


def classify(aweme: dict[str, Any]) -> str:
    images = aweme.get("images")
    if isinstance(images, list) and images:
        return "图文"
    if isinstance(aweme.get("video"), dict) and aweme.get("video"):
        return "视频"
    return "纯文字"


def pick_title(desc: str) -> str:
    """抖音没有单独标题，第一行就是它。太长的截断，别把目录撑爆。"""
    cleaned = " ".join(desc.split())
    if not cleaned:
        return ""
    for mark in ("#", "＃"):
        head = cleaned.split(mark)[0].strip()
        if head:
            cleaned = head
            break
    return cleaned[:MAX_TITLE]


def normalize_work(aweme: dict[str, Any]) -> dict[str, Any]:
    """目录用的一行：只留能判断「值不值得读」的字段。"""
    desc = _text(aweme.get("desc"))
    stats = aweme.get("statistics") or {}
    author = aweme.get("author") or {}
    images = aweme.get("images") or []
    image_count = len(images) if isinstance(images, list) else 0
    return {
        "aweme_id": aweme_id_of(aweme),
        "author": _text(author.get("nickname") if isinstance(author, dict) else "") or None,
        "kind": classify(aweme),
        "title": pick_title(desc),
        "desc": desc,
        "text_len": len(desc),
        "digg": _int_or_none((stats or {}).get("digg_count")),
        "comment_count": _int_or_none((stats or {}).get("comment_count")),
        "image_count": image_count,
        "_aweme": aweme,  # 只在本次调用内用，落库之前会拿掉
    }


def describe_comment(comment: dict[str, Any]) -> dict[str, Any]:
    user = comment.get("user") or {}
    name = _text(user.get("nickname") if isinstance(user, dict) else "") or "（没留名）"
    text = _text(comment.get("text"))
    replies: list[dict[str, Any]] = []
    for reply in comment.get("reply_comment") or []:
        if isinstance(reply, dict):
            replies.append(describe_comment(reply))
    return {
        "user": name,
        "text": text,
        "digg": _int_or_none(comment.get("digg_count")),
        "time": _int_or_none(comment.get("create_time")),
        "replies": replies[:3],
    }


# ---------- 显示用的小格式化 ----------


def human_count(value: int | None) -> str:
    if value is None:
        return "?"
    if value >= 10000:
        return f"{value / 10000:.1f}万"
    return str(value)


def clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def clean_text(text: str) -> str:
    """去掉抖音样式标签，只留人看的字。"""
    text = re.sub(r"<[^>]+>", "", str(text or ""))
    return text.strip()
