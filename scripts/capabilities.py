#!/usr/bin/env python3
"""能力清单：这套部署现在能做什么、不能做什么、为什么。

用法：
  python scripts/capabilities.py --venue <场所配置> --db <事件库>
  python scripts/capabilities.py --venue <场所配置> --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scam.capabilities import probe, render_text  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="系统能力清单")
    parser.add_argument("--venue", default=None, help="场所配置路径（可选）")
    parser.add_argument("--db", default=None, help="事件库路径（可选）")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    venue = {}
    if args.venue:
        from scam.config import load_venue
        venue = load_venue(args.venue)
    report = probe(args.db, venue, (venue or {}).get("access") or {})
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
