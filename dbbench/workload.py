"""本地负载场景：主键热点写 + 长扫描 + 只读借用旧页 + 短暂写盘阻塞。

run_mode() 在一个独立目录里跑完一种扫描策略的完整生命周期：
  建库/装载 -> 预热 -> 并发负载（多写线程 + 扫描流 + 只读事务 + 后台写盘）
  -> 静止排空 -> 标记提交键 + 一个故意不提交的键 -> 模拟崩溃 -> 重开恢复
  -> 核对提交数据、未提交回退、热点最终值、行数与整表校验和。
"""
from __future__ import annotations

import os
import platform
import random
import threading
import time
from typing import Optional

from .config import Config
from .engine import Database
from .page import make_payload, make_uncommitted_payload, make_update_payload, make_verify_payload
from .config import SCAN_BYPASS


# ---------------------------------------------------------------- 统计工具
def percentile(sorted_values: list[float], p: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    k = (len(sorted_values) - 1) * (p / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = k - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def summarize(values: list[float]) -> dict:
    if not values:
        return {"count": 0}
    s = sorted(values)
    return {
        "count": len(values),
        "mean": round(sum(values) / len(values) * 1000, 4),   # ms
        "p50": round(percentile(s, 50) * 1000, 4),
        "p95": round(percentile(s, 95) * 1000, 4),
        "p99": round(percentile(s, 99) * 1000, 4),
        "max": round(s[-1] * 1000, 4),
        "min": round(s[0] * 1000, 4),
    }


def window_slices(samples: list[tuple], t_idx: int, cfg: Config) -> dict:
    """samples 元素首列为相对阶段起点的秒；按 正常/写延迟窗口/窗口后 切片。"""
    windows = {
        "normal": lambda t: t < cfg.stall_start_s,
        "stall": lambda t: cfg.stall_start_s <= t < cfg.stall_start_s + cfg.stall_duration_s,
        "post": lambda t: t >= cfg.stall_start_s + cfg.stall_duration_s,
    }
    out = {}
    for name, pred in windows.items():
        vals = [row[t_idx] for row in samples if pred(row[0])]
        out[name] = summarize(vals)
    return out


# ---------------------------------------------------------------- 场景
def run_mode(mode: str, cfg: Config, mode_dir: str, run_id: str) -> dict:
    cfg = cfg.child(scan_mode=mode)
    cfg.validate()
    os.makedirs(mode_dir, exist_ok=True)
    psize = cfg.payload_size
    N = cfg.num_rows
    hot_pks = list(range(cfg.hot_keys))
    hot_set = set(hot_pks)
    n_verify = cfg.verify_committed_keys
    vkeys = list(range(N - 1 - n_verify, N - 1))   # 已提交标记键
    ukey = N - 1                                    # 故意不提交的键
    reserved = set(vkeys) | {ukey}
    cold_pks = [pk for pk in range(N) if pk not in hot_set and pk not in reserved]

    db = Database.fresh(mode_dir, cfg)
    db.bulk_load(N, psize)
    hot_pids = db.hot_page_ids(cfg.hot_keys)
    db.pool.watch_pids = set(hot_pids)

    phase_t0_holder: dict = {}
    phase_t0 = time.perf_counter()
    phase_t0_holder["t0"] = phase_t0
    db.faults.arm(phase_t0)

    stop = threading.Event()
    mon_stop = threading.Event()
    last_values: dict[int, bytes] = {}
    commit_sinks: list[list[tuple]] = [[] for _ in range(cfg.writer_threads)]
    put_sinks: list[list[float]] = [[] for _ in range(cfg.writer_threads)]
    txn_sinks: list[list[float]] = [[] for _ in range(cfg.writer_threads)]
    reader_sinks: list[list[float]] = [[] for _ in range(cfg.reader_threads)]
    scan_records: list[dict] = []
    monitor_rows: list[dict] = []
    sinks_lock = threading.Lock()

    def writer_worker(wid: int) -> None:
        rng = random.Random(cfg.seed * 7919 + wid * 131 + 17)
        seq = 0
        sink = commit_sinks[wid]
        psink = put_sinks[wid]
        tsink = txn_sinks[wid]
        while not stop.is_set():
            t_begin = time.perf_counter()
            txn = db.begin()
            if rng.random() < cfg.cold_update_ratio:
                pk = cold_pks[rng.randrange(len(cold_pks))]
            else:
                pk = hot_pks[rng.randrange(len(hot_pks))]
            payload = make_update_payload(wid, seq, pk, psize)
            t_put = time.perf_counter()
            txn.put(pk, payload)
            put_dur = time.perf_counter() - t_put
            commit_dur = txn.commit()
            txn_dur = time.perf_counter() - t_begin
            t_rel = time.perf_counter() - phase_t0
            sink.append((t_rel, commit_dur, txn_dur, put_dur))
            psink.append(put_dur)
            tsink.append(txn_dur)
            last_values[pk] = payload
            seq += 1

    def reader_worker(rid: int) -> None:
        rng = random.Random(cfg.seed * 104729 + rid * 97 + 3)
        sink = reader_sinks[rid]
        while not stop.is_set():
            t0 = time.perf_counter()
            txn = db.begin(read_only=True)
            try:
                hp = hot_pks[rng.randrange(len(hot_pks))]
                lease = txn.borrow(hp)           # 长期借用热点旧页
                lease.read_payload()
                if rng.random() < 0.5:
                    txn.get(cold_pks[rng.randrange(len(cold_pks))])
                if cfg.reader_hold_ms > 0:
                    time.sleep(cfg.reader_hold_ms / 1000.0)
            finally:
                txn.end()
            sink.append(time.perf_counter() - t0)

    def scanner_worker() -> None:
        time.sleep(cfg.scan_start_delay_s)
        idx = 0
        while not stop.is_set():
            intent = db.start_scan(mode)
            db.scan_all(intent, stop)
            scan_records.append({
                "idx": idx,
                "t_rel": round(time.perf_counter() - phase_t0, 4),
                "duration_s": round(intent.elapsed_s, 4),
                "pages": intent.pages,
                "rows": intent.rows,
                "disk_pages": intent.disk_pages,
                "pool_pages": intent.pool_pages,
                "complete": intent.pages >= db.num_pages - 1,
                "checksum": intent.checksum.value(),
            })
            idx += 1
            if not cfg.scan_loop and idx >= cfg.scan_count:
                break

    def monitor() -> None:
        while not mon_stop.is_set():
            monitor_rows.append({
                "t": round(time.perf_counter() - phase_t0, 3),
                "dirty": db.pool.dirty_count(),
                "flushable": db.pool.dirty_flushable_count(),
                "pinned": db.pool.total_pins(),
                "scan_frames": db.pool.scan_tagged_count(),
                "hot_resident": db.pool.resident_count_of(hot_pids),
                "hot_total": len(hot_pids),
            })
            mon_stop.wait(cfg.writer_sample_interval)

    # 写阻塞定时器（短暂闸门）
    block_timer = threading.Timer(cfg.block_at_s, lambda: db.faults.trigger_block())
    block_timer.daemon = True

    db.start_writer(phase_t0_holder)
    monitor_th = threading.Thread(target=monitor, name="monitor", daemon=True)
    monitor_th.start()
    block_timer.start()

    wthreads = [threading.Thread(target=writer_worker, args=(w,), name=f"writer-{w}", daemon=True)
                for w in range(cfg.writer_threads)]
    rthreads = [threading.Thread(target=reader_worker, args=(r,), name=f"reader-{r}", daemon=True)
                for r in range(cfg.reader_threads)]
    scan_th = threading.Thread(target=scanner_worker, name="scanner", daemon=True)
    for t in wthreads + rthreads:
        t.start()
    scan_th.start()

    # 测量阶段
    stop.wait(cfg.phase_seconds)
    stop.set()
    for t in wthreads:
        t.join(timeout=15)
    for t in rthreads:
        t.join(timeout=10)
    scan_th.join(timeout=20)
    mon_stop.set()
    monitor_th.join(timeout=2)
    block_timer.cancel()

    # 静止排空（写盘线程仍在跑；主线程也同步刷一轮确保落盘）
    db.pool.flush_all()
    db.pager.fsync()
    pool_stats_phase = db.pool.snapshot()
    writer_ticks = [t.__dict__ for t in db.writer.ticks]
    faults_stats = db.faults.stats()

    # ---- 恢复核对 1：一组已提交标记键 ----
    verify_commit_lat: list[float] = []
    for i, vk in enumerate(vkeys):
        payload = make_verify_payload(mode, i, run_id, psize)
        txn = db.begin()
        txn.put(vk, payload)
        verify_commit_lat.append(txn.commit())
        last_values[vk] = payload
    db.pool.flush_all()
    db.pager.fsync()

    # ---- 恢复核对 2：一个已改但不提交的键（其脏帧受 active_mods 保护不会落盘）----
    utxn = db.begin()
    utxn.put(ukey, make_uncommitted_payload(mode, psize))
    time.sleep(cfg.crash_uncommitted_hold_s)
    pool_stats_pre_crash = db.pool.snapshot()

    # ---- 模拟崩溃：不刷脏、不 checkpoint，直接丢弃内存态 ----
    db.crash()
    crash_info = {"dir": mode_dir, "ukey": ukey, "vkeys": vkeys}

    # ---- 重开 + WAL 恢复 ----
    t_rec0 = time.perf_counter()
    db2 = Database.reopen(mode_dir, cfg)
    recovery_wall_s = time.perf_counter() - t_rec0
    rec_info = dict(db2.recovery_info)
    rec_info["reopen_wall_s"] = round(recovery_wall_s, 4)

    # ---- 核对实际可见数据 ----
    mismatches: list[dict] = []
    committed_ok = 0
    for i, vk in enumerate(vkeys):
        got = db2.get(vk)
        exp = last_values[vk]
        if got == exp:
            committed_ok += 1
        else:
            mismatches.append({"kind": "committed_verify", "pk": vk,
                               "got": got.hex() if got else None, "expected": exp.hex()})
    uk_got = db2.get(ukey)
    uk_exp = make_payload(ukey, psize)
    uncommitted_reverted = uk_got == uk_exp
    if not uncommitted_reverted:
        mismatches.append({"kind": "uncommitted_key", "pk": ukey,
                            "got": uk_got.hex() if uk_got else None,
                            "expected": uk_exp.hex()})

    hot_ok = 0
    hot_checked = 0
    for pk in hot_pks:
        hot_checked += 1
        got = db2.get(pk)
        exp = last_values.get(pk, make_payload(pk, psize))
        if got == exp:
            hot_ok += 1
        elif len(mismatches) < 20:
            mismatches.append({"kind": "hot_final", "pk": pk,
                               "got": got.hex() if got else None,
                               "expected": exp.hex()})

    cold_checked = 0
    cold_ok = 0
    for pk, exp in last_values.items():
        if pk in hot_set or pk in reserved:
            continue
        cold_checked += 1
        if db2.get(pk) == exp:
            cold_ok += 1
        elif len(mismatches) < 20:
            mismatches.append({"kind": "cold_final", "pk": pk, "got": None, "expected": exp.hex()})

    row_count_ok = len(db2.index) == N
    expected_checksum = db2.full_checksum(last_values)
    verify_scan = db2.start_scan(SCAN_BYPASS)
    db2.scan_all(verify_scan)
    checksum_ok = verify_scan.checksum.value() == expected_checksum and verify_scan.rows == N

    recovery_visible = {
        "committed_verify_ok": committed_ok,
        "committed_verify_total": len(vkeys),
        "uncommitted_reverted": uncommitted_reverted,
        "hot_final_ok": hot_ok,
        "hot_final_total": hot_checked,
        "cold_final_ok": cold_ok,
        "cold_final_total": cold_checked,
        "row_count_ok": row_count_ok,
        "row_count_on_disk_index": len(db2.index),
        "checksum_ok": checksum_ok,
        "scan_rows_after_recovery": verify_scan.rows,
        "expected_checksum": expected_checksum,
        "scan_checksum": verify_scan.checksum.value(),
        "all_visible_correct": (
            committed_ok == len(vkeys) and uncommitted_reverted
            and hot_ok == hot_checked and cold_ok == cold_checked
            and row_count_ok and checksum_ok
            and not rec_info.get("crc_error") and not rec_info.get("bad_tail")
        ),
        "mismatches": mismatches,
    }
    db2.close()

    # ---- 汇总延迟 ----
    commit_samples = [row for sink in commit_sinks for row in sink]
    commit_vals = [r[1] for r in commit_samples]
    txn_vals = [r[2] for r in commit_samples]
    put_vals = [v for sink in put_sinks for v in sink]
    reader_vals = [v for sink in reader_sinks for v in sink]
    commit_windows = window_slices(commit_samples, 1, cfg)
    txn_windows = window_slices(commit_samples, 2, cfg)

    scan_durations = [s["duration_s"] for s in scan_records if s["complete"]]
    total_scan_rows = sum(s["rows"] for s in scan_records)
    total_scan_time = sum(s["duration_s"] for s in scan_records)

    # WAL 提交路径分解：锁等待 vs fsync（样本含 8 个核对提交之前的全部阶段提交）
    wal_timing = list(getattr(db.wal, "commit_timing", []))
    wal_lock_wait_ms = summarize([w[0] for w in wal_timing])
    wal_fsync_ms = summarize([w[1] for w in wal_timing if w[1] > 0])

    # 写盘额度时间序列摘要
    quotas = [t["quota"] for t in writer_ticks]
    backlogs = [t["backlog"] for t in writer_ticks]
    tick_block = [t for t in writer_ticks if cfg.block_at_s - 0.1 <= t["t_rel"] <= cfg.block_at_s + cfg.block_duration_s + 0.6]

    result = {
        "mode": mode,
        "run_id": run_id,
        "config": dataclasses_asdict(cfg),
        "environment": environment_info(mode_dir),
        "timing": {
            "phase_seconds": cfg.phase_seconds,
            "commit_count": len(commit_vals),
            "commit_throughput_per_s": round(len(commit_vals) / cfg.phase_seconds, 2),
            "commit_log_flush_ms": summarize(commit_vals),
            "txn_end_to_commit_ms": summarize(txn_vals),
            "page_update_fix_ms": summarize(put_vals),
            "reader_txn_ms": summarize(reader_vals),
            "commit_by_window_ms": commit_windows,
            "txn_by_window_ms": txn_windows,
            "verify_commit_ms": summarize(verify_commit_lat),
            "wal_lock_wait_ms": wal_lock_wait_ms,
            "wal_fsync_ms": wal_fsync_ms,
            "wal_timing_samples": len(wal_timing),
        },
        "scan": {
            "scans_started": len(scan_records),
            "scans_completed": len(scan_durations),
            "durations_s": scan_durations,
            "duration_ms": summarize(scan_durations),
            "total_rows_scanned": total_scan_rows,
            "rows_per_s": round(total_scan_rows / total_scan_time, 1) if total_scan_time else 0,
            "records": scan_records,
        },
        "cache": {
            "pool_stats_phase_end": pool_stats_phase,
            "pool_stats_pre_crash": pool_stats_pre_crash,
            "hot_pids": hot_pids,
            "monitor": monitor_rows,
        },
        "writer": {
            "ticks": writer_ticks,
            "quota_min": min(quotas) if quotas else 0,
            "quota_median": round(percentile(sorted(quotas), 50), 2) if quotas else 0,
            "quota_max": max(quotas) if quotas else 0,
            "backlog_max": max(backlogs) if backlogs else 0,
            "ticks_around_block": tick_block,
            "total_flushed": db.writer.total_flushed if db.writer else 0,
        },
        "faults": faults_stats,
        "recovery_wal": rec_info,
        "recovery_visible": recovery_visible,
        "crash": crash_info,
    }
    return result


def dataclasses_asdict(cfg: Config) -> dict:
    import dataclasses
    return dataclasses.asdict(cfg)


def environment_info(mode_dir: str) -> dict:
    import sys
    fs_type = "unknown"
    try:
        st = os.statvfs(mode_dir)
        fs_type = f"bsize={st.f_bsize}"
    except OSError:
        pass
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "mode_dir": mode_dir,
        "fs": fs_type,
    }
