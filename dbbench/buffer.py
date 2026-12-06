"""缓冲池：定长帧、钉住计数、Clock 第二机会替换、扫描读意图标记与驻留限额。

回用判定（提交端/淘汰端共用）：
  * pin>0                       —— 只读事务仍借用该页，不可淘汰/复用；
  * active_mods 非空            —— 尚有未提交修改，No-Steal，不能写盘也不能淘汰；
  * dirty 且已提交              —— 可由写盘线程刷回，刷完帧即可复用；
  * clean                       —— 立即可复用。

锁协议：pool.mu 保护元数据；frame.latch 保护页字节。
任何路径都不在持有 pool.mu 时获取 frame.latch；反之（持 frame.latch 取 mu）允许，
因此锁序始终是 frame.latch -> pool.mu，不会死锁。
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Optional

from .config import Config, SCAN_RESIDENCY


class Frame:
    __slots__ = (
        "fid", "pid", "data", "latch", "pin", "refbit", "dirty", "dirty_gen",
        "flushing", "evicting", "in_dirty_q", "scan_id", "scan_seq",
        "active_mods", "last_access",
    )

    def __init__(self, fid: int, page_size: int):
        self.fid = fid
        self.pid = -1
        self.data = bytearray(page_size)
        self.latch = threading.Lock()
        self.pin = 0
        self.refbit = 0
        self.dirty = False
        self.dirty_gen = 0
        self.flushing = False
        self.evicting = False
        self.in_dirty_q = False
        self.scan_id: Optional[int] = None
        self.scan_seq = 0
        self.active_mods: set[int] = set()
        self.last_access = 0.0


class BufferPool:
    def __init__(self, cfg: Config, pager):
        self.cfg = cfg
        self.pager = pager
        self.nframes = cfg.cache_pages
        self.frames = [Frame(i, cfg.page_size) for i in range(self.nframes)]
        self.free: list[int] = list(range(self.nframes))
        self.index: dict[int, Frame] = {}
        self.dirty_order: list[int] = []  # 用 deque 语义：list + 头指针也行，这里直接 deque
        from collections import deque
        self.dirty_order = deque()
        self.mu = threading.RLock()
        self.cond = threading.Condition(self.mu)
        self._load_mu = threading.Lock()  # 串行化未命中装载（IO 路径）
        self.clock = 0
        self._scan_clock = 0
        self._scan_ids = 0
        self.watch_pids: set[int] = set()  # 热点页集合：单独统计命中/未命中
        self.stats = {
            "fix_hits": 0, "fix_misses": 0, "fix_waits_no_victim": 0,
            "point_hits": 0, "point_misses": 0,
            "scan_hits": 0, "scan_misses": 0,
            "watched_hits": 0, "watched_misses": 0,
            "evictions": 0, "clock_second_chance": 0,
            "evict_skip_pinned": 0, "evict_skip_active": 0, "evict_skip_busy": 0,
            "scan_tag_evictions": 0, "scan_cap_forced": 0,
            "inline_dirty_victim": 0,
            "reuse_clean": 0, "reuse_dirty_after_flush": 0,
            "flush_batches": 0, "flush_pages": 0, "flush_requeued": 0,
            "scan_touches": 0,
        }

    def _count_fix_result_locked(self, pid: int, scan_id: Optional[int], hit: bool) -> None:
        if hit:
            self.stats["fix_hits"] += 1
            self.stats["scan_hits" if scan_id is not None else "point_hits"] += 1
            if pid in self.watch_pids:
                self.stats["watched_hits"] += 1
        else:
            self.stats["fix_misses"] += 1
            self.stats["scan_misses" if scan_id is not None else "point_misses"] += 1
            if pid in self.watch_pids:
                self.stats["watched_misses"] += 1

    # ---------------------------------------------------------------- 扫描意图
    def new_scan_id(self) -> int:
        with self.mu:
            self._scan_ids += 1
            return self._scan_ids

    def _tag_scan(self, f: Frame, scan_id: int) -> None:
        f.scan_id = scan_id
        f.scan_seq = self._scan_clock
        self._scan_clock += 1
        self.stats["scan_touches"] += 1

    def scan_tagged_count(self) -> int:
        with self.mu:
            return sum(1 for f in self.frames if f.scan_id is not None)

    # ---------------------------------------------------------------- 钉住/访问
    def fix(self, pid: int, scan_id: Optional[int] = None) -> Frame:
        """钉住页 pid 并返回帧；返回时 pin 已加 1，调用方访问字节前取 f.latch，
        用完必须 unfix。"""
        while True:
            with self.mu:
                f = self.index.get(pid)
                if f is not None and not f.evicting:
                    f.pin += 1
                    f.refbit = 1
                    f.last_access = time.perf_counter()
                    self._count_fix_result_locked(pid, scan_id, hit=True)
                    if scan_id is not None:
                        self._tag_scan(f, scan_id)
                    elif f.scan_id is not None:
                        # 点查/写访问把扫描标记降级为普通帧，保护热点
                        f.scan_id = None
                        f.scan_seq = 0
                    return f
                if f is not None and f.evicting:
                    self.cond.wait(timeout=0.05)
                    continue

            with self._load_mu:
                with self.mu:
                    f = self.index.get(pid)
                    if f is not None and not f.evicting:
                        f.pin += 1
                        f.refbit = 1
                        self._count_fix_result_locked(pid, scan_id, hit=True)
                        if scan_id is not None:
                            self._tag_scan(f, scan_id)
                        return f
                    target, old_pid = self._claim_frame_locked(scan_id)
                    if target is None:
                        self.stats["fix_waits_no_victim"] += 1
                        self.cond.wait(timeout=0.02)
                        continue
                # 锁外做 IO（目标帧已被本线程独占声明）
                self._load_frame(target, pid)
                with self.mu:
                    if old_pid is not None:
                        self.index.pop(old_pid, None)
                    target.pid = pid
                    target.pin = 1
                    target.refbit = 1
                    target.dirty = False
                    target.flushing = False
                    target.evicting = False
                    target.in_dirty_q = False
                    target.active_mods.clear()
                    if scan_id is not None:
                        self._tag_scan(target, scan_id)
                    else:
                        target.scan_id = None
                        target.scan_seq = 0
                    self.index[pid] = target
                    self._count_fix_result_locked(pid, scan_id, hit=False)
                    self.cond.notify_all()
                    return target

    @contextmanager
    def access(self, pid: int, scan_id: Optional[int] = None):
        """with pool.access(pid) as f:  期间持有 f.latch 且帧被钉住。"""
        f = self.fix(pid, scan_id=scan_id)
        try:
            with f.latch:
                yield f
        finally:
            self.unfix(f)

    def unfix(self, f: Frame) -> None:
        with self.mu:
            if f.pin > 0:
                f.pin -= 1
            if f.pin == 0:
                self.cond.notify_all()

    # ---------------------------------------------------------------- 脏页/提交发布
    def mark_dirty(self, f: Frame, txn_id: int) -> None:
        """调用时通常持有 f.latch（修改了页字节）。"""
        with self.mu:
            f.dirty = True
            f.dirty_gen += 1
            f.active_mods.add(txn_id)
            if not f.in_dirty_q:
                f.in_dirty_q = True
                self.dirty_order.append(f.fid)

    def publish_commit(self, f: Frame, txn_id: int) -> None:
        with self.mu:
            f.active_mods.discard(txn_id)
            self.cond.notify_all()

    def publish_rollback(self, f: Frame, txn_id: int) -> None:
        with self.mu:
            f.active_mods.discard(txn_id)
            self.cond.notify_all()

    def stamp_lsn(self, f: Frame, lsn: int) -> None:
        with f.latch:
            from .page import set_lsn
            set_lsn(f.data, lsn)

    # ---------------------------------------------------------------- 淘汰选择
    def _eligible(self, f: Frame) -> bool:
        return (not f.evicting and not f.flushing and f.pin == 0
                and not f.active_mods)

    def _classify_reuse(self, f: Frame) -> None:
        if f.dirty:
            self.stats["reuse_dirty_after_flush"] += 1
        else:
            self.stats["reuse_clean"] += 1

    def _mark_evicting(self, f: Frame) -> None:
        f.evicting = True
        self.stats["evictions"] += 1
        if f.dirty:
            self.stats["inline_dirty_victim"] += 1
        self._classify_reuse(f)

    def _pick_scan_victim_locked(self) -> Optional[Frame]:
        cands = [f for f in self.frames if self._eligible(f) and f.scan_id is not None]
        if not cands:
            return None
        zero = [f for f in cands if not f.refbit]
        pool = zero if zero else cands
        v = min(pool, key=lambda f: (f.refbit, f.scan_seq))
        self.stats["scan_tag_evictions"] += 1
        return v

    def _pick_clock_victim_locked(self, prefer_scan: bool) -> Optional[Frame]:
        if prefer_scan:
            v = self._pick_scan_victim_locked()
            if v is not None:
                return v
        n = self.nframes
        for _ in range(2 * n):
            f = self.frames[self.clock]
            self.clock = (self.clock + 1) % n
            if f.evicting or f.flushing:
                self.stats["evict_skip_busy"] += 1
                continue
            if f.pin > 0:
                self.stats["evict_skip_pinned"] += 1
                continue
            if f.active_mods:
                self.stats["evict_skip_active"] += 1
                continue
            if f.refbit:
                f.refbit = 0
                self.stats["clock_second_chance"] += 1
                continue
            return f
        return None

    def _reset_free_frame(self, f: Frame) -> None:
        f.pid = -1
        f.pin = 0
        f.refbit = 0
        f.dirty = False
        f.dirty_gen = 0
        f.flushing = False
        f.evicting = False
        f.in_dirty_q = False
        f.scan_id = None
        f.scan_seq = 0
        f.active_mods.clear()

    def _pick_normal_victim_locked(self) -> Optional[Frame]:
        """限额未满时为扫描装载选受害者：优先非扫描标记帧（保护扫描环不被搅动）。"""
        n = self.nframes
        for _ in range(2 * n):
            f = self.frames[self.clock]
            self.clock = (self.clock + 1) % n
            if not self._eligible(f):
                if f.pin > 0:
                    self.stats["evict_skip_pinned"] += 1
                elif f.active_mods:
                    self.stats["evict_skip_active"] += 1
                else:
                    self.stats["evict_skip_busy"] += 1
                continue
            if f.scan_id is not None:
                continue  # 扫描帧留给限额回收路径
            if f.refbit:
                f.refbit = 0
                self.stats["clock_second_chance"] += 1
                continue
            return f
        return None

    def _claim_frame_locked(self, scan_id: Optional[int]):
        """返回 (frame, old_pid)；frame 已声明为 evicting（或来自空闲栈）。
        锁 pool.mu 由调用方持有。"""
        mode = self.cfg.scan_mode
        is_scan = scan_id is not None

        # residency 模式：扫描驻留帧数量是硬上限，扫描流在一个有界环里轮转
        if is_scan and mode == SCAN_RESIDENCY:
            tagged = sum(1 for f in self.frames if f.scan_id is not None)
            if tagged >= self.cfg.scan_residency_limit:
                v = self._pick_scan_victim_locked()
                if v is not None:
                    self.stats["scan_cap_forced"] += 1
                    self._mark_evicting(v)
                    return v, v.pid
                # 扫描帧恰好都忙（被钉住等）：落到通用 Clock（优先扫描帧）
                v = self._pick_clock_victim_locked(prefer_scan=True)
                if v is not None:
                    self._mark_evicting(v)
                    return v, v.pid
                return None, None
            # 限额内：优先消费空闲帧；池满则淘汰普通帧
            if self.free:
                fid = self.free.pop()
                f = self.frames[fid]
                self._reset_free_frame(f)
                return f, None
            v = self._pick_normal_victim_locked()
            if v is not None:
                self._mark_evicting(v)
                return v, v.pid
            return None, None

        # 非扫描装载（点查/写，或 lru 基线的扫描）
        if self.free:
            fid = self.free.pop()
            f = self.frames[fid]
            self._reset_free_frame(f)
            return f, None

        prefer_scan = (mode == SCAN_RESIDENCY)  # 点访问优先牺牲扫描帧，保护热点
        v = self._pick_clock_victim_locked(prefer_scan=prefer_scan)
        if v is None:
            return None, None
        self._mark_evicting(v)
        return v, v.pid

    def _load_frame(self, f: Frame, pid: int) -> None:
        """把声明的帧刷掉旧脏页（若有）并读入新页。仅本线程访问该帧。"""
        with f.latch:
            if f.dirty and f.pid >= 0:
                self.pager.write_page(f.pid, bytes(f.data))
            self.pager.read_page(pid, f.data)

    # ---------------------------------------------------------------- 写盘线程接口
    def dirty_count(self) -> int:
        with self.mu:
            return sum(1 for f in self.frames if f.dirty)

    def dirty_flushable_count(self) -> int:
        with self.mu:
            return sum(
                1 for f in self.frames
                if f.dirty and not f.active_mods and not f.flushing
            )

    def flush_dirty_batch(self, quota: int) -> int:
        """最多刷 quota 个可写脏帧；返回实际刷写页数。

        每轮只扫描当前队列的一遍（qlen 个条目）：暂不可刷的帧旋转到队尾，
        但不会在本轮被重复检查，避免“队列里全是被钉住/未提交帧”时死循环。
        """
        claimed: list[tuple[Frame, int]] = []
        with self.mu:
            qlen = len(self.dirty_order)
            examined = 0
            while len(claimed) < quota and examined < qlen and self.dirty_order:
                examined += 1
                fid = self.dirty_order[0]
                f = self.frames[fid]
                if not f.dirty or f.flushing or f.evicting:
                    self.dirty_order.popleft()
                    f.in_dirty_q = False
                    continue
                if f.pin > 0 or f.active_mods:
                    # 暂不可刷（只读借用 / 未提交修改）：挪到队尾，不阻塞其它页
                    self.dirty_order.popleft()
                    self.dirty_order.append(fid)
                    continue
                self.dirty_order.popleft()
                f.in_dirty_q = False
                f.flushing = True
                claimed.append((f, f.dirty_gen))

        for f, gen in claimed:
            with f.latch:
                self.pager.write_page(f.pid, bytes(f.data))
            with self.mu:
                f.flushing = False
                if f.dirty_gen == gen:
                    f.dirty = False
                else:
                    # 刷写期间又被修改：保持脏并重新入队
                    f.in_dirty_q = True
                    self.dirty_order.append(f.fid)
                    self.stats["flush_requeued"] += 1
                self.cond.notify_all()

        if claimed:
            with self.mu:
                self.stats["flush_batches"] += 1
                self.stats["flush_pages"] += len(claimed)
        return len(claimed)

    def flush_all(self, max_rounds: int = 100000) -> int:
        """同步刷完所有当前可写脏页（静止点 / 关闭前调用）。"""
        total = 0
        for _ in range(max_rounds):
            n = self.flush_dirty_batch(self.nframes)
            total += n
            if n == 0:
                break
        return total

    # ---------------------------------------------------------------- 观测
    def is_resident(self, pid: int) -> bool:
        with self.mu:
            f = self.index.get(pid)
            return f is not None and not f.evicting

    def resident_count_of(self, pids) -> int:
        with self.mu:
            return sum(1 for p in pids if (f := self.index.get(p)) is not None and not f.evicting)

    def total_pins(self) -> int:
        with self.mu:
            return sum(f.pin for f in self.frames)

    def snapshot(self) -> dict:
        with self.mu:
            s = dict(self.stats)
            s["frames_total"] = self.nframes
            s["frames_used"] = len(self.index)
            s["dirty"] = sum(1 for f in self.frames if f.dirty)
            s["dirty_flushable"] = sum(
                1 for f in self.frames if f.dirty and not f.active_mods
            )
            s["pinned"] = sum(f.pin for f in self.frames)
            s["scan_frames"] = sum(1 for f in self.frames if f.scan_id is not None)
            return s
