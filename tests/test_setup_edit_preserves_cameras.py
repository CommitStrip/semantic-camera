"""P1 复核：编辑只写白名单字段，目标相机的非默认设置不得被覆盖。

第 37 轮回归：上一版只验证了相机数量，没覆盖目标相机使用非默认配置
（停用 / 非默认网格 / 非空区域 / 自定义时段 / 自定义阈值）的场景，
实测 enabled、grid、conf、schedule、zones 五处全被首次默认值覆盖。"""

from __future__ import annotations

import copy
import json


def _venue():
    return {
        "version": "0.3", "policy_defaults": "generic",
        "venue": "win11-workstation",
        "l3": {"enabled": False}, "recording": {"enabled": False},
        "cameras": [
            {"id": "front", "name": "Front", "enabled": False,
             "source": "rtsp://h/1", "source_kind": "rtsp",
             "detector": {"engine": "onnx", "model": "m.onnx",
                          "classes": ["person", "car"], "conf": 0.7},
             "record_enabled": False,
             "grid": {"rows": 12, "cols": 16},
             "zones": [{"id": "gate", "cells": [0, 1, 2, 3]}],
             "schedule": [{"from": "08:00", "to": "20:00"}]},
            {"id": "back", "name": "Back", "enabled": True,
             "source": "rtsp://h/2", "source_kind": "rtsp",
             "detector": {"engine": "onnx", "model": "m.onnx",
                          "classes": ["person"], "conf": 0.4},
             "record_enabled": True, "zones": []},
        ],
    }


def _payload():
    return {"camera_id": "front", "name": "Entrance",
            "source": "rtsp://h/1", "source_kind": "rtsp",
            "monitor_only": False, "detector_model": "m.onnx",
            "record_enabled": False}


def _merge(existing=None, payload=None):
    from scam.win11_setup import merge_venue_for_edit
    return merge_venue_for_edit(
        copy.deepcopy(existing if existing is not None else _venue()),
        payload if payload is not None else _payload())


def test_rename_only_name_changes_deep():
    """深比较整份 JSON：唯一允许的变化是目标相机的 name。"""
    existing = _venue()
    merged = _merge()
    assert merged == {**existing,
                       "cameras": [{**existing["cameras"][0],
                                    "name": "Entrance"},
                                   existing["cameras"][1]]}


def test_disabled_camera_stays_disabled():
    """停用的相机保持停用（表单没有 enabled 字段）。"""
    assert _merge()["cameras"][0]["enabled"] is False


def test_nondefault_grid_zone_schedule_detector_kept():
    front = _merge()["cameras"][0]
    assert front["grid"] == {"rows": 12, "cols": 16}
    assert front["zones"] == [{"id": "gate", "cells": [0, 1, 2, 3]}]
    assert front["schedule"] == [{"from": "08:00", "to": "20:00"}]
    det = front["detector"]
    assert det["conf"] == 0.7, "自定义阈值被默认 0.4 覆盖"
    assert det["classes"] == ["person", "car"], "自定义类别被覆盖"
    assert det["model"] == "m.onnx"


def test_other_camera_untouched():
    assert _merge()["cameras"][1] == _venue()["cameras"][1]


def test_unreadable_venue_rejected():
    """原档案不可读：明确报错，绝不退回首次创建逻辑。"""
    import pytest
    from scam.win11_setup import SetupRejected, merge_venue_for_edit
    with pytest.raises(SetupRejected) as excinfo:
        merge_venue_for_edit(None, _payload())
    assert "E-W11-004" in str(excinfo.value)


def test_handle_save_rejects_unreadable_venue_keeps_file(tmp_path):
    """HTTP 层：existing_venue 非 dict 时保存被拒，原文件字节不变。"""
    import threading
    import urllib.error
    import urllib.request

    from scam.win11_setup import SetupServer, SetupState, SetupHandler

    cfg = tmp_path / "venue.json"
    original = json.dumps(_venue(), ensure_ascii=False)
    cfg.write_text(original, encoding="utf-8")
    state = SetupState(str(cfg), "tok", existing_venue=None,
                       reconfigure=True, handoff_url=None)
    server = SetupServer(state)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/api/setup" % server.server_address[1]
    body = json.dumps(_payload()).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                         "X-Setup-Token": "tok"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        status = exc.code
        payload = json.loads(exc.read().decode("utf-8"))
    finally:
        server.shutdown()
        server.server_close()
    assert status == 400
    assert "E-W11-004" in payload.get("error", "")
    assert cfg.read_text(encoding="utf-8") == original, "原文件必须保持不变"