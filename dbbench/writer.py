"""后台写盘线程：按脏页积压动态调整每轮刷写额度。

quota(backlog) = clamp(min_quota + gain * backlog, min_quota, max_quota)
积压越多，每轮刷的页越多；无积压时短睡等待。每个 tick 记录
(t_rel, backlog, flushable, quota, flushed) 供报告分析额度调整与排空。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from .config import Config


@dataclass
class WriterTick:
    t_rel: float
    backlog: int
    flushable: int
    quota: int
    flushed: int
    batch_s: float


class BackgroundWriter(threading.Thread):
    def __init__(self, pool, cfg: Config, phase_t0_holder: dict | None = None):
        super().__init__(name="bg-writer", daemon=True)
        self.pool = pool
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.ticks: list[WriterTick] = []
        self._t0 = time.perf_counter()
        # phase_t0_holder 由负载控制器写入 {"t0": perf}，用于时间轴对齐
        self.phase_t0_holder = phase_t0_holder or {}
        self.total_flushed = 0

    def request_stop(self, timeout: float = 5.0) -> None:
        self.stop_event.set()
        self.join(timeout=timeout)

    def adaptive_quota(self, backlog: int) -> int:
        cfg = self.cfg
        q = int(cfg.writer_min_quota + cfg.writer_backlog_gain * backlog)
        return max(cfg.writer_min_quota, min(cfg.writer_max_quota, q))

    def _rel(self) -> float:
        t0 = self.phase_t0_holder.get("t0", self._t0)
        return time.perf_counter() - t0

    def run(self) -> None:
        cfg = self.cfg
        tick_interval = 0.02  # 50Hz 时间序列，足以刻画 250ms 写阻塞与额度调整
        last_tick = time.perf_counter()
        flushed_since_tick = 0
        while not self.stop_event.is_set():
            backlog = self.pool.dirty_count()
            flushable = self.pool.dirty_flushable_count()
            quota = self.adaptive_quota(backlog)
            t0 = time.perf_counter()
            flushed = self.pool.flush_dirty_batch(quota)
            batch_s = time.perf_counter() - t0
            self.total_flushed += flushed
            flushed_since_tick += flushed

            now = time.perf_counter()
            if now - last_tick >= tick_interval:
                self.ticks.append(WriterTick(
                    t_rel=round(self._rel(), 4),
                    backlog=backlog, flushable=flushable,
                    quota=quota, flushed=flushed_since_tick,
                    batch_s=round(batch_s, 6),
                ))
                last_tick = now
                flushed_since_tick = 0

            if flushed == 0:
                self.stop_event.wait(cfg.writer_idle_sleep)
            else:
                self.stop_event.wait(cfg.writer_tick_sleep)
