"""发行包 VUS 内置合同：构建后包内必须带精简运行时与哈希清单。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.vendor_vus import TESTED_COMMIT, vendor


def test_vendor_writes_runtime_and_manifest(tmp_path):
    result = vendor(tmp_path)
    root = Path(result["vendor"])
    assert (root / "vus" / "source.py").is_file()
    assert (root / "vus" / "smart_pipeline.py").is_file()
    assert (root / "vus" / "io_utils.py").is_file()
    init_text = (root / "vus" / "__init__.py").read_text(encoding="utf-8")
    assert "run_live" not in init_text      # 不导入 live/ASR 重型面
    manifest = json.loads((root / "vus-manifest.json").read_text(
        encoding="utf-8"))
    assert manifest["commit"] == TESTED_COMMIT
    assert set(manifest["files"]) == {"__init__.py", "source.py",
                                      "smart_pipeline.py", "io_utils.py"}


def test_vendor_refuses_existing_target(tmp_path):
    vendor(tmp_path)
    with pytest.raises(SystemExit, match="拒绝覆盖"):
        vendor(tmp_path)


def test_bundled_runtime_verifies_after_vendor(tmp_path, monkeypatch):
    import scam.vus_runtime as runtime
    result = vendor(tmp_path)
    manifest = runtime.verify_bundled(Path(result["vendor"]) / "vus")
    assert manifest["commit"] == TESTED_COMMIT
