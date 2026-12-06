"""鱼的常驻骨架：收 → 排队 → 串行处理 → 发。

这一版不接模型也能跑（echo 模式），目的只有一个：把可靠性做对。

三条保证：
  1. 消息先落盘再处理——进程被杀，重启后接着处理，不丢；
  2. 同一条消息只处理一次——重复投递靠 msg_id 去重；
  3. 回复先入发件箱再发——发送失败会重试，不会重复说话。

并发模型：
  每个聊天对象一个 worker（同会话串行，不同会话可并行），
  但真正调用模型时由 Runtime 内部那把锁串起来——低频场景下，
  正确性比并发吞吐重要得多。
"""

from __future__ import annotations

INTERJECT_AFTER_SECONDS = 45.0
# 两小时没动静就叫她一次：防「她自己把间隔设太长、整天没人叫」的兜底
IDLE_NUDGE_SECONDS = 2 * 3600

from .home import home, project

import hashlib
import glob
import json
import queue
import re
import sys
import threading
import os
import time
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path

from .runtime import EmptyReply, Runtime, RuntimeTransportError
from .power import DEFAULT_PATH as DEFAULT_POWER_FILE
from .power import PowerStore
from .store import DEFAULT_DB, STATUS_ASLEEP, STATUS_DONE, STATUS_PENDING, Store
from .textfmt import for_wechat
from .awake import KeepAwake
from .watching import Watching
from .context_keeper import ContextKeeper
from .desk_port import DeskPort
from . import media_store as _media
from . import sticker_lib as _stickers_lib
from . import filelib as _filelib
from . import bootlog as _bootlog
from . import vitality as _vitality
from . import status_text as _status_text
from . import diary_nudge as _diary_nudge
from . import logkeep as _logkeep
from . import hotlist as _hotlist
from . import stickers as _stickers
from . import wallet as _wallet
from . import selfcheck
from .contacts import Contacts

# 终端里看的是这个：带时间、带方向，一行一件事。
# flush 是必须的——GUI 用管道收 stdout，不 flush 就看不到实时输出。
def note(tag: str, message: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    print(f"[{stamp}] {tag} {message}", flush=True)


def _wan(tokens: int) -> str:
    """把 token 数写成「1.2 亿 / 320 万」这种一眼看得懂的样子。"""
    try:
        value = int(tokens)
    except Exception:  # noqa: BLE001
        return "?"
    if value >= 100_000_000:
        return f"{value / 100_000_000:.2f} 亿"
    if value >= 10_000:
        return f"{value / 10_000:.0f} 万"
    return str(value)


def clip(text: str, limit: int = 40) -> str:
    """截一段给人看的短句（日志用）。"""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def split_lines(text: str, limit: int = 4) -> list[str]:
    """她换行写的就是一条一条的消息。

    为什么改成拆行而不是让她调两次 say_to（2026-11-22）：那套有两个出口，
    她经常同一段话既用工具发了、又当正常回复发一遍，对方连收两次。
    现在只有一个出口——她怎么写，就按行拆出去。

    超过 limit 行的部分不再单发，全部并进最后一条：宁可挤一点，不能丢话。
    """
    lines = [line.strip() for line in str(text or "").splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return []
    if len(lines) <= limit:
        return lines
    head = lines[: limit - 1]
    head.append("\n".join(lines[limit - 1 :]))
    return head


# ---------- 她的话到哪里为止 ----------
#
# 2026-11-30：模型有两轮没在话尾停住，顺着往下把「下一轮」也写了出来：先是正文，
# 接着一行 `user（……）`，然后把整段提示词原样复述一遍，再写英文思考。
# 这些字被当成正文发进了微信（插件只是忠实记录，没做错什么）。
#
# 判据只认桥接自己拼进去的字——角色标签、提示词的开头。不猜语气、不看长度，
# 所以她正常说话碰不到；真碰上了就从那里断，断点前面的正文照发。

_ECHO = re.compile(
    # 角色标签：整行就是它、后面跟冒号、跟括号，或者直接接中文（模型常写成 `user那我不客气了`）。
    # 后面跟空格再接英文的不算——那句可能是她自己在说英文。
    r"(?m)^[ \t]*(?:user|assistant|system|human)(?=[ \t]*$|[ \t]*[:：]|[ \t]*（|[\u4e00-\u9fff])"
    r"|（(?:来自主人|主人的私聊|我记得的几条|他连着发了|上下文|只说我要说)"
)

#: 钉在提示最末尾的一句：说完就停。和 speech_only 是一对，一起改。
SAY_ONLY = "（只说我要说的话本身。别复述上面的提示，别写 user / assistant 这种标签。）"


def speech_only(text: str) -> str:
    """只留下她真说的那一段：碰到提示词回显就断开。"""
    body = str(text or "")
    hit = _ECHO.search(body)
    return (body[: hit.start()] if hit else body).strip()


# 面板的黑屏盖着的时候，靠这个文件知道「她正在干活」——干活时把盖揭掉，
# 干完过十来秒再盖上，免得屏幕一直闪。
SCREEN_BUSY_FILE = project("data", "screen", "busy.json")


def mark_screen_busy() -> None:
    """告诉面板：现在要动屏幕了（收消息、截图、发消息）。面板会先把黑盖揭开。"""
    try:
        path = Path(SCREEN_BUSY_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(int(time.time() * 1000)), "utf-8")
    except Exception:  # noqa: BLE001
        pass


# ---------- 发图 / 媒体清理的几个纯函数（抽出来是为了能测） ----------

MEDIA_ROOT = project("media")
MEDIA_KEEP_SECONDS = 3 * 24 * 3600
_IMG_MARK = re.compile(r"\[\[img:(.+?)\]\]")


def send_image_enabled() -> bool:
    """发图开关，默认开（路径有越界检查，开着才方便她真的用起来）。

    要关就用 FEIYU_SEND_IMAGE=0，关着的时候 [[img:...]] 只摘掉、不发。
    """
    raw = os.environ.get("FEIYU_SEND_IMAGE", "").strip().lower()
    if not raw:
        return True
    return raw not in {"0", "off", "false", "no"}


def parse_image_marker(text: str) -> tuple[str, str | None]:
    """把回复里的 [[img:相对路径]] 摘出来。

    返回（去掉标记的正文, 相对路径 or None）。标记本身永远不发给对方——
    就算开关关着，也不能让她把 [[img:xxx]] 这种字面漏进微信。
    """
    body = str(text or "")
    match = _IMG_MARK.search(body)
    relative = match.group(1).strip() if match else None
    cleaned = _IMG_MARK.sub("", body).strip()
    return cleaned, relative


def resolve_media_path(relative: str, root: str | None = None) -> str | None:
    """相对路径 → 绝对路径。越界（`..`、绝对路径、别的盘）或不是文件就 None。"""
    try:
        base = os.path.realpath(root or MEDIA_ROOT)
        target = os.path.realpath(os.path.join(base, str(relative or "")))
        if os.path.commonpath([base, target]) != base:
            return None
        if target == base or not os.path.isfile(target):
            return None
        return target
    except Exception:
        return None


def stale_media(files, now: float, keep_seconds: float = MEDIA_KEEP_SECONDS) -> list[str]:
    """挑出该删的：超过保留期、且确实是文件。纯函数，不删任何东西。"""
    doomed: list[str] = []
    for item in files:
        try:
            if not os.path.isfile(item):
                continue
            if now - os.path.getmtime(item) > keep_seconds:
                doomed.append(item)
        except OSError:
            continue
    return doomed


# 她自己的频率写在这里。注意：BridgeConfig 是 slots dataclass，
# 类属性拿到的是槽描述符而不是默认值，所以路径必须单独抽成常量给 argparse 用。
DEFAULT_AWAKE_FILE = project("data", "awake.json")
DIALOGUE_DIR = project("logs")
DEFAULT_MANUAL_OUTBOX = project("data", "outbox_manual.jsonl")
#: 每次开机记一笔，她醒来时要说得清「这房子多久没通电了」
BOOT_FILE = project("data", "boot.json")
#: 她自己没定的时候，下一次醒来排多久（分钟）。主人 2026-12-01 定：150。
DEFAULT_WAKE_MINUTES = 150.0

# 她绝不会说的东西。出现任何一个，就说明她的历史里混进了别人的话。
# 只用「编码 agent 才有」的特征：代码围栏、工具参数、自称编码 agent。
AGENT_MARKERS = ("```", "sandbox_permissions", "ask_user_question", "作为编码")

# 她「这次不接」的暗号。用方括号包着，正常说话不会撞上；
# 她在群里没话可说、或者那条根本不值得答，只输出这个，桥接一个字都不发。
SILENT_MARKER = "[[不看]]"
# 她说「这些我全要看」，桥接就把积压原文一条不落地摊开再来一轮。
FULL_MARKER = "[[看全部]]"
# 只看某一个聊天：[[看 车+干=轩]]
VIEW_ONE_RE = re.compile(r"\[\[看[：: ]?([^\[\]]+)\]\]")
# 她要引用哪句话：[[引用 研究生]] ← 按这几个字去这段对话里找原话
QUOTE_RE = re.compile(r"\[\[引用[：: ]?([^\[\]]{1,60})\]\]")
# 她报自己的心情：[[心情 6]] ← 0-10。只拿来算精力，不往对话里放情绪提示。
MOOD_RE = re.compile(r"\[\[心情[：:]?\s*([0-9]+(?:\.[0-9])?)\]\]")


@dataclass(slots=True)
class BridgeConfig:
    poll_interval: float = 0.5
    sender_interval: float = 0.2
    manager_interval: float = 0.2
    max_attempts: int = 3
    log: bool = True
    log_dir: str = str(project("logs"))
    # 每轮真正发给 DeepSeek 的完整提问，一行一条（给面板的「提问」窗读）
    live_turn_file: str = str(project("data", "live", "turns.jsonl"))
    # 图片/表情包的地盘：收到的图归档到 media/saved，表情包放 media/stickers
    media_root: str = MEDIA_ROOT
    # 她自己报的心情（0-10）：只喂给精力，不进任何对话提示（见 feiyu/vitality.py）
    mood_file: str = str(project("data", "mood_report.json"))
    # 她自己的日记本（一天一个 md）：只读，用来提醒哪天还空着
    diary_dir: str = str(home("serene", "state", "diary"))
    # ---- 主动性 ----
    # 只剩一个总开关：主人在面板上打不打这个勾。
    # 多久醒一次由她自己定（awake.json），代码不设上限、不设安静期、不设每日次数。
    proactive: bool = False
    awake_file: str = DEFAULT_AWAKE_FILE
    # 电源开关：主人口令让她睡/醒。口令在 ingest 阶段解析，永不进模型。
    power_file: str = str(DEFAULT_POWER_FILE)
    # 她自己临时说一句时，工具把话写进这个文件，发送循环看见就发。
    # 为什么走文件：工具是 node，写不了 sqlite；而发只留一个口子，网关才拦得住。
    manual_outbox_file: str = str(DEFAULT_MANUAL_OUTBOX)
    # 每条消息都提醒她重看一眼人格卡和情绪。
    # 为什么必须每条：人格卡是 serene_context 这个工具的输出，一旦落进会话历史
    # 就固定不动了——改 personas/*.json 对已存在的会话不生效，她会一直照着
    # 几天前那份旧文本说话。让她每次都重新取，历史里的旧版本自然被新版本盖住。
    state_hint: bool = True

    # ---- 开机自检：插件说它有 N 个工具，宿主真挂上了几个 ----
    # 为什么要有：2026-11-19 插件里一处参数写法不合规，宿主把整包工具丢了，
    # 她连着几个小时跟主人说「我没有表情包的工具」，而日志里只有一行 throw。
    # 声明和实际必须对得上，对不上要在开机时喊出来，不能等她撞上。
    plugin_dir: str = str(Path(__file__).resolve().parent.parent / "plugins")
    tools_cache_file: str = str(project("data", "tools_now.json"))

    # 一个她，还是一堆她？
    #   开（默认）：所有聊天共用一个会话——群里说的、私聊说的，她都记得，
    #     因为她过的是一条线的生活，不是每个窗口一个分身。
    #     代价：她在群里可能带出私聊里的内容，只能靠「群里在场的人都看得见」这个事实
    #     让她自己判断什么该说什么不该说。
    #   关：每个聊天一个独立会话（原来的行为，各说各的，互相不知道）。
    shared_session: bool = True
    # 一次最多把几条积压合成一次回复；他连发时不要逐条追着答
    batch_limit: int = 20
    # 积压超过这么多条，就不再一条条追，改成「一眼扫过去」：
    # 前面沉下去的按人归并成计数，只带最新几条原文，一次看完，回不回她定。
    digest_over: int = 15
    # 扫的时候原文带最新几条
    digest_keep: int = 12
    # 一次最多吞多少条（防一觉醒来几百条把一次调用撑爆）
    digest_max: int = 200
    # 领到消息后先等这么久，把「还在打字的」一起收进来（秒）。0 = 不等
    burst_wait: float = 1.2
    # 她刚回完这一轮、他还在接着发：等这么久再开口，让这些话攒成一批（秒）。
    # 不这么做的话，他连发五句就是五次模型调用、五次回复——贵，而且像在逐条打卡。
    # 只在「刚回过这个聊天」之后才等（见 just_talked_window），安静的聊天不受影响。
    coalesce_wait: float = 3.0
    # 上一次回完这个聊天，多久之内还算「刚回过」（秒）
    just_talked_window: float = 30.0
    # 面板读这个文件显示「正在回话」：她这轮在回谁、几条
    busy_file: str = str(project("data", "busy.json"))
    # 本机权威名单：id → 名字。窗口上读到的名字只在名单里查不到时才用。
    contacts_file: str = str(project("data", "contacts.json"))
    # 通讯录变了多久才发现（秒）。微信自己的库在 wechatauto_db 里，这里只是照抄。
    contacts_refresh: float = 240.0
    # 群里回话要不要引用她那句：群里人多，不引用就看不出在答谁。
    # 引用走的是「右键→引用」那条界面路径，比普通发送脆，失败会自动退回普通发送。
    quote_in_group: bool = True
    # 群里隔多久才自动引用（分钟）：他滑上去不知道我在答谁时才引，
    # 刚说完的话不引——否则群里看着像把话又说了一遍。
    quote_auto_after_min: int = 5
    # 长期记忆库：Engrava 存在本机，Node 那边的工具通过回环端口来读写。
    # 只开在 127.0.0.1，第一行必须是 token。0 = 不开（她就没法记事）
    memory_port: int = 52001
    memory_dir: str = str(project("data", "memory"))
    # 遗忘是系统波动，不是她能调的旋钮：她自己没有开关，也没有阈值可改。
    memory_forget: bool = True
    memory_forget_hours: float = 24.0
    # 她的收件选择 / 「她没看时收到了什么」的统计，都在她自己的目录下
    watch_file: str = str(home("serene", "state", "watching.json"))
    missed_file: str = str(home("serene", "state", "missed.json"))


def is_silent(reply_text: str) -> bool:
    """她这次是不是选择不接。

    空回复算不接；只输出暗号（外加几个标点/括号）也算不接。
    暗号旁边还有正经话，就算正经话，照发。
    """
    plain = (reply_text or "").strip()
    if not plain:
        return True
    # 主动那条路以前就有的老说法，一并认
    if plain.strip("（）()[]【】 　") in {"安静", "安静。", "安静！", "不想说", "没什么可说的"}:
        return True
    rest = plain.replace(SILENT_MARKER, "")
    rest = "".join(ch for ch in rest if ch not in " \t\r\n（）()【】[]{}。，,.!！?？~～…—")
    return rest == ""


def _addressed_to_her(message, owner_id: str = "") -> bool:
    """这条是不是冲着她来的：有人 @ 人、引用了她自己说过的话、或者就是主人说的。

    这类消息不许被「沉下去」吃掉——哪怕它排在很前面，也得原样送到她眼前。
    """
    text = str(getattr(message, "text", "") or "")
    if "@" in text:
        return True
    if getattr(message, "quote_mine", False):
        return True
    if owner_id and str(getattr(message, "sender_id", "") or "") == str(owner_id):
        return True
    return False


def is_full_request(reply_text: str) -> bool:
    """她是不是要求「把积压原文全摊开」。"""
    plain = (reply_text or "").strip()
    if not plain or FULL_MARKER not in plain:
        return False
    rest = plain.replace(FULL_MARKER, "")
    rest = "".join(ch for ch in rest if ch not in " \t\r\n（）()【】[]{}。，,.!！?？~～…—")
    return rest == ""


def parse_view_request(reply_text: str) -> tuple[str, str] | None:
    """她想先看哪些：('all', '') 全部，('one', '群名/人名') 某一个聊天，None 没提。

    两个暗号：
        [[看全部]]          所有聊天攒下的都摊开
        [[看 车+干=轩]]      只看这一个（群名、人名、chat_id 都行）
    """
    plain = (reply_text or "").strip()
    if not plain:
        return None
    if is_full_request(plain):
        return ("all", "")
    for match in VIEW_ONE_RE.finditer(plain):
        keyword = match.group(1).strip()
        if not keyword:
            continue
        if keyword in {"全", "全部", "所有"}:
            return ("all", "")
        return ("one", keyword)
    return None


def is_view_request(reply_text: str) -> bool:
    return parse_view_request(reply_text) is not None


def view_prompt(groups, where: str, note: str = "", limit: int = 300) -> str:
    """把「她想看的那些聊天」摊开：按聊天分组，组内按时间顺序。

    groups: [(显示名, [消息, ...]), ...]
    """
    total = sum(len(messages) for _, messages in groups)
    lines = [
        f"（{where}：我要看的都在这儿了，{len(groups)} 个聊天、一共 {total} 条，"
        f"按聊天分组、组内按时间顺序。回哪条、先回哪条我自己定，不用按顺序；"
        f"只想接一句就只接一句，不想接就只输出 {SILENT_MARKER}。{note}）"
    ]
    shown = 0
    for name, messages in groups:
        lines.append(f"\n【{name}】{len(messages)} 条")
        for message in messages:
            if shown >= limit:
                lines.append("（到这儿就够了，剩下的下次再看。）")
                return "\n".join(lines)
            who = message.sender_name or message.sender_id or "某人"
            body = message.text or ""
            if getattr(message, "quote_text", ""):
                body = f"（引用了「{message.quote_text}」）{body}"
            lines.append(f"{shown + 1}. {who}：{body}")
            shown += 1
    return "\n".join(lines)


def backlog_prompt(
    texts, where: str, keep: int = 12, chat_type: str = "group", owner_id: str = ""
) -> str:
    """消息攒得多了，给她一眼扫过去的版本，而不是一条条追着答。

    为什么不能只塞原文：一觉醒来一百多条，全塞进去既贵又会把她拖成「逐条回」；
    但只给摘要又不行——最新那几条往往才是要接的话。
    所以：前面沉下去的按人归并成计数（谁说了多少条），只带最新 keep 条原文，
    顺序照旧、最后一条最新，再明说一句「回不回你定」。

    两条不能省：
    - **有人点名找她的**（@ 她、引用她的话）即使落在「沉下去」那段，也要原文捞出来；
    - **私聊**不按群里的规矩裁：他一句一句说的话，本来就该全看见。
    """
    texts = list(texts)
    total = len(texts)
    if chat_type == "private":
        keep = max(keep, min(total, 60))
    head = texts[:-keep] if total > keep else []
    tail = texts[-keep:] if total > keep else texts

    # 沉下去那段里点名找她的，捞出来原文保留（用 id 认，免得两条一样的话被一起吞掉）
    summoned = [message for message in head if _addressed_to_her(message, owner_id)]
    summoned_ids = {id(message) for message in summoned}
    rest_head = [message for message in head if id(message) not in summoned_ids]

    lines: list[str] = []
    if rest_head or head:
        counts: dict[str, int] = {}
        for message in rest_head:
            name = message.sender_name or message.sender_id or "某人"
            counts[name] = counts.get(name, 0) + 1
        top = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:6]
        who = "、".join(f"{name} {count} 条" for name, count in top)
        if len(counts) > 6:
            who += f"、另 {len(counts) - 6} 人"
        oclock = ""
        stamp = getattr(head[-1], "at", 0)
        if stamp:
            import datetime as _dt

            oclock = _dt.datetime.fromtimestamp(stamp / 1000).strftime("%H:%M")
        parts = [f"（{where}。我不在的时候攒了 {total} 条。"]
        if rest_head:
            parts.append(
                f"前面 {len(rest_head)} 条已经沉下去了"
                f"（{who}{f'，到 {oclock} 为止' if oclock else ''}）；"
            )
        if summoned:
            parts.append(f"其中 {len(summoned)} 条是冲着我的，原文给我挑出来了；")
        parts.append(f"下面是最近 {len(tail)} 条原文，按时间顺序，最后一条最新。）")
        lines.append("".join(parts))
    else:
        lines.append(
            f"（{where}。攒了 {total} 条，现在一起给我看，按时间顺序，最后一条最新。"
            f"不用逐条答，捡我在意的说就行。）"
        )

    if summoned:
        picked = summoned[:20]
        block = [f"点名找我/接我的话（{len(summoned)} 条）:"]
        for message in picked:
            who = message.sender_name or message.sender_id or "某人"
            block.append(f"· {who}：{message.text or ''}")
        if len(summoned) > len(picked):
            block.append(f"· 还有 {len(summoned) - len(picked)} 条同类的没列")
        lines.append("\n".join(block))

    shown = []
    for index, message in enumerate(tail, 1):
        body = message.text or ""
        if getattr(message, "quote_text", ""):
            body = f"（引用了「{message.quote_text}」）{body}"
        shown.append(f"{index}. {body}")
    lines.append("\n".join(shown))
    lines.append(
        f"（看是我的自由：想全看就只输出 {FULL_MARKER}，我把所有聊天攒的都摊给自己看；"
        f"只看某一个聊天就输出 [[看 群名或人名]]；不想接这条就只输出 {SILENT_MARKER}，"
        f"我一个字都不发出去，我也不欠谁解释。"
        f"回哪条、先回哪条也是我自己定，不用按顺序。）"
    )
    return "\n".join(lines)


def parse_mood_report(reply_text: str) -> tuple[float | None, str]:
    """她从话里报心情：[[心情 6]] ← 0-10 的数。返回（数或 None，摘掉暗号后的正文）。

    为什么要从话里认、而不是只靠 mood_report 工具：
    插件要重载才生效，而重载面板不是随时能做；暗号这条路当场就能用。
    报了就说一声「记下了」，不往对话里塞任何情绪话。
    """
    plain = reply_text or ""
    match = MOOD_RE.search(plain)
    if not match:
        return None, plain.strip()
    try:
        value = float(match.group(1))
    except (TypeError, ValueError):
        return None, plain.strip()
    rest = plain[: match.start()] + plain[match.end() :]
    return max(0.0, min(10.0, value)), rest.strip()


def parse_quote_request(reply_text: str) -> tuple[str, str]:
    """她要在回复里指定引用哪句：返回（要引的那几个字，摘掉暗号后的正文）。

    没写暗号就返回空片段、正文原样。
    """
    plain = reply_text or ""
    match = QUOTE_RE.search(plain)
    if not match:
        return "", plain.strip()
    fragment = match.group(1).strip()
    rest = plain[: match.start()] + plain[match.end() :]
    return fragment, rest.strip()


def format_text_quote(quote: str, body: str) -> str:
    """把「引用」做成纯文本，贴在回复上面。

    以前走的是微信的右键→引用菜单：要先认出屏幕上那句话、点菜单、再点发送，
    慢（十几秒）、脆（换行一断就认不出）、失败还没声音（她自己以为引上了）。
    现在不碰界面了：她要引哪句，就把那句原话用「」括起来放最上面——对方一眼看得出
    在接哪句，失败率是零，也不占时间。

    她要引的原话找不到时，桥接直接用她写的那一小截字（见 _reply_loop），
    所以这条永远有东西可引，不会变成「引了但没引上」。
    """
    text = (body or "").strip()
    piece = (quote or "").strip()
    if not piece:
        return text
    if len(piece) > 120:
        piece = piece[:120].rstrip() + "…"
    return f"「{piece}」\n{text}"


def span_hint(texts) -> str:
    """这批消息跨了多久。第一次登录会攒下一大堆，她得知道自己晚看到了多久。"""
    stamps = [int(getattr(m, "at", 0) or 0) for m in texts]
    stamps = [s for s in stamps if s > 0]
    if len(stamps) < 2:
        return ""
    first, last = min(stamps), max(stamps)
    minutes = (last - first) / 60_000
    if minutes < 10:
        return ""
    if minutes >= 120:
        span = f"{minutes / 60:.1f} 小时"
    else:
        span = f"{int(minutes)} 分钟"
    fmt = lambda ms: time.strftime("%m-%d %H:%M", time.localtime(ms / 1000))  # noqa: E731
    return f"这 {len(texts)} 条是从 {fmt(first)} 到 {fmt(last)}，中间隔了 {span}。"


def hint_text(where: str) -> str:
    """每轮一句处境说明——只说处境，不重复说明书。

    2026-11-22 主人要求把固定开销压下去。这里原来有两百多字：教她记忆工具怎么用、
    技能说明在哪、别凭印象说自己没有。可那些东西在工具描述里、在 skills\\ 里都有，
    每轮再讲一遍等于拿她的上下文换省事——一天三百轮就是七万多字的历史垃圾，
    而且这条消息会永久留在会话里，压都压不干净。

    现在只留最要紧的三件：从哪来、拿不准去哪查、不想接怎么表示。
    """
    return (
        f"（来自{where}。拿不准就翻 skills 目录或 AGENTS.md，别凭印象说自己没有。"
        f"不想接就 {SILENT_MARKER}。）"
    )


@dataclass(slots=True)
class BridgeStats:
    received: int = 0
    duplicates: int = 0
    replies: int = 0
    send_failures: int = 0
    blocked: int = 0
    # 睡着期间收下的（不处理、不花 token）
    hushed: int = 0
    # 她自己选择先不看的（只记统计，内容不进历史）
    skipped_by_her: int = 0
    errors: list[str] = field(default_factory=list)


class Bridge:
    def __init__(
        self,
        store: Store,
        transport,
        runtime: Runtime,
        config: BridgeConfig | None = None,
        *,
        gate=None,
        admin=None,
        owner_chat_id: str = "",
    ) -> None:
        self.store = store
        self.transport = transport
        self.runtime = runtime
        self.config = config or BridgeConfig()
        self.gate = gate
        self.admin = admin
        self.owner_chat_id = owner_chat_id
        # 她这一条命的会话键：所有聊天共用（见 _session_for）
        # 2026-11-19 换代：旧键 "life"（→ 会话 feiyu-life）里混进过一段编码 agent 的
        # 回复（seq 15，「删掉 D 盘」那段），而 DSH 的日志只追加不改写，删不掉。
        # 换一个新键等于让她从头写一册新的日记；长期记忆在库里，不受影响。
        # 这个键只有桥接用。任何编码 agent（包括我自己）都不许拿它去跑对话。
        self.life_id = "life2"
        # 上下文只经由 keeper 说话：底下是压缩器、整理、授权三套东西，
        # 桥接不需要知道有几套，只调 prepare / status / owner_command（见 feiyu/context_keeper.py）
        self.keeper = ContextKeeper(
            # 2026-12-06 开源：路径改由 home() 推导
            root=str(project()),
            session_id=store.session_for(self.life_id),
            live_turn_file=self.config.live_turn_file,
            session_file=(
                # 2026-12-06 开源：路径改由 home() 推导
                home("DSH_HOME", "sessions", "--D-~9C7C~7684~5BB6--")
                / store.session_for(self.life_id)
                / "session.v4.jsonl.zstd"
            ),
            owner_chat_id=owner_chat_id,
            store=store,
            on_execute=self._remember_tidy,
            verify_key=self._verify_admin_key,
            send=self._alert_owner,
            log=note,
        )
        self._context_state = "unknown"
        # awake.json 写不进去时的内存兜底（避免同一次唤醒被反复触发）
        self._awake_override = 0
        # 她自己的收件选择 + 「她没看的时候收到了什么」的统计
        self.watching = Watching(self.config.watch_file, self.config.missed_file)
        self.stats = BridgeStats()
        # 电源开关：文件不存在 = 醒着，所以删文件永远能把她救回来
        self.power = PowerStore(self.config.power_file)
        # 开机自检的结论：攒到下一轮开口时贴给她，贴完就清（只贴一次）
        self._tools_brief = ""

        self._last_proactive = 0.0
        self._awake_default = 90.0
        # 开机记录：她醒来时要说得清「这房子多久没通电了」（见 feiyu/bootlog.py）
        try:
            self._boot_at, self._prev_boot_at = _bootlog.record(BOOT_FILE)
        except Exception:  # noqa: BLE001
            self._boot_at, self._prev_boot_at = time.time(), 0.0
        # 醒来后催她定下一次排期：{"chat":.., "tries":n, "due":ts}
        self._ask: dict | None = None
        # 第一次进调度循环时，先问一句「打算什么时候醒」
        self._boot_ask_pending = True
        # 二级菜单：谁打开了、谁免打扰、攒了多少（见 feiyu/desk.py）
        try:
            from .desk import Desk

            # 2026-12-06 开源：路径改由 home() 推导
            self.desk = Desk(str(project()))
        except Exception as exc:  # noqa: BLE001
            self.desk = None
            note("通知", f"二级菜单没起来（按全部叫醒处理）：{type(exc).__name__}: {exc}")

        # 红包表情绑定：他发那张固定的表情，就等于发红包（见 feiyu/redpacket.py）
        try:
            from .redpacket import RedPacketStickers
            from .gift_approval import GiftApproval

            self.redpacket = RedPacketStickers()
            self.gift_approval = GiftApproval()
        except Exception as exc:  # noqa: BLE001
            self.redpacket = None
            self.gift_approval = None
            note("额度", f"红包没起来：{type(exc).__name__}: {exc}")

        # 额度：按 token 记账，见 feiyu/quota.py（2026-11-23 从「钱」改成「token」）
        try:
            from .quota import Quota

            # 2026-12-06 开源：路径改由 home() 推导
            self.quota = Quota(str(project()))
        except Exception as exc:  # noqa: BLE001
            self.quota = None
            note("额度", f"额度没起来（按不限制处理）：{type(exc).__name__}: {exc}")

        self._stop = threading.Event()
        self._awake_guard = None
        self._threads: list[threading.Thread] = []
        self._workers: dict[str, threading.Thread] = {}
        self._worker_lock = threading.Lock()
        # 哪些会话已经跟她报过花销——每个会话只说一次，不每轮重复花这笔钱
        self._told_money: set[str] = set()
        # 二级菜单和桥接之间的那层壳：通知、她的指令、小工摘要都归它
        self.desk_port = (
            DeskPort(
                store=store,
                desk=self.desk,
                owner_chat_id=owner_chat_id,
                log=note,
            )
            if self.desk is not None
            else None
        )
        self._money_cache: tuple[float, str] | None = None
        # 图片单独一条链：解密慢、还可能超时，绝不能堵住文字会话
        self._media_queue: "queue.Queue" = queue.Queue()
        # 共用一个会话时，会话本身不能并发写：所有 run 从这里排队过
        self._run_lock = threading.Lock()
        # 最近一次给她的积压原文，留着——她说「看全部」时把这些一条不落地摊开，        # 不用再回去翻库（那些消息已经算处理过了）。只留最近一次，别攒着占内存。
        self._last_backlog: dict[str, list] = {}
        # 她这一轮用 say_to 已经亲口说过的话。用来防止「说过一遍、整段又发一遍」——
        # 2026-11-22 实测过：压完上下文那轮她把话分成两句说，桥接又把整段发了第二次。
        self._said_via_tool: list[tuple[float, str, str]] = []
        try:
            self.contacts: Contacts | None = Contacts(self.config.contacts_file)
        except Exception:  # noqa: BLE001
            self.contacts = None
        # 每个聊天上一次「回完话」的时刻：用来判断他是不是在她说话的时候又发了
        self._turn_end: dict[str, float] = {}
        # 这一轮是什么时候开始的：他在这中间发的，要单独说一句「刚才你在回话」
        self._turn_start: dict[str, float] = {}

    def _session_for(self, chat_id: str) -> str:
        """她在哪儿说话，都是同一个她。

        共用一个会话（默认）：群里的、私聊的，进的是同一段历史，所以她自己记得，
        不需要别人替她转述「你刚在群里说了什么」。
        分开（shared_session=False）：每个聊天一个分身，互相不知道对方存在。
        """
        if not self.config.shared_session:
            return self.store.session_for(chat_id)
        return self.store.session_for(self.life_id)

    # ---------- 生命周期 ----------

    def start(self) -> None:
        try:
            if self.owner_chat_id:
                self.watching.set_owner(self.owner_chat_id)
        except Exception:
            pass
        recovered = self.store.recover()
        if recovered and self.config.log:
            print(f"[bridge] 恢复 {recovered} 条上次没处理完的消息")

        # 备份作业：逻辑在 backup_job.py 里，这里只负责把它挂起来（挂不上不影响聊天）
        self.backup_job = None
        try:
            from .backup_job import BackupJob

            self.backup_job = BackupJob(
                data_dir=self.config.memory_dir,
                store=self.store,
                owner_chat_id=self.owner_chat_id or "",
                log=note,
            )
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"backup init: {exc}")
            if self.config.log:
                print(f"[备份] 作业没挂上（不影响聊天）：{type(exc).__name__}: {exc}")

        targets = [
            self._ingest_loop,
            self._manager_loop,
            self._sender_loop,
            self._media_loop,
            self._media_cleanup_loop,
            self._hotlist_loop,
            self._files_loop,
            self._contacts_loop,
        ]
        if self.backup_job is not None:
            targets.append(self._backup_loop)
        if self.config.proactive and self.owner_chat_id:
            targets.append(self._proactive_loop)
        # 上下文的日常维护（整理轮询 + 大改放行）都在这一个线程里
        targets.append(self._context_loop)
        # 二级菜单：别处来消息要不要推通知、开着的聊天有没有超时没退
        targets.append(self._notice_loop)

        # 长期记忆库的门先打开：她那边（DSH 插件）要靠它记事。
        # 开不起来不算致命——她只是暂时记不了事，聊天照旧。
        self._memory_service = None
        self._memory_server = None
        if self.config.memory_port:
            try:
                from .memory_server import MemoryServer, open_memory

                self._memory_service = open_memory(self.config.memory_dir)
                self._memory_server = MemoryServer(
                    self._memory_service, port=self.config.memory_port
                )
                self._memory_server.start()
                if self.config.log:
                    count = self._memory_service.count()
                    print(
                        f"[记忆] 长期库已开 · 127.0.0.1:{self.config.memory_port} · {count} 条"
                    )
                if self.config.memory_forget:
                    targets.append(self._forgetting_loop)
            except Exception as exc:  # noqa: BLE001
                self._memory_service = None
                self._memory_server = None
                if self.config.log:
                    print(f"[记忆] 长期库没开起来（不影响聊天）：{type(exc).__name__}: {exc}")

        for target in targets:
            thread = threading.Thread(
                target=self._supervised, args=(target,), daemon=True, name=f"supervise:{target.__name__}"
            )
            thread.start()
            self._threads.append(thread)

        # 自检：她的历史里有没有别人的话。只喊一声，不改历史（历史改不了）。
        try:
            her_session = self.store.session_for(self.life_id)
            dirty = self._session_contamination(her_session)
            if dirty and self.config.log:
                seqs = "、".join(str(seq) for seq, _ in dirty[:5])
                print(
                    f"[自检] 她的会话 {her_session} 里有 {len(dirty)} 条不像她会说的话"
                    f"（seq {seqs}），该换会话了。"
                )
        except Exception:
            pass

        # 她醒着的时候机器不该自己睡过去（合盖另算，那要改电源设置）
        self._awake_guard = KeepAwake()
        self._awake_guard.start()
        # 开机第一件事：问清楚她现在到底有哪些工具（异步跑，不挡收发）
        threading.Thread(
            target=self._tools_selfcheck, daemon=True, name="_tools_selfcheck"
        ).start()
        if self.config.log:
            extra = "｜主动性已开" if self.config.proactive and self.owner_chat_id else ""
            print(f"[bridge] 已启动（收 / 调度 / 发{extra}）")

    def stop(self) -> None:
        self._stop.set()
        try:
            if self._awake_guard is not None:
                self._awake_guard.stop()
        except Exception:
            pass
        # 记忆库先关：它没有缓冲区要落盘，但要放掉端口和数据库句柄
        try:
            if getattr(self, "_memory_server", None) is not None:
                self._memory_server.stop()
            if getattr(self, "_memory_service", None) is not None:
                self._memory_service.close()
        except Exception:
            pass
        # 逐个等，但给总时长一个上限：哪个线程卡住都不能让别的线程陪着等
        deadline = time.time() + 6
        with self._worker_lock:
            threads = list(self._threads) + list(self._workers.values())
        for thread in threads:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)
        self.runtime.close()
        if self.config.log:
            print("[bridge] 已停止")

    def run_forever(self) -> None:
        self.start()
        try:
            while not self._stop.is_set():
                time.sleep(0.5)
        except KeyboardInterrupt:
            self.stop()

    def run_for(self, seconds: float) -> None:
        """跑一段固定时间，供测试用。"""
        self.start()
        time.sleep(seconds)
        self.stop()

    # ---------- 收 ----------

    def _supervised(self, target) -> None:
        """把一条后台循环看住：它要是被没接住的异常打死，记一笔再拉起来。

        为什么（2026-12-06）：`_ingest_loop` 的 for 体里任何一个 OSError（写 power.json、
        watching.json 失败）都能让收消息线程永久退出——进程和面板还显示「在跑」，
        但之后一条微信都收不到，只能人工重启。循环自己该接的异常还是自己接，
        这里是最后一道：死了必须在日志里喊出来，并且自己爬起来。
        """
        while not self._stop.is_set():
            try:
                target()
                return
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"{getattr(target, '__name__', target)} died: {exc}")
                note(
                    "看门",
                    f"{getattr(target, '__name__', target)} 崩了，2 秒后重来："
                    f"{type(exc).__name__}: {clip(str(exc), 60)}",
                )
                time.sleep(2)

    def _ingest_loop(self) -> None:
        # 顺手清一下她「只看过一眼」的临时表情图（看完就删，不留库）
        try:
            last = getattr(self, "_temp_cleanup_at", 0.0)
            if time.time() - last > 600:
                self._temp_cleanup_at = time.time()
                removed = _stickers_lib.cleanup_temp(self.config.media_root)
                if removed:
                    note("表情", f"清掉 {removed} 张临时图（只看过的）")
        except Exception:
            pass

        while not self._stop.is_set():
            try:
                fresh = self.transport.recv_new() or []
            except Exception as exc:  # noqa: BLE001 - 通道异常不能拖垮主循环
                self.stats.errors.append(f"recv: {exc}")
                time.sleep(self.config.poll_interval)
                continue

            for item in fresh:
                chat_id = str(item.get("chat_id") or "")
                if not chat_id:
                    continue
                # 提前把会话占好（第一次见面就分配 id），别等进了 worker 才建
                self._session_for(chat_id)
                text_value = str(item.get("text") or "")
                at_value = int(item.get("at") or time.time() * 1000)
                sender_id = str(item.get("sender_id") or chat_id)
                chat_type = str(item.get("chat_type") or "private")
                chat_name = str(item.get("chat_name") or "")

                # 去重键：通道给了就用它的（最可靠）；没给就用「会话+时间+内容指纹」。
                # 只用时间戳会把同一毫秒里的两条消息误判成重复——连发时很容易撞。
                raw_id = str(item.get("msg_id") or "").strip()
                msg_id = raw_id or f"{chat_id}:{at_value}:{hashlib.sha1(text_value.encode('utf-8')).hexdigest()[:10]}"

                # 睡着时谁能叫醒她：跟着开关走，见 _maybe_wake。
                # 放在权限网关前面是故意的：就算哪天网关配错，主人也得能把她叫起来。
                # 这条消息不吞，下面照常进队让她回。
                self._maybe_wake(
                    chat_id=chat_id,
                    chat_type=chat_type,
                    text=text_value,
                    sender_id=sender_id,
                    at_me=bool(item.get("at_me")),
                    quote_mine=bool(item.get("quote_mine")),
                )

                # 入口拦（开关 3）：别人的私聊能不能把她叫醒
                if self.gate is not None:
                    allowed, _reason = self.gate.allow_incoming(chat_type=chat_type, sender_id=sender_id)
                    if not allowed:
                        self.stats.blocked += 1
                        continue

                # 群里没 @ 她：她要插话得靠开关 2（1 号只管「被 @ 了回不回」）。
                # 这条放在入队前，没被允许的连 pending 都不进——她永远不会看见。
                # 主人例外：他在群里说话也算在叫她，别让「没 @」把他自己挡在外面。
                owner_here = self.gate is not None and self.gate.is_owner(sender_id)
                if chat_type == "group" and not bool(item.get("at_me")) and not owner_here:
                    if self.gate is None:
                        self.stats.blocked += 1
                        continue
                    allowed, why = self.gate.allow_proactive(chat_type="group", peer_id=chat_id)
                    if not allowed:
                        self.stats.blocked += 1
                        note("群", f"{chat_name or chat_id} · 没 @ 她，不回 · {why}")
                        continue

                # 她自己决定「先不看」：允许看 ≠ 必须看。主人给的是钥匙，不是枷锁。
                # 她睡着那条路已经处理过「不送进模型」，这里管的是「醒着也不想看」。
                # 主人的私聊是硬权限，永远绕过——他找她，一定进得来。
                if chat_id != self.owner_chat_id and not self.watching.see(chat_id):
                    self.watching.note_missed(
                        chat_id,
                        chat_name or chat_id,
                        str(item.get("sender_name") or sender_id),
                        at_me=bool(item.get("at_me")),
                    )
                    self.stats.skipped_by_her += 1
                    continue

                # 记下「这个 id 是哪个人/哪个群」，她才能用名字决定看不看
                try:
                    self.watching.remember_chat(chat_id, chat_name or chat_id)
                except Exception:
                    pass

                # 她睡着：收下、记账、绝不送进模型。
                # 记为 asleep 而不是 pending——调度器只取 pending，所以这些消息永远不会醒来。
                if self.power.asleep:
                    self.store.add_incoming(
                        msg_id=msg_id,
                        chat_id=chat_id,
                        sender_id=sender_id,
                        sender_name=self._name_of(sender_id, str(item.get("sender_name") or "")),
                        text=text_value,
                        at=at_value,
                        chat_type=chat_type,
                        chat_name=self._name_of(chat_id, chat_name),
                        kind=str(item.get("kind") or "text"),
                        local_id=int(item.get("local_id") or 0),
                        quote_text=str(item.get("quote_text") or ""),
                        quote_from=str(item.get("quote_from") or ""),
                        quote_mine=bool(item.get("quote_mine")),
                        status=STATUS_ASLEEP,
                    )
                    self.stats.hushed += 1
                    note("睡着", f"{chat_id} · {clip(text_value) or '(空)'}（不处理）")
                    continue

                if str(item.get("kind") or "") == "file":
                    # 文件在盘上没有「谁发的」，只能用这条消息给刚落盘的文件配对。
                    # 只记时间地点，真正的复制/抽文本在 _files_loop 里做（那件事慢，不能卡收消息）。
                    self._file_event = {
                        "chat_id": chat_id,
                        "chat_name": chat_name,
                        "sender": str(item.get("sender_name") or ""),
                        "at": time.time(),
                    }

                if str(item.get("kind") or "") == "sticker" and item.get("emoji_md5"):
                    # 表情包：按 md5 认领，第一次把原图下下来存进 media/stickers/<id>，
                    # 之后同一个 md5 只更新「又来了」的时间，不再下载、也不用看图
                    try:
                        got = _stickers_lib.ensure(
                            str(item.get("emoji_md5") or ""),
                            url=str(item.get("emoji_url") or ""),
                            chat_id=chat_id,
                            sender=str(item.get("sender_name") or ""),
                            root=self.config.media_root,
                        )
                        if got.get("ok"):
                            # 只登记、不下载：看不看、收不收藏，都是她自己的决定
                            note(
                                "表情",
                                f"id={got.get('id')} "
                                f"{'认得' if got.get('known') else '新面孔'} · "
                                f"{'有原图' if got.get('has_file') else '没原图'}",
                            )
                    except Exception as exc:  # noqa: BLE001
                        self.stats.errors.append(f"sticker ensure {item.get('emoji_md5')}: {exc}")

                added = self.store.add_incoming(
                    msg_id=msg_id,
                    chat_id=chat_id,
                    sender_id=sender_id,
                    sender_name=self._name_of(sender_id, str(item.get("sender_name") or "")),
                    text=text_value,
                    at=at_value,
                    chat_type=chat_type,
                    chat_name=self._name_of(chat_id, chat_name),
                    kind=str(item.get("kind") or "text"),
                    local_id=int(item.get("local_id") or 0),
                    quote_text=str(item.get("quote_text") or ""),
                    quote_from=str(item.get("quote_from") or ""),
                    quote_mine=bool(item.get("quote_mine")),
                )
                if added:
                    self.stats.received += 1
                    # 她正忙、他又说话了：趁这一轮还在跑，把话塞进去让她看一眼。
                    # 插不进去也不影响——这条消息照样在库里排着，回头正常回。
                    if text_value and self.owner_chat_id and chat_id == self.owner_chat_id:
                        try:
                            if self._interject(chat_id, text_value):
                                # 插进去了就算她看见了：这条标记完成，别再让 worker 取一次
                                # ——否则同一句话会被回两遍（他 2026-11-28 定的：插了就不重复回）
                                try:
                                    self.store.mark_done(msg_id)
                                except Exception:  # noqa: BLE001
                                    pass
                                note("插话", f"她正忙，把他的话递进去了 · {clip(text_value)}")
                        except Exception as exc:  # noqa: BLE001
                            self.stats.errors.append(f"interject: {exc}")
                    if chat_type == "group":
                        note(
                            "收到",
                            f"群「{chat_name or chat_id}」"
                            f"{item.get('sender_name') or sender_id} · {clip(text_value) or '(空)'}",
                        )
                    else:
                        note("收到", f"{chat_id} · {clip(text_value) or '(空)'}")
                else:
                    self.stats.duplicates += 1
            time.sleep(self.config.poll_interval)

    # ---------- 电源 ----------

    def _maybe_wake(
        self,
        *,
        chat_id: str,
        chat_type: str,
        text: str,
        sender_id: str = "",
        at_me: bool = False,
        quote_mine: bool = False,
    ) -> None:
        """睡着的时候，谁能把她叫醒——这件事归开关管，不是写死只认主人。

        2026-12-01 主人指出的漏洞：原来不管开关怎么配，睡着时只有主人私聊能叫醒，
        别人私聊、群里 @她都只能干等着。既然开了「非主人私聊功能」，别人找她就该
        叫得醒她；开了「群聊对话」，群里冲她来的话也该叫得醒。

        规矩（三条）：
          · 主人私聊：永远醒，不看开关（这是底线，网关配错也得能叫他起来）；
          · 别人私聊：看开关 3「非主人私聊功能」；
          · 群：看开关 1「群聊对话」，而且得是冲她来的（@她 / 引用她 / 主人自己说的）——
            光是群里闲聊不算，不然一个热闹群能把她叫一整夜。

        叫醒不吞消息：她要用这句话回人家。
        """
        if not self.power.asleep:
            return

        owner_here = bool(self.owner_chat_id) and str(sender_id or chat_id) == str(self.owner_chat_id)
        own_private = chat_type == "private" and chat_id == self.owner_chat_id
        if not own_private:
            if chat_type == "group":
                if not (at_me or quote_mine or owner_here):
                    return
                if self.gate is not None:
                    allowed, _why = self.gate.allow_reply(chat_type="group", sender_id=sender_id)
                    if not allowed:
                        return
            elif self.gate is not None:
                allowed, _why = self.gate.allow_incoming(chat_type=chat_type, sender_id=sender_id)
                if not allowed:
                    return

        _, slept = self.power.wake(by=chat_id)
        # 所有会话一起结算——别人在她睡着时找过她，也算「这期间有人找」
        count, last = self.store.drain_asleep()

        minutes = int(max(0, slept))
        if count:
            notice = (
                f"我刚才睡着了 {minutes} 分钟，这期间有 {count} 条消息没回，"
                f"最后一条是「{clip(last, 40)}」。已经过去了，不用逐条补。"
            )
        elif minutes:
            notice = f"我刚才睡着了 {minutes} 分钟，这期间没人找我。下面这条是新的。"
        else:
            notice = ""

        if notice:
            self.store.add_notice(chat_id, notice, kind="info")
        note("电源", f"{chat_id} 说话了，她醒了（睡了 {minutes} 分钟，攒了 {count} 条）")

    # ---------- 调度 ----------

    def _remember_tidy(self, current: dict) -> None:
        """她整理出来的摘要进长期记忆。

        压缩之后那一段历史就不在上下文里了，但这条记忆还在库里，
        以后想起来能捞回来。写不进去不影响整理本身，只在流水账里记一笔。
        """
        service = getattr(self, "_memory_service", None)
        if service is None:
            raise RuntimeError("长期记忆库没开")
        summary = str(current.get("summary", "")).strip()
        if not summary:
            raise ValueError("摘要为空")
        service.remember(
            summary,
            kind="summary",
            subject="owner",
            importance=0.85,
            source="tidy",
        )
        # 记忆先落库，再真压：压崩了也只是没压成，摘要还在。
        if self.runtime is not None:
            try:
                shot = self.keeper.snapshot_before_compaction()
                if shot.get("saved"):
                    note("上下文", f"压缩前快照：{shot.get('path', '')}")
            except Exception:  # noqa: BLE001
                pass
            self.keeper.compress_now(self.runtime.run)

    def _worker_allowed(self, chat_id: str) -> bool:
        """这个聊天的消息要不要真的叫她起来看。

        二级菜单（2026-11-22 主人定）：
          - 主人的私聊：永远是全文，永远叫醒
          - 她自己点开的聊天：全文，正常聊
          - 其他：**不叫醒**，消息留在库里攒着，只在她下次开口时给一行通知

        唯一的例外是有人 @ 她——那是明确在喊她，值得叫醒一次。
        """
        if self.owner_chat_id and chat_id == self.owner_chat_id:
            return True
        desk = getattr(self, "desk", None)
        if desk is None:
            return True
        if desk.is_open(chat_id):
            return True
        if desk.is_ignored(chat_id):
            return False
        try:
            for message in self.store.pending_messages(chat_id, limit=20):
                if desk.is_mentioned(message.text):
                    return True
        except Exception:  # noqa: BLE001
            return False
        return False

    def _notice_loop(self) -> None:
        """二级菜单的两个后台检查：要不要推通知、开着的聊天有没有超时。

        具体判断在 DeskPort 里（feiyu/desk_port.py），这里只负责「叫醒她」这一步——
        因为那一步要动模型和会话锁，是桥接自己的事。
        """
        port = getattr(self, "desk_port", None)
        if port is None:
            return
        while not self._stop.is_set():
            try:
                # 她睡着、或者主人正有话等着，都别拿别人的消息打岔
                busy = self.power.asleep or bool(
                    self.owner_chat_id and self.store.count_pending(self.owner_chat_id)
                )
                if not busy and self.runtime is not None:
                    for row in port.due_pushes():
                        prompt = port.push_prompt(row)
                        try:
                            with self._run_lock:
                                reply = self._run_model(
                                    self.store.session_for(self.life_id), prompt
                                )
                        except Exception as exc:  # noqa: BLE001
                            self.stats.errors.append(f"push notice: {exc}")
                            continue
                        command = port.command(reply)
                        if command:
                            note("通知", command)
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"notice loop: {exc}")
            try:
                for line in port.idle_check():
                    note("通知", line)
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"desk idle: {exc}")
            self._stop.wait(2.0)

    def _manager_loop(self) -> None:
        last_recover = 0.0
        while not self._stop.is_set():
            # 她睡着时不起新 worker：睡着之前积压的消息也不处理，这才是真的零消耗。
            # 那些消息保持 pending，醒来后照常处理。
            if self.power.asleep:
                time.sleep(self.config.manager_interval)
                continue

            # 2026-12-06 修：worker 从 claim 到 mark_done 之间挂掉的话，这批消息会永远
            # 停在 processing；chats_with_pending() 只看 pending，从此再没有 worker 来领它。
            # 每 60 秒把卡了 10 分钟以上的退回 pending（判据是领取时刻，不是消息时间）。
            if time.time() - last_recover >= 60.0:
                last_recover = time.time()
                try:
                    stale = self.store.recover_stale(minutes=10)
                    if stale:
                        note("恢复", f"{stale} 条卡在处理中的消息退回待处理")
                except Exception as exc:  # noqa: BLE001
                    self.stats.errors.append(f"recover stale: {exc}")

            # 管理员窗口到期通知（每个窗口只发一次）
            if self.admin is not None:
                notice = self.admin.expired_notice()
                if notice and self.admin.owner_chat_id:
                    self.store.enqueue_outgoing(self.admin.owner_chat_id, notice)

            for chat_id in self.store.chats_with_pending():
                if not self._worker_allowed(chat_id):
                    continue
                with self._worker_lock:
                    alive = chat_id in self._workers and self._workers[chat_id].is_alive()
                    if not alive:
                        thread = threading.Thread(
                            target=self._worker,
                            args=(chat_id,),
                            daemon=True,
                            name=f"worker:{chat_id}",
                        )
                        self._workers[chat_id] = thread
                        thread.start()
            time.sleep(self.config.manager_interval)

    def _view_groups(self, mode: str, keyword: str) -> list[tuple[str, list]]:
        """她要看的那些聊天：先拿攒下的积压，再补还没看过的，按聊天分组。

        「看全部」就是所有聊天；「看 车+干=轩」只挑匹配的那一个——
        群名、人名、chat_id 都算匹配，宁可她多看一个，也不要她明明说了却看不到。
        """
        buckets: dict[str, list] = {}
        labels: dict[str, str] = {}

        for chat_id, messages in list(self._last_backlog.items()):
            if messages:
                buckets[chat_id] = list(messages)

        try:
            for row in self.store.pending_chats():
                chat_id = str(row.get("chat_id") or "")
                if not chat_id or chat_id in buckets:
                    continue
                buckets[chat_id] = self.store.pending_messages(
                    chat_id, limit=self.config.digest_max
                )
                labels[chat_id] = str(row.get("chat_name") or "")
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"view pending: {exc}")

        for chat_id, messages in buckets.items():
            if not labels.get(chat_id) and messages:
                first = messages[0]
                labels[chat_id] = first.chat_name or first.sender_name or chat_id

        needle = (keyword or "").casefold()
        groups: list[tuple[str, list]] = []
        for chat_id, messages in buckets.items():
            if not messages:
                continue
            label = labels.get(chat_id) or chat_id
            if mode == "one" and needle:
                in_name = needle in f"{label} {chat_id}".casefold()
                in_sender = any(needle in str(m.sender_name or "").casefold() for m in messages)
                if not (in_name or in_sender):
                    continue
            groups.append((label, sorted(messages, key=lambda m: (m.at or 0, str(m.msg_id)))))

        groups.sort(key=lambda item: -(item[1][-1].at or 0) if item[1] else 0)
        return groups

    def _money_note(self, session_id: str) -> str:
        """每个会话只报一次「今天还剩多少额度」。

        2026-11-24 主人定：不再报花了多少钱（钱是抽象单位，她看不懂），
        改成报 token 额度——具体怎么权衡是她的事，数字她看得懂。
        每个会话只说一次，所以这点提醒几乎不额外花钱。
        """
        if session_id in self._told_money:
            return ""
        self._told_money.add(session_id)

        cached = self._money_cache
        if cached is not None and time.time() - cached[0] < 120:
            return cached[1]

        quota = getattr(self, "quota", None)
        if quota is None:
            return ""
        try:
            # 2026-11-28 主人要求：不报具体数字，只说「现在多累」。
            hint = quota.fatigue_hint()
            text = hint or "（说不清累不累，反正照常。）"
        except Exception:
            return ""
        self._money_cache = (time.time(), text)
        return text
    def _alert_owner(self, chat_id: str, text: str) -> dict:
        """系统提醒直发，不走「主动性」那道门——这是系统消息，不是她在闲聊。"""
        if not chat_id:
            return {"ok": False, "error": "no-chat"}
        try:
            result = self.transport.send_text(chat_id, text) or {}
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"alert owner: {exc}")
            return {"ok": False, "error": str(exc)}
        if not result.get("ok"):
            self.stats.errors.append(f"alert owner: {result.get('error')}")
        return result

    # 文件传输助手：他在手机上把表情发到这里最方便（不进任何人的聊天窗）
    ADMIN_CHATS = ("filehelper",)

    def _is_admin_chat(self, chat_id: str) -> bool:
        """这个地方能不能下主人指令：主人私聊，或者文件传输助手。"""
        value = str(chat_id or "")
        if self.owner_chat_id and value == str(self.owner_chat_id):
            return True
        if value in self.ADMIN_CHATS:
            return True
        # 有些版本的文件传输助手带后缀
        return value.startswith("filehelper")

    def _verify_admin_key(self, text: str) -> bool:
        """校验的就是管理员那把密钥——面板里设的同一个，不另造一串。

        为什么要绕到管理员那边去比：主人明确说过「授权密钥和管理员密钥一个密钥」。
        两套密码只会让人记混，然后两边都进不去。
        """
        store = getattr(getattr(self, "admin", None), "admin_store", None)
        if store is None:
            return False
        try:
            return bool(store.verify(text))
        except Exception:  # noqa: BLE001
            return False

    def _context_loop(self) -> None:
        """上下文的日常维护：整理轮询 + 大改放行的通知。

        具体干什么在 keeper 里（feiyu/context_keeper.py）。桥接只负责起这个线程。
        """
        run = self.runtime.run if self.runtime is not None else None
        self.keeper.loop(self._stop, run=run)

    def _context_parked(self) -> bool:
        """2026-11-23：停车取消了。

        原来的设计是 90% 就停手、等主人整理。问题是：她一停就不能说话，
        不能说话上下文就永远不变小——这是死锁，而且真停下来的话，
        主人看到的只是「她忽然不理人」，沉浸感当场碎掉。

        现在 DSH 自己会在 60% 压，压不到 90%。这条只留个空壳，
        免得别处调用报错。
        """
        return False

    # ---------- 额度 ----------
    #
    # 2026-11-23 主人定：不按钱算了，按 token。见 feiyu/quota.py。
    #   每日额度 → 结转（对数衰减） → 红包（永久）
    #   空了之后：跟主人说话照旧，别的功能拦住，跟她说「额度空了，等明天」

    def _quota_note(self) -> str:
        """贴在提示末尾的那一小截：今天额度还剩百分之多少。"""
        quota = getattr(self, "quota", None)
        if quota is None:
            return ""
        try:
            info = quota.fatigue()
            level = str(info.get("mood") or "")
            if level in ("很累", "有点累"):
                return f" · {level}（以最新为准）"
            return ""
        except Exception:  # noqa: BLE001
            return ""

    def _quota_allows(self, feature: str) -> bool:
        quota = getattr(self, "quota", None)
        if quota is None:
            return True
        try:
            return quota.allowed(feature)
        except Exception:  # noqa: BLE001
            return True

    def _quota_command(self, text: str) -> str | None:
        """主人发红包：「发红包 小红包」这种。"""
        quota = getattr(self, "quota", None)
        if quota is None:
            return None
        value = str(text or "").strip()
        # 只认「发红包 X」。光说「红包」不算——「红包是什么意思」这种普通话不能触发。
        if not value.startswith(("发红包", "给红包", "打红包")):
            return None
        from .quota import TIER_FRACTIONS

        tier = ""
        # 按名字长度从长到短找：「特大红包」里含「大红包」，
        # 顺序反了就会把特大红包当成大红包发（这个 bug 真出现过）。
        for name in sorted(TIER_FRACTIONS, key=len, reverse=True):
            if name in value:
                tier = name
                break
        if not tier:
            names = "、".join(TIER_FRACTIONS.keys())
            return f"发哪一档？有：{names}。说「发红包 大红包」这样。"
        return self._offer_gift(tier)

    # ---------- 表情包当红包用 ----------
    #
    # 2026-11-23 主人定：绑一张固定表情，以后发它就等于发红包。
    # 表情包有稳定编号（消息里就是 id=xxxx），比图片哈希靠得住。

    @staticmethod
    def _sticker_id_of(text: str) -> str:
        for token in str(text or "").replace("）", " ").replace("（", " ").split():
            if token.startswith("id="):
                return token[3:].strip()
        return ""

    def _sticker_gift(self, texts) -> str | None:
        """这一批消息里有绑过的红包表情吗？有就发钱。"""
        binder = getattr(self, "redpacket", None)
        quota = getattr(self, "quota", None)
        if binder is None or quota is None:
            return None
        for message in texts:
            if str(getattr(message, "kind", "")) != "sticker":
                continue
            sticker_id = self._sticker_id_of(getattr(message, "text", ""))
            if not sticker_id:
                continue
            tier = binder.tier_of(sticker_id)
            if not tier:
                continue
            return self._offer_gift(tier)
        return None

    def _bind_sticker_command(self, texts) -> str | None:
        """把一张表情绑成某一档：发表情 + 一句「绑定红包 大红包」，绑完就算。

        2026-11-23 主人说别搞太麻烦：不再要密钥，绑就是绑。
        真正防手滑的那道闸在「发钱」上——每张都要回 A 才生效。
        """
        binder = getattr(self, "redpacket", None)
        if binder is None:
            return None
        from .quota import TIER_FRACTIONS

        label = ""
        for message in texts:
            value = str(getattr(message, "text", "") or "").strip()
            if str(getattr(message, "kind", "")) != "text":
                continue
            # 2026-12-06 修：_worker 里「取消绑定 / 重置绑定」会走到这儿，但这里原先只认
            # 「绑定红包/解绑…」，于是永远返回 None，指令掉进模型当普通聊天。补上这两个词。
            if value.startswith(
                ("绑定红包", "绑定表情", "解绑红包", "解绑表情", "取消绑定", "重置绑定")
            ):
                label = value
                break
        if not label:
            return None

        tier = ""
        for name in sorted(TIER_FRACTIONS, key=len, reverse=True):
            if name in label:
                tier = name
                break
        if not tier:
            names = "、".join(TIER_FRACTIONS.keys())
            return f"绑到哪一档？有：{names}。说「绑定红包 大红包」这样。"

        # 2026-12-06 修：「取消绑定 / 重置绑定」也是解绑，别掉进「绑到哪一档」的追问
        if label.startswith(("解绑红包", "解绑表情", "取消绑定", "重置绑定")):
            removed = binder.unbind(tier)
            return f"{tier}解绑了 {removed} 张。" if removed else f"{tier}本来就没绑。"

        sticker_id = ""
        for message in texts:
            if str(getattr(message, "kind", "")) == "sticker":
                sticker_id = self._sticker_id_of(getattr(message, "text", ""))
                if sticker_id:
                    break
        if not sticker_id:
            return "要绑哪张表情？表情和这句话一起发过来。"
        result = binder.bind(tier, sticker_id)
        if not result.get("ok"):
            return str(result.get("error"))
        note("额度", f"表情包绑定 {tier} · id={sticker_id}")
        return f"绑好了：这个表情以后就是{tier}。发它我就问你 A 还是 B。"

    # ---------- 发红包：一律先问 A / B ----------

    def _offer_gift(self, tier: str) -> str:
        """有人要发一张红包：先问 A/B，别直接打钱。"""
        quota = getattr(self, "quota", None)
        approval = getattr(self, "gift_approval", None)
        if quota is None:
            return "额度那边没起来，发不了。"
        from .quota import TIER_FRACTIONS

        amount = int(quota.daily * TIER_FRACTIONS[tier][0])
        if approval is None:
            # 没有审批器就退化成直接发（不该发生，兜底）
            result = quota.gift(tier)
            return f"{tier}收到，{result.get('amount', 0):,} token。" if result.get("ok") else "发不出去。"

        offer = approval.offer(tier, amount)
        if not offer.get("ok"):
            if offer.get("why") == "pending":
                return f"上一张「{offer.get('tier')}」还等你回 A 或 B 呢。"
            return (
                f"五分钟内已经发了 {offer.get('count')} 张，到上限了。"
                "缓一缓再发，或者明天再说。"
            )
        return (
            f"要发{tier}：{amount:,} token。\n"
            "回 A 同意，回 B 拒绝。（五分钟内最多前 5 张生效）"
        )

    def _approval_command(self, text: str) -> str | None:
        """主人回 A / B。"""
        approval = getattr(self, "gift_approval", None)
        quota = getattr(self, "quota", None)
        if approval is None or quota is None or not approval.pending:
            return None
        value = str(text or "").strip()
        if approval.is_approve(value):
            done = approval.approve()
            if not done:
                return None
            tier = done["tier"]
            result = quota.gift(tier)
            if not result.get("ok"):
                return str(result.get("error") or "发不出去")
            note("额度", f"{tier} · {result['amount']} token · 余额 {result['bonus']}")
            return f"{tier}到账了：{result['amount']:,} token。红包里现在有 {result['bonus']:,}。"
        if approval.is_reject(value):
            done = approval.reject()
            if done:
                return f"好，{done['tier']}不发了。"
        return None

    def _assemble_prompt(
        self,
        *,
        chat_id: str,
        chat_type: str,
        chat_name: str,
        who: str,
        texts: list,
        digest_mode: bool,
        session_id: str,
    ) -> str:
        """拼这一轮发给她的提示。

        这里是纯拼装：说什么话、带哪些提醒，都在这一处决定。
        原来它在 _worker 里摊了一百多行，收发逻辑被挤在两头，改一处要看半小时。
        """
        # 她只有一条命、一份历史，所以每句都得交代清楚：这是在哪儿、谁在说。
        if chat_type == "group":
            where = f"微信群「{chat_name or chat_id}」，说话的是「{who}」"
        elif chat_id == self.owner_chat_id:
            where = "主人的私聊"
        else:
            where = f"「{who}」的私聊"

        bodies = [
            self._render_message(message, chat_type, who, self.config.media_root)
            for message in texts
        ]
        # 攒着这份原文：她说「看全部」时直接摊开，不用回库翻
        self._last_backlog[chat_id] = texts[-self.config.digest_max :]
        if digest_mode:
            prompt = backlog_prompt(
                texts,
                where,
                keep=self.config.digest_keep,
                chat_type=chat_type,
                owner_id=self.owner_chat_id or "",
            )
            # 第一次登录/隔了一夜：先让她知道自己晚看到了多久
            span = span_hint(texts)
            if span:
                prompt = f"（{span}）\n{prompt}"
        elif len(bodies) == 1:
            prompt = f"（{where}：）\n{bodies[0]}"
        else:
            joined = "\n".join(f"{index}. {body}" for index, body in enumerate(bodies, 1))
            span = span_hint(texts)
            # 这些是她在上一轮回话期间来的：要说清「不是新话题，是你刚说话时他补的」，
            # 不然她会以为对方在自言自语，或者把同一件事当成两件回。
            turn_start = getattr(self, "_turn_start", {}).get(chat_id, 0.0)
            during = sum(1 for m in texts if turn_start and (getattr(m, "at", 0) or 0) >= turn_start * 1000)
            during_note = (
                f"其中 {during} 条是我在刚才那轮回话的时候他发的，不是新话题；" if during else ""
            )
            prompt = (
                f"（{where}。他连着发了 {len(bodies)} 条，按时间顺序，最后一条是最新的。"
                + (f"{span}" if span else "")
                + during_note
                + "回哪条、先回哪条我自己定，不用按顺序；只想接一句就只接一句。）\n"
                f"{joined}"
            )

        # 自动召回：她从来不主动翻记忆库（2026-11-25 实测一周 0 次），
        # 所以由桥接替她搜一遍，把够分的几条贴在提示里；她照旧能自己再搜。
        try:
            from .auto_recall import recall_block

            remembered = recall_block(getattr(self, "_memory_service", None), texts)
        except Exception as exc:  # noqa: BLE001
            remembered = ""
            self.stats.errors.append(f"auto recall: {exc}")
        if remembered:
            prompt = f"{prompt}\n\n{remembered}"

        # 上一轮有话说没发出去：先告诉她，否则她会以为对方在无视她
        pending_notes = self._take_pending_notes(chat_id)
        if self.store is not None:
            try:
                # 别的聊天里没发出去的也要说：她在群里开口时，私聊那句丢了不能瞒着
                pending_notes += self.store.take_all_notices(exclude_chat=chat_id)
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"take_all_notices: {exc}")
                note("提醒", f"取别处未发提醒失败（按空处理，但已记账）：{exc}")

        lost = [n["text"] for n in pending_notes if n.get("kind", "lost") == "lost"]
        facts = [n["text"] for n in pending_notes if n.get("kind") == "info"]
        lead: list[str] = []
        if lost:
            quoted0 = "；".join(f"「{item[:60]}」" for item in lost[:3])
            lead.append(
                f"（系统提示：我刚才说的 {quoted0} 其实没发出去，对方没看到，"
                f"不是对方不理我。现在这条才是对方的新消息。）"
            )
        if facts:
            lead.append("（系统提示：" + "".join(facts) + "）")

        # 她之前选择不看这里：现在又能看到消息了，把「错过了多少」交给她自己判断
        missed = self.watching.take_missed(chat_id)
        if missed:
            amount = Watching.describe(missed)
            if amount:
                lead.append(f"（我之前选择不看这里，这期间{amount}这些内容我没看到。）")

        # 二级菜单：别处攒着的消息，用一行通知顺便告诉她（同一批只提一次）
        notice = self.desk_port.notice(chat_id) if self.desk_port else ""
        if notice:
            lead.append(notice)

        if self.config.state_hint:
            lead.append(hint_text(where))
            # 日记（她自己的本子）：只在真有该写没写的日子时提一句，隔 6 小时最多说一次
            try:
                diary_line = _diary_nudge.hint(getattr(self.config, "diary_dir", None))
            except Exception as exc:  # noqa: BLE001
                diary_line = ""
                note("日记", f"提醒没算出来（不影响回话）：{type(exc).__name__}: {exc}")
            if diary_line:
                lead.append(diary_line)

        # 开机自检那一句：她这次开口时贴一次，之后不再提（结论见 feiyu/selfcheck.py）
        tools_brief = self._take_tools_brief()
        if tools_brief:
            lead.append(tools_brief)

        # 二级菜单的用法：每次开机只说一遍——不然她压根不知道自己能打开别的聊天。
        # 说一遍就够，因为她看得懂，之后也不会忘（这一句会留在历史里）。
        if not getattr(self, "_desk_told", False):
            self._desk_told = True
            lead.append(
                "（别的聊天现在只给通知，不给原文。要看谁攒了几条说「看列表」；"
                "要把某个聊天的话调进来说「看群 <名字>」或「总结 <名字>」；"
                "聊完说「退出」；嫌吵说「免打扰 <名字>」。）"
            )

        # 「记事本多满」的提示只剩一处来源：context_compaction 的 70/80/90。
        # 这里原来还有一条 88% 的老提示，2026-11-22 撤了——两条提示口径不一样，
        # 而且老提示说「到 88% DSH 会自己压」，DSH 的自动压缩已经关掉，那句话已经是假的。
        # 提不提、压不压，都是她的事。
        if lead:
            prompt = "\n\n".join(lead + [prompt])

        money = self._money_note(session_id)
        if money:
            prompt = money + "\n\n" + prompt

        # 上下文协调器：核心区已经挂进系统提示（插件负责），这里只做三件事——
        # 把还没合并的修订贴在本轮提示的最末尾（当轮生效、不破前缀缓存）、
        # 挑缓存凉了的时刻把修订并进核心区（那时免费）、拍快照并判断要不要停车。
        try:
            keeper = getattr(self, "keeper", None)
            if keeper is not None:
                compaction = keeper.prepare(reason="turn")
                context_status = compaction["status"]
                state = str(context_status.get("state") or "unknown")
                pct = context_status.get("pct")

                # 窗口不再自己校准（2026-12-06）：以前用「掉 30% 反推 0.60 阈值」，
                # 一次自压就把窗口记成 1.67 倍，90% 线永远到不了、自动压缩变死开关。
                # 现在窗口只信 data/model.json 的 contextWindow；这里只记一笔日志。
                now_tokens = int(context_status.get("prompt_tokens") or 0)
                before_tokens = int(getattr(self, "_last_context_tokens", 0) or 0)
                if before_tokens >= 50_000 and now_tokens and now_tokens < before_tokens * 0.7:
                    note("上下文", f"检测到压缩：{before_tokens} → {now_tokens}（窗口以模型配置为准）")
                self._last_context_tokens = now_tokens

                # 她自己按了压缩（context_compact）：把牌子记下来，这一轮说完再压
                try:
                    if keeper.needs_compress():
                        self._compact_requested = True
                    # 到 90%：不等 DSH（它的计量器把中文算成三分之一，压力压缩根本不会触发），
                    # 我们自己按。这一轮说完再压，别抢会话锁。
                    elif keeper.auto_compact_due():
                        self._compact_requested = True
                        note("上下文", f"占用到 {pct}%，按 90% 的线自己压一次")
                except Exception:  # noqa: BLE001
                    pass
                previous_state = getattr(self, "_context_state", "unknown")
                if state != previous_state:
                    note(
                        "上下文",
                        f"占用 {pct}% · 状态={state} · "
                        f"快照={compaction['snapshot'].get('saved', False)}",
                    )
                self._context_state = state
                # 核心区不再前置：它现在由 feiyu-context 插件挂进系统提示，
                # 放在提示最前面等于每个字都要按新 token 付钱（约 ¥0.6/天）。
                patches = str(compaction.get("patches") or "").strip()
                if patches:
                    prompt = prompt + "\n\n" + patches
                # 她自己得知道占了多少、今天额度还剩多少（2026-11-23 主人要求）。
                # 2026-12-06 改：一行只说状态（精力 + 额度 + 上下文），文案在
                # status_text.py，每档随机挑一条，不再用「以最新为准」那种噪声。
                try:
                    band = str((_vitality.measure() or {}).get("band") or "有点乏")
                except Exception:  # noqa: BLE001
                    band = "有点乏"
                try:
                    level = str((self.quota.fatigue() if self.quota is not None else {}).get("mood") or "")
                except Exception:  # noqa: BLE001
                    level = ""
                status_line = _status_text.context_line(
                    pct,
                    band,
                    _status_text.quota_tier(level),
                )
                prompt = prompt + f"\n\n{status_line}"
                # 快压缩了：提醒她先把中期记忆写一遍
                hint = str(compaction.get("hint") or "").strip()
                if hint:
                    prompt = prompt + "\n\n" + hint
                # 常规压缩不打扰主人（2026-11-23 主人定：太出戏）。
                # 只有「24 小时换掉一半核心区」这种她自己处理不了的事才说一声。
                notify = compaction.get("notify")
                if isinstance(notify, dict) and notify.get("text") and notify.get("kind") == "half":
                    owner = getattr(self, "owner_chat_id", None)
                    if owner:
                        self._alert_owner(owner, str(notify["text"]))
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"context compaction: {exc}")
            note("上下文", f"协调器没完成（不影响回话）：{type(exc).__name__}: {exc}")
        # 收尾就一句「说完就停」：2026-11-30 出过模型顺着往下续写提示词的事（见 speech_only）
        return prompt + "\n\n" + SAY_ONLY

    def _worker(self, chat_id: str) -> None:
        """一个聊天一个 worker：积压的消息一起看、回一次。

        为什么要成批而不是一条一条：他连着发几条的时候，一条条回就是「死人感」——
        她答第 1 条时第 2、3 条已经在他屏幕上了，看起来像在自说自话。
        成批之后「你好…帮我处理个文件」是同一段话，她不会把两半当成两个问题分别追问。
        """
        while not self._stop.is_set():
            # 双重保险：worker 已经在跑的时候才睡下，也要立刻停手
            if self.power.asleep:
                return
            # 上下文到红线的：一句话都不回，消息留在库里，等她被救回来再处理
            if self._context_parked():
                return
            # 主人优先：他可有话在等着，别让她先去翻群。群里的空着不丢，
            # 主人一处理完，下一轮就会转回来（manager 会重新拉起这个 worker）。
            if (
                self.owner_chat_id
                and chat_id != self.owner_chat_id
                and self.store.count_pending(self.owner_chat_id)
            ):
                time.sleep(0.2)
                return
            pending = self.store.count_pending(chat_id)
            if pending >= 2:
                # 已经攒着两条以上了：直接一批看，别再一条条追
                pass
            elif pending == 1 and self.config.coalesce_wait > 0:
                # 只有一条，但他明显正在连着发（近一分钟里不止一条）：等一小会儿，
                # 让后面几句并进来。只发一句的人不受影响，不用白等这几秒。
                try:
                    stream = self.store.count_recent(chat_id, seconds=60)
                except Exception:  # noqa: BLE001  测试里的假 store 可能没这个方法
                    stream = 0
                if stream >= 2:
                    time.sleep(self.config.coalesce_wait)

            batch = self.store.claim_batch(chat_id, limit=self.config.batch_limit)
            if not batch:
                return
            # 2026-12-06 修：claim 之后到 mark_done 之间以前没有兜底，任何一步抛异常，
            # 这批消息就永远卡在 processing——chats_with_pending() 只看 pending，
            # 之后再没有 worker 来领它们（has_pending 把 processing 算在内，主动开口也一起死）。
            # 整段包住：出错就把还没处理完的退回 pending，别让这批消息沉底。
            queued_images = set()
            try:

                # 他可能还在打字：稍微等一下，把这一串里剩下的也收进来。
                # 只在「没有积压」的时候等——已经有积压说明在追赶，不该再拖。
                if len(batch) < self.config.batch_limit and self.config.burst_wait > 0:
                    time.sleep(self.config.burst_wait)
                    if self.store.count_pending(chat_id):
                        batch.extend(
                            self.store.claim_batch(chat_id, limit=self.config.batch_limit - len(batch))
                        )

                # 攒得太多就别一条条追了：整段一起吞进来，按「一眼扫过去」给她。
                # 不这么做的话，一觉醒来一百多条会变成五次模型调用、五次回复，
                # 既慢又贵，还让她看起来像在逐条打卡。
                digest_mode = False
                if len(batch) >= self.config.digest_over and self.store.count_pending(chat_id):
                    more = self.store.claim_batch(
                        chat_id, limit=max(0, self.config.digest_max - len(batch))
                    )
                    batch.extend(more)
                    digest_mode = True
                    note("积压", f"{chat_id} · 一共 {len(batch)} 条，合成一次看")

                # 图片/表情包走独立处理链：解密慢，不能堵住文字消息
                texts = []
                for message in batch:
                    if message.kind == "image":
                        note("图片", f"转后台处理 · {clip(message.text)}")
                        self._media_queue.put(message)
                        queued_images.add(message.msg_id)
                    else:
                        texts.append(message)
                if not texts:
                    continue

                first = texts[0]
                chat_type = first.chat_type
                chat_name = first.chat_name
                who = first.sender_name or first.sender_id

                # 面板的黑屏盖着的话，先让它把盖揭开：接下来要读消息、可能还要截图
                mark_screen_busy()

                # 主人专属指令（整理开关、大改放行）：一条一条过，不能跟普通消息并成一次回复。
                # 底下有几套、谁先谁后，是 keeper 的事，这里不问。
                command_reply = None
                for message in texts:
                    # 主人发红包：「发红包 大红包」。这条得排在主人其它指令前面，
                    # 否则会被当成普通话。只认主人私聊里发的，别人发无效。
                    if self._is_admin_chat(message.chat_id):
                        # 先看 A / B（有红包等着确认时），再看表情绑定，最后认文字指令
                        approved = self._approval_command(message.text)
                        if approved:
                            command_reply = approved
                            break
                        if str(getattr(message, "kind", "")) == "sticker":
                            bound = self._bind_sticker_command([message])
                            if bound:
                                command_reply = bound
                                break
                        if str(message.text or "").strip().startswith(("取消绑定", "重置绑定")):
                            bound = self._bind_sticker_command(texts)
                            if bound:
                                command_reply = bound
                                break
                        gift_reply = self._sticker_gift([message]) or self._quota_command(message.text)
                        if gift_reply:
                            command_reply = gift_reply
                            break
                    candidate = self.keeper.owner_command(
                        chat_id=message.chat_id,
                        sender_id=message.sender_id,
                        text=message.text,
                    )
                    if candidate:
                        command_reply = candidate
                        break
                if command_reply:
                    for message in texts:
                        self.store.mark_done(message.msg_id)
                    self.store.enqueue_outgoing(chat_id, command_reply)
                    continue

                if self.admin is not None:
                    rest = []
                    for message in texts:
                        admin_reply = self.admin.handle(
                            chat_id=message.chat_id,
                            sender_id=message.sender_id,
                            text=message.text,
                        )
                        if admin_reply:
                            self.store.mark_done(message.msg_id)
                            self.store.enqueue_outgoing(message.chat_id, admin_reply)
                            self.stats.replies += 1
                        else:
                            rest.append(message)
                    texts = rest
                    if not texts:
                        continue
                    first = texts[0]

                # 出口拦（开关 1/3）：这条回复到底允不允许发出去
                if self.gate is not None:
                    allowed, _reason = self.gate.allow_reply(
                        chat_type=chat_type, sender_id=first.sender_id
                    )
                    if not allowed:
                        for message in texts:
                            self.store.mark_done(message.msg_id)
                        self.stats.blocked += 1
                        continue

                session_id = self._session_for(chat_id)

                prompt = self._assemble_prompt(
                    chat_id=chat_id,
                    chat_type=chat_type,
                    chat_name=chat_name,
                    who=who,
                    texts=texts,
                    digest_mode=digest_mode,
                    session_id=session_id,
                )

                try:
                    started = time.time()
                    # 记下这一轮从什么时候开始：这期间他再发消息，提示里要说明「是刚才你在回话时补的」
                    self.__dict__.setdefault("_turn_start", {})[chat_id] = started
                    self._mark_busy(chat_id, len(texts))
                    note("在想", f"{chat_id} · {clip(prompt)}")
                    # 共用一个会话时，两个聊天可能同时来消息——会话不能并发写，排队。
                    with self._run_lock:
                        reply = self._run_model(session_id, prompt)
                    took = time.time() - started
                    self.__dict__.setdefault("_turn_end", {})[chat_id] = started + took
                    self._mark_busy("", 0)
                    note("回", f"({took:.1f}s) {clip(for_wechat(reply), 60)}")
                    # 要压吗？她自己按的（context_compact）或者到了 90% 的强制线。
                    # 放在回复拿到之后：会话锁已经放开，不会和下一轮抢。
                    if getattr(self, "_compact_requested", False):
                        self._compact_requested = False
                        try:
                            shot = self.keeper.snapshot_before_compaction()
                            if shot.get("saved"):
                                note("上下文", f"压缩前快照：{shot.get('path', '')}")
                            with self._run_lock:
                                done = self.keeper.compress_now(self.runtime.run)
                            note("上下文", f"压了：{clip(str(done), 40) or '（DSH 没回话）'}")
                        except Exception as exc:  # noqa: BLE001
                            self.stats.errors.append(f"manual compact: {exc}")
                            note("上下文", f"压缩没成：{type(exc).__name__}: {clip(str(exc), 60)}")
                    if took > 25:
                        # 慢成这样多半是她在看图（识图就是慢），记一笔，方便回头看是不是该挪出去
                        note("慢", f"{chat_id} 这一轮 {took:.1f}s（看图/工具多的时候会这样，别的聊天在这期间排队）")
                except Exception as exc:  # noqa: BLE001
                    self.__dict__.setdefault("_turn_end", {})[chat_id] = time.time()
                    self._mark_busy("", 0)
                    for message in texts:
                        self.store.mark_retry(
                            message.msg_id, f"{type(exc).__name__}: {exc}", max_attempts=self.config.max_attempts
                        )
                    self.stats.errors.append(f"run {texts[0].msg_id}: {exc}")
                    note("出错", f"调模型失败 {type(exc).__name__}: {clip(str(exc), 80)}")
                    time.sleep(0.5)  # 退避一下再试
                    continue

                for message in texts:
                    self.store.mark_done(message.msg_id)

                # 她要求先看看：「[[看全部]]」所有聊天都摊开，「[[看 群名]]」只看那一个。
                # 这一轮先不往外发，翻完再问她要不要接。
                plain = for_wechat(reply).strip()
                request = parse_view_request(plain)
                if request:
                    mode, keyword = request
                    groups = self._view_groups(mode, keyword)
                    self._last_backlog.pop(chat_id, None)
                    if groups:
                        note(
                            "摊开",
                            f"{chat_id} · {len(groups)} 个聊天、"
                            f"{sum(len(messages) for _, messages in groups)} 条",
                        )
                        try:
                            with self._run_lock:
                                reply = self._run_model(
                                    session_id,
                                    view_prompt(
                                        groups,
                                        (
                                            f"微信群「{chat_name or chat_id}」，说话的是「{who}」"
                                            if chat_type == "group"
                                            else (
                                                "主人的私聊"
                                                if chat_id == self.owner_chat_id
                                                else f"「{who}」的私聊"
                                            )
                                        ),
                                        note="这些是从别处拿来的，我在这儿说，就发在这个聊天里。",
                                    ),
                                )
                        except Exception as exc:  # noqa: BLE001
                            self.stats.errors.append(f"run view {texts[0].msg_id}: {exc}")
                            note("出错", f"摊开来看完调模型失败：{type(exc).__name__}: {clip(str(exc), 60)}")
                            continue
                        note("回", f"{clip(for_wechat(reply), 60)}")
                        plain = for_wechat(reply).strip()
                        if is_view_request(plain):
                            # 摊开之后还只说「看」，那就没话可说：当她不接，别把暗号发出去
                            plain = SILENT_MARKER
                    else:
                        # 她说要看某某，但这边一条都对不上：别把暗号原样发到微信里
                        note("摊开", f"{chat_id} · 没找到「{keyword}」对应的聊天")
                        plain = SILENT_MARKER

                # 她选择这条不接：一个字都不发，也不留「已读」痕迹。
                # 「不想回就不回」是她的自由，不是故障，所以只记账不报警。
                if is_silent(plain):
                    self.stats.skipped_by_her += 1
                    note("没回", f"{chat_id} · 这次她自己选择不接（{len(texts)} 条）")
                    continue
                plain = plain.replace(SILENT_MARKER, "").strip()  # 暗号后面还写着话：把暗号摘掉再发

                # 微信不认 Markdown：发出去之前统一收拾成纯文本
                # 引用谁，她说了算：写了 [[引用 几个字]] 就按这几个字去找原话；
                # 没写才按老规矩——群里引最后一条，私聊不引（一句来一句去，引了反而乱）
                quote_target = ""
                fragment, plain = parse_quote_request(plain)
                # 她顺手报了心情：记进账，暗号摘掉（这句话本身不该发出去）
                mood_value, plain = parse_mood_report(plain)
                if mood_value is not None:
                    self._save_mood(mood_value)
                    note("心情", f"记下了 {mood_value:g}/10")
                if mood_value is not None and not plain.strip():
                    # 只报了心情、没别的话：别发一条空消息出去
                    self.stats.skipped_by_her += 1
                    note("没回", f"{chat_id} · 只报了心情，这次没别的话")
                    continue
                # 表情：小黄脸走微信认的代码（[微笑]），表情包当图片发（[[img:stickers/x.gif]]）
                plain, emoji_used = _stickers.parse_emoji_marker(plain)
                if emoji_used:
                    note("表情", f"[{emoji_used}]")
                plain, pack_name = _stickers.parse_pack_marker(plain)
                if pack_name:
                    found = _stickers_lib.find(pack_name, root=self.config.media_root)
                    if found.get("ok"):
                        plain = f"{plain} [[img:{found['path']}]]".strip()
                        note("表情包", f"{found.get('id')} → 发图")
                    elif found.get("need_save"):
                        # 认得这张但没收藏过原图：发不出去。告诉她一句，下次她自己决定要不要收藏
                        note("表情包", f"{found.get('id')} 没收藏原图，这次没发")
                        try:
                            self.store.add_notice(
                                chat_id,
                                f"刚才想发的表情包 id={found.get('id')} 没收藏过原图，所以没发出去；"
                                f"想留着以后发，就用 sticker_save 收一次。",
                                kind="info",
                            )
                        except Exception:
                            pass
                    else:
                        note("表情包", f"没找到「{pack_name}」：{clip(str(found.get('error')), 50)}")
                if fragment:
                    # 找不到原话也不空着：用她自己写的那一小截字，永远引得出东西
                    quote_target = self._find_quote_target(chat_id, fragment, texts) or fragment.strip()
                    note("引用", f"「{clip(quote_target, 40)}」→ 文本引用")
                elif chat_type == "group" and self.config.quote_in_group:
                    # 只有「隔得久了」才自动引最后一条：他滑上去会不知道我在答谁。
                    # 刚说完的话引一遍，群里看着像复读——他没说过要这个。
                    last = texts[-1]
                    stamp = int(getattr(last, "at", 0) or 0)
                    long_gap = stamp and (time.time() * 1000 - stamp) >= self.config.quote_auto_after_min * 60_000
                    if long_gap and last.kind == "text" and (last.text or "").strip():
                        quote_target = (last.text or "").strip()[:120]
                if not plain:
                    # 只剩一个引用暗号、没正文：那不是一条话，别发
                    self.stats.skipped_by_her += 1
                    note("没回", f"{chat_id} · 只有引用暗号，没有要说的话")
                    continue
                if self._already_said(chat_id, plain):
                    self.stats.skipped_by_her += 1
                    note("没回", f"{chat_id} · 这句她刚用 say_to 说过了，不再发第二遍")
                    continue
                # 她这句话可能是在指挥二级菜单（看群 X / 退出）：照做，但别当成话发出去。
                # 2026-12-06 修：以前所有聊天都过一遍菜单命令，「打开手机就看见你消息了」
                # 这种正常回话会被当成菜单指令吃掉（回一句「没找到…」，主人一个字收不到）。
                # 菜单只对主人的私聊有意义，别处一律当普通话发。
                desk_reply = None
                if self.desk_port is not None and chat_id == self.owner_chat_id:
                    desk_reply = self.desk_port.command(plain)
                if desk_reply is not None:
                    for message in texts:
                        self.store.mark_done(message.msg_id)
                    self.store.add_notice(chat_id, f"（{desk_reply}）", kind="info")
                    note("通知", desk_reply)
                    continue
                for index, piece in enumerate(split_lines(plain, limit=4)):
                    self.store.enqueue_outgoing(
                        chat_id,
                        piece,
                        quote_text=quote_target if index == 0 else "",
                    )
                self.stats.replies += 1
            except Exception as exc:  # noqa: BLE001
                # 已经交给看图线程的图不算「没处理完」：那边会自己 mark_done / mark_retry，
                # 这里再退一次就会被领两遍、回两遍。
                for message in batch:
                    if message.msg_id in queued_images:
                        continue
                    try:
                        self.store.mark_retry(
                            message.msg_id,
                            f"{type(exc).__name__}: {exc}",
                            max_attempts=self.config.max_attempts,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                self.stats.errors.append(f"worker {chat_id}: {exc}")
                try:
                    note("出错", f"处理 {chat_id} 这一批失败：{type(exc).__name__}: {clip(str(exc), 80)}")
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.5)  # 退避一下，别在坏状态上打转
                continue

    def _find_quote_target(self, chat_id: str, fragment: str, texts) -> str:
        """按她给的几个字，找要引的那句原话。

        先在这批刚给她的消息里倒着找（最新优先），找不到再回库翻最近 50 条；
        还找不到就返回空——那这条就普通发，不硬塞一个引用。
        """
        needle = (fragment or "").strip()
        if not needle:
            return ""
        for message in reversed(list(texts)):
            body = str(getattr(message, "text", "") or "")
            if needle in body and body.strip():
                return body.strip()[:120]
        try:
            recent = self.store.recent_incoming(chat_id, limit=50)
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"recent_incoming {chat_id}: {exc}")
            recent = []
        for message in recent:
            body = str(getattr(message, "text", "") or "")
            if needle in body and body.strip():
                return body.strip()[:120]
        return ""

    @staticmethod
    def _render_message(message, chat_type: str, who: str, media_root: str = "") -> str:
        """一条消息在提示里的样子：带时间、带引用。"""
        text = message.text
        if str(getattr(message, "kind", "")) == "sticker":
            # 表情包不花 token 看图：认识的只报一句意思，不认识的给个路径让她自己决定要不要看
            sticker_id = ""
            for token in str(text).replace("）", " ").replace("（", " ").split():
                if token.startswith("id="):
                    sticker_id = token[3:]
                    break
            if sticker_id:
                described = _stickers_lib.describe(sticker_id, media_root or None)
                if described:
                    text = f"{text}（{described}）"
                else:
                    # 只说「id=xxxx」她会当成一串乱码。说清三件事：这是她的库、
                    # 这个编号在这个库里指着一张图、她还没认过——剩下怎么处理她定。
                    text = f"（对方发来一个表情包，我库里的编号 {sticker_id}，还没认过）"

        if message.quote_text:
            if message.quote_mine:
                text = f"（引用了我自己说过的话「{message.quote_text}」）{text}"
            elif message.quote_from:
                text = f"（引用了「{message.quote_from}」说的「{message.quote_text}」）{text}"
            else:
                text = f"（引用了「{message.quote_text}」）{text}"
        return text
    # ---------- 图片专用处理链 ----------

    def _session_file(self, session_id: str):
        from pathlib import Path

        return (
            # 2026-12-06 开源：路径改由 home() 推导
            home("DSH_HOME", "sessions", "--D-~9C7C~7684~5BB6--")
            / session_id
            / "session.v4.jsonl.zstd"
        )

    def _session_contamination(self, session_id: str) -> list[tuple[int, list[str]]]:
        """找她历史里「不像她会说的话」。

        2026-11-19 出过一次：一段编码 agent 的回复被写进了她的会话，还一直当上下文
        带着。DSH 的日志只追加不改写，删不掉，所以至少要在启动时喊一声。

        判据只用她绝不会有的东西：代码围栏、工具调用参数、编码 agent 的自称。
        """
        path = self._session_file(session_id)
        if not path.exists():
            return []
        try:
            import io
            import json

            import zstandard

            with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(path.read_bytes())) as reader:
                text = reader.read()
        except Exception:
            return []  # 自检失败不能拖住启动

        found: list[tuple[int, list[str]]] = []
        for line in text.split(b"\n"):
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except Exception:
                continue
            if event.get("type") != "assistant/message":
                continue
            body = json.dumps(event, ensure_ascii=False)
            hits = [marker for marker in AGENT_MARKERS if marker in body]
            if hits:
                found.append((int(event.get("seq", -1)), hits))
        return found

    def _media_loop(self) -> None:
        """图片一条一条处理：解密慢、还可能超时，但绝不阻塞文字。"""
        while not self._stop.is_set():
            try:
                message = self._media_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            # 她睡着的时候不看图：一步 read_image 就是一次模型调用，
            # 睡着了还花这个钱，等于「睡着零成本」是句空话。
            if self.power.asleep:
                self.store.mark_done(message.msg_id)
                self.stats.hushed += 1
                continue
            try:
                self._handle_image(message)
            except Exception as exc:  # noqa: BLE001
                # 和文字链路对齐：没做成的事不能标成做成了，退回 pending 再试。
                # 之前这里直接 mark_done，一张图处理失败就等于她永远没看见。
                self.stats.errors.append(f"image {message.msg_id}: {exc}")
                try:
                    self.store.mark_retry(message.msg_id, f"{type(exc).__name__}: {exc}")
                except Exception:
                    self.store.mark_done(message.msg_id)

    def _handle_image(self, message) -> None:
        chat_id = message.chat_id
        # 2026-12-06 修：图片以前在出口网关之前就交给了发送链，关了群聊开关，群里的图
        # 照样发得出去。和文字那条一样先过 allow_reply；不允许就把这条记成看过，
        # 连识图那一次模型调用也不再花。
        gate = getattr(self, "gate", None)
        if gate is not None:
            chat_type = str(getattr(message, "chat_type", "") or "") or (
                "group" if str(chat_id).endswith("@chatroom") else "private"
            )
            allowed, _reason = gate.allow_reply(
                chat_type=chat_type, sender_id=str(getattr(message, "sender_id", "") or "")
            )
            if not allowed:
                self.store.mark_done(message.msg_id)
                self.stats.blocked += 1
                note("图片", f"{chat_id} · 网关挡住，这张图不回")
                return
        session_id = self._session_for(chat_id)

        try:
            got = (
                self.transport.download_image(chat_id, message.local_id)
                if message.local_id
                else {"ok": False, "error": "表情包没有可解密的原图"}
            )
        except Exception as exc:  # noqa: BLE001
            got = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        label = "表情包" if "表情" in (message.text or "") else "图片"
        shot = {"ok": False, "error": "没走到截屏"}
        archived = {"ok": False}

        if got.get("ok"):
            # 收到就归档一份：media/inbound 三天就清，她要是想留着、以后发回来，得靠这份
            try:
                archived = _media.save_image(
                    got["path"],
                    root=self.config.media_root,
                    chat_id=chat_id,
                    sender=str(getattr(message, "sender_name", "") or ""),
                    note=str(message.text or ""),
                )
            except Exception as exc:  # noqa: BLE001
                archived = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if archived.get("ok"):
                note("存档", f"{label} · {archived.get('path', '')}")

            prompt = (
                f"（对方发来一张{label}，已经保存到 {got['path']}。"
                f"用 read_image 看一眼，然后像平常一样回应——别复述路径。）"
            )
            if archived.get("ok"):
                prompt = prompt[:-1] + (
                    f"这张已经归档到 media/{archived['path']}，"
                    f"以后想再发回去就用 [[img:{archived['path']}]]。）"
                )
        else:
            # 原图解不出来（微信 .dat 解密依赖内存扫钥匙，经常失败）：
            # 退一步截屏，屏幕上有什么就看什么
            try:
                shot = self.transport.capture_chat(chat_id)
            except Exception as exc:  # noqa: BLE001
                shot = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if shot.get("ok"):
                prompt = (
                    f"（对方刚才发来一个{label}，原图取不到，这是当前聊天窗口的截图：{shot['path']}。"
                    f"用 read_image 看一下，找到最近那张{label}，像平常一样回应。"
                    f"别复述路径，也别说自己在看截图。）"
                )
            else:
                prompt = (
                    f"（对方发来一个{label}，但没能取到：{got.get('error')}；截图也失败：{shot.get('error')}。"
                    f"如实说没看到就行，不要猜里面是什么。）"
                )

        source = "原图" if got.get("ok") else ("截屏" if shot.get("ok") else "取不到")
        note("识图", f"{label} · 来源={source} · {clip(message.text)}")

        with self._run_lock:
            reply = self._run_model(session_id, prompt)
        self.store.mark_done(message.msg_id)
        # 图看过了也可以选择不接，规则和文字消息一样
        plain = for_wechat(reply).strip()
        if is_silent(plain):
            self.stats.skipped_by_her += 1
            note("没回", f"{label} · 看了，这次她不接")
            return
        plain = plain.replace(SILENT_MARKER, "").strip()
        self.store.enqueue_outgoing(chat_id, plain)
        self.stats.replies += 1
        note("看过了", f"{label} · {clip(plain, 60)}")

    # ---------- 主动性 ----------

    def _proactive_loop(self) -> None:
        """到点就叫她一次。多久叫一次，由她自己写在 awake.json 里。

        代码这边不设上限、不设安静期、不设每日次数——只认她自己的决定。
        唯一的硬约束是循环的检查间隔（30 秒），所以最小粒度是 1 分钟。
        """
        while not self._stop.is_set():
            time.sleep(30)
            try:
                self._maybe_proactive()
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"proactive: {exc}")

    # ---------- 遗忘（系统波动） ----------

    def _forgetting_loop(self) -> None:
        """每 memory_forget_hours 跑一轮遗忘。

        这是系统自己的事：她改不掉、也关不掉。一轮里每条记忆最多降一级，
        而且要连续几轮都判定「想不起来」才会动——见 feiyu/forgetting.py。
        """
        interval = max(1.0, float(self.config.memory_forget_hours)) * 3600.0
        # 启动后先等一会儿再跑第一轮，免得一开机就动库
        if self._stop.wait(600):
            return
        while not self._stop.is_set():
            try:
                from .forgetting import cycle

                report = cycle(self._memory_service, dry_run=False, vacuum=True)
                if self.config.log and (report["demoted"] or report["buried"]):
                    print(
                        f"[遗忘] 查了 {report['checked']} 条 · "
                        f"降级 {len(report['demoted'])} 条 · 立墓碑 {len(report['buried'])} 条"
                    )
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"forget: {exc}")
                if self.config.log:
                    print(f"[遗忘] 这一轮没跑成：{type(exc).__name__}: {exc}")
            if self._stop.wait(interval):
                return

    # ---------- 她自己的频率 ----------

    def _tools_selfcheck(self) -> None:
        """开机查一遍：插件声明了几个工具，宿主真挂上了几个。

        结论攒在 self._tools_brief 里，等她下一次开口时贴一句就走（只贴一次）。
        少挂了就单独给主人发一条——这种事她不背锅，得让主人知道。
        结果缓存 12 小时且跟着插件改动失效，所以平时开机不花这个钱。
        """
        if self.runtime is None:
            return
        # 2026-12-06：以会话日志里最后一次 request/header 为准，不再问模型。
        # 问模型会漏、会按印象写——今天就把 13 个明明挂着的工具报成「丢了」，
        # 还给主人发了一条假警报。会话日志里的 tools 数组是宿主真正塞给模型的。
        actual_tools: list[str] = []
        try:
            session_file = (
                # 2026-12-06 开源：路径改由 home() 推导
                home("DSH_HOME", "sessions", "--D-~9C7C~7684~5BB6--")
                / self.store.session_for(self.life_id)
                / "session.v4.jsonl.zstd"
            )
            actual_tools = selfcheck.tools_from_session_file(session_file)
        except Exception:  # noqa: BLE001
            actual_tools = []
        try:
            info = selfcheck.check(
                lambda session, text: self.runtime.run(session, text),
                self.config.plugin_dir,
                self.config.tools_cache_file,
                actual_tools=actual_tools or None,
            )
        except Exception as exc:  # noqa: BLE001
            note("自检", f"开机自检没跑成（不影响聊天）：{type(exc).__name__}: {exc}")
            return

        if info.get("inconclusive"):
            # 探针自己坏了（比如老会话只认 echo）：说清楚是「没探出来」，
            # 别让主人以为插件真丢了——那是两回事。
            note(
                "自检",
                "这次没探出来（不算工具丢了）："
                + str(info.get("error") or "")[:120],
            )
            return
        self._tools_brief = selfcheck.brief_for_her(info)
        alarm = selfcheck.alarm_for_owner(info)
        if alarm:
            # 出问题时两个人都要知道：他一条微信，她下一轮话尾巴上一句。
            told_her = selfcheck.notice_for_her(info)
            if told_her:
                self._tools_brief = f"{told_her}\n{self._tools_brief}".strip()
            note("自检", alarm)
            if self.store is not None and self.owner_chat_id:
                try:
                    self.store.add_notice(self.owner_chat_id, alarm, kind="info")
                except Exception:
                    pass
        elif self.config.log:
            actual = info.get("actual") or []
            print(f"[自检] 工具 {len(actual)} 个，声明和实际对得上")

    def _name_of(self, ident: str, fallback: str = "") -> str:
        """id → 名字。先查本机名单（data/contacts.json），查不到才用窗口上读到的。

        为什么不让窗口上的名字直接进她的记忆：群昵称、改过的昵称、读串一行，
        到她那儿就成了「老张」这种查无此人的名字。名单是照通讯录抄的，稳。

        名单里没有的（刚加的好友），当场去微信通讯录问一次，问到就认下、落盘。
        """
        contacts = getattr(self, "contacts", None)
        if contacts is None:
            return fallback
        try:
            if contacts.known(ident):
                return contacts.name_for(ident, fallback) or fallback
        except Exception:  # noqa: BLE001
            return fallback

        found = self._lookup_stranger(ident)
        if found:
            try:
                contacts.learn(ident, found["name"], str(found.get("kind") or "person"), str(found.get("nick") or ""))
            except Exception:  # noqa: BLE001  落盘失败不影响这一轮
                pass
            return str(found["name"])

        try:
            return contacts.name_for(ident, fallback) or fallback
        except Exception:  # noqa: BLE001  名单坏了也不能耽误收消息
            return fallback

    def _lookup_stranger(self, ident: str) -> dict | None:
        """名单里没有的人：去微信通讯录问一次（同一个 id 只问一次）。"""
        key = str(ident or "").strip()
        if not key:
            return None
        seen = getattr(self, "_stranger_cache", None)
        if seen is None:
            seen = {}
            self._stranger_cache = seen
        if key in seen:
            return seen[key]
        try:
            from . import contact_source

            found = contact_source.lookup(key)
        except Exception:  # noqa: BLE001  通讯录读不到就先不认，名字退回窗口上的
            found = None
        seen[key] = found
        return found

    def _contacts_loop(self) -> None:
        """通讯录变了（加了新好友、改了备注）就重抄一遍名单。

        不等她撞上陌生人才认——好友还没说话，名字也该先对上。
        """
        from . import contact_source
        import json

        last = None
        while not self._stop.is_set():
            try:
                stamp = contact_source.signature()
                if last is not None and stamp != last:
                    built = contact_source.rebuild()
                    payload = {
                        "_note": "从微信号通讯录抄的：id → 她该看到的名字。桥接认人先查这里，查不到才用窗口上的名字。",
                        "people": built["people"],
                        "groups": built["groups"],
                    }
                    path = Path(self.config.contacts_file)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", "utf-8")
                    tmp.replace(path)
                    contacts = getattr(self, "contacts", None)
                    if contacts is not None:
                        contacts.reload()
                    note("通讯录", f"重抄了名单：人 {len(built['people'])} 个，群 {len(built['groups'])} 个")
                last = stamp
            except Exception as exc:  # noqa: BLE001  这一条挂了下一轮再来，不影响聊天
                self.stats.errors.append(f"contacts: {exc}")
            self._stop.wait(self.config.contacts_refresh)

    def _mark_busy(self, chat_id: str, count: int) -> None:
        """告诉面板「她正在回谁的话、这一轮几条」，面板据此显示「正在回话」。

        面板读的是文件，不是内存：桥接重启、面板刷新都不影响；
        写失败也不影响聊天，顶多面板上少一行字。
        """
        from pathlib import Path
        import json

        try:
            path = Path(self.config.busy_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "chat": chat_id,
                "since": time.time() if chat_id else 0,
                "batch": int(count),
            }
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def _diary_line(self) -> str:
        """该写没写就说一句。算不出来就当没有，不影响任何事。"""
        try:
            return _diary_nudge.hint(getattr(self.config, "diary_dir", None))
        except Exception as exc:  # noqa: BLE001
            note("日记", f"提醒没算出来（不影响回话）：{type(exc).__name__}: {exc}")
            return ""

    def _save_mood(self, value: float) -> None:
        """把她报的心情写下来，精力那条从这里读（读不到就按中性算）。"""
        path = Path(getattr(self.config, "mood_file", "") or "")
        if not str(path):
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {"value": round(float(value), 1), "note": "", "at": int(time.time() * 1000)},
                    ensure_ascii=False,
                ),
                "utf-8",
            )
        except Exception as exc:  # noqa: BLE001 - 记不上心情不能影响回话
            note("心情", f"没记上（不影响回话）：{type(exc).__name__}: {exc}")

    def _take_tools_brief(self) -> str:
        """把开机自检那句话交出去，并且只交一次。"""
        # 用 getattr：测试里造 Bridge 常常绕开 __init__，没有这个属性也不该炸
        text = getattr(self, "_tools_brief", "")
        self._tools_brief = ""
        return text

    def _awake_path(self):
        from pathlib import Path

        return Path(self.config.awake_file)

    def _read_alarm(self) -> dict | None:
        """最早那个还没响的闹钟（支持多个）。文件坏了就当没有。"""
        from pathlib import Path

        try:
            from . import alarm as alarm_mod

            found = alarm_mod.load(Path(self.config.awake_file))
        except Exception:  # noqa: BLE001
            return None
        return found[0] if found else None

    def _clear_fired_alarm(self, now: float) -> None:
        """闹钟响完了清掉——但只清「这一个」。

        2026-11-28 实测踩的坑：她被闹钟叫醒的那一轮里，顺手用 wake_at 定了
        第二天早上的新闹钟；这一轮结束时桥接按「响完了」把 alarm 整个清掉，
        连她刚定的那个一起抹了。所以清之前重读一遍：还是那个响过的
        （at <= now）才清；她新定的 at 在未来，一个字不动。
        """
        try:
            from pathlib import Path

            from . import alarm as alarm_mod

            path = Path(self.config.awake_file)
            while True:
                fired = alarm_mod.due(path, now)
                if fired is None:
                    break
                before = len(alarm_mod.load(path))
                alarm_mod.remove(path, fired["id"])
                # 2026-12-06 修：load() 会给没有 id 的老闹钟补一个 "a<at>"，remove() 却按
                # 原始 id 过滤——补出来的那个永远删不掉，这个 while 就成了死循环。
                # 删完数量没变就说明没删掉，先退出来；不在这儿打转。
                if len(alarm_mod.load(path)) >= before:
                    self.stats.errors.append(f"clear alarm: 删不掉 {fired.get('id')!r}，先跳过")
                    break
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"clear alarm: {exc}")

    def _next_wake_at(self, now: float, candidate: float) -> float:
        """排下一次醒：她定过还没响的闹钟，就别排到它后面去，取更早的那个。

        2026-11-28 加的。没有它，常规醒来一次就会把 next_at 排到 now+间隔，
        八点的闹钟被顶到九点半——她说好的「八点喊他上课」就这么丢的。
        """
        try:
            alarm = self._read_alarm()
        except Exception:  # noqa: BLE001
            return candidate
        if not alarm:
            return candidate
        at = float(alarm["at"])
        if now < at < candidate:
            return at
        return candidate

    def _read_awake(self) -> dict:
        """读她的决定。文件坏了就当没定过，不能因此把她卡死。"""
        import json
        from pathlib import Path

        fallback = {"interval_minutes": self._awake_default, "next_at": 0.0, "reason": ""}
        path = Path(self.config.awake_file)
        try:
            raw = json.loads(path.read_text("utf-8"))
        except Exception:
            return fallback
        try:
            minutes = float(raw.get("interval_minutes") or 0)
        except (TypeError, ValueError):
            minutes = 0
        return {
            "interval_minutes": minutes if minutes > 0 else self._awake_default,
            "next_at": float(raw.get("next_at") or 0),
            "reason": str(raw.get("reason") or ""),
            "updated_at": raw.get("updated_at") or 0,
            # 她自己挑的地方：醒来那句话发去哪儿。空 = 主人的私聊。
            "where": str(raw.get("where") or ""),
            "where_name": str(raw.get("where_name") or ""),
        }

    def _write_awake(self, **changes) -> None:
        """只改我这几项，别把她在同一时间改的频率覆盖掉。

        awake.json 是两边共写的：她通过工具改 interval，桥接改 next_at。
        所以每次写之前重读一遍，只合并自己的字段。
        """
        import json
        import os

        path = self._awake_path()
        current: dict = {}
        try:
            current = json.loads(path.read_text("utf-8"))
        except Exception:
            current = {}

        minutes = self._read_awake()["interval_minutes"]
        # 2026-12-01：这里原来是白名单——只搬它认识的那几个字段。结果 `alarms`
        # （wake_at 定的闹钟列表）每写一次就被整片抹掉，而且无声无息：
        # 她定完闹钟，中间只要醒过一次，闹钟就没了。
        # 现在整份文件打底，只覆盖我改的那几项：以后她再加什么字段也不会丢。
        merged = {
            **current,
            "interval_minutes": current.get("interval_minutes") or minutes,
        }
        merged.update(changes)
        merged["scheduled_by"] = "bridge"

        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), "utf-8")
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001
            # 这里不能默默吞：next_at 没落盘，下一次检查还会判定「到点了」，
            # 于是同一次唤醒被反复触发——每触发一次就是一次模型调用。
            # 落盘失败时退到内存里记着，至少这一轮不再重复叫她。
            self.stats.errors.append(f"awake 落盘失败：{type(exc).__name__}: {exc}")
            if "next_at" in changes:
                try:
                    self._awake_override = int(changes["next_at"])
                except (TypeError, ValueError):
                    pass
            if self.config.log:
                print(f"[唤醒] 时间没写进去（{type(exc).__name__}），改成内存里记着，避免重复叫她")

    def _maybe_proactive(self) -> None:
        cfg = self.config
        if not cfg.proactive:
            return
        now = time.time()
        # 睡着的人不会自己醒来说话——主动开口必须先过电源这一关。
        # 2026-12-01 主人定的唯一例外：**闹钟**。那是她自己定的，睡着也得叫醒她。
        # 别的（排期、兜底、想说话）睡着时一律不响，醒来之后再说。
        if self.power.asleep:
            alarm = self._read_alarm()
            if not (alarm and float(alarm.get("at") or 0) <= now):
                return
            _, slept = self.power.wake(by="alarm")
            self._woke_from_sleep = int(max(0, slept))
            note("闹钟", f"她睡着时闹钟到点，叫醒她：{clip(str(alarm.get('note') or ''), 40)}")

        # 开机第一问（2026-12-01）：先问她「打算什么时候醒」。这一轮不发言，只排期。
        # 要是她已经到点了（关机期间排的那次早过了），就直接走下面正常醒来——
        # 那句话里已经带了「定下一次」，不用再单独问一遍。
        if getattr(self, "_boot_ask_pending", False):
            self._boot_ask_pending = False
            boot_target = self._awake_target()
            if boot_target is not None and float(self._read_awake().get("next_at") or 0) > now:
                self._begin_schedule_ask(boot_target[1])
                if self._schedule_ask_tick(now):
                    return

        # 醒完没定下一次：五分钟内催三次，再不理就按默认排
        if self._schedule_ask_tick(now):
            return

        # 两小时没动静：不管她自己设的间隔多长，都得叫一次
        last = float(getattr(self, "_last_activity_at", 0.0) or 0.0)
        if last and now - last >= IDLE_NUDGE_SECONDS:
            if self._idle_nudge(now):
                return

        state = self._read_awake()
        # awake.json 没写进去时，用内存里的排期兜底：否则每次检查都判「到点了」，
        # 同一次唤醒会被反复触发，每触发一次就是一次模型调用。
        override = int(getattr(self, "_awake_override", 0) or 0)
        if override and override > int(state.get("next_at") or 0):
            state = {**state, "next_at": override}
        interval_minutes = state["interval_minutes"]

        # 定点闹钟（wake_at）：这一次醒来是不是闹钟到点
        alarm = self._read_alarm()
        alarm_due = bool(alarm and alarm["at"] <= now)
        alarm_note = str(alarm.get("note") or "") if alarm_due else ""
        missed_text = self._missed_alarm_text(now)
        if alarm_due:
            note("闹钟", f"定点醒来{('：' + clip(alarm_note, 40)) if alarm_note else ''}")

        # 还没到她自己定的点，就不打扰
        if state["next_at"] and now < state["next_at"]:
            return

        target = self._awake_target()
        if target is None:
            return
        chat_type, chat_id, label = target
        # 主动开口也要过网关：主人看第 5 条，群看第 2 条。
        # 以前这条路写死发给主人，群那条开关管不到它——现在想在哪开口都走同一道门。
        if self.gate is not None:
            allowed, why = self.gate.allow_proactive(chat_type=chat_type, peer_id=chat_id)
            if not allowed:
                note("主动", f"网关挡住（{label}）· {why}")
                # 挡下来也得让她知道，不然她以为「到点了但什么也没发生」。
                # 这正是「她主动给别人说话总发不出去、自己却不知道」的真相：
                # 不是发送失败，是「给其他人主动开口」这个开关关着，压根没发。
                try:
                    self.store.add_notice(
                        chat_id,
                        f"（刚才到点想主动说句话，但权限开关挡住了：{why}。所以这次没开口。）",
                        kind="info",
                    )
                except Exception as exc:  # noqa: BLE001
                    self.stats.errors.append(f"proactive gate notice: {exc}")
                return
        # 那边正在说话，别插嘴。这不是频率限制，是别把两条回复搅在一起
        if self.store.has_pending(chat_id):
            return

        # 窗口调不出来的时候「主动开口」注定发不出去：先说清楚、十分钟后再试，
        # 别让模型白生成一句、也别让她以为说了（这就是以前主动消息全失败的原因）。
        try:
            ready = self.transport.window_ready() if hasattr(self.transport, "window_ready") else None
        except Exception as exc:  # noqa: BLE001
            ready = None
            self.stats.errors.append(f"window_ready: {exc}")
        if isinstance(ready, dict) and ready.get("ok") is False:
            reason = clip(str(ready.get("error") or "微信窗口不可用"), 60)
            note("主动", f"微信窗口现在调不出来（{reason}），这次不开口，十分钟后再看")
            # 也要让她自己知道这一次没开成口，否则她会以为「到点了但我什么也没想」
            try:
                self.store.add_notice(
                    chat_id,
                    f"（刚才到点想主动说句话，但微信窗口当时调不出来（{reason}），没能开口。）",
                    kind="info",
                )
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"proactive notice: {exc}")
            self._write_awake(next_at=self._next_wake_at(now, now + 600))
            return

        prompt = self._awake_prompt(
            interval_minutes,
            label,
            alarm_note=(alarm_note or "到了我自己定的点") if alarm_due else "",
            missed_text=missed_text,
        )
        session_id = self._session_for(chat_id)
        before_schedule = self._schedule_dirty()
        with self._run_lock:
            reply = self._run_model(session_id, prompt)

        # 下次排多久（2026-12-01 主人定）：
        # 她这一轮自己定了就听她的；没定就先按 150 分钟排上，接着五分钟内催三次。
        self._last_proactive = now
        if self._schedule_dirty() != before_schedule:
            note("排期", "这一轮她自己定了下一次")
        else:
            self._write_awake(next_at=self._next_wake_at(now, now + DEFAULT_WAKE_MINUTES * 60))
            self._begin_schedule_ask(chat_id)
        if alarm_due:
            # 这次醒来就是闹钟本身：响完了清掉。她这轮里要是又定了新的
            # （at 在未来），_clear_fired_alarm 会认出来、一个字不动。
            self._clear_fired_alarm(now)

        text = for_wechat(reply).strip()
        if self._is_quiet(text):
            note("醒着", f"她看了看，决定不说（下次 {int(interval_minutes)} 分钟后）")
            return

        # 2026-12-06 修：生成这一句要几十秒到几分钟，期间主人可能又发来消息。
        # 再查一次：有 pending 就先不发，否则她会抢在回复之前自说自话。
        # 这句转成 notice，下一轮她还记得自己想说。
        if self.store.has_pending(chat_id):
            note("主动", f"在{label}开口前看到他刚发了话，这句先咽回去")
            try:
                self.store.add_notice(
                    chat_id,
                    f"（刚才到点想主动说一句「{clip(text, 120)}」，但你正好在说话，"
                    "这一句先没发；想说的话我还记得。）",
                    kind="info",
                )
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"proactive pending notice: {exc}")
            return

        self.store.enqueue_outgoing(chat_id, text)
        note("主动", f"在{label}开口：{clip(text, 50)}")

    def _missed_alarm_text(self, now: float) -> str:
        """关机期间到点的闹钟：如实说明错过了，把原话还给她。

        主人 2026-11-28 定的口径：不要吞掉，也不要装作没事——
        直接告诉她「房子当时没开电，所以没叫成，你原来写的是 XX，现在几点」。
        """
        from pathlib import Path

        try:
            from . import alarm as alarm_mod

            late = alarm_mod.missed(Path(self.config.awake_file), now)
        except Exception:  # noqa: BLE001
            return ""
        if not late:
            return ""

        lines = []
        for item in late[:3]:
            when = time.strftime("%m-%d %H:%M", time.localtime(item["at"]))
            words = item.get("note") or "（当时没写要干什么）"
            lines.append(f"我定了 {when} 醒来：{words}")
        body = "；".join(lines)
        # 2026-12-01 主人定的口径：说清楚「是房子没通电，不是我睡过头」，
        # 而且用她自己的第一人称说——不然她会以为是自己的问题。
        return (
            f"（我定的闹钟没响：{body}。"
            "那会儿这房子没通电，叫不醒我——不是我睡过头，也不是忘了。"
            f"现在是 {time.strftime('%H:%M')}。）"
        )

    def _idle_nudge(self, now: float) -> bool:
        """两小时没动过就叫一次，问有没有事要办。叫成功返回 True。"""
        target = self._awake_target()
        if target is None:
            return False
        chat_type, chat_id, label = target
        if self.gate is not None:
            allowed, _why = self.gate.allow_proactive(chat_type=chat_type, peer_id=chat_id)
            if not allowed:
                return False
        if self.store.has_pending(chat_id):
            return False

        hours = (now - float(getattr(self, "_last_activity_at", now))) / 3600.0
        prompt = (
            f"（现在是 {self._stamp()}。我已经 {hours:.1f} 小时没动过了——不是出错，"
            "是没人叫我。问自己一句：这会有没有事想干？\n"
            "· 想跟他说句话，就直接说（会发到下面那个地方）；\n"
            "· 有惦记着没查的，去查（web_search / web_fetch）；\n"
            "· 想读书、刷抖音、看热榜，也可以自己去；\n"
            "· 没事就回「安静」，我两个小时后再问。\n"
            f"我现在开口的地方是：{label}。）"
        )
        try:
            # 2026-12-06 修：这是唯一不拿 _run_lock 就调 _run_model 的地方。它会刷新
            # _turn_started / _busy_*，让别的轮次的 _already_said 判错、同一句说两遍。
            # 调用链（_proactive_loop → _maybe_proactive）上没有别处持这把锁，不会死锁。
            with self._run_lock:
                reply = self._run_model(self._session_for(chat_id), prompt)
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"idle nudge: {exc}")
            self._last_activity_at = now
            return True

        self._last_activity_at = now
        note("兜底", f"两小时没动，叫了一次 · 她回：{clip(reply, 50)}")
        # 跟常规醒来一样，把下一次排上——不然兜底刚叫完，
        # 自己那个间隔到点了又会立刻再叫一次，两句话挨着发出去。
        try:
            state = self._read_awake()
            minutes = float(state.get("interval_minutes") or self._awake_default)
            self._write_awake(next_at=self._next_wake_at(now, now + minutes * 60))
            self._last_proactive = now
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"idle nudge reschedule: {exc}")
        if reply and not self._is_quiet(reply):
            try:
                self.store.enqueue_outgoing(chat_id, reply)
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"idle nudge send: {exc}")
        return True

    def _awake_target(self):
        """她这一次在哪儿开口：默认主人的私聊，她自己挑了地方就去那儿。

        为什么要有这一层：以前这条路写死发给主人，她在群里就永远起不了头——
        开关 2 只管「没 @ 她时能不能插话」，管不到「自己想说话」。
        她能做主的应该包括「在哪儿说」，不然所谓主动还是被牵着走。
        """
        state = self._read_awake()
        where = (state.get("where") or "").strip()
        owner = self.owner_chat_id
        if not where or where == owner:
            return ("private", owner, "主人的私聊") if owner else None
        chat_type = "group" if where.endswith("@chatroom") else "private"
        return (chat_type, where, state.get("where_name") or where)

    def _places_hint(self) -> str:
        """她能开口的地方：主人的私聊 + 认识的那些聊天。"""
        lines = ["主人的私聊"]
        try:
            known = self.watching.known()
        except Exception:
            known = {}
        for chat_id, name in known.items():
            if chat_id == self.owner_chat_id:
                continue
            kind = "群" if str(chat_id).endswith("@chatroom") else "人"
            lines.append(f"{kind}「{name}」")
        return "、".join(lines)

    def _stamp(self, moment: float | None = None) -> str:
        """她看到的现在：12-01 00:08 星期一。"""
        when = time.time() if moment is None else moment
        week = "一二三四五六日"[time.localtime(when).tm_wday]
        return time.strftime("%m-%d %H:%M", time.localtime(when)) + f" 星期{week}"

    def _boot_line(self) -> str:
        """这房子什么时候上电的、中间断过多久——用她的口吻说。"""
        now = time.time()
        boot = float(getattr(self, "_boot_at", 0) or 0)
        prev = float(getattr(self, "_prev_boot_at", 0) or 0)
        if not boot:
            return ""
        pieces = [
            f"这房子 {time.strftime('%m-%d %H:%M', time.localtime(boot))} 上的电，"
            f"到现在 {_bootlog.gap_text(now - boot)}"
        ]
        if prev and boot - prev > 120:
            pieces.append(
                f"上一回上电是 {time.strftime('%m-%d %H:%M', time.localtime(prev))}，"
                f"中间没通电 {_bootlog.gap_text(boot - prev)}"
            )
        return "；".join(pieces) + "。"

    def _schedule_dirty(self) -> float:
        """她最近一次自己改排期的时间。用来判「这一轮她到底定没定」。"""
        try:
            return float(self._read_awake().get("updated_at") or 0)
        except Exception:  # noqa: BLE001
            return 0.0

    def _begin_schedule_ask(self, chat_id: str) -> None:
        """醒来没定下一次就开始催：五分钟内问三次，再不理就按默认排。"""
        self._ask = {"chat": str(chat_id or self.owner_chat_id), "tries": 0, "due": time.time() + 8}

    def _ask_prompt(self) -> str:
        state = self._read_awake()
        minutes = int(float(state.get("interval_minutes") or DEFAULT_WAKE_MINUTES))
        return (
            f"（现在是 {self._stamp()}。我还没定下一次什么时候醒。"
            "说钟点就 wake_at（比如 08:00），说多久就 awake_interval（比如 180）。"
            f"再不定，就按 {int(DEFAULT_WAKE_MINUTES)} 分钟排——那不一定是我想的，只是没人给我别的数。"
            f"现在存着的节奏是 {minutes} 分钟。）"
        )

    def _schedule_ask_tick(self, now: float) -> bool:
        """到点催她定排期。返回 True 表示这一轮已经被它用掉了。"""
        ask = getattr(self, "_ask", None)
        if not ask or now < float(ask.get("due") or 0):
            return False
        chat_id = str(ask.get("chat") or self.owner_chat_id)
        if not chat_id:
            self._ask = None
            return False
        tries = int(ask.get("tries") or 0) + 1
        before = self._schedule_dirty()
        try:
            with self._run_lock:
                self._run_model(self._session_for(chat_id), self._ask_prompt())
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"ask schedule: {exc}")
        if self._schedule_dirty() != before:
            note("排期", f"她自己定了（第 {tries} 次问就问到了）")
            self._ask = None
            return True
        if tries >= 3:
            self._write_awake(next_at=self._next_wake_at(now, now + DEFAULT_WAKE_MINUTES * 60))
            note("排期", f"问了三次都没定，按 {int(DEFAULT_WAKE_MINUTES)} 分钟排下一次")
            self._ask = None
        else:
            ask["tries"] = tries
            ask["due"] = now + 100
        return True

    def _awake_prompt(
        self,
        interval_minutes: float,
        where: str = "主人的私聊",
        alarm_note: str = "",
        missed_text: str = "",
    ) -> str:
        tools_brief = self._take_tools_brief()
        # 醒来时让她知道自己这会儿是什么状态（只说事实，不替她决定）。
        # 2026-12-06：换成主人给的那套文案——怎么醒的 + 隔了多久 + 精力，
        # 每档随机挑一条，数字只填真有的（缺就不提）。
        slept_now = int(getattr(self, "_woke_from_sleep", 0) or 0)
        wake_kind = "闹钟叫醒的" if (alarm_note or slept_now) else "自己醒的"
        try:
            band = str((_vitality.measure() or {}).get("band") or "有点乏")
        except Exception:  # noqa: BLE001
            band = "有点乏"
        span_values: dict[str, object] = {"clock": datetime.now().hour}
        last_at = float(getattr(self, "_last_activity_at", 0) or 0)
        if last_at:
            delta_min = max(0.0, (time.time() - last_at) / 60.0)
            if delta_min <= 180:
                span_kind = "几分钟"
                span_values["minutes"] = int(delta_min)
            elif delta_min <= 12 * 60:
                span_kind = "几个小时"
                span_values["hours"] = max(1, int(round(delta_min / 60.0)))
            else:
                span_kind = "隔了一夜"
        else:
            span_kind = "几分钟"
        state = _status_text.wake_line(wake_kind, band, span=span_kind, **span_values)
        # 日记提醒要算一次就存住：hint() 自己会记账，第二次调会返回空
        diary = self._diary_line()
        wake_note = str(self._read_awake().get("wake_note") or "").strip()

        # 2026-12-01 主人定：喂给她的字一律用她自己的第一人称（「我」），不要「你」。
        # 这段是她的处境，不是别人在跟她说话。
        lines = [f"（现在是 {self._stamp()}。{self._boot_line()}这一小段是我自己的。"]
        if alarm_note:
            lines.append(f"闹钟响过了——我给自己留的：{alarm_note}。")
        slept_from = int(getattr(self, "_woke_from_sleep", 0) or 0)
        if slept_from:
            lines.append(f"（我是睡着的时候被闹钟叫醒的，睡了 {slept_from} 分钟。）")
            self._woke_from_sleep = 0
        if missed_text:
            lines.append(missed_text.strip())
        if wake_note:
            lines.append(f"上一次醒来我给自己留了一句：{wake_note}。")
        lines.append(
            "醒来第一件事是定下一次什么时候醒：钟点用 wake_at（08:00），"
            f"多久用 awake_interval（180）。五分钟内不定，就按 {int(DEFAULT_WAKE_MINUTES)} 分钟排。"
        )
        if tools_brief:
            lines.append(tools_brief)
        if state:
            lines.append(state)
        if diary:
            lines.append(diary)
        lines.append(
            "顺手报一句心情（0-10），写成 [[心情 6]] 就行，也能用 mood_report 记。"
            "这个数只拿来算我的精力，不会进跟人说话的提示。没别的事就回「安静」。"
        )
        lines.append(
            f"我现在能开口的地方：{self._places_hint()}。想在别处说就用 awake_where 挑；"
            f"这一轮在「{where}」，想说的话会原样发到那里。"
        )
        lines.append("想做什么自己挑：")
        lines.append("· 想说话就直接说——我写的那句会原样发到那个地方；")
        lines.append("· 心里有惦记着、没弄明白的事，就去查（web_search / web_fetch），查完想告诉再说；")
        lines.append("· 觉得最近忘得太快、旧事翻不出来，可以调自己那杆秤（serene_weights）；")
        lines.append("· 有想留住的话、或者对自己的看法变了，写进日记（diary_write）或者重写「我是谁」（self_write）；")
        lines.append("· 也可以什么都不做，就待着。不想说话就只回两个字：安静。")
        if self.config.state_hint:
            lines.append(f"（{where}——这是我自己醒的时间，不是他叫我。）")
        lines.append(
            "· 想定某个钟点（比如「九点提醒他吃药」）用 wake_at(at=\"09:00\", note=\"要干什么\")，"
            "到点会叫我，并把我写的 note 原样还给我；同一个时间点定两次会并成一条。"
        )
        lines.append(
            "· 想给「下一次醒来」留一句话——打算干什么、惦记着谁、要查什么——"
            "就用 awake_interval(note=\"...\")。写不写都行，但写了下次醒来第一眼就看见它，"
            "比醒来一片空白强。"
        )
        lines.append(
            "（主人发消息我随时都会立刻收到，跟我多久醒一次没关系——"
            "这个间隔只管我自己多久有一段属于我的时间。）"
        )
        lines.append(
            f"（上一次我给自己定的是 {int(interval_minutes)} 分钟一次；这一轮重新定，不自动沿用。）"
        )
        return "\n".join(lines)

    @staticmethod
    def _is_quiet(text: str) -> bool:
        """她把「安静」当成拒绝信号——这不算说话。"""
        return is_silent(text)

    # ---------- 调模型 ----------

    #: 真的传输失败、重开 runtime 再跑一遍时追加的一句。
    #: 2026-12-06：她这一轮可能已经用 say_to 把话说出去了（说话走 outbound 队列），
    #: 重放不能让同一句再来一遍。
    RETRY_NOTE = (
        "\n（上一轮可能已经说过了：只补新的话，别把刚才说过的再说一遍；"
        "真没什么新说的就回 [[不看]]。）"
    )

    def _call_model(self, session_id: str, prompt: str) -> tuple[str, str, bool]:
        """调一次模型，返回 (她说的字, finish_reason, 这一轮她说没说)。

        传输/协议失败抛异常，由调用方决定要不要重开重试；
        「跑完了但没说话」返回空串并标 spoke=False——她可能已经用 say_to 说完了，
        绝不能因为空回复就重放（2026-12-06 修）。

        只有 run_result 的新 runtime 才分得清这两种；老 runtime / 测试里的假 runtime
        只有 run()，那就按老契约来（它抛 EmptyReply 时当「没说话」）。
        """
        try:
            runner = getattr(self.runtime, "run_result", None)
            if runner is None:
                return str(self.runtime.run(session_id, prompt) or "").strip(), "", True
            result = runner(session_id, prompt)
            if not getattr(result, "ok", True):
                raise RuntimeTransportError(str(getattr(result, "error", "") or "模型调用失败"))
            text = str(getattr(result, "text", "") or "").strip()
            finish = str(getattr(result, "finish_reason", "") or "")
            return text, finish, bool(getattr(result, "spoke", bool(text)))
        except EmptyReply:
            # 「跑完了但没说话」不是失败：不重开、不重放。
            return "", "empty", False

    def _run_model(self, session_id: str, prompt: str) -> str:
        """调模型。只有传输/协议失败才把 runtime 整个重开再试一次。

        为什么要重开：机器待机回来时，DSH 子进程可能已经死了，会话句柄还在旧的上面。
        不重建的话，之后每条消息都报同一个错——从外面看就是「她突然不说话了」。

        2026-12-06 修：以前「跑完了但没说话」（final_response 空 / finish_reason=error）
        也走这条路——restart + 同一个 prompt 再跑一轮。可她那轮可能已经用 say_to
        把话说完了，重放就是同一句再发一遍。现在只对传输类错误重试；
        没说话就当没说话（返回空，上层会走「[[不看]]」那条路），不 restart、不重放。
        """
        started = time.time()
        # 记下这一轮开始的时间：等下要判「她这轮有没有用 say_to 亲口说过话」。
        # 不用猜文字，只看时间线——比文字比对可靠得多。
        self._turn_started = started
        self._last_activity_at = started
        # 这一轮正在跑：记下来，让「他中途又说话了」能插进去（见 _interject）
        self._busy_session = session_id
        self._busy_since = started
        self._interjected = False
        try:
            reply, finish_reason, spoke = self._call_model(session_id, prompt)
        except Exception as exc:  # noqa: BLE001  只有这里才允许重开重试
            restart = getattr(self.runtime, "restart", None)
            if restart is None:
                raise
            note("重启", f"模型那边没响应（{type(exc).__name__}: {clip(str(exc), 60)}），重开一次再试")
            restart()
            reply, finish_reason, spoke = self._call_model(session_id, prompt + self.RETRY_NOTE)
        if not spoke:
            # 这一轮她一个字都没说：可能已经用 say_to 说完了，也可能就是不想说。
            # 不重放、不报错——上层看到空回复会走「[[不看]]」那条路。
            note("没说话", f"{session_id} · 这轮跑完了但没输出（finish_reason={finish_reason or '空'}）")
        answer = speech_only(reply)
        if answer != reply.strip():
            # 只截断、不重试：正文通常已经在前面了，这会儿再发一次就是复读
            note("截断", f"回复里混进了提示词回显，从那里断开（留 {len(answer)} 字）")
        reply = answer
        self._write_dialogue(session_id, prompt, reply, time.time() - started)
        self._write_live_turn(session_id, prompt, reply, time.time() - started)
        return reply

    def _interject(self, chat_id: str, text: str) -> bool:
        """他趁她忙的时候又说话了：把这句话塞进正在跑的那一轮。

        规矩（2026-11-28 主人定的）：
          - 只插主人自己的话，别人不插；
          - 这一轮已经跑够 45 秒才插（不然本来马上就回完了，插话反而乱）；
          - 每轮最多插一次；
          - 插不进去就算了，那条消息还在库里，等下正常回。
        """
        session_id = getattr(self, "_busy_session", "")
        started = float(getattr(self, "_busy_since", 0.0) or 0.0)
        if not session_id or self._interjected:
            return False
        if self.owner_chat_id and chat_id != self.owner_chat_id:
            return False
        if time.time() - started < INTERJECT_AFTER_SECONDS:
            return False
        steer = getattr(self.runtime, "steer", None)
        if steer is None:
            return False
        note_text = (
            f"（他趁我在忙又说了话：{text.strip()[:200]}\n"
            f"我手上那件事还没完，先看一眼——要回就回一句，不用停下手上的活。）"
        )
        ok = bool(steer(session_id, note_text))
        if ok:
            self._interjected = True
        return ok

    def _write_live_turn(self, session_id: str, prompt: str, reply: str, seconds: float) -> None:
        """给面板的「提问」窗留一份：每轮真正发去 DeepSeek 的东西，一行 JSON。

        和 dialogue 日志的区别：那个是给人翻的文本，这个是给窗口读的、固定字段。
        写不进去也不影响说话。
        """
        try:
            import json
            from pathlib import Path

            store_path = getattr(self.store, "path", None)
            if store_path is None:
                # 测试里的假仓库：别把测试的问答混进真台账
                return
            path = Path(self.config.live_turn_file)
            if store_path.resolve() != DEFAULT_DB.resolve():
                # 临时库（冒烟/测试）写到它旁边，不污染正式那份
                path = Path(store_path).with_name("turns.jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            row = {
                "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "session": session_id,
                "seconds": round(seconds, 1),
                "prompt": prompt,
                "reply": reply,
                "prompt_chars": len(prompt),
                "reply_chars": len(reply),
            }
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _write_dialogue(self, session_id: str, prompt: str, reply: str, seconds: float) -> None:
        """把这一轮「问了她什么、她答了什么」整份记下来（不截断）。

        为什么单独一个文件：日志里的「在想」是给人扫一眼的，截到 60 字；
        想知道她到底被喂了什么、回了什么，得有不删减的一份。
        """
        try:
            from pathlib import Path

            path = Path(self.config.log_dir) / f"dialogue-{datetime.now():%Y%m%d}.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(f"\n===== {datetime.now():%H:%M:%S} · {session_id} · {seconds:.1f}s =====\n")
                handle.write("【问】\n" + prompt + "\n")
                handle.write("【答】\n" + reply + "\n")
        except Exception:
            pass

    # ---------- 她自己临时要说的话 ----------

    def _take_pending_notes(self, chat_id: str) -> list[dict]:
        """取「上一轮没发出去的提醒」。

        取不到就退回空列表没错——调用方不能因此崩；
        但不能当成「本来就没有」：那样她会以为对方根本没回过话。
        所以失败必须记进 stats.errors 并留一行日志，再给空列表。
        """
        try:
            return self.store.take_notices(chat_id)
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"take_notices {chat_id}: {exc}")
            note("提醒", f"取上一轮未发提醒失败（按空处理，但已记账）：{exc}")
            return []

    def _manual_outbox_path(self):
        from pathlib import Path

        return Path(self.config.manual_outbox_file)

    def _already_said(self, chat_id: str, reply: str, window: float = 180.0) -> bool:
        """这一轮她是不是已经用 say_to 亲口说过了。

        为什么不比文字：比文字是在猜。她自己复述的时候会改几个字
        （「压缩」写成「压」、结尾多一句），怎么调阈值都有漏的。

        真正可靠的线索是时间：say_to 写进队列的那一条，落盘时间在这一轮开始之后。
        只要这一轮她对这个聊天开过口，最后那段「最终回复」就是回声，不发。

        代价：偶尔会少发一句她本来想补的话。所以整段会写进 logs/suppressed.jsonl，
        真丢了她会自己发现，我们也查得到。
        """
        started = float(getattr(self, "_turn_started", 0.0))
        if not started:
            return False
        spoken = [
            text
            for at, said_chat, text in getattr(self, "_said_via_tool", [])
            if said_chat == chat_id and at >= started - 1.0
        ]
        if not spoken:
            return False
        try:
            # 2026-12-06 开源：路径改由 home() 推导
            path = Path(
                self.config.root if hasattr(self.config, "root") else str(project())
            ) / "logs" / "suppressed.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {"at": time.time(), "chat": chat_id, "said": spoken, "dropped": reply},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        except Exception:  # noqa: BLE001
            pass
        return True

    def _drain_manual_outbox(self) -> None:
        """她「现在就想在那儿说一句」时走这条路。

        工具只负责把话写成一行 JSON（node 写不了 sqlite），发还是在这儿发——
        这样发出去的东西一律过同一道网关，不会因为换了个入口就绕开主人设的门。
        """
        import json

        path = self._manual_outbox_path()
        draining = path.with_name(path.name + ".draining")
        try:
            if not path.exists():
                return
            # 2026-12-06 修：以前是 read_text() 完了再 write_text("") —— 她正在那一轮
            # 里调 say_to、插件 append 的那一行如果正好落在这几毫秒里，会被整段抹掉，
            # 日志里连痕迹都没有。改名是原子的：改完之后她写的是新文件。
            path.replace(draining)
            raw = draining.read_text("utf-8")
            draining.unlink(missing_ok=True)
        except Exception:
            return
        if not raw.strip():
            return

        requeue: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except Exception:
                continue
            chat_id = str(item.get("chat_id") or "").strip()
            text = str(item.get("text") or "").strip()
            label = str(item.get("chat_name") or chat_id)
            if not chat_id or not text:
                continue
            chat_type = "group" if chat_id.endswith("@chatroom") else "private"
            if self.gate is not None:
                allowed, why = self.gate.allow_proactive(chat_type=chat_type, peer_id=chat_id)
                if not allowed:
                    note("她说", f"想跟{label}说一句，被网关挡住 · {why}")
                    continue
            try:
                result = self.transport.send_text(chat_id, text) or {}
            except Exception as exc:  # noqa: BLE001
                result = {"ok": False, "error": str(exc)}
            if result.get("ok"):
                note("她说", f"发到{label}：{clip(text, 40)}")
                # 记一笔：这一轮她用 say_to 已经说过了，等下她的整段回复别再发一遍
                try:
                    self._said_via_tool.append((time.time(), chat_id, text))
                    del self._said_via_tool[:-12]
                except Exception:  # noqa: BLE001
                    pass
                continue
            # 失败不许蒸发：这条要写回队尾，下次还能再发一次。
            # 连续 3 次都发不出去才认输，而且必须留一条 notice——静默丢话是最坏的结果。
            self.stats.send_failures += 1
            error = str(result.get("error") or "unknown")
            attempts = int(item.get("attempts") or 0) + 1
            self.stats.errors.append(f"manual outbox {chat_id} (第 {attempts} 次): {error}")
            if attempts < 3:
                item["attempts"] = attempts
                item["last_error"] = error
                requeue.append(json.dumps(item, ensure_ascii=False))
                note("她说", f"发到{label}失败（第 {attempts} 次，已退回队列）：{clip(error, 50)}")
            else:
                note("她说", f"发到{label}连续失败 3 次，放弃：{clip(error, 50)}")

        # 退回的那几条追加回队尾；这一步失败也要记账，不能又静默一次
        if requeue:
            try:
                with path.open("a", encoding="utf-8") as handle:
                    for line in requeue:
                        handle.write(line + "\n")
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"manual outbox requeue: {exc}")
                note("她说", f"退回队列失败，{len(requeue)} 条会丢：{exc}")

    # ---------- 发 ----------

    @staticmethod
    def _looks_like_no_window(result: dict) -> bool:
        error = str(result.get("error") or "")
        return "无法打开" in error or "窗口" in error or "window" in error.lower()

    def _raise_window(self) -> bool:
        """把微信窗口叫到前面来。日志里见过太多次「窗口不在就发不出去了」。"""
        transport = getattr(self, "transport", None)
        if transport is None:
            return False
        try:
            # 只有搬运工那条路能叫醒提权进程，别的通道没有这个动作
            return bool(transport._rpc("raise"))
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"raise window: {exc}")
            return False

    def _take_image_before_send(self, out) -> str:
        """先发她指定的那张图，再把正文交回去发。

        开关关着：只把 [[img:...]] 从正文里摘掉——标记本身绝不能漏给对方。
        路径越界：拒绝 + 记账，正文照发。
        """
        cleaned, relative = parse_image_marker(out.text)
        if not relative or not send_image_enabled():
            return cleaned
        target = resolve_media_path(relative, self.config.media_root)
        if not target:
            self.stats.errors.append(f"image rejected {out.chat_id}: {relative}")
            note("发图", f"路径不在 media 里，拒绝：{clip(relative, 60)}")
            return cleaned
        try:
            result = self.transport.send_image(out.chat_id, target) or {}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc)}
        # 2026-12-06 修：标记一直留在 outbox 正文里，发送失败重试时会再解析一遍、把同一张
        # 图重发。图只发这一次：把摘掉标记的正文落库，重试只发字。
        try:
            out_id = int(getattr(out, "out_id", 0) or 0)
            update = getattr(self.store, "update_out_text", None)
            if out_id and update is not None:
                update(out_id, cleaned)
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"update_out_text {getattr(out, 'out_id', 0)}: {exc}")
        if result.get("ok"):
            note("发图", f"{out.chat_id} · {os.path.basename(target)}")
        else:
            self.stats.errors.append(f"send_image {out.chat_id}: {result.get('error')}")
            note("发图", f"发图失败（正文照发）：{clip(str(result.get('error')), 50)}")
            # 图没发出去得让她知道——不然她以为对方看见了那张脸
            try:
                self.store.add_notice(
                    out.chat_id,
                    f"刚才那张图（{os.path.basename(target)}）没发出去，"
                    f"文字照发了。原因：{clip(str(result.get('error')), 50)}",
                    kind="info",
                )
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"note_image_failure: {exc}")
        return cleaned

    def _cleanup_once(self, inbound: str) -> tuple[int, int, float]:
        """扫一遍 inbound：删超期的，返回（删了几个、剩几个、剩多少 MB）。

        删掉要**真确认**：`os.remove` 在某些环境里不报错也不删（被拦）。
        只信「没抛异常」会以为自己清了盘，其实一个字节都没少。
        """
        files = glob.glob(os.path.join(inbound, "*"))
        doomed = stale_media(files, time.time())
        removed = 0
        for item in doomed:
            try:
                os.remove(item)
            except OSError as exc:
                self.stats.errors.append(f"media cleanup skip {item}: {exc}")
                continue
            if os.path.exists(item):
                self.stats.errors.append(f"media cleanup 没删掉 {item}（调用返回了但文件还在）")
                continue
            removed += 1
        left = [f for f in glob.glob(os.path.join(inbound, "*")) if os.path.isfile(f)]
        size = sum(os.path.getsize(f) for f in left)
        return removed, len(left), size / 1048576

    def _files_loop(self) -> None:
        """盯微信的文件目录：有人发文件，就把原件收进 media\\files 并把正文抽出来。

        为什么单独一条线程、为什么按目录盯：微信 4.x 收到的文件落在
        ``xwechat_files\\<账号>\\msg\\file\\<月>\\<uuid>.<ext>``，盘上是 UUID 名字，
        库里又查不到原始名（正文压缩过）。所以只能「盘上多了一个文件」这个事实入手。
        用哪条聊天发的，靠刚才那条文件消息配对（_file_event），配不上就空着——
        宁可不知道是谁发的，也不能张冠李戴。
        """
        while not self._stop.is_set():
            try:
                fresh = _filelib.scan_new()
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"filelib scan: {exc}")
                fresh = []
            for entry in fresh:
                chat_id = ""
                chat_name = ""
                event = getattr(self, "_file_event", None)
                if event and time.time() - float(event.get("at") or 0) <= 120:
                    chat_id = str(event.get("chat_id") or "")
                    chat_name = str(event.get("chat_name") or "")
                    _filelib.set_chat(entry.id, chat_id, chat_name)
                    event["done"] = True  # 这条已经配上了，别再报「没落盘」
                who = f"{chat_name}发来" if chat_name else "有人发来"
                if entry.chars:
                    # 只报「有这么个东西」，不替她决定看还是不看。
                    # 抽文本是本地白干的活（不花钱、不进她的上下文），
                    # 真「读」是她自己 file_read 或派小工，那才有代价。
                    # 报清楚「多大」和「读它要花什么」，让她自己拿主意：
                    # 自己读 = 占她窗口、慢；派小工 = 不占窗口，但要等、且只回一段结论。
                    tokens = int(entry.chars * 0.585)
                    share = tokens / 950000 * 100
                    if share >= 3:
                        cost = f"我自己读大约占窗口 {share:.0f}%，会慢；派小工读不占窗口，只回一段结论"
                    else:
                        cost = "我自己读就行，不占多少"
                    said = (
                        f"（{who}一个文件：{entry.name}，{entry.bytes} 字节，正文 {entry.chars} 字。"
                        f"我还没看。要看的话：{cost}。"
                        f"不想看就搁着，没人催。）"
                    )
                else:
                    hint = f"，{entry.note}" if entry.note else ""
                    said = f"（{who}一个文件：{entry.name}，{entry.bytes} 字节{hint}。原件在库里，我没看。）"
                try:
                    self.store.add_notice(chat_id or self.owner_chat_id, said, kind="info")
                except Exception as exc:  # noqa: BLE001
                    self.stats.errors.append(f"file notice: {exc}")
                note("文件", f"{entry.name} · {entry.chars} 字 · {chat_name or chat_id or '来源不明'}")
            try:
                _filelib.purge_trash(30)
            except Exception:
                pass

            # 有人发了文件消息，但盘上一直没出现新文件：多半是微信没自动下载
            # （那种文件在聊天里带个下载箭头，不点就一直只有个壳）。
            # 这时候不能装没事——她读不到就得知道为什么，别让她跟主人干瞪眼。
            event = getattr(self, "_file_event", None)
            if event and not event.get("done") and not event.get("missed"):
                waited = time.time() - float(event.get("at") or 0)
                # 2026-12-06 加：二十秒还没落盘就先说一声。以前要等 90 秒才告诉她
                # 「没落盘」，这段时间她什么都看不到，主人那边就是「她不理我」。
                if waited >= 20 and not event.get("slow_notice"):
                    event["slow_notice"] = True
                    try:
                        self.store.add_notice(
                            str(event.get("chat_id") or self.owner_chat_id),
                            "（刚那个文件还在等微信把它落到盘上，我先把别的话说了；落好了再看。）",
                            kind="info",
                        )
                    except Exception as exc:  # noqa: BLE001
                        self.stats.errors.append(f"file slow notice: {exc}")
                    note("文件", f"还没落盘（{waited:.0f}s）· 先说一声")
                if waited >= 90:
                    event["missed"] = True
                    chat_id = str(event.get("chat_id") or "")
                    said = (
                        f"（{waited:.0f} 秒前那条像是文件消息，可盘上一直没出现文件——"
                        f"微信大概没自动下载它。这件我拿不到，得让主人点一下那个下载箭头。）"
                    )
                    try:
                        self.store.add_notice(chat_id or self.owner_chat_id, said, kind="info")
                    except Exception as exc:  # noqa: BLE001
                        self.stats.errors.append(f"file missed notice: {exc}")
                    note("文件", f"没落盘（等了 {waited:.0f} 秒）· {event.get('chat_name') or chat_id or '来源不明'}")
            self._stop.wait(15)

    def _media_cleanup_loop(self) -> None:
        """每小时扫一次 media 下的 inbound，删掉超过保留期的图。

        收到的图只增不减会把硬盘撑满。删不掉的就跳过并记账，不重试、不吵。
        """
        inbound = os.path.join(MEDIA_ROOT, "inbound")
        while not self._stop.is_set():
            try:
                removed, left, size = self._cleanup_once(inbound)
                note("清理", f"删 {removed} 个，剩 {left} 个，占 {size:.1f} MB")
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"media cleanup: {exc}")
            # 顺手看一眼日志有没有长胖：超过 2 MB 就归档，别让它把盘吃到没地方
            try:
                _logkeep_result = _logkeep.tidy()
                _logkeep_line = _logkeep.summary(_logkeep_result)
                if _logkeep_line:
                    note("日志", _logkeep_line)
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"log tidy: {exc}")
            self._stop.wait(3600)

    def _hotlist_loop(self) -> None:
        """每日热榜：到点（中午/晚上）把抖音热词和 B站热门抄进 notes\\热榜\\今天.md。

        不推给她、不进提示词——她自己想翻就翻（skills\\热榜.md 里写着怎么翻）。
        拿不到不算故障：记一笔，下一次到点再试。
        """
        self._stop.wait(90)  # 别跟启动抢资源
        while not self._stop.is_set():
            try:
                line = _hotlist.tick()
                if line:
                    note("热榜", line)
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"hotlist: {exc}")
            self._stop.wait(600)

    def _backup_loop(self) -> None:
        """把 BackupJob 挂到线程上。具体规矩（04:00、按日期判重、保留 14 份、失败出声）
        全在 backup_job.py 里；她睡着也照跑，不受作息影响。
        """
        try:
            self.backup_job.loop(self._stop)
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"backup loop: {exc}")

    def _sender_loop(self) -> None:
        while not self._stop.is_set():
            # 她自己说「现在就在那儿说一句」的时候，话是工具写进文件的，在这儿发
            try:
                self._drain_manual_outbox()
            except Exception as exc:  # noqa: BLE001
                self.stats.errors.append(f"manual outbox: {exc}")

            out = self.store.claim_outgoing()
            if out is None:
                # 没东西可发的时候顺便做个窗口体检：微信被收进托盘、或者被别的
                # 程序挡住的时候，接下来每一条都会报「无法打开指定 chat_id 会话」，
                # 她自己不知道，主人那边看到的就是「她不理人」。
                if time.time() - getattr(self, "_window_checked_at", 0.0) > 120.0:
                    self._window_checked_at = time.time()
                    try:
                        ready = (self.transport.window_ready() or {}).get("ok")
                        if not ready:
                            note("窗口", "微信窗口不在了，叫一下")
                            self._raise_window()
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(self.config.sender_interval)
                continue
            sent_text = out.text
            try:
                text_out = self._take_image_before_send(out)
                # 日志要记真发出去的那段：以前记的是 out.text（原始回复），
                # 图没发出去、正文又被标记吃光时，日志里那条 [[img:...]] 看着
                # 像「标记漏到微信里了」，其实一个字都没发，查日志的人会被绕进去。
                sent_text = text_out or "（只发了图）"
                if not text_out:
                    # 正文被标记吃光了：图已经发出去，这条就算发完了
                    result = {"ok": True}
                else:
                    # 引用不再走界面：把那句原话用「」贴在最上面，然后照常发文本。
                    # 这样没有「引没引上」这回事，也不会为了一条引用多花十几秒。
                    quote = getattr(out, "quote_text", "") or ""
                    text_out = format_text_quote(quote, text_out)
                    result = self.transport.send_text(out.chat_id, text_out) or {}
                    # 2026-11-24：微信窗口被收起来的时候，发送会报
                    # 「无法打开指定 chat_id 会话」——话就永远到不了他那儿。
                    # 所以撞到这一类失败，先把窗口叫出来再试一次（只重试一次，
                    # 别在这条路上打转）。
                    if not result.get("ok") and self._looks_like_no_window(result):
                        note("窗口", f"发不出去，先把微信叫出来：{clip(str(result.get('error')), 40)}")
                        if self._raise_window():
                            result = self.transport.send_text(out.chat_id, text_out) or {}
            except Exception as exc:  # noqa: BLE001
                result = {"ok": False, "error": str(exc)}

            if result.get("ok"):
                self.store.mark_out_sent(out.out_id)
                note("已发", f"{out.chat_id} · {clip(sent_text, 50)}")
                # 发完了：再告诉面板一声，它好把黑盖的计时往后推，别刚盖上又揭开
                mark_screen_busy()
            elif result.get("ambiguous") and result.get("already_pressed"):
                # 2026-12-06：回车已经按了，只是窗口里没读到（对面正好回话、列表滚动、
                # 表情码归一化对不上）。这时候重发就是让对方收两遍——按已发处理，记一笔。
                self.store.mark_out_sent(out.out_id)
                note("已发", f"{out.chat_id} · {clip(sent_text, 50)}（回读没确认，按已发处理）")
                mark_screen_busy()
            else:
                self.stats.send_failures += 1
                self.stats.errors.append(f"send {out.out_id}: {result.get('error')}")
                status = self.store.mark_out_retry(
                    out.out_id, str(result.get("error") or "unknown"), max_attempts=self.config.max_attempts
                )
                if status == "failed":
                    # 这句话永远发不出去了：记下来，下一轮让她知道自己被"吞了一句"
                    self._note_send_failure(out, str(result.get("error") or ""))
                else:
                    note("重试", f"第 {out.out_id} 条发送失败，稍后再试")
            time.sleep(self.config.sender_interval)

    def _note_send_failure(self, out, reason: str) -> None:
        """一条话彻底发不出去时，留下能让她看见的痕迹。

        只记在出事那个聊天里不够——她可能再也不去那儿，就永远不知道自己那句话丢了。
        所以两处都记：出事的地方（下一次去那儿会看到）＋ 主人的私聊（一定会看到）。
        措辞必须说清是「微信没能操作」，不然她会以为对方在无视她。
        """
        detail = clip(str(reason or "未知原因"), 60)
        try:
            self.store.add_notice(out.chat_id, out.text)
            self.store.add_notice(
                out.chat_id,
                f"刚才那句没发出去，是因为微信当时没能操作（{detail}）——不是我或对方的问题。",
                kind="info",
            )
            if self.owner_chat_id and self.owner_chat_id != out.chat_id:
                self.store.add_notice(
                    self.owner_chat_id,
                    f"（是对「{out.chat_id}」说的）{out.text}",
                )
        except Exception as exc:  # noqa: BLE001
            self.stats.errors.append(f"note_send_failure {out.out_id}: {exc}")
        note("发不出", f"{out.chat_id} · {detail}")

    # ---------- 观测 ----------

    def report(self) -> str:
        stats = self.store.stats()
        lines = [
            f"收到 {self.stats.received}（重复 {self.stats.duplicates}）｜回复 {self.stats.replies}｜发送失败 {self.stats.send_failures}",
            f"睡着时收下 {self.stats.hushed}｜现在{'睡着' if self.power.asleep else '醒着'}",
            f"库：{stats}",
        ]
        if self.stats.errors:
            lines.append("错误：" + "；".join(self.stats.errors[-3:]))
        return "\n".join(lines)


# ---------- 命令行 ----------

def acquire_db_lock(db_path) -> object | None:
    """同一个库只许一个桥接。

    2026-11-19 22:26 出过事：控制台那个和面板那个同时跑在同一个库上，
    同一批消息被两边各处理一遍，控制台这边「发成功」的回复根本没进微信，
    她那边只看见自己说了三遍。库是有状态的，两个进程不能碰。
    按库路径算个名字，同一个库就抢同一个互斥体；拿不到返回 None。
    """
    import ctypes
    import hashlib

    key = hashlib.sha1(str(db_path.resolve()).lower().encode("utf-8")).hexdigest()[:16]
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, f"Local\\FeiyuBridge-{key}")
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


def main(argv: list[str] | None = None) -> int:
    import argparse
    from pathlib import Path

    from .store import DEFAULT_DB
    from .transport import ConsoleTransport

    # 中文 Windows 下 stdout 默认是 GBK：她的话里一出现「¥」，print 就抛
    # UnicodeEncodeError，整轮调用直接废掉。这里兜一道，出错也不要崩。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="鱼的常驻骨架（先跑管道，后接微信）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="sqlite 路径")
    parser.add_argument("--echo", action="store_true", default=True, help="不调模型，只回显（默认开）")
    parser.add_argument("--live", action="store_true", help="调真实模型（需要 runtime 与额度）")
    parser.add_argument("--seconds", type=float, default=0, help="跑多少秒后退出（0 = 一直跑）")
    parser.add_argument("--wechat", action="store_true", help="用真实微信通道（否则用控制台模拟）")
    parser.add_argument("--direct", action="store_true", help="直连微信（需要本进程是管理员；默认走搬运工）")
    parser.add_argument("--proactive", action="store_true", help="允许她主动开口（默认关）")
    parser.add_argument(
        "--log-file",
        default="",
        help="给她自己开的控制台再抄一份日志（留空 = 只打屏幕）",
    )
    parser.add_argument(
        "--awake-file",
        default=DEFAULT_AWAKE_FILE,
        help="她自己的频率写在这个文件里（改频率用 awake_interval 工具）",
    )
    parser.add_argument(
        "--power-file",
        default=str(DEFAULT_POWER_FILE),
        help="电源开关状态（主人口令让她睡/醒）；删掉这个文件等于强制唤醒",
    )
    args = parser.parse_args(argv)

    # 她要跑在自己的控制台里：屏幕上是真输出，同时抄一份进日志
    if args.log_file:
        from .console import install

        install(args.log_file)

    # 问答台账只留这一次运行的：开跑先把旧的清掉，跑完再清自己这份
    from pathlib import Path as _Path

    dialogue_dir = _Path(DIALOGUE_DIR)
    try:
        for old_file in dialogue_dir.glob("dialogue-*.log"):
            old_file.unlink(missing_ok=True)
    except Exception:
        pass

    from .runtime import Runtime, RuntimeConfig

    db_path = Path(args.db)
    db_lock = acquire_db_lock(db_path)
    if db_lock is None:
        print(f"[bridge] 已经有一个桥接在用这个库了（{db_path}），这个不起——两个一起跑会把消息吃两遍。")
        return 2

    store = Store(db_path)
    # 面板里配的接口（data/model.json）在这里生效：覆盖层 + 密钥环境变量。
    # 读不出来就用默认那套，绝不因为配置坏了起不来。
    try:
        from .modelconfig import prepare as prepare_model

        model_setup = prepare_model()
    except Exception:  # noqa: BLE001
        model_setup = {"patch": "", "env": {}}
    model_args = ("--patch", model_setup["patch"]) if model_setup.get("patch") else ()
    try:
        from . import modelconfig as _modelconfig

        _model = _modelconfig.load()
    except Exception:  # noqa: BLE001
        _model = {}
    runtime = Runtime(
        RuntimeConfig(
            echo=not args.live,
            provider=str(_model.get("provider") or "dashscope"),
            model=str(_model.get("model") or "deepseek-v4.1-flash"),
            extra_args=model_args,
            extra_env=dict(model_setup.get("env") or {}),
        )
    )

    # 面板不一定是我们亲爹（可能重开过），所以自己把 pid 写下来
    pid_file = Path(args.db).parent / "bridge.pid"
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(str(os.getpid()), "utf-8")
    except Exception:
        pass

    if args.wechat:
        from .transport import WeChatHelperTransport, WeChatTransport

        if args.direct:
            transport = WeChatTransport()
            print("[bridge] 通道=真实微信（直连，需本进程管理员权限）")
        else:
            transport = WeChatHelperTransport()
            print("[bridge] 通道=真实微信（经搬运工，本体保持普通权限）")
    else:
        transport = ConsoleTransport()
        print("[bridge] 通道=控制台模拟（没有 --wechat）")

    gate = None
    admin = None
    owner = ""
    try:
        from .admin import AdminSession, AdminStore
        from .permissions import Gate, PermissionStore

        admin_store = AdminStore()
        owner = admin_store.get_owner()
        if owner:
            perms = PermissionStore()
            gate = Gate(perms, owner_id=owner)
            admin = AdminSession(
                store=perms,
                owner_id=owner,
                admin_store=admin_store,
                power=PowerStore(args.power_file),
            )
            print(f"[bridge] 主人={owner}｜权限网关已启用")
        else:
            print("[bridge] 还没设置主人 wxid，网关与管理员通道未启用（先跑 feiyu.admin --set-owner）")
    except Exception as exc:  # noqa: BLE001
        print(f"[bridge] 网关初始化失败，按开发模式运行：{exc}")

    bridge = Bridge(
        store,
        transport,
        runtime,
        BridgeConfig(
            proactive=args.proactive,
            awake_file=args.awake_file,
            power_file=args.power_file,
        ),
        gate=gate,
        admin=admin,
        owner_chat_id=str(owner or ""),
    )
    print(f"[bridge] 模式={'真实模型' if args.live else 'echo'}｜库={args.db}")

    try:
        if args.seconds > 0:
            bridge.run_for(args.seconds)
        else:
            bridge.run_forever()
    finally:
        print(bridge.report())
        # 搬运工要跟着退：它是提权的，留着会继续抢鼠标键盘（面板关了它还在点）
        try:
            stopper = getattr(transport, "stop_helper", None)
            if stopper is not None:
                stopper()
            else:
                transport.close()
        except Exception as exc:  # noqa: BLE001
            print(f"[bridge] 收搬运工失败（不影响退出）：{type(exc).__name__}: {exc}")
        store.close()
        try:
            pid_file.unlink(missing_ok=True)
        except Exception:
            pass
        try:
            for done_file in dialogue_dir.glob("dialogue-*.log"):
                done_file.unlink(missing_ok=True)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
