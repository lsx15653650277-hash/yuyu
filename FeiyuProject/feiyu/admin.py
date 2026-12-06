"""管理员通道：口令 → 菜单 → 十分钟窗口 → 组合指令 → 自动/手动退出。

规则全部来自主人定的协议，这里只是实现：
  - 主人单独发口令，正确则回菜单并开一个 10 分钟窗口（从验证成功算起，不因执行指令延长）；
  - 指令形如 1A2B3A：A 开、B 关，可连写多条；
  - **先校验全部，再执行**——不允许出现「改了一半失败」；
  - 6A 单独作退出；
  - 窗口内发任何不符合格式的内容 → 立刻退出；
  - 窗口到期 → 自动退出并通知。
  - 管理员通道不经过五个社交开关。

口令只存哈希（PBKDF2-HMAC-SHA256 + 随机盐），明文不落盘、不进日志、不进提示词。
"""

from __future__ import annotations

from .home import home, project

import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .permissions import MENU_TITLES, PermissionStore, Permissions, SWITCHES, menu_text

DEFAULT_ADMIN_FILE = Path(project("data", "admin.json"))
WINDOW_SECONDS = 600  # 10 分钟，按主人要求

COMMAND_RE = re.compile(r"^[1-7][AB]$")
OPEN, CLOSE = "A", "B"
# 7 不是社交开关，是电源：A 让她睡，B 叫醒她
POWER_NUMBER = 7


# ---------- 口令 ----------

def hash_password(password: str, *, salt: bytes | None = None, iterations: int = 200_000) -> dict:
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return {
        "algo": "pbkdf2_hmac_sha256",
        "iterations": iterations,
        "salt": salt.hex(),
        "hash": digest.hex(),
        "updatedAt": int(time.time() * 1000),
    }


def verify_password(password: str, record: dict) -> bool:
    try:
        iterations = int(record.get("iterations") or 200_000)
        salt = bytes.fromhex(record["salt"])
        expected = bytes.fromhex(record["hash"])
    except Exception:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


class AdminStore:
    def __init__(self, path: Path | str = DEFAULT_ADMIN_FILE) -> None:
        self.path = Path(path)

    def load(self) -> dict:
        try:
            return json.loads(self.path.read_text("utf-8"))
        except Exception:
            return {}

    def set_password(self, password: str) -> None:
        if len(password) < 4:
            raise ValueError("口令太短（至少 4 位）")
        payload = self.load()
        payload["password"] = hash_password(password)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(f".{os.getpid()}.tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
        temp.replace(self.path)

    def has_password(self) -> bool:
        return bool(self.load().get("password"))

    def set_owner(self, owner_id: str) -> None:
        if not owner_id.strip():
            raise ValueError("主人标识不能为空")
        payload = self.load()
        payload["owner"] = owner_id.strip()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(f".{os.getpid()}.tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
        temp.replace(self.path)

    def get_owner(self) -> str:
        return str(self.load().get("owner") or "")

    def verify(self, password: str) -> bool:
        record = self.load().get("password")
        return bool(record) and verify_password(password, record)


# ---------- 指令 ----------

@dataclass(slots=True)
class ParsedCommand:
    changes: dict[int, bool]
    exit_after: bool


def parse_command(text: str) -> ParsedCommand | None:
    """解析 1A2B3A 这类连写指令。任何不合规都返回 None（整条作废）。

    全角、小写、带标点都认（`７Ｂ`、`7b`、`7B。`）——用输入法打指令很容易带出全角，
    没必要因为一个字符就把整条指令作废。
    """
    from .power import normalize_command

    raw = normalize_command(text)
    if not raw:
        return None
    if raw == "6A":
        return ParsedCommand(changes={}, exit_after=True)
    if len(raw) % 2 != 0:
        return None
    changes: dict[int, bool] = {}
    for i in range(0, len(raw), 2):
        pair = raw[i : i + 2]
        if not COMMAND_RE.match(pair):
            return None
        number = int(pair[0])
        flag = pair[1]
        if number == 6:
            # 6 只能单独作退出，不能和别的开关混写
            return None
        if number in changes:
            return None  # 同一个开关写两次，视为无效
        changes[number] = flag == OPEN
    if not changes:
        return None
    return ParsedCommand(changes=changes, exit_after=False)


def format_result(before: Permissions, changes: dict[int, bool]) -> str:
    lines: list[str] = []
    for number in sorted(changes):
        if number not in SWITCHES:
            continue  # 7 是电源，不在这里处理
        key = SWITCHES[number]
        now_on = changes[number]
        state = "开启" if now_on else "关闭"
        lines.append(f"{MENU_TITLES[number]}{state}。")
    lines.append("执行完毕。")
    return "\n".join(lines)


# ---------- 会话 ----------

class AdminSession:
    """一个 10 分钟的设置窗口。"""

    def __init__(
        self,
        *,
        store: PermissionStore,
        owner_id: str,
        admin_store: AdminStore | None = None,
        window_seconds: int = WINDOW_SECONDS,
        power=None,
    ) -> None:
        self.store = store
        self.owner_id = owner_id
        self.admin_store = admin_store or AdminStore()
        self.window_seconds = window_seconds
        self._until: float = 0.0
        self.owner_chat_id: str = ""
        # 电源：7A 让她睡，7B 叫醒她。没传就按默认路径自己开一个。
        if power is None:
            from .power import PowerStore

            power = PowerStore()
        self.power = power

    # ---------- 状态 ----------

    def is_open(self, now: float | None = None) -> bool:
        return (now or time.time()) < self._until

    def remaining(self, now: float | None = None) -> int:
        return max(0, int(self._until - (now or time.time())))

    def close(self) -> None:
        self._until = 0.0

    def expired_notice(self, now: float | None = None) -> str | None:
        """窗口自然到期时给主人的一句通知（每个窗口只发一次）。"""
        if self._until and not self.is_open(now):
            self._until = 0.0
            return "设置窗口已结束。"
        return None

    # ---------- 处理 ----------

    def handle(self, *, sender_id: str, text: str, chat_id: str = "", now: float | None = None) -> str | None:
        """
        返回要发给对方的话；None 表示这条消息不该由管理员通道处理，
        应该继续走正常对话。
        """
        moment = now or time.time()
        if str(sender_id) != str(self.owner_id):
            return None  # 只有主人能进管理员通道

        body = (text or "").strip()

        # 1) 没开窗口：只认口令
        if not self.is_open(moment):
            if body and self.admin_store.verify(body):
                self._until = moment + self.window_seconds
                if chat_id:
                    self.owner_chat_id = str(chat_id)
                return menu_text(self.store.snapshot(), asleep=self.power.asleep)
            return None

        # 2) 窗口开着：口令再发一次视为无效内容（按协议直接退出）
        from .power import normalize_command

        if normalize_command(body) == "7B":
            # 没有 7B 这条——叫醒不用指令，主人说话就行。单独回句实话比丢一句
            # 「不符合格式」有用。
            self.close()
            return "没有 7B。她睡着的时候，你直接说话就会叫醒她。"

        parsed = parse_command(body)
        if parsed is None:
            self.close()
            return "输入不符合格式，设置已退出。"

        if parsed.exit_after:
            self.close()
            return "已退出设置。"

        before = self.store.snapshot()
        permission_changes = {n: v for n, v in parsed.changes.items() if n in SWITCHES}
        sleep_wanted = parsed.changes.get(POWER_NUMBER)

        # 先改社交开关，最后才动电源：一旦睡下，后面的话就不该再执行了
        reply = format_result(before, permission_changes) if permission_changes else "执行完毕。"

        if sleep_wanted:
            self.power.sleep(by="admin", reason="管理员菜单 7A")
            reply += "\n她睡了。要叫醒她，直接跟她说话就行。"

        if permission_changes:
            self.store.apply(permission_changes)
        return reply


# ---------- 命令行 ----------

def main(argv: list[str] | None = None) -> int:
    """设置口令与主人标识。口令只存哈希，设置时不回显明文。"""
    import argparse
    import getpass

    parser = argparse.ArgumentParser(description="鱼的管理员配置")
    parser.add_argument("--set-password", action="store_true", help="交互式设置口令")
    parser.add_argument("--set-owner", metavar="WXID", help="设置主人 wxid")
    parser.add_argument("--show", action="store_true", help="看当前配置（不含口令明文）")
    parser.add_argument("--file", default=str(DEFAULT_ADMIN_FILE))
    args = parser.parse_args(argv)

    store = AdminStore(Path(args.file))

    if args.set_password:
        first = getpass.getpass("新口令：")
        second = getpass.getpass("再输一次：")
        if first != second:
            print("两次不一致，没有改动。")
            return 1
        store.set_password(first)
        print("口令已保存（只存哈希，明文不落盘）。")
        return 0

    if args.set_owner:
        store.set_owner(args.set_owner)
        print(f"主人标识已设为：{args.set_owner}")
        return 0

    if args.show:
        payload = store.load()
        print(f"配置文件：{store.path}")
        print(f"主人标识：{payload.get('owner') or '（未设置）'}")
        print(f"口令：{'已设置' if payload.get('password') else '（未设置）'}")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
