"""长期记忆库的本地接口：127.0.0.1 + token，行分隔 JSON。

为什么要有它：她的记忆工具在 Node 插件里（DSH 那一侧），
记忆库是 Python（Engrava）。中间必须有一道门，否则两边各写各的，
又是两条线。门只开在本机回环地址上，第一行必须是 token。

方法表写死，没有 eval，没有 shell。
"""

from __future__ import annotations

from .home import home, project

import json
import os
import socket
import socketserver
import threading
from pathlib import Path
from typing import Any

DEFAULT_PORT = 52001
TOKEN_FILE = Path(project("data", "memory.token"))


def load_or_create_token(path: Path = TOKEN_FILE) -> str:
    import secrets

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        token = path.read_text("utf-8").strip()
        if token:
            return token
    token = secrets.token_hex(32)
    path.write_text(token, "utf-8")
    return token


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        server: "MemoryServer" = self.server  # type: ignore[assignment]
        first = self.rfile.readline(65536).decode("utf-8", "replace").strip()
        if first != server.token:
            self._send({"ok": False, "error": "unauthorized"})
            return
        self._send({"ok": True, "result": "ok"})  # 鉴权回执

        while True:
            line = self.rfile.readline(16 * 1024 * 1024)
            if not line:
                break
            try:
                request = json.loads(line.decode("utf-8", "replace"))
            except Exception:
                self._send({"ok": False, "error": "bad json"})
                continue
            request_id = request.get("id")
            try:
                result = server.dispatch(
                    str(request.get("method", "")), request.get("params") or {}
                )
                self._send({"id": request_id, "ok": True, "result": result})
            except Exception as exc:  # noqa: BLE001 - 任何异常都要回到她那边，不能断
                # 空文本、纯标点这类是「她写错了」而不是「库坏了」，
                # 别把 ValueError: 这个前缀丢给她看。
                message = str(exc) if isinstance(exc, ValueError) else f"{type(exc).__name__}: {exc}"
                self._send({"id": request_id, "ok": False, "error": message})

    def _send(self, payload: dict[str, Any]) -> None:
        try:
            self.wfile.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            self.wfile.flush()
        except Exception:
            pass


class _Server(socketserver.ThreadingTCPServer):
    # 2026-12-06：Windows 的 SO_REUSEADDR 允许第二个实例绑同一个端口（不报 EADDRINUSE），
    # 于是两个 Engrava store 写同一个库，一个 VACUUM 时另一个报 database is locked。
    # 这里要独占：绑不上就带原因退出，别静默共存。
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def server_bind(self):
        if os.name == "nt":
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


class MemoryServer:
    """薄薄一层：把 MemoryService 的同步方法摊成 RPC。"""

    def __init__(self, service, port: int = DEFAULT_PORT, token: str | None = None) -> None:
        self.service = service
        self.token = token or load_or_create_token()
        self._server = _Server(("127.0.0.1", port), _Handler)
        self._server.token = self.token  # type: ignore[attr-defined]
        self._server.dispatch = self.dispatch  # type: ignore[attr-defined]
        self._thread: threading.Thread | None = None
        self.port = port

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="memory-server", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        try:
            self._server.shutdown()
            self._server.server_close()
        except Exception:
            pass

    # ---------------- 方法表 ----------------

    def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        service = self.service

        if method == "remember":
            memory = service.remember(
                str(params.get("text", "")),
                kind=str(params.get("kind") or "fact"),
                subject=str(params.get("subject") or "owner"),
                importance=float(params.get("importance") or 0.5),
                source=str(params.get("source") or "tool"),
                supersedes=params.get("supersedes") or None,
            )
            return {"memory": memory.as_dict(), "total": service.count()}

        if method == "recall":
            limit = int(params.get("limit") or 5)
            hits = service.recall(str(params.get("query", "")), max(1, min(20, limit)))
            return {"items": [m.as_dict() for m in hits]}

        if method == "recent":
            limit = int(params.get("limit") or 10)
            # 2026-12-06 修：按创建时间排，不按 updated_at。遗忘引擎每轮写
            # low_streak 都会把 updated_at 刷新，拿它排会变成「最近被处理过」。
            items = sorted(service.all(), key=lambda m: m.created_at or "", reverse=True)
            return {"items": [m.as_dict() for m in items[: max(1, limit)]]}

        if method == "get":
            memory = service.get(str(params.get("memory_id", "")))
            return {"memory": memory.as_dict() if memory else None}

        if method == "reinforce":
            service.reinforce(str(params.get("memory_id", "")))
            return {"ok": True}

        if method == "update":
            changes = params.get("changes") or {}
            memory = service.update(str(params.get("memory_id", "")), **changes)
            return {"memory": memory.as_dict()}

        if method == "forget":
            # 她的删除权：正文和摘要删掉，一级标题留着（她越不过这条线）
            memory = service.self_forget(str(params.get("memory_id", "")))
            return {"memory": memory.as_dict()}

        if method == "tombstone":
            memory = service.tombstone(
                str(params.get("memory_id", "")),
                by=str(params.get("by") or "system"),
                reason=str(params.get("reason") or ""),
            )
            return {"memory": memory.as_dict()}

        if method == "forget_cycle":
            from .forgetting import cycle

            report = cycle(
                service,
                dry_run=bool(params.get("dry_run")),
                vacuum=bool(params.get("vacuum", True)),
            )
            return report

        if method == "count":
            return {"count": service.count()}

        if method == "ping":
            return {"ok": True, "count": service.count()}

        raise ValueError(f"没有这个方法：{method}")


# 2026-12-06 开源：路径改由 home() 推导
def open_memory(data_dir: str | Path = str(project("data", "memory"))):
    from .memory_service import open_service

    return open_service(data_dir)


if __name__ == "__main__":
    import time

    service = open_memory()
    server = MemoryServer(service)
    server.start()
    print(f"记忆接口已在 127.0.0.1:{server.port} 上跑着，token 在 {TOKEN_FILE}")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        server.stop()
        service.close()