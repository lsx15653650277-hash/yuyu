"""把主人发来的抖音分享链接变成一个作品 ID。

见过的输入：
- ``https://v.douyin.com/xxxxx/``   短链（要跟一次跳转）
- ``https://www.douyin.com/video/7512...``
- ``https://www.douyin.com/discover?modal_id=7512...``
- 直接一串数字 ID
- 带一堆参数、前后夹着「复制此链接，打开抖音搜索」这种中文话的整段分享文案

拿不到就报错说清楚，不猜、不瞎打开。
"""

from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

ID_RE = re.compile(r"(?<!\d)(\d{18,20})(?!\d)")


class LinkError(RuntimeError):
    pass


def extract_id(text: str) -> str:
    """从任意文本里挑出作品 ID（不联网）。"""
    if not text:
        return ""
    for pattern in (
        r"/video/(\d{15,21})",
        r"/note/(\d{15,21})",
        r"modal_id=(\d{15,21})",
        r"aweme_id=(\d{15,21})",
    ):
        found = re.search(pattern, text)
        if found:
            return found.group(1)
    found = ID_RE.search(text)
    return found.group(1) if found else ""


def extract_url(text: str) -> str:
    found = re.search(r"https?://[^\s，。、；：\"'<>）】]+", text or "")
    if not found:
        return ""
    url = found.group(0)
    # 分享文案里常见的尾巴
    return url.rstrip(").,。，")


def resolve(text: str, timeout: float = 12.0) -> tuple[str, str]:
    """返回 ``(aweme_id, 说明)``。短链会跟一次跳转。"""
    aweme_id = extract_id(text or "")
    if aweme_id:
        return aweme_id, "链接里直接有作品 ID"

    url = extract_url(text or "")
    if not url:
        raise LinkError("这段里既没有抖音链接也没有作品 ID。把抖音里「分享 → 复制链接」的整段发过来就行。")

    host = (urllib.parse.urlparse(url).netloc or "").lower()
    if not any(h in host for h in ("douyin.com", "iesdouyin.com")):
        raise LinkError(f"这不是抖音的链接（{host}）。只认 douyin.com / iesdouyin.com。")

    try:
        request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            final_url = response.geturl()
            body = response.read(120_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise LinkError(f"短链打不开（HTTP {exc.code}）。链接可能过期了，让主人重新分享一次。") from exc
    except urllib.error.URLError as exc:
        raise LinkError(f"短链打不开（{exc.reason}）。先确认电脑能上网。") from exc

    aweme_id = extract_id(final_url) or extract_id(body)
    if not aweme_id:
        raise LinkError("短链能打开，但里面没找到作品 ID（可能是个主页/直播/合集链接）。")
    return aweme_id, "短链跳转后拿到作品 ID"
