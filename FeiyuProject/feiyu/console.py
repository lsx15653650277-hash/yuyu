r"""桥接的输出：控制台和日志文件各一份。

以前面板把子进程的 stdout 重定向到文件，人只能看一个「读文件再显示」的窗口——
那是二道贩子，而且隔了一层，卡顿、丢行、编码都跟着来。
现在桥接跑在自己的控制台里：屏幕上那些字是它自己 print 的，同时抄一份进日志。

Windows 的老问题：控制台默认 GBK（cp936），她的花销里有「¥」，GBK 编不出来，
print 直接抛 UnicodeEncodeError，整轮模型调用就废了。所以进来先把代码页切到 UTF-8，
再让 Python 自己按 UTF-8 写。
"""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path


class Tee:
    """写一份到控制台，再写一份到文件。任何一边坏了都不能影响另一边。"""

    def __init__(self, console, path: Path) -> None:
        self.console = console
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a", encoding="utf-8", buffering=1)

    def write(self, text: str) -> int:
        if not text:
            return 0
        try:
            if self.console is not None:
                self.console.write(text)
                self.console.flush()
        except Exception:  # noqa: BLE001 - 控制台没了（关窗口）不能连累写文件
            self.console = None
        try:
            self.file.write(text)
            self.file.flush()
        except Exception:  # noqa: BLE001
            pass
        return len(text)

    def flush(self) -> None:
        for stream in (self.console, self.file):
            try:
                if stream is not None:
                    stream.flush()
            except Exception:
                pass

    def isatty(self) -> bool:
        return False

    def close(self) -> None:
        try:
            self.file.close()
        except Exception:
            pass


def prepare_console(title: str = "鱼 · 桥接（关掉这个窗口 = 她不干了）") -> None:
    """把控制台调成能显示中文和 ¥ 的样子，并给它一个能认出来的标题。"""
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleOutputCP(65001)
        kernel32.SetConsoleCP(65001)
        kernel32.SetConsoleTitleW(title)
    except Exception:  # noqa: BLE001 - 没有控制台（被重定向）就什么都不用做
        pass


def focus_console(prefix: str = "鱼 · 桥接") -> bool:
    """把那个真终端窗口拎到前面。没开着就返回 False。"""
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def callback(hwnd, _lparam):
            buffer = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buffer, 256)
            if buffer.value.startswith(prefix):
                found.append(hwnd)
                return False
            return True

        user32.EnumWindows(callback, 0)
        if not found:
            return False
        hwnd = found[0]
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:  # noqa: BLE001
        return False


def install(path: str | Path, title: str = "鱼 · 桥接（关掉这个窗口 = 她不干了）") -> Tee | None:
    """接管 stdout / stderr。调用一次就够。"""
    prepare_console(title)
    try:
        console = sys.__stdout__ or sys.stdout
    except Exception:
        console = None
    tee = Tee(console, Path(path))
    sys.stdout = tee  # type: ignore[assignment]
    sys.stderr = tee  # type: ignore[assignment]
    return tee