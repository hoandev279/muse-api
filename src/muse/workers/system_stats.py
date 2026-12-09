"""CPU/RAM của máy worker (Windows, qua ctypes — không cần thêm thư viện).

commit_free_gb là phần bộ nhớ ảo còn cấp được (RAM + pagefile): trình duyệt
không đóng làm cạn số này trước khi RAM vật lý đầy.
"""

from __future__ import annotations

import ctypes
import sys
from typing import Any

GB = 1024**3


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _FileTime(ctypes.Structure):
    _fields_ = [("low", ctypes.c_ulong), ("high", ctypes.c_ulong)]

    @property
    def value(self) -> int:
        return (self.high << 32) | self.low


class SystemStats:
    def __init__(self) -> None:
        self._last_times: tuple[int, int] | None = None

    def sample(self) -> dict[str, Any]:
        if sys.platform != "win32":
            return {}
        stats: dict[str, Any] = {}
        status = _MemoryStatus()
        status.dwLength = ctypes.sizeof(_MemoryStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            stats["ram_total_gb"] = round(status.ullTotalPhys / GB, 1)
            stats["ram_free_gb"] = round(status.ullAvailPhys / GB, 1)
            stats["commit_free_gb"] = round(status.ullAvailPageFile / GB, 1)
        idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
        if ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        ):
            # kernel đã gồm idle: bận = (kernel + user - idle) / (kernel + user).
            total, idle_time = kernel.value + user.value, idle.value
            if self._last_times is not None:
                total_delta = total - self._last_times[0]
                idle_delta = idle_time - self._last_times[1]
                if total_delta > 0:
                    stats["cpu"] = round(100 * (1 - idle_delta / total_delta))
            self._last_times = (total, idle_time)
        return stats
