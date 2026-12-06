r"""检测 DSH、检查适配依赖并更新 integration.json。

在源码根目录运行：
    .\WeChatBridge\.venv\Scripts\python.exe .\首次配置.py
    加 --skip-deps 可只检查依赖，跳过安装。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE / "FeiyuProject"
DATA = PROJECT / "data"
CONFIG = DATA / "integration.json"
PY = HERE / "Python312" / "python.exe"
# 源码部署使用部署脚本创建的虚拟环境。
if not PY.exists():
    _venv = HERE / "WeChatBridge" / ".venv" / "Scripts" / "python.exe"
    if _venv.exists():
        PY = _venv
if not PY.exists():
    PY = Path(sys.executable)

# 用实际的模块导入结果检查依赖。
REQUIRED = (
    ("deepseek_harness", "deepseek-harness-sdk==0.2.2rc2", "DSH 的 Python 接口"),
    ("wechatauto", "wechatauto-replica==1.2.10", "微信适配组件"),
    ("win32api", "pywin32", "Windows 微信依赖"),
)


def say(text: str = "") -> None:
    print(text, flush=True)


def load_config() -> dict:
    try:
        value = json.loads(CONFIG.read_text("utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_config(update: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    current = load_config()
    current.update(update)
    CONFIG.write_text(json.dumps(current, ensure_ascii=False, indent=1), "utf-8")
    say(f"  已写入 {CONFIG}")


def missing_modules() -> list[tuple[str, str, str]]:
    out = []
    for module, package, label in REQUIRED:
        try:
            found = subprocess.run(
                [str(PY), "-c", f"import {module}"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            ok = found.returncode == 0
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            out.append((module, package, label))
    return out


def pip_install(packages: list[str]) -> bool:
    if not PY.exists():
        say(f"  找不到包内 Python：{PY}")
        return False
    say(f"  正在安装：{' '.join(packages)}（需要联网，可能要一两分钟）")
    try:
        run = subprocess.run(
            [str(PY), "-m", "pip", "install", "--no-warn-script-location", *packages],
            capture_output=True,
            text=True,
            timeout=900,
        )
    except Exception as exc:  # noqa: BLE001
        say(f"  安装失败：{type(exc).__name__}: {exc}")
        return False
    if run.returncode != 0:
        tail = (run.stderr or run.stdout or "").strip().splitlines()[-3:]
        say("  安装失败，最后几行：")
        for line in tail:
            say("    " + line[:160])
        return False
    say("  装好了")
    return True


# ---------- 3. 自检 ----------

def self_check(cfg: dict) -> list[str]:
    problems = []
    if not cfg.get("dshCommand"):
        problems.append("没找到 DSH 命令行（dsh.cmd）")
    leftover = missing_modules()
    for _module, package, label in leftover:
        problems.append(f"{label}还没装好（{package}）")
    if not (DATA / "admin.json").exists() and not cfg.get("ownerBound"):
        problems.append("还没绑定管理者（见 docs/安装使用.md）")
    try:
        from feiyu.modelconfig import load as load_model

        if not load_model().get("apiKey"):
            problems.append("还没填模型接口和密钥（面板「模型」窗口）")
    except Exception:  # noqa: BLE001
        problems.append("读不到模型配置（面板「模型」窗口填一下）")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description="鱼鱼首次配置")
    parser.add_argument("--skip-deps", action="store_true", help="跳过 pip 安装")
    args = parser.parse_args()
    say("鱼鱼 · 首次配置")

    if not PROJECT.exists():
        say(f"这不是安装目录：找不到 {PROJECT}")
        say("请在「鱼鱼」的安装目录里运行本脚本。")
        return 1

    os.environ["FEIYU_HOME"] = str(HERE)
    os.environ["FEIYU_PROJECT"] = str(PROJECT)
    sys.path.insert(0, str(PROJECT))
    from feiyu.integration import find_bootstrap, find_dsh_command, find_dsh_executable

    say("\n[1/4] 找 DSH")
    dsh_exe = find_dsh_executable()
    dsh_cli = find_dsh_command(dsh_exe)
    bootstrap = find_bootstrap(dsh_exe)
    say(f"  桌面程序：{dsh_exe or '没找到'}")
    say(f"  命令行  ：{dsh_cli or '没找到'}")
    say(f"  宿主包  ：{bootstrap or '没找到'}")

    if not dsh_cli:
        say("\n  没有 DSH 命令行，鱼鱼跑不起来。")
        say("  请先安装 DSH 桌面版并启动一次，或通过面板「适配」选择 DSH 目录。")
        return 2

    say("\n[2/4] 检查 Python 依赖")
    leftovers = missing_modules()
    if not leftovers:
        say("  适配依赖齐全。")
    elif args.skip_deps:
        say("  已跳过安装，缺少的依赖会列在自检里。")
    else:
        for _module, _package, label in leftovers:
            say(f"  缺：{label}")
        if not pip_install([package for _m, package, _l in leftovers]):
            say("\n  依赖没装全，先解决网络/权限再跑一次。")
            return 3

    say("\n[3/4] 写配置")
    update = {"dshCommand": str(dsh_cli)}
    if dsh_exe:
        update["dshExecutable"] = str(dsh_exe)
    if bootstrap:
        update["dshBootstrap"] = str(bootstrap)
    sessions = HERE / "DSH_HOME" / "sessions"
    if sessions.exists():
        update["sessionDirectory"] = str(sessions)
    save_config(update)

    say("\n[4/4] 自检")
    problems = self_check(load_config())
    if not problems:
        say("  首次配置检查通过。请在面板里确认适配状态。")
        return 0

    say("  还有这些要补：")
    for item in problems:
        say("    · " + item)
    say("\n  请在面板或安装说明中补齐上面的项目。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
