"""她的接口配置：可以在面板上改，不用动 YAML。

存哪儿：`data/model.json`
```
{
  "provider": "opencode-go",
  "model": "deepseek-v4.1-flash",
  "baseURL": "",             // 空 = 用 DSH 内置的那家
  "apiKey": "oc_sk_...",     // 只存在本地文件里，不进日志、不进配置
  "models": [{"id": "...", "contextWindow": 262144, "maxTokens": 32768}]
}
```

用的时候：桥接启动运行时前调 `prepare()`，它会
  1. 写一份 `data/model.patch.yml`（覆盖层，只改默认模型和 provider）
  2. 把密钥塞进环境变量
  3. 返回 `--patch` 参数和环境变量，交给 Runtime

为什么走覆盖层而不是直接改 profile 的 YAML：改坏了面板一点就能退回来，
而且配置文件是全局的，覆盖层只影响她这一个运行时。
"""

from __future__ import annotations

from .home import home, project

import json
import os
from pathlib import Path
from typing import Any

ROOT = Path(project("data"))
CONFIG = ROOT / "model.json"
PATCH = ROOT / "model.patch.yml"
#: 密钥写成环境变量的名字。用固定的名字，DSH 那边只认它。
KEY_ENV = "FEIYU_API_KEY"

#: 没配过的时候就是现在这套（2026-11-26 换的 OpenCode 通道）。
DEFAULT: dict[str, Any] = {
    "provider": "opencode-go",
    "model": "deepseek-v4.1-flash",
    "baseURL": "",
    "apiKey": "",
    "models": [
        {
            "id": "deepseek-v4.1-flash",
            "contextWindow": 262144,
            "maxTokens": 32768,
        }
    ],
}


CREDENTIALS = Path(home("DSH_HOME", ".credentials.yaml"))


def _key_from_credentials() -> str:
    """DSH 的凭据文件里已经有一把现成的 key，别再让人手填一遍。

    2026-11-28 踩的坑：文件里 dashscope 那把排在前面，第一次抓错了一把。
    所以按优先级来：先找 OpenCode 的，再退到其他。
    """
    try:
        lines = CREDENTIALS.read_text("utf-8", errors="replace").splitlines()
    except Exception:  # noqa: BLE001
        return ""
    found: dict[str, str] = {}
    inside = False
    for line in lines:
        if line.strip().startswith("refs:"):
            inside = True
            continue
        if not inside:
            continue
        if line and not line.startswith((" ", "\t")):
            break
        if ":" not in line:
            continue
        name, _, raw = line.partition(":")
        name = name.strip()
        value = raw.strip().strip("'\"")
        if value and name.endswith("_API_KEY"):
            found[name] = value
    for preferred in ("OPENCODE_API_KEY", "FEIYU_API_KEY", "DASHSCOPE_API_KEY", "DEEPSEEK_API_KEY"):
        if found.get(preferred):
            return found[preferred]
    return next(iter(found.values()), "")


def load() -> dict[str, Any]:
    data = dict(DEFAULT)
    try:
        saved = json.loads(CONFIG.read_text("utf-8"))
        if isinstance(saved, dict):
            data.update({key: saved[key] for key in saved if key in DEFAULT})
    except Exception:  # noqa: BLE001
        pass
    if not isinstance(data.get("models"), list) or not data["models"]:
        data["models"] = list(DEFAULT["models"])
    if not str(data.get("apiKey") or "").strip() and not CONFIG.exists():
        # 只在「从来没用面板配过」的时候，把 DSH 里那把现成的 key 认过来。
        # 已经存过文件就尊重文件里的值——他清空就是想清空，不能偷偷填回去。
        inherited = _key_from_credentials()
        if inherited:
            data["apiKey"] = inherited
    return data


def save(**changes: Any) -> dict[str, Any]:
    data = load()
    for key, value in changes.items():
        if key in DEFAULT:
            data[key] = value
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    # 2026-12-06：临时名带 pid+随机串。固定叫 model.tmp 时，面板保存和桥接启动
    # 可能同时写同一个临时文件——轻则一方 replace 抛 FileNotFoundError 被吞掉、
    # 这次 quietly 退回默认模型，重则写出半截 YAML。
    import os as _os
    import uuid as _uuid

    temporary = CONFIG.with_name(f"{CONFIG.name}.{_os.getpid()}.{_uuid.uuid4().hex[:6]}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    temporary.replace(CONFIG)
    prepare()
    return data


def _provider_block(data: dict[str, Any]) -> str:
    provider = str(data.get("provider") or DEFAULT["provider"])
    lines = [
        f"      {provider}:",
        "        displayName: 面板里配的",
        # 官方 DSH 不认自定义 provider 名，必须写明协议，否则初始化报 needs an api
        "        api: openai-completions",
        f"        apiKeyEnv: {KEY_ENV}",
    ]
    base_url = str(data.get("baseURL") or "").strip()
    if base_url:
        lines.append(f"        baseURL: {base_url}")
    lines.append("        models:")
    seen = set()
    for item in data.get("models") or []:
        model_id = str(item.get("id") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        lines.append(f"          - id: {model_id}")
        lines.append(f"            name: {model_id}")
        lines.append(f"            contextWindow: {int(item.get('contextWindow') or 262144)}")
        lines.append(f"            maxTokens: {int(item.get('maxTokens') or 32768)}")
        lines.append("            input:")
        lines.append("              - text")
        lines.append("              - image")
    return "\n".join(lines)


def prepare() -> dict[str, Any]:
    """写覆盖层，返回启动运行时需要的东西。"""
    data = load()
    model = str(data.get("model") or DEFAULT["model"])
    key = str(data.get("apiKey") or "").strip()
    body = (
        "- id: agent-default-model\n"
        '  name: "@deepseek-ai/dsh-agent-default-model"\n'
        "  config:\n"
        f"    provider: {data.get('provider') or DEFAULT['provider']}\n"
        f"    model: {model}\n"
    )
    # 只有「填了自定义地址」才写 provider 段：那种情况 profile 里肯定没有这家。
    # 否则会把 profile 原有的 providers 整段覆盖掉，运行时找不到默认的 dashscope。
    if key and str(data.get("baseURL") or "").strip():
        body += (
            "- id: llm-pi-ai\n"
            '  name: "@deepseek-ai/dsh-llm-pi-ai"\n'
            "  config:\n"
            "    providers:\n"
            f"{_provider_block(data)}\n"
        )
    try:
        PATCH.parent.mkdir(parents=True, exist_ok=True)
        import os as _os
        import uuid as _uuid

        temporary = PATCH.with_name(f"{PATCH.name}.{_os.getpid()}.{_uuid.uuid4().hex[:6]}.tmp")
        temporary.write_text(body, "utf-8")
        temporary.replace(PATCH)
    except Exception:  # noqa: BLE001
        return {"patch": "", "env": {}, "model": model}
    env = {KEY_ENV: key} if key else {}
    return {"patch": str(PATCH), "env": env, "model": model}


def prepare_test(values: dict[str, Any]) -> dict[str, Any]:
    """用还没保存的那套值临时生成一份覆盖层，给面板的「测试」按钮用。

    不动 data/model.json，也不动正在用的 model.patch.yml——测坏了什么都不影响。
    """
    probe = dict(DEFAULT)
    probe.update({key: values[key] for key in values if key in DEFAULT})
    if not isinstance(probe.get("models"), list) or not probe["models"]:
        probe["models"] = [{"id": probe["model"], "contextWindow": 262144, "maxTokens": 32768}]
    else:
        ids = {str(item.get("id")) for item in probe["models"]}
        if probe["model"] not in ids:
            probe["models"] = list(probe["models"]) + [
                {"id": probe["model"], "contextWindow": 262144, "maxTokens": 32768}
            ]

    path = ROOT / "model.test.patch.yml"
    body = (
        "- id: agent-default-model\n"
        '  name: "@deepseek-ai/dsh-agent-default-model"\n'
        "  config:\n"
        f"    provider: {probe.get('provider') or DEFAULT['provider']}\n"
        f"    model: {probe.get('model') or DEFAULT['model']}\n"
    )
    probe_key = str(probe.get("apiKey") or "").strip()
    if probe_key and str(probe.get("baseURL") or "").strip():
        body += (
            "- id: llm-pi-ai\n"
            '  name: "@deepseek-ai/dsh-llm-pi-ai"\n'
            "  config:\n"
            "    providers:\n"
            f"{_provider_block(probe)}\n"
        )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, "utf-8")
    except Exception:  # noqa: BLE001
        return {"patch": "", "env": {}}
    key = str(probe.get("apiKey") or "").strip()
    return {"patch": str(path), "env": {KEY_ENV: key} if key else {}}


def context_window(model: str | None = None, default: int = 262144) -> int:
    """这个模型实测/声明的上下文窗口。没量过就返回默认值。"""
    data = load()
    wanted = str(model or data.get("model") or "")
    for item in data.get("models") or []:
        if str(item.get("id") or "") == wanted:
            try:
                value = int(item.get("contextWindow") or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                return value
            break
    return default


def set_context_window(model: str, window: int) -> None:
    """把实测出来的窗口写进那个模型条目（没有就新建一条）。"""
    data = load()
    window = int(window)
    if window <= 0:
        return
    models = list(data.get("models") or [])
    for item in models:
        if str(item.get("id") or "") == model:
            item["contextWindow"] = window
            break
    else:
        models.append(
            {"id": model, "contextWindow": window, "maxTokens": data.get("maxTokens") or 32768}
        )
    save(models=models)


def model_prices(model: str | None = None) -> dict[str, float] | None:
    """这个模型单独配的价格（美元/百万 token）。没配就返回 None。"""
    data = load()
    wanted = str(model or data.get("model") or "")
    for item in data.get("models") or []:
        if str(item.get("id") or "") != wanted:
            continue
        prices = item.get("prices")
        if not isinstance(prices, dict):
            return None
        try:
            hit = float(prices.get("hit") or 0)
            miss = float(prices.get("miss") or 0)
            out = float(prices.get("out") or 0)
        except (TypeError, ValueError):
            return None
        if miss <= 0:
            return None
        result = {"hit": hit, "miss": miss, "out": out}
        try:
            offpeak = float(prices.get("offpeak") or 0)
        except (TypeError, ValueError):
            offpeak = 0
        if 0 < offpeak <= 1:
            result["offpeak"] = offpeak
        return result
    return None


def set_model_prices(model: str, prices: dict[str, float]) -> None:
    """给某个模型记一组价格。写进 models 里那一条。"""
    data = load()
    models = list(data.get("models") or [])
    for item in models:
        if str(item.get("id") or "") == model:
            item["prices"] = dict(prices)
            break
    else:
        models.append({"id": model, "prices": dict(prices)})
    save(models=models)


def describe() -> str:
    data = load()
    key = str(data.get("apiKey") or "")
    masked = f"{key[:7]}…{key[-4:]}" if len(key) > 12 else ("（没填）" if not key else "…")
    return (
        f"{data.get('provider')} / {data.get('model')}\n"
        f"地址：{data.get('baseURL') or '（默认）'}\n"
        f"密钥：{masked}"
    )
