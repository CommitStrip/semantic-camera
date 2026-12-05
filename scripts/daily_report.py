#!/usr/bin/env python3
"""主动报告：汇总一段时间里发生了什么。

与告警的区别：告警是打扰，报告是输出。报告只陈述可核对的数字，
是否异常取决于你定义的规则与场所基线。

用法：
  python scripts/daily_report.py --db <事件库>
  python scripts/daily_report.py --db <事件库> --hours 24 --json
  python scripts/daily_report.py --db <事件库> --webhook https://example.invalid/hook
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scam.daily_report import build, push, render_text  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="主动报告（日报/周期报告）")
    parser.add_argument("--db", required=True, help="事件库路径")
    parser.add_argument("--hours", type=float, default=24.0,
                        help="统计最近多少小时（默认 24）")
    parser.add_argument("--since", type=float, default=None, help="起始时间（epoch）")
    parser.add_argument("--until", type=float, default=None, help="结束时间（epoch）")
    parser.add_argument("--camera", default=None, help="只看某台相机")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--webhook", default=None, help="把报告推送到这个 URL")
    args = parser.parse_args(argv)

    until = args.until if args.until is not None else time.time()
    since = (args.since if args.since is not None
             else float(until) - max(0.1, args.hours) * 3600.0)
    report = build(args.db, since=since, until=until, camera=args.camera)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_text(report))
    if not report.get("available"):
        return 1
    if args.webhook:
        if push(report, {"url": args.webhook}):
            print("报告已推送", file=sys.stderr)
        else:
            print("报告推送失败（未改变本地结果）", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
