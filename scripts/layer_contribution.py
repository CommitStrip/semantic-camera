#!/usr/bin/env python3
"""分层贡献报告：哪一层真的进了用户看到的那句话。

用法：
  python scripts/layer_contribution.py                 # 用默认事件库
  python scripts/layer_contribution.py --db <库路径>
  python scripts/layer_contribution.py --json

输出的是可核对的事实（进入最终描述的条数与占比），不是评分。样本不足时
如实标注，不给删除建议。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scam.layer_contribution import collect, render_text  # noqa: E402


def _default_db():
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME")
    if not base:
        return None
    return os.path.join(base, "semantic-camera", "storage", "events-v3.db")


def main(argv=None):
    parser = argparse.ArgumentParser(description="分层贡献报告")
    parser.add_argument("--db", default=None, help="事件库路径")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    db = args.db or _default_db()
    if not db:
        print("找不到事件库：请用 --db 指定", file=sys.stderr)
        return 2
    report = collect(db)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report))
    return 0 if report.get("available") else 1


if __name__ == "__main__":
    sys.exit(main())
