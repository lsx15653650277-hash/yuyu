"""Agent 运行时封装：一个常驻的 DSH runtime，按会话串行地回答。

为什么要包一层：
  1. 启动那些坑（dsh.cmd 的引号、两个 DSH_DESKTOP_* 环境变量）只在这里出现一次；
  2. run() 不是线程安全的并发友好——同一个 runtime 同时发两个请求会交错，
     所以这里用一把锁把「一次问答」串起来（低频场景下，串行是正确性优先于吞吐）；
  3. echo 模式让管道可以在没有模型、没有微信的情况下先跑通。
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field

from .home import HOME

# 2026-12-06 开源：路径改由 home() 推导
DSH_CMD_DEFAULT = str(
    HOME
    / "DSH_HOME"
    / "electron-user-data"
    / "cli"
    / "68693d02ab4fbb2331b8cc39915322e48e61f06d4d1b31e7d19913202857bc8a"
    / "bin"
    / "dsh.cmd"
)
APP_EXE = r"D:\DSH\DSH NEXT\DSH NEXT.exe"
APP_BOOTSTRAP = r"D:\DSH\DSH NEXT\resources\app.asar\lib\desktop-cli.js"


@dataclass(slots=True)
class RuntimeConfig:
    # 2026-12-06 开源：路径改由 home() 推导
    dsh_home: str = str(HOME / "DSH_HOME")
    workspace: str = str(HOME)  # 2026-12-06 开源：路径改由 home() 推导
    provider: str = "dashscope"
    model: str = "deepseek-v4.1-flash"
    profile: str = "sdk"
    dsh_cmd: str = DSH_CMD_DEFAULT
    echo: bool = False
    initialize_timeout_seconds: float = 60.0
    # 一轮问答最多等多久（秒）。SDK 默认 None = 永远等下去。
    # 2026-12-06：19:12 那一轮有个模型请求在连接上干挂了 290 秒，
    # 桥接是串行的，她被这一下堵住近五分钟，主人那边看着就是「卡住了」。
    # 给个上限：超时就抛错，桥接自己会重开 runtime 再试一次。
    request_timeout_seconds: float = 300.0
    # 追加到启动命令后面的参数（例如小工那套 --patch 覆盖层）。
    # 只允许加在 --profile 之后，别动现有顺序。
    extra_args: tuple[str, ...] = ()
    # 额外塞给子进程的环境变量（面板里配的密钥走这里，不写进任何 YAML）
    extra_env: dict[str, str] = field(default_factory=dict)


class RuntimeTransportError(RuntimeError):
    """传输 / 协议层失败：连不上、超时、回包坏了、会话打不开。

    2026-12-06 新增：只有这一类才值得把 runtime 整个重开再跑一遍。
    """


class EmptyReply(RuntimeError):
    """这一轮跑完了，但她一个字都没说（final_response 空，或者 finish_reason 就是 error）。

    2026-12-06 修：以前这种情况抛的是普通 RuntimeError，桥接分不清「模型没回」和
    「连不上」，一律 restart + 用同一个 prompt 再跑一轮。她这一轮可能已经用 say_to
    把话说完了（说话走 outbound 队列），重放就是那句话再发一遍。
    所以单列一种异常：见到它就当「她这轮没说话」，不重启、不重放。
    """


@dataclass(slots=True)
class RunResult:
    """一次 run 的结果：把「传输/协议失败」和「跑完了但没说话」分开。

    ok=False      传输/协议失败（可以重开 runtime 再试）
    ok=True 且 text 非空  她说的话
    ok=True 且 text 为空  「她这轮没说话」——不是故障，绝不能因此重放

    2026-12-06 新增。run() 还是返回 str（别处都在用），它只是在这上面加了一层判断。
    """

    text: str = ""
    finish_reason: str = ""
    ok: bool = True
    error: str = ""

    @property
    def spoke(self) -> bool:
        return bool(self.text)


class Runtime:
    """常驻 runtime。第一次 run 时懒启动，之后复用。"""

    def __init__(self, config: RuntimeConfig | None = None) -> None:
        self.config = config or RuntimeConfig()
        self._lock = threading.Lock()
        self._harness = None
        self._sessions: dict[str, object] = {}
        # 关过之后就别再自己复活：退出流程里任何一次迟到的 run() 都不该再拉起一个新进程
        self._closed = False

    # ---------- 启动 ----------

    def start(self) -> None:
        if self.config.echo:
            return
        if self._closed:
            raise RuntimeError("runtime 已经关了，别再调了（要重启就先 restart()）")
        if self._harness is not None:
            return
        from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig

        # 2026-11-30：不套 cmd /c。带空格的路径经 cmd 转义后会变成 \\"C: 这种
        # UNC 形状，cmd 直接报「The network path was not found」，DSH 起不来。
        # 参数分开传，让系统自己处理引号。
        launch = [
            self.config.dsh_cmd,
            "--profile",
            self.config.profile,
            *self.config.extra_args,
        ]
        cfg = DeepSeekHarnessConfig(
            provider=self.config.provider,
            model=self.config.model,
            profile=self.config.profile,
            dsh_bin=self.config.dsh_cmd,
            dsh_home=self.config.dsh_home,
            cwd=self.config.workspace,
            env={
                "DSH_HOME": self.config.dsh_home,
                "DSH_DESKTOP_APP_EXECUTABLE": APP_EXE,
                "DSH_DESKTOP_DSH_BOOTSTRAP": APP_BOOTSTRAP,
                **dict(self.config.extra_env or {}),
            },
            initialize_timeout_seconds=self.config.initialize_timeout_seconds,
            request_timeout_seconds=self.config.request_timeout_seconds,
        )
        harness = DeepSeekHarness(cfg, _launch_args=launch)
        harness.start()
        self._harness = harness

    # ---------- 问答 ----------

    def _session(self, session_id: str):
        """拿一个会话句柄：进程内缓存 → 先尝试恢复 → 恢复不了才新建。

        为什么要"先恢复"：runtime 重启后，磁盘上已经有这个 session，
        直接 start_session 会报 `already exists`，消息就永远发不出去。

        2026-12-06 改：只有"确实没有这个会话"才新建。别的失败（日志坏了、
        格式不认识、被占着）绝不能拿同一个 id 去 start——
          · start 会写出一个新的空会话，把她的日记盖掉；
          · 而多数情况下 runtime 回一句 `already exists`，真正的原因
            （`corrupt Zstandard session log: ...`）就被埋得看不见了。
            那天模型整晚调不动，日志里只剩 already exists，谁都看不出为啥。
        """
        cached = self._sessions.get(session_id)
        if cached is not None:
            return cached
        try:
            session = self._harness.resume_session(session_id)
        except Exception as resume_error:  # noqa: BLE001
            message = str(resume_error)
            # SDK 的约定：缺的、坏的、被占的都会抛。只有 "not found" 是"还没有"。
            if "not found" not in message.lower():
                raise RuntimeError(
                    f"会话 {session_id} 打不开：{message}\n"
                    f"（会话文件在 {self.config.dsh_home}\\sessions 下；"
                    f"如果是 corrupt Zstandard session log，跑 scripts\\reframe_session.py 重排帧）"
                ) from resume_error
            session = self._harness.start_session(session_id)
        self._sessions[session_id] = session
        return session

    def run_result(self, session_id: str, text: str) -> RunResult:
        """跑一轮，把「传输失败」和「跑完了但没说话」分开告诉调用方。

        传输类的失败不抛，用 ok=False 表示（方便调用方统一处理重试）；
        真抛的只有编程错误。run() 是在这上面加一层老契约。
        """
        if self.config.echo:
            return RunResult(text=f"[echo] {text}", finish_reason="echo")

        try:
            self.start()
            with self._lock:  # 串行：正确性优先，低频场景够用
                session = self._session(session_id)
                result = session.run(text)
        except Exception as exc:  # noqa: BLE001  连不上/超时/会话打不开：这一种才可重试
            return RunResult(
                ok=False,
                finish_reason="transport",
                error=str(exc) or type(exc).__name__,
            )
        # 记账挂在唯一跑模型的出口上，别处不用管
        try:
            from . import wallet

            wallet.record_run(result, session_id=session_id)
        except Exception:
            pass
        finish = str(getattr(result, "finish_reason", "") or "")
        reply = str(getattr(result, "final_response", "") or "").strip()
        return RunResult(text=reply, finish_reason=finish)

    def run(self, session_id: str, text: str) -> str:
        """跑一轮对话，返回她的回复文本。同一时刻只允许一轮。

        2026-12-06 修：空回复改抛 EmptyReply（＝「她这轮没说话」，不是传输失败），
        桥接见到它就不会 restart + 重放 prompt。
        """
        result = self.run_result(session_id, text)
        if not result.ok:
            raise RuntimeTransportError(result.error or "模型调用失败")
        if not result.spoke:
            raise EmptyReply(f"她没说话（finish_reason={result.finish_reason}）")
        return result.text

    def steer(self, session_id: str, text: str) -> bool:
        """趁她正忙，把一句话塞进正在跑的那一轮（不打断、不占锁）。

        2026-11-28：主人要求「像我思考时插话那样」。SDK 里有两条路：
        ``session/query`` 会一直阻塞到整轮跑完（run 用的就是它），
        ``session/prompt`` 立刻返回、由运行时把内容交给会话，下一步就能看见。
        这里走后者，失败就当没插上，不影响主流程。
        """
        if self.config.echo or not text.strip():
            return False
        if self._harness is None:
            return False
        try:
            client = getattr(self._harness, "_client", None)
            if client is None:
                return False
            blocks = [{"type": "text", "text": text}]
            client.session_prompt(session_id, blocks)
            return True
        except Exception:  # noqa: BLE001  插不上就算了，绝不拖累主流程
            return False

    def restart(self) -> None:
        """把 harness 和会话句柄全丢掉，下一次 run 重新拉起。

        为什么需要：机器睡过去再醒（合盖、待机）时，DSH 子进程可能已经没了，
        可会话句柄还挂在它上面——不重建，之后每条消息都报同一个错，
        人就觉得「她死了」。
        """
        with self._lock:
            if self._harness is not None:
                try:
                    self._harness.close()
                except Exception:  # noqa: BLE001
                    pass
                self._harness = None
            self._sessions.clear()
            self._closed = False

    def close(self) -> None:
        """关掉 runtime，并清干净会话句柄。

        2026-12-06：以前只把 _harness 置空，_sessions 里还挂着旧 harness 的 Session。
        之后再 run() 会 start() 起一个新的 A，而缓存里的 Session 会把旧 client 复活成 B，
        于是两个 DSH runtime 同时在跑，退出时只关掉 A，B 永久漏掉。
        """
        self._closed = True
        if self._harness is not None:
            try:
                self._harness.close()
            finally:
                self._harness = None
        self._sessions.clear()

    # ---------- 记账 ----------

    def record_usage(self, result) -> None:  # pragma: no cover - 兼容旧调用
        try:
            from . import wallet

            wallet.record_run(result)
        except Exception:
            pass
