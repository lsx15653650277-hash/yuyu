r"""让机器在她干活的时候别睡过去。

为什么要有这个文件：这台机器只有「现代待机（S0 连接待机）」，没有 S3 也没有休眠。
待机时桌面进程会被冻住——鱼不是崩了，是被按了暂停：她不回话、定时器不走、
搬运工的 socket 超时，醒过来之后还得靠重连恢复。合盖是最容易触发的一条路。

两道保险：
  1. 电源设置（scripts\keep_awake.ps1）：合盖 = 不采取任何操作，待机超时 = 从不。
     这是根本，但需要管理员。
  2. 这个文件：进程运行期间向系统声明「我需要醒着」（SetThreadExecutionState）。
     它挡不住合盖待机（那是电源策略决定的），但能挡住「空闲多久自动睡」。

Windows 的连续标志只对调用它的那个线程有效，所以必须有一个活着的线程一直举着。
"""

from __future__ import annotations

import ctypes
import threading

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class KeepAwake:
    """一个 daemon 线程，替她把「别睡」这个状态一直举着。"""

    def __init__(self, interval_seconds: float = 60.0) -> None:
        self._interval = interval_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _announce(flags: int) -> bool:
        try:
            return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
        except Exception:  # noqa: BLE001 - 非 Windows / 无权限都不该拖垮桥接
            return False

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="keep-awake")
        self._thread.start()

    def _run(self) -> None:
        self._announce(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        while not self._stop.wait(self._interval):
            # 定期重申一次：有些电源策略会在屏幕关掉后把「系统需要」清掉
            self._announce(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)

    def stop(self) -> None:
        self._stop.set()
        # 交还控制权，否则机器再也睡不了
        self._announce(ES_CONTINUOUS)
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()