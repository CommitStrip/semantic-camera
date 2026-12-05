"""thread_audit.py —— 线程构成审计。

多路基准里 4 路出现 293 个线程（每路约 65–70 个），需要查清：

- 这些线程从哪来（哪个组件、什么命名前缀）；
- 是否随路数线性增长（合理）还是超线性（泄漏）；
- 停止后是否全部退出。

纪律：只报实测的线程名与数量，不推测。
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _ensure_path():
    root = str(REPO)
    if root not in sys.path:
        sys.path.insert(0, root)


def snapshot_threads():
    """当前线程名分组计数。"""
    counts = collections.Counter()
    for thread in threading.enumerate():
        name = thread.name or "<unnamed>"
        # 去掉尾部数字，便于按组件归组。
        base = name.rstrip("0123456789_").strip() or name
        counts[base] += 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def run(sources, *, seconds=30.0, conf=0.20, with_l3=False,
        model_path=None):
    _ensure_path()
    from scam.win11_convergence import build_runtime

    work = Path(tempfile.mkdtemp(prefix="scam-threads-"))
    cameras = [{
        "id": "cam%d" % index, "enabled": True, "source": str(source),
        "source_kind": "rtsp" if str(source).startswith("rtsp") else "file",
        "detector": {"engine": "onnx",
                     "model": "models/person-detector.onnx", "conf": conf},
        "zones": [],
    } for index, source in enumerate(sources)]
    venue = {"version": "0.3", "cameras": cameras,
             "l3": ({"enabled": True, "provider": "local",
                     "model_path": str(model_path)} if with_l3 and model_path
                    else {"enabled": False})}
    before = snapshot_threads()
    runtime = build_runtime(venue, cameras, event_db=str(work / "e.db"),
                            quiesce_s=2.0)
    runtime.start()
    time.sleep(seconds)
    during = snapshot_threads()
    alive = runtime.stop()
    time.sleep(2.0)
    after = snapshot_threads()
    return {
        "cameras": len(sources),
        "seconds": seconds,
        "with_l3": with_l3,
        "before": before,
        "during": during,
        "after": after,
        "total_before": sum(before.values()),
        "total_during": sum(during.values()),
        "total_after": sum(after.values()),
        "threads_alive_after_stop": alive,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="线程构成审计")
    parser.add_argument("--source", action="append", required=True)
    parser.add_argument("--seconds", type=float, default=30.0)
    parser.add_argument("--model", default=None)
    parser.add_argument("--with-l3", action="store_true")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    report = run(args.source, seconds=args.seconds, with_l3=args.with_l3,
                 model_path=args.model)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print("[threads] cameras=%s l3=%s total %s -> %s -> %s"
          % (report["cameras"], report["with_l3"], report["total_before"],
             report["total_during"], report["total_after"]), flush=True)
    print("[threads] during:", flush=True)
    for name, count in list(report["during"].items())[:12]:
        print("   %-40s %s" % (name, count), flush=True)
    print("[threads] alive_after_stop=%s"
          % (report["threads_alive_after_stop"],), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
