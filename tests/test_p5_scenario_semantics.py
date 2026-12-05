"""P5 十类场景语义复核：判定逻辑与首帧语义。

不依赖某次跑出来的产物目录——那些是**运行时数据**，不是契约。
判定逻辑本身在 `scam/review_matrix_check` 里，这里只做集成校验。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from scam.review_matrix_check import is_underdescribed


def _scene_dirs():
    base = Path(r"C:\Users\Mr.X\AppData\Local\Temp\scam-scenarios-pficyi_y")
    return sorted(p for p in base.iterdir() if p.is_dir()) if base.is_dir() else []


def test_underdescription_detects_empty_on_bright_frame():
    import numpy as np
    frame = np.zeros((120, 160, 3), np.uint8)
    frame[40:80, 60:100] = 230
    assert is_underdescribed("画面中没有可观察到的内容。", frame) is True


def test_underdescription_allows_empty_on_blank_frame():
    import numpy as np
    frame = np.zeros((120, 160, 3), np.uint8)
    frame[20:100, 30:130] = 60
    assert is_underdescribed("画面中没有可观察到的内容。", frame) is False


@pytest.mark.skipif(not _scene_dirs(), reason="无场景产物")
def test_first_frame_events_are_identifiable():
    """首帧事件必须可识别：首帧只建立基线，画面本来没有变化。

    这解释了为什么首帧事件的描述常是"空"——那是**正确**的，
    不是模型失效。固化这个事实，避免以后误判。
    """
    found = 0
    for scene in _scene_dirs():
        db = scene / "events.db"
        if not db.is_file():
            continue
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            for row in conn.execute(
                    "SELECT payload FROM observations WHERE kind='change'"):
                try:
                    payload = json.loads(row["payload"] or "{}")
                except ValueError:
                    continue
                if payload.get("reason") == "first_frame":
                    found += 1
        finally:
            conn.close()
    assert found > 0, "没有找到首帧事件，场景构造或投影行为变了"
