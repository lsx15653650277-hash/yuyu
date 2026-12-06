r"""在一个真控制台里跟一个正在写的文件。

为什么不用 PowerShell 的 `Get-Content -Wait`：它过一会儿就不跟了（主人实测），
而且中文编码要靠参数碰运气。自己写循环，按位置读，文件被截断从头再来，
每隔半秒看一眼——稳，也不会有编码惊喜。

用法：python -u -m feiyu.tail <文件> [窗口标题]
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from pathlib import Path


def _set_title(title: str) -> None:
    try:
        ctypes.windll.kernel32.SetConsoleTitleW(title)
    except Exception:
        pass


def _prepare_console() -> None:
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleOutputCP(65001)
        kernel32.SetConsoleCP(65001)
    except Exception:
        pass


def tail(path: Path, poll: float = 0.4, stop: object | None = None) -> None:
    print(f"—— 跟 {path.name}（Ctrl+C 或关窗口退出，不影响她）——", flush=True)
    position = 0
    while stop is None or not stop.is_set():  # type: ignore[union-attr]
        try:
            size = path.stat().st_size
        except OSError:
            time.sleep(poll)
            continue
        if size < position:  # 被截断（比如重置了日志），从头来
            position = 0
        if size > position:
            try:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    handle.seek(position)
                    chunk = handle.read()
                    position = handle.tell()
            except OSError:
                time.sleep(poll)
                continue
            if chunk:
                sys.stdout.write(chunk)
                sys.stdout.flush()
            continue
        time.sleep(poll)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("用法：python -m feiyu.tail <文件> [窗口标题]")
        return 2
    silent = os.environ.get("FEIYU_TAIL_SILENT") == "1"
    if not silent:
        _prepare_console()
    path = Path(args[0])
    _set_title(args[1] if len(args) > 1 else f"鱼 · {path.name}")
    try:
        tail(path)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())