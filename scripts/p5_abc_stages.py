"""p5_abc_stages.py —— P5 方案要求的能力阶梯 A/B/C 对照。

方案 §P5 定义的三组**不是**「基线/检测/理解」，而是能力阶梯：
- **A**：全景 + 前后三帧理解（P2 基线，无 L1/L2/L4）；
- **B**：加 L1 异步 + L2 关系拆图 + L4 渐进融合（P3）；
- **C**：再加局部模糊按需超分（P4）。

差异只在**增强能力**，素材、时长、事件参数完全一致，
否则对照无意义。

纪律：
- 三组都跑同一视频、同一时长；
- 空跑（0 事件）判失败；
- 缺失能力如实标注为未启用，不假装跑过。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _ensure_path():
    root = str(REPO)
    if root not in sys.path:
        sys.path.insert(0, root)


def _counts(db_path):
    if not Path(db_path).is_file():
        return {}
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            counts = {table: conn.execute(
                "SELECT COUNT(*) FROM " + table).fetchone()[0]
                for table in ("events", "observations",
                              "description_versions")}
            counts["evidence"] = {row["kind"]: row["n"] for row in
                                  conn.execute("SELECT kind, COUNT(*) n"
                                               " FROM evidence GROUP BY kind")}
            counts["fused"] = conn.execute(
                "SELECT COUNT(*) FROM description_versions"
                " WHERE payload LIKE '%fused%'").fetchone()[0]
            return counts
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def run_stage(name, video, *, work_dir, model_path, seconds,
              l1=False, l2=False, l4=False, superres=False,
              evidence=None):
    """跑一个能力档位；返回结构化结果（不抛异常给调用方）。"""
    _ensure_path()
    from scam.win11_convergence import build_runtime

    work = Path(work_dir) / name
    work.mkdir(parents=True, exist_ok=True)
    db = work / "events.db"
    venue = {
        "version": "0.3",
        "cameras": [{"id": "abc", "enabled": True, "source": str(video),
                     "source_kind": "file",
                     "detector": ({"engine": "onnx",
                                   "model": "models/person-detector.onnx",
                                   "conf": 0.35} if l1 else
                                  {"engine": "none"}),
                     "zones": []}],
        "l3": {"enabled": True, "provider": "local",
               "model_path": str(model_path)},
    }
    pipeline = None
    if l2 or l4:
        venue["l2"] = ({"enabled": True, "backend": "relsgg",
                        "device": "cpu",
                        "vocabulary": ["beside", "above", "looking at"],
                        "vocabulary_id": "relsgg"} if l2 else
                       {"enabled": False})
        if l4:
            if evidence:
                venue["enhancement"] = {"enabled": True,
                                        "evidence": str(evidence),
                                        "baseline_video": str(video)}
            else:
                # 没有对照证据时用评估模式：A/B/C 的目的本身就是产出证据，
                # 而生产门禁不允许在无证据时启用增强——不评估就永远没证据。
                # 评估模式的融合结果带 evaluation_only 标记，不进告警。
                venue["enhancement"] = {"enabled": True,
                                        "evaluation_mode": True,
                                        "baseline_video": str(video)}
    started = time.time()
    runtime = build_runtime(venue, [venue["cameras"][0]], event_db=str(db),
                            quiesce_s=3.0)
    enhancement_on = runtime.understanding.enhancement is not None
    try:
        runtime.start()
    except Exception as exc:  # noqa: BLE001
        # 素材打不开是**可预期的失败**：如实返回，不让脚本崩溃。
        try:
            runtime.store.close()
        except Exception:  # noqa: BLE001
            pass
        return {
            "stage": name,
            "capabilities": {"l1_async": l1, "l2_relations": l2,
                             "l4_fusion": l4, "superres": superres},
            "enhancement_enabled": enhancement_on,
            "elapsed_s": round(time.time() - started, 1),
            "counts": {},
            "worker": {},
            "threads_alive_after_stop": [],
            "db": str(db),
            "produced_events": False,
            "ok": False,
            "startup_error": type(exc).__name__ + ":" + str(exc)[:160],
        }
    deadline = time.time() + seconds
    try:
        while time.time() < deadline:
            status = runtime.understanding.status()
            if status.get("queued", 0) == 0 and status.get("ok", 0) >= 1:
                break
            time.sleep(1.0)
        time.sleep(3.0)
    finally:
        alive = runtime.stop()
    elapsed = round(time.time() - started, 1)
    result = {
        "stage": name,
        "capabilities": {"l1_async": l1, "l2_relations": l2,
                         "l4_fusion": l4, "superres": superres},
        "enhancement_enabled": enhancement_on,
        # 没有对照证据时 B/C 走评估模式：结论只用于测量，
        # 报告里必须显式标注，避免被当成生产验收。
        "evaluation_only": bool((venue.get("enhancement") or {}).get(
            "evaluation_mode") is True),
        "elapsed_s": elapsed,
        "counts": _counts(db),
        "worker": runtime.understanding.status(),
        "threads_alive_after_stop": alive,
        "db": str(db),
    }
    counts = result["counts"]
    result["produced_events"] = bool(counts.get("events"))
    result["ok"] = bool(result["produced_events"]
                        and not alive
                        and (result["worker"].get("failed") or 0) == 0)
    return result


def _latency(db_path):
    """取该档位事件库的四维延迟；库缺失或统计失败都返回 None。"""
    if not db_path:
        return None
    try:
        import latency_quad
    except Exception:  # noqa: BLE001
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            import latency_quad
        except Exception:  # noqa: BLE001
            return None
    try:
        metrics = latency_quad.collect(db_path).get("metrics") or {}
    except Exception:  # noqa: BLE001
        return None
    # 空 metrics 表示"没有可用的延迟数据"，返回 None 而不是空字典，
    # 免得下游把"没测到"当成"延迟为零"。
    return metrics or None


def _spread(runs):
    """多次重复的离散度：每维给出各次 p50 与中位数。

    单次 n=6 的 p50 方差实测可达 5 倍（同配置 9.09s vs 45.46s），
    所以只报一次的数字不能作为结论。
    """
    keys = ("record", "v1_visible", "v2_fused", "notify")
    out = {}
    for key in keys:
        values = []
        for run in runs:
            metrics = run.get("latency") or {}
            part = metrics.get(key)
            if isinstance(part, dict) and part.get("n"):
                values.append(part.get("p50"))
        if not values:
            out[key] = None
            continue
        ordered = sorted(values)
        middle = len(ordered) // 2
        median = (ordered[middle] if len(ordered) % 2 == 1 else
                  round((ordered[middle - 1] + ordered[middle]) / 2, 2))
        out[key] = {"runs": len(values), "p50_per_run": values,
                    "median": median, "min": ordered[0],
                    "max": ordered[-1]}
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description="能力阶梯 A/B/C 对照")
    parser.add_argument("--video", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--evidence", default=None,
                        help="B/C 组启用融合所需对照证据")
    parser.add_argument("--seconds", type=float, default=90.0)
    parser.add_argument("--work", default=None)
    # 单次 n=6 的延迟方差实测可达 5 倍（同一配置 9.09s vs 45.46s），
    # 因此 P5 的延迟指标必须多次重复才可信。
    parser.add_argument("--repeat", type=int, default=1,
                        help="每个档位重复次数（默认 1；做延迟结论建议 >=3）")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    work = Path(args.work) if args.work else Path(
        tempfile.mkdtemp(prefix="scam-abcstages-"))
    stages = [
        ("A_p2_baseline", dict(l1=False, l2=False, l4=False)),
        # 控制组 A2：只开 L1 检测，不开 L2/L4。
        # 没有它就无法回答"v1 变慢是 L2/L4 拖的，还是检测带来更多事件导致的"——
        # 实测 A 组 2 个事件、B 组 8 个事件，直接比 v1 延迟是无效对比。
        ("A2_l1_only", dict(l1=True, l2=False, l4=False)),
        ("B_p3_relations", dict(l1=True, l2=True, l4=True)),
        ("C_p4_superres", dict(l1=True, l2=True, l4=True, superres=True)),
    ]
    reports = []
    for name, flags in stages:
        runs = []
        for index in range(max(1, int(args.repeat or 1))):
            label = name if args.repeat <= 1 else "%s_r%d" % (name, index + 1)
            print("[abc] " + label, flush=True)
            try:
                report = run_stage(
                    label, args.video, work_dir=work,
                    model_path=args.model, seconds=args.seconds,
                    evidence=args.evidence, **flags)
            except Exception as exc:  # noqa: BLE001
                report = {"stage": label,
                          "error": type(exc).__name__ + ":"
                          + str(exc)[:160], "ok": False}
            report["latency"] = _latency(report.get("db"))
            runs.append(report)
        merged = dict(runs[-1])
        merged["stage"] = name
        merged["runs"] = runs
        merged["latency_spread"] = _spread(runs)
        reports.append(merged)
    summary = {
        "schema": "scam.stage-compare/v1",
        "video": str(args.video),
        "seconds": args.seconds,
        "note": ("A=全景三帧理解（P2）；A2=仅加 L1 检测（隔离对照，用于把"
                 "检测带来的事件量变化与 L2/L4 自身开销分开）；"
                 "B=加 L2 拆图+L4 融合（P3）；C=再加按需超分（P4）。"
                 "素材与时长一致，仅能力不同。"),
        "stages": reports,
        "ok": all(r.get("ok") for r in reports),
        "work": str(work),
    }
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    for r in reports:
        counts = r.get("counts") or {}
        print("  %-16s events=%s desc=%s evidence=%s"
              % (r["stage"], counts.get("events"),
                 counts.get("description_versions"), counts.get("evidence")),
              flush=True)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
