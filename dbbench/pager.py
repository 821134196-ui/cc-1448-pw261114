"""页文件 IO 与磁盘故障注入。

FaultInjector 模拟本地磁盘的两类扰动：
  1. 写延迟窗口：窗口内每次页写按概率附加额外延迟（积压上升）；
  2. 短暂写阻塞闸门：触发后所有页写在闸门上等待 block_duration（写盘线程被卡住）。
所有注入只作用于显式经过 Pager 的页读写；WAL 有独立路径。
"""
from __future__ import annotations

import os
import random
import threading
import time
from typing import Optional

from .config import Config


class FaultInjector:
    def __init__(self, cfg: Config, seed: int = 1448):
        self.cfg = cfg
        self.rng = random.Random(seed)
        self._gate = threading.Event()
        self._gate.set()  # set = 放行
        self._mu = threading.Lock()
        self.phase_t0: Optional[float] = None
        self.block_count = 0
        self.block_wait_s = 0.0
        self.delay_count = 0
        self.delay_s = 0.0
        self.read_delay_count = 0

    def arm(self, phase_t0_perf: float) -> None:
        self.phase_t0 = phase_t0_perf

    def trigger_block(self, duration_s: Optional[float] = None) -> None:
        """关闭写闸门 duration 秒（由 Timer 或调用方控制恢复）。"""
        d = self.cfg.block_duration_s if duration_s is None else duration_s
        self._gate.clear()
        self.block_count += 1
        timer = threading.Timer(d, self._gate.set)
        timer.daemon = True
        timer.start()

    def _phase_time(self) -> float:
        if self.phase_t0 is None:
            return 0.0
        return time.perf_counter() - self.phase_t0

    def maybe_delay(self, kind: str) -> None:
        cfg = self.cfg
        if not cfg.inject_faults:
            return
        if kind == "page_read":
            base = cfg.page_read_latency_us / 1e6
            if base > 0:
                time.sleep(base)
                self.read_delay_count += 1
            return
        if kind == "wal_fsync":
            base = cfg.wal_fsync_latency_us / 1e6
            if base > 0:
                time.sleep(base)
            self._wait_gate()
            return
        if kind == "page_write":
            base = cfg.page_write_latency_us / 1e6
            extra = 0.0
            t = self._phase_time()
            if cfg.stall_start_s <= t <= cfg.stall_start_s + cfg.stall_duration_s:
                with self._mu:
                    if self.rng.random() < cfg.stall_probability:
                        extra = cfg.stall_write_extra_us / 1e6
            if base > 0 or extra > 0:
                d = base + extra
                time.sleep(d)
                self.delay_count += 1
                self.delay_s += d
            self._wait_gate()

    def _wait_gate(self) -> None:
        if not self._gate.is_set():
            t0 = time.perf_counter()
            self._gate.wait()
            with self._mu:
                self.block_wait_s += time.perf_counter() - t0

    def stats(self) -> dict:
        return {
            "block_count": self.block_count,
            "block_wait_s": round(self.block_wait_s, 4),
            "write_delay_count": self.delay_count,
            "write_delay_s": round(self.delay_s, 4),
            "read_delay_count": self.read_delay_count,
        }


class Pager:
    """固定大小页文件的同步读写；同一 fd 的 IO 用锁串行化。"""

    def __init__(self, path: str, page_size: int, faults: Optional[FaultInjector] = None,
                 create: bool = False):
        self.path = path
        self.page_size = page_size
        self.faults = faults or FaultInjector(Config())
        self._io_lock = threading.Lock()
        flags = os.O_RDWR | os.O_CREAT
        self.fd = os.open(path, flags, 0o644)
        if create:
            os.ftruncate(self.fd, page_size)  # 至少元数据页

    def file_pages(self) -> int:
        return os.fstat(self.fd).st_size // self.page_size

    def ensure_pages(self, num_pages: int) -> None:
        with self._io_lock:
            os.ftruncate(self.fd, num_pages * self.page_size)

    def read_page(self, pid: int, buf: Optional[bytearray] = None) -> bytearray:
        if buf is None:
            buf = bytearray(self.page_size)
        with self._io_lock:
            self.faults.maybe_delay("page_read")
            data = os.pread(self.fd, self.page_size, pid * self.page_size)
        n = len(data)
        buf[:n] = data
        if n < self.page_size:
            # 读到 EOF：零填充（理论上不会发生在已分配页上）
            buf[n:] = b"\x00" * (self.page_size - n)
        return buf

    def write_page(self, pid: int, data: bytes) -> None:
        if len(data) != self.page_size:
            raise ValueError(f"page {pid}: need {self.page_size} bytes, got {len(data)}")
        with self._io_lock:
            self.faults.maybe_delay("page_write")
            os.pwrite(self.fd, data, pid * self.page_size)

    def fsync(self) -> None:
        with self._io_lock:
            os.fsync(self.fd)

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass
