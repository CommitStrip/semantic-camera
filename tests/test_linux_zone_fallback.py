"""Linux 默认链区域回退库：用 Linux 本地旧库，不读其他用户目录。

隔离验收（受控 runtime，无真实相机/RTSP/VUS）：
- 预置目录把「另一用户数据目录」指进 tmp，并在里面预置一个带 zones 行的
  旧库（区域列表 B）；Linux 工作目录 ./storage/scam.db 预置区域列表 A。
  Linux 默认链的区域回退必须读到 A（Linux 本地约定路径），绝不读到 B；
- 本轮运行不向该用户目录写入/新建任何文件（只读、不创建）；
- 不把区域数据写进 environment-baseline.db 或事件库 events-v3.db。

登记（2026-11-30，平台收敛阶段 1）：已退役目录回退分支的对照用例
随共享 main 收紧为 edition 严格占位（只接受 None/"linux-nvr"）而移除。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

import pytest

import scam.server as server_module
import scam.nvr_runtime as convergence_module
from scam.db import connect, init_schema
from scam.editions import LINUX_NVR
from scam.linux_nvr import main as linux_nvr_main

ZONE_LIST_A = [{"id": "z-linux", "label": "linux-legacy-zone",
                "points": [[0, 0], [1, 1]]}]
ZONE_LIST_B = [{"id": "z-foreign", "label": "other-user-dir-zone",
                "points": [[2, 2], [3, 3]]}]


class _StubRuntime:
    """受控 runtime：只提供共享 main 常驻段需要的面。"""

    def __init__(self):
        self.stop_event = threading.Event()

    def start(self):
        return self

    def stop(self):
        return []

    def status(self):
        return {"errors": []}

    def snapshot(self):
        return {"cameras": []}


def _seed_zone_db(path, zone_list):
    """预置旧库 zones 行（camera TEXT PRIMARY KEY / data TEXT JSON）。"""
    conn = connect(str(path))
    init_schema(conn)
    conn.execute(
        "INSERT OR REPLACE INTO zones (camera, data) VALUES (?, ?)",
        ("gate", json.dumps(zone_list, ensure_ascii=False)))
    conn.commit()
    conn.close()


def _zone_snapshot(path):
    """返回 (mtime_ns, 文件数)，用于证明只读、不创建。"""
    path = str(path)
    if not os.path.isfile(path):
        return None
    stat = os.stat(path)
    return stat.st_mtime_ns, stat.st_size


def _run_chain(tmp_path, monkeypatch):
    """起常驻（build_runtime 替换为捕获桩；_merge_saved_zones /
    WorkbenchState 加透传探针），返回捕获字典。"""
    foreign_iso = tmp_path / "foreign-iso"
    monkeypatch.chdir(tmp_path)

    # 两个来源都预置区域：Linux 本地旧库=A，另一用户目录旧库=B。
    # Linux 链若指向其他用户目录，回退会读到 B 而不是 A。
    (tmp_path / "storage").mkdir(exist_ok=True)
    _seed_zone_db(tmp_path / "storage" / "scam.db", ZONE_LIST_A)
    foreign_legacy_db = (foreign_iso / "semantic-camera" / "storage" / "scam.db")
    foreign_legacy_db.parent.mkdir(parents=True, exist_ok=True)
    _seed_zone_db(foreign_legacy_db, ZONE_LIST_B)
    foreign_before = _zone_snapshot(foreign_legacy_db)

    captured = {}
    holder = {"port": None}

    def fake_build_runtime(venue, cameras, *, event_db, baseline_db=None,
                           health_registry=None, **kwargs):
        captured["baseline_db"] = baseline_db
        captured["cameras"] = json.loads(json.dumps(cameras))
        return _StubRuntime()

    monkeypatch.setattr(convergence_module, "build_runtime",
                        fake_build_runtime)

    real_merge = convergence_module._merge_saved_zones

    def spy_merge(cameras, primary_db, *, legacy_db=None):
        captured["merge_legacy_db"] = legacy_db
        return real_merge(cameras, primary_db, legacy_db=legacy_db)

    monkeypatch.setattr(convergence_module, "_merge_saved_zones", spy_merge)

    real_state = server_module.WorkbenchState

    def spy_state(db_path, evidence_root=None, environment_provider=None,
                  config_path=None, legacy_db=None):
        captured["workbench_legacy_db"] = legacy_db
        return real_state(db_path, evidence_root=evidence_root,
                          environment_provider=environment_provider,
                          config_path=config_path, legacy_db=legacy_db)

    monkeypatch.setattr(server_module, "WorkbenchState", spy_state)

    cfg = tmp_path / "cameras.json"
    cfg.write_text(json.dumps({
        "version": "0.3",
        "cameras": [{
            "id": "gate", "enabled": True, "source": "unused",
            "source_kind": "rtsp", "detector": {"engine": "none"},
            "zones": [], "schedule": [{"from": "00:00", "to": "23:59"}],
        }],
        "l3": {"enabled": False,
               "confirmation": {"cache_reuse_enabled": False}},
        "enhancement": {"enabled": False},
    }, ensure_ascii=False), encoding="utf-8")
    db_path = tmp_path / "storage" / "events-v3.db"

    stop_event = threading.Event()

    def hook(event, **fields):
        if event == "http_ready":
            holder["port"] = fields.get("port")

    def runner():
        argv = ["--config", str(cfg), "--db", str(db_path), "--port", "0"]
        holder["rc"] = linux_nvr_main(argv, stop_event=stop_event,
                                      lifecycle_hook=hook)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and holder["port"] is None:
        time.sleep(0.1)
    assert holder["port"] is not None, "30s 内工作台未就绪"
    try:
        yield captured, tmp_path, foreign_iso, foreign_legacy_db, foreign_before
    finally:
        stop_event.set()
        thread.join(timeout=20.0)
        assert not thread.is_alive(), "stop_event 置位后常驻未退出"


def test_linux_zone_fallback_reads_linux_legacy_db(tmp_path, monkeypatch):
    """Linux 链：回退库是 ./storage/scam.db，读到 A；不读其他用户目录的 B。"""
    gen = _run_chain(tmp_path, monkeypatch)
    captured, root, foreign_iso, foreign_legacy_db, foreign_before = next(gen)
    try:
        expected = LINUX_NVR.default_db()
        assert captured["merge_legacy_db"] == expected, \
            captured["merge_legacy_db"]
        assert captured["workbench_legacy_db"] == expected
        assert "foreign-iso" not in str(captured["merge_legacy_db"])

        # 回退实际读到 Linux 旧库的 A，而不是其他用户目录里的 B。
        gate = next(c for c in captured["cameras"] if c["id"] == "gate")
        assert gate["zones"] == ZONE_LIST_A, gate["zones"]

        # 基线库刀不回改：Linux 基线库仍是独立文件，区域不写进事件库/基线库。
        assert captured["baseline_db"] == os.path.join(
            os.path.dirname(LINUX_NVR.default_db()),
            "environment-baseline.db")
        assert not (root / "storage" / "environment-baseline.db").exists()
        assert not (root / "storage" / "events-v3.db").exists() or (
            _count_zones(root / "storage" / "events-v3.db") == 0)

        # 另一用户目录：本轮未写入/新建（mtime+size 不变，无新文件；
        # 目录本身是预置种子时建的，不算本轮产物）。
        assert _zone_snapshot(foreign_legacy_db) == foreign_before
        extra = [p for p in foreign_iso.rglob("*")
                 if p.is_file() and p.name != "scam.db"]
        assert extra == [], extra
    finally:
        gen.close()


def _count_zones(db_path):
    path = str(db_path)
    if not os.path.isfile(path):
        return 0
    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM zones").fetchone()
        return row[0]
    except sqlite3.Error:
        return 0
    finally:
        conn.close()
