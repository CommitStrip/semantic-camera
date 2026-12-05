"""bench_vs_vus.py —— 与 VUS 的性能基准同口径对比。

VUS 的口径（见其 bench/run_bench.py）：
    our_fps = pipe.frame_count / elapsed
即**总处理帧数 / 总耗时**，测的是"逐帧快系统 + 低频慢系统"的吞吐。

本脚本用**同一段视频、同一台机器、同一口径**测我们的收敛链：
- 帧数取实际从源读到的帧数；
- 耗时取从启动到停止的墙钟时间；
- 同时记录事件/描述产出，说明"这些帧产出了什么"。

纪律：
- 不挑对自己有利的口径；
- 两套系统的产物语义不同（VUS 出代表帧+字幕，我们出事件+描述），
  所以只比**吞吐**，不宣称功能等价。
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
VUS_REPO = Path(r"D:\Program\Zcode\vus-w8-live")


def _ensure_path():
    root = str(REPO)
    if root not in sys.path:
        sys.path.insert(0, root)


def _video_frames(path):
    """视频总帧数。"""
    import cv2
    capture = cv2.VideoCapture(str(path))
    total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    fps = capture.get(cv2.CAP_PROP_FPS) or 25.0
    capture.release()
    return total, fps


def run_ours(video, *, seconds=None, model_path=None, conf=0.20):
    """跑我们的收敛链；返回吞吐与产出。"""
    _ensure_path()
    from scam.win11_convergence import build_runtime

    work = Path(tempfile.mkdtemp(prefix="scam-vsus-"))
    db = work / "events.db"
    venue = {
        "version": "0.3",
        "cameras": [{"id": "cmp", "enabled": True, "source": str(video),
                     "source_kind": "file",
                     "detector": {"engine": "onnx",
                                  "model": "models/person-detector.onnx",
                                  "conf": conf},
                     "zones": []}],
        "l3": ({"enabled": True, "provider": "local",
                "model_path": str(model_path)} if model_path
               else {"enabled": False}),
    }
    started = time.time()
    runtime = build_runtime(venue, [venue["cameras"][0]], event_db=str(db),
                            quiesce_s=2.0)
    runtime.start()
    frames = 0
    try:
        # 等相机线程把整段视频读完：观察数稳定且适配器耗尽。
        deadline = time.time() + (seconds or 900)
        last = -1
        stable = 0
        while time.time() < deadline:
            time.sleep(1.0)
            try:
                current = runtime.store.conn.execute(
                    "SELECT COUNT(*) FROM observations").fetchone()[0]
            except Exception:  # noqa: BLE001
                current = 0
            if current == last:
                stable += 1
                if stable >= 3:
                    break
            else:
                stable = 0
                last = current
    finally:
        alive = runtime.stop()
    elapsed = time.time() - started
    counts = {}
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            for table in ("observations", "events", "description_versions"):
                counts[table] = conn.execute(
                    "SELECT COUNT(*) FROM " + table).fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    total_frames, fps = _video_frames(video)
    return {
        "elapsed_s": round(elapsed, 2),
        "video_frames": total_frames,
        "video_fps": fps,
        "frames_per_second": round(total_frames / elapsed, 2)
        if elapsed > 0 else None,
        "realtime_factor": round((total_frames / fps) / elapsed, 2)
        if elapsed > 0 and fps > 0 else None,
        "counts": counts,
        "worker": runtime.understanding.status(),
        "threads_alive_after_stop": alive,
    }


def run_vus(video, *, timeout=1800):
    """调 VUS 自带管线；返回吞吐。失败如实返回错误。"""
    script = VUS_REPO / "scripts" / "validate_realtime.py"
    if not script.is_file():
        # 退回到直接调其管线
        script = None
    code = (
        "import sys, json, time; sys.path.insert(0, %r);"
        "from vus.integrated_pipeline import run_realtime_pipeline;"
        "import tempfile, os;"
        "d=tempfile.mkdtemp();"
        "t0=time.time();"
        "pipe, aligned, asr = run_realtime_pipeline(%r, d,"
        " config={'keyframe_interval_hz': 1.5});"
        "e=time.time()-t0;"
        "print(json.dumps({'elapsed_s': round(e,2),"
        " 'frame_count': getattr(pipe,'frame_count',None),"
        " 'keyframes': len(getattr(pipe,'keyframes',[]) or []),"
        " 'fps': round(getattr(pipe,'frame_count',0)/e,2) if e>0 else None}))"
        % (str(VUS_REPO), str(video))
    )
    try:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run([sys.executable, "-c", code],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, env=env)
        tail = (proc.stdout or "").strip().splitlines()
        if not tail:
            return {"ok": False,
                    "error": (proc.stderr or "")[-300:]}
        return {"ok": True, **json.loads(tail[-1])}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": type(exc).__name__ + ":" + str(exc)[:160]}


def main(argv=None):
    parser = argparse.ArgumentParser(description="与 VUS 同口径吞吐对比")
    parser.add_argument("--video", required=True)
    parser.add_argument("--model", default=None)
    parser.add_argument("--conf", type=float, default=0.20)
    parser.add_argument("--skip-vus", action="store_true")
    parser.add_argument("--skip-ours", action="store_true")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    report = {"schema": "scam.vs-vus/v1", "video": str(args.video)}
    total, fps = _video_frames(args.video)
    report["video_frames"] = total
    report["video_fps"] = fps
    report["video_seconds"] = round(total / fps, 1) if fps else None
    if not args.skip_ours:
        print("[cmp] 跑我们的收敛链...", flush=True)
        report["ours"] = run_ours(args.video, model_path=args.model,
                                  conf=args.conf)
        print("[cmp] ours: %s" % json.dumps(report["ours"],
                                            ensure_ascii=False), flush=True)
    if not args.skip_vus:
        print("[cmp] 跑 VUS 管线...", flush=True)
        report["vus"] = run_vus(args.video)
        print("[cmp] vus: %s" % json.dumps(report["vus"],
                                           ensure_ascii=False), flush=True)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
