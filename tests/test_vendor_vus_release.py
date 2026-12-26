from __future__ import annotations

import subprocess

import pytest

from scripts import vendor_vus


def _fake_source_root(path):
    path.mkdir()
    for name in vendor_vus.MODULES:
        (path / name).write_text("source", encoding="utf-8")
    return path


def test_vendor_accepts_explicit_source_at_pinned_commit(tmp_path, monkeypatch):
    source = _fake_source_root(tmp_path / "vus")
    monkeypatch.setattr(
        vendor_vus.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, stdout=vendor_vus.TESTED_COMMIT + "\n", stderr=""
        ),
    )

    result = vendor_vus.vendor(tmp_path / "backend", source_root=source)

    assert (tmp_path / "backend" / "_vendor" / "vus" / "source.py").is_file()
    assert result["files"] == 4


def test_vendor_rejects_explicit_source_at_wrong_commit(tmp_path, monkeypatch):
    source = _fake_source_root(tmp_path / "vus")
    monkeypatch.setattr(
        vendor_vus.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, stdout="0" * 40 + "\n", stderr=""
        ),
    )

    with pytest.raises(SystemExit, match="VUS 提交不符"):
        vendor_vus.vendor(tmp_path / "backend", source_root=source)

    assert not (tmp_path / "backend" / "_vendor").exists()


def test_vendor_requires_vus_checkout_when_no_source_is_supplied(monkeypatch):
    monkeypatch.setattr(vendor_vus.importlib.util, "find_spec", lambda _name: None)

    with pytest.raises(SystemExit, match="缺少 VUS 源码检出"):
        vendor_vus.resolve_source()
