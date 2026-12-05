"""第 45 轮：/api/zones/save 的请求体校验与数据库故障响应。

两个缺陷：
1. body.get("zones", []) 把「字段缺失」当成「用户清空」——只传 camera 的
   请求会写入 [] 并返回 200，重启后空记录生效，已有区域和规则被静默抹掉。
2. 路由只捕 ValueError；save_zones() 抛的 WorkbenchDbUnavailable 会逸出，
   页面只看到连接中断，无法判断能否重试。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request

import pytest

from scam.event_store import EventStore
from scam.server import WorkbenchServer, WorkbenchState

RULE = {"template": "enter-dwell", "severity": "high", "cls": "person"}
ZONE_A = [{"id": "zoneA", "name": "A", "cells": [10], "rules": [RULE]}]
ZONE_B = [{"id": "zoneB", "name": "B", "cells": [200], "rules": []}]

VENUE = {
    "version": "0.3", "policy_defaults": "generic",
    "venue": "win11-workstation", "l3": {"enabled": False},
    "recording": {"enabled": False},
    "cameras": [{
        "id": "front", "name": "F", "enabled": True,
        "source": "rtsp://h/1", "source_kind": "rtsp",
        "detector": {"engine": "onnx", "model": "m.onnx",
                     "classes": ["person"], "conf": 0.4},
        "record_enabled": False,
        "grid": {"rows": 18, "cols": 22},
        "zones": [],
    }],
}


@pytest.fixture()
def workbench(tmp_path):
    db = tmp_path / "events.db"
    vp = tmp_path / "cameras.json"
    vp.write_text(json.dumps(VENUE, ensure_ascii=False), encoding="utf-8")
    EventStore(str(db)).close()
    state = WorkbenchState(str(db), config_path=str(vp))
    server = WorkbenchServer(state, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield state, server.server_address[1], db, vp
    server.shutdown()
    server.server_close()


def _post(port, payload):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:%d/api/zones/save" % port, data=body,
        method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _break_zones(db_path):
    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP TABLE zones")
    conn.execute("CREATE VIEW zones AS SELECT '' AS camera, '' AS data")
    conn.commit()
    conn.close()


def _restore_zones(db_path, state):
    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP VIEW zones")
    conn.execute("CREATE TABLE zones (camera TEXT PRIMARY KEY,"
                 " data TEXT NOT NULL)")
    conn.commit()
    conn.close()
    state.save_zones("front", ZONE_A)


# ---- 1. 请求体校验 -----------------------------------------------------

def test_missing_zones_is_rejected_and_keeps_regions(workbench):
    state, port, _db, _vp = workbench
    state.save_zones("front", ZONE_A)

    status, body = _post(port, {"camera": "front"})
    assert status == 400
    assert body["error"] == "missing_zones"

    kept = state.zone_config("front")["zones"]
    assert [(z["id"], z["cells"]) for z in kept] == [("zoneA", [10])]
    assert kept[0]["rules"][0]["template"] == "enter-dwell"


@pytest.mark.parametrize("payload,code", [
    ({"camera": "front", "zones": None}, "invalid_zones"),
    ({"camera": "front", "zones": "x"}, "invalid_zones"),
    ({"camera": "front", "zones": {}}, "invalid_zones"),
    ({"zones": []}, "invalid_camera"),
    ({"camera": "../escape", "zones": []}, "invalid_camera"),
    ({"camera": "", "zones": []}, "invalid_camera"),
])
def test_invalid_payloads_rejected(workbench, payload, code):
    state, port, _db, _vp = workbench
    state.save_zones("front", ZONE_A)
    status, body = _post(port, payload)
    assert status == 400
    assert body["error"] == code
    assert [z["id"] for z in state.zone_config("front")["zones"]] == ["zoneA"]


def test_explicit_empty_list_does_clear(workbench):
    """显式 zones=[] 才是清空——与"字段缺失"必须区分。"""
    state, port, _db, _vp = workbench
    state.save_zones("front", ZONE_A)
    status, body = _post(port, {"camera": "front", "zones": []})
    assert status == 200
    assert body["zones"] == []
    assert state.zone_config("front")["zones"] == []


# ---- 2. 数据库故障响应 -------------------------------------------------

def test_db_failure_returns_503_and_keeps_existing(workbench):
    state, port, db, _vp = workbench
    state.save_zones("front", ZONE_A)
    _break_zones(db)

    status, body = _post(port, {"camera": "front", "zones": ZONE_A + ZONE_B})
    assert status == 503
    assert body["error"] == "db_unavailable"

    # 视图仍在，回读会失败；解除后必须看到 A 完好
    _restore_zones(db, state)
    kept = state.zone_config("front")["zones"]
    assert [(z["id"], z["cells"]) for z in kept] == [("zoneA", [10])]


def test_retry_after_fault_succeeds(workbench):
    state, port, db, _vp = workbench
    state.save_zones("front", ZONE_A)
    _break_zones(db)
    assert _post(port, {"camera": "front", "zones": ZONE_A + ZONE_B})[0] == 503
    _restore_zones(db, state)

    status, _body = _post(port, {"camera": "front", "zones": ZONE_A + ZONE_B})
    assert status == 200
    after = state.zone_config("front")["zones"]
    assert sorted(z["id"] for z in after) == ["zoneA", "zoneB"]
