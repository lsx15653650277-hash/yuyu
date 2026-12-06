"""小工：把杂活派出去，派完就走。

为什么要有这一层：
  她的会话历史每轮都要重发一遍（约 78k token），一份 50KB 的文本塞进去
  就是永久多背 1.5 万 token。小工在**自己的会话**里读那些材料，干完就散，
  回到她眼前的只有一段不超过 1200 字的结论，材料不进她的历史。

异步 ≠ 并行（2026-12-06 起是「最多三个并行」）：
  同年 12 月主人要的是能同时安排三个小工，所以现在是 3 个槽位并发，
  第 4 个起排队（最多 2 个），排满就直说忙不过来。
  并发是**有代价**的：每个小工自己起一个 DSH runtime、各烧各的 token，
  三个一起跑就是三份内存和三份钱——派之前该想清楚值不值。

这个模块只做三件事：校验参数、登记 job、起一个游离的 worker 进程。
**dispatch 不许等小工跑完**——它从进到出必须在 1 秒以内。
"""

from __future__ import annotations

from .home import home, project

import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

PROJECT_ROOT = Path(project())
HOME_ROOT = Path(home())

DEFAULT_MAX_CHARS = 8000        # 小工看一份文件默认能看的字数
HARD_MAX_CHARS = 40000             # 一次最多搬给它多少字
MIN_MAX_CHARS = 200
MAX_FILES = 5
MAX_TASK_CHARS = 2000
MAX_FILE_BYTES = 40 * 1024 * 1024   # 40MB：和文件库同一个上限
# 2026-12-06：主人要的是「同时三个小工在跑」，不是「一个干活两个排队」。
# 槽位 3 个、排队 2 个；超出去就直说忙不过来。
MAX_SLOTS = 3
MAX_QUEUE = 2
STALE_AFTER_SECONDS = 180
DEDUPE_WINDOW_SECONDS = 600
DEFAULT_TIMEOUT_SECONDS = 90.0
QUEUE_WAIT_SECONDS = 170.0
SUMMARY_CHARS = 40

WORKER_MUTEX = r"Local\FeiyuWorker"          # 兼容旧的单槽语义（is_busy 之外的地方别再用）
WORKER_SLOT_NAMES = [f"Local\\FeiyuWorker-{index}" for index in range(1, MAX_SLOTS + 1)]
JOBS_MUTEX = r"Local\FeiyuSubagentJobs"

ERROR_ALREADY_EXISTS = 183
STILL_ACTIVE = 259

_kernel32 = None


def _k32():
    global _kernel32
    if _kernel32 is None:
        _kernel32 = ctypes.windll.kernel32
    return _kernel32


# ---------- 路径（全部可以用环境变量改，测试靠这个隔离） ----------


def data_dir() -> Path:
    return Path(os.environ.get("FEIYU_SUBAGENT_DATA") or (PROJECT_ROOT / "data" / "subagent"))


def jobs_file() -> Path:
    return data_dir() / "jobs.jsonl"


def log_file() -> Path:
    return Path(os.environ.get("FEIYU_SUBAGENT_LOG") or (PROJECT_ROOT / "logs" / "subagent.jsonl"))


def awake_file() -> Path:
    return Path(os.environ.get("FEIYU_SUBAGENT_AWAKE") or (PROJECT_ROOT / "data" / "awake.json"))


def db_path() -> Path:
    return Path(os.environ.get("FEIYU_SUBAGENT_DB") or (PROJECT_ROOT / "data" / "bridge.sqlite"))


def patch_file() -> Path:
    return Path(os.environ.get("FEIYU_SUBAGENT_PATCH") or (PROJECT_ROOT / "data" / "worker.patch.yml"))


def watching_file() -> Path:
    # 2026-12-06 开源：路径改由 home() 推导
    return Path(
        os.environ.get("FEIYU_SUBAGENT_WATCHING") or str(home("serene", "state", "watching.json"))
    )


def worker_timeout() -> float:
    try:
        value = float(os.environ.get("FEIYU_SUBAGENT_TIMEOUT") or DEFAULT_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


# ---------- 命名互斥体（照抄 bridge.acquire_db_lock 的做法：存在即被占） ----------


def acquire_named(name: str, timeout: float = 0.0):
    """拿一个命名互斥体：拿到返回句柄，拿不到（别人正拿着）返回 None。

    用「对象存在」表示「被占」：谁创建了它并且握着句柄不放，谁就是持有者；
    进程一退，句柄自动关，锁也就没了。和 bridge 那把是一套语义。
    """
    kernel32 = _k32()
    deadline = time.perf_counter() + max(0.0, float(timeout))
    while True:
        handle = kernel32.CreateMutexW(None, False, name)
        if kernel32.GetLastError() != ERROR_ALREADY_EXISTS:
            return handle
        kernel32.CloseHandle(handle)
        if time.perf_counter() >= deadline:
            return None
        time.sleep(0.05)


def release_named(handle) -> None:
    if handle:
        try:
            _k32().CloseHandle(handle)
        except Exception:  # noqa: BLE001
            pass


def acquire_worker_slot(timeout: float = 0.0):
    """拿一个空闲的小工槽位。返回 (序号, 句柄)；全占着返回 (0, None)。

    一个槽位一把命名互斥体：进程一退句柄自动关，锁跟着没，不会留下假占用。
    """
    deadline = time.perf_counter() + max(0.0, float(timeout))
    while True:
        for index, name in enumerate(WORKER_SLOT_NAMES, start=1):
            handle = acquire_named(name, timeout=0.0)
            if handle is not None:
                return index, handle
        if time.perf_counter() >= deadline:
            return 0, None
        time.sleep(0.1)


def free_slots() -> int:
    """现在还有几个空槽（探完立刻放手，不占锁）。"""
    free = 0
    for name in WORKER_SLOT_NAMES:
        handle = acquire_named(name, timeout=0.0)
        if handle is not None:
            free += 1
            release_named(handle)
    return free


def is_busy() -> bool:
    """三个槽都占满了才算忙。"""
    return free_slots() == 0


def pid_alive(pid) -> bool:
    try:
        number = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if number <= 0:
        return False
    kernel32 = _k32()
    handle = kernel32.OpenProcess(0x1000, False, number)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    code = ctypes.c_ulong(0)
    ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
    kernel32.CloseHandle(handle)
    return bool(ok) and int(code.value) == STILL_ACTIVE


def _kill_tree(pid) -> None:
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(int(pid))],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000,
            timeout=10,
        )
    except Exception:  # noqa: BLE001
        pass


# ---------- job 台账（只追加，读的时候取每个 id 的最后一条） ----------


@contextmanager
def jobs_lock():
    handle = acquire_named(JOBS_MUTEX, timeout=3.0)
    try:
        yield
    finally:
        release_named(handle)


def read_jobs() -> dict[str, dict]:
    path = jobs_file()
    if not path.exists():
        return {}
    result: dict[str, dict] = {}
    try:
        text = path.read_text("utf-8")
    except OSError:
        return result
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        job_id = str(row.get("id") or "")
        if job_id:
            result[job_id] = row
    return result


def get_job(job_id: str) -> dict | None:
    return read_jobs().get(str(job_id))


def _append_job(row: dict) -> None:
    path = jobs_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def update_job(job_id: str, **fields) -> dict:
    """把 job 的新状态追加一行（整条记录写全，读的时候按 id 取最后一条）。"""
    with jobs_lock():
        jobs = read_jobs()
        base = dict(jobs.get(str(job_id)) or {"id": str(job_id)})
        base.update(fields)
        base["updated_at"] = _iso()
        _append_job(base)
    return base


def _iso(moment: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(moment or time.time()))


def _parse_iso(value) -> float | None:
    try:
        return time.mktime(time.strptime(str(value), "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return None


def summarize(task: str, limit: int = SUMMARY_CHARS) -> str:
    """任务摘要：结果回来时她可能在聊别的，没有摘要就会张冠李戴。"""
    text = " ".join(str(task or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


# ---------- 校验 ----------


def _under_home(raw: str) -> bool:
    try:
        target = Path(raw).expanduser()
        resolved = target.resolve() if target.is_absolute() else (PROJECT_ROOT / target).resolve()
    except (OSError, RuntimeError):
        return False
    try:
        return resolved.is_relative_to(HOME_ROOT.resolve())
    except ValueError:
        return False


def _clamp_chars(value) -> int:
    try:
        number = int(value or DEFAULT_MAX_CHARS)
    except (TypeError, ValueError):
        number = DEFAULT_MAX_CHARS
    return max(MIN_MAX_CHARS, min(HARD_MAX_CHARS, number))


def _fail(text: str, why: str) -> dict:
    return {"ok": False, "text": text, "why": why, "job": None}


def _owner_chat() -> str:
    try:
        return str(json.loads(watching_file().read_text("utf-8")).get("owner_chat_id") or "")
    except Exception:  # noqa: BLE001
        return ""


# ---------- 通知（worker 用；这里也用一点，给僵尸补） ----------


def add_notice(chat: str, text: str, kind: str = "info") -> bool:
    if not chat:
        return False
    try:
        from .store import Store

        store = Store(db_path())
        try:
            store.add_notice(chat, text, kind=kind)
        finally:
            store.close()
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------- 清扫 ----------


def sweep_stale(now: float | None = None) -> list[str]:
    """把超时/僵尸的 running 标成 stale，并给它们对应的聊天补一条通知。

    只在派新活之前顺手做，不许阻塞派活：扫的是个小文件，毫秒级。
    """
    moment = now or time.time()
    jobs = read_jobs()
    touched: list[str] = []
    for job_id, row in jobs.items():
        if str(row.get("state") or "") != "running":
            continue
        # 2026-12-06 修：以前用 started_at（含排队时间）比 180 秒，而排队上限 170
        # 加单次超时 90 = 260 秒——第三个活刚排到就被自己的清扫杀掉，还通知主人
        # 「上次那个活没干完」。现在：抢到锁之后才按 run_started_at 算。
        run_started = _parse_iso(row.get("run_started_at"))
        if run_started is None:
            started = _parse_iso(row.get("started_at")) or moment
            if moment - started <= QUEUE_WAIT_SECONDS + 60:
                continue
        elif moment - run_started <= worker_timeout() + 60:
            continue
        pid = row.get("pid")
        if pid and pid_alive(pid):
            _kill_tree(pid)  # 残留进程，顺手清掉
        update_job(job_id, state="stale", why="stale", finished_at=_iso(moment))
        chat = str(row.get("chat") or "")
        if add_notice(chat, "（上次叫小工看的那个活没干完，进程没了。）"):
            touched.append(chat)
    return touched


# ---------- 派活 ----------


def _spawn_worker(job_id: str) -> int:
    flags = 0x00000800 | 0x08000000  # DETACHED_PROCESS | CREATE_NO_WINDOW
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    # 输出必须落盘：以前接的是 DEVNULL，小工崩了、卡住了，一点痕迹都没有，
    # 只能看到「job 一直 running」。2026-11-22 就因为看不见，白查了半天。
    output = None
    try:
        # 2026-12-06 开源：路径改由 home() 推导
        log_path = project("logs") / f"subagent-{job_id}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        output = log_path.open("a", encoding="utf-8")
    except Exception:  # noqa: BLE001
        output = None
    process = subprocess.Popen(
        [sys.executable, "-m", "feiyu.subagent_worker", "--job", job_id],
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=output if output is not None else subprocess.DEVNULL,
        stderr=subprocess.STDOUT if output is not None else subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
        env=env,
    )
    if output is not None:
        output.close()
    return int(process.pid)


def dispatch(
    chat: str,
    task: str,
    files: list[str] | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict:
    """校验参数 → 清扫残留 → 入队 → 起小工进程 → 立刻返回。

    返回 {"ok": bool, "text": str, "why": str, "job": str|None}
    这个函数**不许**等小工跑完；从进到出必须 <1 秒。
    """
    chat = str(chat or "").strip() or _owner_chat()
    task = str(task or "").strip()
    max_chars = _clamp_chars(max_chars)

    if not chat:
        return _fail("不知道该把结果告诉谁：现在没有正在说话的聊天。", "no_chat")
    if not task:
        return _fail("这个活没说清——要我干什么，一句话。", "empty_task")
    if len(task) > MAX_TASK_CHARS:
        return _fail("这个活太大了，拆成两件再叫我。", "task_too_long")

    wanted = [str(item).strip() for item in (files or []) if str(item).strip()]
    if len(wanted) > MAX_FILES:
        return _fail("一次最多看 5 个文件，这个我分开叫。", "too_many_files")

    resolved: list[str] = []
    for raw in wanted:
        if not _under_home(raw):
            return _fail(f"这个文件不在我能碰的地方：{raw}。", "outside_home")
        path = Path(raw)
        if not path.is_file():
            return _fail(f"找不到这个文件：{raw}。", "missing_file")
        try:
            size = path.stat().st_size
        except OSError:
            return _fail(f"找不到这个文件：{raw}。", "missing_file")
        if size > MAX_FILE_BYTES:
            return _fail("这个文件太大了，先挑一段给我看。", "file_too_big")
        resolved.append(str(path))

    # 派新活之前顺手清扫：不阻塞，毫秒级
    try:
        sweep_stale()
    except Exception:  # noqa: BLE001
        pass

    jobs = read_jobs()

    # 同一个活刚派过：别让她一着急连叫两遍，两份小工同时读同一堆材料
    fingerprint = (task, tuple(resolved))
    now = time.time()
    for row in jobs.values():
        if str(row.get("state") or "") != "running":
            continue
        started = _parse_iso(row.get("started_at")) or 0
        if now - started > DEDUPE_WINDOW_SECONDS:
            continue
        if (str(row.get("task") or ""), tuple(row.get("file_paths") or [])) == fingerprint:
            return _fail("这个我刚叫过人了，等他的结果。", "duplicate")
    waiting = [row for row in jobs.values() if str(row.get("state") or "") == "running"
               and str(row.get("slot") or "") == "queued" and pid_alive(row.get("pid"))]
    free = free_slots()

    if free > 0:
        slot = "active"
        text = f"已经叫小工去了（现在空着 {free} 个槽，最多同时 {MAX_SLOTS} 个）。"
    else:
        if len(waiting) >= MAX_QUEUE:
            # 槽位全占着、队也排满：直接告诉她满了，别让她以为派出去了。
            # 额度这件事不通知主人（2026-11-22 定），她自己安排就行。
            return _fail(
                f"{MAX_SLOTS} 个小工都在干、{MAX_QUEUE} 个在排队，这个活没派出去。等会儿再来。",
                "busy",
            )
        slot = "queued"
        text = f"{MAX_SLOTS} 个小工都在干，这个先排着（排队 {len(waiting) + 1}/{MAX_QUEUE}）。"

    stamp = time.strftime("%Y%m%d-%H%M%S")
    job_id = f"j-{stamp}-{uuid.uuid4().hex[:4]}"
    record = {
        "id": job_id,
        "chat": chat,
        "task": task,
        "files": len(resolved),
        "file_paths": resolved,
        "max_chars": max_chars,
        "started_at": _iso(now),
        "pid": 0,
        "state": "running",
        "slot": slot,
    }
    _append_job(record)

    try:
        pid = _spawn_worker(job_id)
    except Exception as exc:  # noqa: BLE001
        update_job(job_id, state="failed", why=f"spawn: {type(exc).__name__}: {exc}")
        return _fail("没叫动小工（派活这一步没起来），等会儿再叫他。", "spawn_failed")

    update_job(job_id, pid=pid)
    return {"ok": True, "text": text, "why": slot, "job": job_id}


# ---------- 提示词 ----------


def build_prompt(task: str, files: list[str] | None, max_chars: int) -> str:
    """小工的固定模板：不寒暄、不扮演、不解释自己是谁。"""
    lines = [
        "你是被派来干一件杂活的小工。不寒暄、不扮演谁、不解释自己是谁。",
        f"只做这一件事：{task}",
        "",
    ]
    if files:
        lines.append("只能看这几个文件：")
        for path in files:
            lines.append(f"- {path}")
    else:
        lines.append("这次没有指定文件，需要什么自己找，但别乱翻。")
    lines += [
        "",
        "规矩：",
        "- 你只能读、只能看，写不了也上不了网。",
        f"- 只用不超过 {max_chars} 个字说结论。不要复述原文、不要贴大段内容。",
        "- 做不到就直说做不到，并说清卡在哪一步。",
    ]
    return "\n".join(lines)


def clip_conclusion(text: str, max_chars: int) -> str:
    value = str(text or "").strip()
    if len(value) <= max_chars:
        return value
    return value[:max_chars] + f"\n…（后面还有 {len(value) - max_chars} 字，砍了）"


def record_log(**fields) -> None:
    path = log_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"at": _iso(), **fields}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


# ---------- 命令行：派一次活就退 ----------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="feiyu.subagent", description="派个小工去看材料")
    parser.add_argument("--chat", default="", help="结果回给哪个聊天（空 = 主人的私聊）")
    parser.add_argument("--task", default="", help="要他干什么")
    parser.add_argument("--file", dest="files", action="append", default=[], help="要看的文件，可重复")
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS, help="结论最多多少字")
    args = parser.parse_args(argv)

    result = dispatch(args.chat, args.task, args.files, args.max_chars)
    print(result["text"])
    return 0 if result["ok"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
