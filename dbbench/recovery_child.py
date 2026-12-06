"""SIGKILL 恢复测试的子进程：构造提交流（+可选未提交修改）后被父进程 kill -9。

协议（stdout 行，均 flush）：
  READY
  COMMITTED <seq>        每完成一个 fsync 提交打印一次
  DONE <k>               k 个提交全部完成
  UNCOMMITTED_OPEN       已打开一个不提交的事务（随后常驻等待被杀死）
"""
from __future__ import annotations

import argparse
import threading
import time

from .config import Config
from .engine import Database
from .page import make_uncommitted_payload, make_update_payload


def child_config() -> Config:
    return Config(
        page_size=4096,
        cache_pages=64,
        scan_residency_limit=8,
        num_rows=4000,
        payload_size=64,
        hot_keys=16,
        writer_threads=1,
        reader_threads=0,
        inject_faults=False,
        sync_commit=True,
        writer_min_quota=4,
        writer_max_quota=32,
        seed=4242,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--k", type=int, default=60)
    ap.add_argument("--uncommitted", action="store_true")
    args = ap.parse_args(argv)

    cfg = child_config()
    db = Database.fresh(args.dir, cfg)
    db.bulk_load(cfg.num_rows, cfg.payload_size)
    db.start_writer()
    print("READY", flush=True)

    pk = 0
    for seq in range(1, args.k + 1):
        txn = db.begin()
        payload = make_update_payload(0, seq, pk, cfg.payload_size, tag="KILL")
        txn.put(pk, payload)
        txn.commit()  # 内含 WAL fsync
        print(f"COMMITTED {seq}", flush=True)
    print(f"DONE {args.k}", flush=True)

    if args.uncommitted:
        ukey = cfg.num_rows - 1
        txn = db.begin()
        txn.put(ukey, make_uncommitted_payload("child", cfg.payload_size))
        print("UNCOMMITTED_OPEN", flush=True)
        threading.Event().wait()  # 常驻，等待 SIGKILL
    else:
        # 给后台写盘一点时间，然后常驻等待被杀（测试在 DONE 后立即杀）
        time.sleep(30)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
