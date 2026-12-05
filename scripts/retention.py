#!/usr/bin/env python3
"""保留策略：先出计划，确认后再删除。

默认只打印计划，不动数据；加 --apply 才真正删除。
未闭合事件永不删除。

用法：
  python scripts/retention.py --db <事件库>
  python scripts/retention.py --db <事件库> --apply
  python scripts/retention.py --db <事件库> --events-days 180 --evidence-days 60 --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scam.retention import apply, plan, render_text  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="保留策略（默认只出计划）")
    parser.add_argument("--db", required=True, help="事件库路径")
    parser.add_argument("--events-days", type=float, default=90.0,
                        help="事件保留天数（默认 90）")
    parser.add_argument("--evidence-days", type=float, default=30.0,
                        help="证据保留天数（默认 30）")
    parser.add_argument("--apply", action="store_true", help="真正执行删除")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    planned = plan(args.db, events_days=args.events_days,
                   evidence_days=args.evidence_days)
    result = apply(planned, args.db) if args.apply else None
    output = {"plan": planned, "result": result}
    if args.json:
        print(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_text(planned))
        if result is not None:
            print("")
            print("已执行：事件 %s，证据行 %s，文件 %s，释放 %.1f MB"
                  % (result["events_deleted"], result["evidence_deleted"],
                     result["files_deleted"],
                     result["bytes_freed"] / 1048576.0))
            if result.get("failures"):
                print("未完成：%s" % ("; ".join(result["failures"])))
                return 2
    return 0 if planned.get("available") else 1


if __name__ == "__main__":
    sys.exit(main())
