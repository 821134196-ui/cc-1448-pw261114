#!/usr/bin/env bash
# 端到端复现：三种扫描策略各自在【独立 Python 进程】中跑完整负载，
# 再合并为 /workspace/results 下的 benchmark_results.json、REPORT.md、charts.html。
#
# 用法：
#   bash scripts/run_compare.sh              # 完整 20s × 3 策略（约 2~3 分钟）
#   PHASE=6 bash scripts/run_compare.sh      # 短阶段冒烟（会按比例缩放扰动时刻）
#   OUT=/tmp/results ROOT=/tmp/dbbench_x WORK=/tmp/runs bash scripts/run_compare.sh
set -euo pipefail
cd "$(dirname "$0")/.."

PHASE="${PHASE:-}"
ROOT="${ROOT:-/tmp/dbbench_1448_sep}"
WORK="${WORK:-/tmp/dbbench_runs}"
OUT="${OUT:-/workspace/results}"
mkdir -p "$WORK" "$OUT"

PHASE_ARGS=()
if [ -n "$PHASE" ]; then
  PHASE_ARGS=(--phase "$PHASE")
fi

# 固定顺序 bypass -> residency -> lru；每模式独立进程，避免同进程跨模式的
# 线程/文件句柄/调度状态相互污染。
for m in bypass residency lru; do
  echo "=== [$m] separate process ${PHASE:+phase=${PHASE}s} $(date +%T) ==="
  python3 -m dbbench benchmark --modes "$m" "${PHASE_ARGS[@]}" \
    --run-root "$ROOT" --out-dir "$WORK/$m"
done

python3 -m dbbench merge \
  --inputs "$WORK/bypass/benchmark_results.json" \
           "$WORK/residency/benchmark_results.json" \
           "$WORK/lru/benchmark_results.json" \
  --out-dir "$OUT"

echo "=== DONE $(date +%T): $OUT/REPORT.md , $OUT/charts.html , $OUT/benchmark_results.json ==="
