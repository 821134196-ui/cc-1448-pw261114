"""Write-Ahead Log：提交批追加 + fsync，崩溃后按 LSN 幂等 redo。

每个提交是一帧：
  magic(4)="WAL1" | txn_id(u64) | flags(u8, bit0=COMMIT) | nrec(u16)
  | body_len(u32) | crc32(u32) | body
body 中每条 UPDATE 记录：
  type(u8=1) | pid(u32) | slot(u16) | lsn(u64) | rec_len(u16) | 行记录字节
LSN 在追加临界区内按提交顺序分配，因此 WAL 文件顺序即 LSN 顺序。
"""
from __future__ import annotations

import os
import struct
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import Optional

from .page import lsn_of, set_lsn, set_record

WAL_MAGIC = b"WAL1"
FLAG_COMMIT = 0x01
REC_UPDATE = 1
_FRAME_HDR = struct.Struct(">4sQBHII")  # 4+8+1+2+4+4 = 23 bytes
_REC_HDR = struct.Struct(">B I H Q H")  # 1+4+2+8+2 = 17 bytes
assert _FRAME_HDR.size == 23
assert _REC_HDR.size == 17


@dataclass
class WalRec:
    pid: int
    slot: int
    lsn: int
    record: bytes


@dataclass
class WalBatch:
    txn_id: int
    flags: int
    records: list[WalRec] = field(default_factory=list)


def build_frame(txn_id: int, flags: int, records: list[WalRec]) -> bytes:
    body = bytearray()
    for r in records:
        body += _REC_HDR.pack(REC_UPDATE, r.pid, r.slot, r.lsn, len(r.record))
        body += r.record
    prefix_len = _FRAME_HDR.size - 4  # 不含末尾 crc 字段
    head_prefix = _FRAME_HDR.pack(
        WAL_MAGIC, txn_id, flags, len(records), len(body), 0
    )[:prefix_len]
    crc = zlib.crc32(head_prefix + bytes(body)) & 0xFFFFFFFF
    head = _FRAME_HDR.pack(WAL_MAGIC, txn_id, flags, len(records), len(body), crc)
    return head + bytes(body)


def parse_wal(data: bytes) -> tuple[list[WalBatch], dict]:
    """解析整个 WAL；遇到截断尾或 CRC 错误即停止（崩溃时的合法边界）。"""
    batches: list[WalBatch] = []
    info = {"frames": 0, "bad_tail": False, "crc_error": False, "max_lsn": 0}
    off = 0
    n = len(data)
    while off + _FRAME_HDR.size <= n:
        magic, txn_id, flags, nrec, body_len, crc = _FRAME_HDR.unpack_from(data, off)
        if magic != WAL_MAGIC:
            info["bad_tail"] = True
            break
        frame_end = off + _FRAME_HDR.size + body_len
        if frame_end > n:
            info["bad_tail"] = True
            break
        body = data[off + _FRAME_HDR.size:frame_end]
        expect_crc = zlib.crc32(data[off:off + _FRAME_HDR.size - 4] + body) & 0xFFFFFFFF
        if expect_crc != crc:
            info["crc_error"] = True
            break
        recs: list[WalRec] = []
        p = 0
        ok = True
        for _ in range(nrec):
            if p + _REC_HDR.size > len(body):
                ok = False
                break
            rtype, pid, slot, lsn, rec_len = _REC_HDR.unpack_from(body, p)
            p += _REC_HDR.size
            if rtype != REC_UPDATE or p + rec_len > len(body):
                ok = False
                break
            rec = body[p:p + rec_len]
            p += rec_len
            recs.append(WalRec(pid, slot, lsn, rec))
            info["max_lsn"] = max(info["max_lsn"], lsn)
        if not ok or p != body_len:
            info["bad_tail"] = True
            break
        batches.append(WalBatch(txn_id, flags, recs))
        info["frames"] += 1
        off = frame_end
    if off < n and not info["crc_error"] and not info["bad_tail"]:
        info["bad_tail"] = True
    return batches, info


class Wal:
    def __init__(self, path: str, cfg=None, faults=None):
        self.path = path
        self.cfg = cfg
        self.faults = faults
        self._lock = threading.Lock()
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o644)
        # 延续 LSN 计数，避免重开后 LSN 回退导致 redo 守卫误判
        max_lsn = 0
        try:
            with open(path, "rb") as fh:
                data = fh.read()
            _, info = parse_wal(data)
            max_lsn = info["max_lsn"]
        except FileNotFoundError:
            pass
        self.next_lsn = max_lsn + 1
        self.appended_batches = 0
        self.appended_records = 0
        # 提交路径分解（秒）：等待 WAL 锁的时间 与 持锁期间 fsync 的时间
        self.commit_timing: list[tuple[float, float]] = []

    def append_commit(self, txn_id: int, changes: list[tuple[int, int, bytes]]) -> list[tuple[int, int, int]]:
        """changes: [(pid, slot, after_record), ...]；返回 [(pid, lsn, slot)]。"""
        sync = True if self.cfg is None else self.cfg.sync_commit
        wal_delay = 0.0 if self.cfg is None else self.cfg.wal_write_latency_us / 1e6
        fsync_delay = 0.0 if self.cfg is None else self.cfg.wal_fsync_latency_us / 1e6
        _t0 = time.perf_counter()
        self._lock.acquire()
        lock_wait = time.perf_counter() - _t0
        fsync_s = 0.0
        try:
            recs: list[WalRec] = []
            assigned: list[tuple[int, int, int]] = []
            for pid, slot, record in changes:
                lsn = self.next_lsn
                self.next_lsn += 1
                recs.append(WalRec(pid, slot, lsn, record))
                assigned.append((pid, lsn, slot))
            frame = build_frame(txn_id, FLAG_COMMIT, recs)
            if wal_delay:
                time.sleep(wal_delay)
            view = memoryview(frame)
            while view:
                written = os.write(self.fd, view)
                view = view[written:]
            if sync:
                if fsync_delay:
                    time.sleep(fsync_delay)
                if self.faults is not None:
                    # 写盘阻塞闸门同样作用于日志刷盘，使阻塞窗口内的提交延迟可见
                    self.faults.maybe_delay("wal_fsync")
                _fs0 = time.perf_counter()
                os.fsync(self.fd)  # 前台提交刷日志：提交点的持久化保证
                fsync_s = time.perf_counter() - _fs0
            self.appended_batches += 1
            self.appended_records += len(recs)
            self.commit_timing.append((lock_wait, fsync_s))
            return assigned
        finally:
            self._lock.release()

    def replay(self, pager) -> dict:
        """崩溃恢复：顺序重放已提交批次，按页 LSN 幂等 redo。"""
        with open(self.path, "rb") as fh:
            data = fh.read()
        batches, info = parse_wal(data)
        pages: dict[int, bytearray] = {}
        redone = 0
        skipped = 0
        for batch in batches:
            if not (batch.flags & FLAG_COMMIT):
                continue
            for r in batch.records:
                page = pages.get(r.pid)
                if page is None:
                    page = pager.read_page(r.pid)
                    pages[r.pid] = page
                if lsn_of(page) >= r.lsn:
                    skipped += 1
                    continue
                set_record(page, r.slot, r.record)
                set_lsn(page, r.lsn)
                redone += 1
        for pid, page in pages.items():
            pager.write_page(pid, page)
        if pages:
            pager.fsync()
        return {
            "wal_frames": info["frames"],
            "wal_batches": len(batches),
            "records_redone": redone,
            "records_skipped_lsn": skipped,
            "pages_rewritten": len(pages),
            "bad_tail": info["bad_tail"],
            "crc_error": info["crc_error"],
            "max_lsn": info["max_lsn"],
        }

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass
