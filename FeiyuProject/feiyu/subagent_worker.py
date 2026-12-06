"""小工本体：跑一次、自己看超时、写通知，然后散。

为什么超时要自己看：外面（派活那一侧）只负责在下次派活时清扫僵尸，
不会守着这个进程。真跑飞了没人收，所以这里自带一个 watchdog，
到点就写通知 + 结束自己。不许留孤儿。

会话名用 ``feiyu-worker-<job>``：
  wallet.py 只统计 ``feiyu-`` 开头的会话（余额/花费才算得到小工头上），
  而 wallet.py 不在这次可改的清单里。所以带上 feiyu- 前缀，同时保留
  worker- 这个标记——账本里一眼能看出是小工花的。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time

from . import subagent


class _FakeRuntime:
    """测试用的假 runtime：不起 DSH，只按指令睡/吐字/报错。

    指令格式：FEIYU_SUBAGENT_FAKE_RUNTIME="sleep:3;text:5000;fail:说明"
    """

    def __init__(self, _config=None):
        self.spec = {}
        for part in str(os.environ.get("FEIYU_SUBAGENT_FAKE_RUNTIME") or "").split(";"):
            if not part.strip():
                continue
            key, _, value = part.partition(":")
            self.spec[key.strip()] = value.strip()

    def run(self, session_id: str, prompt: str) -> str:
        print(f"[fake] run {session_id} prompt={len(prompt)}", file=sys.stderr)
        time.sleep(float(self.spec.get("sleep") or 0))
        reason = self.spec.get("fail")
        if reason:
            raise RuntimeError(reason)
        chars = int(self.spec.get("text") or 0)
        if chars:
            unit = "假结论看完了。"
            return (unit * (chars // len(unit) + 1))[:chars]
        return "假结论：看完了，就这些。"

    def close(self) -> None:
        pass


def _make_runtime():
    if os.environ.get("FEIYU_SUBAGENT_FAKE_RUNTIME"):
        return _FakeRuntime(None)
    from .runtime import Runtime, RuntimeConfig

    config = RuntimeConfig(extra_args=("--patch", str(subagent.patch_file())))
    return Runtime(config)


def _log(**fields) -> None:
    subagent.record_log(**fields)


def _notify(job: dict, text: str) -> None:
    chat = str(job.get("chat") or "")
    subagent.add_notice(chat, text, kind="info")
    # 2026-11-22：不再顺手把她叫醒。
    # 叫醒的后果是她会主动开口，把结论发到微信里——那是「小工的话」跑到了主人那儿，
    # 而真正该拿到它的是她自己的上下文。结论现在只落到提醒队列里，
    # 她下一次开口时自然就看到了。


def _finish(job: dict, *, state: str, why: str, seconds: float, chars: int, session: str) -> None:
    subagent.update_job(
        str(job.get("id") or ""),
        state=state,
        why=why,
        finished_at=subagent._iso(),
        seconds=round(seconds, 2),
        chars=chars,
    )
    _log(
        job=str(job.get("id") or ""),
        task=subagent.summarize(job.get("task")),
        files=int(job.get("files") or 0),
        seconds=round(seconds, 2),
        chars=chars,
        session=session,
        why=why,
    )


def _watch(job: dict, timeout: float, session: str, done: threading.Event) -> None:
    """等 timeout 秒；正常跑完（done 被置位）就直接收工，不误杀。"""
    if done.wait(timeout):
        return
    _timeout(job, session, done)


def _timeout(job: dict, session: str, done: threading.Event) -> None:
    if done.is_set():
        return
    started = subagent._parse_iso(job.get("run_started_at")) or time.time()
    elapsed = max(0.0, time.time() - started)
    summary = subagent.summarize(job.get("task"))
    _notify(job, f"（小工超时了：「{summary}」，我把他喊停了。）")
    _finish(job, state="failed", why="timeout", seconds=elapsed, chars=0, session=session)
    # 自己这条进程树一起收掉：外面没人守着，留孤儿比超时更糟
    try:
        subprocess.Popen(
            ["taskkill", "/F", "/T", "/PID", str(os.getpid())],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x00000008 | 0x08000000,
            close_fds=True,
        )
    except Exception:  # noqa: BLE001
        pass
    os._exit(1)


def _reason(exc: Exception) -> str:
    text = " ".join(str(exc or "").split())
    if not text:
        text = type(exc).__name__
    return text[:60]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="feiyu.subagent_worker")
    parser.add_argument("--job", required=True)
    args = parser.parse_args(argv)

    job = subagent.get_job(args.job)
    if not job:
        print(f"没有这个 job：{args.job}", file=sys.stderr)
        return 2

    started = time.time()
    session = f"feiyu-worker-{job.get('id')}"
    queue_wait = subagent.QUEUE_WAIT_SECONDS
    try:
        queue_wait = float(os.environ.get("FEIYU_SUBAGENT_QUEUE_WAIT") or queue_wait)
    except (TypeError, ValueError):
        pass

    # 拿一个空闲槽位（最多 3 个同时跑）。全占着就在这儿等，最多 queue_wait 秒。
    slot_index, handle = subagent.acquire_worker_slot(timeout=queue_wait)
    if handle is None:
        summary = subagent.summarize(job.get("task"))
        _notify(job, f"（小工超时了：「{summary}」，我把他喊停了。）")
        _finish(job, state="failed", why="queue_timeout", seconds=time.time() - started,
                chars=0, session=session)
        return 1

    done = threading.Event()
    timeout_seconds = subagent.worker_timeout()
    watchdog = threading.Thread(
        target=_watch, args=(job, timeout_seconds, session, done), daemon=True
    )
    watchdog.start()

    runtime = None
    try:
        subagent.update_job(str(job.get("id") or ""), slot="active", slot_index=slot_index,
                            run_started_at=subagent._iso())
        runtime = _make_runtime()
        prompt = subagent.build_prompt(
            str(job.get("task") or ""),
            list(job.get("file_paths") or []),
            int(job.get("max_chars") or subagent.DEFAULT_MAX_CHARS),
        )
        conclusion = subagent.clip_conclusion(
            runtime.run(session, prompt), int(job.get("max_chars") or subagent.DEFAULT_MAX_CHARS)
        )
        summary = subagent.summarize(job.get("task"))
        # 2026-12-06：先落定再通知。以前 done.set() 在 finally 里，晚于 _notify/_finish，
        # 活刚好在超时边界跑完时 watchdog 会再补一条「小工超时了」，台账还被改成 failed。
        done.set()
        _notify(job, f"（小工回话，你让他看的是「{summary}」：）\n{conclusion}")
        _finish(job, state="done", why="ok", seconds=time.time() - started,
                chars=len(conclusion), session=session)
        return 0
    except Exception as exc:  # noqa: BLE001
        summary = subagent.summarize(job.get("task"))
        _notify(job, f"（小工没干成：「{summary}」——{_reason(exc)}。）")
        _finish(job, state="failed", why="error", seconds=time.time() - started,
                chars=0, session=session)
        return 1
    finally:
        done.set()
        if runtime is not None:
            try:
                runtime.close()
            except Exception:  # noqa: BLE001
                pass
        subagent.release_named(handle)


if __name__ == "__main__":
    raise SystemExit(main())
