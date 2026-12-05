"""soak_ucf.py —— UCF 真实场景批量验收（设计 P5）。

用途：用 D:/UCF 的真实监控视频跑完整链路，检验四层是否真正贯通。

关键处理：
- UCF 视频是 320×240，低于理解门槛（640×360）。**不做静默丢弃**，
  而是先按 2× 放大到 640×480 再送模型，并在报告中如实标注
  「素材已放大」——放大不改变语义，但必须让读者知道原始分辨率。
- 逐视频统计：事件数、描述数、裁图数、增强数、失败数、耗时。

纪律：不伪造“全链路贯通”；哪一层没触发就如实写没触发。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _ensure_path():
    root = str(REPO)
    if root not in sys.path:
        sys.path.insert(0, root)


def _upscale_video(src, dst, *, factor=2):
    """把视频放大到理解门槛以上；返回 (路径, 原始尺寸, 输出尺寸)。"""
    import cv2
    capture = cv2.VideoCapture(str(src))
    fps = capture.get(cv2.CAP_PROP_FPS) or 30.0
    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
    target = (width * factor, height * factor)
    writer = cv2.VideoWriter(str(dst), cv2.VideoWriter_fourcc(*"mp4v"),
                             fps, target)
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        writer.write(cv2.resize(frame, target,
                                interpolation=cv2.INTER_CUBIC))
    writer.release()
    capture.release()
    return str(dst), (width, height), target


def run_one(video_path, *, work_dir, model_path, seconds=None,
            upscale_to=None, detector_model="models/person-detector.onnx",
            evidence_path=None):
    _ensure_path()
    from scam.win11_convergence import build_runtime

    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    source = str(video_path)
    upscaled_note = None
    if upscale_to:
        out = work / (Path(video_path).stem + "_up.mp4")
        source, original, target = _upscale_video(video_path, out)
        upscaled_note = {"original": list(original), "target": list(target),
                         "reason": "below_understanding_min_pixels"}
    if evidence_path is None:
        raise ValueError("evidence_path_required: 增强层需合法对照证据")
    venue = {
        "version": "0.3",
        "cameras": [{"id": "ucf", "enabled": True, "source": source,
                     "source_kind": "file",
                     "detector": {"engine": "onnx", "model": detector_model,
                                  "conf": 0.35},
                     "zones": []}],
        "l3": {"enabled": True, "provider": "local",
               "model_path": str(model_path)},
        "l2": {"enabled": True, "backend": "relsgg", "device": "cpu",
               "vocabulary": ["beside", "above", "looking at", "holding",
                              "near"],
               "vocabulary_id": "relsgg", "min_pair_confidence": 0.0},
        # 增强层必须显式启用且通过证据门禁（设计如此，防止无证据开启）。
        # 门禁要求证据里的视频路径与**实际运行视频**完全一致（含 SHA-256），
        # 因此这里传 source（放大后的视频），而不是原始路径。
        "enhancement": {"enabled": True, "evidence": str(evidence_path),
                        "baseline_video": source},
    }
    db = work / "events.db"
    started = time.time()
    runtime = build_runtime(venue, [venue["cameras"][0]], event_db=str(db),
                            quiesce_s=3.0)
    runtime.start()
    limit = seconds if seconds is not None else 240
    deadline = time.time() + limit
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
    import sqlite3
    counts = {}
    descriptions = []
    evidence = {}
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        for table in ("events", "description_versions", "evidence",
                      "observations"):
            counts[table] = conn.execute(
                "SELECT COUNT(*) FROM " + table).fetchone()[0]
        for row in conn.execute(
                "SELECT kind, COUNT(*) n FROM evidence GROUP BY kind"):
            evidence[row["kind"]] = row["n"]
        for row in conn.execute(
                "SELECT source, text FROM description_versions"
                " ORDER BY t_created LIMIT 6"):
            descriptions.append({"source": row["source"],
                                 "text": (row["text"] or "")[:200]})
        conn.close()
    except sqlite3.Error:
        pass
    return {
        "video": Path(video_path).name,
        "upscaled": upscaled_note,
        "elapsed_s": elapsed,
        "counts": counts,
        "evidence_by_kind": evidence,
        "descriptions": descriptions,
        "worker": runtime.understanding.status(),
        "threads_alive_after_stop": alive,
        "db": str(db),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="UCF 真实场景批量验收")
    parser.add_argument("--videos", default="D:/UCF/videos")
    parser.add_argument("--model", required=True, help="理解模型目录")
    parser.add_argument("--work", default=None)
    parser.add_argument("--seconds", type=float, default=240.0)
    parser.add_argument("--upscale", type=int, default=2)
    parser.add_argument("--limit-videos", type=int, default=0)
    parser.add_argument("--evidence", required=True,
                        help="增强层对照证据 JSON（需通过门禁）")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    import tempfile
    work = Path(args.work) if args.work else Path(
        tempfile.mkdtemp(prefix="scam-ucf-"))
    videos = sorted(Path(args.videos).glob("*.mp4"))
    if args.limit_videos:
        videos = videos[:args.limit_videos]
    reports = []
    for video in videos:
        print("[ucf] 处理 " + video.name, flush=True)
        try:
            reports.append(run_one(
                video, work_dir=work / video.stem, model_path=args.model,
                seconds=args.seconds,
                upscale_to=args.upscale or None,
                evidence_path=args.evidence))
        except Exception as exc:  # noqa: BLE001
            reports.append({"video": video.name,
                            "error": type(exc).__name__ + ":" + str(exc)[:120]})
    summary = {"schema": "scam.ucf-acceptance/v1", "videos": reports,
               "work": str(work)}
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
