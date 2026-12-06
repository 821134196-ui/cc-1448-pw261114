"""`python -m dbbench <command>` 入口。"""
from __future__ import annotations

import sys


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "benchmark"
    if cmd in ("benchmark", "bench"):
        from .benchmark import main as bench_main
        return bench_main(sys.argv[2:])
    if cmd == "selftest":
        from .selftest import main as test_main
        return test_main(sys.argv[2:])
    if cmd == "charts":
        from .charts import main as charts_main
        return charts_main(sys.argv[2:])
    if cmd == "merge":
        from .aggregate import main as merge_main
        return merge_main(sys.argv[2:])
    if cmd == "recover-child":
        from .recovery_child import main as child_main
        return child_main(sys.argv[2:])
    print(f"unknown command: {cmd}\n"
          "available: benchmark [--quick] [--modes ...] | selftest | charts | merge | recover-child")
    return 2


if __name__ == "__main__":
    sys.exit(main())
