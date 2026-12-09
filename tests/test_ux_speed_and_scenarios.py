"""Tests for UX scenario configuration, hot-reload settings, and speedups."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import numpy as np

from scam import ui_api
from scam.convergence_factory import build_runtime
from scam.server import WorkbenchServer, WorkbenchState
from scam.understanding_worker import UnderstandingWorker
from scam.win11_setup import build_initial_venue, prefill_from_venue


def test_frame_url_uses_subsecond_resolution():
    u1 = ui_api.frame_url("cam1", frame_at=100.1, has_frame=True)
    u2 = ui_api.frame_url("cam1", frame_at=100.4, has_frame=True)
    assert u1 != u2
    assert u1 == "/api/frame/cam1?w=640&t=1001"
    assert ui_api.frame_url("cam1", frame_at=100.1, has_frame=False) is None


def test_read_frame_caches_encoded_jpeg_per_frame_object(tmp_path, monkeypatch):
    import cv2

    state = WorkbenchState(str(tmp_path / "scam.db"))
    frame1 = np.zeros((48, 64, 3), dtype=np.uint8)
    frame2 = np.ones((48, 64, 3), dtype=np.uint8) * 120
    monitor = SimpleNamespace(latest_frame_bgr=frame1)
    state.monitors["cam1"] = monitor

    encode_calls = []
    real_imencode = cv2.imencode

    def spy_imencode(*args, **kwargs):
        encode_calls.append(args[0])
        return real_imencode(*args, **kwargs)

    monkeypatch.setattr(cv2, "imencode", spy_imencode)

    st1, raw1 = state.read_frame("cam1", max_width=640, quality=85)
    st2, raw2 = state.read_frame("cam1", max_width=640, quality=85)
    assert st1 == "available" and st2 == "available"
    assert raw1 == raw2
    assert len(encode_calls) == 1

    # Different width misses cache and re-encodes
    st3, _raw3 = state.read_frame("cam1", max_width=320, quality=85)
    assert st3 == "available"
    assert len(encode_calls) == 2

    # Same width again hits cache (latest entry per camera)
    st4, _raw4 = state.read_frame("cam1", max_width=320, quality=85)
    assert st4 == "available"
    assert len(encode_calls) == 2

    # New frame object invalidates cache
    monitor.latest_frame_bgr = frame2
    st5, _raw5 = state.read_frame("cam1", max_width=320, quality=85)
    assert st5 == "available"
    assert len(encode_calls) == 3


def test_async_warmup_defers_model_load_until_worker_starts(tmp_path):
    class _SpyProvider:
        def __init__(self):
            self.warmups = 0
            self.thread_names = []
            self.event = threading.Event()
            self.dtype = "float32"
            self.precision_mode = "uniform"

        def warmup(self):
            self.warmups += 1
            self.thread_names.append(threading.current_thread().name)
            self.event.set()
            return {"ok": True}

        def understand_frames(self, prompt, frames, meta):
            return {"text": "ok"}

    provider = _SpyProvider()
    venue = {
        "version": "0.3",
        "cameras": [{"id": "c1", "enabled": True, "source": "missing.mp4",
                     "source_kind": "file",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {"enabled": True, "provider": "local",
               "model_path": str(tmp_path / "model"),
               "shared_provider": provider},
    }
    runtime = build_runtime(
        venue, [venue["cameras"][0]],
        event_db=str(tmp_path / "e.db"),
        quiesce_s=0.1,
        async_warmup=True,
    )
    try:
        assert provider.warmups == 0
        runtime.understanding.start()
        assert provider.event.wait(3.0)
        assert provider.warmups == 1
        assert provider.thread_names == ["understanding"]
    finally:
        runtime.stop_event.set()
        if runtime.understanding._thread is not None:
            runtime.understanding._thread.join(timeout=2.0)
        runtime.store.close()


def test_build_initial_venue_and_prefill_with_scenarios_and_speed():
    venue = build_initial_venue({
        "name": "前门",
        "source_kind": "camera",
        "source": "0",
        "monitor_only": True,
        "notify_push": "auto",
        "l3": {
            "enabled": True,
            "provider": "local",
            "model_path": "C:/models/vlm",
            "onset_frames": 1,
            "policy": {
                "role": "generic",
                "venue_note": "门口快递与访客",
                "requirements": ["门口放取物品"],
            },
        },
    })
    assert venue["notify"] == {"push": "auto"}
    assert venue["l3"]["onset_frames"] == 1
    assert venue["l3"]["policy"]["venue_note"] == "门口快递与访客"

    prefill = prefill_from_venue(venue)
    assert prefill["onset_frames"] == 1
    assert prefill["policy_venue_note"] == "门口快递与访客"
    assert prefill["policy_requirements"] == ["门口放取物品"]
    assert prefill["notify_push"] == "auto"


def test_hot_reload_runtime_settings_without_restart(tmp_path):
    import urllib.request

    venue = {
        "version": "0.3",
        "cameras": [{"id": "c1", "name": "前门", "enabled": True,
                     "source": "0", "source_kind": "camera",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {"enabled": False, "provider": "local", "onset_frames": 3},
        "notify": {"push": "auto"},
    }
    cfg = tmp_path / "venue.json"
    cfg.write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")

    runtime = build_runtime(
        venue, [venue["cameras"][0]],
        event_db=str(tmp_path / "events.db"),
        quiesce_s=0.1,
    )
    state = WorkbenchState(str(tmp_path / "legacy.db"), config_path=str(cfg))
    state.runtime = runtime
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://%s:%d" % server.server_address[:2]

    def _post(path, body):
        req = urllib.request.Request(
            base + path,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())

    try:
        # 1) Hot update onset_frames & policy via /api/config
        st, res = _post("/api/config", {
            "l3": {
                "onset_frames": 1,
                "policy": {"role": "generic", "venue_note": "门前玄关",
                           "requirements": ["包裹送达"]},
            },
        })
        assert st == 200 and res["ok"] is True
        assert res["restart_required"] is False
        assert res["applied_live"] is True
        assert runtime.understanding.onset_frame_limit == 1
        assert runtime.understanding.policy["venue_note"] == "门前玄关"
        assert runtime.understanding.policy["requirements"] == ["包裹送达"]

        # 2) Hot update push_policy via /api/ui/settings
        st2, res2 = _post("/api/ui/settings", {"notify": {"push": "rules"}})
        assert st2 == 200 and res2["ok"] is True
        assert res2["restart_required"] is False
        assert res2["applied_live"] is True
        assert runtime.push_policy == "rules"

        # 3) Renaming camera alone does not require restart
        st3, res3 = _post("/api/ui/cameras/update", {"id": "c1", "name": "院门"})
        assert st3 == 200 and res3["ok"] is True
        assert res3["restart_required"] is False

        # 4) Storage changes still mark restart_required=True
        st4, res4 = _post("/api/ui/settings", {"storage": {"retention_days": 14}})
        assert st4 == 200 and res4["ok"] is True
        assert res4["restart_required"] is True

        # 5) Hot update events.merge_gap_s via /api/ui/settings
        st5, res5 = _post("/api/ui/settings", {"events": {"merge_gap_s": 300}})
        assert st5 == 200 and res5["ok"] is True
        assert res5["restart_required"] is False
        assert res5["applied_live"] is True
        assert runtime.projector.merge_gap_s == 300.0
        assert runtime.projector.quiesce_s >= 300.0

        # 6) Settings view reflects hot-updated fields
        view = ui_api.settings_view(state)
        assert view["understanding"]["onset_frames"] == 1
        assert view["understanding"]["policy"]["venue_note"] == "门前玄关"
        assert view["notify"]["push"] == "rules"
        assert view["events"]["merge_gap_s"] == 300.0
    finally:
        server.shutdown()
        server.server_close()
        runtime.store.close()


def test_event_merge_window_validation_and_continuous_merge(tmp_path):
    from scam.config import validate_venue
    from scam.observation import Observation

    base = {
        "version": "0.3",
        "cameras": [{"id": "c1", "name": "前门", "enabled": True,
                     "source": "0", "source_kind": "camera",
                     "detector": {"engine": "none"}, "zones": []}],
    }
    assert validate_venue({**base, "events": {"merge_gap_s": 120, "quiesce_s": 150}}) == []
    assert validate_venue({**base, "events": {"merge_gap_s": 2}})
    assert validate_venue({**base, "events": {"merge_gap_s": 120, "quiesce_s": 60}})

    runtime = build_runtime(
        base, [base["cameras"][0]],
        event_db=str(tmp_path / "merge.db"),
    )
    try:
        assert runtime.projector.merge_gap_s == 15.0
        assert runtime.projector.quiesce_s == 30.0
        applied = runtime.apply_runtime_settings(merge_gap_s=180, quiesce_s=210)
        assert "merge_gap_s" in applied and "quiesce_s" in applied

        obs1 = Observation.build(camera_id="c1", run_id="r1", kind="motion",
                                 observed_at=1000.0, frame_id="f1")
        obs2 = Observation.build(camera_id="c1", run_id="r1", kind="motion",
                                 observed_at=1090.0, frame_id="f2")
        d1 = runtime.projector.observe(obs1)
        d2 = runtime.projector.observe(obs2)
        assert d1[0].action == "opened"
        assert d2[0].action == "advanced"
        assert d1[0].event_id == d2[0].event_id
        assert len(runtime.store.list_open_events()) == 1
    finally:
        runtime.store.close()


def test_disabling_understanding_live_stops_analyzing_spinner(tmp_path):
    import urllib.request

    venue = {
        "version": "0.3",
        "cameras": [{"id": "c1", "name": "前门", "enabled": True,
                     "source": "0", "source_kind": "camera",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {"enabled": True, "provider": "local",
               "channel": "ollama",
               "base_url": "http://127.0.0.1:11434/v1",
               "model": "qwen2.5vl:3b"},
    }
    cfg = tmp_path / "venue.json"
    cfg.write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")

    ev_db = str(tmp_path / "events.db")
    runtime = build_runtime(
        venue, [venue["cameras"][0]], event_db=ev_db, async_warmup=True
    )
    runtime.store.open_event("ev-open-1", "c1", "run-1", "obs-1", 1000.0)
    state = WorkbenchState(str(tmp_path / "legacy.db"), config_path=str(cfg))
    state.convergence_db = ev_db
    state.runtime = runtime
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://%s:%d" % server.server_address[:2]

    try:
        req = urllib.request.Request(
            base + "/api/config",
            data=json.dumps({"l3": {"enabled": False}}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            res = json.loads(resp.read())
        assert res["ok"] is True
        assert res["restart_required"] is False
        assert res["applied_live"] is True
        assert runtime.understanding.provider is None

        page = ui_api.event_page(state)
        assert page["counts"]["unfinished"] == 0
        assert page["events"][0]["disabled"] is True

        detail = ui_api.event_detail(state, "ev-open-1")
        assert detail["disabled"] is True
    finally:
        server.shutdown()
        server.server_close()
        runtime.store.close()
