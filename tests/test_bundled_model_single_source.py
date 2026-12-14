"""随包模型名必须只有一处真值。

真实事故：NanoDet 被移除后，构建脚本已改为打 rtmdet-n-person.onnx，而运行期
启动预填仍按 person-detector.onnx 查找。结果是"包里有模型、向导却找不到"，
用户被要求手填模型路径——而测试把旧名写进了断言，所以一直没人发现。
"""

from pathlib import Path

from scam import model_registry


def test_bundled_detector_is_a_registry_entry():
    assert model_registry.BUNDLED_DETECTOR in model_registry.CATALOG
    entry = model_registry.CATALOG[model_registry.BUNDLED_DETECTOR]
    assert entry["kind"] == "detector"
    assert entry["hf_file"] == model_registry.BUNDLED_DETECTOR_FILE


def test_bundled_detector_path_points_at_models_dir():
    path = model_registry.bundled_detector_path(Path("C:/pkg"))
    assert path.parent.name == "models"
    assert path.name == model_registry.BUNDLED_DETECTOR_FILE


def test_build_script_uses_registry_name():
    """构建脚本不得自己写字面量：否则改名后包与代码会再次不一致。"""
    source = Path(__file__).resolve().parents[1].joinpath(
        "packaging", "build_win11.py").read_text(encoding="utf-8")
    assert "BUNDLED_DETECTOR_FILE" in source
    assert '"person-detector.onnx"' not in source
    assert "'person-detector.onnx'" not in source


def test_launcher_and_desktop_use_registry_name():
    root = Path(__file__).resolve().parents[1].joinpath("scam")
    launcher = root.joinpath("win11_launcher.py").read_text(encoding="utf-8")
    desktop = root.joinpath("win11_desktop.py").read_text(encoding="utf-8")
    assert "bundled_detector_path" in launcher
    assert "from .win11_launcher import bundled_model_path" in desktop
    assert "person-detector.onnx" not in launcher + desktop
