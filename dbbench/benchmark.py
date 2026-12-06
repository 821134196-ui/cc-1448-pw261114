"""对比运行入口：python -m dbbench benchmark [--quick] [--modes ...]"""
from __future__ import annotations

import argparse
import os
import sys
import time

from .config import Config, SCAN_MODES, quick_config
from .report import write_json, write_report
from .charts import write_charts
from .workload import run_mode


def run_comparison(cfg: Config, modes: list[str], out_dir: str, run_root: str | None = None,
                   verbose: bool = True) -> list[dict]:
    for m in modes:
        if m not in SCAN_MODES:
            raise ValueError(f"unknown mode {m}; choose from {SCAN_MODES}")
    if run_root:
        cfg.run_root = run_root
    run_id = time.strftime("%Y%m%d-%H%M%S")
    root = os.path.join(cfg.run_root, run_id)
    os.makedirs(root, exist_ok=True)
    if verbose:
        print(f"[bench] run_id={run_id} root={root}", flush=True)
        print(f"[bench] config: rows={cfg.num_rows} cache={cfg.cache_pages} frames "
              f"phase={cfg.phase_seconds}s payload={cfg.payload_size}", flush=True)

    results = []
    for i, mode in enumerate(modes):
        mode_dir = os.path.join(root, mode)
        if verbose:
            print(f"\n[bench] === mode {i+1}/{len(modes)}: {mode} ===>", flush=True)
        t0 = time.perf_counter()
        res = run_mode(mode, cfg, mode_dir, run_id)
        results.append(res)
        dt = time.perf_counter() - t0
        rv = res["recovery_visible"]
        t = res["timing"]
        if verbose:
            print(f"[bench] {mode} done in {dt:.1f}s | commits={t['commit_count']} "
                  f"throughput={t['commit_throughput_per_s']}/s | "
                  f"commit p99={t['commit_log_flush_ms'].get('p99')}ms "
                  f"txn p99={t['txn_end_to_commit_ms'].get('p99')}ms", flush=True)
            print(f"[bench] recovery all_visible_correct={rv['all_visible_correct']} "
                  f"(verify {rv['committed_verify_ok']}/{rv['committed_verify_total']}, "
                  f"uncommitted_reverted={rv['uncommitted_reverted']}, "
                  f"hot {rv['hot_final_ok']}/{rv['hot_final_total']}, "
                  f"checksum={rv['checksum_ok']})", flush=True)
            # 每完成一个模式就落盘，避免中途失败丢结果
            write_json(results, os.path.join(out_dir, "benchmark_results.json"))
            write_report(results, os.path.join(out_dir, "REPORT.md"),
                         cfg_dict=__import__("dataclasses").asdict(cfg))
            try:
                write_charts(results, os.path.join(out_dir, "charts.html"))
            except Exception as exc:  # 图表失败不应影响基准结果
                print(f"[bench] charts render skipped: {exc}", flush=True)

    write_json(results, os.path.join(out_dir, "benchmark_results.json"))
    write_report(results, os.path.join(out_dir, "REPORT.md"),
                 cfg_dict=__import__("dataclasses").asdict(cfg))
    try:
        write_charts(results, os.path.join(out_dir, "charts.html"))
    except Exception as exc:
        print(f"[bench] charts render skipped: {exc}", flush=True)
    if verbose:
        print(f"\n[bench] report -> {os.path.join(out_dir, 'REPORT.md')}", flush=True)
        print(f"[bench] json   -> {os.path.join(out_dir, 'benchmark_results.json')}", flush=True)
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m dbbench benchmark")
    ap.add_argument("--quick", action="store_true", help="小规模冒烟配置")
    ap.add_argument("--modes", nargs="+", default=list(SCAN_MODES), choices=list(SCAN_MODES))
    ap.add_argument("--phase", type=float, default=None, help="覆盖测量阶段秒数")
    ap.add_argument("--rows", type=int, default=None)
    ap.add_argument("--cache-pages", type=int, default=None)
    ap.add_argument("--run-root", default=None, help="负载数据根目录（默认 /tmp/dbbench_1448）")
    ap.add_argument("--out-dir", default=None, help="报告输出目录（默认 /workspace/results）")
    args = ap.parse_args(argv)

    cfg = quick_config() if args.quick else Config()
    if args.phase is not None:
        cfg.phase_seconds = args.phase
        cfg.stall_start_s = min(cfg.stall_start_s, cfg.phase_seconds * 0.25)
        cfg.block_at_s = min(cfg.block_at_s, cfg.phase_seconds * 0.35)
    if args.rows is not None:
        cfg.num_rows = args.rows
    if args.cache_pages is not None:
        cfg.cache_pages = args.cache_pages
        cfg.scan_residency_limit = min(cfg.scan_residency_limit, max(4, cfg.cache_pages // 8))
    out_dir = args.out_dir or cfg.result_dir
    try:
        run_comparison(cfg, args.modes, out_dir, run_root=args.run_root)
    except Exception:
        import traceback
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
