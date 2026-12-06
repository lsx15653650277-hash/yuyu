"""拿模型列表：能拉就拉，拉不到就退到配置文件里写过的那些。

两条路：
  1. **接口拉取**：`GET {baseURL}/models`（OpenAI 兼容的几乎都支持）。
     需要「接口地址」；没填就按服务商名去查内置的常见地址。
  2. **读配置**：服务商是 DSH 内置、又没有公开地址的（比如 opencode-go），
     就去 profile 的 cordis.patch.yml 里把它声明过的模型名抄出来。
     这不是「猜」，是那份配置本来就写着。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .home import HOME

#: 去哪几个 profile 里找「已经声明过的模型」。sdk 是她自己那条，desktop 是面板那条，
#: 两边声明过的都算数（用户自己改过哪份都能读到）。
PROFILE_PATCHES = [
    # 2026-12-06 开源：路径改由 home() 推导
    HOME / "DSH_HOME" / "profiles" / "sdk" / "cordis.patch.yml",
    # 2026-12-06 开源：路径改由 home() 推导
    HOME / "DSH_HOME" / "profiles" / "desktop" / "cordis.patch.yml",
]

#: 常见服务商的 OpenAI 兼容地址。只收录能确认的，猜不出来就让人自己填。
KNOWN_BASE: dict[str, str] = {
    "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "deepseek-official": "https://api.deepseek.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "siliconflow": "https://api.siliconflow.cn/v1",
}


def base_for(provider: str, base_url: str = "") -> str:
    explicit = str(base_url or "").strip().rstrip("/")
    if explicit:
        return explicit
    return KNOWN_BASE.get(str(provider or "").strip().lower(), "")


def fetch(base_url: str, api_key: str, timeout: float = 12.0) -> tuple[list[str], str]:
    """问这个接口有哪些模型。返回 (模型 id 列表, 出错说明)。"""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return [], "没有接口地址"
    url = base + "/models"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:160]
        return [], f"{exc.code}：{detail}"
    except Exception as exc:  # noqa: BLE001
        return [], f"{type(exc).__name__}: {exc}"

    items = payload.get("data") if isinstance(payload, dict) else payload
    models: list[str] = []
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                model_id = item.get("id") or item.get("model") or item.get("name")
            else:
                model_id = item
            if model_id:
                models.append(str(model_id))
    models = sorted({item.strip() for item in models if item.strip()})
    if not models:
        return [], "接口回了，但里面没有模型名"
    return models, ""


def from_profile(provider: str) -> list[str]:
    """从 profile 的覆盖层里，把某个服务商声明过的模型名抄出来。

    用真 YAML 解析，别用行匹配——第一版拿正则扫，把 `- id: agent-default-model`
    也当成模型名抄进来了（2026-11-28 的教训）。
    """
    provider = str(provider or "").strip()
    if not provider:
        return []
    models: list[str] = []
    for patch in PROFILE_PATCHES:
        for found in _models_in(patch, provider):
            if found not in models:
                models.append(found)
    return models


def _models_in(patch: Path, provider: str) -> list[str]:
    if not patch.exists():
        return []
    try:
        import yaml

        data = yaml.safe_load(patch.read_text("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(data, list):
        return []
    models: list[str] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        config = entry.get("config")
        if not isinstance(config, dict):
            continue
        providers = config.get("providers")
        if not isinstance(providers, dict):
            continue
        block = providers.get(provider)
        if not isinstance(block, dict):
            continue
        for item in block.get("models") or []:
            if isinstance(item, dict):
                model_id = item.get("id") or item.get("name")
            else:
                model_id = item
            if model_id and str(model_id) not in models:
                models.append(str(model_id))
    return models


def list_models(provider: str, base_url: str, api_key: str) -> tuple[list[str], str]:
    """先试接口，不行再退到配置。返回 (模型列表, 说明)。"""
    base = base_for(provider, base_url)
    if base:
        models, error = fetch(base, api_key)
        if models:
            return models, f"从 {base} 拿到 {len(models)} 个"
        fallback = from_profile(provider)
        if fallback:
            return fallback, f"接口没给（{error}），退回配置里写着的 {len(fallback)} 个"
        return [], error
    fallback = from_profile(provider)
    if fallback:
        return fallback, f"这个服务商没有公开地址，用配置里写着的 {len(fallback)} 个"
    return [], "没有接口地址，配置里也没写过这个服务商的模型"
