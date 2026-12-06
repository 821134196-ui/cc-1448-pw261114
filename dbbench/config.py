"""可配置项。所有行为参数集中在这里，可用 JSON 覆盖或命令行覆盖。"""
from __future__ import annotations

import dataclasses
import json
import os
from typing import Any

# 扫描策略：
#   bypass    扫描完全绕过缓冲池，直接读页文件（不安装帧）
#   residency 扫描页进入缓冲池但打扫描标记，受驻留上限约束且优先被淘汰
#   lru       基线：扫描与点查一样走普通 Clock/LRU，扫描会污染整个池
SCAN_BYPASS = "bypass"
SCAN_RESIDENCY = "residency"
SCAN_LRU = "lru"
SCAN_MODES = (SCAN_BYPASS, SCAN_RESIDENCY, SCAN_LRU)


@dataclasses.dataclass
class Config:
    # ---- 页与缓存 ----
    page_size: int = 4096
    cache_pages: int = 256          # 缓冲池帧数（page_size * cache_pages = 1 MiB）
    scan_residency_limit: int = 32  # residency 模式下扫描标记帧的最大驻留数

    # ---- 后台写盘调度（按积压调整额度）----
    writer_min_quota: int = 4       # 每轮最少刷多少页
    writer_max_quota: int = 96      # 每轮最多刷多少页
    writer_backlog_gain: float = 0.35  # quota = clamp(min + gain * dirty_backlog)
    writer_idle_sleep: float = 0.002    # 无脏页时休眠秒数
    writer_tick_sleep: float = 0.001     # 有活时每轮之间让出的秒数
    writer_sample_interval: float = 0.05

    # ---- 磁盘故障 / 延迟注入（模拟短暂写盘阻塞）----
    inject_faults: bool = True
    page_write_latency_us: float = 60.0   # 每次页写的基础模拟延迟
    page_read_latency_us: float = 20.0    # 每次页读的基础模拟延迟
    wal_write_latency_us: float = 0.0
    wal_fsync_latency_us: float = 0.0
    stall_start_s: float = 5.0            # 测量阶段开始后多久进入写延迟窗口
    stall_duration_s: float = 4.0
    stall_write_extra_us: float = 1500.0  # 窗口内每次写额外延迟
    stall_probability: float = 0.9
    block_at_s: float = 7.5               # 何时触发一次短暂写阻塞（闸门）
    block_duration_s: float = 0.35

    # ---- 本地负载规模 ----
    num_rows: int = 120_000
    payload_size: int = 96          # 每行定长载荷，记录长 = 10 + payload_size
    hot_keys: int = 64              # 主键热点数量（集中在最前的 1~2 个页）
    writer_threads: int = 4
    reader_threads: int = 3
    phase_seconds: float = 20.0
    scan_loop: bool = True          # 扫描器在阶段内反复全表扫描（构成长扫描流）
    scan_count: int = 2             # scan_loop=False 时的扫描次数
    scan_start_delay_s: float = 1.0
    cold_update_ratio: float = 0.15 # 少量写落在非热点随机主键上
    reader_hold_ms: float = 1.0     # 只读事务借用页后的模拟持有时长
    verify_committed_keys: int = 8  # 恢复核对用的已提交标记键数
    crash_uncommitted_hold_s: float = 0.3

    # ---- 其它 ----
    seed: int = 1448
    sync_commit: bool = True        # 提交时 WAL fsync（前台提交刷日志）
    run_root: str = "/tmp/dbbench_1448"
    result_dir: str = "/workspace/results"

    def validate(self) -> None:
        assert self.page_size >= 512 and self.page_size % 512 == 0
        assert self.cache_pages >= 16
        assert self.scan_mode in SCAN_MODES
        assert 1 <= self.scan_residency_limit <= self.cache_pages
        assert self.writer_min_quota >= 1
        assert self.writer_max_quota >= self.writer_min_quota
        assert self.num_rows > self.hot_keys + self.verify_committed_keys + 2
        assert self.phase_seconds >= 1.0

    # 运行期由 benchmark 按模式设置
    scan_mode: str = SCAN_BYPASS

    def child(self, **overrides: Any) -> "Config":
        d = dataclasses.asdict(self)
        d.update(overrides)
        return Config(**d)

    def to_json(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(dataclasses.asdict(self), fh, ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, path: str) -> "Config":
        with open(path, "r", encoding="utf-8") as fh:
            return cls(**json.load(fh))


def quick_config() -> Config:
    """冒烟 / 自测用的小规模配置：约 2 万行、8s 阶段。"""
    return Config(
        num_rows=20_000,
        payload_size=64,
        cache_pages=128,
        scan_residency_limit=16,
        writer_max_quota=48,
        phase_seconds=8.0,
        stall_start_s=2.0,
        stall_duration_s=2.5,
        block_at_s=3.5,
        block_duration_s=0.2,
        run_root="/tmp/dbbench_1448_quick",
    )
