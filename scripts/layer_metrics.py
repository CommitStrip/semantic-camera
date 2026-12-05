#!/usr/bin/env python3
"""分层度量报告：L1/L2/L3 各自的产出、延迟与成本。

用法：
  python scripts/layer_metrics.py --db <事件库>
  python scripts/layer_metrics.py --db <事件库> --json

准确率一栏在没有人工作判时显示“未测”——不用机检通过率冒充准确率。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scam.layer_metrics import collect, render_text  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="分层度量报告")
    parser.add_argument("--db", required=True, help="事件库路径")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    report = collect(args.db)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_text(report))
    return 0 if report.get("available") else 1


if __name__ == "__main__":
    sys.exit(main())
