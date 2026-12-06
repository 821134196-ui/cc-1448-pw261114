"""无第三方依赖的自测：python -m dbbench selftest [--only name] [--keep]

覆盖：
  1. 页/记录编解码与槽位装载上限；
  2. WAL 提交/崩溃/重开恢复（含未提交键回退、rollback）；
  3. 缓冲池 pin 保护、扫描驻留硬上限、active_mods 写盘闸门；
  4. 多线程并发负载后的崩溃恢复与全量校验和；
  5. 子进程 SIGKILL -9 端到端恢复（已提交流 + 未提交事务两种）；
  6. run_mode 三策略小规模冒烟（含报告数据结构与恢复核对）。
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback

from .config import Config
from .engine import Database
from .page import (
    encode_record, get_record, init_page, insert_record, nslots_of,
    decode_record, make_payload, make_uncommitted_payload, make_update_payload,
    page_id_of,
)
from .pager import FaultInjector, Pager
from .buffer import BufferPool
from .workload import run_mode


def _tmpdir(prefix: str, keep: bool) -> str:
    d = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    return d


def test_page_codec(keep: bool) -> None:
    ps = 4096
    page = bytearray(ps)
    init_page(page, 7)
    assert page_id_of(page) == 7
    inserted = []
    try:
        for pk in range(1000):
            rec = encode_record(pk, bytes([pk & 255]) * 64)
            slot = insert_record(page, rec)
            inserted.append((slot, pk))
    except IndexError:
        pass
    assert nslots_of(page) == 52, nslots_of(page)  # 64B 载荷时每页恰好 52 行
    for slot, pk in inserted:
        rec = get_record(page, slot)
        pk2, pay = decode_record(rec)
        assert pk2 == pk and len(pay) == 64 and pay[0] == (pk & 255)
    # 定长覆写
    rec = encode_record(0, b"Z" * 64)
    from .page import set_record
    set_record(page, inserted[0][0], rec)
    _, pay = decode_record(get_record(page, inserted[0][0]))
    assert pay == b"Z" * 64


def test_wal_crash_recovery(keep: bool) -> None:
    root = _tmpdir("dbbench_test_wal_", keep)
    cfg = Config(num_rows=2000, payload_size=64, cache_pages=32,
                 inject_faults=False, run_root=root)
    db = Database.fresh(root, cfg)
    db.bulk_load(2000, 64)
    db.start_writer()
    vA = make_update_payload(1, 1, 0, 64)
    vB = make_update_payload(2, 2, 5, 64)
    tx = db.begin(); tx.put(0, vA); assert abs(tx.commit()) >= 0
    tx = db.begin(); tx.put(5, vB); tx.commit()
    utx = db.begin()
    utx.put(100, make_uncommitted_payload("test", 64))
    time.sleep(0.25)  # 让后台写盘有机会尝试（应被 active_mods 挡住）
    db.crash()

    db2 = Database.reopen(root, cfg)
    assert db2.get(0) == vA, "committed pk0 lost"
    assert db2.get(5) == vB, "committed pk5 lost"
    assert db2.get(100) == make_payload(100, 64), "uncommitted change survived crash"
    assert db2.num_rows == 2000
    assert not db2.recovery_info.get("crc_error")
    # 记录要么被 redo，要么因页 LSN 已更新而幂等跳过——两条提交都必须被覆盖
    assert (db2.recovery_info.get("records_redone", 0)
            + db2.recovery_info.get("records_skipped_lsn", 0)) >= 2
    db2.close()

    # rollback 路径：回滚后值恢复，干净关闭再重开仍为基线
    root2 = _tmpdir("dbbench_test_rb_", keep)
    db3 = Database.fresh(root2, cfg)
    db3.bulk_load(500, 64)
    tx = db3.begin(); tx.put(7, make_update_payload(1, 1, 7, 64)); tx.rollback()
    assert db3.get(7) == make_payload(7, 64)
    vC = make_update_payload(9, 9, 7, 64)
    tx = db3.begin(); tx.put(7, vC); tx.commit()
    db3.close()
    db4 = Database.reopen(root2, cfg)
    assert db4.get(7) == vC
    db4.close()
    if not keep:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(root2, ignore_errors=True)


def test_buffer_policy(keep: bool) -> None:
    root = _tmpdir("dbbench_test_buf_", keep)
    cfg = Config(cache_pages=8, scan_residency_limit=3, scan_mode="residency",
                 inject_faults=False, page_size=4096)
    pager = Pager(os.path.join(root, "pages.dat"), 4096, FaultInjector(cfg), create=True)
    buf = bytearray(4096)
    for pid in range(0, 24):
        init_page(buf, pid)
        pager.write_page(pid, buf)
    pool = BufferPool(cfg, pager)

    # 扫描驻留硬上限：扫 20 页后扫描标记帧 <= 3
    sid = pool.new_scan_id()
    for pid in range(1, 21):
        with pool.access(pid, scan_id=sid):
            pass
    assert pool.scan_tagged_count() <= 3, pool.scan_tagged_count()
    assert pool.stats["scan_cap_forced"] >= 1

    # pin 保护：钉住 pid=5 后强制装载大量其它页，pid5 必须仍在池且帧不变
    f5 = pool.fix(5)
    assert pool.is_resident(5)
    for pid in range(100, 130):
        with pool.access(pid):
            pass
    assert pool.is_resident(5), "pinned page evicted"
    assert pool.index[5] is f5
    pool.unfix(f5)

    # active_mods 闸门：未提交脏帧不可被写盘线程刷回
    f9 = pool.fix(9)
    with f9.latch:
        f9.data[20:24] = b"DIRT"
    pool.mark_dirty(f9, 999)
    pool.unfix(f9)
    assert pool.dirty_count() >= 1
    n = pool.flush_dirty_batch(100)
    assert n == 0, f"active-modified frame flushed: {n}"
    assert f9.dirty is True
    pool.publish_commit(f9, 999)
    n = pool.flush_dirty_batch(100)
    assert n >= 1
    assert f9.dirty is False
    pager.close()
    if not keep:
        shutil.rmtree(root, ignore_errors=True)


def test_concurrent_stress(keep: bool) -> None:
    root = _tmpdir("dbbench_test_conc_", keep)
    cfg = Config(num_rows=8000, payload_size=64, cache_pages=64,
                 scan_residency_limit=12, phase_seconds=1,
                 inject_faults=False, writer_threads=4, reader_threads=2,
                 run_root=root)
    db = Database.fresh(root, cfg)
    db.bulk_load(8000, 64)
    db.start_writer()
    stop = threading.Event()
    last: dict[int, bytes] = {}
    lock = threading.Lock()

    def writer(wid: int, ntx: int) -> None:
        import random
        rng = random.Random(1000 + wid)
        for seq in range(ntx):
            pk = rng.randrange(8000)
            payload = make_update_payload(wid, seq, pk, 64)
            tx = db.begin()
            tx.put(pk, payload)
            tx.commit()
            with lock:
                last[pk] = payload

    def reader(rid: int) -> None:
        import random
        rng = random.Random(2000 + rid)
        while not stop.is_set():
            tx = db.begin(read_only=True)
            try:
                lease = tx.borrow(rng.randrange(64))
                lease.read_payload()
                tx.get(rng.randrange(8000))
            finally:
                tx.end()

    def scanner() -> None:
        sid = db.start_scan("residency")
        while not stop.is_set():
            intent = db.start_scan("residency")
            db.scan_all(intent, stop)

    threads = [threading.Thread(target=writer, args=(w, 250)) for w in range(4)]
    rthreads = [threading.Thread(target=reader, args=(r,)) for r in range(2)]
    sthr = threading.Thread(target=scanner)
    for t in threads + rthreads + [sthr]:
        t.start()
    for t in threads:
        t.join(30)
    stop.set()
    for t in rthreads:
        t.join(10)
    sthr.join(10)
    db.pool.flush_all()
    db.pager.fsync()
    db.crash()

    db2 = Database.reopen(root, cfg)
    bad = 0
    for pk, exp in last.items():
        if db2.get(pk) != exp:
            bad += 1
    assert bad == 0, f"{bad} updated keys mismatch after concurrent crash"
    cs_exp = db2.full_checksum(last)
    intent = db2.start_scan("bypass")
    db2.scan_all(intent)
    assert intent.checksum.value() == cs_exp and intent.rows == 8000
    assert db2.recovery_info.get("crc_error") is False
    db2.close()
    if not keep:
        shutil.rmtree(root, ignore_errors=True)


def _run_sigkill_child(root: str, uncommitted: bool) -> dict:
    variant = "child_uncommitted" if uncommitted else "child_committed"
    child_dir = os.path.join(root, variant)
    os.makedirs(child_dir, exist_ok=True)
    cmd = [sys.executable, "-m", "dbbench.recovery_child", "--dir", child_dir, "--k", "60"]
    if uncommitted:
        cmd.append("--uncommitted")
    proc = subprocess.Popen(cmd, cwd="/workspace", stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    seen_done = False
    seen_uncommitted = False
    deadline = time.time() + 60
    while time.time() < deadline:
        line = proc.stdout.readline()
        if line == "":
            break
        line = line.strip()
        if line == "DONE 60":
            seen_done = True
            if not uncommitted:
                break
        if line == "UNCOMMITTED_OPEN":
            seen_uncommitted = True
            time.sleep(0.4)
            break
    if not seen_done:
        proc.kill()
        err = proc.stderr.read() if proc.stderr else ""
        raise AssertionError(f"child did not reach DONE; stderr={err[-2000:]}")
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=10)
    cfg = Config(num_rows=4000, payload_size=64, cache_pages=64,
                 inject_faults=False, seed=4242)
    db2 = Database.reopen(child_dir, cfg)
    v60 = make_update_payload(0, 60, 0, 64, tag="KILL")
    got0 = db2.get(0)
    uk = 4000 - 1
    got_uk = db2.get(uk)
    info = dict(db2.recovery_info)
    db2.close()
    return {"pk0_ok": got0 == v60, "uk_reverted": got_uk == make_payload(uk, 64),
            "recovery": info, "child_rc": proc.returncode}


def test_subprocess_sigkill(keep: bool) -> None:
    root = _tmpdir("dbbench_test_kill_", keep)
    r1 = _run_sigkill_child(root, uncommitted=False)
    assert r1["pk0_ok"], f"SIGKILL committed stream not recovered: {r1}"
    assert r1["recovery"].get("crc_error") is False
    r2 = _run_sigkill_child(root, uncommitted=True)
    assert r2["pk0_ok"], f"SIGKILL committed stream (uncommitted variant) not recovered: {r2}"
    assert r2["uk_reverted"], f"uncommitted key survived SIGKILL: {r2}"
    if not keep:
        shutil.rmtree(root, ignore_errors=True)


def test_run_mode_smoke(keep: bool) -> None:
    root = _tmpdir("dbbench_test_mode_", keep)
    cfg = Config(num_rows=4000, payload_size=64, cache_pages=64,
                 scan_residency_limit=10, phase_seconds=3.0,
                 stall_start_s=0.8, stall_duration_s=1.2,
                 stall_write_extra_us=300, block_at_s=1.6, block_duration_s=0.15,
                 writer_threads=3, reader_threads=2, scan_loop=True,
                 inject_faults=True, run_root=root)
    for mode in ("bypass", "residency", "lru"):
        mdir = os.path.join(root, mode)
        res = run_mode(mode, cfg, mdir, run_id=f"smoke-{mode}")
        rv = res["recovery_visible"]
        assert rv["all_visible_correct"], f"{mode} recovery mismatch: {rv['mismatches'][:3]}"
        assert res["timing"]["commit_count"] > 50
        assert len(res["writer"]["ticks"]) > 5
    if not keep:
        shutil.rmtree(root, ignore_errors=True)


TESTS = [
    ("page_codec", test_page_codec),
    ("wal_crash_recovery", test_wal_crash_recovery),
    ("buffer_policy", test_buffer_policy),
    ("concurrent_stress", test_concurrent_stress),
    ("subprocess_sigkill", test_subprocess_sigkill),
    ("run_mode_smoke", test_run_mode_smoke),
]


def main(argv: list[str] | None = None) -> int:
    # 注意：不能用 `argv or sys.argv[1:]`——`python -m dbbench selftest` 经
    # __main__ 分发时传入的是空列表（合法的“无过滤参数”），`or` 会错误地
    # 回退到 sys.argv[1:]，把命令名 "selftest" 当成 --only 过滤值，导致
    # 六个测试全部被跳过却打印 all tests passed。
    if argv is None:
        argv = sys.argv[1:]
    only = None
    keep = False
    for a in argv:
        if a == "--keep":
            keep = True
        elif a.startswith("--only="):
            only = a.split("=", 1)[1]
        elif not a.startswith("-"):
            only = a
    print(f"[selftest] cwd={os.getcwd()} python={sys.version.split()[0]}", flush=True)
    failures = 0
    for name, fn in TESTS:
        if only and only != name:
            continue
        t0 = time.perf_counter()
        try:
            fn(keep)
            print(f"  PASS  {name}  ({time.perf_counter()-t0:.1f}s)", flush=True)
        except Exception:
            failures += 1
            print(f"  FAIL  {name}  ({time.perf_counter()-t0:.1f}s)", flush=True)
            traceback.print_exc()
    if failures:
        print(f"[selftest] {failures} test(s) failed", flush=True)
        return 1
    print("[selftest] all tests passed", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
