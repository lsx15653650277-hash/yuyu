"""临时控制微信置顶，供抖音登录脚本调用。"""

from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from feiyu.transport import WeChatHelperTransport


def main(argv: list[str]) -> int:
    action = (argv[1] if len(argv) > 1 else "").strip().lower()
    # 登录按钮可能在桥接刚停、搬运工尚未启动时被点击。这里允许客户端
    # 通过 UAC 拉起搬运工，避免把“没有 helper”误报成“浏览器打不开”。
    transport = WeChatHelperTransport(spawn=True)
    if action == "pause":
        result = transport.pin_pause()
    elif action == "resume":
        result = transport.pin_resume()
    else:
        print("usage: douyin_pin.py pause|resume")
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
