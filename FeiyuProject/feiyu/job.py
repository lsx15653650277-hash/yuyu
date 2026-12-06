r"""把面板变成真正的总开关：面板一没，它拉起来的东西全都跟着没。

只靠「面板主动去杀」不够——任务管理器结束进程、蓝屏、面板自己崩，都轮不到它动手，
桥接就留在后台变成"幽灵鱼"。Windows 的 Job Object 是内核级的：

  JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE —— 最后一个句柄关掉时，作业里的进程全杀。

面板创建作业、把桥接塞进去、自己留着句柄。面板怎么死的都无所谓，句柄一关，桥接就没了。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
        ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class KillOnClose:
    """一个作业对象：句柄关掉 = 里面所有进程一起死。"""

    def __init__(self) -> None:
        self._handle = 0
        self.available = False
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(handle)
                return
            self._handle = handle
            self.available = True
        except Exception:  # noqa: BLE001 - 没有作业就是退化到"面板主动杀"
            self._handle = 0
            self.available = False

    def assign(self, pid: int) -> bool:
        """把某个进程塞进作业。它之后生的孩子也自动在里面。"""
        if not self._handle:
            return False
        try:
            kernel32 = ctypes.windll.kernel32
            process = kernel32.OpenProcess(0x0100 | 0x0001 | 0x1000, False, int(pid))  # SET_QUOTA | TERMINATE | QUERY_LIMITED
            if not process:
                return False
            try:
                return bool(kernel32.AssignProcessToJobObject(self._handle, process))
            finally:
                kernel32.CloseHandle(process)
        except Exception:
            return False

    def close(self) -> None:
        if self._handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = 0