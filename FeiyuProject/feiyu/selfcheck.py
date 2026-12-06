"""开机自检：她现在**到底**有哪些工具。

为什么要有这件事：2026-11-19，插件里一处参数写法不合规，宿主抛了一次异常，
把那个插件的 13 个工具全丢了。她连着几个小时跟主人说「我没有表情包的工具」，
日志里只有一行 throw——没人知道它其实装上了、只是没挂上。

所以规矩是：**插件声明了什么**（declared）和**宿主真的挂上了什么**（actual）
必须对得上；对不上就在开机时喊出来，别等她撞上。

代价：一次探测要跑一轮模型（新会话，不背她的历史，几百 token）。所以结果缓存
12 小时，并跟着插件目录的修改时间失效——平时开机不会重复花这个钱。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from .home import home

def _probe_session(fingerprint: str = "") -> str:
    """每次探测用一个当天的新会话，外加插件指纹。

    为什么要换：会话会把「挂上了哪些工具」跟着一起存下来。老会话（tools-probe）
    是 2026-11-20 12:58 建的，后来插件挂载状态变了，它却还按老样子报——
    实测它只认得一个 echo，于是开机自检误报「21 个工具只挂上 1 个」。
    2026-11-21 又栽了一次：新插件是当天下午装的，按天换名的会话还是上午那个，
    于是五个 context_* 工具明明挂上了，自检却说全丢了。

    所以指纹要跟着插件文件的修改时间走，而不是只跟着日期走。
    """
    stamp = time.strftime("%Y%m%d")
    suffix = f"-{fingerprint[:6]}" if fingerprint else ""
    return f"tools-probe-{stamp}{suffix}"


PROBE_SESSION = _probe_session()
PROBE_PROMPT = (
    "只做一件事：把你现在能调用的工具名字全部列出来，一行一个，"
    "不要编号、不要解释、不要标点。"
)
CACHE_HOURS = 12.0
NAME_RE = re.compile(r'defineTool\(\s*\{[\s\S]{0,200}?name:\s*"([a-z][a-z0-9_]*)"')
TOOL_LINE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def plugin_files(plugin_dir: str | Path) -> list[Path]:
    """每个插件包的入口文件（只要 index.js，够用）。"""
    root = Path(plugin_dir)
    if not root.exists():
        return []
    return sorted(p for p in root.glob("*/index.js") if p.is_file())


def declared_tools(plugin_dir: str | Path) -> list[str]:
    """插件源码里声明了哪些工具。读不懂的包直接跳过，不吵。"""
    found: set[str] = set()
    for path in plugin_files(plugin_dir):
        try:
            text = path.read_text("utf-8", errors="replace")
        except OSError:
            continue
        found.update(NAME_RE.findall(text))
    return sorted(found)


def _newest_mtime(plugin_dir: str | Path) -> float:
    newest = 0.0
    for path in plugin_files(plugin_dir):
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
    return newest


def parse_tools(reply: str) -> list[str]:
    """从她（或探测器）啰嗦的回答里挑出工具名。"""
    names: set[str] = set()
    for raw in (reply or "").splitlines():
        line = raw.strip().strip("-*`.,:：、 ")
        if not line:
            continue
        # 一行里写了多个的，按分隔符拆开再挑
        for piece in re.split(r"[\s,，、]+", line):
            piece = piece.strip("`.,:：()（）[]")
            if TOOL_LINE_RE.match(piece):
                names.add(piece)
    return sorted(names)


def load_cache(path: str | Path) -> dict[str, Any]:
    try:
        return json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def save_cache(path: str | Path, data: dict[str, Any]) -> None:
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    except OSError:
        pass


def _cache_fresh(cache: dict[str, Any], plugin_dir: str | Path) -> bool:
    if not cache.get("actual"):
        return False
    # 缓存本身可能是坏探针留下的（实测存过一个只认 echo 的）：一个对不上就别信
    declared_cached = set(cache.get("declared") or [])
    if declared_cached and not (set(cache.get("actual") or []) & declared_cached):
        return False
    try:
        checked = float(cache.get("checked_at") or 0)
    except (TypeError, ValueError):
        return False
    if time.time() - checked > CACHE_HOURS * 3600:
        return False
    return _newest_mtime(plugin_dir) <= float(cache.get("plugin_mtime") or 0) + 0.5


def tools_from_session_file(session_file: str | Path) -> list[str]:
    """从会话文件里最后一次 request/header 读出**真实挂上的工具表**。

    2026-12-06：别再问模型了。原先的探针是「让她把工具名念一遍」——模型会漏、
    会按印象写，今天就把 13 个明明挂着的工具报成「丢了」，还给主人发了一条假警报。
    会话日志里每一轮都带着 request/header，里面就是宿主真正塞给模型的 tools 数组，
    这是唯一权威的答案，而且不花一分钱。
    """
    try:
        import zstandard as zstd
    except Exception:  # noqa: BLE001
        return []
    path = Path(session_file)
    if not path.exists():
        return []
    try:
        with path.open("rb") as handle:
            raw = zstd.ZstdDecompressor().stream_reader(handle).read()
    except Exception:  # noqa: BLE001
        return []
    names: list[str] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if row.get("type") != "request/header":
            continue
        tools = ((row.get("data") or {}).get("header") or {}).get("tools") or []
        found = [str(item.get("name") or "") for item in tools if isinstance(item, dict)]
        found = [name for name in found if name]
        if found:
            names = found  # 取最后一条：工具表变了以最新的为准
    return sorted(set(names))


def check(
    run: Callable[[str, str], str],
    plugin_dir: str | Path,
    cache_path: str | Path,
    force: bool = False,
    actual_tools: list[str] | None = None,
) -> dict[str, Any]:
    """对一遍「声明 vs 实际」。

    run(session_id, text) -> reply：传进来的探测手段（真跑时是 Runtime.run，
    测试里是假的，这样这个模块不用起模型也能测）。
    actual_tools：调用方直接把**权威工具表**递进来（见 tools_from_session_file）。
    给了就不再问模型——省一次调用，也不会再被模型的记性误导。
    """
    cache = load_cache(cache_path)
    if not force and _cache_fresh(cache, plugin_dir):
        return cache

    declared = declared_tools(plugin_dir)
    if actual_tools:
        actual = sorted(set(str(name) for name in actual_tools if str(name).strip()))
        error = ""
        reply = ""
    else:
        # 会话名跟着插件指纹走：插件一改就换新会话，免得老会话按它建的时候的工具表报
        fingerprint = hashlib.sha1(str(int(_newest_mtime(plugin_dir))).encode("utf-8")).hexdigest()
        session = _probe_session(fingerprint)
        reply = ""
        try:
            reply = run(session, PROBE_PROMPT)
            actual = parse_tools(reply)
            error = ""
        except Exception as exc:  # noqa: BLE001
            # 探不出来不算「工具丢了」——别拿一次失败的探测去报警
            actual = []
            error = f"{type(exc).__name__}: {exc}"

    # 探针本身可能坏掉：回话里一个插件工具名都没有（实测有过只报 echo 的），
    # 那就说明这次「看错了环境」，不是插件真丢了。宁可不下结论，也不能拿它报警。
    if actual and declared and not (set(actual) & set(declared)):
        error = f"探针回话和插件声明的工具一个都对不上（回话前 60 字：{reply[:60]!r}）"
        actual = []

    missing = [name for name in declared if actual and name not in actual]
    info = {
        "checked_at": time.time(),
        "plugin_mtime": _newest_mtime(plugin_dir),
        "declared": declared,
        "actual": actual,
        "missing": missing,
        "inconclusive": bool(error),
        "error": error,
    }
    if actual and not error:
        save_cache(cache_path, info)
    return info


# 2026-12-06 开源：路径改由 home() 推导
def brief_for_her(info: dict[str, Any], skill_dir: str = str(home("skills"))) -> str:
    """开机第一轮告诉她的一句话：你现在有这些工具，说明书在哪。"""
    actual = info.get("actual") or []
    if not actual:
        return ""
    missing = info.get("missing") or []
    parts = [
        "（开机时查过一遍：我现在真的能用的工具是这些——"
        + "、".join(actual)
        + f"。说明书写在 {skill_dir}，哪条拿不准就去读那个文件；别凭印象说自己没有某个工具。）"
    ]
    if missing:
        parts.append(
            "（有装上了但没挂上的："
            + "、".join(missing)
            + "——这些现在用不了，别硬试，也别跟主人说我有。）"
        )
    return "".join(parts)


def alarm_for_owner(info: dict[str, Any]) -> str:
    """给主人看的一句（只在真出问题时才发）。"""
    missing = info.get("missing") or []
    if not missing:
        return ""
    return (
        f"（开机自检：插件声明了 {len(info.get('declared') or [])} 个工具，"
        f"实际只挂上 {len(info.get('actual') or [])} 个；缺的是："
        + "、".join(missing)
        + "。多半是插件加载时报错被整包丢了，看 logs\\feiyu-diary.log。）"
    )


def notice_for_her(info: dict[str, Any]) -> str:
    """她那份：工具没挂上时，也得让她自己知道，别等她撞上去才发现。

    贴在下一轮话的尾巴上，一次就够（跟开机自检那句话一起走）。
    """
    missing = info.get("missing") or []
    if not missing:
        return ""
    return (
        f"（开机发现这几个工具没挂上：{'、'.join(missing)}。"
        "这会儿别用它们，用了会失败；等主人修好再说。）"
    )