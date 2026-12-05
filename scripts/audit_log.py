#!/usr/bin/env python3
"""查看审计记录：谁在什么时候看了什么、改了什么。

用法：
  python scripts/audit_log.py --db <事件库>
  python scripts/audit_log.py --db <事件库> --action read_evidence --limit 50
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scam.audit import history, render_text  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="查看审计记录")
    parser.add_argument("--db", required=True, help="事件库路径")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--since", type=float, default=None)
    parser.add_argument("--action", default=None)
    parser.add_argument("--actor", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    entries = history(args.db, limit=max(1, args.limit), since=args.since,
                      action=args.action, actor=args.actor)
    if args.json:
        print(json.dumps({"entries": entries}, ensure_ascii=False, indent=2))
    else:
        print(render_text(entries))
    return 0


if __name__ == "__main__":
    sys.exit(main())
