r"""把「收微信 / 发微信」抽成一个可替换的通道。

为什么要这一层：
  桥接（``feiyu.bridge``）只管「有消息就处理、有回复就发出去」，不该知道消息是从
  数据库读的还是从测试里喂的。所以这里给三种通道：
    - ConsoleTransport：测试用，消息从队列里喂，回复打印出来；
    - WeChatTransport：直连 ``WeChatBridge/src/wechat_io.py``（要管理员）；
    - WeChatHelperTransport：通过提权的「搬运工」收发，鱼本体保持普通权限（生产用这个）。

一个教训（2026-11-19）：搬运工是长命的。它启动时 import 的 ``wechat_io`` 会一直用到
进程结束——改了解析代码不重载，等于没改（引用消息收不到就是这么来的）。
所以这里连上就核对一次源码指纹（``build``），对不上就让搬运工 ``reload``。
"""

from __future__ import annotations

from .home import data, home, project

import json
import os
import secrets

from .screenlease import touch as touch_screen
import socket
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class Incoming:
    chat_id: str
    sender_id: str
    text: str
    at: int
    sender_name: str = ""
    chat_type: str = "private"
    # 群聊才有意义：群名（用来告诉她「这是哪个群」）和「这条 @ 了她没有」。
    chat_name: str = ""
    at_me: bool = True
    # 引用回复：他长按某条消息回了一句。不给这三个字段，她只知道有人说话，
    # 不知道在回谁、回哪句——听着就像插嘴。
    quote_text: str = ""
    quote_from: str = ""
    quote_mine: bool = False

    def as_dict(self) -> dict:
        return {
            "chat_id": self.chat_id,
            "sender_id": self.sender_id,
            "sender_name": self.sender_name,
            "text": self.text,
            "at": self.at,
            "chat_type": self.chat_type,
            "chat_name": self.chat_name,
            "at_me": self.at_me,
            "quote_text": self.quote_text,
            "quote_from": self.quote_from,
            "quote_mine": self.quote_mine,
        }


class ConsoleTransport:
    """把队列里的消息当成「微信收到的」，把回复打印出来。"""

    def __init__(self) -> None:
        self._inbox: deque[Incoming] = deque()
        self._lock = threading.Lock()
        self.sent: list[tuple[str, str]] = []

    def feed(
        self,
        chat_id: str,
        text: str,
        *,
        sender_id: str | None = None,
        sender_name: str = "",
        chat_type: str = "private",
        chat_name: str = "",
        at_me: bool = True,
        at: int | None = None,
        quote_text: str = "",
        quote_from: str = "",
        quote_mine: bool = False,
    ) -> bool:
        with self._lock:
            self._inbox.append(
                Incoming(
                    chat_id=chat_id,
                    sender_id=sender_id or chat_id,
                    text=text,
                    at=at or int(time.time() * 1000),
                    sender_name=sender_name,
                    chat_type=chat_type,
                    chat_name=chat_name,
                    at_me=at_me,
                    quote_text=quote_text,
                    quote_from=quote_from,
                    quote_mine=quote_mine,
                )
            )
        return True

    def recv_new(self) -> list[dict]:
        with self._lock:
            items = [item.as_dict() for item in self._inbox]
            self._inbox.clear()
        return items

    def send_text(self, chat_id: str, text: str) -> dict:
        # 要碰界面了：先把黑盖掀开，再等它真的让路（500ms 一次的看门狗，
        # 给 0.4 秒足够），不然点击会落在盖上，微信根本点不到。
        touch_screen(why="send_text")
        time.sleep(0.4)
        self.sent.append((chat_id, text))
        print(f"[发→{chat_id}] {text}")
        return {"ok": True}

    def send_quote(self, chat_id: str, text: str, target_text: str) -> dict:
        touch_screen(why="send_quote")
        self.sent.append((chat_id, f"[引用 {target_text}] {text}"))
        print(f"[引用→{chat_id}] {text}  ← {target_text}")
        return {"ok": True}

    def send_image(self, chat_id: str, path: str) -> dict:
        touch_screen(why="send_image")
        print(f"[图→{chat_id}] {path}")
        return {"ok": True, "error": None, "how": "控制台"}

    def window_ready(self) -> dict:
        return {"ok": True, "how": "控制台"}

    def download_image(self, chat_id: str, local_id: int) -> dict:
        return {"ok": False, "error": "控制台没有图片能力"}

    def capture_chat(self, chat_id: str) -> dict:
        touch_screen(why="capture_chat")
        return {"ok": False, "error": "控制台没有截图能力"}

    def close(self) -> None:
        return None


@dataclass(slots=True)


class WeChatTransport:
    """真实微信通道：转发到 WeChatBridge/src/wechat_io.py 的几个原语。

    注意（实测结论）：
      - 读消息走本地数据库，窗口最小化也能收；
      - 发消息走 UIAutomation，要求微信窗口可操作，且**微信与桥接必须同一权限级别**——
        微信若以管理员运行，普通权限的桥接读不到它的无障碍树（UIA 子节点为 0），发送必失败。
      - 因此生产上请用 WeChatHelperTransport，不要用这个直连版本。
    """

    # 2026-12-06 开源：路径改由 home() 推导
    def __init__(self, src_dir: str = str(home("WeChatBridge", "src"))) -> None:
        import sys

        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)
        import wechat_io  # noqa: PLC0415 - 延迟导入，避免没装依赖时整个模块崩掉

        self._io = wechat_io

    def recv_new(self) -> list[dict]:
        return self._io.recv_new()

    def send_text(self, chat_id: str, text: str) -> dict:
        return self._io.send_text(chat_id, text)

    def send_quote(self, chat_id: str, text: str, target_text: str) -> dict:
        return self._io.send_quote(chat_id, text, target_text)

    def send_image(self, chat_id: str, path: str) -> dict:
        return self._io.send_image(chat_id, path)

    def window_ready(self) -> dict:
        return self._io.window_ready()

    def download_image(self, chat_id: str, local_id: int) -> dict:
        return self._io.download_image(chat_id, local_id)

    def capture_chat(self, chat_id: str) -> dict:
        return self._io.capture_chat(chat_id)

    def close(self) -> None:
        return None


# ---------- 搬运工的失败分三种，不能混成一种 ----------
#
# 2026-12-06 修：以前这里只有 RuntimeError 和「连接类异常」两种，_rpc 一律当成断线：
#   · 旧搬运工没有 pin_pause / raise 方法时，面板一点就 3 秒宽限 + UAC；
#   · 关面板时搬运工已经退了，quit 连接被拒 → 退出时弹 UAC，点了「是」反而拉起一个新的。
# 现在按「结果确定不确定」分开：业务错误直接抛给调用方；只有「请求根本没写出去」才重连重试。
class HelperRpcError(RuntimeError):
    """搬运工明确回了 ok:false：这件事没做成，但连接是好的，搬运工也活着。"""


class HelperNotSent(ConnectionError):
    """请求没写出去（没连上 / 握手失败 / 写失败）。只有这一类允许重连后重试。

    2026-12-06：重试时沿用同一个请求 id，新搬运工靠它去重；旧搬运工不认 id，
    所以要尽量只在这种「大概一个字节都没发出去」的情况下重试。
    """


class HelperTimeout(TimeoutError):
    """请求已经写出去，读回包超时。

    结果未知：搬运工可能已经把话发出去了（UIA 打字 + 拟人节流超过 120 秒很正常），
    只是回包没读到。所以绝不能再发一遍——旧搬运工不认 id，重发就是同一句话收两遍；
    recv_new 重放更糟：游标已经推进，重放只会返回空列表，那批消息就永久丢了。
    """


class HelperBroken(ConnectionError):
    """请求已经写出去，但没读到回包（对面关了 / 回包坏了）。结果同样未知，不许重发。"""


class WeChatHelperTransport:
    """通过「微信搬运工」收发：提权的那一半只干收发，鱼本体始终普通权限。

    - 只连 127.0.0.1，一次一 token 鉴权；
    - 搬运工不解析消息内容、不接受动态调用，方法表写死；
    - 连不上就（UAC）拉起它；连上了先核对 wechat_io 的源码指纹。
    """

    # 一次往返最多等多久（秒）。搬运工发一句话要 UIA 打字 + 拟人节流，超过 120 秒完全可能，
    # 所以这个数只决定「多快报错」——超时之后绝不再发一遍（见 HelperTimeout）。
    # 留成类属性：测试可以调小，不用真等两分钟。
    READ_TIMEOUT = 120.0

    # 发消息类的请求读超时之后，要不要按「已经发出去了」交回给上层（见 _send_rpc）。
    # 2026-12-06：默认开着。重发一句比丢一句更伤人——主人会连着收到两遍。
    SEND_TIMEOUT_IS_AMBIGUOUS = True

    # 超过这个秒数的一次往返就记一笔：话发晚了，得能查出慢在哪一步。
    # 放成类属性：测试/别处用 __new__ 拼出来的实例也读得到（以前只有 __init__ 里有）。
    SLOW_RPC = 2.0

    def __init__(
        self,
        port: int = 51999,
        # 2026-12-06 开源：路径改由 home() 推导
        token_file: str = str(data("helper.token")),
        # 2026-12-06 开源：路径改由 home() 推导
        helper_script: str = str(project("feiyu", "wechat_helper_server.py")),
        spawn: bool = True,
    ) -> None:
        self.port = port
        self.token_file = Path(token_file)
        self.helper_script = helper_script
        self.spawn = spawn
        self._sock: socket.socket | None = None
        self._file = None
        self._lock = threading.RLock()
        # 当前这次「逻辑请求」的 id：重连重试沿用同一个，搬运工靠它去重。
        # 2026-12-06：以前 id 恒为 1，读超时重发时搬运工根本认不出是同一个请求。
        self._req_id: str | None = None
        # 旧搬运工把 id 写死或不回 id 时只提示一次，别每来一条都刷屏
        self._id_warned = False
        self.slow_calls: list[tuple[str, float, float]] = []

    # ---------- 连接 ----------

    def _token(self) -> str:
        if self.token_file.exists():
            token = self.token_file.read_text("utf-8").strip()
            if token:
                return token
        token = secrets.token_hex(32)
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(token, "utf-8")
        return token

    @staticmethod
    def _discard(sock, file) -> None:
        """握手没成功时把半开的连接收干净，别留一个没人管的 socket。"""
        for handle in (file, sock):
            try:
                if handle is not None:
                    handle.close()
            except Exception:
                pass

    def _connect(self) -> None:
        """连上并握手。失败一律抛 HelperNotSent：这一种才允许重连重试。

        2026-12-06：顺手把「握手/鉴权失败」也归到这一类（老行为不变），
        但读超时、写完断流都归 HelperTimeout / HelperBroken——结果未知，绝不重发。
        """
        try:
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        except OSError as exc:
            raise HelperNotSent(f"连不上搬运工：{type(exc).__name__}: {exc}") from exc

        file = None
        try:
            sock.settimeout(self.READ_TIMEOUT)
            file = sock.makefile("rwb")
            file.write((self._token() + "\n").encode("utf-8"))
            file.flush()
            hello_line = file.readline()
        except OSError as exc:
            self._discard(sock, file)
            raise HelperNotSent(f"连上搬运工但握手没成：{type(exc).__name__}: {exc}") from exc

        if not hello_line:
            self._discard(sock, file)
            raise HelperNotSent("搬运工没回握手包就断开了")
        try:
            hello = json.loads(hello_line.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            self._discard(sock, file)
            raise HelperNotSent(f"搬运工握手回包坏了：{type(exc).__name__}: {exc}") from exc
        if not isinstance(hello, dict) or not hello.get("ok"):
            self._discard(sock, file)
            detail = hello.get("error") if isinstance(hello, dict) else hello
            raise HelperNotSent(f"搬运工鉴权失败（{detail}）")

        self._sock = sock
        self._file = file
        # 版本核对只是提示，别让它把刚建立的连接搞成「连不上」
        try:
            self._check_version()
        except Exception:  # noqa: BLE001
            pass

    def _rpc_once(self, method: str, params: dict | None = None) -> Any:
        if self._sock is None:
            self._connect()

        # 同一个逻辑请求在重连重试时沿用同一个 id（由 _rpc 放在 _req_id 上）；
        # 别处直接调 _rpc_once 时才另起一个。
        req_id = getattr(self, "_req_id", None) or uuid.uuid4().hex
        payload = json.dumps(
            {"id": req_id, "method": method, "params": params or {}}, ensure_ascii=False
        )
        try:
            self._file.write((payload + "\n").encode("utf-8"))
            self._file.flush()
        except Exception as exc:  # noqa: BLE001  写都失败了：请求没送出去
            raise HelperNotSent(f"请求没写出去：{type(exc).__name__}: {exc}") from exc

        try:
            line = self._file.readline()
        except TimeoutError as exc:  # socket.timeout 就是 TimeoutError
            raise HelperTimeout(
                f"{method} 等回包超过 {self.READ_TIMEOUT:.0f} 秒（结果未知，不重发）"
            ) from exc
        except OSError as exc:
            raise HelperBroken(f"{method} 读回包时断了：{type(exc).__name__}: {exc}") from exc
        if not line:
            raise HelperBroken(f"{method} 的回包没读到：搬运工断开了连接")

        try:
            reply = json.loads(line.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise HelperBroken(f"{method} 的回包不是 JSON：{type(exc).__name__}: {exc}") from exc
        if not isinstance(reply, dict):
            raise HelperBroken(f"{method} 的回包不是对象：{type(reply).__name__}")

        reply_id = reply.get("id")
        if reply_id is not None and str(reply_id) != str(req_id):
            # 旧搬运工可能把 id 写死、或者压根不认这个字段。按老语义处理（只看 ok/result），
            # 但要说一声——不然以后永远不知道去重为什么没生效。
            if not getattr(self, "_id_warned", False):
                self._id_warned = True
                print(
                    f"[bridge] 提示：搬运工回包的 id 对不上（发 {req_id}，回 {reply_id}）。"
                    "它应是旧版，没有请求去重；重启搬运工后才会生效。",
                    flush=True,
                )

        if reply.get("ok") is False:
            raise HelperRpcError(str(reply.get("error") or "搬运工返回失败"))
        return reply.get("result")

    def _rpc_internal(self, method: str, params: dict | None = None) -> Any:
        """连接建立期间自己用的小请求（build / reload）。

        单独给一个 id：别占调用方那个 id——调用方重连重试时要靠它去重，
        被 build 抢走就对不上了。
        """
        saved = getattr(self, "_req_id", None)
        self._req_id = uuid.uuid4().hex
        try:
            return self._rpc_once(method, params)
        finally:
            self._req_id = saved

    def _rpc(self, method: str, params: dict | None = None, *, spawn: bool | None = None) -> Any:
        """一次逻辑请求：只有「没写出去」的失败才重连重试，而且沿用同一个 id。

        2026-12-06 修：
          · 每个请求一个 uuid，重试不重新生成——新搬运工按 id 缓存回包，重复 id 不再执行；
          · 业务错误（ok:false）直接抛 HelperRpcError：连接是好的，不关、不 spawn；
          · 读超时 / 写完之后断流（结果未知）只关连接、直接抛，绝不重发。
        """
        with self._lock:
            allow_spawn = self.spawn if spawn is None else bool(spawn)
            self._req_id = uuid.uuid4().hex
            started = time.monotonic()
            try:
                try:
                    return self._rpc_once(method, params)
                except HelperRpcError:
                    # 搬运工明确说这件事做不了（旧版没有 pin_pause / raise 就是这种）。
                    # 为它去关连接、等 3 秒、弹 UAC，纯属给自己找麻烦。
                    raise
                except Exception as first:  # noqa: BLE001
                    self._close()
                    # 结果未知的失败：搬运工可能已经照做了，重发就是重复（见 HelperTimeout）
                    if isinstance(first, (TimeoutError, HelperBroken)):
                        raise
                    if not allow_spawn:
                        raise
                    # 重连本身失败：抛首次异常——真正的原因在第一次那一下
                    try:
                        self._spawn_helper()
                    except Exception as spawn_err:  # noqa: BLE001
                        raise first from spawn_err
                    # 重连成功但第二次也失败：两个异常都要带上，否则看不到真正原因。
                    # 第二次仍然是同一个 id：新搬运工认得出这是重试。
                    try:
                        return self._rpc_once(method, params)
                    except Exception as second:  # noqa: BLE001
                        raise RuntimeError(
                            f"搬运工重连后仍失败 · 首次={type(first).__name__}: {first} · "
                            f"第二次={type(second).__name__}: {second}"
                        ) from first
            finally:
                # 慢调用要留痕：话发出去晚了，事后得能查出是哪一步慢的
                took = time.monotonic() - started
                if took >= self.SLOW_RPC:
                    print(f"[慢] 搬运工 · {method} 用了 {took:.1f}s", flush=True)
                    slow = getattr(self, "slow_calls", None)
                    if slow is not None:
                        slow.append((method, round(took, 1), time.time()))

    def _close(self) -> None:
        for handle in ("_file", "_sock"):
            try:
                getattr(self, handle).close()
            except Exception:
                pass
            setattr(self, handle, None)

    def _spawn_helper(self) -> None:
        """用 UAC 拉起搬运工。它自己是提权的，但只会收发。

        先给 3 秒宽限：正在重启搬运工的时候（比如 scripts\restart_helper.ps1），
        新的马上就会开始监听。不等这一下就会两边各拉起一个，抢同一个端口，
        抢不到的那个每 5 秒重试一次，白白留个进程在那儿转。
        """
        if self._sock is not None:
            return
        import ctypes
        import sys

        grace = time.monotonic() + 3
        while time.monotonic() < grace:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.3)

        params = f'"{self.helper_script}" --parent-pid {os.getpid()}'
        result = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 0)
        if result <= 32:
            raise RuntimeError(f"拉起搬运工失败（ShellExecuteW={result}）")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.4)
        raise RuntimeError("搬运工 20 秒内没起来")

    # ---------- 版本核对 ----------

    # wechat_io 的源码指纹：搬运工记的是它 import 那一刻的，对不上就说明它在跑旧代码
    IO_SOURCE = Path(home("WeChatBridge", "src", "wechat_io.py"))

    @staticmethod
    def _local_stamp():
        try:
            info = WeChatHelperTransport.IO_SOURCE.stat()
            return [info.st_mtime_ns, info.st_size]
        except OSError:
            return None

    def _check_version(self) -> None:
        """搬运工是长命的：它启动时 import 的 wechat_io 会一直用下去。

        改了解析代码却没让它重载，就是「改了等于没改」——引用收不到就是这么来的。
        这里连上就核对一次；旧搬运工没有 build 方法，那就直说，别让人猜。

        2026-12-06：顺带问一句有没有请求去重。没有的话，读超时虽然不会重发（客户端已经
        保证了），但「同一个 id 只执行一次」这件事得等搬运工重启才生效——先说清楚。
        """
        local = self._local_stamp()
        try:
            info = self._rpc_internal("build")
        except Exception:  # noqa: BLE001
            print(
                "[bridge] 警告：搬运工是旧版（没有 build 方法），它还在跑启动时的 wechat_io。"
                "改过的解析代码不会生效——关掉那个提权的搬运工再启动鱼。"
            )
            return
        if isinstance(info, dict) and not info.get("dedupe"):
            print(
                "[bridge] 提示：搬运工没有请求去重（旧版）。读超时这边不会重发，"
                "但要让「同一个请求只执行一次」生效，得重启搬运工。",
                flush=True,
            )
        remote = info.get("stamp") if isinstance(info, dict) else None
        if local and remote and list(remote) != list(local):
            print(f"[bridge] 搬运工在跑旧代码（{remote} ≠ {local}），让它重载……")
            try:
                self._rpc_internal("reload")
                again = (self._rpc_internal("build") or {}).get("stamp")
                if again and list(again) != list(local):
                    print("[bridge] 警告：重载后仍然对不上，请关掉搬运工再启动鱼。")
            except Exception as exc:  # noqa: BLE001
                print(f"[bridge] 警告：让搬运工重载失败：{exc}")

    # ---------- 协议 ----------

    def recv_new(self) -> list[dict]:
        # 故意不走 _send_rpc：丢一批消息也得让上层看见，不能假装收到了。
        # 新搬运工会按 id 把「那一批」缓存下来，重发才拿得回同一批（旧搬运工拿不回，但至少不重复）。
        return self._rpc("recv_new") or []

    def _send_rpc(self, method: str, params: dict) -> dict:
        """发消息这一类请求：结果未知时按「已经发出去了」交回上层，绝不在这里重发。

        2026-12-06 修：send_text 读超时的时候，搬运工很可能已经把字打进去了，
        只是回包没读到（UIA 打字 + 拟人节流超过 120 秒很正常）。这时候把异常直接抛上去，
        bridge._sender_loop 会当成发送失败、mark_out_retry 换个新 id 再发一遍——
        主人微信里就是同一句话收到两遍，正是这次要修的那个毛病。
        所以这里用项目里已有的「含糊就按已发处理」语义（bridge 里的 ambiguous + already_pressed）。
        recv_new 不走这一层：宁可报错，也不假装收到了。
        """
        try:
            return self._rpc(method, params) or {"ok": False, "error": "空返回"}
        except (HelperTimeout, HelperBroken) as exc:
            detail = f"{type(exc).__name__}: {exc}"
            if not self.SEND_TIMEOUT_IS_AMBIGUOUS:
                raise
            print(f"[bridge] {method} 没等到回包（{detail}）——可能已经发出去了，不再重发", flush=True)
            return {"ok": False, "ambiguous": True, "already_pressed": True, "error": detail}

    def send_text(self, chat_id: str, text: str) -> dict:
        # 动手之前先掀盖，再等它让路——盖压在最上面时点击会落在盖上，微信点不到。
        touch_screen(why="send_text")
        time.sleep(0.4)
        return self._send_rpc("send_text", {"chat_id": chat_id, "text": text})

    def send_quote(self, chat_id: str, text: str, target_text: str) -> dict:
        touch_screen(why="send_quote")
        time.sleep(0.4)
        return self._send_rpc(
            "send_quote", {"chat_id": chat_id, "text": text, "target_text": target_text}
        )

    def send_image(self, chat_id: str, path: str) -> dict:
        touch_screen(why="send_image")
        time.sleep(0.4)
        try:
            return self._send_rpc("send_image", {"chat_id": chat_id, "path": path})
        except Exception as exc:  # noqa: BLE001  图发不出去不该把整条发送流程炸掉
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def download_image(self, chat_id: str, local_id: int) -> dict:
        touch_screen(why="download_image")
        try:
            return self._rpc("download_image", {"chat_id": chat_id, "local_id": int(local_id)}) or {
                "ok": False,
                "error": "空返回",
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def capture_chat(self, chat_id: str) -> dict:
        touch_screen(why="capture_chat")
        try:
            return self._rpc("capture_chat", {"chat_id": chat_id}) or {"ok": False, "error": "空返回"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def window_ready(self) -> dict:
        try:
            result = self._rpc("window_ready")
        except Exception as exc:  # noqa: BLE001
            return {"ok": True, "unknown": True, "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(result, dict) and result.get("ok") is False:
            return result
        return result or {"ok": True, "unknown": True}

    def ping(self) -> dict:
        return self._rpc("ping") or {}

    def pin_pause(self) -> dict:
        return self._rpc("pin_pause") or {}

    def pin_resume(self) -> dict:
        return self._rpc("pin_resume") or {}

    def close(self) -> None:
        self._close()

    def _port_open(self, timeout: float = 0.5) -> bool:
        """搬运工还在监听吗。只探一下，不说话、不拉起。"""
        try:
            socket.create_connection(("127.0.0.1", self.port), timeout=timeout).close()
            return True
        except OSError:
            return False

    def stop_helper(self) -> None:
        """让搬运工跟着一起退。

        为什么必须有：搬运工是提权的，它自己跑着 UIA/OCR 点鼠标键盘。
        桥接退了它不退，就成了「面板都关了，微信还在抢电脑」——
        主人 2026-11-19 亲口抱怨过。提权进程普通权限杀不掉，
        只能走它自己的 quit（回完话 0.2 秒后 os._exit）。

        2026-12-06 修：以前直接 _rpc("quit")。搬运工已经退了的时候（关面板恰好赶在它退出之后），
        连接被拒 → 当成断线 → 3 秒宽限 + UAC，退出时还弹一个授权框；
        点了「是」反而会拉起一个新的提权搬运工。现在先探端口：没人监听就直接收工，
        发 quit 也一律 spawn=False，绝不在退场路上拉起任何东西。
        """
        with self._lock:
            try:
                if not self._port_open():
                    return
                self._rpc("quit", spawn=False)
            except Exception:  # noqa: BLE001
                pass  # 它已经没了 / 连不上 / 不认识 quit，都不该拦住退场
            finally:
                self._req_id = None
                self._close()
