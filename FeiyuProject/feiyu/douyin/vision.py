"""图片阅读：默认只把图存下来给她自己看，配了 key 才转成文字。

两种模式（``images.mode``）：

- ``path``：下载到 ``media/douyin/<作品>/<序号>.jpg``，返回路径。
  她用 ``read_image`` 看一眼——图在 media 下，围栏允许读，也不经过任何外部 key。
- ``api``：下载后调用 OpenAI 兼容的视觉接口，把图变成一段文字再返回。
  需要主人在 ``vision.api_key_env`` 指定的环境变量里放 key；没有 key 就明确报错，
  绝不假装看过。

同一张图（同一作品同一序号同一地址）只算一次额度，描述/路径都缓存复用。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .client import UA, DouyinError
from .config import ROOT

MEDIA_DIR = ROOT / "media" / "douyin"
PROMPT = (
    "这是一张来自抖音图文作品的图片。请用中文客观描述：画面里有什么、能看清的文字逐句抄下来、"
    "整体是什么风格或情绪。看不清就直说看不清，不要猜、不要补。不超过 300 字。"
)


class VisionNotConfigured(DouyinError):
    """api 模式但没 key。"""


def cache_key(aweme_id: str, idx: int, url: str) -> str:
    raw = f"{aweme_id}:{idx}:{url}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:20]


def _suffix_from(url: str, content_type: str) -> str:
    lowered = (content_type or "").lower()
    if "png" in lowered:
        return ".png"
    if "webp" in lowered:
        return ".webp"
    if "gif" in lowered:
        return ".gif"
    tail = url.split("?")[0].rsplit(".", 1)[-1].lower()
    if tail in {"jpg", "jpeg", "png", "webp", "gif"}:
        return "." + ("jpg" if tail == "jpeg" else tail)
    return ".jpg"


def download(url: str, aweme_id: str, idx: int, *, timeout: float, max_bytes: int) -> tuple[Path, str]:
    """把图存到 media 下。返回 (路径, content_type)。"""
    if not url:
        raise DouyinError("这张图没给出地址，读不到。", code="NO_IMAGE_URL")
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Referer": "https://www.douyin.com/",
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            content_type = response.headers.get("Content-Type", "")
            length = response.headers.get("Content-Length")
            if length and int(length) > max_bytes:
                raise DouyinError("这张图太大了，先不读。", code="IMAGE_TOO_LARGE")
            data = response.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        raise DouyinError(f"图下载失败（HTTP {exc.code}）。", code="IMAGE_DOWNLOAD_FAILED") from exc
    except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
        raise DouyinError("图下载超时 / 网络不通。", code="IMAGE_DOWNLOAD_FAILED") from exc
    if len(data) > max_bytes:
        raise DouyinError("这张图太大了，先不读。", code="IMAGE_TOO_LARGE")

    folder = MEDIA_DIR / aweme_id
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{idx:02d}{_suffix_from(url, content_type)}"
    target.write_bytes(data)
    return target, content_type


def _api_key(cfg: dict[str, Any]) -> str:
    env_name = str(cfg.get("api_key_env") or "").strip()
    if env_name:
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    file_path = str(cfg.get("api_key_file") or "").strip()
    if file_path:
        try:
            value = Path(file_path).read_text("utf-8").strip()
            if value:
                return value
        except OSError:
            pass
    return ""


def describe_via_api(path: Path, cfg: dict[str, Any]) -> str:
    key = _api_key(cfg)
    if not key:
        raise VisionNotConfigured(
            "图片转文字还没配好：需要主人在环境变量里放视觉模型的 key"
            "（配置项 vision.api_key_env），或者把 images.mode 改成 path。"
            "这一步只能主人做，我不猜也不借别人的 key。",
            code="VISION_NOT_CONFIGURED",
        )
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    if path.suffix.lower() == ".webp":
        mime = "image/webp"
    data_url = f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")
    body = {
        "model": str(cfg.get("model") or "qwen-vl-max-latest"),
        "max_tokens": int(cfg.get("max_tokens") or 500),
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": PROMPT},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
    }
    url = str(cfg.get("base_url") or "").rstrip("/") + "/chat/completions"
    request = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=float(cfg.get("timeout_sec") or 60)) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise DouyinError(
            f"视觉模型调用失败（HTTP {exc.code}）。要主人核对 vision 配置。",
            code="VISION_FAILED",
        ) from exc
    except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
        raise DouyinError("视觉模型连不上 / 超时。", code="VISION_FAILED") from exc

    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DouyinError("视觉模型返回的不是 JSON。", code="VISION_FAILED") from exc
    choices = doc.get("choices") or []
    if not choices:
        raise DouyinError("视觉模型没返回内容。", code="VISION_FAILED")
    content = (choices[0].get("message") or {}).get("content")
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    text = str(content or "").strip()
    if not text:
        raise DouyinError("视觉模型返回了空话，当没看成。", code="VISION_EMPTY")
    return text
