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
    path = model_registry.bundled_detector_path(Path("/opt/pkg"))
    assert path.parent.name == "models"
    assert path.name == model_registry.BUNDLED_DETECTOR_FILE
