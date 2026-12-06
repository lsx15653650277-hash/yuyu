"""记忆库每天自己备份一次（04:00），失败要出声。

为什么单独一个模块：备份是「跑一次就该有结果」的活，不该塞进桥接的主循环里；
桥接只负责把它挂起来（`self.backup_job`），出事由它自己记账、自己通知主人。

规矩（对应 `E:\\鱼空间\\第二批任务交接\\11-指令-任务8.md`）：
  - 每天一次，按**日期**判重，同一天重复触发不重复备份
  - 桥接 04:00 之后才启动的，当天补一次
  - 备份期间崩了，不许留下半截 `.db`（用 `VACUUM INTO` 写到临时名，校验过再改名）
  - 备份必须 integrity_check=ok 且逐表条数/摘要与源库一致，否则算失败
  - 只保留最近 N 份，**只删 `feiyu-*.db`**，别的文件一根手指都不碰
  - 失败：日志一行 + 通知主人；不影响她聊天
"""

from __future__ import annotations

from .home import home, project

import shutil
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

DEFAULT_DATA_DIR = Path(project("data", "memory"))
DEFAULT_BACKUP_DIR = Path(project("data", "backup"))
DB_NAME = "feiyu.db"
KEEP = 14
HOUR = 4
PREFIX = "feiyu-"


class BackupJob:
    def __init__(
        self,
        *,
        data_dir: str | Path = DEFAULT_DATA_DIR,
        backup_dir: str | Path = DEFAULT_BACKUP_DIR,
        store=None,
        owner_chat_id: str = "",
        keep: int = KEEP,
        hour: int = HOUR,
        log: Callable[[str, str], None] | None = None,
        check_interval: float = 60.0,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.backup_dir = Path(backup_dir)
        self.store = store
        self.owner_chat_id = owner_chat_id
        self.keep = keep
        self.hour = hour
        self.log = log or (lambda tag, message: None)
        self.check_interval = check_interval
        self.state_path = self.backup_dir / "state.json"
        self.errors: list[str] = []

    # ---------- 状态 ----------

    def _state(self) -> dict:
        import json

        try:
            value = json.loads(self.state_path.read_text("utf-8"))
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}

    def _save_state(self, value: dict) -> None:
        import json

        self.backup_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(self.state_path)

    # ---------- 备份 ----------

    def _files(self) -> set[Path]:
        if not self.backup_dir.exists():
            return set()
        return set(self.backup_dir.glob("*.db"))

    def due(self, now: datetime | None = None) -> bool:
        now = now or datetime.now()
        state = self._state()
        return str(state.get("lastDate", "")) != now.strftime("%Y-%m-%d")

    def run_once(self, now: datetime | None = None) -> dict:
        """跑一次。返回 {ok, skipped, file, reason, pruned}。"""
        now = now or datetime.now()
        today = now.strftime("%Y-%m-%d")
        state = self._state()
        if str(state.get("lastDate", "")) == today:
            return {"ok": True, "skipped": True, "reason": "今天已经备份过"}

        source = self.data_dir / DB_NAME
        if not source.exists():
            return self._fail(f"没有找到记忆库：{source}", notify=True)

        self.backup_dir.mkdir(parents=True, exist_ok=True)
        import sys

        # 2026-12-06 开源：路径改由 home() 推导
        sys.path.insert(0, str(project()))
        from scripts.memory_backup import do_backup, integrity, snapshot

        before = self._files()
        target: Path | None = None
        try:
            target = do_backup(self.data_dir, self.backup_dir, quiet=True)
            if integrity(target) != "ok":
                raise RuntimeError("备份 integrity_check 不是 ok")
            if snapshot(source) != snapshot(target):
                raise RuntimeError("备份与源库逐表不一致")
        except Exception as exc:  # noqa: BLE001
            # 半截文件不许留：这次新出现的 .db 全删掉（只删本次新冒出来的）
            for path in self._files() - before:
                try:
                    path.unlink()
                except OSError:
                    pass
            for suffix in (".tmp", "-journal", "-wal", "-shm"):
                for path in self.backup_dir.glob(f"*{suffix}"):
                    if path not in before:
                        try:
                            path.unlink()
                        except OSError:
                            pass
            return self._fail(f"{type(exc).__name__}: {exc}", notify=True)

        pruned = self._prune()
        self._save_state(
            {
                "lastDate": today,
                "lastFile": target.name,
                "lastAt": int(time.time() * 1000),
                "bytes": target.stat().st_size,
                "pruned": pruned,
            }
        )
        self.log("备份", f"完成 {target.name}（{target.stat().st_size} 字节，清掉 {pruned} 份旧的）")
        return {"ok": True, "skipped": False, "file": str(target), "pruned": pruned}

    def _prune(self) -> int:
        """只留最近 keep 份。只碰 feiyu-*.db，别的文件不动。

        清理规则只有一份：`scripts/memory_backup.prune_backups`（它会确认文件真的没了，
        因为有的环境 unlink 不报错也不删）。
        """
        import sys

        # 2026-12-06 开源：路径改由 home() 推导
        sys.path.insert(0, str(project()))
        from scripts.memory_backup import prune_backups

        return len(prune_backups(self.backup_dir, self.keep))

    def _fail(self, reason: str, *, notify: bool) -> dict:
        self.errors.append(reason)
        self.log("备份", f"失败：{reason}")
        if notify and self.store is not None and self.owner_chat_id:
            try:
                self.store.enqueue_outgoing(
                    self.owner_chat_id,
                    f"（备份没做成：{reason[:80]}。记忆还在，下次开机再试。）",
                )
            except Exception:
                pass
        return {"ok": False, "skipped": False, "reason": reason}

    # ---------- 循环 ----------

    def loop(self, stop_event=None) -> None:
        """每分钟看一眼：过了 04:00 且今天还没备份，就补一次。睡着也照跑。"""
        while True:
            if stop_event is not None and stop_event.is_set():
                return
            try:
                now = datetime.now()
                if now.hour >= self.hour and self.due(now):
                    self.run_once(now)
            except Exception as exc:  # noqa: BLE001
                self.log("备份", f"循环出错：{type(exc).__name__}: {exc}")
            time.sleep(self.check_interval)