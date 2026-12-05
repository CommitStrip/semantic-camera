"""baseline_compare.py —— 全景基线 vs 候选增强的同素材对照（设计 §9）。

只做测量与报告，不改产品默认行为：
- 基线：VUS 变化观察 → 事件 → 证据 → 一次全景理解；
- 候选：额外启用检测/规则（若配置提供），比较事件数、证据数、
  描述数与各阶段耗时；
- 分别报告 变化→记录、变化→首次理解、通知送达，不合并为单一“实时”。

不连接真实摄像头：输入必须是本地视频文件或合成视频。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _synthetic_video(path, frames=40, size=(160, 120)):
    import cv2
    import numpy as np
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"),
                             10, size)
    width, height = size
    for index in range(frames):
        frame = np.zeros((height, width, 3), dtype=np.uint8)
        if index % 2 == 0:
            frame[:, : width // 2] = 255
        writer.write(frame)
    writer.release()


def _write_config(path, video, *, detector_engine="none", zones=None,
                  model_path=None):
    detector = {"engine": detector_engine}
    if detector_engine == "onnx":
        # 配置校验 fail-closed：声明 onnx 必须同时给模型路径与类别。
        detector.update({"model": str(model_path or ""),
                         "classes": ["person"], "conf": 0.4})
    payload = {
        "version": "0.3",
        "cameras": [{
            "id": "baseline-cam", "enabled": True,
            "source": str(video), "source_kind": "file",
            "detector": detector,
            "zones": zones or [],
        }],
    }
    Path(path).write_text(json.dumps(payload, ensure_ascii=False),
                          encoding="utf-8")


def _counts(db_path):
    if not os.path.isfile(db_path):
        return {}
    conn = sqlite3.connect(db_path)
    try:
        return {table: conn.execute(
            "SELECT COUNT(*) FROM " + table).fetchone()[0]
            for table in ("events", "observations", "evidence",
                          "description_versions", "notifications",
                          "rule_decisions")}
    finally:
        conn.close()


def _run_case(name, video, *, seconds, detector_engine="none", zones=None,
              env_extra=None, model_path=None, l3_model_path=None,
              enhancement_evidence=None, enhancement_video=None):
    work = Path(tempfile.mkdtemp(prefix="scam-baseline-%s-" % name))
    config = work / "venue.json"
    db = work / "events.db"
    _write_config(config, video, detector_engine=detector_engine, zones=zones,
                  model_path=model_path)
    if l3_model_path or enhancement_evidence:
        payload = json.loads(Path(config).read_text(encoding="utf-8"))
        if l3_model_path:
            payload["l3"] = {"enabled": True, "provider": "local",
                             "model_path": str(l3_model_path)}
        if enhancement_evidence:
            payload["enhancement"] = {
                "enabled": True, "evidence": str(enhancement_evidence),
                "baseline_video": str(enhancement_video or video)}
        Path(config).write_text(json.dumps(payload, ensure_ascii=False),
                                encoding="utf-8")
    env = dict(os.environ)
    env.update(env_extra or {})
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    started = time.time()
    proc = subprocess.run(
        [sys.executable, "-m", "scam.win11_convergence",
         "--config", str(config), "--db", str(db),
         "--no-workbench", "--seconds", str(seconds)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env)
    elapsed = round(time.time() - started, 2)
    return {
        "case": name,
        "exit": proc.returncode,
        "wall_s": elapsed,
        "counts": _counts(str(db)),
        "stdout_tail": (proc.stdout or "")[-600:],
        "stderr_tail": (proc.stderr or "")[-600:],
        "work_dir": str(work),
        "db": str(db),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="全景基线与候选增强对照")
    parser.add_argument("--video", default=None,
                        help="本地视频；省略则生成合成视频")
    parser.add_argument("--seconds", type=float, default=12.0)
    parser.add_argument("--json-out", default=None)
    parser.add_argument("--model", default=None,
                        help="检测模型；省略用 models/person-detector.onnx")
    parser.add_argument("--l3-model", default=None,
                        help="理解模型目录；给出才跑 C 组，缺失如实标注")
    args = parser.parse_args(argv)

    work = Path(tempfile.mkdtemp(prefix="scam-baseline-"))
    video = Path(args.video) if args.video else work / "synthetic.mp4"
    if not args.video:
        _synthetic_video(video)
    if not video.is_file():
        print(json.dumps({"ok": False, "reason": "video_missing"}))
        return 2

    baseline = _run_case("baseline", video, seconds=args.seconds)
    default_model = Path(__file__).resolve().parents[1] / "models" / "person-detector.onnx"
    candidate_model = Path(args.model) if args.model else default_model
    if candidate_model.is_file():
        candidate = _run_case("candidate_detection", video,
                              seconds=args.seconds, detector_engine="onnx",
                              model_path=candidate_model)
    else:
        candidate = {"case": "candidate_detection", "exit": 1,
                     "counts": {}, "produced_events": False,
                     "failure": "detector_model_missing",
                     "model": str(candidate_model)}
    # C 组：在检测基础上再加真实理解模型（有模型才跑）。
    understood = None
    l3_model = Path(args.l3_model) if args.l3_model else None
    if l3_model is not None and l3_model.exists() and candidate.get("exit") == 0:
        understood = _run_case("candidate_understanding", video,
                               seconds=args.seconds, detector_engine="onnx",
                               model_path=candidate_model,
                               l3_model_path=l3_model)
    for case in (baseline, candidate):
        # 空跑不是成功：必须有事件库且至少一条事件，否则如实判失败。
        case["produced_events"] = bool(case["counts"].get("events"))
        if case["exit"] == 0 and not case["produced_events"]:
            case["exit"] = 1
            case["failure"] = "no_events_produced"
    if understood is not None:
        understood["produced_events"] = bool(understood["counts"].get("events"))
        if understood["exit"] == 0 and not understood["produced_events"]:
            understood["exit"] = 1
            understood["failure"] = "no_events_produced"
    report = {
        "schema": "scam.baseline-compare/v1",
        "video": str(video),
        "seconds": args.seconds,
        "baseline": baseline,
        "candidate": candidate,
        "candidate_understanding": understood,
        "note": ("A=全景基线；B=加检测；C=再加真实理解模型（需 --l3-model）。"
                 "空跑判失败；模型缺失如实标注，不假装跑过。"),
        "ok": (baseline["exit"] == 0 and candidate["exit"] == 0
               and baseline["produced_events"]
               and candidate["produced_events"]
               and (understood is None or understood["exit"] == 0)),
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
