"""抖音采集服务（douyin-mcp）的只读客户端。

这里只放「读」的接口，一个写操作都没有：点赞、评论、私信、发布、收藏、直播
在这份代码里连方法都不存在——不是靠提示词拦住，是物理上没有通道。

上游是 yunsur/douyin-mcp 的本地 HTTP 服务（默认 127.0.0.1:18080，MIT）。
本模块只用它的四个只读端点：

    GET  /health
    GET  /api/v1/login/status
    GET  /api/v1/feed                   推荐流
    POST /api/v1/user/posts/all         某作者的作品
    POST /api/v1/video/detail           作品详情
    POST /api/v1/video/comments/all     一级评论

所有字段都按「上游给了就信、没给就标未知」处理；拿不到就报错，不编。
"""

from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


class DouyinError(RuntimeError):
    """带一句能听懂的话的错误。"""

    def __init__(self, message: str, *, code: str = "DOUYIN_ERROR") -> None:
        super().__init__(message)
        self.code = code


class ServiceUnavailable(DouyinError):
    """本地采集服务没起来 / 连不上。"""


class LoginRequired(DouyinError):
    """抖音登录态失效，必须主人手工扫码。"""


class PlatformBlocked(DouyinError):
    """抖音返回验证码 / 风控 / 安全挑战——按要求停下报告，不绕过。"""


class DouyinClient:
    def __init__(self, config: dict[str, Any]) -> None:
        service = config["service"]
        self.base_url = str(service["base_url"]).rstrip("/")
        self.timeout = float(service["timeout_sec"])
        # 登录检查要上游真的去抖音问一圈，实测能到 40 秒；单独给一个更长的上限。
        self.login_timeout = float(service.get("login_timeout_sec") or max(45.0, self.timeout))
        self.min_interval = max(0, int(service["min_interval_ms"])) / 1000.0
        self.max_retries = max(0, int(service["max_retries"]))
        token_env = str(service.get("auth_token_env") or "").strip()
        self._token = os.environ.get(token_env, "").strip() if token_env else ""
        self._last_call_at = 0.0

    # ---------- 底层 ----------

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": UA}
        if self._token:
            # token 只在请求头里出现；不进日志、不回给模型。
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _throttle(self) -> None:
        if self.min_interval <= 0:
            return
        wait = self._last_call_at + self.min_interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_call_at = time.monotonic()

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None,
              query: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = self._headers()
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"

        last_error: Exception | None = None
        wait_seconds = float(timeout or self.timeout)
        for attempt in range(self.max_retries + 1):
            self._throttle()
            try:
                request = urllib.request.Request(url, data=payload, headers=headers, method=method)
                with urllib.request.urlopen(request, timeout=wait_seconds) as response:
                    raw = response.read().decode("utf-8", "replace")
                return self._unwrap(raw)
            except urllib.error.HTTPError as exc:
                last_error = self._http_error(exc)
                # 401 / 风控 / 参数问题不是「再试一次」能好的
                if isinstance(last_error, (LoginRequired, PlatformBlocked)) or exc.code < 500:
                    raise last_error
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                    last_error = DouyinError(
                        f"{self.base_url}{path} 超时（{wait_seconds:.0f} 秒）。本机到抖音可能不通，"
                        "或者这个接口本来就慢；先别连着重试。",
                        code="TIMEOUT",
                    )
                else:
                    last_error = ServiceUnavailable(
                        "抖音采集服务连不上（{}）。要主人在电脑上把 douyin-mcp 起着；"
                        "它不是 DSH 的一部分，自己不会开机自启。".format(self.base_url),
                        code="SERVICE_DOWN",
                    )
                if attempt >= self.max_retries:
                    raise last_error
            except (socket.timeout, TimeoutError) as exc:
                last_error = DouyinError(
                    f"{self.base_url}{path} 超时（{wait_seconds:.0f} 秒）。", code="TIMEOUT"
                )
                if attempt >= self.max_retries:
                    raise last_error
            except ConnectionRefusedError as exc:  # pragma: no cover - 被 URLError 包住
                last_error = ServiceUnavailable(str(exc), code="SERVICE_DOWN")
            if attempt < self.max_retries:
                time.sleep(0.8 * (attempt + 1))
        raise last_error or DouyinError("抖音接口调用失败", code="CALL_FAILED")

    def _unwrap(self, raw: str) -> Any:
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise DouyinError(f"采集服务返回的不是 JSON：{raw[:80]!r}", code="BAD_RESPONSE") from exc
        if isinstance(doc, dict) and doc.get("success") is True and "data" in doc:
            return doc["data"]
        if isinstance(doc, dict) and doc.get("success") is False:
            raise DouyinError(
                _join_reason(doc.get("error"), doc.get("details")),
                code=str(doc.get("code") or "UPSTREAM"),
            )
        return doc

    def _http_error(self, exc: urllib.error.HTTPError) -> DouyinError:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        code = ""
        message = ""
        details = ""
        try:
            doc = json.loads(raw)
            code = str(doc.get("code") or "")
            message = str(doc.get("error") or "")
            # 上游常把真正的拒绝原因放在 details（比如「触发人机验证」），不能丢。
            details = str(doc.get("details") or "")
        except Exception:  # noqa: BLE001
            message = raw.strip()[:120]
        message = _join_reason(message, details)
        if exc.code == 401:
            return LoginRequired(
                "采集服务要求令牌，但本机没配好（环境变量里没有这个 token）。"
                "这一步要主人自己处理，我不能猜、也不能绕过。",
                code="UNAUTHORIZED",
            )
        lowered = message.lower()
        if exc.code == 429 or "风控" in message or "验证" in message or "captcha" in lowered or "bdturing" in lowered:
            return PlatformBlocked(
                "抖音那边要求验证 / 限制访问了（{}）。按规矩停下，不自动过验证码；"
                "要主人在电脑上打开抖音网页看一眼，手动处理完再叫我。".format(message or code or exc.code),
                code="BLOCKED",
            )
        if exc.code >= 500:
            return DouyinError(
                f"采集服务内部出错（{exc.code}）：{message or code or '没给原因'}",
                code="UPSTREAM_ERROR",
            )
        return DouyinError(f"请求被拒（{exc.code}）：{message or code or '没给原因'}", code=code or "BAD_REQUEST")

    # ---------- 只读端点 ----------

    def health(self) -> dict[str, Any]:
        try:
            return self._call("GET", "/health")
        except DouyinError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ServiceUnavailable(str(exc), code="SERVICE_DOWN") from exc

    def login_status(self) -> dict[str, Any]:
        try:
            data = self._call("GET", "/api/v1/login/status", timeout=self.login_timeout)
        except DouyinError as exc:
            if exc.code == "TIMEOUT":
                raise LoginRequired(
                    "登录状态查不出来：上游检查登录超时（{} 秒），本机到抖音可能不通。"
                    "要主人在电脑上确认网络和登录，我这边不猜登录态。".format(int(self.login_timeout)),
                    code="LOGIN_CHECK_TIMEOUT",
                ) from exc
            raise
        return data if isinstance(data, dict) else {"logged_in": False, "reason": "返回格式异常"}

    def feed(self, count: int, refresh_index: int) -> dict[str, Any]:
        data = self._call(
            "GET", "/api/v1/feed", query={"count": str(count), "refresh_index": str(refresh_index)}
        )
        return data if isinstance(data, dict) else {"aweme_list": []}

    def user_posts(self, user: str, limit: int) -> list[dict[str, Any]]:
        data = self._call("POST", "/api/v1/user/posts/all", body={"user": user, "count": int(limit)})
        return _as_aweme_list(data)

    def video_detail(self, aweme_id: str) -> dict[str, Any]:
        data = self._call("POST", "/api/v1/video/detail", body={"video": aweme_id})
        return _as_aweme(data)

    def video_comments(self, aweme_id: str, limit: int, include_replies: bool = False) -> list[dict[str, Any]]:
        data = self._call(
            "POST",
            "/api/v1/video/comments/all",
            body={"video": aweme_id, "limit": int(limit), "include_replies": bool(include_replies)},
        )
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, dict):
            items = data.get("comments") or data.get("comment_list") or []
            return [item for item in items if isinstance(item, dict)]
        return []


def _join_reason(error: Any, details: Any) -> str:
    """把 ``error`` 和 ``details`` 合成一句话；两边都空就给个空串。"""
    parts = [str(part).strip() for part in (error, details) if str(part or "").strip()]
    return "；".join(parts)


def _as_aweme_list(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("aweme_list", "data", "items", "list"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _as_aweme(data: Any) -> dict[str, Any]:
    if isinstance(data, list) and data:
        first = data[0]
        return first if isinstance(first, dict) else {}
    if isinstance(data, dict):
        for key in ("aweme_detail", "aweme_list", "data"):
            value = data.get(key)
            if isinstance(value, dict):
                return value
            if isinstance(value, list) and value and isinstance(value[0], dict):
                return value[0]
        return data
    return {}
