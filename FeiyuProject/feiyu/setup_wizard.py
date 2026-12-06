"""首次适配向导：装完第一次开面板时弹出来，把能自动找的都找好。

为什么放在程序里而不是安装器里：
    - 用户可能先装鱼鱼、后装 DSH（也可能是反的）
    - 依赖要联网，安装器里失败一次就整个装不下去
    - 换机器、换微信账号时，装完了还得能重新检测

这张窗只做四件事：
    1. 自动检测（DSH / 微信 / 依赖 / 管理者 / 模型）
    2. 一键补依赖
    3. 手动指定（DSH 目录、wxid）
    4. 重新检测

所有结果都写进 FeiyuProject\\data\\integration.json。
"""

from __future__ import annotations

import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk


def open_wizard(master, on_done=None) -> None:
    """打开适配向导。on_done(是否全部就绪) 会在关闭时回调。"""
    from . import integration

    font = None
    try:
        from .gui import FONT_UI

        font = FONT_UI
    except Exception:  # noqa: BLE001
        font = ("Microsoft YaHei UI", 9)

    win = tk.Toplevel(master)
    win.title("鱼鱼 · 首次适配")
    win.resizable(False, False)
    try:
        from .gui import set_window_icon

        set_window_icon(win)
    except Exception:  # noqa: BLE001
        pass

    body = tk.Frame(win, padx=18, pady=14)
    body.pack(fill="both", expand=True)

    tk.Label(
        body,
        text="先把它接上：DSH、微信、模型",
        font=(font[0], font[1] + 2, "bold"),
        anchor="w",
    ).pack(anchor="w")
    tk.Label(
        body,
        text="下面这些能自动找的我都去找，找不到的会告诉你怎么办。",
        font=font,
        fg="#666",
        anchor="w",
    ).pack(anchor="w", pady=(4, 10))

    status = tk.Text(body, width=64, height=11, font=font, wrap="word", relief="flat")
    status.pack(fill="both", expand=True)
    status.configure(state="disabled")

    def show(lines: list[str]) -> None:
        status.configure(state="normal")
        status.delete("1.0", "end")
        status.insert("1.0", "\n".join(lines))
        status.configure(state="disabled")

    def refresh() -> None:
        show(["正在检测…"])
        win.update_idletasks()

        def work() -> None:
            try:
                integration.auto_detect()
                problems = integration.missing_connections(auto=False)
            except Exception as exc:  # noqa: BLE001
                problems = [f"检测本身出错：{type(exc).__name__}: {exc}"]

            current = integration.settings()
            lines = []
            lines.append("DSH      " + ("已找到" if integration.dsh_command() else "没找到"))
            if integration.dsh_command():
                lines.append("         " + integration.dsh_command())
            wechat = integration.find_wechat()
            lines.append("微信     " + (f"读到 {len(wechat['accounts'])} 个账号" if wechat["accounts"] else "没连上"))
            for account in wechat["accounts"][:3]:
                lines.append("         " + account)
            missing = integration.missing_modules()
            lines.append("依赖     " + ("齐了" if not missing else "缺 " + "、".join(l for _m, _p, l in missing)))
            lines.append("模型     " + ("已填密钥" if _has_key() else "还没填"))
            lines.append("管理者   " + ("已绑定" if _owner() else "还没绑定"))
            lines.append("")
            if problems:
                lines.append("还差这些：")
                for item in problems:
                    lines.append("  · " + item)
            else:
                lines.append("都齐了，可以开始用了。")

            win.after(0, lambda: show(lines))

        threading.Thread(target=work, daemon=True).start()

    def fix_deps() -> None:
        ok, message = integration.install_missing()
        messagebox.showinfo("补依赖", message, parent=win)
        refresh()

    def pick_dsh() -> None:
        chosen = filedialog.askdirectory(title="选 DSH 安装目录（里面有 DSH NEXT.exe）", parent=win)
        if not chosen:
            return
        folder = Path(chosen)
        exe = None
        for name in ("DSH NEXT.exe", "DSH.exe", "DeepSeek Harness.exe", "dsh-desktop.exe"):
            if (folder / name).exists():
                exe = folder / name
                break
        if exe is None:
            # 文件名不认识的，就找名字里带 dsh/harness/deepseek 的 exe
            for item in folder.glob("*.exe"):
                low = item.name.lower()
                if any(word in low for word in ("dsh", "harness", "deepseek")):
                    exe = item
                    break
        if exe is None:
            # 还有一种是 exe 在上一层（用户选到了安装根目录的父目录）
            for item in folder.glob("*/*.exe"):
                low = item.name.lower()
                if any(word in low for word in ("dsh", "harness", "deepseek")):
                    exe = item
                    break
        if exe is None:
            messagebox.showerror(
                "不对", "这个目录里没找到 DSH 的可执行文件（DSH NEXT.exe / DeepSeek Harness.exe）。", parent=win
            )
            return
        integration.save({"dshExecutable": str(exe)})
        cli = integration.find_dsh_command(exe)
        if cli:
            integration.save({"dshCommand": str(cli)})
        refresh()

    def pick_account() -> None:
        wechat = integration.find_wechat()
        if not wechat["accounts"]:
            messagebox.showinfo("微信", "现在读不到账号，先把微信登上去再点。", parent=win)
            return
        sub = tk.Toplevel(win)
        sub.title("选微信账号")
        tk.Label(sub, text="用哪个账号当「她」的微信：", font=font).pack(padx=14, pady=(12, 6), anchor="w")
        box = tk.Listbox(sub, font=font, width=44, height=min(8, len(wechat["accounts"])))
        box.pack(padx=14, pady=(0, 10))
        for account in wechat["accounts"]:
            box.insert("end", account)

        def ok() -> None:
            selection = box.curselection()
            if selection:
                integration.save({"wechatAccount": wechat["accounts"][selection[0]]})
            sub.destroy()
            refresh()

        tk.Button(sub, text="就用这个", command=ok).pack(pady=(0, 12))
        sub.transient(win)
        sub.grab_set()

    def _has_key() -> bool:
        try:
            from .modelconfig import load as load_model

            return bool(load_model().get("apiKey"))
        except Exception:  # noqa: BLE001
            return False

    def _owner() -> bool:
        try:
            from .admin import AdminStore

            return bool(AdminStore().get_owner())
        except Exception:  # noqa: BLE001
            return False

    buttons = tk.Frame(body)
    buttons.pack(fill="x", pady=(12, 0))
    tk.Button(buttons, text="重新检测", width=10, command=refresh).pack(side="left")
    tk.Button(buttons, text="补依赖", width=10, command=fix_deps).pack(side="left", padx=6)
    tk.Button(buttons, text="选 DSH 目录", width=12, command=pick_dsh).pack(side="left", padx=6)
    tk.Button(buttons, text="选微信账号", width=12, command=pick_account).pack(side="left", padx=6)

    def close() -> None:
        ready = False
        try:
            ready = not integration.missing_connections(auto=False)
        except Exception:  # noqa: BLE001
            ready = False
        win.destroy()
        if callable(on_done):
            on_done(ready)

    def force() -> None:
        """不齐也先启动：连不上会自己报错，别在这儿挡死。"""
        try:
            integration.save({"forceStart": True})
        except Exception:  # noqa: BLE001
            pass
        win.destroy()
        if callable(on_done):
            on_done(True)

    tk.Button(buttons, text="不等了先启动", width=12, command=force).pack(side="right", padx=(0, 6))

    # 2026-12-06 修：以前点右上角的叉只是把窗口 destroy 掉，on_done 永远不回调——
    # 调用方在等这个窗口，人看着像「点了没反应」。现在关窗 = 走 close()，
    # 跟「按现状判断完再启动」同一套语义。
    try:
        win.protocol("WM_DELETE_WINDOW", close)
    except Exception:  # noqa: BLE001
        pass

    win.transient(master)
    try:
        from . import dpi

        win.update_idletasks()
        dpi.fit(win)
    except Exception:  # noqa: BLE001
        pass
    refresh()
