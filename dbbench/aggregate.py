"""合并多个“单模式独立进程”运行的 benchmark_results.json，
生成最终的 benchmark_results.json + REPORT.md + charts.html。

用法：
  python3 -m dbbench merge --inputs /tmp/iso_bypass/benchmark_results.json \
      /tmp/iso_residency/benchmark_results.json /tmp/iso_lru/benchmark_results.json \
      --out-dir /workspace/results
"""
from __future__ import annotations

import argparse
import json
import os
import time

from .report import write_json, write_report
from .charts import write_charts

MODE_ORDER = ["bypass", "residency", "lru"]


def load_result(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and "results" in data:
        if len(data["results"]) != 1:
            raise ValueError(f"{path}: expected a single-mode result file, got "
                             f"{len(data['results'])} results")
        return data["results"][0]
    if isinstance(data, list):
        if len(data) != 1:
            raise ValueError(f"{path}: expected one result, got {len(data)}")
        return data[0]
    raise ValueError(f"{path}: unrecognized result format")


def merge_runs(inputs: list[str], out_dir: str, ordered: bool = True) -> list[dict]:
    results = [load_result(p) for p in inputs]
    if ordered:
        rank = {m: i for i, m in enumerate(MODE_ORDER)}
        results.sort(key=lambda r: rank.get(r["mode"], 99))
    modes = [r["mode"] for r in results]
    if len(set(modes)) != len(modes):
        raise ValueError(f"duplicate modes after merge: {modes}")
    cfg_dict = results[0]["config"] if results else None
    os.makedirs(out_dir, exist_ok=True)
    write_json(results, os.path.join(out_dir, "benchmark_results.json"))
    write_report(results, os.path.join(out_dir, "REPORT.md"), cfg_dict=cfg_dict)
    write_charts(results, os.path.join(out_dir, "charts.html"))
    print(f"merged modes={modes} -> {out_dir}")
    print(f"  benchmark_results.json / REPORT.md / charts.html")
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="合并单模式结果并生成报告与图表")
    ap.add_argument("--inputs", nargs="+", required=True)
    ap.add_argument("--out-dir", default="/workspace/results")
    ap.add_argument("--no-order", action="store_true", help="保留输入顺序")
    args = ap.parse_args(argv)
    try:
        merge_runs(args.inputs, args.out_dir, ordered=not args.no_order)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
