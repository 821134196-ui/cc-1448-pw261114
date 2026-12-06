"""定长页 + 槽位目录 + 行记录编码。

页布局（page_size 可配，默认 4096）：
  [0:4]   magic = b"PGDB"
  [4:8]   page_id u32 BE
  [8:16]  lsn    u64 BE   （最近一次写入该页的 WAL LSN，恢复时做幂等 redo 判定）
  [16:18] nslots u16 BE
  [18:20] reserved u16
  [20 ..] 槽位目录：每项 u32 BE，值为记录在页内的起始偏移
  页尾向低地址增长：行记录 = pk(u64) + payload_len(u16) + payload
"""
from __future__ import annotations

import struct

MAGIC = b"PGDB"
META_PID = 0
HEADER_SIZE = 20
SLOT_ENTRY = 4
REC_FIXED = 10  # pk(8) + len(2)

_HDR = struct.Struct(">4sIQHH")  # magic, page_id, lsn(u64 用 Q), nslots, reserved
assert _HDR.size == 20


def make_payload(pk: int, size: int) -> bytes:
    """装载时的确定性基线载荷（含 pk，便于扫描校验）。"""
    head = f"base:{pk}:".encode("ascii")
    if size <= len(head):
        return head[:size].ljust(size, b"#")
    return head + bytes((pk * 31 + i) & 0xFF for i in range(size - len(head)))


def make_update_payload(wid: int, seq: int, pk: int, size: int, tag: str = "U") -> bytes:
    """热点更新载荷：定长、可区分来源与序号。"""
    body = f"{tag}:w{wid}:s{seq}:k{pk}".encode("ascii")
    if len(body) >= size:
        return body[:size].ljust(size, b"!")
    return body + b"." * (size - len(body))


def make_verify_payload(mode: str, i: int, nonce: str, size: int) -> bytes:
    body = f"COMMIT:{mode}:{i}:{nonce}".encode("ascii")
    if len(body) >= size:
        return body[:size].ljust(size, b"V")
    return body + b"V" * (size - len(body))


def make_uncommitted_payload(mode: str, size: int) -> bytes:
    body = f"UNCOMMITTED:{mode}:{1448}".encode("ascii")
    if len(body) >= size:
        return body[:size].ljust(size, b"X")
    return body + b"X" * (size - len(body))


def encode_record(pk: int, payload: bytes) -> bytes:
    return struct.pack(">QH", pk, len(payload)) + payload


def decode_record(rec: bytes) -> tuple[int, bytes]:
    pk, vlen = struct.unpack_from(">QH", rec, 0)
    return pk, rec[REC_FIXED:REC_FIXED + vlen]


def page_id_of(page: bytearray | bytes) -> int:
    return struct.unpack_from(">I", page, 4)[0]


def lsn_of(page: bytearray | bytes) -> int:
    return struct.unpack_from(">Q", page, 8)[0]


def set_lsn(page: bytearray, lsn: int) -> None:
    struct.pack_into(">Q", page, 8, lsn)


def nslots_of(page: bytearray | bytes) -> int:
    return struct.unpack_from(">H", page, 16)[0]


def set_nslots(page: bytearray, n: int) -> None:
    struct.pack_into(">H", page, 16, n)


def init_page(page: bytearray, pid: int) -> None:
    page[:] = b"\x00" * len(page)
    _HDR.pack_into(page, 0, MAGIC, pid, 0, 0, 0)


def slot_offset(page: bytearray | bytes, slot: int) -> int:
    return struct.unpack_from(">I", page, HEADER_SIZE + SLOT_ENTRY * slot)[0]


def get_record(page: bytearray | bytes, slot: int) -> bytes:
    off = slot_offset(page, slot)
    vlen = struct.unpack_from(">H", page, off + 8)[0]
    return bytes(page[off:off + REC_FIXED + vlen])


def set_record(page: bytearray, slot: int, rec: bytes) -> None:
    off = slot_offset(page, slot)
    vlen = struct.unpack_from(">H", rec, 8)[0]
    end = off + REC_FIXED + vlen
    page[off:end] = rec  # 定长负载下长度恒定；切片赋值长度一致


def insert_record(page: bytearray, rec: bytes) -> int:
    """把记录追加到页尾空闲区，返回新槽号；空间不足抛 IndexError。"""
    ps = len(page)
    n = nslots_of(page)
    rec_len = len(rec)
    dir_end = HEADER_SIZE + SLOT_ENTRY * (n + 1)
    used_end = _record_area_end(page, n)
    new_start = used_end - rec_len
    if new_start < dir_end:
        raise IndexError(f"page {page_id_of(page)} full: need {rec_len}, free {new_start - dir_end}")
    struct.pack_into(">I", page, HEADER_SIZE + SLOT_ENTRY * n, new_start)
    page[new_start:new_start + rec_len] = rec
    set_nslots(page, n + 1)
    return n


def _record_area_end(page: bytearray | bytes, n: int) -> int:
    """当前记录区的最低地址（最后一条记录的起始）；无记录时为页尾。"""
    if n == 0:
        return len(page)
    lowest = len(page)
    for i in range(n):
        off = slot_offset(page, i)
        if off < lowest:
            lowest = off
    return lowest


def page_rows(page: bytearray | bytes):
    """生成 (slot, pk, payload)。"""
    n = nslots_of(page)
    for slot in range(n):
        rec = get_record(page, slot)
        pk, payload = decode_record(rec)
        yield slot, pk, payload


# ---- 元数据页（pid=0）----
# body 从 HEADER_SIZE 开始：page_size u32, num_pages u32, num_rows u64
_META = struct.Struct(">IIQ")


def write_meta(page: bytearray, page_size: int, num_pages: int, num_rows: int) -> None:
    init_page(page, META_PID)
    _META.pack_into(page, HEADER_SIZE, page_size, num_pages, num_rows)


def read_meta(page: bytearray | bytes) -> tuple[int, int, int]:
    if page[0:4] != MAGIC:
        raise ValueError("bad meta page magic")
    return _META.unpack_from(page, HEADER_SIZE)


class RowChecksum:
    """与 checksum_rows 完全一致的增量 64 位混合校验和。"""

    __slots__ = ("h", "rows")

    def __init__(self) -> None:
        self.h = 0x9E3779B97F4A7C15
        self.rows = 0

    def add(self, pk: int, payload: bytes) -> None:
        h = self.h
        h ^= (pk * 0x9E3779B1 + 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
        h = ((h << 25) | (h >> 39)) & 0xFFFFFFFFFFFFFFFF
        h ^= sum(payload) & 0xFFFFFFFFFFFFFFFF
        h = (h * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
        self.h = h
        self.rows += 1

    def value(self) -> int:
        return self.h


def checksum_rows(rows) -> int:
    """对 (pk, payload) 序列做确定性 64 位混合校验和。"""
    acc = RowChecksum()
    for pk, payload in rows:
        acc.add(pk, payload)
    return acc.value()
