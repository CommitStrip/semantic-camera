"""第 41 轮：区域保存/恢复一致性、清空语义、网格校验。

三个缺陷：
1. 工作台写 event_db，启动恢复读 WIN11_WORKSTATION.default_db() —— 保存的
   区域读不回来，检测器按档案旧区域运行。
2. _merge_saved_zones 只在 saved 非空时覆盖 —— 用户清空后重启又被档案旧区域
   填回，旧规则继续触发。
3. zone_config/save_zones 在 monitor 缺失时用默认 18x22 —— 与相机档案的
   实际网格（如 12x16）不一致，越界索引被当成合法。
"""
from __future__ import annotations

import json
import os
import sqlite3

import pytest

from scam import win11_convergence as wc
from scam.convergence_detection import CameraDetection
from scam.db import init_schema
from scam.server import WorkbenchState


ZONE_DRAWN = [{"id": "drawn", "cells": [0, 1, 2, 3]}]
ZONE_PROFILE = [{"id": "profile", "cells": [100, 101]}]


def _venue(rows=18, cols=22, zones=None):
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
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    init_schema(conn)
    conn.commit()
    conn.close()


def _write_venue(path, venue):
    with open(str(path), "w", encoding="utf-8") as fh:
        json.dump(venue, fh, ensure_ascii=False)
    return str(path)


def _workbench(db_path, venue_path):
    return WorkbenchState(str(db_path), config_path=str(venue_path))


# ---- 1. 保存与恢复同一份记录 -------------------------------------------

def test_saved_zones_survive_restart_from_same_db(tmp_path):
    """工作台保存到 event_db，启动恢复必须读同一个库。"""
    db = tmp_path / "events.db"
    _prep(db)
    vp = _write_venue(tmp_path / "v.json", _venue(zones=ZONE_PROFILE))
    wb = _workbench(db, vp)
    wb.save_zones("cam-a", ZONE_DRAWN)

    cameras = json.loads(json.dumps(_venue(zones=ZONE_PROFILE)))["cameras"]
    wc._merge_saved_zones(cameras, str(db))
    assert [z["id"] for z in cameras[0]["zones"]] == ["drawn"]


def test_custom_db_wins_over_legacy(tmp_path):
    """自定义 --db：本次实例的库优先于旧库。"""
    custom = tmp_path / "custom.db"
    legacy = tmp_path / "legacy.db"
    _prep(custom)
    _prep(legacy)
    vp = _write_venue(tmp_path / "v.json", _venue(zones=ZONE_PROFILE))
    _workbench(custom, vp).save_zones("cam-a", ZONE_DRAWN)
    _workbench(legacy, vp).save_zones("cam-a", ZONE_PROFILE)

    cameras = json.loads(json.dumps(_venue(zones=ZONE_PROFILE)))["cameras"]
    wc._merge_saved_zones(cameras, str(custom), legacy_db=str(legacy))
    assert [z["id"] for z in cameras[0]["zones"]] == ["drawn"]


def test_upgrade_falls_back_to_legacy_per_camera(tmp_path):
    """本次库没有该相机的行时，逐相机回退旧库（迁移场景）。"""
    custom = tmp_path / "custom.db"
    legacy = tmp_path / "legacy.db"
    _prep(custom)
    _prep(legacy)
    vp = _write_venue(tmp_path / "v.json", _venue(zones=[{"id": "archive",
                                                          "cells": [5]}]))
    _workbench(custom, vp).save_zones("cam-other", ZONE_DRAWN)
    _workbench(legacy, vp).save_zones("cam-a", ZONE_PROFILE)

    cameras = json.loads(json.dumps(_venue(zones=[{"id": "archive",
                                                   "cells": [5]}])))["cameras"]
    wc._merge_saved_zones(cameras, str(custom), legacy_db=str(legacy))
    assert [z["id"] for z in cameras[0]["zones"]] == ["profile"]


# ---- 2. 已保存空列表 vs 从未保存 ---------------------------------------

def test_explicit_empty_list_clears_archive_zones(tmp_path):
    """用户清空全部区域后重启必须保持为零个区域。"""
    db = tmp_path / "events.db"
    _prep(db)
    vp = _write_venue(tmp_path / "v.json", _venue(zones=ZONE_PROFILE))
    _workbench(db, vp).save_zones("cam-a", [])

    cameras = json.loads(json.dumps(_venue(zones=ZONE_PROFILE)))["cameras"]
    wc._merge_saved_zones(cameras, str(db))
    assert cameras[0]["zones"] == []


def test_never_saved_still_loads_archive_zones(tmp_path):
    """从未保存过区域的相机仍加载档案区域。"""
    db = tmp_path / "events.db"
    _prep(db)
    vp = _write_venue(tmp_path / "v.json", _venue(zones=ZONE_PROFILE))
    _workbench(db, vp).save_zones("cam-other", [])

    cameras = json.loads(json.dumps(_venue(zones=ZONE_PROFILE)))["cameras"]
    wc._merge_saved_zones(cameras, str(db))
    assert [z["id"] for z in cameras[0]["zones"]] == ["profile"]


# ---- 3. 网格校验 -------------------------------------------------------

def test_zone_config_uses_camera_grid_not_default(tmp_path):
    """12x16 相机回显 12x16，不是默认 18x22。"""
    db = tmp_path / "events.db"
    _prep(db)
    vp = _write_venue(tmp_path / "v.json", _venue(rows=12, cols=16))
    cfg = _workbench(db, vp).zone_config("cam-a")
    assert cfg["grid"] == {"rows": 12, "cols": 16}


def test_save_zones_accepts_last_cell_and_rejects_one_past(tmp_path):
    """格子 191 合法，192 越界且保留上一次有效配置。"""
    db = tmp_path / "events.db"
    _prep(db)
    vp = _write_venue(tmp_path / "v.json", _venue(rows=12, cols=16))
    wb = _workbench(db, vp)
    ok = wb.save_zones("cam-a", [{"id": "z191", "cells": [191]}])
    assert [z["cells"] for z in ok["zones"]] == [[191]]

    with pytest.raises(ValueError):
        wb.save_zones("cam-a", [{"id": "z192", "cells": [192]}])
    after = wb.zone_config("cam-a")
    assert [z["cells"] for z in after["zones"]] == [[191]]


def test_detector_loads_same_grid_and_matches_corner_cell(tmp_path):
    """重启后检测器网格与工作台一致，右下角命中 191。"""
    db = tmp_path / "events.db"
    _prep(db)
    vp = _write_venue(tmp_path / "v.json", _venue(rows=12, cols=16))
    _workbench(db, vp).save_zones("cam-a", [{"id": "z191", "cells": [191]}])

    cameras = json.loads(json.dumps(_venue(rows=12, cols=16)))["cameras"]
    wc._merge_saved_zones(cameras, str(db))
    det = CameraDetection(cameras[0])
    assert (det.grid.rows, det.grid.cols) == (12, 16)
    cell = det.grid.cell_of(0.97, 0.97)
    assert cell == 191
    assert [z["id"] for z in det.zones if cell in z["cells"]] == ["z191"]


def test_default_grid_camera_still_works(tmp_path):
    """18x22 默认相机回归。"""
    db = tmp_path / "events.db"
    _prep(db)
    vp = _write_venue(tmp_path / "v.json", _venue())
    wb = _workbench(db, vp)
    assert wb.zone_config("cam-a")["grid"] == {"rows": 18, "cols": 22}
    wb.save_zones("cam-a", [{"id": "zl", "cells": [395]}])

    cameras = json.loads(json.dumps(_venue()))["cameras"]
    wc._merge_saved_zones(cameras, str(db))
    det = CameraDetection(cameras[0])
    assert (det.grid.rows, det.grid.cols) == (18, 22)
    cell = det.grid.cell_of(0.97, 0.97)
    assert cell == 395
    assert [z["id"] for z in det.zones if cell in z["cells"]] == ["zl"]
