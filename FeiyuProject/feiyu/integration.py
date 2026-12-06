"""外部适配：自动找 DSH、自动找微信、能补的补上，补不了就说清楚怎么补。

2026-11-29 重写。原来的版本只会报「尚未接入」，全靠人去写 integration.json；
现在改成自己去找，找不到才让人选。

只动本安装目录：
    FeiyuProject\\data\\integration.json     适配结果
    FeiyuProject\\data\\adapter.log         每次检测写一行，出问题好查

不碰系统 PATH、不碰全局环境变量、不写死任何人的盘符。
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from .home import DATA, HOME, PROJECT

CONFIG = DATA / "integration.json"
LOG = DATA / "adapter.log"
PYTHON = Path(sys.executable)

#: 2026-12-06 加：向导的检测线程和按钮会并发写 CONFIG，read-modify-write 必须串行
_SAVE_LOCK = threading.Lock()

#: 依赖：导入名 → pip 包名 → 人话
REQUIRED = (
    ("deepseek_harness", "deepseek-harness-sdk==0.2.2rc2", "DSH 的 Python 接口"),
    ("wechatauto", "wechatauto-replica==1.2.10", "微信适配组件"),
    ("win32api", "pywin32", "Windows 微信依赖"),
)


# ---------------------------------------------------------------- 基础读写


def _log(text: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        LOG.write_text(
            (LOG.read_text("utf-8") if LOG.exists() else "")
            + f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n",
            "utf-8",
        )
    except Exception:  # noqa: BLE001
        pass


def settings() -> dict:
    try:
        value = json.loads(CONFIG.read_text("utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save(patch: dict) -> dict:
    # 2026-12-06 修：向导的检测线程和「选账号 / 选 DSH」按钮会同时 save，
    # read-modify-write 互相覆盖。整段加锁；写盘改成 tmp（带 pid+uuid）+ replace，
    # 掉电也不会留下半截 JSON。写法照 modelconfig.save。
    import uuid as _uuid

    with _SAVE_LOCK:
        DATA.mkdir(parents=True, exist_ok=True)
        current = settings()
        current.update({k: v for k, v in patch.items() if v not in (None, "")})
        temporary = CONFIG.with_name(
            f"{CONFIG.name}.{os.getpid()}.{_uuid.uuid4().hex[:6]}.tmp"
        )
        temporary.write_text(json.dumps(current, ensure_ascii=False, indent=1), "utf-8")
        temporary.replace(CONFIG)
    _log(f"save {json.dumps(patch, ensure_ascii=False)}")
    return current


# ---------------------------------------------------------------- 找 DSH


def _exe_candidates(folder: Path) -> list[Path]:
    """一个目录里所有像 DSH 的可执行文件。"""
    out: list[Path] = []
    if not folder.is_dir():
        return out
    for name in (
        "DSH NEXT.exe",
        "DSH.exe",
        "dsh-desktop.exe",
        "DeepSeek Harness.exe",
        "DeepSeek-Harness.exe",
        "deepseek-harness.exe",
    ):
        out.append(folder / name)
    try:
        for item in folder.glob("*.exe"):
            low = item.name.lower()
            if any(word in low for word in ("dsh", "harness", "deepseek")):
                out.append(item)
    except OSError:
        pass
    return out


def find_dsh_executable() -> Path | None:
    """DSH 的可执行文件在哪（两条产品线都认）。

    DSH NEXT 那条线叫 DSH NEXT.exe；官方那条线叫 DeepSeek Harness.exe。
    以前只认前者，于是官方版永远「没找到」。
    """
    configured = settings().get("dshExecutable")
    if configured and Path(configured).exists():
        return Path(configured)

    roots: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    prog = os.environ.get("ProgramFiles")
    prog86 = os.environ.get("ProgramFiles(x86)")
    for base in (Path(local) / "Programs" if local else None,
                 Path(local) if local else None,
                 Path(prog) if prog else None,
                 Path(prog86) if prog86 else None):
        if base is None:
            continue
        roots.append(base)
        for name in ("DSH NEXT", "DSH", "DeepSeek Harness", "DeepSeekHarness", "deepseek-harness"):
            roots.append(base / name)

    # 注册表里的安装位置
    try:
        import winreg

        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    key = winreg.OpenKey(
                        root,
                        r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
                        0,
                        winreg.KEY_READ | view,
                    )
                except OSError:
                    continue
                for index in range(512):
                    try:
                        name = winreg.EnumKey(key, index)
                        sub = winreg.OpenKey(key, name)
                        try:
                            display = str(winreg.QueryValueEx(sub, "DisplayName")[0])
                        except OSError:
                            continue
                        low = display.lower()
                        if "dsh" in low or "deepseek" in low or "harness" in low:
                            try:
                                where = str(winreg.QueryValueEx(sub, "InstallLocation")[0])
                            except OSError:
                                where = ""
                            if where:
                                roots.append(Path(where))
                            try:
                                icon = str(winreg.QueryValueEx(sub, "DisplayIcon")[0])
                                if ".exe" in icon.lower():
                                    roots.append(Path(icon.split(",")[0].strip('"')))
                            except OSError:
                                pass
                    except OSError:
                        continue
    except Exception:  # noqa: BLE001
        pass

    for root in roots:
        try:
            if root.is_file() and root.suffix.lower() == ".exe":
                return root
            for path in _exe_candidates(root):
                if path.exists():
                    _log(f"dsh exe found: {path}")
                    return path
        except OSError:
            continue
    return None


def find_dsh_command(dsh_exe: Path | None = None) -> Path | None:
    """dsh.cmd：本安装目录的 DSH_HOME 里那份，或者系统里能直接调到的。"""
    configured = settings().get("dshCommand")
    if configured and Path(configured).exists():
        return Path(configured)

    for root in (HOME / "DSH_HOME", PROJECT / "DSH_HOME"):
        cli = root / "electron-user-data" / "cli"
        if cli.exists():
            found = sorted(cli.glob("*/bin/dsh.cmd"))
            if found:
                _log(f"dsh cmd found: {found[0]}")
                return found[0]

    # 桌面程序旁边有时就放着 cli
    if dsh_exe:
        for guess in ("dsh.cmd", "dsh.exe", "resources/dsh.cmd", "resources/app/dsh.cmd"):
            candidate = dsh_exe.parent / guess
            if candidate.exists():
                return candidate

    # 官方那条线可能把 cli 放在 AppData 里
    for base_key in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(base_key)
        if not base:
            continue
        root = Path(base)
        for name in ("DeepSeek Harness", "DSH", "DSH NEXT", "deepseek-harness"):
            for candidate in (root / name).rglob("bin/dsh.cmd") if (root / name).exists() else ():
                return candidate

    which = shutil.which("dsh") or shutil.which("dsh.cmd")
    if which:
        return Path(which)

    # 桌面版旁边有时也带一个
    if dsh_exe:
        for guess in ("dsh.cmd", "resources/dsh.cmd", "resources/app/dsh.cmd"):
            candidate = dsh_exe.parent / guess
            if candidate.exists():
                return candidate
    return None


def find_bootstrap(dsh_exe: Path | None) -> Path | None:
    configured = settings().get("dshBootstrap")
    if configured and Path(configured).exists():
        return Path(configured)
    if dsh_exe:
        candidate = dsh_exe.parent / "resources" / "app.asar" / "lib" / "desktop-cli.js"
        if candidate.exists():
            return candidate
    return None


# ---------------------------------------------------------------- 找微信


def find_wechat() -> dict:
    """微信装在哪、有几个账号能读。

    返回 {"exe": 路径, "accounts": [wxid…], "error": 读不到的原因}
    """
    info: dict = {"exe": "", "accounts": [], "error": ""}
    configured = settings().get("wechatExe")
    candidates = []
    if configured:
        candidates.append(Path(configured))
    for drive in ("C:", "D:", "E:"):
        root = Path(drive + "\\")
        candidates.append(root / "微信" / "Weixin" / "Weixin.exe")
        candidates.append(root / "WeChat" / "Weixin.exe")
        candidates.append(
            root / "Program Files" / "Tencent" / "Weixin" / "Weixin.exe"
        )
        candidates.append(
            root / "Program Files (x86)" / "Tencent" / "Weixin" / "Weixin.exe"
        )
        candidates.append(
            root / "Program Files" / "Tencent" / "WeChat" / "WeChat.exe"
        )
    prog = os.environ.get("ProgramFiles")
    if prog:
        candidates.append(Path(prog) / "Tencent" / "Weixin" / "Weixin.exe")

    for path in candidates:
        try:
            if path.exists():
                info["exe"] = str(path)
                break
        except OSError:
            continue

    try:
        sys.path.insert(0, str(HOME / "WeChatBridge" / "src"))
        from wechatauto.db import list_accounts  # noqa: WPS433

        accounts = list_accounts() or []
        cleaned = []
        for item in accounts:
            # list_accounts 返回的是字典（account/wxid/path/…），配置里只存 wxid
            if isinstance(item, dict):
                value = str(item.get("wxid") or item.get("account") or "").strip()
            else:
                value = str(item).strip()
            if value and value not in cleaned:
                cleaned.append(value)
        info["accounts"] = cleaned
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


# ---------------------------------------------------------------- 依赖


def missing_modules() -> list[tuple[str, str, str]]:
    out = []
    for module, package, label in REQUIRED:
        if importlib.util.find_spec(module) is None:
            out.append((module, package, label))
    return out


def install_missing() -> tuple[bool, str]:
    """把缺的包装进当前 Python。返回 (成功?, 说明)。"""
    missing = missing_modules()
    if not missing:
        return True, "依赖都齐了"
    packages = [package for _m, package, _l in missing]
    _log(f"pip install {' '.join(packages)}")
    try:
        run = subprocess.run(
            [str(PYTHON), "-m", "pip", "install", "--no-warn-script-location", *packages],
            capture_output=True,
            text=True,
            timeout=900,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"装不了：{type(exc).__name__}: {exc}"
    if run.returncode != 0:
        tail = (run.stderr or run.stdout or "").strip().splitlines()[-2:]
        return False, "装不上：" + " / ".join(line[:120] for line in tail)
    still = missing_modules()
    if still:
        return False, "装完还缺：" + "、".join(label for _m, _p, label in still)
    return True, "依赖装好了"


# ---------------------------------------------------------------- 对外


def auto_detect() -> dict:
    """把所有能自动找到的写进配置，返回这次找到的。"""
    dsh_exe = find_dsh_executable()
    dsh_cmd = find_dsh_command(dsh_exe)
    bootstrap = find_bootstrap(dsh_exe)
    wechat = find_wechat()

    patch: dict = {}
    if dsh_cmd:
        patch["dshCommand"] = str(dsh_cmd)
    if dsh_exe:
        patch["dshExecutable"] = str(dsh_exe)
    if bootstrap:
        patch["dshBootstrap"] = str(bootstrap)
    if wechat["exe"]:
        patch["wechatExe"] = wechat["exe"]
    if len(wechat["accounts"]) == 1 and not settings().get("wechatAccount"):
        # 2026-12-06 修：以前只要读到一个账号就无条件写，已经钉好微信号的机器
        # 打开一次适配就可能被静默改掉。现在只有当前配置是空的才自动写。
        patch["wechatAccount"] = wechat["accounts"][0]
    sessions = HOME / "DSH_HOME" / "sessions"
    if sessions.exists():
        patch["sessionDirectory"] = str(sessions)
    if patch:
        save(patch)
    _log(f"auto_detect -> {json.dumps(patch, ensure_ascii=False)}")

    # 2026-12-06 修：向导写着「点重新检测会自动铺 profile」，可 ensure_profile()
    # 一直没有调用点，profile 永远不就绪。检测流程收尾铺一次；失败只记日志，
    # 不挡后面的检测结果（setup_wizard.refresh 走的就是 auto_detect）。
    ready, why = ensure_profile_safe()
    _log(f"auto_detect profile: {ready} {why}")
    return patch


def dsh_command() -> str:
    configured = settings().get("dshCommand") or os.environ.get("FEIYU_DSH_CMD")
    if configured:
        return str(configured)
    found = find_dsh_command()
    return str(found) if found else ""


def prepare_environment() -> None:
    os.environ["FEIYU_HOME"] = str(HOME)
    os.environ["FEIYU_PROJECT"] = str(PROJECT)
    os.environ["DSH_HOME"] = str(HOME / "DSH_HOME")
    os.environ["PYTHONUTF8"] = "1"
    os.environ["FEIYU_PYTHON"] = str(Path(sys.executable).with_name("python.exe"))
    current = settings()
    for field, env in (
        ("dshExecutable", "DSH_DESKTOP_APP_EXECUTABLE"),
        ("dshBootstrap", "DSH_DESKTOP_DSH_BOOTSTRAP"),
        ("wechatAccount", "WECHAT_ACCOUNT"),
    ):
        if current.get(field):
            os.environ[env] = str(current[field])


def missing_connections(auto: bool = True) -> list[str]:
    """还差什么。auto=True 时先自己找一遍，能补的直接补。"""
    if auto:
        try:
            auto_detect()
        except Exception as exc:  # noqa: BLE001
            _log(f"auto_detect failed: {type(exc).__name__}: {exc}")

    problems: list[str] = []
    if not dsh_command():
        problems.append("没找到 DSH（装了 DSH 桌面版后点「重新检测」，或手动选它的目录）")

    for _module, package, label in missing_modules():
        problems.append(f"{label}还没装（{package}）")

    wechat = find_wechat()
    if not wechat["accounts"]:
        detail = wechat["error"] or "读不到账号"
        problems.append(f"微信还没连上（{detail}）")

    try:
        from .admin import AdminStore

        if not AdminStore().get_owner():
            problems.append("还没绑定管理者（在「人设」里填你的 wxid，或第一次对话时绑定）")
    except Exception:  # noqa: BLE001
        problems.append("读不到管理者配置")

    try:
        from .modelconfig import load as load_model

        if not load_model().get("apiKey"):
            problems.append("还没填模型接口和密钥（点「模型」）")
    except Exception:  # noqa: BLE001
        problems.append("读不到模型配置（点「模型」填一下）")

    try:
        ok, why = profile_ready()
        if not ok:
            problems.append("插件没挂进 DSH profile（" + why + "）——点「重新检测」会自动铺")
    except Exception:  # noqa: BLE001
        pass

    return problems


# ---------------------------------------------------------------- 铺 profile


#: 要挂进 profile 的插件（顺序有用：fence 要早于会写文件的，context 最后统计别人）
PLUGINS = (
    ("dsh-serene", ("vendor", "dsh-serene")),
    ("feiyu-fence", ("plugins", "feiyu-fence")),
    ("feiyu-clock", ("plugins", "feiyu-clock")),
    ("feiyu-wallet", ("plugins", "feiyu-wallet")),
    ("feiyu-diary", ("plugins", "feiyu-diary")),
    ("feiyu-tidy", ("plugins", "feiyu-tidy")),
    ("feiyu-douyin", ("plugins", "feiyu-douyin")),
    ("feiyu-context", ("plugins", "feiyu-context")),
)

#: 验收用：这几个工具名都在，说明插件真装上了
EXPECTED_TOOLS = (
    "quota_status",
    "notebook_write",
    "wake_at",
    "diary_write",
    "file_list",
    "midterm_write",
    "context_compact",
    "ask_helper",
    "serene_remember",
    "serene_recall",
)


def profile_dir() -> Path:
    return HOME / "DSH_HOME" / "profiles" / "sdk"


def ensure_profile() -> tuple[bool, str]:
    """把插件挂进 sdk profile。返回 (成功?, 说明)。"""
    target_dir = profile_dir()
    pkg_path = target_dir / "package.json"

    # 已经配过就不动
    try:
        existing = json.loads(pkg_path.read_text("utf-8"))
        bundles = ((existing.get("dsh") or {}).get("profile") or {}).get("bundles") or []
        if all(name in bundles for name, _ in PLUGINS):
            return True, "profile 已经配好了"
    except Exception:  # noqa: BLE001
        existing = None

    target_dir.mkdir(parents=True, exist_ok=True)

    dependencies: dict[str, str] = {}
    bundles: list[str] = ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-sdk-app"]
    missing: list[str] = []

    for name, parts in PLUGINS:
        source = PROJECT.joinpath(*parts)
        if not source.exists():
            missing.append(name)
            continue
        dependencies[name] = "link:" + str(source).replace("\\", "/")
        bundles.append(name)

    package = {
        "name": "dsh-profile-sdk",
        "private": True,
        "dependencies": dependencies,
        "dsh": {"profile": {"bundles": bundles}},
    }
    pkg_path.write_text(json.dumps(package, ensure_ascii=False, indent=4), "utf-8")

    # 建 junction：Windows 上不需要 pnpm 也能解析
    modules = target_dir / "node_modules"
    modules.mkdir(parents=True, exist_ok=True)
    linked = 0
    for name, parts in PLUGINS:
        source = PROJECT.joinpath(*parts)
        if not source.exists():
            continue
        link = modules / name
        try:
            if link.exists():
                continue
            link.symlink_to(source, target_is_directory=True)
            linked += 1
        except Exception:  # noqa: BLE001
            # 没权限建链接就留给 pnpm
            pass

    _log(f"ensure_profile: linked={linked} missing={missing}")
    if missing:
        return False, "缺插件目录：" + "、".join(missing)
    return True, f"profile 铺好了（{len(dependencies)} 个插件，链接 {linked} 个）"


def ensure_profile_safe() -> tuple[bool, str]:
    """公开入口：铺 profile，绝不抛异常。

    2026-12-06 加：ensure_profile() 以前一个调用点都没有（向导上写着
    「点重新检测会自动铺」，实际永远不就绪）。检测流程 auto_detect 现在收尾会调
    这个；setup_wizard 若想单独再铺一次也直接调它，不用碰异常。
    """
    try:
        return ensure_profile()
    except Exception as exc:  # noqa: BLE001
        _log(f"ensure_profile failed: {type(exc).__name__}: {exc}")
        return False, f"{type(exc).__name__}: {exc}"


def profile_ready() -> tuple[bool, str]:
    """profile 里的插件是不是真的挂上了（不看结果，看文件）。"""
    target_dir = profile_dir()
    modules = target_dir / "node_modules"
    missing = [name for name, _ in PLUGINS if not (modules / name).exists()]
    if missing:
        return False, "profile 里缺：" + "、".join(missing)
    return True, "profile 完整"
