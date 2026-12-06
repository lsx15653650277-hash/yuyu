r"""抖音的「开关」：登录 / 退出，一次点击翻一面。

为什么单独拎出来一个模块：
  面板上那个按钮现在是个开关——登着的时候点一下就是退出，退着的时候点一下就是登录。
  「登着还是退着」不能去问采集服务（那一步上游要几十秒，面板会僵），
  本地看一眼 cookie 就够了：有 cookies.txt 且里面有 sessionid，就是登着的。

「退出」要退干净，不然下次点登录不会出二维码：
  1. 停采集服务（它读着 cookie 跑着）；
  2. 关掉那个专门用来登录的 Edge（带调试端口那个，不动主人平时用的浏览器）；
  3. 清掉 cookie 文件——本地那份，和 Edge 自己存的那份。
     只清本地那份没用：Edge 一打开还是自动登录，扫不了码。
  清之前都备份成 .bak，后悔了改回名字就能恢复。
"""

from __future__ import annotations

from .home import home, project

import shutil
import time
from pathlib import Path

ROOT = Path(project())
VENDOR = ROOT / "vendor" / "douyin"
COOKIES = VENDOR / "cookies.txt"
COOKIES_HEADER = VENDOR / "cookies_header.txt"
EDGE_PROFILE = ROOT / "data" / "browser" / "douyin-edge"
EDGE_COOKIES = EDGE_PROFILE / "Default" / "Network" / "Cookies"


def logged_in() -> bool:
    """本地看一眼就知道：有 cookies.txt 且里面有 sessionid。"""
    try:
        if not COOKIES.exists():
            return False
        return "sessionid" in COOKIES.read_text("utf-8", "replace")
    except Exception:  # noqa: BLE001 - 读不出来就当没登
        return False


def _backup_and_remove(path: Path) -> bool:
    """备份成 .bak 再删。删成功返回 True。"""
    if not path.exists():
        return False
    try:
        shutil.copy2(path, path.with_name(path.name + ".bak"))
        path.unlink()
        return True
    except Exception:  # noqa: BLE001 - 删不掉也不算致命，继续退别的
        return False


def stop_service() -> bool:
    """停掉跑在 18080 的采集服务。"""
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return False
    killed = False
    for proc in psutil.process_iter(["name", "pid"]):
        try:
            if (proc.info.get("name") or "").lower().startswith("douyin-mcp"):
                proc.kill()
                killed = True
        except Exception:  # noqa: BLE001
            continue
    # 名字对不上就按端口找
    if not killed:
        try:
            for conn in psutil.net_connections(kind="tcp"):
                if conn.laddr and conn.laddr.port == 18080 and conn.pid:
                    psutil.Process(conn.pid).kill()
                    killed = True
        except Exception:  # noqa: BLE001
            pass
    return killed


def close_edge() -> int:
    """只关我们自己那个带 douyin-edge 的 Edge，主人平时用的不碰。"""
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return 0
    closed = 0
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name not in ("msedge.exe", "msedgewebview2.exe"):
                continue
            cmd = " ".join(proc.info.get("cmdline") or [])
            if "douyin-edge" in cmd:
                proc.kill()
                closed += 1
        except Exception:  # noqa: BLE001
            continue
    return closed


def kill_login_scripts() -> int:
    """把还在跑的登录脚本收掉（面板可能要取消一次登录）。

    只认命令行里带 douyin_login.ps1 的 powershell，别的进程一律不碰。
    """
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return 0
    killed = 0
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name not in ("powershell.exe", "pwsh.exe"):
                continue
            cmd = " ".join(proc.info.get("cmdline") or [])
            if "douyin_login.ps1" in cmd:
                proc.kill()
                killed += 1
        except Exception:  # noqa: BLE001
            continue
    return killed


def pin_resume() -> dict:
    """恢复微信置顶。登录取消时也必须走提权搬运工。"""
    try:
        from .transport import WeChatHelperTransport

        return WeChatHelperTransport(spawn=False).pin_resume()
    except Exception as exc:  # noqa: BLE001
        return {"paused": True, "ok": False, "error": f"{type(exc).__name__}: {exc}"}


def logout() -> str:
    """退干净。返回一句能给主人看的结论。"""
    stopped = stop_service()
    time.sleep(1.0)
    closed = close_edge()
    time.sleep(0.8)
    local = _backup_and_remove(COOKIES)
    header = _backup_and_remove(COOKIES_HEADER)
    edge = _backup_and_remove(EDGE_COOKIES)

    bits = []
    bits.append("服务停了" if stopped else "服务本来就没跑")
    if closed:
        bits.append(f"关掉 {closed} 个浏览器进程")
    bits.append("cookie 清了" if (local or header or edge) else "本来就没有 cookie")
    return "已退出：" + "，".join(bits) + "。再点一下就能重新扫码登录。"


def available() -> tuple[bool, str]:
    """抖音采集器在不在。返回 (能不能用, 原因)；能用时原因给空串。"""
    try:
        vendor = Path(VENDOR)
    except Exception:  # noqa: BLE001
        return False, "找不到 vendor 目录"
    if not vendor.exists():
        return False, "没装抖音采集器"
    if not list(vendor.glob("douyin-mcp*.exe")):
        return False, "抖音采集器不在"
    return True, ""

