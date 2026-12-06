"""Database / Txn：页式存储引擎门面。

事务模型（No-Steal + WAL redo）：
  * 改页直接落在缓冲帧里，并把事务 id 记入帧 active_mods —— 未提交页不会被
    后台写盘线程或淘汰路径写回（提交端据此辨别帧何时可回用）；
  * 提交时把本事务全部行变更组成一个 WAL 批，追加并 fsync（前台刷日志），
    然后给帧盖 LSN、从 active_mods 移除；此后帧才进入可写回/可复用状态；
  * 崩溃后重开：重放 WAL 已提交批，按页 LSN 幂等 redo；未提交变更从未落盘。
只读事务通过 borrow() 长期钉住某些页（“仍在借用旧页”），淘汰与写盘都会跳过。
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from .buffer import BufferPool, Frame
from .config import Config, SCAN_BYPASS
from .page import (
    HEADER_SIZE, MAGIC, META_PID, RowChecksum, decode_record, encode_record,
    get_record, init_page, nslots_of, page_rows, read_meta, set_record,
    write_meta,
)
from .pager import FaultInjector, Pager
from .wal import Wal
from .writer import BackgroundWriter


@dataclass
class Change:
    pid: int
    slot: int
    after: bytes
    before: bytes
    frame: Frame


class PageLease:
    """只读事务对某一页某槽的长期借用（持有一个钉住计数）。"""

    def __init__(self, frame: Frame, pid: int, slot: int):
        self.frame = frame
        self.pid = pid
        self.slot = slot

    def read_payload(self) -> bytes:
        with self.frame.latch:
            rec = get_record(self.frame.data, self.slot)
        _, payload = decode_record(rec)
        return payload


class Txn:
    def __init__(self, db: "Database", tid: int, read_only: bool):
        self.db = db
        self.tid = tid
        self.read_only = read_only
        self.changes: list[Change] = []
        self.leases: list[PageLease] = []
        self.committed = False
        self.rolled_back = False
        self.commit_seconds: Optional[float] = None

    # ---------------------------------------------------------------- 读
    def get(self, pk: int) -> Optional[bytes]:
        loc = self.db.locate(pk)
        if loc is None:
            return None
        pid, slot = loc
        with self.db.pool.access(pid) as f:
            rec = get_record(f.data, slot)
        _, payload = decode_record(rec)
        return payload

    def borrow(self, pk: int) -> PageLease:
        """借用主键所在页并保持钉住，直到事务 end()。"""
        loc = self.db.locate(pk)
        if loc is None:
            raise KeyError(pk)
        pid, slot = loc
        f = self.db.pool.fix(pid)
        lease = PageLease(f, pid, slot)
        self.leases.append(lease)
        return lease

    # ---------------------------------------------------------------- 写
    def put(self, pk: int, payload: bytes) -> None:
        if self.read_only:
            raise RuntimeError("read-only transaction cannot put")
        loc = self.db.locate(pk)
        if loc is None:
            raise KeyError(f"runtime workload only updates existing keys: {pk}")
        pid, slot = loc
        rec = encode_record(pk, payload)
        with self.db.pool.access(pid) as f:
            before = get_record(f.data, slot)
            set_record(f.data, slot, rec)
            self.changes.append(Change(pid, slot, rec, before, f))
            self.db.pool.mark_dirty(f, self.tid)

    def commit(self) -> float:
        if self.read_only:
            self.committed = True
            return 0.0
        if self.committed or self.rolled_back:
            raise RuntimeError("txn already finished")
        t0 = time.perf_counter()
        wal_changes = [(c.pid, c.slot, c.after) for c in self.changes]
        assigned = self.db.wal.append_commit(self.tid, wal_changes)
        for ch, (pid, lsn, slot) in zip(self.changes, assigned):
            self.db.pool.stamp_lsn(ch.frame, lsn)
        for ch in self.changes:
            self.db.pool.publish_commit(ch.frame, self.tid)
        self.commit_seconds = time.perf_counter() - t0
        self.committed = True
        with self.db.stats_lock:
            self.db.counters["commits"] += 1
            self.db.counters["commit_records"] += len(self.changes)
        return self.commit_seconds

    def rollback(self) -> None:
        if self.committed:
            raise RuntimeError("cannot rollback committed txn")
        for ch in reversed(self.changes):
            with ch.frame.latch:
                set_record(ch.frame.data, ch.slot, ch.before)
            self.db.pool.publish_rollback(ch.frame, self.tid)
        self.changes.clear()
        self.rolled_back = True

    def end(self) -> None:
        """释放只读借用的页钉。"""
        for lease in self.leases:
            self.db.pool.unfix(lease.frame)
        self.leases.clear()


@dataclass
class ScanIntent:
    scan_id: int
    mode: str
    pages: int = 0
    rows: int = 0
    bytes_read: int = 0
    pool_pages: int = 0
    disk_pages: int = 0
    checksum: RowChecksum = field(default_factory=RowChecksum)
    elapsed_s: float = 0.0

    def consume_page(self, page) -> None:
        for _slot, pk, payload in page_rows(page):
            self.rows += 1
            self.bytes_read += len(payload)
            self.checksum.add(pk, payload)


class Database:
    def __init__(self, root: str, cfg: Config):
        self.root = root
        self.cfg = cfg
        os.makedirs(root, exist_ok=True)
        self.faults = FaultInjector(cfg, seed=cfg.seed + (hash(root) & 0xFFFF))
        self.pager = Pager(os.path.join(root, "pages.dat"), cfg.page_size, self.faults, create=False)
        self.wal = Wal(os.path.join(root, "wal.log"), cfg, self.faults)
        self.pool = BufferPool(cfg, self.pager)
        self.index: dict[int, tuple[int, int]] = {}
        self.index_lock = threading.RLock()
        self.stats_lock = threading.Lock()
        self.counters = {"commits": 0, "commit_records": 0}
        self._txn_seq = 0
        self._txn_lock = threading.Lock()
        self.writer: Optional[BackgroundWriter] = None
        self.num_pages = 1
        self.num_rows = 0
        self.recovery_info: dict = {}
        self.closed = False

    # ---------------------------------------------------------------- 生命周期
    @classmethod
    def fresh(cls, root: str, cfg: Config) -> "Database":
        os.makedirs(root, exist_ok=True)
        db = cls(root, cfg)
        if os.path.exists(os.path.join(root, "pages.dat")) and db.pager.file_pages() > 1:
            raise FileExistsError(f"fresh db dir not empty: {root}")
        # 占位元数据页
        meta = bytearray(cfg.page_size)
        write_meta(meta, cfg.page_size, 1, 0)
        db.pager.write_page(META_PID, meta)
        db.pager.fsync()
        return db

    @classmethod
    def reopen(cls, root: str, cfg: Config) -> "Database":
        """崩溃后重开：先 WAL redo，再扫描页建立主键索引。"""
        db = cls(root, cfg)
        db.recovery_info = db.wal.replay(db.pager)
        db._load_meta_and_index()
        return db

    def _load_meta_and_index(self) -> None:
        meta = self.pager.read_page(META_PID)
        ps, num_pages, num_rows = read_meta(meta)
        if ps != self.cfg.page_size:
            raise ValueError(f"page_size mismatch: file={ps} cfg={self.cfg.page_size}")
        self.num_pages = num_pages
        self.num_rows = num_rows
        with self.index_lock:
            self.index.clear()
            for pid in range(1, num_pages):
                page = self.pager.read_page(pid)
                if page[0:4] != MAGIC:
                    continue
                for slot, pk, _payload in page_rows(page):
                    self.index[pk] = (pid, slot)
        if len(self.index) != num_rows:
            # 恢复后行数仍应等于装载行数（更新不改行数）
            self.recovery_info["index_rows"] = len(self.index)
            self.recovery_info["meta_rows"] = num_rows

    def bulk_load(self, num_rows: int, payload_size: int) -> None:
        """单线程批量装载：顺序打包槽位页并直接落盘 + fsync，建立主键索引。"""
        from .page import insert_record, make_payload
        ps = self.cfg.page_size
        page = bytearray(ps)
        init_page(page, 1)
        pid = 1
        with self.index_lock:
            for pk in range(num_rows):
                rec = encode_record(pk, make_payload(pk, payload_size))
                try:
                    slot = insert_record(page, rec)
                except IndexError:
                    self.pager.write_page(pid, page)
                    pid += 1
                    page = bytearray(ps)
                    init_page(page, pid)
                    slot = insert_record(page, rec)
                self.index[pk] = (pid, slot)
            self.pager.write_page(pid, page)
            num_pages = pid + 1  # 含 pid=0 元数据页
            meta = bytearray(ps)
            write_meta(meta, ps, num_pages, num_rows)
            self.pager.write_page(META_PID, meta)
        self.pager.fsync()
        self.num_pages = num_pages
        self.num_rows = num_rows

    def start_writer(self, phase_t0_holder: Optional[dict] = None) -> BackgroundWriter:
        self.writer = BackgroundWriter(self.pool, self.cfg, phase_t0_holder)
        self.writer.start()
        return self.writer

    def crash(self) -> None:
        """模拟进程崩溃：停写盘线程（不刷脏），直接关闭文件句柄，丢弃全部内存状态。"""
        if self.writer is not None:
            self.writer.request_stop(timeout=2.0)
        self.pager.close()
        self.wal.close()
        self.closed = True

    def close(self) -> None:
        if self.closed:
            return
        if self.writer is not None:
            self.writer.request_stop(timeout=5.0)
        self.pool.flush_all()
        self.pager.fsync()
        self.wal.close()
        self.pager.close()
        self.closed = True

    # ---------------------------------------------------------------- 事务
    def begin(self, read_only: bool = False) -> Txn:
        with self._txn_lock:
            self._txn_seq += 1
            tid = self._txn_seq
        return Txn(self, tid, read_only)

    def locate(self, pk: int) -> Optional[tuple[int, int]]:
        with self.index_lock:
            return self.index.get(pk)

    def get(self, pk: int) -> Optional[bytes]:
        """无事务的只读点查（内部走缓冲池钉住/释放）。"""
        loc = self.locate(pk)
        if loc is None:
            return None
        pid, slot = loc
        with self.pool.access(pid) as f:
            rec = get_record(f.data, slot)
        _pk, payload = decode_record(rec)
        return payload

    def hot_page_ids(self, hot_keys: int) -> list[int]:
        with self.index_lock:
            pids = {self.index[pk][0] for pk in range(hot_keys) if pk in self.index}
        return sorted(pids)

    # ---------------------------------------------------------------- 扫描
    def start_scan(self, mode: Optional[str] = None) -> ScanIntent:
        mode = mode or self.cfg.scan_mode
        return ScanIntent(scan_id=self.pool.new_scan_id(), mode=mode)

    def scan_all(self, intent: ScanIntent, stop_event: Optional[threading.Event] = None) -> ScanIntent:
        """全表扫描。bypass 直接读页文件；其余策略经缓冲池并反馈扫描意图。"""
        t0 = time.perf_counter()
        mode = intent.mode
        for pid in range(1, self.num_pages):
            if stop_event is not None and stop_event.is_set():
                break
            if mode == SCAN_BYPASS:
                page = self.pager.read_page(pid)
                intent.disk_pages += 1
                intent.consume_page(page)
            else:
                with self.pool.access(pid, scan_id=intent.scan_id) as f:
                    intent.pool_pages += 1
                    intent.consume_page(f.data)
            intent.pages += 1
        intent.elapsed_s = time.perf_counter() - t0
        return intent

    def full_checksum(self, values: dict[int, bytes]) -> int:
        """按给定“最新已提交值”映射计算整表校验和；缺失键用基线载荷。"""
        from .page import make_payload
        acc = RowChecksum()
        with self.index_lock:
            pks = sorted(self.index.keys())
        for pk in pks:
            payload = values.get(pk)
            if payload is None:
                payload = make_payload(pk, self.cfg.payload_size)
            acc.add(pk, payload)
        return acc.value()
