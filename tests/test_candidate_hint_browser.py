"""Real browser: candidate cards remain separate from formal events."""
import json
import os
import threading
import time
from pathlib import Path

import pytest

from scam.event_store import EventStore
from scam.server import WorkbenchServer, WorkbenchState


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_candidate_hint_lifecycle_in_home(browser, tmp_path, theme):
    db = tmp_path / "events.db"
    config = tmp_path / "venue.json"
    config.write_text(json.dumps({"venue": {"name": "test"}, "cameras": [{
        "id": "cam", "name": "测试相机", "enabled": True,
        "source": "synthetic", "source_kind": "rtsp",
        "detector": {"engine": "none"}, "zones": []}]}), encoding="utf-8")
    now = time.time()
    hint = {"hint_id": "cam:run:tentative:1:zone:0",
            "candidate_ref": "cam:run:tentative:1", "camera_id": "cam",
            "run_id": "run", "zone_id": "zone", "rule_ref": "zone/enter-dwell",
            "first_detected_at": now - 6, "observed_at": now - 1,
            "elapsed_s": 5, "threshold_s": 5, "cls": "object",
            "identity_status": "unconfirmed", "detection_count": 1,
            "inference_origin": "one_real_positive_detection",
            "time_kind": "host_receive", "evidence_state": "metadata_only",
            "evidence_refs": []}
    store = EventStore(db)
    assert store.add_candidate_hint(hint)
    state = WorkbenchState(str(tmp_path / "legacy.db"), config_path=str(config))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    page = browser.new_page(viewport={"width": 1440, "height": 900},
                            color_scheme=theme)
    try:
        page.goto(f"http://127.0.0.1:{server.server_address[1]}/#/home")
        card = page.locator("[data-testid='candidate-hint']")
        card.wait_for(timeout=15000)
        assert card.count() == 1
        assert "未确认" in card.inner_text()
        assert "仍在观察" in card.inner_text()
        assert page.locator("[data-testid='today-panel']").inner_text().count(
            "未确认停留提示") == 1
        assert page.locator("[data-testid='event-list'] [data-event-id]").count() == 0
        # 截图是候选用例的人工复核产物，不是断言：未设置环境变量时
        # 落到临时目录，用例照常通过；设置后仍按原路径收集。
        shots = Path(os.environ.get("SCAM_CANDIDATE_SCREENSHOT_DIR",
                                   tmp_path / "candidate-screenshots"))
        shots.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(shots / f"candidate-active-{theme}.png"))
        store.transition_candidate_hints(hint["candidate_ref"], "retracted",
                                         now, "changed_region_negative")
        page.reload()
        card.wait_for(timeout=15000)
        assert card.count() == 1
        assert card.get_attribute("data-status") == "retracted"
        assert "已撤回" in card.inner_text()
        page.screenshot(path=str(shots / f"candidate-retracted-{theme}.png"))
        followup = dict(hint, hint_id="cam:run:tentative:2:zone:0",
                        candidate_ref="cam:run:tentative:2",
                        first_detected_at=now - 16, observed_at=now - 11)
        assert store.add_candidate_hint(followup)
        store.transition_candidate_hints(followup["candidate_ref"],
                                         "confirmed_followup", now - 5,
                                         "second_real_positive")
        page.reload()
        card.first.wait_for(timeout=15000)
        assert card.count() == 2
        assert page.locator("[data-status='confirmed_followup']").count() == 1
        assert "后续已确认" in page.locator(
            "[data-status='confirmed_followup']").inner_text()
        page.screenshot(path=str(shots / f"candidate-confirmed-{theme}.png"))
    finally:
        page.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()
