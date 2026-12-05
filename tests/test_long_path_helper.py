# -*- coding: utf-8 -*-
"""Windows 长路径 \\?\\ 统一写入辅助函数与 >150 字符路径提示测试。"""

from __future__ import annotations

import os

from scam.blob_store import put_blob, read_verified
from scam.platform import (
    collect_path_length_warnings,
    is_windows,
    to_long_path,
    write_bytes_atomic,
)
from scam.win11_convergence import ConvergenceRuntime


def test_to_long_path_adds_extended_prefix_on_windows():
    raw = r"D:\deep\folder\file.bin"
    res = to_long_path(raw)
    if is_windows():
        assert res == r"\\?\D:\deep\folder\file.bin"
        assert to_long_path(res) == res
        unc = to_long_path(r"\\server\share\folder\file.bin")
        assert unc == r"\\?\UNC\server\share\folder\file.bin"
    else:
        assert os.path.isabs(res)


def test_unified_write_helper_and_blob_store_handle_over_260_chars(tmp_path):
    deep_sub = os.path.join(*(["segment_" + ("a" * 25)] * 8))
    deep_dir = os.path.join(str(tmp_path), deep_sub)
    target = os.path.join(deep_dir, "payload.bin")
    assert len(target) > 265

    written = write_bytes_atomic(target, b"hello-long-path")
    assert os.path.isfile(to_long_path(written))
    with open(to_long_path(target), "rb") as f:
        assert f.read() == b"hello-long-path"

    digest, rel, created = put_blob(deep_dir, b"\xff\xd8\xff\xe0jpeg-content")
    assert created is True
    blob_full = os.path.join(deep_dir, *rel.split("/"))
    status, content = read_verified(blob_full, digest)
    assert status == "ok"
    assert content == b"\xff\xd8\xff\xe0jpeg-content"


def test_path_length_over_150_chars_produces_warning(tmp_path):
    short_dir = r"D:\scam\data"
    assert collect_path_length_warnings(data_dir=short_dir, recording_root=short_dir) == []

    pad = max(60, 170 - len(str(tmp_path)))
    long_data = os.path.join(str(tmp_path), "d" * pad)
    long_rec = os.path.join(str(tmp_path), "r" * pad)
    assert len(long_data) > 150
    warnings = collect_path_length_warnings(
        data_dir=long_data, recording_root=long_rec
    )
    assert len(warnings) == 2
    assert any("数据目录" in w and "150" in w for w in warnings)
    assert any("录像目录" in w and "150" in w for w in warnings)

    db_path = os.path.join(long_data, "events-v3.db")
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=db_path,
        adapter_factory=lambda camera: None,
    )
    try:
        snap = runtime.health_snapshot()
        assert snap.get("path_warnings"), "超过 150 字符时 health_snapshot 应包含路径提示"
        assert any("150" in w for w in snap["path_warnings"])
    finally:
        runtime.store.close()
