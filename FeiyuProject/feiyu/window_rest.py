"""微信窗口的层级：该置顶的时候置顶，主人说要降下来才降。

为什么要这个：uiautomation 每次操作微信都会把它设成置顶窗口（WS_EX_TOPMOST），
主人反而利用这一点——他要微信一直压在最上面（微信桥摸窗口靠这个稳住）。
所以默认「保持置顶」，只有面板上把「置顶」勾掉，才清掉这个标志。
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# 64 位下 HWND 是指针：不给 SetWindowPos 声明 argtypes，HWND_NOTOPMOST(-2)
# 会被当成 32 位 int 传进去，调用直接失败返回 0（而且不报错，很难看出来）。
user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008

HWND_NOTOPMOST = -2
HWND_TOPMOST = -1
SW_RESTORE = 9
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_NOOWNERZORDER = 0x0200

DEFAULT_KEYWORDS = ("微信", "Weixin", "WeChat")


def _is_wechat(title: str, keywords: tuple[str, ...] = DEFAULT_KEYWORDS) -> bool:
    """认窗口只认标题完全对得上的。

    以前是「标题里包含这些词就行」，结果微信桥自己的控制台窗口标题是
    `D:\\<安装目录>\\WeChatBridge\\.venv\\Scripts\\python.exe`，里面带 WeChat，
    被当成微信窗口数进去——统计说「找到 2 个、只有 1 个置顶」，看着像没权限，
    其实另一个是它自己。真要是那个控制台露出来，还会被一起钉到最上面。

    微信主窗口的标题就是「微信」（英文版 WeChat / Weixin），精确匹配足够，
    也顺带避开了 PixPin 这类同框架的别的程序。
    """
    return title.strip() in keywords


def _titles_and_classes(include_hidden: bool = False):
    found: list[tuple[int, str, str]] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, _lparam):
        if not include_hidden and not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if not length:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        found.append((hwnd, buffer.value, cls.value))
        return True

    user32.EnumWindows(callback, 0)
    return found


def count_windows(keywords: tuple[str, ...] = DEFAULT_KEYWORDS, include_hidden: bool = True) -> int:
    """数一下现在有几个微信窗口。

    默认连收进托盘的也算——置顶针对的就是同一批窗口，数出来才跟实际动过的对得上。
    日志里带上这个数，下次一看就知道是「没找到窗口」还是「钉了但没成」。
    """
    return sum(1 for _hwnd, title, _cls in _titles_and_classes(include_hidden=include_hidden) if _is_wechat(title, keywords))


def clear_topmost(keywords: tuple[str, ...] = DEFAULT_KEYWORDS) -> int:
    """清掉微信窗口的置顶标志，返回改了几个。失败返回 0，不抛异常。

    连收进托盘的窗口也一起清：微信点了「×」会缩到托盘里，那时候窗口只是
    IsWindowVisible=0，还在。只清看得见的那批，等于「关上不撤置顶」。
    """
    changed = 0
    try:
        for hwnd, title, cls in _titles_and_classes(include_hidden=True):
            matched = _is_wechat(title, keywords)
            if not matched:
                continue
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if not ex & WS_EX_TOPMOST:
                continue
            ok = user32.SetWindowPos(
                hwnd,
                HWND_NOTOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER,
            )
            if ok:
                changed += 1
    except Exception:  # noqa: BLE001 - 降级失败不能反过来影响退出
        return changed
    return changed


def set_topmost(keywords: tuple[str, ...] = DEFAULT_KEYWORDS) -> int:
    """把微信窗口设成置顶，返回这次真改了几个。失败返回 0，不抛异常。

    主人明确要它一直压在最上面（微信桥在底下摸窗口），所以这是「应有的状态」，
    不是临时效果。已经置顶的跳过，免得每轮都白调一次 SetWindowPos。

    连收进托盘的窗口也一起钉：微信点「×」只是把窗口藏起来（IsWindowVisible=0），
    窗口本身还在。只钉看得见的那批，主人一缩托盘就变成「没置顶」——
    而缩托盘恰恰是他最常干的事。隐藏窗口照样能设 WS_EX_TOPMOST，再露出来就是钉着的。
    """
    changed = 0
    try:
        for hwnd, title, _cls in _titles_and_classes(include_hidden=True):
            if not _is_wechat(title, keywords):
                continue
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if ex & WS_EX_TOPMOST:
                continue
            ok = user32.SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER,
            )
            if ok:
                changed += 1
    except Exception:  # noqa: BLE001 - 置顶失败不能反过来影响调用方
        return changed
    return changed


def main() -> int:
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "raise":
        ok = raise_window()
        print("抬到前面了" if ok else "没抬上来（可能她没开着，或者系统不放行）")
        return 0 if ok else 1
    changed = clear_topmost()
    print(f"降级了 {changed} 个窗口")
    return 0


def _pick_window(keywords: tuple[str, ...] = DEFAULT_KEYWORDS, include_hidden: bool = True) -> int:
    """挑微信那个主窗口：标题对得上、面积最大。没有就返回 0。

    为什么连看不见的也算：微信可以被收进托盘（窗口还在，只是 IsWindowVisible=0），
    这时候只找可见窗口就一个都找不到——主人刚退出面板、微信在托盘里，正是这种情形。
    """
    best = 0
    best_area = 0

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, _lparam):
        nonlocal best, best_area
        if not include_hidden and not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if not length:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        title = buffer.value
        if not _is_wechat(title, keywords):
            return True
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
        if area > best_area:
            best, best_area = hwnd, area
        return True

    try:
        user32.EnumWindows(callback, 0)
    except Exception:  # noqa: BLE001
        return 0
    return best


def raise_window(keywords: tuple[str, ...] = DEFAULT_KEYWORDS) -> bool:
    """把微信窗口提到前面来（顺手从最小化恢复）。成功返回 True。

    为什么要这个：她被置顶的时候永远压在最上面；不置顶以后又会被别的窗口盖住，
    主人得点一下才看得见。开面板那会儿把她抬到前面一次，之后就不再抢焦点。

    SetForegroundWindow 在跨进程、尤其目标进程权限更高时会被 Windows 拒绝，
    所以失败后走一次 AttachThreadInput：把自己的线程挂到当前前台线程上，
    这时系统才认「是同一个输入队列在请求」，才肯放行。
    """
    hwnd = _pick_window(keywords)
    if not hwnd:
        return False
    try:
        # 收在托盘里的时候窗口是「存在但看不见」，先叫它显形，再谈前后。
        if not user32.IsWindowVisible(hwnd):
            user32.ShowWindow(hwnd, SW_SHOW)
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL

        # 刚 ShowWindow 出来的窗口，系统常常还要一两个消息循环才肯让位，
        # 所以试三次；三次都不行再动 AttachThreadInput 那条重手段。
        for _ in range(3):
            if user32.SetForegroundWindow(hwnd) or user32.GetForegroundWindow() == hwnd:
                return True
            time.sleep(0.05)

        fg = user32.GetForegroundWindow()
        target_thread = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        my_thread = kernel32.GetCurrentThreadId()
        if target_thread and target_thread != my_thread:
            user32.AttachThreadInput(my_thread, target_thread, True)
            try:
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                user32.AttachThreadInput(my_thread, target_thread, False)

        if user32.GetForegroundWindow() == hwnd:
            return True
        # 最后一招：老 API，任务栏切换用的那条路，偶尔比 SetForegroundWindow 管用。
        try:
            user32.SwitchToThisWindow(hwnd, True)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.05)
        return bool(user32.GetForegroundWindow() == hwnd)
    except Exception:  # noqa: BLE001 - 抬不上来不影响发消息
        return False


if __name__ == "__main__":
    raise SystemExit(main())
