"""复核矩阵：可机检项要真检出，人工项不得伪造结论。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.review_matrix as review
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _seed(tmp_path, descriptions, *, object_classes=()):
    db = tmp_path / "e.db"
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        for index, cls in enumerate(object_classes):
            store.conn.execute(
                "insert into observations (observation_id, camera_id, run_id,"
                " frame_id, observed_at, time_kind, kind, object_ref, sub,"
                " payload, evidence_refs, received_at)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("o%d" % index, "cam1", "r1", "f1", 1000.0, "host_receive",
                 "object", "ref%d" % index, index,
                 json.dumps({"cls": cls, "conf": 0.9}), "[]", 1000.0))
            store.conn.execute(
                "insert into event_observations (event_id, observation_id,"
                " role, attached_at) values (?,?,?,?)",
                (event, "o%d" % index, "member", 1000.0))
        for index, text in enumerate(descriptions):
            store.add_description("d%d" % index, event, index + 1, "vlm",
                                  text, "low", model_ref="m",
                                  t_created=1001.0 + index,
                                  payload={"kind": "observation"})
        store.conn.commit()
    return db


def test_clean_description_has_no_auto_issues(tmp_path):
    db = _seed(tmp_path, ["画面中有一名人员经过"], object_classes=("person",))
    report = review.review(db)
    # 「人员」含「人」，且真实检出 person → 不算幻觉。
    assert report["auto_issues"] == []
    assert report["descriptions"] == 1


def test_unobserved_object_detected(tmp_path):
    db = _seed(tmp_path, ["画面中有一名人员牵着狗"], object_classes=("person",))
    # 必须显式给出检测器能识别的类别：只说"检出了 person"并不能证明
    # "检不出狗"。给不出覆盖率时脚本不下结论。
    report = review.review(db, detector_classes=("person", "dog"))
    issues = report["auto_issues"][0]["issues"]
    assert "unobserved_object:狗" in issues


def test_unobserved_object_skipped_without_coverage(tmp_path):
    """拿不到覆盖率时不得把"没检出的类别"当成幻觉。"""
    db = _seed(tmp_path, ["画面中有一名人员牵着狗"], object_classes=("person",))
    report = review.review(db)
    assert report["auto_issues"] == []
    assert "detector_classes_unknown" in report["problems"]


def test_fabricated_time_detected(tmp_path):
    db = _seed(tmp_path, ["2019年凌晨三点，一名人员经过"],
               object_classes=("person",))
    report = review.review(db)
    assert "fabricated_time" in report["auto_issues"][0]["issues"]


def test_empty_description_flagged(tmp_path):
    db = _seed(tmp_path, ["   "], object_classes=("person",))
    report = review.review(db)
    assert "empty_description" in report["auto_issues"][0]["issues"]


def test_human_review_stays_pending(tmp_path):
    """没有人工结论时必须明确 pending，不得伪造准确率。"""
    db = _seed(tmp_path, ["画面中有一名人员经过"], object_classes=("person",))
    report = review.review(db)
    assert report["human_review"] == "pending"
    assert report["human_pending"]
    assert all(item["verdict"] is None for item in report["human_pending"])


def test_no_detection_does_not_flag_objects(tmp_path):
    """没有对象检测时无法反证，不得把描述中的对象判为幻觉。"""
    db = _seed(tmp_path, ["画面中有一名人员牵着狗"], object_classes=())
    report = review.review(db)
    assert report["auto_issues"] == [], "无检测证据时不得判幻觉"


def test_no_descriptions_reports_problem(tmp_path):
    db = _seed(tmp_path, [], object_classes=("person",))
    report = review.review(db)
    assert "no_descriptions" in report["problems"]


def test_missing_db_reports_problem(tmp_path):
    report = review.review(tmp_path / "nope.db")
    assert "db_missing" in report["problems"]


def test_cli_writes_json(tmp_path):
    db = _seed(tmp_path, ["画面中有一名人员"], object_classes=("person",))
    out = tmp_path / "r.json"
    code = review.main(["--db", str(db), "--json-out", str(out),
                        "--detector-classes", "person"])
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["schema"] == "scam.review-matrix/v1"
