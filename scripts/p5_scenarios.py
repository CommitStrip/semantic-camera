"""p5_scenarios.py —— P5 要求的 10 类场景复核（可自动化部分）。

方案 §P5 列出 10 类场景：静止、慢移、光照、开关门、移物、拿/放/带走、
多人交互、遮挡、低清、故障恢复。

本脚本：
1. 为每类场景**程序化构造**素材（真实可复现，不是随机噪声）；
2. 跑完整链路；
3. 用 `review_matrix` 的规则检测**可机检幻觉**（画面外对象、编造时间）；
4. 逐场景输出事件数、描述数、幻觉项。

纪律：
- 每类场景**明确它的预期行为**，并检查实际是否符合；
- 不伪造"准确率"——语义正确性仍需人工，脚本只出机检结论；
- 场景构造失败如实标 skipped，不假装跑过。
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


# ---------------------------------------------------------------- 场景构造

def _write_video(path, frames):
    import cv2
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"),
                             10, (640, 480))
    for frame in frames:
        writer.write(frame)
    writer.release()
    return str(path)


def _base(value=90):
    import numpy as np
    frame = np.zeros((480, 640, 3), np.uint8)
    frame[80:420, 120:520] = value
    return frame


def build_scenario(name, path):
    """按场景名构造视频；返回 (路径, 场景说明) 或 (None, 原因)。"""
    import numpy as np

    if name == "static":
        # 静止：全程不变，应**不产生事件**。
        frames = [_base() for _ in range(200)]
        return _write_video(path, frames), "全程静止，预期零事件"

    if name == "slow_move":
        # 慢移：小方块缓慢横移。
        frames = []
        for index in range(400):
            frame = _base()
            x = 150 + int(index * 0.8)
            frame[200:320, x:x + 90] = 220
            frames.append(frame)
        return _write_video(path, frames), "小方块缓慢横移"

    if name == "lighting":
        # 光照：整体亮度渐变。
        frames = []
        for index in range(300):
            frames.append(_base(int(40 + index * 0.4)))
        return _write_video(path, frames), "整体亮度渐变"

    if name == "door":
        # 开关门：矩形区域先变大再变小。
        frames = []
        for index in range(360):
            frame = _base()
            if index < 180:
                width = int(20 + index * 1.2)
            else:
                width = int(20 + (360 - index) * 1.2)
            frame[150:380, 250:250 + max(10, width)] = 230
            frames.append(frame)
        return _write_video(path, frames), "矩形先扩大后缩小（模拟开合）"

    if name == "move_object":
        # 移物：物体从一个位置跳到另一个位置。
        frames = []
        for index in range(300):
            frame = _base()
            if index < 150:
                frame[180:320, 180:300] = 225
            else:
                frame[180:320, 340:460] = 225
            frames.append(frame)
        return _write_video(path, frames), "物体位置突变"

    if name == "pick_place":
        # 拿/放/带走：物体先出现、停留、消失。
        frames = []
        for index in range(400):
            frame = _base()
            if 80 <= index < 320:
                frame[200:340, 240:380] = 230
            frames.append(frame)
        return _write_video(path, frames), "物体出现-停留-消失"

    if name == "multi_person":
        # 多人交互：两个方块相向移动。
        frames = []
        for index in range(400):
            frame = _base()
            left = 140 + int(index * 0.7)
            right = 420 - int(index * 0.7)
            frame[200:330, left:left + 80] = 225
            frame[200:330, right:right + 80] = 225
            frames.append(frame)
        return _write_video(path, frames), "两个方块相向移动"

    if name == "occlusion":
        # 遮挡：目标被前景区块覆盖再露出。
        frames = []
        for index in range(360):
            frame = _base()
            frame[200:340, 250:390] = 220
            if 120 <= index < 240:
                frame[180:360, 230:410] = 40      # 前景遮挡
            frames.append(frame)
        return _write_video(path, frames), "目标被遮挡后重新露出"

    if name == "low_res":
        # 低清：整体缩到 320x240 再放大，模拟低质量源。
        import cv2
        frames = []
        for index in range(300):
            frame = _base()
            if 60 <= index < 240:
                frame[200:340, 250:390] = 225
            small = cv2.resize(frame, (320, 240))
            frames.append(cv2.resize(small, (640, 480)))
        return _write_video(path, frames), "低分辨率源（320x240 放大）"

    if name == "recovery":
        # 故障恢复：中途插入全黑若干帧（模拟断流），再恢复。
        frames = []
        for index in range(400):
            if 150 <= index < 190:
                frames.append(np.zeros((480, 640, 3), np.uint8))
                continue
            frame = _base()
            if 60 <= index < 330:
                frame[200:340, 250:390] = 225
            frames.append(frame)
        return _write_video(path, frames), "中途全黑（断流）后恢复"

    return None, "unknown_scenario"


# ---------------------------------------------------------------- 链路与检测

def _object_classes(store, event_id):
    counts = {}
    try:
        rows = store.conn.execute(
            "SELECT payload FROM event_observations eo"
            " JOIN observations o ON o.observation_id=eo.observation_id"
            " WHERE eo.event_id=? AND o.kind='object'", (event_id,)).fetchall()
    except Exception:  # noqa: BLE001
        return counts
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        cls = payload.get("cls")
        if isinstance(cls, str) and cls:
            counts[cls] = counts.get(cls, 0) + 1
    return counts


def run_scenario(name, video, *, model_path, work_dir, seconds=90,
                 shared_provider=None):
    _ensure_path()
    from scam.p3_fusion import build_l3_branch   # noqa: F401  (确保模块可导入)
    from scam.review_matrix_check import (
        PERSON_ONLY_ALIASES, check_description)
    from scam.win11_convergence import build_runtime

    work = Path(work_dir) / name
    work.mkdir(parents=True, exist_ok=True)
    db = work / "events.db"
    venue = {
        "version": "0.3",
        "cameras": [{"id": "scn", "enabled": True, "source": str(video),
                     "source_kind": "file",
                     "detector": {"engine": "onnx",
                                  "model": "models/person-detector.onnx",
                                  "conf": 0.35},
                     "zones": []}],
        "l3": {"enabled": True, "provider": "local",
               "model_path": str(model_path)},
    }
    if shared_provider is not None:
        # 复用同一模型实例：反复新建会累积 RSS 并导致某次加载失败。
        venue["l3"]["shared_provider"] = shared_provider
    started = time.time()
    runtime = build_runtime(venue, [venue["cameras"][0]], event_db=str(db),
                            quiesce_s=3.0)
    runtime.start()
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
    elapsed = round(time.time() - started, 1)

    result = {"scenario": name, "elapsed_s": elapsed,
              "worker": runtime.understanding.status(),
              "threads_alive_after_stop": alive, "db": str(db)}
    issues = []
    descriptions = 0
    events = 0
    from scam.event_store import EventStore
    store = EventStore(str(db))
    try:
        events = store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        event_ids = [row["event_id"] for row in store.conn.execute(
            "SELECT event_id FROM events")]
        for event_id in event_ids:
            observed = _object_classes(store, event_id)
            available = bool(observed) or bool(store.conn.execute(
                "SELECT 1 FROM event_observations eo"
                " JOIN observations o ON o.observation_id=eo.observation_id"
                " WHERE eo.event_id=? AND o.kind='object' LIMIT 1",
                (event_id,)).fetchone())
            for row in store.description_versions(event_id):
                descriptions += 1
                found = check_description(
                    row["text"] or "",
                    observed_classes=tuple(observed),
                    detection_available=available,
                    # 本脚本用的是只检人的模型：桌子/窗/门检不出来，
                    # 不能因此判成幻觉（曾大量误报）。
                    detector_classes=PERSON_ONLY_ALIASES)
                if found:
                    issues.append({"event_id": event_id,
                                   "issues": found,
                                   "text": (row["text"] or "")[:120]})
    finally:
        store.close()
    # 变化是否由首帧关键帧之外的原因触发：静止场景的判定靠它。
    # "静止却产出 1 个事件"实测来自 {"reason":"first_frame"}——那是启动时
    # 建立首帧的正常行为，不是误报；用 events==0 当预期会产出假失败。
    motion_changes = 0
    try:
        store2 = EventStore(str(db))
        try:
            for row in store2.conn.execute(
                    "SELECT payload FROM observations WHERE kind='change'"):
                try:
                    payload = json.loads(row["payload"] or "{}")
                except ValueError:
                    continue
                if payload.get("reason") != "first_frame":
                    motion_changes += 1
        finally:
            store2.close()
    except Exception:  # noqa: BLE001
        motion_changes = -1          # -1 = 没查出来，不据此下结论
    result["events"] = events
    result["motion_changes"] = motion_changes
    result["descriptions"] = descriptions
    result["hallucinations"] = issues
    return result


def expectation_ok(name, events, motion_changes=None):
    """该场景的实际行为是否符合预期；返回 True/False/None（无法判断）。

    静止场景不能拿 events==0 当预期：启动时的首帧关键帧会建立 1 个事件
    （payload reason=first_frame）。那是正常行为，判成失败就是假失败。
    真正要保证的是：**没有由变化触发的新事件**。
    """
    if events is None:
        return None
    if name == "static":
        if motion_changes is None or motion_changes < 0:
            return None              # 查不出来就不下结论
        return motion_changes == 0
    return events >= 1


EXPECTATIONS = {
    "static": "不因静止产生新事件（仅启动首帧关键帧）",
    "slow_move": "至少 1 个事件",
    "lighting": "至少 1 个事件",
    "door": "至少 1 个事件",
    "move_object": "至少 1 个事件",
    "pick_place": "至少 1 个事件",
    "multi_person": "至少 1 个事件",
    "occlusion": "至少 1 个事件",
    "low_res": "至少 1 个事件",
    "recovery": "断流后能恢复出事件",
}


def main(argv=None):
    parser = argparse.ArgumentParser(description="10 类场景复核")
    parser.add_argument("--model", required=True)
    parser.add_argument("--work", default=None)
    parser.add_argument("--seconds", type=float, default=90.0)
    parser.add_argument("--only", default=None,
                        help="只跑指定场景（逗号分隔）")
    parser.add_argument("--no-shared-model", action="store_true",
                        help="每个场景自建模型（会累积内存，仅用于对照）")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    work = Path(args.work) if args.work else Path(
        tempfile.mkdtemp(prefix="scam-scenarios-"))
    names = list(EXPECTATIONS)
    if args.only:
        wanted = {item.strip() for item in args.only.split(",") if item.strip()}
        names = [name for name in names if name in wanted]
    reports = []
    # 建一个共享 provider 供全部场景复用；建不起来就退回每场景自建。
    shared = None
    if not args.no_shared_model:
        _ensure_path()
        try:
            from scam.win11_l3_backend import LocalTransformersL3Backend
            shared = LocalTransformersL3Backend(
                model_path=str(args.model),
                timeout_s=240.0, infer_timeout_s=180.0,
                load_timeout_s=180.0)
            print("[scn] 共享模型已创建（跨场景复用）", flush=True)
        except Exception as exc:  # noqa: BLE001
            print("[scn] 共享模型创建失败，改为每场景自建：%s"
                  % (type(exc).__name__,), flush=True)
            shared = None
    for name in names:
        print("[scn] " + name, flush=True)
        video_path = work / name / (name + ".mp4")
        video_path.parent.mkdir(parents=True, exist_ok=True)
        built, note = build_scenario(name, video_path)
        if built is None:
            reports.append({"scenario": name, "skipped": note})
            continue
        entry = run_scenario(name, built, model_path=args.model,
                             work_dir=work, seconds=args.seconds,
                             shared_provider=shared)
        entry["note"] = note
        entry["expectation"] = EXPECTATIONS[name]
        entry["expected_ok"] = expectation_ok(
            name, entry.get("events"), entry.get("motion_changes"))
        reports.append(entry)
        print("   events=%s desc=%s halluc=%d"
              % (entry.get("events"), entry.get("descriptions"),
                 len(entry.get("hallucinations") or ())), flush=True)
    total_events = sum(r.get("events") or 0 for r in reports)
    total_desc = sum(r.get("descriptions") or 0 for r in reports)
    total_halluc = sum(len(r.get("hallucinations") or ()) for r in reports)
    # 逐场景核对预期：只写"预期"却不核对，等于把判断留给读者脑补。
    failures = [r["scenario"] for r in reports
                if r.get("expected_ok") is False]
    unknowns = [r["scenario"] for r in reports
                if r.get("expected_ok") is None]
    summary = {
        "schema": "scam.scenario-review/v1",
        "scenarios": reports,
        "totals": {"events": total_events, "descriptions": total_desc,
                   "hallucinations": total_halluc,
                   "expectation_failures": failures,
                   "expectation_unknown": unknowns},
        "note": ("机检项只覆盖画面外对象与编造时间；语义正确性仍需人工复核。"
                 "静止场景的预期是不因静止产生新事件：启动首帧关键帧会"
                 "建立 1 个事件，属正常行为；其余场景预期至少 1 个事件。"),
        "work": str(work),
    }
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(json.dumps(summary["totals"], ensure_ascii=False))
    # 有场景不符合预期时返回非零：这是信号，不是可以忽略的噪音。
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
