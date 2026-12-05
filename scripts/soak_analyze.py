"""soak_analyze.py —— 长稳结果分析。

对 soak_long.py 的采样做趋势判定：

- 内存/线程/句柄的**斜率**是否显著为正；
- 有无单调上升（泄漏的典型特征）；
- 事件与描述产出是否随时间衰减（性能退化的信号）。

判据保守：斜率小于阈值的视为"无显著趋势"，不为了结论好看而放宽。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _slope(points):
    if len(points) < 3:
        return None
    n = len(points)
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    denom = sum((p[0] - mx) ** 2 for p in points)
    if denom == 0:
        return None
    return sum((p[0] - mx) * (p[1] - my) for p in points) / denom


def _monotonic_ratio(values):
    """相邻对中上升的比例；接近 1 说明单调上升。"""
    if len(values) < 2:
        return None
    ups = sum(1 for a, b in zip(values, values[1:]) if b > a)
    return round(ups / (len(values) - 1), 2)


def analyze(report):
    samples = report.get("samples") or []
    result = {"elapsed_s": report.get("elapsed_s"),
              "samples": len(samples), "metrics": {}}
    if len(samples) < 3:
        result["verdict"] = "insufficient_samples"
        return result
    thresholds = {"rss_mb": 50.0, "vms_mb": 200.0,
                  "threads": 1.0, "handles": 5.0}
    suspicious = []
    for key, limit in thresholds.items():
        points = [(s["t"], s[key]) for s in samples if s.get(key) is not None]
        if len(points) < 3:
            continue
        slope = _slope(points)
        per_hour = round(slope * 3600, 2) if slope is not None else None
        ratio = _monotonic_ratio([p[1] for p in points])
        first, last = points[0][1], points[-1][1]
        result["metrics"][key] = {
            "first": first, "last": last,
            "delta": round(last - first, 1),
            "slope_per_hour": per_hour,
            "monotonic_up_ratio": ratio,
        }
        if per_hour is not None and per_hour > limit:
            suspicious.append({"metric": key, "slope_per_hour": per_hour,
                               "limit": limit})
    # 产出是否衰减：比较前后各三分之一的事件增量速率。
    thirds = max(len(samples) // 3, 1)
    def rate(part):
        if len(part) < 2:
            return None
        dt = part[-1]["t"] - part[0]["t"]
        de = (part[-1].get("events") or 0) - (part[0].get("events") or 0)
        return round(de / dt, 4) if dt > 0 else None
    early = rate(samples[:thirds])
    late = rate(samples[-thirds:])
    result["event_rate_early"] = early
    result["event_rate_late"] = late
    result["verdict"] = ("suspected_leak" if suspicious
                         else "no_significant_growth")
    result["suspicious"] = suspicious
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="长稳结果分析")
    parser.add_argument("--json", required=True)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    report = json.loads(Path(args.json).read_text(encoding="utf-8"))
    result = analyze(report)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
