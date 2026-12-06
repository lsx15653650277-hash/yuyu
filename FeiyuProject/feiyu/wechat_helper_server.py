r"""微信搬运工（需要管理员权限的那一半）。

它只有两个本事：
    recv_new()              取新消息
    send_text(chat_id, 文本) 发一条消息

它**不会**：
    - 调用任何模型
    - 执行任何来自消息内容的指令
    - 读写家目录以外的文件（除了微信自己的数据）
    - 把消息内容做任何判断

通信：只监听 127.0.0.1 的一个端口，用一次性 token 鉴权，
协议是换行分隔的 JSON，方法名写死，没有 eval、没有 shell。

由鱼本体（普通权限）通过 UAC 拉起；也可以手工以管理员身份运行。
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

# 这个文件既会被当模块导入，也会被 UAC 直接当脚本跑（python wechat_helper_server.py），
# 所以相对导入会炸：脚本模式下 __package__ 是空的。两条路都兜住。
try:
    from .home import home, project
except ImportError:  # 被当脚本跑
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from feiyu.home import home, project

ROOT = Path(project())
LOG = ROOT / "logs" / "wechat-helper.log"
TOKEN_FILE = ROOT / "data" / "helper.token"
DEFAULT_PORT = 51999

# 抖音登录期间临时让出最上层。状态只存在搬运工进程里，默认永远不暂停。
# 任何异常、超时或调用方忘记恢复，最多 10 分钟后自动恢复置顶。
_PIN_LOCK = threading.Lock()
_PIN_PAUSED_UNTIL = 0.0
PIN_PAUSE_MAX_SECONDS = 600.0


def pin_paused() -> bool:
    with _PIN_LOCK:
        return time.monotonic() < _PIN_PAUSED_UNTIL


def pause_pin() -> dict:
    """临时取消微信置顶，供需要显示前台窗口的登录流程使用。"""
    global _PIN_PAUSED_UNTIL
    with _PIN_LOCK:
        _PIN_PAUSED_UNTIL = time.monotonic() + PIN_PAUSE_MAX_SECONDS
    try:
        from feiyu.window_rest import clear_topmost

        changed = clear_topmost()
    except Exception as exc:  # noqa: BLE001
        changed = 0
        say(f"临时取消微信置顶失败：{type(exc).__name__}: {exc}")
    say("微信置顶已临时暂停")
    return {"paused": True, "cleared": changed, "max_seconds": PIN_PAUSE_MAX_SECONDS}


def resume_pin() -> dict:
    """恢复微信置顶，并清除临时暂停状态。"""
    global _PIN_PAUSED_UNTIL
    with _PIN_LOCK:
        _PIN_PAUSED_UNTIL = 0.0
    try:
        from feiyu.window_rest import set_topmost

        pinned = set_topmost()
    except Exception as exc:  # noqa: BLE001
        pinned = 0
        say(f"恢复微信置顶失败：{type(exc).__name__}: {exc}")
    say("微信置顶已恢复")
    return {"paused": False, "pinned": pinned}

# 它被谁拉起来、当前目录是哪儿都不一定（面板拉起时 cwd 不在项目里），
# 所以自己把项目根塞进 sys.path，否则下面那些 `from feiyu...` 会 ModuleNotFoundError，
# 而且只在日志里留一句「不影响用」——等于降级/抬窗口悄悄全失效（2026-11-20 就中了）。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LOG.parent.mkdir(parents=True, exist_ok=True)
TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)


def say(message: str) -> None:
    try:
        with LOG.open("a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n")
    except Exception:
        pass


def load_or_create_token() -> str:
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text("utf-8").strip()
        if token:
            return token
    token = secrets.token_hex(32)
    TOKEN_FILE.write_text(token, "utf-8")
    return token


class Worker:
    """唯一碰微信的地方。方法表写死，不接受动态调用。

    重要：搬运工是**长命**的（提权起来一次就一直在），鱼重启只是重连。
    所以它在启动那一刻 import 到的 wechat_io 会一直用到进程结束——
    改了解析代码不重载，就等于没改（引用消息收不到就是这么来的）。
    这里每次调用前对比源文件的 mtime，变了就 reload。
    """

    SOURCE = Path(home("WeChatBridge", "src", "wechat_io.py"))

    def __init__(self) -> None:
        self._stamp = None
        self._last_error = ""
        self.io = None
        self._load(announce=False)

    def _stamp_now(self):
        try:
            info = self.SOURCE.stat()
            return (info.st_mtime_ns, info.st_size)
        except OSError:
            return None

    def _load(self, *, announce: bool = True) -> bool:
        """（重新）加载 wechat_io。返回 True 表示这次真的重载了。"""
        import importlib

        # 2026-12-06 开源：路径改由 home() 推导
        sys.path.insert(0, str(home("WeChatBridge", "src")))
        # 2026-12-06 开源：账号不写默认值，由 integration.json / 环境变量提供
        os.environ.setdefault("WECHAT_ACCOUNT", "")
        # 把拟人节流调成「常驻聊天」那一档：默认档 120 秒只许写 6 次，
        # 冷却 30~75 秒——字打进输入框后干等着不回车的元凶就是它。
        try:
            # 2026-12-06 开源：路径改由 home() 推导
            sys.path.insert(0, str(project()))
            from feiyu.rhythm_tune import apply as _tune_rhythm

            tuned = _tune_rhythm()
            if tuned.get("ok"):
                gap = tuned.get("gap")
                say(f"节奏档：写动作间隔 {gap}，120 秒内上限 {tuned.get('burst')} 次")
        except Exception as exc:  # noqa: BLE001
            say(f"节奏档没调上（不影响收发）：{type(exc).__name__}: {exc}")
        if self.io is None:
            import wechat_io  # noqa: PLC0415

            self.io = wechat_io
            self._stamp = self._stamp_now()
            return False
        before = self._stamp
        self.io = importlib.reload(self.io)
        self._stamp = self._stamp_now()
        if announce:
            say(f"wechat_io 源码变了，已重载（{before} → {self._stamp}）")
        return True

    def _refresh(self) -> None:
        now = self._stamp_now()
        if now and now != self._stamp:
            try:
                self._load()
            except Exception as exc:  # noqa: BLE001
                # 重载失败别把搬运工搞死：继续用旧的，至少还能收发。
                # 但**绝不能推进指纹**——一推，这份坏源码就被永久钉住，
                # 下次源码没变就再也不会重试（这就是它以前一直拿着旧代码跑的原因）。
                self._last_error = f"{type(exc).__name__}: {exc}"
                say(f"重载 wechat_io 失败（保留旧模块，下次继续试）：{self._last_error}")

    def build(self):
        """给鱼本体认版本用：源码的 mtime+大小，改没改一眼就知道。

        2026-12-06：多报一个 dedupe——鱼本体连上来就知道这个搬运工会不会按 id 去重。
        没有这个字段的是旧搬运工：读超时那边不会重发（客户端保证），但「同一个请求
        只执行一次」要等搬运工重启才生效。
        """
        return {
            "stamp": self._stamp_now(),
            "source": str(self.SOURCE),
            "pid": os.getpid(),
            "last_error": self._last_error,
            "dedupe": True,
            "dedupe_limit": DEDUPE_LIMIT,
        }

    def reload(self):
        changed = self._load()
        return {"reloaded": changed, "stamp": self._stamp_now()}

    def recv_new(self):
        self._refresh()
        return self.io.recv_new()

    def send_text(self, chat_id: str, text: str):
        self._refresh()
        if not isinstance(chat_id, str) or not isinstance(text, str):
            return {"ok": False, "error": "参数类型不对"}
        return self.io.send_text(chat_id, text)

    def send_quote(self, chat_id: str, text: str, target_text: str):
        self._refresh()
        if not isinstance(chat_id, str) or not isinstance(text, str):
            return {"ok": False, "error": "参数类型不对"}
        return self.io.send_quote(chat_id, text, str(target_text or ""))

    def download_image(self, chat_id: str, local_id: int):
        self._refresh()
        return self.io.download_image(chat_id, int(local_id))

    def capture_chat(self, chat_id: str):
        self._refresh()
        return self.io.capture_chat(chat_id)

    def send_image(self, chat_id: str, path: str):
        self._refresh()
        if not isinstance(chat_id, str) or not isinstance(path, str):
            return {"ok": False, "error": "参数类型不对"}
        return self.io.send_image(chat_id, path)

    def window_ready(self):
        self._refresh()
        checker = getattr(self.io, "window_ready", None)
        if checker is None:
            return {"ok": True, "unknown": True}
        return checker()

    def ping(self):
        return {"pong": True, "admin": bool(__import__("ctypes").windll.shell32.IsUserAnAdmin())}


# ---------- 同一个请求只执行一次 ----------
#
# 2026-12-06 修：以前客户端每个请求都写死 "id": 1，读超时之后重发时搬运工根本认不出
# 是同一个请求，于是 send_text 让主人收到两遍、recv_new 更糟：游标已经推进、回包也发过了，
# 重放只会返回空列表——那批新消息就永久丢了。
# 现在客户端每个请求带一个 uuid，这里按 id 把回包记下来；重发时直接回同一份，不再执行。
DEDUPE_LIMIT = 128
# 同 id 的请求正在跑时，后来的那条最多等它多久（要比客户端的读超时长，不然等不到结果）
DEDUPE_WAIT_SECONDS = 300.0


class ReplyCache:
    """最近 N 条回包，按 (请求 id, 方法, 参数) 存。

    recv_new 的回包必须连「那批消息」一起存：搬运工一旦回了包游标就推进了，
    重放时再去查库只会是空的——那批消息就永久丢了。
    """

    def __init__(self, limit: int = DEDUPE_LIMIT) -> None:
        self._limit = int(limit)
        self._lock = threading.Lock()
        self._order: deque[str] = deque()
        self._items: dict[str, dict] = {}
        self._running: dict[str, threading.Event] = {}

    @staticmethod
    def key(request: dict) -> str | None:
        """算出这个请求的身份。认不出来就返回 None（＝不去重）。

        只认字符串 id，而且把方法名和参数一起算进去——旧的桥接所有请求都用 id=1，
        要是按 id 去重，它的第二次 send_text 会拿到上一次 recv_new 的回包，等于直接把旧桥接弄坏。
        """
        req_id = request.get("id")
        if not isinstance(req_id, str) or len(req_id) < 16:
            return None
        method = str(request.get("method") or "")
        params = json.dumps(request.get("params") or {}, sort_keys=True, ensure_ascii=False, default=str)
        digest = hashlib.sha256(params.encode("utf-8")).hexdigest()[:16]
        return f"{req_id}|{method}|{digest}"

    def begin(self, key: str | None) -> tuple[bool, threading.Event | None]:
        """这个请求该由我来执行吗。

        (True, None)   = 没跑过、也没人在跑，我来；
        (False, None)  = 已经跑完了，回缓存那一份；
        (False, 事件)  = 同一个请求正在跑，等它跑完再取缓存，绝不再执行一遍。
        读超时重发时，第一次往往还没执行完——只查「已完成」的缓存会漏掉这种情况，
        所以两个都要看。
        """
        if key is None:
            return True, None
        with self._lock:
            if key in self._items:
                return False, None
            running = self._running.get(key)
            if running is None:
                self._running[key] = threading.Event()
                return True, None
            return False, running

    def finish(self, key: str | None, response: dict | None) -> None:
        """把回包记下来，并放行等着的那个请求。"""
        with self._lock:
            event = self._running.pop(key, None)
            if key is not None and isinstance(response, dict):
                if key in self._items:
                    try:
                        self._order.remove(key)
                    except ValueError:
                        pass
                self._items[key] = response
                self._order.append(key)
                while len(self._order) > self._limit:
                    oldest = self._order.popleft()
                    self._items.pop(oldest, None)
            if event is not None:
                event.set()

    def get(self, key: str | None) -> dict | None:
        if key is None:
            return None
        with self._lock:
            return self._items.get(key)


#: 全进程一份：搬运工是长命的，缓存跟着进程活
REPLIES = ReplyCache()


def _dispatch(worker: Worker, request: dict) -> dict:
    """真正执行一个请求（方法表写死，不接受动态调用）。"""
    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}

    try:
        if method == "ping":
            return {"id": req_id, "ok": True, "result": worker.ping()}
        if method == "build":
            return {"id": req_id, "ok": True, "result": worker.build()}
        if method == "reload":
            return {"id": req_id, "ok": True, "result": worker.reload()}
        if method == "pin_pause":
            return {"id": req_id, "ok": True, "result": pause_pin()}
        if method == "pin_resume":
            return {"id": req_id, "ok": True, "result": resume_pin()}
        if method == "quit":
            # 先回话再退，别让对面卡在等回包上
            def _bye() -> None:
                # 退出前把微信的置顶取消掉：主人不要她一关掉、微信还赖在最上面
                try:
                    from feiyu.window_rest import clear_topmost

                    clear_topmost()
                except Exception:  # noqa: BLE001 - 退不干净也得退
                    pass
                os._exit(0)

            threading.Timer(0.2, _bye).start()
            return {"id": req_id, "ok": True, "result": {"bye": True}}
        if method == "recv_new":
            return {"id": req_id, "ok": True, "result": worker.recv_new()}
        if method == "send_text":
            return {
                "id": req_id,
                "ok": True,
                "result": worker.send_text(str(params.get("chat_id", "")), str(params.get("text", ""))),
            }
        if method == "send_quote":
            return {
                "id": req_id,
                "ok": True,
                "result": worker.send_quote(
                    str(params.get("chat_id", "")),
                    str(params.get("text", "")),
                    str(params.get("target_text", "")),
                ),
            }
        if method == "send_image":
            return {
                "id": req_id,
                "ok": True,
                "result": worker.send_image(str(params.get("chat_id", "")), str(params.get("path", ""))),
            }
        if method == "download_image":
            return {
                "id": req_id,
                "ok": True,
                "result": worker.download_image(str(params.get("chat_id", "")), int(params.get("local_id") or 0)),
            }
        if method == "window_ready":
            return {"id": req_id, "ok": True, "result": worker.window_ready()}
        if method == "raise":
            # 把微信窗口抬到前面（收在托盘里也行）。
            # 必须走这里：微信是提权进程，普通权限叫不动它（SetForegroundWindow 被拒）。
            from feiyu.window_rest import raise_window

            return {"id": req_id, "ok": True, "result": bool(raise_window())}
        if method == "capture_chat":
            return {
                "id": req_id,
                "ok": True,
                "result": worker.capture_chat(str(params.get("chat_id", ""))),
            }
        return {"id": req_id, "ok": False, "error": f"未知方法: {method}"}
    except Exception as exc:  # noqa: BLE001
        return {"id": req_id, "ok": False, "error": f"{type(exc).__name__}: {exc}"}


def handle_line(worker: Worker, line: str, cache: ReplyCache | None = None) -> dict | None:
    """处理一行请求。整个进程只有这里决定「要不要真的执行」。"""
    try:
        request = json.loads(line)
    except Exception:
        return {"id": None, "ok": False, "error": "bad json"}
    if not isinstance(request, dict):
        return {"id": None, "ok": False, "error": "bad request"}

    replies = cache if cache is not None else REPLIES
    key = replies.key(request)
    owner, running = replies.begin(key)
    if not owner:
        # 桥接读超时重发了同一个请求：等前一次跑完，回它那一份，绝不再执行一遍。
        if running is not None:
            running.wait(DEDUPE_WAIT_SECONDS)
        cached = replies.get(key)
        if isinstance(cached, dict):
            say(
                f"重复请求 {request.get('method')}（id={str(request.get('id'))[:8]}）"
                "· 回上次那份，没有再执行一次"
            )
            return cached
        return {"id": request.get("id"), "ok": False, "error": "同一请求还在处理中，没有重复执行"}

    response: dict
    try:
        response = _dispatch(worker, request)
    except Exception as exc:  # noqa: BLE001  兜底：别让缓存永远停在「正在跑」
        response = {"id": request.get("id"), "ok": False, "error": f"{type(exc).__name__}: {exc}"}
    replies.finish(key, response)
    return response


def serve(port: int, token: str) -> None:
    worker = Worker()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))
    server.listen(4)
    say(f"开始监听 127.0.0.1:{port}")

    while True:
        conn, _addr = server.accept()
        threading.Thread(target=session, args=(worker, conn, token), daemon=True).start()


def session(worker: Worker, conn: socket.socket, token: str) -> None:
    buffer = b""
    authorized = False
    try:
        conn.settimeout(120)
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue

                if not authorized:
                    # 第一行必须是 token
                    if text == token:
                        authorized = True
                        conn.sendall(b'{"ok":true,"result":"ok"}\n')
                    else:
                        say("鉴权失败，断开连接")
                        conn.sendall(b'{"ok":false,"error":"unauthorized"}\n')
                        return
                    continue

                started = time.monotonic()
                response = handle_line(worker, text)
                took = time.monotonic() - started
                if took >= 2.0:
                    # 慢在哪一步：搬运工这边留一笔。桥接那边「已发」迟到时，
                    # 对一下这两个时间，就知道是收消息慢还是发消息慢，不用猜。
                    try:
                        asked = json.loads(text).get("method", "?")
                    except Exception:
                        asked = "?"
                    say(f"慢调用 {asked} 用了 {took:.1f}s")
                if response is not None:
                    conn.sendall((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        say(f"连接异常: {type(exc).__name__}: {exc}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def watch_parent(pid: int) -> None:
    """桥接没了就跟着退：不留一个提权进程在后台点鼠标键盘。

    为什么靠进程句柄而不是 psutil：搬运工是提权起的，环境里不一定有 psutil；
    OpenProcess + WaitForSingleObject 是系统自带的，父进程一死立刻返回。
    父进程号被系统复用了也不算大问题——那种情况极少，而且真复用了我们本来就该活着。
    """
    if pid <= 0:
        return
    import ctypes

    SYNCHRONIZE = 0x00100000
    INFINITE = 0xFFFFFFFF
    handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not handle:
        say(f"看不住父进程 {pid}（可能已经没了），照常跑")
        return
    try:
        ctypes.windll.kernel32.WaitForSingleObject(handle, INFINITE)
        say(f"桥接（{pid}）退了，搬运工跟着退")
        # 面板一关，微信就别再赖在最上面：这是主人要的「关上就退回」。
        try:
            from feiyu.window_rest import clear_topmost

            clear_topmost()
        except Exception:  # noqa: BLE001 - 撤不撤得掉都得退
            pass
        threading.Timer(0.3, lambda: os._exit(0)).start()
    finally:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass


def main() -> int:
    port = int(os.environ.get("FEIYU_HELPER_PORT") or DEFAULT_PORT)
    token = load_or_create_token()
    parent = 0
    argv = sys.argv[1:]
    for index, item in enumerate(argv):
        if item == "--parent-pid" and index + 1 < len(argv):
            try:
                parent = int(argv[index + 1])
            except ValueError:
                parent = 0
        elif item.startswith("--parent-pid="):
            try:
                parent = int(item.split("=", 1)[1])
            except ValueError:
                parent = 0
    say(f"启动，admin={bool(__import__('ctypes').windll.shell32.IsUserAnAdmin())} port={port} parent={parent}")

    # 光取消置顶还不够：她要是被人盖在后面，主人得点一下才看得见。
    # 刚起来这会儿她本来也该露个面，就顺手抬一次——只抬这一次，之后不再抢焦点。
    try:
        from feiyu.window_rest import raise_window

        if raise_window():
            say("微信窗口抬到前面了")
        else:
            say("微信窗口没抬上来（可能没开着）")
    except Exception as exc:  # noqa: BLE001
        say(f"启动时抬窗口没成（不影响用）：{type(exc).__name__}: {exc}")

    # 微信一直压在最上面：以前 uiautomation 每摸一次窗口就顺手置顶，看着像天然如此；
    # 微信 4.x 不再这么干了，就得自己钉。这里没有开关——跑着就钉，退出就撤。
    try:
        from feiyu.window_rest import count_windows, set_topmost

        found = count_windows(include_hidden=True)
        pinned = set_topmost()
        if not found:
            say("微信置顶：没找到微信窗口（微信没开）")
        elif pinned:
            say(f"微信置顶：找到 {found} 个，钉上 {pinned} 个")
        else:
            say(f"微信置顶：找到 {found} 个，本来就钉着")
    except Exception as exc:  # noqa: BLE001
        say(f"置顶没设成（不影响用）：{type(exc).__name__}: {exc}")

    def pin_loop() -> None:
        """掉了就钉回去。

        微信自己重建窗口、最小化再恢复、别的程序抢前台，都可能把 TOPMOST 抹掉；
        已经钉着的时候 set_topmost 直接跳过，扫一遍窗口不到 1 毫秒。
        """
        from feiyu.window_rest import set_topmost

        while True:
            time.sleep(2)
            try:
                if pin_paused():
                    continue
                changed = set_topmost()
                if changed:
                    say(f"置顶掉了，重新钉上 {changed} 个")
            except Exception:  # noqa: BLE001 - 钉不上就下次再试
                pass

    threading.Thread(target=pin_loop, daemon=True).start()

    if parent > 0:
        threading.Thread(target=watch_parent, args=(parent,), daemon=True).start()
    while True:
        try:
            serve(port, token)
        except OSError as exc:
            say(f"端口占用或监听失败: {exc}，5 秒后重试")
            time.sleep(5)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
