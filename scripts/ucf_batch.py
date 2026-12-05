"""ucf_batch.py —— UCF 全量四层验收（设计 P5 终极签收）。

对每个视频：
1. 放大到理解门槛以上（UCF 为 320×240，门槛 640×360）；
2. 对**放大后的视频**生成 A/B/C 对照证据（门禁要求路径与哈希一致）；
3. 用该证据启用增强层，跑完整链路；
4. 统计四层实际触发情况。

纪律：逐视频如实记录哪一层触发/未触发，不汇总成好看的单一数字。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _ensure_path():
    root = str(REPO)
    if root not in sys.path:
        sys.path.insert(0, root)


def _upscale(src, dst, factor=2):
    import cv2
    capture = cv2.VideoCapture(str(src))
    fps = capture.get(cv2.CAP_PROP_FPS) or 30.0
    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
    writer = cv2.VideoWriter(str(dst), cv2.VideoWriter_fourcc(*"mp4v"),
                             fps, (width * factor, height * factor))
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        writer.write(cv2.resize(frame, (width * factor, height * factor),
                                interpolation=cv2.INTER_CUBIC))
    writer.release()
    capture.release()
    return str(dst), (width, height), (width * factor, height * factor)


def _make_evidence(video, out_json, model_path, seconds):
    """跑 A/B/C 对照生成证据；失败返回 None。"""
    cmd = [sys.executable, str(REPO / "scripts" / "baseline_compare.py"),
           "--video", str(video), "--seconds", str(seconds),
           "--json-out", str(out_json)]
    if model_path:
        cmd.extend(["--l3-model", str(model_path)])
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(cmd, capture_output=True, text=True,
                            encoding="utf-8", errors="replace",
                            cwd=str(REPO), env=env)
    if not Path(out_json).is_file():
        return None, (result.stderr or "")[-300:]
    try:
        report = json.loads(Path(out_json).read_text(encoding="utf-8"))
    except ValueError:
        return None, "evidence_json_invalid"
    return (report if report.get("ok") else None), report.get("ok")


def _run_chain(video, evidence, model_path, work, seconds):
    _ensure_path()
    from scam.win11_convergence import build_runtime

    work.mkdir(parents=True, exist_ok=True)
    db = work / "events.db"
    venue = {
        "version": "0.3",
        "cameras": [{"id": "ucf", "enabled": True, "source": str(video),
                     "source_kind": "file",
                     "detector": {"engine": "onnx",
                                  "model": "models/person-detector.onnx",
                                  "conf": 0.35},
                     "zones": []}],
        "l3": {"enabled": True, "provider": "local",
               "model_path": str(model_path)},
        "l2": {"enabled": True, "backend": "relsgg", "device": "cpu",
               "vocabulary": ["beside", "above", "looking at", "holding",
                              "near"],
               "vocabulary_id": "relsgg", "min_pair_confidence": 0.0},
        "enhancement": {"enabled": True, "evidence": str(evidence),
                        "baseline_video": str(video)},
    }
    runtime = build_runtime(venue, [venue["cameras"][0]], event_db=str(db),
                            quiesce_s=3.0)
    enhancement_on = runtime.understanding.enhancement is not None
    started = time.time()
    runtime.start()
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
    result = {"enhancement_on": enhancement_on, "elapsed_s": elapsed,
              "worker": runtime.understanding.status(),
              "threads_alive_after_stop": alive}
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        result["events"] = conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        result["descriptions"] = conn.execute(
            "SELECT COUNT(*) FROM description_versions").fetchone()[0]
        result["objects"] = conn.execute(
            "SELECT COUNT(*) FROM observations WHERE kind='object'"
        ).fetchone()[0]
        result["fused"] = conn.execute(
            "SELECT COUNT(*) FROM description_versions"
            " WHERE payload LIKE '%fused%'").fetchone()[0]
        result["evidence"] = {row["kind"]: row["n"] for row in conn.execute(
            "SELECT kind, COUNT(*) n FROM evidence GROUP BY kind")}
        result["max_objects_per_event"] = conn.execute(
            "SELECT COALESCE(MAX(n), 0) FROM ("
            " SELECT COUNT(*) n FROM event_observations eo"
            " JOIN observations o ON o.observation_id=eo.observation_id"
            " WHERE o.kind='object' GROUP BY eo.event_id)").fetchone()[0]
        conn.close()
    except sqlite3.Error as exc:
        result["db_error"] = type(exc).__name__
    # 四层判定：不汇总成单一数字。
    result["layers"] = {
        "L1_objects": result.get("objects", 0) > 0,
        "L2_relations": result.get("evidence", {}).get("crop", 0) > 0,
        "L3_understanding": result.get("descriptions", 0) > 0,
        "L4_fusion": result.get("fused", 0) > 0,
    }
    result["db"] = str(db)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="UCF 全量四层验收")
    parser.add_argument("--videos", default="D:/UCF/videos")
    parser.add_argument("--model", required=True)
    parser.add_argument("--work", default=None)
    parser.add_argument("--seconds", type=float, default=180.0)
    parser.add_argument("--evidence-seconds", type=float, default=30.0)
    parser.add_argument("--limit-videos", type=int, default=0)
    parser.add_argument("--skip-videos", type=int, default=0,
                        help="跳过前 N 个视频（分段重测用）")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    work = Path(args.work) if args.work else Path(
        tempfile.mkdtemp(prefix="scam-ucfbatch-"))
    videos = sorted(Path(args.videos).glob("*.mp4"))
    # 支持分段跑：整批一次跑太久容易被中断，分段后每段独立落盘。
    if args.skip_videos:
        videos = videos[args.skip_videos:]
    if args.limit_videos:
        videos = videos[:args.limit_videos]
    reports = []
    for video in videos:
        print("[ucf] " + video.name, flush=True)
        entry = {"video": video.name}
        try:
            up = work / video.stem / (video.stem + "_up.mp4")
            up.parent.mkdir(parents=True, exist_ok=True)
            _path, original, target = _upscale(video, up)
            entry["upscaled"] = {"original": list(original),
                                 "target": list(target)}
            evidence_json = work / video.stem / "abc.json"
            report, why = _make_evidence(up, evidence_json, args.model,
                                         args.evidence_seconds)
            if report is None:
                entry["evidence_error"] = str(why)[:200]
                entry["layers"] = {}
                reports.append(entry)
                continue
            entry["evidence_ok"] = True
            chain = _run_chain(up, evidence_json, args.model,
                               work / video.stem / "chain", args.seconds)
            entry.update(chain)
        except Exception as exc:  # noqa: BLE001
            entry["error"] = type(exc).__name__ + ":" + str(exc)[:160]
        reports.append(entry)
        print("   " + json.dumps(entry.get("layers", {}),
                                 ensure_ascii=False), flush=True)
    covered = {name: sum(1 for r in reports
                         if r.get("layers", {}).get(name))
               for name in ("L1_objects", "L2_relations",
                            "L3_understanding", "L4_fusion")}
    summary = {"schema": "scam.ucf-batch/v1", "videos": reports,
               "layer_coverage": covered, "total_videos": len(reports),
               "work": str(work)}
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(json.dumps(covered, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
