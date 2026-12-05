"""review_labels.py —— 人工复核的导出与计分（设计 P5 §2 的人工部分）。

用法：

    # 1) 从复核矩阵的待判清单里导出可填表
    python scripts/review_labels.py --review review.json --export labels.csv

    # 2) 人工填完 verdict/note 后计分
    python scripts/review_labels.py --labels labels.csv --json-out labels.json

判断词表：correct / incorrect / hallucination / unknown。

纪律：未判条目会显式计入 unjudged，human_review 只有在**全部判完**时才是 done；
有任何未判就报 partial，绝不把"没判"当成"判对"。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scam.review_labels import (  # noqa: E402
    VERDICT_HINT, export_template, load_labels, score)


def _pending_from_review(path):
    """从复核矩阵输出里取待判清单；形状不符就明确失败。"""
    with open(path, encoding="utf-8") as handle:
        review = json.load(handle)
    if not isinstance(review, dict):
        raise ValueError("复核结果不是对象")
    pending = review.get("human_pending")
    if not isinstance(pending, list):
        raise ValueError("复核结果缺少 human_pending")
    return pending, list(review.get("auto_issues") or ())


def main(argv=None):
    parser = argparse.ArgumentParser(description="人工复核导出与计分")
    parser.add_argument("--review", default=None,
                        help="复核矩阵输出的 JSON（用于导出待判表）")
    parser.add_argument("--export", default=None,
                        help="导出可填 CSV 的路径")
    parser.add_argument("--labels", default=None,
                        help="填好的 CSV（用于计分）")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)

    if args.review:
        try:
            pending, auto_issues = _pending_from_review(args.review)
        except (OSError, ValueError) as exc:
            print("[labels] 无法读取复核结果：%s" % (type(exc).__name__,),
                  file=sys.stderr)
            return 2
        target = args.export
        if target:
            path = Path(target)
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                export_template(pending, handle=handle,
                                auto_issues=auto_issues)
            print("[labels] 已导出 %d 条待判到 %s"
                  % (len(pending), path))
            for key in ("correct", "incorrect", "hallucination", "unknown"):
                print("[labels]   %-14s %s" % (key, VERDICT_HINT[key]))
        else:
            export_template(pending, handle=sys.stdout, auto_issues=auto_issues)
        return 0

    if args.labels:
        try:
            text = Path(args.labels).read_text(encoding="utf-8-sig")
        except OSError:
            print("[labels] 无法读取填写结果", file=sys.stderr)
            return 2
        items, problems = load_labels(text)
        report = score(items)
        report["problems"] = problems
        text_out = json.dumps(report, ensure_ascii=False, indent=2)
        if args.json_out:
            Path(args.json_out).write_text(text_out, encoding="utf-8")
        print(text_out)
        # 有未判条目时返回非零：这不是"通过"，是"还没做完"。
        return 0 if not problems and report["human_review"] == "done" else 1

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
