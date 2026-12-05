#!/usr/bin/env python3
"""语义质量报告：机检信号 + 人工判定覆盖，明确不声称准确率。

用法：
  python scripts/quality_report.py --eval-set <评估集.json>
  python scripts/quality_report.py --eval-set <评估集.json> --json
  python scripts/quality_report.py --db <事件库> --collect-out <新样本集.json>
  python scripts/quality_report.py --record quality-history.jsonl

为什么要有它：语义层一直在加，但"输出对不对"长期靠人工抽样，没有可重复指标。
这个脚本让每次改提示词或换模型都能跑出同一套数字，看趋势而不是凭印象。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scam.quality_metrics import (build_report, collect_from_db,  # noqa: E402
                                  load_eval_set, render_text)

def main(argv=None):
    parser = argparse.ArgumentParser(description="语义质量报告")
    parser.add_argument("--eval-set", default=None,
                        help="评估集路径（与 --db 二选一）")
    parser.add_argument("--db", default=None,
                        help="事件库路径：改为从库中抽取样本")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--collect-out", default=None,
                        help="把抽取的样本写成评估集格式，便于后续人工判定")
    parser.add_argument("--record", default=None,
                        help="把本次结果追加到趋势记录文件（JSONL）")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.db:
            data = collect_from_db(args.db, limit=args.limit)
            source = args.db
            if args.collect_out:
                with open(args.collect_out, "w", encoding="utf-8") as handle:
                    json.dump(data, handle, ensure_ascii=False, indent=2)
                print("样本已写出：%s（共 %d 条，待人工判定）"
                      % (args.collect_out, len(data["samples"])), file=sys.stderr)
        else:
            if not args.eval_set:
                print("请提供 --eval-set 或 --db", file=sys.stderr)
                return 2
            data = load_eval_set(args.eval_set)
            source = args.eval_set
    except ValueError as exc:
        print("无法读取输入：%s" % (exc,), file=sys.stderr)
        return 2

    report = build_report(data, source=source)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_text(report))

    if args.record:
        record = {"recorded_at": round(time.time(), 3),
                  "source": source,
                  "total": report["total"],
                  "mechanical": report["mechanical"],
                  "human": report["human"],
                  "accuracy_reason": report["accuracy"].get("reason")}
        with open(args.record, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        print("已追加趋势记录：%s" % (args.record,), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
