"""微信收发原语：只用两个函数，别的都不做。

  recv_new()  -> 自上次以来的新私聊文本消息
  send_text() -> 发一条纯文本，发完回读校验

设计约束（来自项目文档）：
  - 不主动给任何人发消息，只在被调用时发；
  - 不读取、不打印、不落盘任何凭据；
  - 多开/切号必须显式指定 WECHAT_ACCOUNT / WECHAT_HWND，否则直接报错，宁可不发也不串号；
  - 所有失败都返回明确错误，不静默。

稳定标识（GPT 核查 wechatauto-replica 1.2.10 的结论）：
  - 群会话：username，形如 xxx@chatroom
  - 群成员 / 私聊：username，通常是 wxid
  - 昵称和备注只用于展示，不能当稳定 id
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path

import win32api
import win32con
import win32gui
import win32process

from wechatauto.db import WeChatDB, list_accounts
from wechatauto.uia_driver import CHAT_WINDOW_CLASSES, HISTORY_WINDOW_CLASSES, WeChatUIA

try:
    from feiyu.home import data, project
except ImportError:  # 单独 import 这个文件时，把 FeiyuProject 放进 sys.path
    sys.path.insert(
        0,
        os.environ.get("FEIYU_PROJECT")
        or str(Path(__file__).resolve().parents[2] / "FeiyuProject"),
    )
    from feiyu.home import data, project


def _log_window(message: str) -> None:
    try:
        # 2026-12-06 开源：路径改由 home() 推导
        with open(project("logs", "wechat-windows.log"), "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%H:%M:%S')} {message}\n")
    except Exception:
        pass


def _log(message: str) -> None:
    """同一份窗口日志的短名字（后台确认线程里用）。"""
    _log_window(message)


def _window_hung(hwnd: int) -> bool:
    """窗口还在，但不回消息——微信自己卡死时就是这样。

    为什么单独判一下（2026-11-30 22:50 那次）：窗口从托盘叫出来了，可连着六次
    「找不到搜索框」，十二秒后搬运工直接断线。两种原因长得一模一样：
    控件换了样子（UIA 找错），和微信整个不响应（UIA 什么都读不到）。
    前者等它一会儿就好，后者只能人工关掉重开——日志里得能分出是哪种。
    """
    if not hwnd:
        return False
    try:
        if not win32gui.IsWindow(hwnd):
            return False
    except Exception:
        return False
    try:
        win32gui.SendMessageTimeout(
            hwnd, win32con.WM_NULL, 0, 0, win32con.SMTO_ABORTIFHUNG | win32con.SMTO_BLOCK, 800
        )
        return False
    except Exception:
        return True  # 超时 = 不回话 = 卡住了


_LOCK = threading.RLock()
_DB = None
_UIA = None
_WATERMARKS: dict[str, int] = {}
_PRIMED = False

# 水位落盘：否则服务重启会把停机期间收到的消息当成历史跳过
# 2026-12-06 开源：路径改由 home() 推导
WATERMARK_FILE = str(data("wechat-watermarks.json"))

# 解出来的图片统一放这里，方便鱼用 read_image 看
# 2026-12-06 开源：路径改由 home() 推导
MEDIA_DIR = str(project("media", "inbound"))
_DOWNLOADER = None

# 群消息正文前缀：`wxid_xxx:\n内容`（也可能是 `12345@chatroom:`）。
# 4.x 的 real_sender_id 不可靠，发送者只能从这里认。
_GROUP_SENDER_RE = re.compile(r"^(wxid_[0-9a-zA-Z_-]+|[0-9]{3,}@chatroom):[ \t]*\r?\n?")


def _split_group_sender(content: str) -> tuple[str, str]:
    """把群消息的「发送者: 正文」拆开。拆不出就返回 ("", 原文)。"""
    text = content or ""
    match = _GROUP_SENDER_RE.match(text)
    if not match:
        return "", text
    return match.group(1), text[match.end():]


# 引用回复（在群里/私聊里「长按 → 引用」再回）在 4.x 里是一条 appmsg type=57：
#   <appmsg><title>他这次回的话</title>…<refermsg><content>被引用的原话</content>
#   <fromusr>wxid_xxx</fromusr><displayname>昵称</displayname></refermsg></appmsg>
# 不解析它，她只知道有人回了句话，不知道在回谁、回哪句——听着就像插话。
# 表情包消息的正文是一条 XML：
#   <msg><emoji ... md5="3bee..." len="11556"
#        cdnurl="http://vweixinf.tc.qq.com/...&amp;filekey=..." aeskey="..."/>
# md5 是这张表情的稳定指纹（同一个表情永远是同一个 md5），cdnurl 能直接下到原图。
# 有了这两样就不用截屏了：认一次、记一次，之后只报 id。
_EMOJI_MD5_RE = re.compile(r'md5="([0-9a-fA-F]{32})"')
_EMOJI_CDN_RE = re.compile(r'cdnurl="([^"]+)"')


def _parse_emoji_xml(content: str) -> tuple[str, str]:
    """从表情消息的 XML 里取（md5, cdnurl）。取不到就返回空串。"""
    raw = content or ""
    md5 = _EMOJI_MD5_RE.search(raw)
    url = _EMOJI_CDN_RE.search(raw)
    return (
        md5.group(1).lower() if md5 else "",
        url.group(1).replace("&amp;", "&") if url else "",
    )


_REFERMSG_RE = re.compile(r"<refermsg>(.*?)</refermsg>", re.S)
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S)
_REF_CONTENT_RE = re.compile(r"<content>(.*?)</content>", re.S)
_FROMUSR_RE = re.compile(r"<fromusr>(.*?)</fromusr>", re.S)
_DISPLAYNAME_RE = re.compile(r"<displayname>(.*?)</displayname>", re.S)
_CDATA_RE = re.compile(r"^<!\[CDATA\[(.*?)\]\]>$", re.S)


def _unwrap(value: str) -> str:
    """去掉 CDATA 外壳和空白。"""
    text = (value or "").strip()
    match = _CDATA_RE.match(text)
    if match:
        text = match.group(1).strip()
    return text


def _split_quote(content: str) -> dict | None:
    """把一条引用回复拆成「这次说的话」和「被引用的那句话」。

    返回 None 表示这不是引用消息。被引用的可能是图片/表情（content 是 XML），
    那种只留一句「一条消息」，别把 XML 漏给她。
    """
    raw = content or ""
    if "<refermsg>" not in raw:
        return None

    block = _REFERMSG_RE.search(raw)
    referral = block.group(1) if block else ""
    title_match = _TITLE_RE.search(raw)
    body = _unwrap(title_match.group(1)) if title_match else ""

    quoted_match = _REF_CONTENT_RE.search(referral)
    quoted = _unwrap(quoted_match.group(1)) if quoted_match else ""
    if not quoted or quoted.startswith("<"):
        quoted = "一条消息"

    from_match = _FROMUSR_RE.search(referral)
    name_match = _DISPLAYNAME_RE.search(referral)

    return {
        "text": body,
        "quote_text": quoted,
        "quote_from": _unwrap(from_match.group(1)) if from_match else "",
        "quote_name": _unwrap(name_match.group(1)) if name_match else "",
    }


def _self_names(db: WeChatDB) -> set[str]:
    """我在群里可能被 @ 的几种写法。

    微信群里 @ 的是「群昵称」，库里不一定有；这里拿到的是昵称/备注/微信号，
    够用——真 @ 了通常会带昵称。多给几个名字只会更宽松，不会误判别人。
    """
    names: set[str] = set()
    try:
        info = db.get_self_info() or {}
        for key in ("nick_name", "remark", "alias", "username"):
            value = str(info.get(key) or "").strip()
            if value:
                names.add(value)
    except Exception:
        pass
    return names


def _mentions_me(text: str, names: set[str]) -> bool:
    """这条群消息有没有 @ 我。"""
    if not text or not names:
        return False
    if "@所有人" in text or "@All" in text:
        return True
    for name in names:
        if f"@{name}" in text:
            return True
    return False


def _load_watermarks() -> dict[str, int]:
    try:
        with open(WATERMARK_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return {str(k): int(v) for k, v in data.items()}
    except Exception:
        return {}


def _save_watermarks() -> None:
    try:
        os.makedirs(os.path.dirname(WATERMARK_FILE), exist_ok=True)
        temp = WATERMARK_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(_WATERMARKS, handle, ensure_ascii=False)
        os.replace(temp, WATERMARK_FILE)
    except Exception:
        # 水位存不下来最多是重复处理，不能因此中断收发
        pass


def _get_downloader():
    """MediaDownloader 要扫微信内存拿解密钥匙，所以只能在提权进程里用。"""
    global _DOWNLOADER
    if _DOWNLOADER is None:
        from wechatauto.media import MediaDownloader

        os.makedirs(MEDIA_DIR, exist_ok=True)
        _DOWNLOADER = MediaDownloader(_get_db(), save_dir=MEDIA_DIR)
    return _DOWNLOADER


def _shot_name(chat_id: str) -> str:
    """截屏文件名。纯函数，不碰磁盘——只为能被测。

    为什么带毫秒和随机：秒级时间戳会撞名，同一个会话里截两次，
    后一张就把前一张覆盖掉，等于丢图。
    """
    safe = re.sub(r"[^0-9A-Za-z_@.-]", "_", str(chat_id or ""))[:60] or "unknown"
    return f"chat-{safe}-{int(time.time() * 1000)}-{secrets.token_hex(2)}.png"


def capture_chat(chat_id: str) -> dict:
    """截取聊天窗口右侧（会话区），作为取不到原图时的兜底。

    为什么这条路可靠：它完全不碰 .dat 解密和内存扫钥匙，
    只要微信窗口在，图就在屏幕上。代价是要把会话切到前台。

    2026-12-06：截图前必须用 current_chat() 核对目标。以前 open_chat 失败被
    吞掉、直接截「当前画面」——那可能是上一个会话，她拿着别人的截图回话。
    """
    if not isinstance(chat_id, str) or not chat_id.strip():
        return {"ok": False, "error": "chat_id 不能为空"}

    try:
        import win32gui
        from PIL import ImageGrab

        uia = _get_uia()
        hwnd = int(uia.hwnd)

        try:
            opened = bool(uia.open_chat(chat_id))
        except Exception as exc:  # noqa: BLE001
            opened = False
            _log_window(f"截屏打开会话异常：{type(exc).__name__}: {exc}")
        time.sleep(1.0)

        current = _chat_title(uia)
        if not current:
            _log_window(f"截屏放弃：读不出当前会话名（目标 {chat_id}）")
            return {"ok": False, "error": "读不出当前会话，无法确认截的是谁"}
        expected = _expected_chat_names(chat_id)
        if current not in expected:
            _log_window(
                f"截屏放弃：当前是「{current}」，目标是「{chat_id}」"
                f"（open_chat={opened}，库里认得的名字={sorted(expected)}）"
            )
            return {
                "ok": False,
                "error": f"当前会话是「{current}」，不是目标「{chat_id}」，拒绝截屏",
            }

        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        if right - left < 200 or bottom - top < 200:
            return {"ok": False, "error": "微信窗口太小或不可见"}

        image = ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)
        width, height = image.size
        # 只留会话区（右侧），去掉会话列表和底部输入框
        image = image.crop((int(width * 0.42), 0, width, int(height * 0.86)))
        image.thumbnail((1000, 1600))

        os.makedirs(MEDIA_DIR, exist_ok=True)
        path = os.path.join(MEDIA_DIR, _shot_name(chat_id))
        image.save(path)
        return {"ok": True, "path": path}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def download_image(chat_id: str, local_id: int, timeout: float = 25.0) -> dict:
    """把一条图片消息解密并落盘，返回路径。

    硬超时：MediaDownloader 第一次要扫微信内存找钥匙，可能长时间不返回。
    它一卡住，同一个会话的队列就全堵死，所以宁可放弃这一张，也不能冻住她。
    """
    box: dict = {}

    def work() -> None:
        try:
            os.makedirs(MEDIA_DIR, exist_ok=True)
            box["path"] = _get_downloader().download_image(chat_id, int(local_id), save_dir=MEDIA_DIR)
        except Exception as exc:  # noqa: BLE001
            box["error"] = f"{type(exc).__name__}: {exc}"

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout)

    if thread.is_alive():
        return {"ok": False, "error": f"解密超时（超过 {int(timeout)} 秒，图片可能还没下载完整）"}
    if box.get("error"):
        return {"ok": False, "error": box["error"]}
    path = box.get("path")
    if not path:
        return {"ok": False, "error": "解密失败，或图片还没下载完整"}
    return {"ok": True, "path": str(path)}


def _error(message: str) -> RuntimeError:
    return RuntimeError(message)


def _get_db() -> WeChatDB:
    global _DB

    if _DB is not None:
        return _DB

    account = (os.environ.get("WECHAT_ACCOUNT") or "").strip() or None
    accounts = list_accounts()

    if len(accounts) > 1 and not account:
        raise _error("检测到多个微信账号目录，请设置 WECHAT_ACCOUNT，避免账号串线")

    try:
        db = WeChatDB(account=account)
    except Exception as exc:
        raise _error(f"微信本地数据库不可用: {type(exc).__name__}: {exc}") from exc

    if account and db.account != account:
        raise _error("WeChatDB 未绑定指定 WECHAT_ACCOUNT，已拒绝继续")

    _DB = db
    # 2026-12-06 修：库绑定好之后再看一眼已经选定的窗口，别等消息发出去才发现是另一个号。
    # 只在主人显式指定了 WECHAT_HWND（多开场景）时查；单窗口沿用原来的行为，不加延迟。
    # 核对必须在 _DB 赋值之后、返回之前做完：对不上直接抛，不让半个状态留在缓存里。
    bound_hwnd = getattr(_UIA, "hwnd", None)
    if bound_hwnd and (os.environ.get("WECHAT_HWND") or "").strip():
        try:
            _check_window_account(int(bound_hwnd), db.account)
        except Exception:
            _DB = None
            raise
    return db


# ---------------------------------------------------------------------------
# 2026-12-06 修：窗口 ↔ 账号绑定
#
# 多开时两个 Weixin.exe 各登录一个号、各有一个主窗。以前 `_get_uia` 只挑
# 「面积最大」的那个，而库里绑的是 WECHAT_ACCOUNT 指定的号：A 的库 + B 的窗口
# 时，数据库确认查到的是 A，消息却发进了 B，成功失败都看不出来。现在
#   ① 多实例且没给 WECHAT_HWND → 直接报错（文件头本来就承诺过）；
#   ② 给 WECHAT_HWND 时，按该窗口进程的登录 wxid 与 WECHAT_ACCOUNT 核对。
# 进程 → 账号复用 wechatauto 读主密钥时现成的「进程 cfg → wxid」路径，
# 不另写一套内存扫描；读不到（权限不足）就记日志、按主人的显式指定继续，
# 绝不在「认不出」的时候自己猜一个。
# ---------------------------------------------------------------------------
_PID_ACCOUNT: dict[int, str | None] = {}


def _window_pid(hwnd: int) -> int:
    try:
        return int(win32process.GetWindowThreadProcessId(hwnd)[1])
    except Exception:
        return 0


def _pid_account(pid: int) -> str | None:
    """这个微信进程登录的是哪个号（wxid），认不出返回 None。"""
    if not pid:
        return None
    if pid in _PID_ACCOUNT:
        return _PID_ACCOUNT[pid]
    account = None
    try:
        from wechatauto.db import extract_master_key_from_cfg

        got = extract_master_key_from_cfg(pid)
        if got and len(got) >= 3 and got[2]:
            account = str(got[2]).strip() or None
    except Exception as exc:  # noqa: BLE001
        _log_window(f"读进程 {pid} 的登录账号失败：{type(exc).__name__}: {exc}")
        account = None
    _PID_ACCOUNT[pid] = account
    return account


def _account_matches(window_account: str, db_account: str) -> bool:
    """窗口侧的 wxid 与 db.account（wxid + 4 位哈希后缀）是不是同一个号。"""
    def key(value: str) -> str:
        return re.sub(r"_\w{4}$", "", (value or "").strip().lower())

    left, right = key(window_account), key(db_account)
    if not left or not right:
        return False
    return left == right or left.startswith(right + "_") or right.startswith(left + "_")


def _bound_account() -> str | None:
    """当前打算绑定的账号：环境变量优先；库已经初始化过就用库里的。"""
    account = (os.environ.get("WECHAT_ACCOUNT") or "").strip() or None
    if account:
        return account
    return getattr(_DB, "account", None)


def _check_window_account(hwnd: int, account: str | None) -> None:
    """窗口登录的号必须和要用的库是同一个，对不上就报错，宁可不发。"""
    if not account:
        # 库还没绑定、环境变量也没指定：没有对照物，等 _get_db 绑好再查。
        return
    window_account = _pid_account(_window_pid(hwnd))
    if not window_account:
        _log_window(f"窗口 {hwnd} 的登录账号读不到（进程权限不足），按显式 WECHAT_HWND 继续")
        return
    if not _account_matches(window_account, account):
        raise _error(
            f"窗口 {hwnd} 登录的是 {window_account}，但数据库绑定的是 {account}；"
            "已拒绝继续（用这个窗口会把消息发到另一个号）。"
            "请把 WECHAT_HWND 换成该账号的窗口，或把 WECHAT_ACCOUNT 改成这个窗口的账号。"
        )
    _log_window(f"窗口 {hwnd} 账号核对通过：{window_account}")


def _pick_window(candidates: list[int]) -> int:
    """从候选主窗里挑一个；多个微信实例又没显式指定时直接报错。

    同一进程的多窗口（主窗 + 独立聊天窗）仍按面积取第一个：那是一个号，没有
    串号问题，行为与修改前一致。不同进程 = 不同登录账号，必须由主人指定。
    """
    if not candidates:
        raise _error("未找到可访问的微信主窗口")

    pids: list[int] = []
    for hwnd in candidates:
        pid = _window_pid(hwnd)
        if pid not in pids:
            pids.append(pid)

    if len(pids) > 1:
        detail = "、".join(f"{hwnd}(pid {_window_pid(hwnd)})" for hwnd in candidates)
        raise _error(
            f"检测到 {len(pids)} 个微信实例（窗口: {detail}），无法确认哪个窗口对应"
            f" WECHAT_ACCOUNT 绑定的账号。请显式设置 WECHAT_HWND=<要用窗口的句柄>"
            f"（任务管理器/Spy++ 里能查到，十进制或 0x 十六进制都行），并确认该窗口"
            f"登录的号与 WECHAT_ACCOUNT 一致；不指定就会串号，所以宁可不发。"
        )

    if len(candidates) > 1:
        _log_window(f"检测到 {len(candidates)} 个窗口（同一进程 {pids[0]}），取 {candidates[0]}")
    return candidates[0]


def _weixin_pids() -> set[int]:
    """找出 Weixin.exe 的进程号。枚举窗口时要靠它认「这是微信的窗」。

    GetModuleFileNameEx 要 PROCESS_VM_READ，只给 LIMITED_INFORMATION 时会拿到空串
    （以前就是这样，结果一个 pid 都认不出来）。两条路都试，实在不行交给上层按
    「Qt 窗口 + 标题叫微信」兜底。
    """
    pids: set[int] = set()
    try:
        import win32process

        for pid in win32process.EnumProcesses():
            if not pid:
                continue
            exe = ""
            for access in (
                win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ,
                win32con.PROCESS_QUERY_LIMITED_INFORMATION,
            ):
                try:
                    handle = win32api.OpenProcess(access, False, pid)
                except Exception:
                    continue
                try:
                    exe = win32process.GetModuleFileNameEx(handle, 0) or ""
                except Exception:
                    exe = ""
                finally:
                    try:
                        win32api.CloseHandle(handle)
                    except Exception:
                        pass
                if exe:
                    break
            if os.path.basename(exe).lower() in {"weixin.exe", "wechat.exe"}:
                pids.add(int(pid))
    except Exception:
        return set()
    return pids


def _hidden_wechat_hwnds() -> list[int]:
    """微信的顶层窗口，**包括收进托盘时那个隐藏的**，按面积从大到小。

    为什么要这个：wechatauto 的窗口挑选只认「可见」窗口。微信收进托盘后它一个都
    看不到，发送就报「未找到可访问的微信主窗口」。可窗口其实还在，叫出来就能用。
    """
    pids = _weixin_pids()
    found: list[tuple[int, int]] = []

    def visit(hwnd, _):
        try:
            _thread, pid = win32process.GetWindowThreadProcessId(hwnd)
            title = win32gui.GetWindowText(hwnd) or ""
            klass = win32gui.GetClassName(hwnd) or ""
            # 微信 4.x 主窗是 Qt 窗口（class 形如 Qt51514QWindowIcon，标题「微信」）；
            # 3.x 是 WeChatMainWndForPC。认出来的才往下走。
            looks_main = (
                "MainWindow" in klass
                or "WeChatMainWndForPC" in klass
                or title in {"微信", "Weixin", "WeChat"}
                or (klass.startswith("Qt") and title in {"微信", "Weixin"})
            )
            if not looks_main:
                return True
            if pids and pid not in pids:
                return True
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            found.append((max(0, right - left) * max(0, bottom - top), hwnd))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(visit, None)
    except Exception:
        return []
    found.sort(reverse=True)
    return [hwnd for _area, hwnd in found]


def _reveal_window(hwnd: int, timeout: float = 4.0) -> bool:
    """把收进托盘的微信窗口叫出来。

    实测（微信 4.x / Qt）：ShowWindow(SW_SHOW/SW_SHOWNORMAL/SW_SHOWNA) 一律无效，
    SetWindowPos 跨进程被拒（权限不足），**只有 WM_SYSCOMMAND / SC_RESTORE 管用**。
    所以按这个顺序试，谁能让它可见就停。
    """
    try:
        for attempt in (
            lambda: win32gui.SendMessage(hwnd, win32con.WM_SYSCOMMAND, win32con.SC_RESTORE, 0),
            lambda: win32gui.ShowWindow(hwnd, win32con.SW_SHOW),
            lambda: win32gui.ShowWindow(hwnd, win32con.SW_RESTORE),
        ):
            if win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd):
                return True
            try:
                attempt()
            except Exception:
                pass
            deadline = time.monotonic() + 1.2
            while time.monotonic() < deadline:
                if win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd):
                    return True
                time.sleep(0.1)
        return win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd)
    except Exception:
        return False


def window_ready() -> dict:
    """现在能不能发消息（微信窗口调不调得出来）。主动开口前先问一句，省一次模型调用。"""
    try:
        with _LOCK:
            hwnd = _get_uia().hwnd if getattr(_get_uia(), "hwnd", None) else None
        return {"ok": True, "hwnd": hwnd}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _restore_window(hwnd: int, timeout: float = 3.0) -> bool:
    """把最小化的窗口还原。

    实测：跨进程调用 ShowWindow(SW_RESTORE) 不生效（IsIconic 一直是 1），
    必须发 WM_SYSCOMMAND / SC_RESTORE 才行。
    """
    if not win32gui.IsIconic(hwnd):
        return True

    try:
        win32gui.SendMessage(hwnd, win32con.WM_SYSCOMMAND, win32con.SC_RESTORE, 0)
    except Exception:
        return False

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not win32gui.IsIconic(hwnd):
            return True
        time.sleep(0.1)

    return not win32gui.IsIconic(hwnd)


def _get_uia() -> WeChatUIA:
    global _UIA

    hwnd_raw = (os.environ.get("WECHAT_HWND") or "").strip()

    try:
        if hwnd_raw:
            hwnd = int(hwnd_raw, 0)

            if not win32gui.IsWindow(hwnd):
                raise _error("WECHAT_HWND 不是有效窗口句柄")

            candidates = [hwnd]
        else:
            probe = WeChatUIA()
            candidates = probe._wechat_hwnds()

            if not candidates:
                # 微信可能被收进托盘了：窗口还在，只是不可见。叫出来再用，
                # 否则「主动开口」永远发不出去（收起来的时候发，正好全失败）。
                hidden = _hidden_wechat_hwnds()
                for hwnd_try in hidden:
                    if _reveal_window(hwnd_try):
                        candidates = [hwnd_try]
                        _log_window(f"从托盘里叫出了微信窗口 {hwnd_try}")
                        break

            if not candidates:
                raise _error("未找到可访问的微信主窗口")

            # 2026-12-06 修：以前这里静默取面积最大的窗口，两个号同时登录时会
            # 「用 A 的库、往 B 的窗口里发」。现在多实例未显式指定就报错。
            hwnd = _pick_window(candidates)

        if not win32gui.IsWindowVisible(hwnd):
            raise _error("微信窗口不可见")

        if win32gui.IsIconic(hwnd):
            # 发消息需要窗口可操作：自动还原；还原不了才报错。
            if not _restore_window(hwnd):
                raise _error("微信窗口已最小化，且自动还原失败")

        if hwnd_raw:
            # 2026-12-06 修：显式指定的窗口也要核对账号，别把 A 的库连到 B 的窗口。
            _check_window_account(hwnd, _bound_account())

        uia = WeChatUIA(hwnd=hwnd)

        if uia._find_main() is None:
            # 控件树没物化：必须先用库自己的「热激活」把 mmui 树点起来。
            # 之前漏了这一步，表现为「窗口在，但控件树不可用」，发送必然失败。
            try:
                from wechatauto.accessibility import AccessibilityGate

                AccessibilityGate._hot_activate_accessibility(hwnd, verify=True)
                time.sleep(0.6)
            except Exception as exc:  # noqa: BLE001
                raise _error(f"微信控件树物化失败: {type(exc).__name__}: {exc}") from exc

        if uia._find_main() is None:
            raise _error("微信窗口存在，但 UIAutomation 控件树不可用")

        _UIA = uia
        return uia

    except RuntimeError:
        raise
    except Exception as exc:
        raise _error(f"微信窗口检查失败: {type(exc).__name__}: {exc}") from exc


def _latest_seq(db: WeChatDB, chat_id: str) -> int:
    """取该会话当前最新的 sort_seq。

    注意不能拿 get_new_messages(since_seq=0, limit=1) 来取——那是**升序**的，
    返回的是最旧一条，当水位会把历史消息全放出来。
    get_messages 是降序的，limit=1 才是最新。
    """
    try:
        rows = db.get_messages(chat_id, limit=1)
    except Exception:
        return 0
    return int(rows[0].get("sort_seq") or 0) if rows else 0


def _confirm_in_db(
    db: WeChatDB,
    chat_id: str,
    text: str,
    since_seq: int,
    timeout: float = 2.5,
) -> bool:
    """发完之后查本地库：有没有一条更新的、内容对得上的消息。

    为什么需要：UIA 那边只能证明「窗口里出现了这行字」，
    微信偶尔会出现「界面有了、库里没有」的样子（图片尤其常见）。
    查一次库才敢说「对方真的收到了」。

    查不到不等于失败——库有延迟，也可能这版微信压根不落库。
    所以这里只是「加强确认」，不命中就退回原来的窗口回读结论。
    """
    expected = _compact(text)

    if not expected:
        return False

    deadline = time.monotonic() + max(0.0, float(timeout))

    while time.monotonic() < deadline:
        try:
            rows = db.get_new_messages(chat_id, since_seq=since_seq, limit=20)
        except Exception:
            rows = []

        for row in rows:
            content = _compact(str(row.get("content") or ""))

            if not content:
                continue

            # 群消息正文前面带「wxid_xxx:」，去掉再比
            if ":" in content[:64] and chat_id.endswith("@chatroom"):
                content = _compact(content.split(":", 1)[-1])

            if content == expected or expected in content:
                return True

        time.sleep(0.2)

    return False


def _confirm_in_db_async(
    db: WeChatDB,
    chat_id: str,
    text: str,
    since_seq: int,
    timeout: float = 3.0,
) -> None:
    """后台查一次库，确认这条到底落没落库；不阻塞发送。

    查到了记一行日志（以后统计「真到货率」用），查不到也记一行。
    起线程失败就当没这回事——绝不能让确认这件事本身把发送搞坏。
    """

    def work() -> None:
        try:
            ok = _confirm_in_db(db, chat_id, text, since_seq, timeout=timeout)
            _log(f"确认 {'db' if ok else 'window'} · {chat_id} · {_compact(text)[:24]}")
        except Exception as exc:  # noqa: BLE001
            _log(f"确认异常 {type(exc).__name__}: {exc}")

    try:
        threading.Thread(target=work, daemon=True, name="send-confirm").start()
    except Exception:  # noqa: BLE001
        pass


def _seq_before(db: WeChatDB, chat_id: str, cutoff_seconds: int) -> int:
    """找出 cutoff 之前最后一条消息的 sort_seq；用来按时间回补。"""
    try:
        rows = db.get_messages(chat_id, limit=200)
    except Exception:
        return 0
    older = [int(r.get("sort_seq") or 0) for r in rows if int(r.get("create_time") or 0) < cutoff_seconds]
    return max(older) if older else 0


def _prime(db: WeChatDB) -> None:
    """建立水位。

    规则（重要，别退回去）：
      1. 水位落过盘 → 接着上次的位置走，**停机期间收到的消息不会被跳过**；
      2. 设了 FEIYU_REPLAY_MINUTES → 从 N 分钟前补起；
      3. 第一次跑且没设回补 → 从最新开始（避免把几年历史全灌进来）。
    """
    global _PRIMED

    saved = _load_watermarks()
    replay_minutes = int(os.environ.get("FEIYU_REPLAY_MINUTES") or 0)
    cutoff = int(time.time()) - replay_minutes * 60 if replay_minutes > 0 else 0

    for session in db.get_sessions(limit=500):
        chat_id = str(session.get("username") or "")

        if not chat_id:
            continue

        if chat_id == db.wxid:
            continue

        if chat_id in saved:
            _WATERMARKS[chat_id] = saved[chat_id]
        elif cutoff:
            _WATERMARKS[chat_id] = _seq_before(db, chat_id, cutoff)
        else:
            _WATERMARKS[chat_id] = _latest_seq(db, chat_id)

    _PRIMED = True
    _save_watermarks()


# 非文本消息也要让她知道「对方发了什么」，否则她会回「你什么都没发」
_TYPE_TEXT = {
    "图片": "（对方发来一张图片）",
    "语音": "（对方发来一条语音）",
    "视频": "（对方发来一段视频）",
    "动画表情": "（对方发来一个表情包）",
    "位置": "（对方分享了一个位置）",
    "文件/链接/卡片": "（对方发来一个文件或链接）",
    "音视频通话": "（对方发起了音视频通话）",
    "红包": "（对方发来一个红包）",
}

# 第一次见到的会话最多往回补多久。退一格 = 最多多交付一条；只有这条确实很新
# 才退——老会话第一次落进 get_sessions 的窗口时，最新一条是几天前的，当历史跳过。
_NEW_CHAT_BACKFILL_SECONDS = 600


def _new_chat_watermark(db: WeChatDB, chat_id: str) -> int:
    """第一次见到的会话：水位取「上一条」，让那个人刚发的那条能出来。

    以前直接设成最新一条再 continue——等于把他第一次说的话划成历史，
    那个人刚发来的消息永远收不到（对方看起来就像被无视了）。
    """
    try:
        rows = db.get_messages(chat_id, limit=2)
    except Exception:
        return 0
    if not rows:
        return 0
    latest = int(rows[0].get("sort_seq") or 0)
    if latest <= 0:
        return 0
    try:
        newest_at = int(rows[0].get("create_time") or 0)
    except Exception:
        newest_at = 0
    if newest_at and time.time() - newest_at > _NEW_CHAT_BACKFILL_SECONDS:
        return latest  # 老会话：最新一条是历史，别翻出来
    return int(rows[1].get("sort_seq") or 0) if len(rows) > 1 else 0


def recv_new() -> list[dict]:
    """返回自上次调用以来的新消息（私聊和群聊都算）。首次调用只建立水位，返回空列表。

    群消息的坑（wechatauto 1.2.10 文档里写明了）：4.x 的 real_sender_id 不可靠，
    真正的发送者藏在正文前缀里，形如 ``wxid_xxx:\n内容``。所以群消息要先把
    前缀切掉，否则她会把「wxid_xxx: 你好」整句当内容读。
    """
    global _PRIMED

    with _LOCK:
        # 读消息只查本地数据库，不需要窗口——窗口最小化时也能收。
        # 只有发消息才需要 UIAutomation（见 send_text）。
        db = _get_db()

        if not _PRIMED:
            _prime(db)
            return []

        my_names = _self_names(db)
        groups: dict[str, str] = {}

        result: list[dict] = []

        def advance(chat_id: str, sequence: int) -> None:
            """水位只往前推，且只在「这一条交付完 / 决定不要」之后推。"""
            if sequence > _WATERMARKS.get(chat_id, 0):
                _WATERMARKS[chat_id] = sequence

        for session in db.get_sessions(limit=500):
            chat_id = str(session.get("username") or "")

            if not chat_id:
                continue

            if chat_id == db.wxid:
                continue

            is_group = chat_id.endswith("@chatroom")

            if chat_id not in _WATERMARKS:
                # 第一次见到的会话：退一格，保证刚发来的第一条能交付
                _WATERMARKS[chat_id] = _new_chat_watermark(db, chat_id)
                _save_watermarks()
                continue

            try:
                rows = db.get_new_messages(chat_id, since_seq=_WATERMARKS[chat_id], limit=200)
            except Exception as exc:  # noqa: BLE001
                # 一个会话读失败不能带走整轮：别的会话该收的还得收
                _log_window(f"读取会话失败，跳过 {chat_id}：{type(exc).__name__}: {exc}")
                continue

            for row in rows:
                sequence = int(row.get("sort_seq") or 0)

                row_type = str(row.get("type") or "")
                content = str(row.get("content") or "")
                quote_box: dict | None = None

                # 群消息：发送者藏在正文前缀里（4.x 的 real_sender_id 不可靠）
                group_sender = ""
                if is_group:
                    group_sender, content = _split_group_sender(content)

                sender_id = group_sender or str(row.get("sender_username") or "").strip()

                # 这一条要不要，先判掉：自己发的（群里 / 别的设备上发的）、认不出类型的。
                # 不要的也推进水位——它们本来就不交付，不该卡在水位上。
                unknown_type = not (
                    row_type == "文本"
                    or row_type in {"text", "Text"}
                    or row_type in _TYPE_TEXT
                )
                if sender_id == db.wxid or unknown_type:
                    advance(chat_id, sequence)
                    continue

                if not sender_id:
                    sender_id = chat_id

                try:
                    if row_type == "文本" or row_type in {"text", "Text"}:
                        body_text = content
                    else:
                        raw = content.strip()
                        # 引用回复在库里算「文件/链接/卡片」，但它其实是一条文本
                        quote = _split_quote(raw)
                        if quote is not None:
                            body_text = quote["text"] or "（引用了一条消息）"
                            quote_box = quote
                        # 占位符（[图片 md5=...]）和原始 XML（<msg>...）都没有信息量，
                        # 直接用类型描述，别把 XML 漏给她
                        else:
                            extra = "" if not raw or raw.startswith("[") or raw.startswith("<") else f"：{raw}"
                            body_text = _TYPE_TEXT[row_type] + extra

                    # 表情包：库里这条 XML 里带 md5 + cdnurl，能直接认出是哪个表情、
                    # 还能把原图下下来。所以它不走「截屏给她看」，走「按 id 认人」。
                    emoji_md5 = ""
                    emoji_url = ""
                    if row_type == "动画表情":
                        emoji_md5, emoji_url = _parse_emoji_xml(str(row.get("content") or ""))
                        if emoji_md5:
                            body_text = f"（对方发来一个表情包 id={emoji_md5[:8]}）"

                    # 图片走"看图"这条；表情包只在她要看的时候才看图（省 token）
                    is_image = row_type == "图片"
                    is_sticker = bool(emoji_md5)

                    try:
                        sender_name = db.get_nickname(sender_id)
                    except Exception:
                        sender_name = sender_id

                    if is_group:
                        # 群名缓存起来：每个群一次查询就够，别每条消息都问库
                        if chat_id not in groups:
                            try:
                                groups[chat_id] = str(db.get_nickname(chat_id) or chat_id)
                            except Exception:
                                groups[chat_id] = chat_id
                        chat_name = groups[chat_id]
                    else:
                        chat_name = str(sender_name or sender_id)

                    item = {
                        "chat_id": chat_id,
                        "sender_id": sender_id,
                        "sender_name": str(sender_name or sender_id),
                        "chat_name": chat_name,
                        "text": body_text,
                        "at": int(row.get("create_time") or 0) * 1000,
                        "chat_type": "group" if is_group else "private",
                        "kind": "image" if is_image else "text",
                    }

                    if quote_box:
                        quoted_from = str(quote_box.get("quote_from") or "")
                        item["quote_text"] = quote_box.get("quote_text") or ""
                        if quoted_from and quoted_from == db.wxid:
                            item["quote_mine"] = True
                            item["quote_from"] = ""
                        else:
                            item["quote_mine"] = False
                            name = str(quote_box.get("quote_name") or "")
                            if not name and quoted_from:
                                try:
                                    name = str(db.get_nickname(quoted_from) or "")
                                except Exception:
                                    name = ""
                            item["quote_from"] = name or quoted_from
                    if is_group:
                        # 没 @ 她的时候，她要不要插话，由权限网关的 2 号开关定
                        item["at_me"] = _mentions_me(body_text, my_names)
                    if is_image:
                        item["local_id"] = int(row.get("local_id") or 0)
                    if is_sticker:
                        item["kind"] = "sticker"
                        item["emoji_md5"] = emoji_md5
                        item["emoji_url"] = emoji_url
                    elif not is_image and row_type == "文件/链接/卡片" and not quote_box:
                        # 49 号里混着链接、小程序卡片和真文件，这儿分不出来；
                        # 只标一个「可能是文件」，落盘那边会再按「盘上真多了个文件」确认。
                        item["kind"] = "file"
                    result.append(item)
                except Exception as exc:  # noqa: BLE001
                    # 单条出问题就地跳过：不能让一条坏消息把整个会话（甚至整轮）带走
                    _log_window(f"跳过消息 {chat_id}/{sequence}：{type(exc).__name__}: {exc}")

                # 交付（或明确跳过）之后才推进水位：先推进后交付，中途异常就丢话
                advance(chat_id, sequence)

            if rows:
                # 每处理完一个会话立刻落盘：进程重启不会重放整批，中途异常也只
                # 丢这一条，不会整批丢
                _save_watermarks()

        _save_watermarks()
        return result


def _latest_window_text(uia: WeChatUIA) -> str:
    message_list = uia._message_list()

    if message_list is None:
        return ""

    rows = []

    for child in list(message_list.GetChildren()):
        try:
            class_name = str(getattr(child, "ClassName", "") or "")

            if class_name.startswith("mmui::Chat") and class_name not in {
                "mmui::ChatItemView",
                "mmui::ChatSystemInfoItemView",
            }:
                rows.append(child)
        except Exception:
            continue

    if not rows:
        return ""

    def bottom(item) -> int:
        try:
            return int(item.BoundingRectangle.bottom)
        except Exception:
            return 0

    last_row = max(rows, key=bottom)

    values = [str(getattr(last_row, "Name", "") or "")]

    try:
        values.extend(
            str(getattr(child, "Name", "") or "") for child in last_row.GetChildren()
        )
    except Exception:
        pass

    return "".join(value for value in values if value)


def _compact(text: str) -> str:
    return "".join(str(text).split())


# 发送后回读：不再赌「最后一条气泡就是刚发的那条」。
#
# 原来的判据（只看最后一条）两种方向都会骗人：
#   - 对面正好回话 / 列表滚动 / 新行还没实例化 → 最后一条不是我们发的 → 判失败，
#     bridge 叫醒窗口再发一遍，对面收到两遍；
#   - 重复内容（比如连着「嗯」）时旧气泡就是最后一条 → 回车被吞也判成功 → 丢话。
# 现在的判据：发送前记下末尾若干条的指纹（文本 + 底边），发送后只认「新出现的行」。
_SENT_WAIT_SECONDS = 3.0
_SENT_SCAN_ROWS = 12


def _norm_bubble(text: str) -> str:
    """气泡比对用的归一化：折叠空白，并把 [微笑] 这类表情码折成占位符。

    和输入框比对用的是同一套规则（``WeChatUIA._compare_norm``）：消息气泡里的
    表情既可能是字面 ``[微笑]``、也可能已经是 U+FFFC 占位符，两侧都折算才对得上。
    """
    try:
        return WeChatUIA._compare_norm(text)
    except Exception:
        return _compact(text)


def _window_rows(uia, limit: int = _SENT_SCAN_ROWS) -> list[dict]:
    """读消息列表末尾若干条气泡：``[{"text": 原文, "bottom": 底边}]``，按位置升序。

    只用控件树、不做 OCR：每条气泡控件自己带着完整原文和矩形位置。
    读不到（控件树没物化 / 正在重绘）返回空列表，由调用方决定退化成什么判据。
    """
    try:
        message_list = uia._message_list()
    except Exception:
        return []
    if message_list is None:
        return []
    try:
        children = list(message_list.GetChildren())
    except Exception:
        return []

    rows: list[dict] = []
    for child in children:
        try:
            class_name = str(getattr(child, "ClassName", "") or "")
            if not class_name.startswith("mmui::Chat") or class_name in {
                "mmui::ChatItemView",
                "mmui::ChatSystemInfoItemView",
            }:
                continue
            values = [str(getattr(child, "Name", "") or "")]
            try:
                values.extend(
                    str(getattr(grand, "Name", "") or "") for grand in child.GetChildren()
                )
            except Exception:
                pass
            text = "".join(value for value in values if value)
            if not text:
                continue
            try:
                bottom = int(child.BoundingRectangle.bottom)
            except Exception:
                bottom = 0
            rows.append({"text": text, "bottom": bottom})
        except Exception:
            continue

    if not rows:
        return []
    rows.sort(key=lambda row: row["bottom"])
    return rows[-max(1, int(limit)):]


def _bubble_hits(rows: list[dict], wanted: str) -> int:
    """末尾这些气泡里，有几条含这句话（归一化后按包含比）。"""
    if not wanted:
        return 0
    return sum(1 for row in rows if wanted in _norm_bubble(row["text"]))


# 只缓存核对过的会话。缓存失效时仍须确认目标，不能把消息发到相似名字。
_OPEN_CHAT: dict = {}
_OPEN_CHAT_TTL = 90.0
_BUILTIN_CHAT_NAMES = {"filehelper": "文件传输助手"}

# 点完搜索结果后，等标题切过来的总预算。以前只读一次、等 0.7 秒：
# 切换动画 + 右侧面板重建慢一点就判「会话打不开」，发送直接失败。
_CHAT_CONFIRM_SECONDS = 3.0


def _chat_title(uia) -> str:
    try:
        return (uia.current_chat() or "").strip()
    except Exception:
        return ""


def _expected_chat_names(chat_id: str) -> set[str]:
    """这个会话在标题栏里可能显示成的名字（username / 备注 / 群名 / 内置名）。

    截图核对用：只和 current_chat() 比，所以宁可放宽一点——认错了的代价是
    把上一个会话的画面当成目标的画面交给她（这正是要防的那件事）。
    """
    names: set[str] = set()
    builtin = _BUILTIN_CHAT_NAMES.get(chat_id)
    if builtin:
        names.add(builtin)
    value = str(chat_id or "").strip()
    if value:
        names.add(value)
    try:
        nickname = str(_get_db().get_nickname(chat_id) or "").strip()
    except Exception:
        nickname = ""
    if nickname:
        names.add(nickname)
    return names


def _wait_for_chat_title(uia, expected: str, timeout: float = _CHAT_CONFIRM_SECONDS) -> bool:
    """等标题切到目标：0.1 秒一读，切到了立刻返回，不白等满预算。"""
    deadline = time.monotonic() + timeout
    while True:
        if _chat_title(uia) == expected:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.1, remaining))


def _close_chat_search(uia) -> None:
    """关掉搜索弹层。不关的话它盖在会话列表上，后面的点击/截图全歪。

    新版 wechatauto 自己有 ``_close_search_popup``；没有就退化成清空搜索框。
    这是收尾动作，任何一步失败都不能抛，免得把真正的失败原因盖掉。
    """
    try:
        closer = getattr(uia, "_close_search_popup", None)
        if closer is not None:
            closer()
            return
    except Exception:
        pass
    try:
        box = uia._search_box(getattr(uia, "_win", None))
        if box is not None:
            uia._set_text(box, "")
    except Exception:
        pass


def _chat_search_terms(db, chat_id: str) -> list[str]:
    preferred = _BUILTIN_CHAT_NAMES.get(chat_id)
    if not preferred:
        try:
            preferred = db.get_nickname(chat_id)
        except Exception:
            preferred = None
    preferred = (preferred or "").strip()
    if not preferred or preferred == chat_id:
        return [chat_id]
    if chat_id.startswith("wxid_") or chat_id.endswith("@chatroom"):
        return [preferred]
    return [preferred, chat_id]


def _confirmed_chat_result(db, chat_id: str, keyword: str, results):
    """从搜索结果里挑出目标那一行，返回 (row, cacheable)；一个都认不出返回 None。

    2026-12-06：同名结果不唯一时**不再直接放弃**。以前 `len(matches) != 1` 就
    返回 None，两个人同名 / 群联系人里重名时，那个会话永远打不开。现在退化为
    「点第一行，再用 current_chat() 核对标题」——核对只认标题，所以这种命中
    一律 cacheable=False：标题相同、人未必相同，不能拿它当「下次不用再搜」的凭据。
    """
    expected_aid = "search_item_" + chat_id
    expected_name = next(
        (row["name"] for row in results if row["aid"] == expected_aid), keyword
    )
    matches = [row for row in results if row["name"] == expected_name]
    if not matches:
        return None

    row = next((item for item in matches if item["aid"] == expected_aid), matches[0])
    if _BUILTIN_CHAT_NAMES.get(chat_id) == expected_name:
        return row, True

    try:
        owners = {
            hit["username"]
            for hit in db.search_contact(expected_name)
            if (hit.get("remark") or hit.get("nick_name") or "").strip() == expected_name
        }
    except Exception:
        owners = set()
    if owners and chat_id not in owners:
        # 这个名字在库里属于别人，不能点
        return None
    title_is_unique = owners == {chat_id}
    if row["aid"] == expected_aid or title_is_unique:
        return row, title_is_unique
    # 名字对得上、但库里认不出/认不全是谁（同名、或库里没这个人）：
    # 点第一行，靠点击后的标题核对确认，且不留「下次免搜」的凭据。
    return row, False


def _open_chat_smart(uia, db, chat_id: str, force_search: bool = False) -> tuple[bool, str]:
    """复用已确认的会话，或只搜索可识别的联系人名称。"""
    if not uia.ensure_window():
        _forget_open_chat()
        _log_window("会话搜索失败：窗口不可用")
        return False, "重新搜索"

    current = _chat_title(uia)
    if (
        not force_search
        and _OPEN_CHAT.get("chat_id") == chat_id
        and _OPEN_CHAT.get("hwnd") == uia.hwnd
        and time.monotonic() - _OPEN_CHAT["at"] < _OPEN_CHAT_TTL
        and current
        and current == _OPEN_CHAT["name"]
    ):
        return True, "复用当前会话"
    _forget_open_chat()

    win = uia._win
    if win.ClassName in CHAT_WINDOW_CLASSES:
        native_id = win.AutomationId or ""
        if native_id == "ChatSingleWindow" + chat_id and current:
            return True, "复用当前会话"
        _log_window("会话搜索失败：独立窗口和目标不一致")
        return False, "重新搜索"
    if win.ClassName in HISTORY_WINDOW_CLASSES:
        _log_window("会话搜索失败：当前是聊天记录窗口")
        return False, "重新搜索"

    uia.back_to_chat_tab()
    box = uia._search_box(uia._win, expand=True)
    if box is None:
        if _window_hung(getattr(uia, "hwnd", 0)):
            _log_window("会话搜索失败：微信卡住了（窗口在，但不响应）——要手动关掉微信重开")
            return False, "微信卡住"
        _log_window("会话搜索失败：找不到搜索框")
        return False, "重新搜索"

    started = time.monotonic()
    for attempt, keyword in enumerate(_chat_search_terms(db, chat_id), 1):
        if not uia._set_text(box, keyword):
            uia._paste_into(box, keyword, clear=True)
        time.sleep(0.4)
        results = uia._collect_results(keyword)
        match = _confirmed_chat_result(db, chat_id, keyword, results)
        if match is None and results:
            # 下拉框可能还展示着上一轮的结果。等它刷新，读两次也只输入一次。
            time.sleep(0.25)
            match = _confirmed_chat_result(db, chat_id, keyword, uia._collect_results(keyword))
        if match is None:
            continue
        row, cacheable = match
        if not cacheable and current == row["name"]:
            _log_window("会话搜索失败：无法分辨同名的当前会话")
            _close_chat_search(uia)
            return False, "重新搜索"
        if not uia._click_ctrl(row["cell"]):
            _log_window("会话搜索失败：点不动搜索结果")
            _close_chat_search(uia)
            return False, "重新搜索"
        if not _wait_for_chat_title(uia, row["name"]):
            # 名字不唯一时也可能点了同名的另一个人：标题核对是唯一防线，
            # 核对不上就算失败，绝不把消息发出去。
            _log_window(
                f"会话搜索失败：点完 {_CHAT_CONFIRM_SECONDS:.0f}s 内没切到「{row['name']}」"
            )
            _close_chat_search(uia)
            return False, "重新搜索"
        if cacheable:
            _OPEN_CHAT.update(chat_id=chat_id, name=row["name"], hwnd=uia.hwnd, at=time.monotonic())
        _log_window(f"会话搜索成功：第 {attempt} 个关键词，耗时 {time.monotonic() - started:.1f}s")
        return True, "重新搜索"

    # 一个都没认出来：把搜索弹层收掉，别让它盖着会话列表影响下一步
    _close_chat_search(uia)
    _log_window("会话搜索失败：没有可确认的唯一结果")
    return False, "重新搜索"


def _forget_open_chat() -> None:
    _OPEN_CHAT.clear()



def send_text(chat_id: str, text: str) -> dict:
    if not isinstance(chat_id, str) or not chat_id.strip():
        return {"ok": False, "error": "chat_id 不能为空"}

    if not isinstance(text, str) or not text:
        return {"ok": False, "error": "text 必须是非空字符串"}

    with _LOCK:
        try:
            uia = _get_uia()
            db = _get_db()

            opened, how = _open_chat_smart(uia, db, chat_id)
            if not opened:
                return {"ok": False, "error": "无法打开指定 chat_id 会话"}

            # 发之前记下水位：等下靠它判断「这条是不是真的进库了」
            base_seq = _latest_seq(db, chat_id)

            # 也记下窗口里现在有哪些气泡。发送后只认「新出现的那几条」，
            # 不再赌「最后一条就是刚发的」——那个判据会同时产生假失败和假成功。
            expected = _norm_bubble(text)
            before_rows = _window_rows(uia)
            before_hits = _bubble_hits(before_rows, expected)
            before_keys = {
                (_norm_bubble(row["text"]), row["bottom"]) for row in before_rows
            }

            sent = uia.send_text(text)
            if not sent and not getattr(uia, "_send_attempted", False):
                _forget_open_chat()
                if how == "复用当前会话":
                    opened, _ = _open_chat_smart(uia, db, chat_id, force_search=True)
                    if opened:
                        sent = uia.send_text(text)
                if not sent and not getattr(uia, "_send_attempted", False):
                    _forget_open_chat()
                    return {"ok": False, "error": "wechatauto.send_text 返回失败，未确认已发送"}

            # 严格校验：只认窗口里读回来的内容。数据库读回只能作诊断，
            # 因为库有延迟，拿它当成功依据会放过“其实没发出去”的情况。
            deadline = time.monotonic() + _SENT_WAIT_SECONDS

            while time.monotonic() < deadline:
                rows = _window_rows(uia)

                if rows and before_rows:
                    # 有控件树、也有发送前基线，才敢只认「新出现的行」：
                    # 发送后比发送前多出来的、内容对得上的那条，才是刚发的。
                    hits = _bubble_hits(rows, expected)
                    fresh_hit = any(
                        expected in _norm_bubble(row["text"])
                        and (_norm_bubble(row["text"]), row["bottom"]) not in before_keys
                        for row in rows
                    )
                    if expected and (hits > before_hits or (before_hits == 0 and fresh_hit)):
                        return _send_success(db, chat_id, text, base_seq, "row")
                    time.sleep(0.1)
                    continue

                # 没拍到基线、或控件树这会儿读不到（改版/重绘）：只能退回
                # 「最后一条」这个老判据。它认不出重复内容，所以只当兜底，不当确证。
                actual = _compact(_latest_window_text(uia))
                compact_expected = _compact(text)
                if actual and (
                    actual == compact_expected
                    or actual.endswith(compact_expected)
                    or compact_expected in actual
                ):
                    return _send_success(db, chat_id, text, base_seq, "last-bubble")

                time.sleep(0.1)

            _forget_open_chat()  # 回读对不上，别再信这个缓存
            # 回车已经按过了：这条很可能已经发出去了。标成「可能已发」，
            # 让调用方可别因为「回读没读到」就再发一遍（对面会收到两遍）。
            return {
                "ok": False,
                "error": "发送调用成功，但窗口里没读到这条（可能已经发出去了，别再补发）",
                "ambiguous": True,
                "already_pressed": True,
            }

        except Exception as exc:
            _forget_open_chat()
            return {"ok": False, "error": f"发送失败: {type(exc).__name__}: {exc}"}


def _send_success(db, chat_id: str, text: str, base_seq: int, how: str) -> dict:
    """窗口里确认到了这条：续命会话缓存 + 丢一个后台查库，然后立刻返回。"""
    # 发成功了，把缓存续命：连着发几条都不用再搜
    if _OPEN_CHAT.get("chat_id") == chat_id:
        _OPEN_CHAT["at"] = time.monotonic()
    # 再查一次库：窗口里看见 ≠ 真的进了对方会话。
    # 但**不能等**——查库最多要 2.5 秒，等它就是每条消息都慢两秒多。
    # 所以丢到后台去查，查到只记一行日志；发送立刻返回。
    _confirm_in_db_async(db, chat_id, text, base_seq)
    return {"ok": True, "error": None, "confirmed": "pending", "how": how}


_GUI = None


def _get_gui():
    """坐标+OCR 那套发送器，只有「引用」用它（UIA 里没有引用这条路）。

    单独一个对象、单独一把锁，别和 _get_uia() 抢同一个状态。
    """
    global _GUI
    if _GUI is None:
        from wechatauto.guia import WeChatGUI  # noqa: PLC0415 - 用到才导入

        _GUI = WeChatGUI()
        # 这台机器的微信在负坐标的第二块屏上（x < 0）。库里的截图没带 all_screens，
        # 负坐标一截就是空白，OCR 什么都读不到 —— 引用自然永远「找不到那句话」。
        from PIL import ImageGrab  # noqa: PLC0415

        _GUI._grab_screen = lambda box=None: ImageGrab.grab(bbox=box, all_screens=True)
    return _GUI


def _locate_in_history(gui, target_text: str, max_scrolls: int = 10) -> bool:
    """在消息列表里按原文找那条，找到了列表就停在它那儿。

    为什么比滚轮瞎翻强：微信的消息列表是控件，每条控件自己带着**完整原文**
    和矩形位置（`ChatItemView.Name`）。所以「认字」这一步可以不做 OCR——
    换行、空格都不影响，也不用猜往上翻几屏，翻到找不到为止。
    找到之后交给原来的右键引用流程（它只需要那条在屏幕上），收尾再把列表
    滚回底部。
    """
    wanted = str(target_text or "").replace(" ", "").strip()
    if not wanted:
        return False
    try:
        uia = gui._get_uia()
        if uia is None:
            return False
        hit = uia.find_in_message_list(
            lambda _cn, name: wanted in str(name or "").replace(" ", ""),
            max_scrolls=max_scrolls,
        )
        return hit is not None
    except Exception:
        return False


def _back_to_latest(gui) -> None:
    try:
        gui._get_uia().scroll_message_list_to_bottom(6)
    except Exception:
        pass


def send_quote(chat_id: str, text: str, target_text: str = "") -> dict:
    """引用某条消息再发出去。

    微信没给程序留「引用这条」的接口，只能模拟人：把那条弄到屏幕上，
    右键它、点「引用」、再打字发送。target_text 是要引的那条的原文；
    留空就引最近一条。

    **只认一次字。** 实测一次认字加菜单要十几秒（日志里两次失败是 15s、19s），
    所以这里不留「多试几轮」——多试一轮就是把回复拖到半分钟。
    折行、老消息这些「认不出来」的情况，改用控件定位：消息列表每条控件都带着
    完整原文和位置，按原文滚到那条就行，不用认字。
    """
    if not isinstance(chat_id, str) or not chat_id.strip():
        return {"ok": False, "error": "chat_id 不能为空"}
    if not isinstance(text, str) or not text:
        return {"ok": False, "error": "text 必须是非空字符串"}

    target = str(target_text or "").strip()

    with _LOCK:
        try:
            gui = _get_gui()

            # 要引具体某条时，先把会话开好，后面所有动作都留在这个会话里做。
            # 中途再「重新打开会话」会把滚到的位置弹回底部，白找。
            opened = False
            if target:
                try:
                    opened = bool(gui.open_chat(chat_id))
                except Exception:
                    opened = False

            if opened:
                if not _locate_in_history(gui, target):
                    # 控件里也没有：可能不是文字消息，或者控件树这会儿不可用。
                    # 那就当它就在最新一屏，按原来的路子认一次。
                    _back_to_latest(gui)
                try:
                    result = gui.quote_msg(text, who=None, target_text=target, verify=True)
                except Exception:
                    result = None
                _back_to_latest(gui)
            else:
                result = gui.quote_msg(text, who=chat_id, target_text=(target or None), verify=True)

            # 引用那条路自己点侧栏、自己搜，会话停在哪儿我们说了不算，
            # 走完就把缓存作废，别让下一条普通发送赌错窗口。
            _forget_open_chat()
            if result is not None and result.is_success:
                return {"ok": True, "error": None}

            error = str((result.get("message") if result is not None else "") or "引用发送失败")
            # 「已经点了发送但没确认」是最坑的一种：这条其实可能已经发出去了。
            # 桥接看到失败会退回普通发，于是群里会出现两遍（引用一遍、正文一遍）。
            # 所以这里先回读一眼最新那条，像就当作发出去了，别让它再补一遍。
            ambiguous = ("已操作发送" in error) or ("未确认" in error) or ("发送前检查" in error)
            if ambiguous and text.strip():
                try:
                    latest = _latest_window_text(_get_uia()) or ""
                    if text.strip()[:40] in latest:
                        return {"ok": True, "error": None, "how": "引用后回读确认"}
                except Exception:
                    pass
            return {"ok": False, "error": error, "ambiguous": ambiguous}
        except Exception as exc:
            return {"ok": False, "error": f"引用发送失败: {type(exc).__name__}: {exc}"}


def send_image(chat_id: str, path: str) -> dict:
    """发一张本地图片。

    路线：UIA 打开会话（会话定位不走 OCR），再把文件放进剪贴板
    （CF_HDROP 粘贴路线，微信会自己把它当图片消息插进输入框），回车发出。
    失败要说清卡在哪一步，不许静默返回一个 False 了事。
    """
    if not isinstance(chat_id, str) or not chat_id.strip():
        return {"ok": False, "error": "chat_id 不能为空", "how": "参数"}
    if not isinstance(path, str) or not path.strip():
        return {"ok": False, "error": "path 必须是非空字符串", "how": "参数"}

    image_path = os.path.abspath(path)
    if not os.path.isfile(image_path):
        return {"ok": False, "error": f"文件不存在：{image_path}", "how": "参数"}

    with _LOCK:
        try:
            uia = _get_uia()
            db = _get_db()
            opened, how = _open_chat_smart(uia, db, chat_id)
            if not opened:
                return {"ok": False, "error": "无法打开指定 chat_id 会话", "how": "找窗口"}

            gui = _get_gui()
            # who=None：会话已经由 UIA 打开，这里只做剪贴板粘贴 + 发送，不再点侧栏。
            # verify_chat=chat_id：告诉校验「去哪个会话的库里找这张图」。以前只传
            # who=None，校验会回落到「自己」的会话里找，永远找不到 → 每张图都报
            # 「图片已操作发送，但数据库未确认」。
            result = gui.send_image(image_path, None, verify=True, verify_chat=chat_id)
            if result.is_success:
                return {"ok": True, "error": None, "how": "剪贴板粘贴"}
            error = str(result.get("message") or "图片发送失败")
            if ("未确认" in error) or ("已操作发送" in error):
                # 图已经粘进输入框、回车也已经按了，只是库里还没查到（大图上传慢、
                # 库落盘有延迟）。这不算失败：当失败会让桥接再发一遍，对面收到两张。
                _log_window(f"发图未在库里确认，按已发处理：{chat_id} {os.path.basename(image_path)}")
                return {
                    "ok": True,
                    "error": None,
                    "how": "剪贴板粘贴",
                    "verified": "unconfirmed",
                    "ambiguous": True,
                }
            _forget_open_chat()  # 发失败，别让下一条再赌这个缓存
            return {
                "ok": False,
                "error": error,
                "how": "剪贴板粘贴",
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"图片发送失败: {type(exc).__name__}: {exc}", "how": "异常"}
