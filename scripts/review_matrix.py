"""review_matrix.py —— 10 类场景复核矩阵（设计 P5 §2）。

方案要求：人工复核 10 类场景的**准确率与幻觉率**，生成合法对照报告。

本脚本只做**可自动化的一半**，并如实标注另一半：
- 自动：幻觉检测（描述里出现了画面中不存在的对象类别/数量）、
  结构完整性（是否区分 observed/inference/unknown）、
  时间/身份等**可机检**的伪造项；
- 人工：语义是否贴合画面、是否漏述关键动作 —— 这些**必须人来判**，
  脚本只输出待判清单，不伪造准确率。

纪律：没有人工结论时，报告明确写 `human_review: pending`，
绝不把自动检测当成“准确率”。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# 直接运行时（python scripts/review_matrix.py）仓库根不在 sys.path，
# 必须在**模块级**导入依赖之前补上；否则脚本一启动就 ModuleNotFoundError，
# 而这些脚本正是要交给人去跑复核的。
ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 检测规则统一在 scam/review_matrix_check.py：脚本与场景复核共用一份，
# 避免两处实现漂移。
from scam.review_matrix_check import (  # noqa: E402
    OBJECT_ALIASES, OBJECT_WORDS, TIME_PATTERN, check_description)


def _object_counts(store, event_id):
    """该事件真实检出的对象类别计数（来自观察，不是模型猜测）。"""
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


def review(db_path, *, scenario_of=None, detector_classes=None):
    """扫描库内描述，输出可机检问题与待人工判清单。

    detector_classes：检测器**能输出**的类别别名集合。必须由调用方提供——
    库里的观察记录只说明"检出了什么"，不说明"这个检测器检不出什么"。
    传 None 等于假设检测器能识别所有类别，会把描述里的桌子、门
    大量误判成幻觉（实测 6 条描述里 5 条被误标）。
    """
    if detector_classes is None:
        # 不能假装知道覆盖率：此时对"未观察到的对象"一律不下结论，
        # 并把这一限制写进 problems，让复核人知道检查被削弱了。
        detector_classes = frozenset()
    report = {"schema": "scam.review-matrix/v1", "db": str(db_path),
              "events": 0, "descriptions": 0, "auto_issues": [],
              "human_review": "pending",
              "detector_classes": sorted(detector_classes),
              "human_pending": [], "problems": []}
    if not detector_classes:
        report["problems"].append("detector_classes_unknown")
    path = Path(db_path)
    if not path.is_file():
        report["problems"].append("db_missing")
        return report
    try:
        # 直接运行脚本时仓库根不在 sys.path，必须显式补上。
        root = str(Path(__file__).resolve().parents[1])
        if root not in sys.path:
            sys.path.insert(0, root)
        from scam.event_store import EventStore
        store = EventStore(str(path))
    except Exception as exc:  # noqa: BLE001
        report["problems"].append("db_open:" + type(exc).__name__)
        return report
    try:
        events = [row["event_id"] for row in store.conn.execute(
            "SELECT event_id FROM events ORDER BY t_start")]
        report["events"] = len(events)
        for event_id in events:
            observed = _object_counts(store, event_id)
            observed_classes = tuple(observed.keys())
            # 该事件是否真的做过对象检测：没有检测就无法反证，不判幻觉。
            detection_available = bool(observed_classes) or bool(
                store.conn.execute(
                    "SELECT 1 FROM event_observations eo"
                    " JOIN observations o ON o.observation_id=eo.observation_id"
                    " WHERE eo.event_id=? AND o.kind='object' LIMIT 1",
                    (event_id,)).fetchone())
            for row in store.description_versions(event_id):
                report["descriptions"] += 1
                issues = check_description(
                    row["text"] or "", observed_classes=observed_classes,
                    detection_available=detection_available,
                    detector_classes=detector_classes)
                if issues:
                    # sqlite3.Row 没有 .get()，用键存在性判断。
                    source = row["source"] if "source" in row.keys() else None
                    report["auto_issues"].append({
                        "event_id": event_id,
                        "description_id": row["description_id"],
                        "source": source,
                        "issues": issues,
                        "text": (row["text"] or "")[:120]})
                report["human_pending"].append({
                    "event_id": event_id,
                    "description_id": row["description_id"],
                    "text": (row["text"] or "")[:200],
                    "observed_classes": list(observed_classes),
                    "verdict": None})
    except Exception as exc:  # noqa: BLE001
        report["problems"].append("scan:" + type(exc).__name__)
    finally:
        store.close()
    if report["descriptions"] == 0:
        report["problems"].append("no_descriptions")
    return report


def _detector_classes(explicit, venue_path):
    """确定检测器能识别的类别；拿不到就返回空集（不下结论）。

    为什么必须显式确认覆盖率：库里的观察只记录"检出了什么"，
    不记录"这个检测器检不出什么"。只检人的模型配上一段
    描述里提到桌子的画面，会被判成幻觉——实测 6 条里误标 5 条。
    """
    if explicit:
        return frozenset(
            part.strip().lower() for part in explicit.split(",") if part.strip())
    if not venue_path:
        return frozenset()
    try:
        with open(venue_path, encoding="utf-8-sig") as handle:
            venue = json.load(handle)
    except (OSError, ValueError):
        return frozenset()
    classes = set()
    for camera in (venue.get("cameras") or []):
        detector = camera.get("detector") or {}
        for name in (detector.get("classes") or ()):
            if isinstance(name, str) and name.strip():
                classes.add(name.strip().lower())
    return frozenset(classes)


def main(argv=None):
    parser = argparse.ArgumentParser(description="场景复核矩阵（可机检部分）")
    parser.add_argument("--db", required=True)
    parser.add_argument("--venue", default=None,
                        help="场所配置：从中读取检测器能识别的类别")
    parser.add_argument("--detector-classes", default=None,
                        help="显式指定检测器类别（逗号分隔），优先于 --venue")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    classes = _detector_classes(args.detector_classes, args.venue)
    report = review(args.db, detector_classes=classes)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0 if not report["problems"] else 1


if __name__ == "__main__":
    sys.exit(main())
