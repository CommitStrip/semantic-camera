"""latency_report.py —— 分项时延测量（设计 §9）。

分别报告：
  1. 变化→记录（按 kind 分组）
  2. 变化→首次可见理解
  3. 通知送达

口径：observed_at 为 host_receive（主机收帧时刻），不是相机采集时刻；
motion 的 observed_at 是运动段起始时刻，其差值表示段确认滞后而非落库延迟。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path


def _percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    span = len(ordered) - 1
    index = min(span, max(0, int(round(pct / 100.0 * span))))
    return ordered[index]


def _summary(values):
    values = [v for v in values if v is not None]
    if not values:
        return {"count": 0, "p50_ms": None, "p95_ms": None,
                "min_ms": None, "max_ms": None}
    return {
        "count": len(values),
        "p50_ms": round(_percentile(values, 50) * 1000, 2),
        "p95_ms": round(_percentile(values, 95) * 1000, 2),
        "min_ms": round(min(values) * 1000, 2),
        "max_ms": round(max(values) * 1000, 2),
    }


KINDS = ("change", "motion", "object", "manual")


def measure(db_path):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        by_kind = {}
        for kind in KINDS:
            values = [row["received_at"] - row["observed_at"]
                      for row in conn.execute(
                          "SELECT observed_at, received_at FROM observations"
                          " WHERE kind=?", (kind,))]
            if values:
                by_kind[kind] = _summary(values)
        understanding = []
        for row in conn.execute(
                "SELECT e.t_start AS start, MIN(d.t_created) AS first_desc"
                " FROM events e JOIN description_versions d"
                " ON d.event_id=e.event_id GROUP BY e.event_id"):
            if row["first_desc"] is not None:
                understanding.append(row["first_desc"] - row["start"])
        notify = [row["created_at"] - row["start"]
                  for row in conn.execute(
                      "SELECT e.t_start AS start, n.created_at"
                      " FROM notifications n JOIN events e"
                      " ON e.event_id=n.event_id")]
        counts = {table: conn.execute(
            "SELECT COUNT(*) FROM " + table).fetchone()[0]
            for table in ("events", "observations", "evidence",
                          "description_versions", "notifications")}
    finally:
        conn.close()
    return {
        "schema": "scam.latency/v1",
        "source": "host_receive (not camera capture time)",
        "db": str(db_path),
        "counts": counts,
        "change_to_record_by_kind": by_kind,
        "change_to_first_understanding": _summary(understanding),
        "notification_delivery": _summary(notify),
        "note": ("三段分别统计；observed_at 为 host_receive，结果为主机内"
                 "处理时延，不含相机采集与网络传输；motion 的 observed_at"
                 "是运动段起始时刻，其差值表示段确认滞后。"),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="分项时延报告")
    parser.add_argument("--db", required=True)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    if not Path(args.db).is_file():
        print(json.dumps({"ok": False, "reason": "db_missing"}))
        return 2
    report = measure(args.db)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
