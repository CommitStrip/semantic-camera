"""threshold_ab.py —— 检测阈值的端到端影响（设计 P5）。

只统计检出框数量不够：阈值真正要影响的是**事件、描述、裁图**这些
用户能看到的东西。本脚本用同一素材、同一模型，只改阈值，
跑完整链路并对比产出。

纪律：如实报告两组差异；若阈值下调没有带来实际改善，
就写"没有改善"，不粉饰。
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
    result = {}
    if not Path(db_path).is_file():
        return result
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            for table in ("observations", "events", "description_versions"):
                result[table] = conn.execute(
                    "SELECT COUNT(*) FROM " + table).fetchone()[0]
            result["objects"] = conn.execute(
                "SELECT COUNT(*) FROM observations WHERE kind='object'"
            ).fetchone()[0]
            result["evidence"] = {row["kind"]: row["n"] for row in
                                  conn.execute("SELECT kind, COUNT(*) n"
                                               " FROM evidence GROUP BY kind")}
            result["empty_descriptions"] = conn.execute(
                "SELECT COUNT(*) FROM description_versions"
                " WHERE text LIKE '%没有可观察%'").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        result["db_error"] = type(exc).__name__
    return result


def run(threshold, video, *, model_path, work_dir, seconds=90.0,
        shared_provider=None, evidence_path=None):
    _ensure_path()
    from scam.win11_convergence import build_runtime

    work = Path(work_dir) / ("conf_%.2f" % threshold)
    work.mkdir(parents=True, exist_ok=True)
    db = work / "events.db"
    venue = {
        "version": "0.3",
        "cameras": [{"id": "ab", "enabled": True, "source": str(video),
                     "source_kind": "file",
                     "detector": {"engine": "onnx",
                                  "model": "models/person-detector.onnx",
                                  "conf": threshold},
                     "zones": []}],
        "l3": {"enabled": True, "provider": "local",
               "model_path": str(model_path)},
        # 启用 L2 才能验证阈值对**裁图**的影响：关系候选来自对象框，
        # 框的数量与质量直接决定能否拆图。
        # 注意：增强流水线还要求显式 enhancement.enabled 且通过证据门禁，
        # 只写 l2 不会生效（曾因此误以为 L2 没跑）。
        "l2": {"enabled": True, "backend": "relsgg", "device": "cpu",
               "vocabulary": ["beside", "above", "looking at"],
               "vocabulary_id": "relsgg", "min_pair_confidence": 0.0},
    }
    if evidence_path is not None:
        venue["enhancement"] = {"enabled": True,
                                "evidence": str(evidence_path),
                                "baseline_video": str(video)}
    if shared_provider is not None:
        venue["l3"]["shared_provider"] = shared_provider
    started = time.time()
    runtime = build_runtime(venue, [venue["cameras"][0]], event_db=str(db),
                            quiesce_s=3.0)
    try:
        runtime.start()
    except Exception as exc:  # noqa: BLE001
        # 素材打不开是**可预期的失败**：如实返回，不让批量对比崩溃。
        try:
            runtime.store.close()
        except Exception:  # noqa: BLE001
            pass
        return {
            "threshold": threshold,
            "elapsed_s": round(time.time() - started, 1),
            "counts": {},
            "worker": {},
            "threads_alive_after_stop": [],
            "db": str(db),
            "startup_error": type(exc).__name__ + ":" + str(exc)[:160],
        }
    deadline = time.time() + seconds
    try:
        while time.time() < deadline:
            status = runtime.understanding.status()
            if status.get("queued", 0) == 0 and status.get("ok", 0) >= 1:
                break
            time.sleep(1.0)
        time.sleep(2.0)
    finally:
        alive = runtime.stop()
    return {
        "threshold": threshold,
        "elapsed_s": round(time.time() - started, 1),
        "counts": _counts(db),
        "worker": runtime.understanding.status(),
        "threads_alive_after_stop": alive,
        "db": str(db),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="检测阈值端到端对比")
    parser.add_argument("--video", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--thresholds", default="0.20,0.35")
    parser.add_argument("--seconds", type=float, default=90.0)
    parser.add_argument("--work", default=None)
    parser.add_argument("--evidence", default=None,
                        help="启用增强流水线所需的对照证据 JSON")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    work = Path(args.work) if args.work else Path(
        tempfile.mkdtemp(prefix="scam-threshold-ab-"))
    thresholds = [float(x) for x in args.thresholds.split(",") if x.strip()]
    runs = []
    shared = None
    _ensure_path()
    try:
        from scam.win11_l3_backend import LocalTransformersL3Backend
        shared = LocalTransformersL3Backend(
            model_path=str(args.model), timeout_s=240.0,
            infer_timeout_s=180.0, load_timeout_s=180.0)
    except Exception as exc:  # noqa: BLE001
        print("[ab] 共享模型创建失败：%s" % (type(exc).__name__,))
    for threshold in thresholds:
        print("[ab] conf=%.2f" % threshold, flush=True)
        try:
            runs.append(run(threshold, args.video, model_path=args.model,
                            work_dir=work, seconds=args.seconds,
                            shared_provider=shared,
                            evidence_path=args.evidence))
        except Exception as exc:  # noqa: BLE001
            runs.append({"threshold": threshold,
                         "error": type(exc).__name__ + ":"
                         + str(exc)[:120]})
    summary = {
        "schema": "scam.threshold-ab/v1",
        "video": str(args.video),
        "seconds": args.seconds,
        "runs": runs,
        "note": ("同一素材、同一模型，只改检测阈值；对比事件、对象观察、"
                 "描述与裁图的实际产出。"),
        "work": str(work),
    }
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    for item in runs:
        counts = item.get("counts") or {}
        print("  conf=%.2f objects=%s events=%s desc=%s evidence=%s"
              % (item["threshold"], counts.get("objects"),
                 counts.get("events"), counts.get("description_versions"),
                 counts.get("evidence")), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
