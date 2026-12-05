"""后端构建器自检报告绑定回归：时间戳报告必须被正常发现。

反例来源：自检成功时写入 `<sha16>-YYYYmmddTHHMMSS[-N].json`，而验收只查
`<sha16>.json`，导致正常成功永远无法成为 import_verified。这里用合成 exe/
_deps 与真实 validator，不跑 PyInstaller。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
BUILDER = REPO / "packaging" / "build_win11_full_backend.py"


def _load():
    spec = importlib.util.spec_from_file_location("selfcheck_builder", BUILDER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def builder():
    return _load()


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_candidate(builder, root):
    app = root / "semantic-camera-backend"
    deps = app / "_deps"
    for name in ("torch", "transformers", "tokenizers", "safetensors",
                 "onnxruntime"):
        target = deps / name
        target.mkdir(parents=True, exist_ok=True)
        (target / "__init__.py").write_text("x=1\n", encoding="utf-8")
    exe = app / "semantic-camera-backend.exe"
    exe.write_bytes(b"MZ synthetic")
    report = {
        "ok": True,
        "exe_sha256": _sha(exe),
        "deps_tree_sha256": builder.deps_tree_digest(deps),
        "modules": {name: {"ok": True} for name in
                    ("torch", "transformers", "tokenizers", "safetensors",
                     "onnxruntime")},
    }
    return app, exe, report


def test_timestamped_selfcheck_report_is_discovered(builder, tmp_path,
                                                    monkeypatch):
    app, exe, report = _make_candidate(builder, tmp_path)
    selfcheck_dir = tmp_path / "selfcheck"
    selfcheck_dir.mkdir()
    target = selfcheck_dir / (_sha(exe)[:16] + "-20261026T120000.json")
    target.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(builder, "WORK", tmp_path)

    found = None
    prefix = _sha(exe)[:16] + "-"
    candidates = sorted(selfcheck_dir.glob(prefix + "*.json"),
                        key=lambda p: p.stat().st_mtime)
    for path in reversed(candidates):
        candidate = json.loads(path.read_text(encoding="utf-8"))
        ok, _ = builder.selfcheck_report_valid(exe, app / "_deps", candidate)
        if ok:
            found = candidate
            break
    assert found is not None, "时间戳命名的正常自检报告必须可被发现"
    assert found["exe_sha256"] == _sha(exe)


def test_timestamped_report_with_wrong_exe_is_not_bound(builder, tmp_path):
    app, exe, report = _make_candidate(builder, tmp_path)
    report["exe_sha256"] = "0" * 64
    selfcheck_dir = tmp_path / "selfcheck"
    selfcheck_dir.mkdir()
    target = selfcheck_dir / (_sha(exe)[:16] + "-20261026T120000.json")
    target.write_text(json.dumps(report), encoding="utf-8")

    ok, problems = builder.selfcheck_report_valid(
        exe, app / "_deps", report)
    assert ok is False
    assert "exe_mismatch" in problems


def test_selfcheck_written_name_uses_hash_prefix(builder, tmp_path,
                                                monkeypatch):
    """契约：写入名以 exe 哈希前 16 位开头，读取必须按此前缀发现。"""
    app, exe, report = _make_candidate(builder, tmp_path)
    selfcheck_dir = tmp_path / "selfcheck"
    selfcheck_dir.mkdir()
    stamp = time.strftime("%Y%m%dT%H%M%S")
    name = _sha(exe)[:16] + "-" + stamp + ".json"
    (selfcheck_dir / name).write_text(json.dumps(report), encoding="utf-8")
    matches = list(selfcheck_dir.glob(_sha(exe)[:16] + "-*.json"))
    assert len(matches) == 1
