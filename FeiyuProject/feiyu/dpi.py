"""高分屏适配：让这个窗口在 100% / 125% / 150% / 200% 缩放下都一样清楚、不切字。

为什么需要（2026-11-28 发现）：主人那台是 200% 缩放（物理 2880×1800，程序只看到
1440×900）。Tk 默认不是 DPI 感知的，Windows 会把整个窗口当成位图拉大两倍——
字发虚，而且按像素写死的尺寸全都不准了。

三条规矩：
  1. **在创建 Tk 之前**声明 DPI 感知，否则 Windows 已经替我们拉伸过了；
  2. 声明之后，1 个 Tk 像素 = 1 个物理像素，所以窗口尺寸要按缩放倍率放大；
  3. 字体用「磅」而不是像素，Tk 会按 DPI 自己换算——写像素字体的地方都要跟别人一样乖。

开源时要照顾的几种情况：
  · 100%：一切照旧；
  · 125% / 150%：Windows 最常见的笔记本设置；
  · 200% / 250%：4K 屏，常见于台式；
  · 多显示器不同缩放：按 PerMonitorV2 声明，窗口移到哪块屏就按那块屏的倍率；
  · 非 Windows：直接跳过，不做任何假设。
"""

from __future__ import annotations

import os
import sys

_awareness_done = False


def enable() -> str:
    """声明 DPI 感知。必须在创建任何窗口之前调用。返回用上了哪种方式（给人看）。"""
    global _awareness_done
    if _awareness_done:
        return "already"
    _awareness_done = True
    if os.name != "nt":
        return "skipped"
    try:
        import ctypes

        user32 = ctypes.windll.user32
        # PerMonitorV2：窗口跨屏时按各自倍率渲染（Windows 10 1703+）
        try:
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return "per-monitor-v2"
        except Exception:  # noqa: BLE001
            pass
        # 次选：Per-Monitor（Win 8.1+）
        try:
            if user32.SetProcessDpiAwareness(2) == 0:
                return "per-monitor"
        except Exception:  # noqa: BLE001
            pass
        # 兜底：系统级
        try:
            if user32.SetProcessDPIAware():
                return "system"
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass
    return "failed"


def scale(root) -> float:
    """当前屏幕的缩放倍率：100% = 1.0、200% = 2.0。拿不到就当 1.0。"""
    try:
        dpi = float(root.winfo_fpixels("1i"))
        return max(1.0, round(dpi / 96.0, 2))
    except Exception:  # noqa: BLE001
        return 1.0


def apply(root) -> float:
    """把 Tk 的字体换算调对。返回缩放倍率。"""
    factor = scale(root)
    try:
        # tk scaling 的单位是「每磅多少像素」，默认按 96 DPI 算 = 1.333。
        # 设成 dpi/72 之后，用磅指定的字在 200% 屏上依然是「看起来那么大」。
        dpi = float(root.winfo_fpixels("1i"))
        root.tk.call("tk", "scaling", dpi / 72.0)
    except Exception:  # noqa: BLE001
        pass
    return factor


def px(root, base: int) -> int:
    """按设计尺寸（96 DPI 下的像素）算实际像素。"""
    return max(1, int(round(base * scale(root))))


def fit(window, root, *, min_width: int = 0, min_height: int = 0) -> None:
    """按内容需要的最小尺寸开窗，不写死像素。

    先 update_idletasks 让 Tk 算好需要的宽度，再据此设 geometry——
    这样字体变大、提示文字变长都不会被切掉。
    """
    try:
        window.update_idletasks()
        width = max(px(root, min_width), window.winfo_reqwidth())
        height = max(px(root, min_height), window.winfo_reqheight())
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        width = min(width, int(screen_w * 0.92))
        height = min(height, int(screen_h * 0.92))
        window.geometry(f"{width}x{height}")
        window.minsize(px(root, 480), px(root, 320))
    except Exception:  # noqa: BLE001
        pass


def describe(root) -> str:
    factor = scale(root)
    return f"{int(factor * 100)}%（{int(float(root.winfo_fpixels('1i')))} DPI）"
