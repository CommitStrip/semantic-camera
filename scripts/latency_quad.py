"""latency_quad.py —— 四维延迟硬指标（设计 P5 §2）。

四个指标分别统计（互不替代）：
1. 变化→记录延迟：observation.observed_at → events.t_start
2. 变化→首次可见理解（v1）：t_start → 首个 description_versions.t_created
3. 完整融合（v2）延迟：t_start → 融合版本 t_created
4. 通知送达延迟：t_start → notifications.created_at

纪律：
- 只用**真实库内时间戳**，缺数据如实标注样本数不足，不估算；
- 负延迟是异常信号（时钟映射错误），单独计数并暴露，不静默丢弃；
- 输出 JSON，可直接作为对照报告的一部分。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path


def _percentiles(values):
    if not values:
        return None
    ordered = sorted(values)
    count = len(ordered)

    def pick(ratio):
        index = min(count - 1, max(0, int(round(ratio * (count - 1)))))
        return round(ordered[index], 2)

    return {"n": count, "p50": pick(0.5), "p90": pick(0.9),
            "min": round(ordered[0], 2), "max": round(ordered[-1], 2)}


def collect(db_path):
    """从事件库统计四维延迟；返回结构化结果（永不抛异常）。"""
    result = {"schema": "scam.latency-quad/v1", "db": str(db_path),
              "metrics": {}, "negative_counts": {}, "problems": []}
    path = Path(db_path)
    if not path.is_file():
        result["problems"].append("db_missing")
        return result
    try:
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        result["problems"].append("db_open:" + type(exc).__name__)
        return result
    try:
        rows = conn.execute(
            "SELECT event_id, t_start, t_last, t_end FROM events").fetchall()
        if not rows:
            result["problems"].append("no_events")
            return result
        record_lags = []
        v1_lags = []
        v2_lags = []
        notify_lags = []
        negative = {"record": 0, "v1": 0, "v2": 0, "notify": 0}
        for row in rows:
            event_id = row["event_id"]
            t_start = row["t_start"]
            if t_start is None:
                continue
            # 1) 变化→记录：事件开始时间相对其首个观察。
            first_obs = conn.execute(
                "SELECT MIN(o.observed_at) AS t FROM event_observations eo"
                " JOIN observations o ON o.observation_id=eo.observation_id"
                " WHERE eo.event_id=?", (event_id,)).fetchone()
            if first_obs and first_obs["t"] is not None:
                lag = float(t_start) - float(first_obs["t"])
                if lag < -0.001:
                    negative["record"] += 1
                else:
                    record_lags.append(lag)
            # 2)/3) 描述延迟：首个版本 vs 融合版本。
            descriptions = conn.execute(
                "SELECT t_created, payload FROM description_versions"
                " WHERE event_id=? ORDER BY version", (event_id,)).fetchall()
            if descriptions:
                first = float(descriptions[0]["t_created"]) - float(t_start)
                if first < -0.001:
                    negative["v1"] += 1
                else:
                    v1_lags.append(first)
                for item in descriptions:
                    payload = item["payload"] or ""
                    if '"fused"' in payload:
                        fused = float(item["t_created"]) - float(t_start)
                        if fused < -0.001:
                            negative["v2"] += 1
                        else:
                            v2_lags.append(fused)
                        break
            # 4) 通知送达：首个提醒创建时间。
            first_notify = conn.execute(
                "SELECT MIN(created_at) AS t FROM notifications"
                " WHERE event_id=?", (event_id,)).fetchone()
            if first_notify and first_notify["t"] is not None:
                lag = float(first_notify["t"]) - float(t_start)
                if lag < -0.001:
                    negative["notify"] += 1
                else:
                    notify_lags.append(lag)
    except sqlite3.Error as exc:
        result["problems"].append("query:" + type(exc).__name__)
        return result
    finally:
        conn.close()
    result["metrics"] = {
        "record": _percentiles(record_lags),
        "v1_visible": _percentiles(v1_lags),
        "v2_fused": _percentiles(v2_lags),
        "notify": _percentiles(notify_lags),
    }
    result["negative_counts"] = negative
    for name, stats in result["metrics"].items():
        if stats is None:
            result["problems"].append("no_samples:" + name)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="四维延迟硬指标")
    parser.add_argument("--db", required=True)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    report = collect(args.db)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    # 任一指标无样本即非成功：空跑不能算通过。
    return 0 if not report["problems"] else 1


if __name__ == "__main__":
    sys.exit(main())
