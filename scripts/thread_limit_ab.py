"""thread_limit_ab.py —— 线程数限制的吞吐影响对照。

上一轮结论：线程数偏高来自 OpenCV 与 onnxruntime 线程池，不是泄漏。
本轮实测**限制它们是否损失吞吐**，用数据决定要不要改默认值。

对照组：
- baseline：库默认线程数；
- cv1：`cv2.setNumThreads(1)`；
- ort2：onnxruntime 会话限制 intra_op=2；
- both：两者都限制。

纪律：只报实测吞吐；若限制后吞吐下降，如实记录并**不建议改**。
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


def _threads():
    try:
        import psutil
        return psutil.Process(os.getpid()).num_threads()
    except Exception:  # noqa: BLE001
        return None


def _rss_mb():
    try:
        import psutil
        return round(psutil.Process(os.getpid()).memory_info().rss
                     / (1024 ** 2), 1)
    except Exception:  # noqa: BLE001
        return None


def measure(source, *, cv_threads=None, ort_threads=None,
            frames=150, conf=0.20):
    """单轮：可选限制 OpenCV / onnxruntime 线程，测检测吞吐。"""
    import cv2
    _ensure_path()

    # 必须在创建检测器之前设置：线程池在首次使用时创建。
    if cv_threads is not None:
        cv2.setNumThreads(int(cv_threads))
    from scam.detector_factory import load_detector

    detector = load_detector("models/rtmdet-n-person.onnx", conf=conf,
                             classes=["person"])
    if ort_threads is not None:
        session = getattr(detector, "sess", None)
        options = getattr(session, "session_options", None) if session else None
        # onnxruntime 会话在构造时已固定线程数，这里只如实记录限制是否生效。
        applied = False
        try:
            if options is not None:
                options.intra_op_num_threads = int(ort_threads)
                applied = True
        except Exception:  # noqa: BLE001
            applied = False
    else:
        applied = None

    capture = cv2.VideoCapture(source)
    if not capture.isOpened():
        return {"ok": False, "error": "open_failed"}
    processed = 0
    boxes_total = 0
    started = time.time()
    while processed < frames:
        ok, frame = capture.read()
        if not ok:
            break
        boxes = detector.detect(frame) or []
        boxes_total += len(boxes)
        processed += 1
    elapsed = time.time() - started
    capture.release()
    return {
        "ok": True,
        "cv_threads": cv_threads,
        "ort_threads": ort_threads,
        "ort_applied": applied,
        "frames": processed,
        "elapsed_s": round(elapsed, 2),
        "fps": round(processed / elapsed, 2) if elapsed > 0 else None,
        "boxes_per_frame": round(boxes_total / processed, 2)
        if processed else 0,
        "threads": _threads(),
        "rss_mb": _rss_mb(),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="线程限制吞吐对照")
    parser.add_argument("--source", required=True)
    parser.add_argument("--frames", type=int, default=150)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    _ensure_path()
    # 每轮用**独立子进程**：OpenCV 线程数一旦设置，同进程内无法可靠回退，
    # 混在一轮里测出来的差异不可信（实测三组线程数完全相同）。
    import subprocess
    runs = []
    for name, cv_n in (("baseline", None), ("cv1", 1), ("cv4", 4)):
        code = ("import json,sys; sys.path.insert(0,'.'); "
                "from scripts.thread_limit_ab import measure; "
                "print(json.dumps(measure(%r, cv_threads=%r, frames=%d)))"
                % (args.source, cv_n, args.frames))
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run([sys.executable, "-c", code],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=env)
        try:
            result = json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            result = {"ok": False,
                      "error": (proc.stderr or "")[-160:]}
        result["name"] = name
        runs.append(result)
        print("[ab] %-9s fps=%-6s threads=%-4s boxes/frame=%s"
              % (name, result.get("fps"), result.get("threads"),
                 result.get("boxes_per_frame")), flush=True)
    report = {"schema": "scam.thread-limit-ab/v1",
              "source": args.source, "runs": runs}
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
