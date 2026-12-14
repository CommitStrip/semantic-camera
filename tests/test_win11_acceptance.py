import json
from pathlib import Path

import pytest

from scam import win11_acceptance as acceptance


def _venue(source="rtsp://admin:secret@camera/live", detector=None):
    return {
        "venue": {"name": "test"},
        "cameras": [{
            "id": "front-door",
            "source_kind": "rtsp",
            "source": source,
            "detector": detector or {"engine": "none"},
            "record_enabled": False,
            "zones": [],
        }],
    }


def _all_dependencies(_name):
    return object()


def test_preflight_monitor_only_is_honest_and_redacts_source(
        tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    config = tmp_path / "semantic-camera" / "cameras.json"
    config.parent.mkdir()
    config.write_text(json.dumps(_venue()), encoding="utf-8")

    report = acceptance.collect_preflight(
        config, current_platform="win32", find_spec=_all_dependencies,
        ffmpeg_path="ffmpeg.exe")

    assert report["summary"] == {
        "launch_ready": True,
        "alerting_ready": False,
        "monitor_only": True,
    }
    assert report["evidence_level"] == "automated_preflight"
    assert "real_rtsp_stream" in report["not_verified"]
    serialized = json.dumps(report, ensure_ascii=False)
    assert "admin:secret" not in serialized
    assert "camera/live" not in serialized
    assert report["cameras"][0]["recording_enabled"] is False


def test_preflight_blocks_missing_model_and_external_config(
        tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    config = tmp_path / "outside.json"
    config.write_text(json.dumps(_venue(detector={
        "engine": "onnx", "model": str(tmp_path / "missing.onnx"),
        "classes": ["person"],
    })), encoding="utf-8")

    report = acceptance.collect_preflight(
        config, current_platform="win32", find_spec=_all_dependencies,
        ffmpeg_path="ffmpeg.exe")

    assert report["summary"]["launch_ready"] is False
    failed = {item["name"] for item in report["checks"]
              if item["blocking"] and not item["passed"]}
    assert "per_user_config" in failed
    assert "camera:front-door:model" in failed


def test_preflight_blocks_non_windows_missing_dependencies_and_bad_config(
        tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    config = tmp_path / "semantic-camera" / "cameras.json"
    config.parent.mkdir()
    config.write_text("{}", encoding="utf-8")

    report = acceptance.collect_preflight(
        config, current_platform="linux", find_spec=lambda name: None,
        ffmpeg_path="")

    assert report["summary"]["launch_ready"] is False
    failed = {item["name"] for item in report["checks"]
              if not item["passed"]}
    assert {"native_windows", "config_valid", "ffmpeg"} <= failed
    assert "dependency:onnxruntime" in failed


@pytest.mark.parametrize(("case", "ready", "detail"), [
    ("packaged", True, "model present"),
    ("source_with_app_installed", False,
     "bundled model not verified; specify --app-bundle"),
    ("missing_packaged", False, "configured model missing"),
    ("custom", False, "configured model missing"),
])
def test_standalone_macos_preflight_checks_the_selected_app(
        tmp_path, monkeypatch, case, ready, detail):
    from scam import win11_launcher
    from scam.editions import MACOS_WORKSTATION
    from scam.model_registry import (BUNDLED_DETECTOR_REF, MACOS_BACKEND_LAYOUT,
                                     bundled_detector_path)

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(win11_launcher, "bundled_model_path", lambda: None)
    config = tmp_path / "semantic-camera" / "cameras.json"
    config.parent.mkdir()
    source_mode = case == "source_with_app_installed"
    app = (tmp_path / "Applications" / "SemanticCamera.app"
           if source_mode else tmp_path / "Moved and renamed.app")
    backend = app.joinpath(*MACOS_BACKEND_LAYOUT)
    bundled = bundled_detector_path(backend / "_internal")
    bundled.parent.mkdir(parents=True)
    (backend / "semantic-camera-backend").touch()
    if case != "missing_packaged":
        bundled.touch()

    configured = (str(bundled_detector_path(tmp_path / "operator"))
                  if case == "custom" else BUNDLED_DETECTOR_REF)
    config.write_text(json.dumps(_venue(detector={
        "engine": "onnx", "model": configured, "classes": ["person"],
    })), encoding="utf-8")

    report = acceptance.collect_preflight(
        config, current_platform="darwin", edition=MACOS_WORKSTATION,
        find_spec=_all_dependencies, ffmpeg_path="ffmpeg",
        app_bundle=None if source_mode else str(app))

    assert report["summary"]["launch_ready"] is ready
    assert report["summary"]["alerting_ready"] is ready
    model_check = next(item for item in report["checks"]
                       if item["name"] == "camera:front-door:model")
    assert model_check["passed"] is ready
    assert model_check["detail"] == detail


@pytest.mark.parametrize("custom_detector", [False, True])
@pytest.mark.parametrize("bundle_has_model", [False, True])
def test_explicit_macos_preflight_requires_bundled_model_with_no_camera_refs(
        tmp_path, monkeypatch, custom_detector, bundle_has_model):
    from scam.editions import MACOS_WORKSTATION
    from scam.model_registry import MACOS_BACKEND_LAYOUT, bundled_detector_path

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    config = tmp_path / "semantic-camera" / "cameras.json"
    config.parent.mkdir()
    app = tmp_path / "SemanticCamera.app"
    backend = app.joinpath(*MACOS_BACKEND_LAYOUT)
    backend.mkdir(parents=True)
    (backend / "semantic-camera-backend").touch()
    if bundle_has_model:
        model_file = bundled_detector_path(backend / "_internal")
        model_file.parent.mkdir(parents=True)
        model_file.touch()
    detector = None
    if custom_detector:
        custom = tmp_path / "custom.onnx"
        custom.touch()
        detector = {"engine": "onnx", "model": str(custom), "classes": ["person"]}
    config.write_text(json.dumps(_venue(detector=detector)), encoding="utf-8")

    report = acceptance.collect_preflight(
        config, current_platform="darwin", edition=MACOS_WORKSTATION,
        find_spec=_all_dependencies, ffmpeg_path="ffmpeg", app_bundle=app)

    assert report["summary"]["launch_ready"] is bundle_has_model
    assert report["summary"]["alerting_ready"] is (bundle_has_model and custom_detector)
    bundle_check = next(item for item in report["checks"]
                        if item["name"] == "app_bundle")
    assert bundle_check["passed"] is bundle_has_model
    if not bundle_has_model:
        assert bundle_check["detail"] == "packaged detector missing"


def test_report_write_is_atomic_and_cli_returns_gate_status(
        tmp_path, monkeypatch):
    report_path = tmp_path / "evidence" / "preflight.json"
    report = {"summary": {"launch_ready": True, "monitor_only": False}}
    acceptance.write_report(report_path, report)
    assert json.loads(report_path.read_text(encoding="utf-8")) == report
    assert not Path(str(report_path) + ".tmp").exists()

    monkeypatch.setattr(
        acceptance, "collect_preflight",
        lambda path: {
            "summary": {"launch_ready": False, "monitor_only": False}})
    monkeypatch.setattr(acceptance, "write_report", lambda path, value: None)
    assert acceptance.main([
        "--config", str(tmp_path / "missing.json"),
        "--report", str(report_path),
    ]) == 1
