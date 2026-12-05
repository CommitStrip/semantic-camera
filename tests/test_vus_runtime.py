"""VUS 随包身份测试：清单哈希、提交、缺失与篡改都必须拒绝。"""

from __future__ import annotations

import hashlib
import json
import sys

import pytest

import scam.vus_runtime as runtime


def _make_vendor(tmp_path, *, commit=runtime.VUS_TESTED_COMMIT, files=None):
    vendor = tmp_path / "_vendor"
    root = vendor / "vus"
    root.mkdir(parents=True)
    payload = files or {"__init__.py": "__version__='1.0.0'\n",
                        "source.py": "class FrameSource: pass\n"}
    digests = {}
    for rel, text in payload.items():
        path = root / rel
        path.write_text(text, encoding="utf-8")
        digests[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    (vendor / runtime.MANIFEST_NAME).write_text(json.dumps({
        "commit": commit, "files": digests}), encoding="utf-8")
    return root


def test_verify_bundled_accepts_matching_manifest(tmp_path):
    root = _make_vendor(tmp_path)
    manifest = runtime.verify_bundled(root)
    assert manifest["commit"] == runtime.VUS_TESTED_COMMIT


def test_verify_bundled_rejects_wrong_commit(tmp_path):
    root = _make_vendor(tmp_path, commit="deadbeef")
    with pytest.raises(runtime.VusContractError, match="清单提交不符"):
        runtime.verify_bundled(root)


def test_verify_bundled_rejects_tampered_source(tmp_path):
    root = _make_vendor(tmp_path)
    (root / "source.py").write_text("class FrameSource: pass  # tampered\n",
                                    encoding="utf-8")
    with pytest.raises(runtime.VusContractError, match="源码哈希不符"):
        runtime.verify_bundled(root)


def test_verify_bundled_rejects_missing_file(tmp_path):
    root = _make_vendor(tmp_path)
    (root / "source.py").unlink()
    with pytest.raises(runtime.VusContractError, match="源码缺失"):
        runtime.verify_bundled(root)


def test_verify_bundled_rejects_missing_manifest(tmp_path):
    root = _make_vendor(tmp_path)
    (tmp_path / "_vendor" / runtime.MANIFEST_NAME).unlink()
    with pytest.raises(runtime.VusContractError, match="缺少 VUS 清单"):
        runtime.verify_bundled(root)


def test_verify_bundled_rejects_non_python_entry(tmp_path):
    root = _make_vendor(tmp_path, files={"../escape.py": "x=1\n"})
    with pytest.raises(runtime.VusContractError):
        runtime.verify_bundled(root)


def test_bundled_root_none_without_meipass(monkeypatch):
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert runtime.bundled_root() is None
