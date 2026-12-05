"""确认入口的状态门控：详情分析状态区分「已描述 / 未描述」。

旧页面用 ``d.understanding`` 决定是否渲染“确认此描述”按钮；新界面用
``analysis.state``（described / not_described / not_requested）与 ``pending``
表达同一件事，``not_requested`` 在状态字典里落到 disabled，显示
“画面理解未开启”。旧单文件页面的 HTML 断言已删除。
"""

from __future__ import annotations

import numpy as np

from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchState
from tests.ui_assets import copy_flat, read_ui_js


def _seed(tmp_path):
    db = tmp_path / "e.db"
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        save_event_frame(str(db), "cam1", event,
                         np.full((360, 640, 3), 90, np.uint8),
                         observed_at=1000.0)
        store.add_description("d1", event, 1, "vlm", "画面中有一名人员",
                              "low", model_ref="m1", t_created=1001.0,
                              payload={"object_facts": ["person×1"]})
    return db, event


def _state(tmp_path, db):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    return state


def test_detail_analysis_state_distinguishes_described(tmp_path):
    """有描述的详情 analysis.state=described；没有描述时不会是 described。"""
    from scam import ui_api

    db, event = _seed(tmp_path)
    detail = ui_api.event_detail(_state(tmp_path, db), event)
    assert detail["analysis"]["state"] == "described"
    assert detail["analysis"]["text"] == "画面中有一名人员"

    # 同一相机稍后新开一个事件，不写描述：状态退回理解状态，而不是靠
    # “按钮是否存在”这种页面细节表达门控。
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r2", kind="motion",
            observed_at=2000.0, frame_id="f2"))
        bare = [d.event_id for d in decisions if d.action == "opened"][-1]
    bare_detail = ui_api.event_detail(_state(tmp_path, db), bare)
    assert bare_detail["analysis"]["state"] == "not_requested"
    assert bare_detail["analysis"]["text"] is None

    # 有一次失败的理解尝试 → not_described，并带出原因，供界面换说明。
    with EventStore(db) as store:
        store.record_understanding_attempt(
            "a2", bare, "failed", model_ref="m1", t_attempt=2001.0)
    failed_detail = ui_api.event_detail(_state(tmp_path, db), bare)
    assert failed_detail["analysis"]["state"] == "not_described"
    assert failed_detail["analysis"]["reason"] == "failed"


def test_not_requested_state_is_shown_as_disabled():
    """not_requested 显示为「画面理解未开启」，详情按分析状态换说明。"""
    states = read_ui_js("lib/states.js")
    detail = read_ui_js("components/event-detail.js")
    copy = copy_flat()
    assert "if (state === 'not_requested') return 'disabled';" in states
    assert "disabled: { label: 'state.event.disabled'" in states
    assert copy["state.event.disabled"] == "画面理解未开启"
    assert ("analysis.state === 'not_described' || analysis.state === "
            "'not_requested'") in detail
