"""命令行入口：给插件调（``rpc``）也给主人手动查（``status`` / ``config`` / ``quota``）。

插件那条路走 stdin/stdout 的 JSON，不拼命令行参数——中文和引号在 Windows 上
拼参数很容易出事，走管道最稳。
"""

from __future__ import annotations

import json
import sys
from typing import Any

from . import config as cfg_mod
from .client import DouyinClient, DouyinError
from .service import DouyinService
from .store import DouyinStore


def _ensure_utf8() -> None:
    """中文 Windows 的 stdout 默认 GBK，一个「¥」就能把整轮弄废。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def _service() -> tuple[dict[str, Any], DouyinService]:
    cfg = cfg_mod.load_config()
    store = DouyinStore()
    service = DouyinService(cfg, store=store, client=DouyinClient(cfg))
    return cfg, service


def _dispatch(op: str, args: dict[str, Any]) -> dict[str, Any]:
    cfg, service = _service()
    if op == "scan":
        result = service.scan(author=args.get("author"), want=args.get("want"))
    elif op == "read":
        works = args.get("works") or []
        if isinstance(works, str):
            works = [part for part in works.replace("；", ",").split(",") if part.strip()]
        result = service.read([str(item) for item in works], comments=args.get("comments"))
    elif op == "more":
        images = args.get("images") or []
        works = args.get("works") or []
        if isinstance(images, str):
            images = [images]
        if isinstance(works, str):
            works = [works]
        result = service.more(
            mode=str(args.get("mode") or "next"),
            works=[str(item) for item in works],
            images=[str(item) for item in images],
            comments=args.get("comments"),
        )
    elif op == "link_of":
        result = service.work_link(str(args.get("work") or ""))
    elif op == "link":
        result = service.read_link(str(args.get("link") or ""), comments=args.get("comments"))
    elif op == "quota":
        result = None
    elif op == "status":
        result = None
    else:
        return {"ok": False, "error": "UNKNOWN_OP", "text": f"不认识的操作：{op}"}

    if op == "quota":
        return {"ok": True, "text": service.quota_text(), "meta": service.quota_snapshot()}

    if op == "status":
        return _status(cfg, service)

    payload = result.as_dict()
    payload["meta"]["quota"] = service.quota_snapshot()
    return payload


def _status(cfg: dict[str, Any], service: DouyinService) -> dict[str, Any]:
    lines = ["抖音阅读状态："]
    lines.append(f"· 总开关：{'开' if cfg.get('enabled') else '关'}")
    lines.append(f"· 采集服务：{cfg['service']['base_url']}")
    try:
        service.client.health()
        lines.append("  └ 健康检查：通了")
        status = service.client.login_status()
        uid = str(status.get("uid", "") if status.get("uid") is not None else "").strip()
        if status.get("logged_in") and uid.isdigit() and int(uid) == 0:
            lines.append("  └ 登录：可疑——上游说已登录，但 uid=0，多半没有 cookies，要扫码")
        else:
            lines.append("  └ 登录：" + ("已登录" if status.get("logged_in") else f"未登录（{status.get('reason') or '没有 cookies'}）"))
    except DouyinError as exc:
        lines.append(f"  └ 连不上：{exc}")
    lines.append(f"· {service.quota_text()}")
    lines.append(f"· 配置：{cfg_mod.CONFIG_PATH}")
    lines.append(f"· 账本：{service.store.path}")
    return {"ok": True, "text": "\n".join(lines), "meta": {"quota": service.quota_snapshot()}}


def run_rpc() -> int:
    _ensure_utf8()
    raw = sys.stdin.read()
    try:
        request = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        print(json.dumps({"ok": False, "error": "BAD_REQUEST", "text": "插件传来的不是 JSON。"},
                         ensure_ascii=False))
        return 0
    op = str(request.get("op") or "").strip()
    args = request.get("args") or {}
    if not isinstance(args, dict):
        args = {}
    try:
        payload = _dispatch(op, args)
    except cfg_mod.ConfigError as exc:
        payload = {"ok": False, "error": "CONFIG", "text": f"配置有问题，得主人改：{exc}"}
    except DouyinError as exc:
        payload = {"ok": False, "error": exc.code, "text": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 任何意外都要变成一句话，不能让她看到栈
        payload = {"ok": False, "error": "INTERNAL", "text": f"抖音这边出了点意外：{type(exc).__name__}：{exc}"}
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8()
    args = list(argv if argv is not None else sys.argv[1:])
    if not args or args[0] in {"-h", "--help", "help"}:
        print(
            "用法：\n"
            "  python -m feiyu.douyin status\n"
            "  python -m feiyu.douyin quota\n"
            "  python -m feiyu.douyin scan [--author SEC_UID] [--want N]\n"
            "  python -m feiyu.douyin read 001 002#1,3 [--comments N]\n"
            "  python -m feiyu.douyin link \"https://v.douyin.com/xxxx/\"   # 主人分享来的链接\n"
            "  python -m feiyu.douyin more --mode next|skipped|comments|images [--works 001] [--images 002#3]\n"
            "  python -m feiyu.douyin config show|validate|set <key> <value>\n"
            "  python -m feiyu.douyin rpc        # 插件用：stdin 收 JSON，stdout 回 JSON"
        )
        return 0

    command = args[0]
    if command == "rpc":
        return run_rpc()

    if command == "config":
        return _config_command(args[1:])

    if command == "status":
        payload = _safe_status()
        print(payload["text"])
        return 0

    if command == "quota":
        with DouyinStore() as store:
            service = DouyinService(cfg_mod.load_config(), store=store, client=DouyinClient(cfg_mod.load_config()))
            print(service.quota_text())
        return 0

    if command == "link-of":
        work = " ".join(args[1:]).strip()
        payload = _safe(op="link_of", args={"work": work})
        print(payload["text"])
        return 0 if payload.get("ok") else 1

    if command == "link":
        rest = args[1:]
        comments = None
        keep: list[str] = []
        index = 0
        while index < len(rest):
            token = rest[index]
            if token == "--comments" and index + 1 < len(rest):
                try:
                    comments = int(rest[index + 1])
                except ValueError:
                    print("--comments 要数字", file=sys.stderr)
                    return 2
                index += 2
                continue
            keep.append(token)
            index += 1
        payload = _safe(op="link", args={"link": " ".join(keep), "comments": comments})
        print(payload["text"])
        return 0 if payload.get("ok") else 1

    if command in {"scan", "read", "more"}:
        rest = args[1:]
        opts: dict[str, Any] = {}
        positional: list[str] = []
        index = 0
        while index < len(rest):
            token = rest[index]
            if token.startswith("--"):
                key = token[2:]
                value = rest[index + 1] if index + 1 < len(rest) else ""
                index += 2
                if key in {"want", "comments"}:
                    try:
                        value = int(value)
                    except ValueError:
                        print(f"--{key} 要数字", file=sys.stderr)
                        return 2
                opts[key] = value
            else:
                positional.append(token)
                index += 1
        extra_works = opts.pop("works", "")
        if command == "read" and not positional and extra_works:
            positional = [p for p in str(extra_works).replace("；", ",").split(",") if p.strip()]
        payload = _safe(op=command, args={**opts, **({"works": positional} if command == "read" else {})})
        print(payload["text"])
        return 0 if payload.get("ok") else 1

    print(f"不认识：{command}", file=sys.stderr)
    return 2


def _safe(op: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        return _dispatch(op, args)
    except cfg_mod.ConfigError as exc:
        return {"ok": False, "text": f"配置有问题，得主人改：{exc}"}
    except DouyinError as exc:
        return {"ok": False, "text": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "text": f"出了点意外：{type(exc).__name__}：{exc}"}


def _safe_status() -> dict[str, Any]:
    try:
        cfg = cfg_mod.load_config()
        store = DouyinStore()
        service = DouyinService(cfg, store=store, client=DouyinClient(cfg))
        return _status(cfg, service)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "text": f"状态查不出来：{type(exc).__name__}：{exc}"}


def _config_command(rest: list[str]) -> int:
    action = rest[0] if rest else "show"
    try:
        cfg = cfg_mod.load_config()
    except cfg_mod.ConfigError as exc:
        print(f"配置读不出来：{exc}")
        return 1
    if action == "show":
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return 0
    if action == "validate":
        print("配置能用。")
        return 0
    if action == "set":
        if len(rest) < 3:
            print("用法：config set scan.target_items 30", file=sys.stderr)
            return 2
        try:
            value = cfg_mod.set_value(cfg, rest[1], rest[2])
            path = cfg_mod.save_config(cfg)
        except cfg_mod.ConfigError as exc:
            print(f"没改成：{exc}")
            return 1
        print(f"已改 {rest[1]} = {value!r} → {path}")
        try:
            DouyinClient(cfg).health()
            print("采集服务还是通的。")
        except DouyinError as exc:
            print(f"注意：改完配置后采集服务连不上（{exc}）。")
        return 0
    print("config 只认 show / validate / set", file=sys.stderr)
    return 2
