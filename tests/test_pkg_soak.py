"""发行包验收脚本：只测可离线验证的纯逻辑。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.pkg_soak as pkg


def test_free_port_is_usable():
    port = pkg._free_port()
    assert 1024 < port < 65536


def test_write_venue_requires_non_empty_cameras(tmp_path):
    """场所档案必须有相机：空数组会被入口拒绝（fail-closed）。"""
    config = tmp_path / "venue.json"
    venue = pkg._write_venue(config, tmp_path / "v.mp4")
    assert venue["cameras"], "写出的档案不得是空相机列表"
    assert venue["cameras"][0]["source"].endswith("v.mp4")
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["version"] == "0.3"


def test_find_exe_missing_returns_none(tmp_path):
    assert pkg._find_exe(tmp_path) is None


def test_find_exe_finds_first(tmp_path):
    (tmp_path / "app.exe").write_bytes(b"stub")
    found = pkg._find_exe(tmp_path)
    assert found is not None and found.name == "app.exe"


def test_tail_reads_last_lines(tmp_path):
    path = tmp_path / "log.txt"
    path.write_text("a\nb\nc\nd\n", encoding="utf-8")
    tail = pkg._tail(path, lines=2)
    assert tail.splitlines() == ["c", "d"]


def test_tail_missing_file_returns_empty(tmp_path):
    assert pkg._tail(tmp_path / "nope.txt") == ""


def test_run_reports_missing_exe(tmp_path):
    """包里没有 exe 时如实返回错误，不伪造成功。"""
    report = pkg.run(tmp_path, tmp_path / "v.mp4", seconds=1)
    assert report["ok"] is False
    assert report["error"] == "exe_not_found"
