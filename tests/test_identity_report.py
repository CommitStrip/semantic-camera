"""身份绑定报告测试：缺项即报不一致，依赖漂移必须被捕获。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.identity_report as identity


def test_missing_inputs_reported_as_problems(tmp_path):
    report = identity.build_report()
    problems = identity.consistency_problems(report)
    assert "backend_missing" in problems
    assert "installer_missing" in problems
    assert "package_manifest_missing" in problems
    assert "selfcheck_missing" in problems


def test_complete_inputs_are_consistent(tmp_path):
    backend = tmp_path / "backend.exe"
    backend.write_bytes(b"backend")
    installer = tmp_path / "setup.exe"
    installer.write_bytes(b"setup")
    manifest = tmp_path / "manifest.json"
    deps = identity._deps()
    manifest.write_text(json.dumps({
        "schema": "scam.win11-package/v1",
        "mode": "onedir",
        "python_version": deps["python"],
        "pyinstaller_version": "6.21.0",
        "frozen_versions": {"numpy": deps.get("numpy"),
                            "onnxruntime": deps.get("onnxruntime")},
        "gate": {"passed": True},
        "files": {"a": "hash"},
    }), encoding="utf-8")
    report = identity.build_report(
        backend=backend, installer=installer,
        package_manifest=manifest, selfcheck={"all_ok": True})
    assert report["backend"]["sha256"]
    assert report["package_manifest"]["gate_passed"] is True
    problems = identity.consistency_problems(report)
    assert "backend_missing" not in problems
    assert "dependency_mismatch:numpy" not in problems


def test_dependency_mismatch_detected(tmp_path):
    backend = tmp_path / "b.exe"
    backend.write_bytes(b"x")
    installer = tmp_path / "s.exe"
    installer.write_bytes(b"x")
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({
        "schema": "scam.win11-package/v1",
        "frozen_versions": {"numpy": "0.0.1"},
        "gate": {"passed": True},
        "files": {},
    }), encoding="utf-8")
    report = identity.build_report(backend=backend, installer=installer,
                                   package_manifest=manifest,
                                   selfcheck={"all_ok": True})
    assert "dependency_mismatch:numpy" in identity.consistency_problems(report)


def test_gate_failure_marks_inconsistent(tmp_path):
    backend = tmp_path / "b.exe"
    backend.write_bytes(b"x")
    installer = tmp_path / "s.exe"
    installer.write_bytes(b"x")
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({
        "schema": "scam.win11-package/v1",
        "gate": {"passed": False},
        "files": {},
    }), encoding="utf-8")
    report = identity.build_report(backend=backend, installer=installer,
                                   package_manifest=manifest,
                                   selfcheck={"all_ok": False})
    assert "package_gate_failed" in identity.consistency_problems(report)
