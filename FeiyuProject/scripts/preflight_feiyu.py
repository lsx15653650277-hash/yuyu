"""开机前一眼看全：她的库、备份、账本、整理、会话、插件、端口。

用法：
    .venv\\Scripts\\python.exe scripts\\preflight_feiyu.py

只读不写。看到「✗」再去查，不要凭感觉。
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from feiyu.home import HOME, PROJECT  # noqa: E402

# 2026-12-06 开源：路径改由 home() 推导
DSH_HOME = HOME / "DSH_HOME"
PROFILE = DSH_HOME / "profiles" / "sdk"
SESSIONS = DSH_HOME / "sessions"
MEMORY_DB = PROJECT / "data" / "memory" / "feiyu.db"
BACKUP_DIR = PROJECT / "data" / "backup"
WALLET = PROJECT / "data" / "wallet.jsonl"
TIDY = PROJECT / "data" / "tidy"

OK = "✓"
BAD = "✗"
WARN = "!"

results: list[tuple[str, bool]] = []


def line(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok))
    print(f"  {OK if ok else BAD} {name}" + (f"  {detail}" if detail else ""))


def info(name: str, detail: str) -> None:
    print(f"  · {name}  {detail}")


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def memory_count(path: Path) -> int:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT COUNT(*) FROM thought").fetchone()
        return int(row[0])
    finally:
        conn.close()


def main() -> int:
    print(f"=== 开机前检查 · {datetime.now().strftime('%Y-%m-%d %H:%M')} ===\n")

    print("[记忆库]")
    if MEMORY_DB.exists():
        try:
            count = memory_count(MEMORY_DB)
            size = MEMORY_DB.stat().st_size
            mtime = datetime.fromtimestamp(MEMORY_DB.stat().st_mtime).strftime("%m-%d %H:%M")
            line("记忆库能读", True, f"{count} 条 · {size:,} 字节 · 改于 {mtime}")
        except Exception as exc:  # noqa: BLE001
            line("记忆库能读", False, f"{type(exc).__name__}: {exc}")
    else:
        line("记忆库存在", False, str(MEMORY_DB))

    print("\n[备份]")
    backups = sorted(BACKUP_DIR.glob("feiyu-*.db")) if BACKUP_DIR.exists() else []
    if backups:
        newest = max(backups, key=lambda p: p.stat().st_mtime)
        age_h = (datetime.now().timestamp() - newest.stat().st_mtime) / 3600
        line(
            "最近备份不超过 48 小时" if age_h < 48 else "最近备份超过 48 小时",
            age_h < 48,
            f"{newest.name} · {age_h:.0f} 小时前 · 共 {len(backups)} 份",
        )
    else:
        line("有备份", False, "一份都没有")
    state = BACKUP_DIR / "state.json"
    if state.exists():
        info("备份状态", state.read_text("utf-8").replace("\n", " ")[:120])

    print("\n[钱包账本]")
    if WALLET.exists():
        rows = [line for line in WALLET.read_text("utf-8").splitlines() if line.strip()]
        last = json.loads(rows[-1]) if rows else {}
        info("行数", str(len(rows)))
        info(
            "最后一笔",
            f"{last.get('session', '?')} · 输入 {int(last.get('hit', 0)) + int(last.get('miss', 0))} "
            f"· 输出 {last.get('out', 0)} · ${last.get('usd', 0)}",
        )
        line("账本能读", True)
    else:
        line("账本存在", False, str(WALLET))

    print("\n[整理]")
    for name, path, need in (
        ("请求目录", TIDY / "requests", True),
        ("快照目录", TIDY / "snapshots", True),
    ):
        if path.exists():
            line(name, True, f"{len(list(path.glob('*.json')))} 个文件")
        else:
            line(name, need, "还没建（她第一次提交时会建）")
    context = TIDY / "context.json"
    if context.exists():
        data = json.loads(context.read_text("utf-8"))
        raw = data.get("pct")
        if raw is None:
            info("记事本占用", "还不知道（她还没说过话）")
        else:
            info("记事本占用", f"{float(raw):.1f}%（提示门槛 50%，压缩门槛 80%）")
    admin = TIDY / "admin.json"
    info("整理开关", "关" if admin.exists() and json.loads(admin.read_text("utf-8")).get("enabled") is False else "开")
    current = TIDY / "current.json"
    if current.exists():
        info("已生效的整理", datetime.fromtimestamp(current.stat().st_mtime).strftime("%m-%d %H:%M"))

    print("\n[插件]")
    pkg = PROFILE / "package.json"
    if pkg.exists():
        data = json.loads(pkg.read_text("utf-8"))
        bundles = data.get("dsh", {}).get("profile", {}).get("bundles", [])
        for name in ("dsh-serene", "feiyu-wallet", "feiyu-tidy", "feiyu-diary", "feiyu-fence", "feiyu-clock"):
            line(f"{name} 在 bundles 里", name in bundles)
        deps = data.get("dependencies", {})
        for name in ("feiyu-wallet", "feiyu-tidy"):
            linked = name in deps and (PROFILE / "node_modules" / name).exists()
            line(f"{name} 链接存在", linked)
    else:
        line("profile package.json", False, str(pkg))

    print("\n[会话]")
    if SESSIONS.exists():
        lives = []
        for path in SESSIONS.rglob("feiyu-*"):
            file = path / "session.v4.jsonl.zstd"
            if file.exists():
                lives.append((path.name, file.stat().st_size, file.stat().st_mtime))
        if lives:
            for name, size, mtime in sorted(lives, key=lambda item: item[2], reverse=True):
                info(name, f"{size:,} 字节 · 改于 {datetime.fromtimestamp(mtime).strftime('%m-%d %H:%M')}")
        else:
            info("会话", "一个 feiyu-* 都还没有（第一次启动会建）")
        life2 = [item for item in lives if item[0] == "life2"]
        line("life2 是新册子（不存在或刚开）", not life2 or life2[0][1] < 200_000)
    else:
        line("会话目录", False, str(SESSIONS))

    print("\n[服务]")
    listening = port_open(52001)
    line(
        "记忆服务 52001 在听" if listening else "记忆服务 52001 没开（正常：桥接启动后才有）",
        True,
    )
    pid_file = PROJECT / "data" / "bridge.pid"
    if pid_file.exists():
        info("bridge.pid", pid_file.read_text("utf-8").strip())
    wake = PROJECT / "data" / "power.json"
    if wake.exists():
        info("电源开关", wake.read_text("utf-8").replace("\n", " ")[:80])

    bad = [name for name, ok in results if not ok]
    print("\n" + "=" * 46)
    if bad:
        print(f"要查的 {len(bad)} 项：")
        for name in bad:
            print("  - " + name)
        return 1
    print("全绿，可以开机。")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    raise SystemExit(main())