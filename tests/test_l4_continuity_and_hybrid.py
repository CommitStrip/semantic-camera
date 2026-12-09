"""Tests for L4 semantic continuity merging, hybrid detector, and UI cleanup."""

from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace

import numpy as np

from scam import l4_continuity, ui_api
from scam.config import load_venue, validate_venue
from scam.convergence_factory import build_runtime
from scam.detector_factory import (
    default_hybrid_detector_config,
    default_hybrid_detector_path,
)
from scam.event_store import EventStore
from scam.model_panel import catalog_view
from scam.observation import Observation
from scam.server import WorkbenchServer, WorkbenchState
from scam.understanding_worker import UnderstandingWorker
from tests.ui_assets import copy_flat, read_ui_js


def test_l4_continuity_rule_and_model_review():
    same, reason, how = l4_continuity.judge(
        "客厅内有一名男子坐在桌前看屏幕。",
        "男子仍坐在桌前操作键盘，场景基本不变。",
        gap_s=25.0,
    )
    assert same is True
    assert how == "rule"
    assert reason

    same_dep, reason_dep, how_dep = l4_continuity.judge(
        "一名女子拿上门口快递后离开走廊。",
        "一名男子走入画面走向门口。",
        gap_s=20.0,
    )
    assert same_dep is False
    assert how_dep == "rule"
    assert "离开" in reason_dep

    same_subj, reason_subj, how_subj = l4_continuity.judge(
        "门口桌面上放着一个快递纸箱。",
        "客厅内有一只橘猫走过地板。",
        gap_s=30.0,
    )
    assert same_subj is False
    assert how_subj == "rule"

    same_cap, _, how_cap = l4_continuity.judge(
        "男子坐在桌前看电脑。",
        "男子继续坐在桌前看电脑。",
        gap_s=2400.0,
    )
    assert same_cap is False
    assert how_cap == "rule"

    calls = []

    def fake_text_judge(prompt):
        calls.append(prompt)
        return '{"same": false, "reason": "动作方向明显切换"}'

    same_m, reason_m, how_m = l4_continuity.judge(
        "屋内左侧桌上亮着台灯。",
        "画面左下角出现一个黑色旅行包。",
        gap_s=45.0,
        text_judge=fake_text_judge,
    )
    assert len(calls) == 1
    assert same_m is False
    assert how_m == "model"
    assert reason_m == "动作方向明显切换"

    def broken_text_judge(_prompt):
        raise RuntimeError("network")

    same_fb, _reason_fb, how_fb = l4_continuity.judge(
        "画面左侧桌面放着水杯。",
        "桌面上灯光稍微变暗。",
        gap_s=45.0,
        text_judge=broken_text_judge,
    )
    assert isinstance(same_fb, bool)
    assert how_fb == "rule_fallback"


def test_worker_persists_episode_and_cards_expose_it(tmp_path):
    db_path = str(tmp_path / "events.db")
    cfg = tmp_path / "venue.json"
    venue = {
        "version": "0.3",
        "cameras": [{"id": "c1", "name": "客厅", "enabled": True,
                     "source": "0", "source_kind": "camera",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {"enabled": True, "provider": "cloud",
               "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
               "key_env": "TEST_KEY",
               "image_upload_consent": True, "vision_capable": True},
        "events": {"merge_mode": "auto"},
    }
    cfg.write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")

    store = EventStore(db_path)
    store.open_event("ev-1", "c1", "r1", "o1", 1000.0)
    store.close_event("ev-1", 1010.0, "quiesce_gap")
    store.add_description("d1", "ev-1", 1, "vlm",
                          "客厅内一名男子坐在电脑前，上方有亮光。", "low")
    store.open_event("ev-2", "c1", "r1", "o2", 1045.0)
    store.close_event("ev-2", 1055.0, "quiesce_gap")

    class FakeProvider:
        def understand_frames(self, prompt, frames, meta=None):
            return {"text": "男子仍坐在电脑前查看屏幕，整体场景持续未变。"}

        def judge_text(self, prompt):
            return '{"same": true, "reason": "同一男子仍在电脑前"}'

    worker = UnderstandingWorker(db_path, FakeProvider(), model_ref="cloud:deepseek")
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    worker._understand({
        "event_id": "ev-2",
        "frame": frame,
        "frames": [frame],
        "evidence_refs": (),
        "observed_at": 1050.0,
        "object_facts": (),
        "stage": "close",
    })
    ep = l4_continuity.episode_of(store, "ev-2")
    assert ep is not None
    assert ep["prev_id"] == "ev-1"
    assert ep["same_as_prev"] is True

    # Historical event without persisted episode gets rule backfill in cards,
    # and merge_mode='off' suppresses folding cleanly.
    store.open_event("ev-3", "c1", "r1", "o3", 1080.0)
    store.close_event("ev-3", 1090.0, "quiesce_gap")
    store.add_description("d3", "ev-3", 1, "vlm",
                          "同一名男子继续坐在桌前敲击键盘。", "low")
    store.close()

    state = WorkbenchState(str(tmp_path / "legacy.db"), config_path=str(cfg))
    state.convergence_db = db_path
    page = ui_api.event_page(state)
    by_id = {ev["event_id"]: ev for ev in page["events"]}
    assert by_id["ev-2"]["episode"]["same_as_prev"] is True
    assert by_id["ev-2"]["episode"]["prev_id"] == "ev-1"
    assert by_id["ev-3"]["episode"]["same_as_prev"] is True
    assert by_id["ev-3"]["episode"]["prev_id"] == "ev-2"

    st, res = ui_api.save_settings(state, {"events": {"merge_mode": "off"}})
    assert res == 200 and st["ok"] is True
    page_off = ui_api.event_page(state)
    assert all(ev["episode"] is None for ev in page_off["events"])


def test_settings_hot_reloads_merge_mode_without_restart(tmp_path):
    venue = {
        "version": "0.3",
        "cameras": [{"id": "c1", "name": "前门", "enabled": True,
                     "source": "0", "source_kind": "camera",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {"enabled": False, "provider": "local"},
        "events": {"merge_mode": "auto"},
    }
    assert validate_venue(venue) == []
    assert validate_venue({**venue, "events": {"merge_mode": "bad"}})

    cfg = tmp_path / "venue.json"
    cfg.write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")
    ev_db = str(tmp_path / "events.db")
    runtime = build_runtime(venue, [venue["cameras"][0]], event_db=ev_db)
    state = WorkbenchState(str(tmp_path / "legacy.db"), config_path=str(cfg))
    state.convergence_db = ev_db
    state.runtime = runtime
    try:
        assert ui_api.settings_view(state)["events"]["merge_mode"] == "auto"
        res, code = ui_api.save_settings(state, {"events": {"merge_mode": "rule"}})
        assert code == 200 and res["ok"] is True
        assert res["restart_required"] is False
        assert res["applied_live"] is True
        assert runtime.understanding.merge_mode == "rule"
        assert runtime.understanding.continuity_enabled is True
        assert ui_api.settings_view(state)["events"]["merge_mode"] == "rule"

        res2, code2 = ui_api.save_settings(state, {"events": {"merge_mode": "off"}})
        assert code2 == 200 and res2["applied_live"] is True
        assert runtime.understanding.merge_mode == "off"
        assert runtime.understanding.continuity_enabled is False
    finally:
        runtime.store.close()


def test_hybrid_detector_defaults_and_motion_passthrough(tmp_path, monkeypatch):
    path = default_hybrid_detector_path()
    assert path is not None and os.path.isfile(path)
    det_cfg = default_hybrid_detector_config()
    assert det_cfg["engine"] == "onnx"
    assert det_cfg["model"] == path

    venue = {
        "version": "0.3",
        "cameras": [{"id": "c1", "name": "前门", "enabled": True,
                     "source": "0", "source_kind": "camera",
                     "detector": {"engine": "none"}, "zones": []}],
    }
    cfg = tmp_path / "venue.json"
    cfg.write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")
    state = WorkbenchState(str(tmp_path / "legacy.db"), config_path=str(cfg))

    created, code = ui_api.create_camera(state, {
        "name": "客厅", "source_kind": "camera", "source": "1",
    })
    assert code == 200 and created["ok"] is True
    saved = load_venue(str(cfg))
    new_cam = [c for c in saved["cameras"] if c["name"] == "客厅"][0]
    assert new_cam["detector"]["engine"] == "onnx"
    assert new_cam["detector"]["model"] == path

    toggled_off, c_off = ui_api.update_camera(state, {"id": "c1", "detector_enabled": False})
    assert c_off == 200 and toggled_off["restart_required"] is True
    toggled_on, c_on = ui_api.update_camera(state, {"id": "c1", "detector_enabled": True})
    assert c_on == 200 and toggled_on["restart_required"] is True
    saved_after = load_venue(str(cfg))
    assert saved_after["cameras"][0]["detector"]["engine"] == "onnx"

    # Active detector shows up in catalog_view; pure motion observation still reaches L3.
    cat = catalog_view(saved_after)
    rtm = [m for m in cat["models"] if m["name"] == "rtmdet-n-person"]
    assert rtm and rtm[0]["installed"] is True and rtm[0]["selected"] is True

    runtime = build_runtime(
        {
            **saved_after,
            "l3": {"enabled": True, "provider": "local",
                   "channel": "ollama",
                   "base_url": "http://127.0.0.1:11434/v1",
                   "model": "qwen2.5vl:3b"},
        },
        [saved_after["cameras"][0]],
        event_db=str(tmp_path / "hybrid.db"),
        async_warmup=True,
    )
    try:
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        obs = Observation.build(camera_id="c1", run_id="r1", kind="motion",
                                observed_at=2000.0, frame_id="f1")
        runtime.frames.ring("c1").push(frame, 2000.0, frame_seq=1)
        runtime._project_batch([obs], frame, capture_seq=1)
        assert runtime.understanding.status()["submitted"] >= 1
    finally:
        runtime.store.close()


def test_diagnostics_cleanup_and_settings_layout_contracts():
    settings = read_ui_js("pages/settings.js")
    advanced = read_ui_js("pages/advanced.js")
    events = read_ui_js("pages/events.js")
    devices = read_ui_js("pages/devices.js")
    flat = copy_flat()

    assert flat["settings.navAdvanced"] == "运行诊断"
    assert flat["advanced.title"] == "运行诊断"
    assert "clusterByEpisode" in events
    assert "foldedBadgeWithReason" in events
    assert "mergeAuto" in settings and "mergeRule" in settings and "mergeOff" in settings
    assert "mergeAuto" in flat or flat["settings.mergeAuto"]
    assert "svgDraftOpen" in settings
    assert "local-engine" in settings and settings.index("settings-local-engine") < settings.index("understanding-cloud")
    assert ".filter((m) => m && (m.installed === true || m.selected === true || m.location === 'cloud'))" in advanced
    assert "device-detector-toggle" in devices
