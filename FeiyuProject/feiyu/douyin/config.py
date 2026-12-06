"""抖音文字阅读：配置。

主人改这一个文件就够：``data/douyin/config.json``。第一次运行会自动生成默认值，
文件不存在也能跑（走默认）。额度和频率不写在提示词里，全部读这里。

改配置不用重启 DSH：每次工具调用都会重新读一遍文件。
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from ..home import project

# 2026-12-06 开源：路径改由 home() 推导
ROOT = Path(os.environ.get("FEIYU_PROJECT_ROOT") or str(project()))
DATA_DIR = Path(os.environ.get("FEIYU_DOUYIN_HOME") or (ROOT / "data" / "douyin"))
CONFIG_PATH = DATA_DIR / "config.json"

# 默认值都是「起点」，不是实测结论。任务书要求先测再定，这里的数字随时可改。
DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "service": {
        # douyin-mcp 本地采集服务。只连本机回环地址，不往公网暴露。
        "base_url": "http://127.0.0.1:18080",
        # 服务端用 AUTH_TOKEN 开了鉴权时，这里填「放 token 的环境变量名」。
        # 不把 token 本身写进配置文件。
        "auth_token_env": "DOUYIN_AUTH_TOKEN",
        "timeout_sec": 15,
        # 登录检查上游要真去抖音走一圈，实测在本机要 40 秒；给它单独一个更长的超时，
        # 免得把「查得太慢」误报成「服务没起」。
        "login_timeout_sec": 45,
        # 两次上游请求之间的最小间隔，防止连着打被风控。
        "min_interval_ms": 1200,
        "max_retries": 2,
    },
    "scan": {
        # feed = 推荐流；user = 指定作者主页（要传 author）
        "source": "feed",
        # 一次目录大概要多少条。接口给不出来就少给，不编造。
        "target_items": 40,
        "page_size": 20,
        "max_pages": 5,
        # 这段时间内看过的作品不再进目录，避免目录里全是老面孔
        "dedupe_window_hours": 72,
    },
    "read": {
        # 一次最多深读几件作品
        "per_call_limit": 5,
        # 每件作品取多少条一级评论
        "comments": 10,
        "include_replies": False,
        # 详情/评论缓存多久算新鲜
        "cache_ttl_minutes": 120,
    },
    "images": {
        # 每日图片总额度（程序强制执行，不靠提示词）
        "daily_limit": 20,
        # 单次最多读几张
        "per_call_limit": 4,
        # path = 存到 media/douyin 并给路径，让她自己 read_image（不消耗外部模型额度）
        # api  = 调视觉模型转成文字再返回（需要在下面 vision 配好 key）
        # off  = 完全不读图
        "mode": "path",
        "max_bytes": 8000000,
    },
    "vision": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-vl-max-latest",
        # 只读环境变量名，不读、不打印 key 本身；api_key_file 留空表示不用文件
        "api_key_env": "DASHSCOPE_API_KEY",
        "api_key_file": "",
        "timeout_sec": 60,
        "max_tokens": 500,
    },
}

_ENUM = {
    "scan.source": {"feed", "user"},
    "images.mode": {"path", "api", "off"},
}


class ConfigError(RuntimeError):
    """配置本身有问题，需要主人改文件。"""


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def flatten(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """把嵌套配置拍平成 ``scan.target_items`` 这种点号路径，方便命令行改。"""
    flat: dict[str, Any] = {}
    for key, value in data.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(flatten(value, name + "."))
        else:
            flat[name] = value
    return flat


def unflatten(flat: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, value in flat.items():
        parts = name.split(".")
        node = out
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return out


def coerce(raw: str, old: Any) -> Any:
    """命令行里 ``key=value`` 的值按旧值的类型转；旧值是 bool 时只认 true/false。"""
    text = raw.strip()
    if isinstance(old, bool):
        lowered = text.lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
        raise ConfigError(f"这里只认 true / false：{raw}")
    if isinstance(old, int) and not isinstance(old, bool):
        try:
            return int(text)
        except ValueError as exc:
            raise ConfigError(f"这里要整数：{raw}") from exc
    if isinstance(old, float):
        try:
            return float(text)
        except ValueError as exc:
            raise ConfigError(f"这里要数字：{raw}") from exc
    return text


def validate(cfg: dict[str, Any]) -> list[str]:
    """返回人话问题清单；空列表才算能用。"""
    problems: list[str] = []
    for path, allowed in _ENUM.items():
        value = get_flat(cfg, path)
        if value not in allowed:
            problems.append(f"{path} 只能是 {'/'.join(sorted(allowed))}，现在是 {value!r}")

    def need_int(path: str, minimum: int) -> None:
        value = get_flat(cfg, path)
        if not isinstance(value, int) or isinstance(value, bool):
            problems.append(f"{path} 要是整数")
        elif value < minimum:
            problems.append(f"{path} 不能小于 {minimum}（现在是 {value}）")

    for path in (
        "service.timeout_sec",
        "service.login_timeout_sec",
        "service.max_retries",
        "scan.target_items",
        "scan.page_size",
        "scan.max_pages",
        "scan.dedupe_window_hours",
        "read.per_call_limit",
        "read.comments",
        "read.cache_ttl_minutes",
        "images.daily_limit",
        "images.per_call_limit",
        "images.max_bytes",
        "vision.timeout_sec",
        "vision.max_tokens",
    ):
        need_int(path, 0)
    need_int("scan.target_items", 1)
    need_int("scan.page_size", 1)
    need_int("read.per_call_limit", 1)
    need_int("images.per_call_limit", 1)

    base_url = str(cfg["service"].get("base_url") or "")
    if not (base_url.startswith("http://127.0.0.1") or base_url.startswith("http://localhost")):
        # 采集服务只该在本地；把别人的公网端口当数据源既危险也不稳定。
        problems.append("service.base_url 必须指向本机回环地址（127.0.0.1 / localhost）")
    return problems


get_flat = lambda cfg, path: flatten(cfg).get(path)  # noqa: E731 - 小工具，不值得单开函数


def load_config(path: Path | None = None, *, create: bool = True) -> dict[str, Any]:
    """读配置。文件坏了不静默吞掉——报出来让人看见。"""
    target = Path(path or CONFIG_PATH)
    data: dict[str, Any] = {}
    if target.exists():
        try:
            data = json.loads(target.read_text("utf-8"))
        except Exception as exc:  # noqa: BLE001 - 要让主人知道文件坏了
            raise ConfigError(f"配置文件读不出来（{target}）：{exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"配置文件顶层要是一个对象：{target}")
    cfg = _deep_merge(DEFAULT_CONFIG, data)
    problems = validate(cfg)
    if problems:
        raise ConfigError("配置有问题：" + "；".join(problems))
    if create and not target.exists():
        try:
            save_config(cfg, target)
        except OSError:
            # 读不了也不该让整件事挂掉：默认值照样能跑。
            pass
    return cfg


def save_config(cfg: dict[str, Any], path: Path | None = None) -> Path:
    target = Path(path or CONFIG_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", "utf-8")
    tmp.replace(target)
    return target


def set_value(cfg: dict[str, Any], dotted: str, raw: str) -> Any:
    """按点号路径改一项，返回改后的值。改不认识的键直接拒绝。"""
    flat = flatten(cfg)
    if dotted not in flat:
        raise ConfigError(f"没有这一项：{dotted}")
    value = coerce(raw, flat[dotted])
    next_cfg = _deep_merge(DEFAULT_CONFIG, unflatten({**flat, dotted: value}))
    problems = validate(next_cfg)
    if problems:
        raise ConfigError("改完不合法：" + "；".join(problems))
    cfg[dotted.split(".")[0]] = next_cfg[dotted.split(".")[0]]
    return value
