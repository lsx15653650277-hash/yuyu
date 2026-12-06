r"""把 feiyu-life2 的会话日志重新分帧。

背景：DSH 的 session.v4.jsonl.zstd 是一条「帧拼起来」的流，第一帧必须**正好一行**
（{"type":"session",...}）。11-30 那次修补把整份日志压成了一个大帧，DSH 一读就报
`corrupt Zstandard session log: first frame is not exactly one header line`，
于是 resume 必失败、start 又说 already exists，模型就永远调不动。

这个脚本只重排帧，不改任何一行内容：
  第 1 帧 = 头一行；之后一行一帧（和 scripts/merge_life_session.py 的写法一致）。

用法：python reframe_session.py [--dry]
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
from pathlib import Path

import zstandard as zstd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from feiyu.home import HOME  # noqa: E402

# 2026-12-06 开源：路径改由 home() 推导
TARGET = (
    HOME
    / "DSH_HOME"
    / "sessions"
    / "--D-~9C7C~7684~5BB6--"
    / "feiyu-life2"
    / "session.v4.jsonl.zstd"
)


def read_raw(path: Path) -> bytes:
    data = path.read_bytes()
    return zstd.ZstdDecompressor().stream_reader(__import__("io").BytesIO(data)).read()


def reframe(raw: bytes, level: int = 10) -> list[bytes]:
    lines = raw.splitlines(keepends=True)
    if not lines:
        raise SystemExit("空文件，不动")
    if not lines[0].rstrip().startswith(b'{"type": "session"') and not lines[0].startswith(
        b'{"type":"session"'
    ):
        raise SystemExit(f"第一行不像会话头：{lines[0][:120]!r}")
    for index, line in enumerate(lines):
        if not line.endswith(b"\n"):
            lines[index] = line + b"\n"
    compressor = zstd.ZstdCompressor(level=level)
    frames = [compressor.compress(lines[0])]
    for line in lines[1:]:
        frames.append(compressor.compress(line))
    return frames


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry", action="store_true")
    args = parser.parse_args()

    print(f"目标：{TARGET}")
    raw = read_raw(TARGET)
    lines = raw.splitlines()
    print(f"解出 {len(lines)} 行 / {len(raw)} 字节")

    frames = reframe(raw)
    print(f"重新分帧：{len(frames)} 帧（第一帧 {len(frames[0])} 字节）")
    body = b"".join(frames)
    print(f"新文件预计 {len(body)} 字节（原 {TARGET.stat().st_size}）")

    if args.dry:
        print("（--dry，没写）")
        return 0

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = TARGET.with_name(TARGET.name + f".bak-before-reframe-{stamp}")
    shutil.copy2(TARGET, backup)
    print(f"备份：{backup}")

    tmp = TARGET.with_name(TARGET.name + ".tmp")
    with tmp.open("wb") as handle:
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(TARGET)
    print(f"写好了：{TARGET}（{TARGET.stat().st_size} 字节）")

    # 立刻自检：能不能按帧读回来、行数对不对
    reread = read_raw(TARGET)
    print(f"回读：{len(reread.splitlines())} 行 / {len(reread)} 字节；与原文一致={reread == raw}")
    first = zstd.ZstdDecompressor().decompressobj()
    head = first.decompress(TARGET.read_bytes())
    print(f"第一帧行数：{len(head.splitlines())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
