"""历史证据重算：结果必须作为新版本追加，旧结论一个字都不能改。"""

from __future__ import annotations

import json
import os

import numpy as np
import pytest

from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.recompute import apply, plan, render_text


def _seed(tmp_path, *, with_frame=True):
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event_id = [d.event_id for d in decisions
                    if d.action == "opened"][-1]
        store.add_description("desc:%s:v1" % event_id, event_id, 1, "vlm",
                              "旧模型：一名穿白色上衣的人走过门口", "low",
                              model_ref="old-model", t_created=1001.0)
    if with_frame:
        save_event_frame(str(db), "cam1", event_id,
                         np.full((360, 640, 3), 5, np.uint8),
                         observed_at=1000.0)
    return db, event_id


class Provider:
    def __init__(self, text="新模型：一名穿白色上衣、背着黑色背包的男子经过"):
        self.text = text
        self.calls = 0

    def understand_frames(self, prompt, frames, meta=None):
        self.calls += 1
        return {"text": self.text}


def _versions(db, event_id):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event_id)]


def test_plan_lists_candidate(tmp_path):
    db, event_id = _seed(tmp_path)
    planned = plan(str(db))
    assert planned["counts"]["candidates"] == 1
    candidate = planned["candidates"][0]
    assert candidate["event_id"] == event_id
    assert candidate["current_version"] == 1
    assert candidate["frame_evidence_id"]


def test_plan_skips_events_without_frame(tmp_path):
    db, event_id = _seed(tmp_path, with_frame=False)
    planned = plan(str(db))
    assert planned["counts"]["candidates"] == 0


def test_dry_run_changes_nothing(tmp_path):
    db, event_id = _seed(tmp_path)
    planned = plan(str(db))
    outcome = apply(planned, Provider(), model_ref="new-model", dry_run=True)
    assert outcome["processed"] == 0
    assert outcome["skipped"] == 1
    assert len(_versions(db, event_id)) == 1


def test_apply_appends_version_and_keeps_old(tmp_path):
    db, event_id = _seed(tmp_path)
    planned = plan(str(db))
    outcome = apply(planned, Provider(), model_ref="new-model")
    assert outcome["processed"] == 1
    rows = _versions(db, event_id)
    assert len(rows) == 2
    # 旧版本原样保留
    assert rows[0]["text"].startswith("旧模型")
    assert rows[0]["model_ref"] == "old-model"
    # 新版本标注来源可追溯
    assert rows[1]["text"].startswith("新模型")
    payload = json.loads(rows[1]["payload"] or "{}")
    assert payload["recomputed"] is True
    assert payload["replaces_version"] == 1
    assert payload["previous_text"].startswith("旧模型")


def test_missing_provider_is_reported(tmp_path):
    db, event_id = _seed(tmp_path)
    planned = plan(str(db))
    outcome = apply(planned, None, model_ref="x")
    assert outcome["failures"] == ["provider_missing"]
    assert len(_versions(db, event_id)) == 1


def test_empty_result_is_not_stored(tmp_path):
    """模型返回空串时不能写一条空描述进去。"""
    db, event_id = _seed(tmp_path)
    planned = plan(str(db))
    outcome = apply(planned, Provider(text="   "), model_ref="x")
    assert outcome["processed"] == 0
    assert outcome["failed"] == 1
    assert len(_versions(db, event_id)) == 1


def test_unreadable_frame_is_excluded_at_plan_time(tmp_path):
    """读不到帧的事件在计划阶段就被排除，并留下问题记录。

    这样不会把注定失败的任务排进去，也不会事后才失败。
    """
    db, event_id = _seed(tmp_path)
    with EventStore(str(db)) as store:
        row = store.conn.execute("SELECT path FROM evidence").fetchone()
    full = os.path.join(os.path.dirname(os.path.abspath(str(db))), row["path"])
    os.remove(full)
    planned = plan(str(db))
    assert planned["counts"]["candidates"] == 0
    assert any("frame_missing" in item for item in planned["problems"])


def test_limit_caps_work(tmp_path):
    db, event_id = _seed(tmp_path)
    planned = plan(str(db))
    outcome = apply(planned, Provider(), model_ref="x", limit=0)
    assert outcome["processed"] == 0


def test_render_text_states_no_overwrite(tmp_path):
    db, event_id = _seed(tmp_path)
    text = render_text(plan(str(db)))
    assert "不会被覆盖" in text
