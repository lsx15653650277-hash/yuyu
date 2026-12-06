"""给她看一眼表情（动图可选帧数）——给 Node 插件调用的小命令行。

为什么要有这个脚本：拆 GIF 帧要用 Pillow，插件跑在 Node 里没有解码器。
插件用 spawnSync + 输出文件（不用管道，沙箱下管道会被挡），读回 JSON。

用法：
    python sticker_look_cli.py --id 3beeac55 --frames 3 --root D:\\...\\media --out result.json

输出文件内容：{ok, id, total, frames: [绝对路径...], temp, error}
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", required=True)
    parser.add_argument("--frames", type=int, default=1)
    parser.add_argument("--root", default="")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    payload: dict
    try:
        from feiyu import sticker_lib

        got = sticker_lib.frames(args.id, args.frames, root=args.root or None)
        payload = got
    except Exception as exc:  # noqa: BLE001
        payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    Path(args.out).write_text(json.dumps(payload, ensure_ascii=False), "utf-8")
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())