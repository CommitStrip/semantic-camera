#!/usr/bin/env python3
"""旧库证据缺图修复：把指不到文件的证据引用重新指向哈希区里的同内容文件。

默认只预览（只读，不改任何文件或数据库）；--apply 先整库备份为
`<库>.bak-repair-<时间>`，再只改这些行的路径。不可修复的行只报告、不删除。

用法：
  python scripts/repair_evidence_paths.py                    # 预览
  python scripts/repair_evidence_paths.py --apply            # 执行
  python scripts/repair_evidence_paths.py --storage <目录> --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scam.evidence_repair import (LEGACY_DB, apply, plan,  # noqa: E402
                                  render_text)


def _default_storage():
    from scam.editions import WIN11_WORKSTATION
    return os.path.dirname(WIN11_WORKSTATION.default_db())


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="旧库证据缺图修复（默认只预览）")
    parser.add_argument("--storage", default=None,
                        help="存储目录（含 scam.db 与 evidence/）")
    parser.add_argument("--db", default=None, help="库文件（默认 <storage>/scam.db）")
    parser.add_argument("--apply", action="store_true",
                        help="执行：先备份库，再改路径")
    parser.add_argument("--no-backup", action="store_true",
                        help="跳过备份（仅供已验证的测试库使用）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    storage = args.storage or _default_storage()
    db_path = args.db or os.path.join(storage, LEGACY_DB)
    evidence_root = os.path.join(storage, "evidence")
    planned = plan(db_path, evidence_root)
    result = None
    if args.apply:
        result = apply(planned, backup=not args.no_backup)
    if args.json:
        summary = {key: planned[key] for key in
                   ("db", "evidence_root", "scanned", "missing",
                    "repairable", "unrepairable", "backup_hint")}
        print(json.dumps({"plan": summary, "items": planned["items"],
                          "result": result}, ensure_ascii=False, indent=2))
    else:
        print(render_text(planned))
        if result is not None:
            print("\n已执行：" + json.dumps(result, ensure_ascii=False))
    if result is not None and result["failures"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
