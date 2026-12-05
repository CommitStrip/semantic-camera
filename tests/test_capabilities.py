"""能力清单：能做什么要真的可用，不能做什么要说清原因，绝不模糊。"""

from __future__ import annotations

import json
import os
import threading
import urllib.request

import numpy as np
import pytest

from scam.capabilities import AVAILABLE, REQUIRES, UNAVAILABLE, probe, render_text
from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _status(report, ident):
    for item in report["items"]:
        if item["id"] == ident:
            return item["status"]
    raise AssertionError("能力清单里没有 %s" % ident)


def _item(report, ident):
    for entry in report["items"]:
        if entry["id"] == ident:
            return entry
    raise AssertionError("能力清单里没有 %s" % ident)


def test_empty_deployment_is_honest():
    report = probe(None, {}, {})
    assert _status(report, "camera") == REQUIRES
    assert _status(report, "detector") == REQUIRES
    assert _status(report, "understanding") == REQUIRES
    assert _status(report, "search") == UNAVAILABLE


def test_camera_and_detector_configured():
    venue = {"cameras": [{"id": "c1", "enabled": True,
                          "detector": {"model": "/models/x.onnx"}}]}
    report = probe(None, venue, {})
    assert _status(report, "camera") == AVAILABLE
    assert _status(report, "detector") == AVAILABLE


def test_cloud_understanding_requires_consent():
    venue = {"l3": {"enabled": True, "provider": "cloud",
                    "base_url": "https://1.1.1.1/v1",
                    "key_env": "MY_KEY"}}
    assert _status(probe(None, venue, {}), "understanding") == REQUIRES
    venue["l3"]["image_upload_consent"] = True
    assert _status(probe(None, venue, {}), "understanding") == AVAILABLE


def test_narrative_reports_default_off():
    venue = {"l3": {"enabled": True, "provider": "cloud",
                    "base_url": "https://1.1.1.1/v1",
                    "key_env": "K", "image_upload_consent": True}}
    assert _status(probe(None, venue, {}), "narrative") == REQUIRES
    venue["l3"]["narrative"] = True
    assert _status(probe(None, venue, {}), "narrative") == AVAILABLE


def test_db_backed_capabilities(tmp_path):
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        EventProjector(store).observe(Observation.build(
            camera_id="c1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
    report = probe(str(db), {}, {})
    for ident in ("search", "report", "metrics", "baseline"):
        assert _status(report, ident) == AVAILABLE, ident
    # 历史不足：基线还不能用于排序
    assert _status(report, "baseline_ready") == REQUIRES


def test_unimplemented_capabilities_are_explicitly_unavailable():
    """还没做的东西必须报不可用并给原因，不能让人以为已经有了。"""
    report = probe(None, {}, {})
    for ident in ("reid", "desensitize", "remote"):
        item = _item(report, ident)
        assert item["status"] == UNAVAILABLE, ident
        assert item["reason"], ident
    assert "目标框" in _item(report, "reid")["reason"]


def test_reid_reason_mentions_missing_boxes():
    """跨相机关联的不可用原因必须指向真实缺口，而不是含糊其辞。"""
    item = _item(probe(None, {}, {}), "reid")
    assert "object_refs" in item["reason"] or "目标框" in item["reason"]


def test_access_capability_reflects_config():
    assert _status(probe(None, {}, {}), "access") == REQUIRES
    assert _status(probe(None, {}, {"enabled": True}), "access") == AVAILABLE


def test_summary_counts_match_items():
    report = probe(None, {}, {})
    counts = {AVAILABLE: 0, REQUIRES: 0, UNAVAILABLE: 0}
    for item in report["items"]:
        counts[item["status"]] += 1
    assert report["summary"] == counts


def test_render_text_lists_reasons():
    text = render_text(probe(None, {}, {}))
    assert "原因：" in text
    assert "不可用" in text


def test_http_endpoint(tmp_path):
    from scam.server import WorkbenchServer, WorkbenchState
    state = WorkbenchState(str(tmp_path / "old.db"))
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = "http://%s:%d/api/capabilities" % server.server_address[:2]
        with urllib.request.urlopen(url, timeout=15) as response:
            payload = json.loads(response.read())
        assert payload["schema"] == "scam.capabilities/v1"
        assert payload["items"]
    finally:
        server.shutdown()
        server.server_close()


def test_environment_reuses_understanding_backend():
    report = probe(None, {"l3": {"enabled": True, "provider": "local",
                           "model_path": "/models/vlm"}}, {})
    item = _item(report, "environment")
    assert item["status"] == AVAILABLE
    assert "复用" in item["reason"]


def test_environment_requires_ollama_without_l3():
    item = _item(probe(None, {}, {}), "environment")
    assert item["status"] == REQUIRES
    assert "Ollama" in item["reason"]
