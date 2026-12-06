r"""保证同一时间只有一个「鱼」的控制面板。

为什么要有这个：双击图标是人的本能，点三下就开三个窗口，每个窗口都觉得自己
是主人。点了「启动」的那个会先把桥接拉起来，另外两个按「启动」时报「已经在跑」，
看着像坏了——实际上是三个面板在抢同一个库、同一个搬运工端口。

名字用 Local\ 前缀：同一台机器、同一个登录会话里唯一，不用管理员权限。
"""

from __future__ import annotations

import ctypes

ERROR_ALREADY_EXISTS = 183
PANEL_MUTEX = "Local\\FeiyuFishPanel"
PANEL_TITLE = "鱼 · 服务控制"


class SingleInstance:
    """拿一个命名互斥体；拿不到说明已经有一个在跑。"""

    def __init__(self, name: str = PANEL_MUTEX) -> None:
        self.name = name
        self._handle = 0
        self.already_running = False

    def acquire(self) -> bool:
        try:
            kernel32 = ctypes.windll.kernel32
            self._handle = kernel32.CreateMutexW(None, False, self.name)
            self.already_running = kernel32.GetLastError() == ERROR_ALREADY_EXISTS
            if self.already_running:
                # 别人的现场，别替它占着：留着这个句柄会让「已经开着的那个」关掉后
                # 互斥体仍然存在，下一个窗口就以为还有人跑。
                kernel32.CloseHandle(self._handle)
                self._handle = 0
            return not self.already_running
        except Exception:  # noqa: BLE001 - 拿不到就当没有别的实例，别把人挡在外面
            self.already_running = False
            return True

    def release(self) -> None:
        try:
            if self._handle:
                ctypes.windll.kernel32.ReleaseMutex(self._handle)
                ctypes.windll.kernel32.CloseHandle(self._handle)
        except Exception:
            pass
        self._handle = 0


def focus_existing(title: str = PANEL_TITLE) -> bool:
    """把已经开着的那个窗口拎到前面来。找不到就返回 False。"""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if not hwnd:
            return False
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def window_responsive(title: str = PANEL_TITLE, timeout_ms: int = 800) -> bool:
    """那个窗口还在、而且还能收消息吗？

    为什么要问这一句：关面板不是一按就没——要停桥接、叫停搬运工、等后台线程，
    实测能拖 4~9 秒。这段时间窗口可能已经没了，可互斥体还在上一个进程手里。
    只看互斥体就会以为"已经在跑"，人看到的就是「双击没反应」。
    发一个空的 WM_NULL 过去：能回话 = 窗口真活着；回不了 = 正在收尾/卡死。
    """
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if not hwnd:
            return False
        # 2026-12-06 修：on_close 第一步就 withdraw()，但 HWND 和标题还在，
        # WM_NULL 照样回「活着」——四秒收尾期里双击还会 focus 一下再退出，
        # 看着就是「双击没反应」。不可见就算在收尾。
        if not user32.IsWindowVisible(hwnd):
            return False
        WM_NULL = 0x0000
        SMTO_ABORTIFHUNG = 0x0002
        result = ctypes.c_size_t(0)
        ok = user32.SendMessageTimeoutW(
            hwnd,
            WM_NULL,
            0,
            0,
            SMTO_ABORTIFHUNG,
            timeout_ms,
            ctypes.byref(result),
        )
        return bool(ok)
    except Exception:
        return False