#!/usr/bin/env python3
"""证据去重迁移：旧版证据图 → evidence/blobs/（内容哈希，一份内容一个文件）。

默认只打印计划（只读）；--apply 先备份两个库，再复制并改路径，原文件保留。
--delete-originals 会删除已迁移且无人引用的原文件——不可逆，需单独确认。

用法：
  python scripts/migrate_evidence_blobs.py                      # 计划
  python scripts/migrate_evidence_blobs.py --apply              # 执行（保留原文件）
  python scripts/migrate_evidence_blobs.py --storage <存储目录> --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scam.evidence_migration import apply, plan, render_text  # noqa: E402


def _default_storage():
    from scam.editions import WIN11_WORKSTATION
    return os.path.dirname(WIN11_WORKSTATION.default_db())


def main(argv=None):
    parser = argparse.ArgumentParser(description="证据去重迁移（默认只出计划）")
    parser.add_argument("--storage", default=None,
                        help="存储目录（含 evidence/、events-v3.db、scam.db）")
    parser.add_argument("--apply", action="store_true",
                        help="执行：备份两个库，复制到哈希区并改路径")
    parser.add_argument("--delete-originals", action="store_true",
                        help="同时删除已迁移且无人引用的原文件（不可逆）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    if args.delete_originals and not args.apply:
        parser.error("--delete-originals 必须与 --apply 一起使用")
    storage = args.storage or _default_storage()
    planned = plan(storage)
    result = (apply(planned, delete_originals=args.delete_originals)
              if args.apply else None)
    if args.json:
        summary = dict(planned)
        summary["scan"] = {k: v for k, v in planned["scan"].items()
                           if k != "files"}
        summary.pop("mapping", None)
        print(json.dumps({"plan": summary, "result": result},
                         ensure_ascii=False, indent=2))
    else:
        print(render_text(planned))
        if result is not None:
            print("\n已执行：" + json.dumps(result, ensure_ascii=False))
    return 1 if result and result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
