"""eval_shanghaitech.py —— 用 ShanghaiTech Campus 数据集评测值守链路。

对每段测试视频跑离线文件分析（门控 → 检测 → 事件 → 证据），把事件、提醒、
对象观察按媒体时间对齐到逐帧异常标注，统计：
- 异常片段召回率、事件精确率、帧级 AUC、首次事件/提醒延迟；
- 正常视频（训练集）每小时事件/提醒数；
- 证据完整性（文件存在且 SHA-256 一致）、吞吐与稳定性。

纪律：本系统是"变化/人员事件发现"，不是异常检测模型；ShanghaiTech 的
"正常"帧里同样有人走动，因此精确率和误报率按原样报告、不做美化。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ANCHOR = 1_800_000_000.0
FPS = 24.0


def _ensure_path():
    root = str(REPO)
    if root not in sys.path:
        sys.path.insert(0, root)


def _venue(model, conf, disable_coreml):
    if disable_coreml:
        os.environ["SCAM_DISABLE_COREML"] = "1"
    return {
        "version": "0.3",
        "cameras": [{
            "id": "sht", "enabled": True, "source": "", "source_kind": "file",
            "grid": {"rows": 18, "cols": 22}, "zones": [],
            "detector": {"engine": "onnx", "model": str(model),
                         "classes": ["person"], "conf": conf},
        }],
        "l3": {"enabled": False},
    }


def run_video(video, work_dir, model, conf=0.4, disable_coreml=False):
    """分析一段视频，返回原始事件/观察/提醒（媒体秒）。"""
    _ensure_path()
    import psutil
    from scam.convergence_cli import analyze_file

    work = Path(work_dir) / Path(video).stem
    work.mkdir(parents=True, exist_ok=True)
    db = work / "events.db"
    if db.exists():
        db.unlink()
    os.environ["LOCALAPPDATA"] = str(work / "appdata")
    proc = psutil.Process()
    cpu0 = proc.cpu_times()
    started = time.monotonic()
    error = None
    result = {}
    try:
        result = analyze_file(_venue(model, conf, disable_coreml), str(video),
                              event_db=str(db), start_time=ANCHOR,
                              merge_gap_s=10.0, quiesce_s=30.0)
    except Exception as exc:  # noqa: BLE001
        error = "%s: %s" % (type(exc).__name__, exc)
    wall = time.monotonic() - started
    cpu1 = proc.cpu_times()
    out = {"video": Path(video).stem, "state": result.get("state"),
           "frames": result.get("frames"), "wall_s": round(wall, 2),
           "cpu_s": round((cpu1.user - cpu0.user) + (cpu1.system - cpu0.system), 2),
           "rss_mb": round(proc.memory_info().rss / 1e6, 1),
           "error": error, "events": [], "observations": [],
           "notifications": [], "evidence": {"total": 0, "missing": 0,
                                             "hash_mismatch": 0}}
    if not db.exists():
        return out
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    for row in conn.execute("SELECT event_id, t_start, t_last, t_end, end_reason,"
                            " observation_count, kinds_seen FROM events"):
        out["events"].append({
            "id": row["event_id"], "start": row["t_start"] - ANCHOR,
            "end": (row["t_end"] or row["t_last"]) - ANCHOR,
            "end_reason": row["end_reason"], "obs": row["observation_count"],
            "kinds": json.loads(row["kinds_seen"] or "[]")})
    for row in conn.execute("SELECT kind, observed_at FROM observations"):
        out["observations"].append([row["kind"], row["observed_at"] - ANCHOR])
    # 静默记录（尚未检出对象）不算提醒；提醒时刻取事件内首个对象观察，
    # 不能用事件开始时间顶替。
    for row in conn.execute(
            "SELECT n.kind, n.t_event, n.payload,"
            " (SELECT MIN(o.observed_at) FROM event_observations eo"
            "  JOIN observations o ON o.observation_id = eo.observation_id"
            "  WHERE eo.event_id = n.event_id AND o.kind = 'object') AS t_obj"
            " FROM notifications n"):
        payload = json.loads(row["payload"] or "{}")
        if payload.get("quiet"):
            continue
        t_alarm = max(row["t_event"] or ANCHOR, row["t_obj"] or ANCHOR)
        out["notifications"].append([row["kind"], t_alarm - ANCHOR])
    cols = {r[1] for r in conn.execute("PRAGMA table_info(evidence)")}
    path_col = "path" if "path" in cols else ("uri" if "uri" in cols else None)
    hash_col = "sha256" if "sha256" in cols else None
    if path_col:
        for row in conn.execute("SELECT * FROM evidence"):
            out["evidence"]["total"] += 1
            raw = row[path_col]
            path = Path(raw) if raw and os.path.isabs(raw) else work / str(raw)
            if not raw or not path.exists():
                out["evidence"]["missing"] += 1
                continue
            if hash_col and row[hash_col]:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                if digest != row[hash_col]:
                    out["evidence"]["hash_mismatch"] += 1
    conn.close()
    return out


def _frame(t):
    """媒体秒 → 帧号；四舍五入，避免大锚点相减的浮点误差落到前一帧。"""
    return int(round(t * FPS))


def _segments(mask):
    segs, start = [], None
    for i, v in enumerate(mask):
        if v and start is None:
            start = i
        elif not v and start is not None:
            segs.append((start, i - 1))
            start = None
    if start is not None:
        segs.append((start, len(mask) - 1))
    return segs


def _auc(scores, labels):
    pairs = sorted(zip(scores, labels))
    pos = sum(labels)
    neg = len(labels) - pos
    if not pos or not neg:
        return None
    rank, i, total = 0.0, 0, 0.0
    while i < len(pairs):
        j = i
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            j += 1
        avg = (i + j + 1) / 2.0
        total += avg * sum(1 for k in range(i, j) if pairs[k][1])
        i = j
    return (total - pos * (pos + 1) / 2.0) / (pos * neg)


def score_test(raw, mask):
    import numpy as np
    n = len(mask)
    active = np.zeros(n, dtype=bool)
    for ev in raw["events"]:
        a = max(0, _frame(ev["start"]))
        b = min(n - 1, _frame(ev["end"]))
        active[a:b + 1] = True
    obj = np.zeros(n)
    for kind, t in raw["observations"]:
        i = _frame(t)
        if 0 <= i < n:
            obj[i] += 2.0 if kind == "object" else 1.0
    kernel = np.ones(int(FPS)) / FPS
    score = np.convolve(obj, kernel, mode="same") + active * 0.5
    segs = _segments(mask)
    covered, lat_event, lat_alarm = 0, [], []
    alarms = sorted(t for k, t in raw["notifications"] if k == "initial_fact")
    for a, b in segs:
        if active[a:b + 1].any():
            covered += 1
            first = next(i for i in range(a, b + 1) if active[i])
            lat_event.append((first - a) / FPS)
            inside = [t * FPS for t in alarms if a <= t * FPS <= b]
            before = [t for t in alarms if t * FPS < a]
            if before and active[a]:
                lat_alarm.append(0.0)
            elif inside:
                lat_alarm.append((min(inside) - a) / FPS)
    ev_hit = 0
    for ev in raw["events"]:
        a = max(0, _frame(ev["start"]))
        b = min(n - 1, _frame(ev["end"]))
        if b >= a and mask[a:b + 1].any():
            ev_hit += 1
    return {"segments": len(segs), "covered": covered,
            "events": len(raw["events"]), "events_on_anomaly": ev_hit,
            "lat_event": lat_event, "lat_alarm": lat_alarm,
            "frame_scores": score.tolist(), "labels": mask.astype(int).tolist(),
            "event_frames": int(active.sum()), "anomaly_frames": int(mask.sum()),
            "tp_frames": int((active & mask.astype(bool)).sum())}


def _pct(values, q):
    if not values:
        return None
    values = sorted(values)
    return round(values[min(len(values) - 1, int(q * (len(values) - 1) + 0.5))], 2)


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--dataset", default="/Users/devin/datasets/shanghaitech")
    p.add_argument("--work", default="/Users/devin/datasets/shanghaitech/eval")
    p.add_argument("--model", default=str(REPO / "models/rtmdet-n-person.onnx"))
    p.add_argument("--split", choices=("test", "train"), default="test")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--conf", type=float, default=0.4)
    p.add_argument("--cpu", action="store_true", help="禁用 CoreML")
    p.add_argument("--out", required=True)
    args = p.parse_args(argv)
    import numpy as np

    root = Path(args.dataset)
    if args.split == "test":
        videos = sorted((root / "mp4/test").glob("*.mp4"))
    else:
        videos = sorted((root / "shanghaitech/training/videos").glob("*.avi"))
    if args.limit:
        videos = videos[:args.limit]
    if not videos:
        raise SystemExit("未找到视频：检查 --dataset 路径与目录布局")
    if not Path(args.model).is_file():
        raise SystemExit("检测模型不存在：%s（先运行 scripts/fetch_models.py）"
                         % (args.model,))
    try:
        import onnxruntime
        onnxruntime.InferenceSession(args.model,
                                     providers=["CPUExecutionProvider"])
    except Exception as exc:  # noqa: BLE001
        raise SystemExit("检测模型无法加载：%s" % (exc,))
    work = Path(args.work) / ("%s-%s" % (args.split, "cpu" if args.cpu else "auto"))
    raws = []
    t0 = time.monotonic()
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        futs = {pool.submit(run_video, v, work, args.model, args.conf, args.cpu): v
                for v in videos}
        for i, fut in enumerate(as_completed(futs), 1):
            try:
                raw = fut.result()
            except Exception as exc:  # noqa: BLE001
                raw = {"video": futs[fut].stem, "error": repr(exc), "events": [],
                       "observations": [], "notifications": [], "frames": 0,
                       "wall_s": 0, "cpu_s": 0, "evidence": {"total": 0,
                       "missing": 0, "hash_mismatch": 0}}
            raws.append(raw)
            print("[%d/%d] %s state=%s frames=%s events=%d err=%s" % (
                i, len(videos), raw["video"], raw.get("state"), raw.get("frames"),
                len(raw["events"]), raw.get("error")), flush=True)
    total_wall = time.monotonic() - t0
    raws.sort(key=lambda r: r["video"])
    summary = {"split": args.split, "provider": "cpu" if args.cpu else "auto",
               "videos": len(raws), "wall_s": round(total_wall, 1),
               "failed": [r["video"] for r in raws if r.get("error")
                          or r.get("state") != "completed"]}
    frames = sum(int(r.get("frames") or 0) for r in raws)
    summary["frames"] = frames
    summary["fps_per_worker"] = round(frames / max(1e-6, sum(r["wall_s"] for r in raws)), 1)
    summary["cpu_s_per_frame_ms"] = round(1000 * sum(r["cpu_s"] for r in raws) / max(1, frames), 2)
    summary["evidence"] = {k: sum(r["evidence"][k] for r in raws)
                           for k in ("total", "missing", "hash_mismatch")}
    summary["events"] = sum(len(r["events"]) for r in raws)
    summary["alarms"] = sum(1 for r in raws for n in r["notifications"]
                            if n[0] == "initial_fact")
    per_video = []
    if args.split == "test":
        scores, labels = [], []
        agg = {"segments": 0, "covered": 0, "events": 0, "events_on_anomaly": 0,
               "event_frames": 0, "anomaly_frames": 0, "tp_frames": 0}
        lat_e, lat_a = [], []
        for r in raws:
            # 分析失败的视频不参与评分（单独列在 failed 里），否则会被算成漏检。
            if r["video"] in summary["failed"]:
                continue
            mask = np.load(root / "shanghaitech/testing/test_frame_mask"
                           / (r["video"] + ".npy"))
            s = score_test(r, mask)
            scores += s.pop("frame_scores")
            labels += s.pop("labels")
            for k in agg:
                agg[k] += s[k]
            lat_e += s["lat_event"]
            lat_a += s["lat_alarm"]
            per_video.append({"video": r["video"], **{k: s[k] for k in agg},
                              "wall_s": r["wall_s"], "error": r.get("error")})
        summary.update({
            "segment_recall": round(agg["covered"] / max(1, agg["segments"]), 3),
            "event_precision": round(agg["events_on_anomaly"] / max(1, agg["events"]), 3),
            "frame_recall": round(agg["tp_frames"] / max(1, agg["anomaly_frames"]), 3),
            "frame_precision": round(agg["tp_frames"] / max(1, agg["event_frames"]), 3),
            "frame_auc": round(_auc(scores, labels) or 0.0, 3),
            "event_latency_s": {"p50": _pct(lat_e, .5), "p95": _pct(lat_e, .95)},
            "alarm_latency_s": {"p50": _pct(lat_a, .5), "p95": _pct(lat_a, .95),
                                "n": len(lat_a)},
            **agg})
    else:
        hours = frames / FPS / 3600.0
        summary["hours"] = round(hours, 3)
        summary["events_per_hour"] = round(summary["events"] / max(1e-6, hours), 1)
        summary["alarms_per_hour"] = round(summary["alarms"] / max(1e-6, hours), 1)
        per_video = [{"video": r["video"], "events": len(r["events"]),
                      "frames": r.get("frames"), "error": r.get("error")} for r in raws]
    Path(args.out).write_text(json.dumps({"summary": summary, "videos": per_video},
                                         ensure_ascii=False, indent=1))
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
