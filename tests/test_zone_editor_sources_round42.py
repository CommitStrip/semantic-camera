"""第 42 轮：区域编辑器回显与启动恢复必须同源。

缺陷：zone_config() 只查本次实例库，无行即返回 []；而启动恢复按
本次库 → 旧库 → 档案解析。于是检测器按 A 运行、编辑器却显示空，操作员
新增一个区域并保存后，页面提交整份列表，A 及其规则被覆盖掉。
"""
from __future__ import annotations

import json
import os
import sqlite3

from scam import win11_convergence as wc
from scam.convergence_detection import CameraDetection
from scam.db import init_schema
from scam.event_store import EventStore
from scam.server import WorkbenchState

RULE = {"template": "enter-dwell", "severity": "high", "cls": "person"}
ZONE_A = [{"id": "zoneA", "name": "A", "cells": [10, 11], "rules": [RULE]}]
ZONE_B = [{"id": "zoneB", "name": "B", "cells": [200, 201], "rules": []}]
ZONE_C = [{"id": "zoneC", "name": "C", "cells": [50], "rules": []}]


def _venue(zones=None, rows=18, cols=22):
    return {
        "version": "0.3", "policy_defaults": "generic",
        "venue": "win11-workstation", "l3": {"enabled": False},
        "recording": {"enabled": False},
        "cameras": [{
            "id": "cam-a", "name": "A", "enabled": True,
            "source": "rtsp://h/1", "source_kind": "rtsp",
            "detector": {"engine": "onnx", "model": "m.onnx",
                         "classes": ["person"], "conf": 0.4},
            "record_enabled": False,
            "grid": {"rows": rows, "cols": cols},
            "zones": zones or [],
        }],
    }


def _prep(db_path):
    """用**生产初始化**建库：Win11 运行时走 EventStore，不是 db.init_schema。

    第 44 轮：此前这里用 db.init_schema()，它建了 zones 表；而生产入口
    用 EventStore 建库，那张表当时并不存在。测试因此长期掩盖了
    「全新事件库缺 zones 表 → 首次保存区域失败」这个真实缺陷。
    """
    EventStore(str(db_path)).close()


def _write(tmp_path, venue):
    path = str(tmp_path / "venue.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(venue, fh, ensure_ascii=False)
    return path


def _wb(db, vp, legacy=None):
    return WorkbenchState(str(db), config_path=str(vp),
                          legacy_db=str(legacy) if legacy else None)


def _entry_legacy_db():
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    from scam.editions import WIN11_WORKSTATION
    return str(WIN11_WORKSTATION.default_db())



def _restore(db, vp, legacy=None):
    venue = json.load(open(str(vp), encoding="utf-8"))
    cameras = json.loads(json.dumps(venue))["cameras"]
    wc._merge_saved_zones(cameras, str(db),
                          legacy_db=str(legacy) if legacy else None)
    return cameras


def _hit(det, wanted):
    rows, cols = det.grid.rows, det.grid.cols
    r, c = divmod(wanted, cols)
    nx, ny = (c + 0.5) / cols, (r + 0.5) / rows
    cell = det.grid.cell_of(nx, ny)
    return cell, [z["id"] for z in det.zones if cell in z["cells"]]


# ---- 场景 1：档案 -------------------------------------------------------

def test_editor_shows_archive_zones_when_databases_have_no_row(tmp_path):
    db = tmp_path / "e.db"
    legacy = tmp_path / "l.db"
    _prep(db)
    _prep(legacy)
    vp = _write(tmp_path, _venue(ZONE_A))
    cfg = _wb(db, vp, legacy).zone_config("cam-a")
    assert [z["id"] for z in cfg["zones"]] == ["zoneA"]
    assert cfg["zone_source"] == "archive"
    assert cfg["zones"][0]["cells"] == [10, 11]
    assert cfg["zones"][0]["rules"][0]["template"] == "enter-dwell"


def test_archive_zones_survive_adding_a_new_zone(tmp_path):
    """编辑器显示 A → 新增 B 保存 → 重启后 A 与 B 都命中。"""
    db = tmp_path / "e.db"
    legacy = tmp_path / "l.db"
    _prep(db)
    _prep(legacy)
    vp = _write(tmp_path, _venue(ZONE_A))
    wb = _wb(db, vp, legacy)
    cfg = wb.zone_config("cam-a")
    wb.save_zones("cam-a", list(cfg["zones"]) + ZONE_B)

    det = CameraDetection(_restore(db, vp, legacy)[0])
    assert _hit(det, 10)[1] == ["zoneA"]
    assert _hit(det, 200)[1] == ["zoneB"]
    rules = next(z["rules"] for z in det.zones if z["id"] == "zoneA")
    assert rules[0]["template"] == "enter-dwell"


# ---- 场景 2：升级 -------------------------------------------------------

def test_editor_shows_legacy_zones_before_migration(tmp_path):
    db = tmp_path / "e.db"
    legacy = tmp_path / "l.db"
    _prep(db)
    _prep(legacy)
    vp = _write(tmp_path, _venue(ZONE_C))
    _wb(legacy, vp, legacy).save_zones("cam-a", ZONE_A)

    cfg = _wb(db, vp, legacy).zone_config("cam-a")
    assert [z["id"] for z in cfg["zones"]] == ["zoneA"]
    assert cfg["zone_source"].startswith("db:")


def test_legacy_zones_survive_adding_a_new_zone(tmp_path):
    db = tmp_path / "e.db"
    legacy = tmp_path / "l.db"
    _prep(db)
    _prep(legacy)
    vp = _write(tmp_path, _venue(ZONE_C))
    _wb(legacy, vp, legacy).save_zones("cam-a", ZONE_A)
    wb = _wb(db, vp, legacy)
    cfg = wb.zone_config("cam-a")
    wb.save_zones("cam-a", list(cfg["zones"]) + ZONE_B)

    cameras = _restore(db, vp, legacy)
    det = CameraDetection(cameras[0])
    assert sorted(z["id"] for z in det.zones) == ["zoneA", "zoneB"]
    assert _hit(det, 10)[1] == ["zoneA"]
    assert _hit(det, 200)[1] == ["zoneB"]
    # 工作台回显与检测器一致
    assert sorted(z["id"] for z in _wb(db, vp, legacy).zone_config("cam-a")["zones"]) \
        == ["zoneA", "zoneB"]


# ---- 场景 3：清空 -------------------------------------------------------

def test_explicit_empty_clears_every_layer(tmp_path):
    db = tmp_path / "e.db"
    legacy = tmp_path / "l.db"
    _prep(db)
    _prep(legacy)
    vp = _write(tmp_path, _venue(ZONE_C))
    _wb(legacy, vp, legacy).save_zones("cam-a", ZONE_A)
    _wb(db, vp, legacy).save_zones("cam-a", [])

    cfg = _wb(db, vp, legacy).zone_config("cam-a")
    assert cfg["zones"] == []
    assert cfg["zone_source"].startswith("db:")

    det = CameraDetection(_restore(db, vp, legacy)[0])
    assert det.zones == []
    assert _hit(det, 10)[1] == []
    assert _hit(det, 50)[1] == []


# ---- 共享解析器 ---------------------------------------------------------

def test_unreadable_db_falls_through_to_archive(tmp_path):
    """库文件不存在时不能把"读失败"当成"没有记录"以外的语义。"""
    vp = _write(tmp_path, _venue(ZONE_A))
    cfg = _wb(tmp_path / "missing.db", vp, tmp_path / "missing2.db") \
        .zone_config("cam-a")
    assert [z["id"] for z in cfg["zones"]] == ["zoneA"]
    assert cfg["zone_source"] == "archive"


def test_never_saved_camera_keeps_archive_untouched(tmp_path):
    """三层都无记录时，不往相机配置里塞空数组。"""
    db = tmp_path / "e.db"
    _prep(db)
    vp = _write(tmp_path, _venue([]))
    venue = json.load(open(str(vp), encoding="utf-8"))
    cameras = json.loads(json.dumps(venue))["cameras"]
    cameras[0].pop("zones", None)
    wc._merge_saved_zones(cameras, str(db))
    assert "zones" not in cameras[0]


# ---- 第 43 轮：入口差异 ------------------------------------------------

def test_entry_passes_legacy_db_to_workbench():
    """主入口必须显式把旧库路径交给工作台（第 43 轮根因）。"""
    src = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "scam", "convergence_cli.py"),
        encoding="utf-8").read()
    assert "legacy_zone_db = WIN11_WORKSTATION.default_db()" in src
    # 至少两处：启动恢复 + WorkbenchState。重启路径（热重建运行时）
    # 也要把同一个旧库路径传下去，所以后来多了一处——这条约束只会更严，
    # 不该因为数量变化就判失败。锁"≥2"而不是"==2"。
    assert src.count("legacy_db=legacy_zone_db") >= 2, (
        "启动恢复、WorkbenchState 与重启路径都要用同一个旧库路径")


def test_workbench_does_not_guess_legacy_db():
    """工作台不得再 try 导入 WIN11_WORKSTATION（模块并不导出）。"""
    src = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "scam", "server.py"),
        encoding="utf-8").read()
    assert "from .win11_convergence import WIN11_WORKSTATION" not in src


def test_module_does_not_export_workstation():
    """固定事实：win11_convergence 不导出 WIN11_WORKSTATION。"""
    assert not hasattr(wc, "WIN11_WORKSTATION"), (
        "若改为导出，请重新评估工作台的猜路径回退")


def test_entry_constructed_workbench_reads_legacy(monkeypatch, tmp_path):
    """按主入口方式构造（只传 legacy_db），旧库的 A 必须被读到。"""
    db = tmp_path / "e.db"
    legacy = tmp_path / "l.db"
    _prep(db)
    _prep(legacy)
    vp = _write(tmp_path, _venue(ZONE_C))
    _wb(legacy, vp, legacy).save_zones("cam-a", ZONE_A)

    cfg = _wb(db, vp, str(legacy)).zone_config("cam-a")
    assert [z["id"] for z in cfg["zones"]] == ["zoneA"]
    assert cfg["zone_source"].startswith("db:")


def test_workbench_without_legacy_db_skips_it_explicitly(tmp_path):
    """不传 legacy_db 就是不查旧库——这是显式行为，不是静默失败。"""
    db = tmp_path / "e.db"
    _prep(db)
    vp = _write(tmp_path, _venue(ZONE_C))
    wb = WorkbenchState(str(db), config_path=str(vp))
    assert wb._zone_dbs() == [str(db)]
