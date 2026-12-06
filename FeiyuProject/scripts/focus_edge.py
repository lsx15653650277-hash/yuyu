r"""把抖音的 Edge 窗口真的抬到最前面。

为什么 CDP 的 bringToFront 不够：
  它只是让那个「标签页」在前台，管不到 Windows 的窗口层级。
  浏览器窗口要是被别的程序盖着，主人看到的就是「打不开」「没反应」——
  实测截图截到的是盖在上面那个窗口，Edge 自己躲在后面。

做法（Windows 上唯一稳的几步）：
  1. ShowWindow(SW_RESTORE)：先取消最小化，不然抬了还是个小方块；
  2. SetForegroundWindow：正常途径抢前台，可能被系统拒绝；
    3. 把窗口设成置顶并保持，登录流程结束时由调用方恢复。

用法：python scripts\focus_edge.py [标题关键字]
退出码 0 表示抬上去了，1 表示没找到窗口。
"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

SW_RESTORE = 9
SW_SHOWMAXIMIZED = 3
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_SHOWWINDOW = 0x0040

user32.EnumWindows.argtypes = [
    ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM),
    wintypes.LPARAM,
]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsIconic.argtypes = [wintypes.HWND]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint
]


def douyin_pids() -> set[int]:
    """带 douyin-edge 的 msedge 进程号（用 CIM，psutil 看不全）。"""
    import subprocess

    out = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
            "Where-Object { $_.CommandLine -and $_.CommandLine -match 'douyin-edge' } | "
            "Select-Object -ExpandProperty ProcessId",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return {int(x) for x in out.stdout.split() if x.strip().isdigit()}


def main() -> int:
    keyword = sys.argv[1] if len(sys.argv) > 1 else "抖音"
    pids = douyin_pids()

    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, _lparam):
        length = user32.GetWindowTextLengthW(hwnd)
        if not length:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        title = buffer.value
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        area = (rect.right - rect.left) * (rect.bottom - rect.top)
        # 标题里有「抖音」，或者这个窗口属于我们的 Edge 进程，都算
        if keyword in title or pid.value in pids:
            if area > 200 * 200 and user32.IsWindowVisible(hwnd):
                found.append((area, hwnd, title, bool(user32.IsIconic(hwnd))))
        return True

    user32.EnumWindows(callback, 0)

    if not found:
        print("没找到抖音的浏览器窗口")
        return 1

    found.sort(reverse=True)
    area, hwnd, title, iconic = found[0]
    print(f"找到窗口 hwnd={hwnd} 标题={title!r} 最小化={iconic}")

    if iconic:
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.3)
    user32.ShowWindow(hwnd, SW_SHOWMAXIMIZED)
    time.sleep(0.2)

    ok = user32.SetForegroundWindow(hwnd)
    # 微信在登录期间会暂时让出置顶。Edge 保持置顶，避免窗口再次被微信盖住。
    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    time.sleep(0.15)
    if not ok:
        ok = user32.SetForegroundWindow(hwnd)

    foreground = user32.GetForegroundWindow()
    raised = foreground == hwnd
    print(f"SetForegroundWindow={ok} 现在前台是不是它={raised}")
    return 0 if raised else 2


if __name__ == "__main__":
    raise SystemExit(main())
