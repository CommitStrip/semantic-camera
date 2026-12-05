"""soak_vlm.py —— 带真实理解模型的长稳浸泡（设计 P5）。

与 soak.py 的区别：**启用真实 VLM**，检验模型推理路径的长期稳定性。

关注点（模型路径特有）：
- 进程 RSS 是否随事件数单调增长（transformers/torch 缓存泄漏）；
- 每次推理后线程数是否增长（推理线程池泄漏）；
- 理解失败率是否随时间上升（显存/内存压力）；
- 推理耗时是否随运行时长劣化。

纪律：不连接真实摄像头时用文件源，事件可控可复现。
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


def _rss_mb():
    try:
        import psutil
        return round(psutil.Process(os.getpid()).memory_info().rss
                     / (1024 * 1024), 1)
    except Exception:  # noqa: BLE001
        return None


def _counts(db_path):
    import sqlite3
    if not os.path.isfile(str(db_path)):
        return {}
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            return {t: conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                    for t in ("events", "description_versions", "evidence")}
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def run_vlm_soak(*, model_path, work_dir=None, seconds=600.0, sample_s=60.0):
    _ensure_path()
    import tempfile
    import threading
    import numpy as np

    from scam.p3_pipeline import EnhancementPipeline, L4Result
    from scam.win11_convergence import ConvergenceRuntime
    from scam.win11_l3_backend import LocalTransformersL3Backend

    # 模型目录不存在必须立刻失败：否则会“跑完”但一次推理都没发生，
    # 报告看起来正常（0 失败），实际什么都没验证。
    if not model_path or not Path(str(model_path)).is_dir():
        raise ValueError("model_path_missing: " + str(model_path))
    work = Path(work_dir) if work_dir else Path(
        tempfile.mkdtemp(prefix="scam-vlmsoak-"))
    work.mkdir(parents=True, exist_ok=True)
    video = work / "src.mp4"

    # 长素材：多段变化，保证事件持续产生。
    import cv2
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"),
                             10, (640, 360))
    for index in range(3600):
        frame = np.zeros((360, 640, 3), np.uint8)
        frame[60:300, 100:540] = 100
        if (index // 120) % 2 == 0:
            frame[100:260, 200:320] = 255
        else:
            frame[120:250, 380:470] = 255
        writer.write(frame)
    writer.release()

    provider = LocalTransformersL3Backend(
        model_path=str(model_path), timeout_s=180.0,
        infer_timeout_s=150.0, load_timeout_s=120.0)
    warm = provider.warmup()

    db = work / "events.db"
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": str(video), "source_kind": "file"}],
        event_db=str(db), quiesce_s=1.0, understanding_provider=provider,
        understanding_model_ref="local:soak",
        enhancement=EnhancementPipeline(
            enabled=True,
            l4_fuser=lambda c, r: L4Result(text="合成压测记录")))
    samples = []
    started = time.time()
    runtime.start()
    try:
        while time.time() - started < seconds:
            time.sleep(min(sample_s, max(0.5, seconds -
                                         (time.time() - started))))
            status = runtime.understanding.status()
            samples.append({
                "t_s": round(time.time() - started, 1),
                "rss_mb": _rss_mb(),
                "threads": threading.active_count(),
                "ok": status.get("ok"), "failed": status.get("failed"),
                "dropped": status.get("dropped"),
                "counts": _counts(db)})
    finally:
        alive = runtime.stop()
    rss = [s["rss_mb"] for s in samples if s["rss_mb"] is not None]
    threads = [s["threads"] for s in samples]
    final = _counts(db)
    failed = samples[-1]["failed"] if samples else 0
    return {
        "schema": "scam.vlm-soak/v1",
        "seconds": seconds, "warmup": warm, "samples": samples,
        "rss_start_mb": rss[0] if rss else None,
        "rss_end_mb": rss[-1] if rss else None,
        "rss_growth_mb": round(rss[-1] - rss[0], 1) if len(rss) >= 2 else None,
        "threads_start": threads[0] if threads else None,
        "threads_end": threads[-1] if threads else None,
        "threads_alive_after_stop": alive,
        "final_counts": final,
        "failed_total": failed,
        "db_path": str(db),
        "ok": bool(not alive and final.get("description_versions", 0) >= 1
                   and (failed or 0) == 0),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="带真实理解模型的长稳浸泡")
    parser.add_argument("--model", required=True, help="本地模型目录")
    parser.add_argument("--seconds", type=float, default=600.0)
    parser.add_argument("--sample", type=float, default=60.0)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    report = run_vlm_soak(model_path=args.model, seconds=args.seconds,
                          sample_s=args.sample)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
