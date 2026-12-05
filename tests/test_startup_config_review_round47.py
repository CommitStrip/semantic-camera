"""第 47 轮：启动与配置编辑的 4 项修复。"""
from __future__ import annotations

import json
import os
import tempfile

import pytest

from scam.config import load_venue, read_venue_json
from scam.instance_lock import DuplicatePathArg, entry_root, single_path_arg

VENUE = {
    "version": "0.3", "policy_defaults": "generic",
    "venue": "win11-workstation", "l3": {"enabled": False},
    "recording": {"enabled": False},
    "cameras": [{
        "id": "cam-a", "name": "A", "enabled": True,
        "source": "rtsp://h/1", "source_kind": "rtsp",
        "detector": {"engine": "onnx", "model": "m.onnx",
                     "classes": ["person"], "conf": 0.4},
        "record_enabled": False,
        "grid": {"rows": 18, "cols": 22}, "zones": [],
    }],
}


# ---- 1. 重复路径参数 ---------------------------------------------------

@pytest.mark.parametrize("argv", [
    ["--db", "A", "--db", "B"],
    ["--db=A", "--db=B"],
    ["--db", "A", "--db=B"],
    ["--db=A", "--db", "B"],
])
def test_duplicate_db_rejected(argv):
    with pytest.raises(DuplicatePathArg):
        single_path_arg(argv, "--db")


@pytest.mark.parametrize("argv", [
    ["--config", "A", "--config", "B"],
    ["--config=A", "--config=B"],
    ["--config", "A", "--config=B"],
])
def test_duplicate_config_rejected(argv):
    with pytest.raises(DuplicatePathArg):
        single_path_arg(argv, "--config")


def test_same_value_twice_is_not_conflict():
    """同一路径写两遍只是冗余，不是歧义。"""
    assert single_path_arg(["--db", "A", "--db", "A"], "--db") == "A"
    assert single_path_arg(["--db=A", "--db", "A"], "--db") == "A"


def test_single_path_still_works():
    assert single_path_arg(["--db", "/tmp/x"], "--db") == "/tmp/x"
    assert single_path_arg(["--db=/tmp/x"], "--db") == "/tmp/x"
    assert single_path_arg([], "--db", "dflt") == "dflt"


def test_entry_root_rejects_duplicate_db():
    """实例锁必须与运行时看到同一份解析结果。"""
    with pytest.raises(DuplicatePathArg):
        entry_root(["--db", "/tmp/a", "--db", "/tmp/b"])


# ---- 3. 写探针 ---------------------------------------------------------

def test_write_probe_preserves_same_named_file(tmp_path):
    """启动探测不得截断/删除用户目录里的同名文件。"""
    from scam.event_store import EventStore
    probe = tmp_path / ".write-probe"
    probe.write_text("USER-DATA", encoding="utf-8")
    EventStore(str(tmp_path / "events.db")).close()
    assert probe.read_text(encoding="utf-8") == "USER-DATA"


def test_write_probe_leaves_no_leftovers(tmp_path):
    from scam.event_store import EventStore
    EventStore(str(tmp_path / "events.db")).close()
    leftovers = [n for n in os.listdir(tmp_path) if n.startswith(".write-probe")]
    assert leftovers == []


# ---- 4. BOM 容忍 -------------------------------------------------------

def test_read_venue_json_accepts_bom_and_plain(tmp_path):
    payload = json.dumps(VENUE, ensure_ascii=False, indent=1)
    plain = tmp_path / "plain.json"
    plain.write_text(payload, encoding="utf-8")
    bom = tmp_path / "bom.json"
    bom.write_bytes(b"\xef\xbb\xbf" + payload.encode("utf-8"))

    assert read_venue_json(str(plain))["cameras"][0]["id"] == "cam-a"
    assert read_venue_json(str(bom))["cameras"][0]["id"] == "cam-a"
    assert load_venue(str(plain))["cameras"][0]["id"] == "cam-a"
    assert load_venue(str(bom))["cameras"][0]["id"] == "cam-a"


def test_broken_json_still_rejected(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text('{"cameras": [', encoding="utf-8")
    before = bad.read_bytes()
    with pytest.raises(ValueError):
        read_venue_json(str(bad))
    assert bad.read_bytes() == before


# ---- 2. 档案版本冲突 ---------------------------------------------------

def _two_camera_venue():
    import copy
    venue = copy.deepcopy(VENUE)
    venue["cameras"].append({
        "id": "cam-b", "name": "B", "enabled": True,
        "source": "rtsp://h/2", "source_kind": "rtsp",
        "detector": {"engine": "onnx", "model": "m.onnx",
                     "classes": ["person"], "conf": 0.4},
        "record_enabled": False,
        "grid": {"rows": 18, "cols": 22}, "zones": [],
    })
    return venue


def test_save_rejects_when_archive_changed_after_open(tmp_path):
    """向导打开后档案被别的写入方改过 → 拒绝覆盖，磁盘版本逐字节保留。"""
    import threading
    import urllib.error
    import urllib.request

    from scam.win11_setup import SetupServer, SetupState

    rule = {"template": "enter-dwell", "severity": "high", "cls": "person"}
    cfg = tmp_path / "cameras.json"
    venue = _two_camera_venue()
    cfg.write_text(json.dumps(venue, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    opened = json.loads(cfg.read_text(encoding="utf-8"))

    state = SetupState(str(cfg), "tok", existing_venue=opened,
                       reconfigure=True, default_model_path=None,
                       handoff_url=None)
    server = SetupServer(state)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # 第二个写入方：给 B 加规则
        second = json.loads(json.dumps(opened))
        second["cameras"][1]["zones"] = [{"id": "ruleB", "cells": [5],
                                          "rules": [rule]}]
        cfg.write_text(json.dumps(second, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        disk_after = cfg.read_bytes()

        payload = {"camera_id": "cam-a", "name": "A-renamed",
                   "source": "rtsp://h/1", "source_kind": "rtsp",
                   "monitor_only": False, "detector_model": "m.onnx",
                   "record_enabled": False}
        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/setup" % server.server_address[1],
            data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json",
                     "X-Setup-Token": "tok"})
        with pytest.raises(urllib.error.HTTPError) as info:
            urllib.request.urlopen(req, timeout=10)
        assert info.value.code == 400
        assert "E-W11-005" in info.value.read().decode("utf-8")

        assert cfg.read_bytes() == disk_after, "磁盘必须是第二写入方的版本"
        final = json.loads(cfg.read_text(encoding="utf-8"))
        assert final["cameras"][1]["zones"][0]["id"] == "ruleB"
        assert final["cameras"][0]["name"] == "A", "A 不应被改名"
    finally:
        server.shutdown()
        server.server_close()


def test_save_succeeds_without_concurrent_change(tmp_path):
    """没有并发修改时保存照常成功。"""
    import threading
    import urllib.request

    from scam.win11_setup import SetupServer, SetupState

    cfg = tmp_path / "cameras.json"
    venue = _two_camera_venue()
    cfg.write_text(json.dumps(venue, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    state = SetupState(str(cfg), "tok",
                       existing_venue=json.loads(cfg.read_text(encoding="utf-8")),
                       reconfigure=True, default_model_path=None,
                       handoff_url=None)
    server = SetupServer(state)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        payload = {"camera_id": "cam-a", "name": "A-renamed",
                   "source": "rtsp://h/1", "source_kind": "rtsp",
                   "monitor_only": False, "detector_model": "m.onnx",
                   "record_enabled": False}
        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/setup" % server.server_address[1],
            data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json",
                     "X-Setup-Token": "tok"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
        final = json.loads(cfg.read_text(encoding="utf-8"))
        assert final["cameras"][0]["name"] == "A-renamed"
    finally:
        server.shutdown()
        server.server_close()
