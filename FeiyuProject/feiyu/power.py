"""她的电源开关：睡没睡，写在一个文件里。

怎么按：全部走管理员菜单——`密钥` 单独一条进菜单，`7A` 让她睡，`7B` 叫醒她。
这里只管状态本身，不管怎么被触发。

三条设计铁律：

1. **睡眠零成本**。睡着时消息不处理、不回话、不主动开口，一分 token 都不花。
2. **永远能醒**。醒来这条路有三重保险：`7B`（睡着时由入口层接住）、
   面板上点状态文字、`python -m feiyu.power --wake`；最狠的是删掉 power.json。
3. **坏文件 = 醒着**。读不出来就当没睡过，绝不因为一个 JSON 坏了把她永久关掉。
"""

from __future__ import annotations

from .home import home, project

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PATH = Path(project("data", "power.json"))

# 叫醒她这条路必须宽松：全角、小写、带标点、前后有空格，都得认。
# 严格匹配的结果是「主人发对了但还是叫不醒」，而这个开关的全部意义就是能叫醒。
_PUNCT = set(" \t\r\n　，。！？、；：,.!?;:~～…\"'“”‘’()（）[]【】<>《》")


def normalize_command(text: str) -> str:
    """把一句话收拾成指令形状：去空格标点、全角转半角、大写。

    "7B" / "7b" / "７Ｂ" / " 7B。" / "7B！" 都会变成 "7B"。
    """
    chars: list[str] = []
    for ch in str(text or ""):
        if ch in _PUNCT:
            continue
        code = ord(ch)
        # 全角字母数字（FF01~FF5E）→ 半角
        if 0xFF01 <= code <= 0xFF5E:
            ch = chr(code - 0xFEE0)
        chars.append(ch.upper())
    return "".join(chars)


@dataclass(slots=True)
class PowerState:
    asleep: bool = False
    since: int = 0  # 毫秒
    by: str = ""
    reason: str = ""

    @property
    def slept_minutes(self) -> float:
        if not self.asleep or not self.since:
            return 0.0
        return max(0.0, (time.time() * 1000 - self.since) / 60000)


class PowerStore:
    """power.json 的读写。文件很小，靠原子改名保证不会读到半截。"""

    def __init__(self, path: Path | str = DEFAULT_PATH) -> None:
        self.path = Path(path)
        self._mtime: float | None = None
        self._state = PowerState()

    # ---------- 读 ----------

    def get(self) -> PowerState:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            # 文件不存在 = 从来没睡过。这是最重要的一条：删文件就是最强制的唤醒。
            self._state = PowerState()
            self._mtime = None
            return self._state

        if self._mtime is not None and mtime == self._mtime:
            return self._state

        try:
            raw = json.loads(self.path.read_text("utf-8"))
            asleep = bool(raw.get("asleep"))
            since = int(raw.get("since") or 0)
            by = str(raw.get("by") or "")
            reason = str(raw.get("reason") or "")
        except Exception:
            # 坏文件：当作醒着。宁可多花一点 token，也不能让她永远开不了口。
            asleep, since, by, reason = False, 0, "", ""

        self._state = PowerState(asleep=asleep, since=since if asleep else 0, by=by, reason=reason)
        self._mtime = mtime
        return self._state

    @property
    def asleep(self) -> bool:
        return self.get().asleep

    # ---------- 写 ----------

    def sleep(self, *, by: str = "owner", reason: str = "") -> PowerState:
        # 已经睡着就别把 starting time 刷新，否则「睡了多久」会一直归零
        if self.get().asleep:
            return self._state
        state = PowerState(asleep=True, since=int(time.time() * 1000), by=by, reason=reason)
        self._save(state)
        return state

    def wake(self, *, by: str = "owner") -> tuple[PowerState, float]:
        """醒过来。返回新状态和「睡了多久（分钟）」，方便告诉她。"""
        slept = self.get().slept_minutes
        state = PowerState(asleep=False)
        self._save(state)
        return state, slept

    def _save(self, state: PowerState) -> None:
        payload = self._read_raw()
        payload.update(
            {
                "asleep": state.asleep,
                "since": state.since,
                "by": state.by,
                "reason": state.reason,
                "updated_at": int(time.time() * 1000),
            }
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
        os.replace(tmp, self.path)
        self._state = state
        self._mtime = None  # 下次 get() 重读

    def _read_raw(self) -> dict:
        try:
            raw = json.loads(self.path.read_text("utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}


# ---------- 命令行：最后一道保险 ----------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="鱼的电源开关（命令行兜底）")
    parser.add_argument("--path", default=str(DEFAULT_PATH), help="power.json 路径")
    parser.add_argument("--sleep", action="store_true", help="让她睡着")
    parser.add_argument("--wake", action="store_true", help="让她醒过来")
    parser.add_argument("--show", action="store_true", help="看当前状态（默认）")
    args = parser.parse_args(argv)

    store = PowerStore(args.path)

    if args.sleep:
        state = store.sleep(by="cli", reason="命令行")
        print(f"睡着了（自 {time.strftime('%H:%M', time.localtime(state.since / 1000))} 起）")
        return 0

    if args.wake:
        _, slept = store.wake(by="cli")
        print(f"醒了。睡了 {int(slept)} 分钟。" if slept else "醒了。")
        return 0

    state = store.get()
    if state.asleep:
        since = time.strftime("%m-%d %H:%M", time.localtime(state.since / 1000))
        print(f"现在：睡着（自 {since} 起，{int(state.slept_minutes)} 分钟）")
    else:
        print("现在：醒着")
    print(f"文件：{store.path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())