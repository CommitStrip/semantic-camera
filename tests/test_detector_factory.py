"""检测器选择与格式识别：工厂按模型结构选适配器，不靠用户填字段。"""

from __future__ import annotations

from pathlib import Path

import pytest

from scam.detector_factory import detect_model_kind, load_detector

#: 默认检测模型由 scripts/fetch_models.py 取得，不随仓库分发。
RTMDET = "models/rtmdet-n-person.onnx"
#: 用户自备的 YOLO 权重（可选，本仓库不分发）。
YOLO = "work/models/detectors/yolo11n.onnx"


def _has(path):
    return Path(path).is_file()


def test_recognizes_rtmdet():
    if not _has(RTMDET):
        pytest.skip("默认检测模型不在本机：先跑 scripts/fetch_models.py --model rtmdet-n-person")
    assert detect_model_kind(RTMDET) == "rtmdet"


def test_recognizes_yolo():
    if not _has(YOLO):
        pytest.skip("本地无 YOLO 权重（用户自备，本仓库不分发）")
    assert detect_model_kind(YOLO) == "yolo"


def test_rtmdet_adapter_defaults():
    if not _has(RTMDET):
        pytest.skip("默认检测模型不在本机")
    detector = load_detector(RTMDET)
    assert type(detector).__name__ == "RTMDet"
    # 阈值来自人工真值对照：0.25 会让空场景误报升到 31%，0.40 漏检升到 20%。
    assert detector.conf == pytest.approx(0.30)


def test_yolo_adapter_defaults():
    if not _has(YOLO):
        pytest.skip("本地无 YOLO 权重")
    detector = load_detector(YOLO)
    assert type(detector).__name__ == "YoloOnnxDetector"
    assert detector.conf == pytest.approx(0.40)
    assert detector.size == 320


def test_nanodet_weights_are_rejected_with_actionable_message(tmp_path):
    """NanoDet 已从产品移除：旧权重必须明确报错，不能静默零检测。

    它曾是默认检测器，用户手里很可能还留着那个文件。静默返回空列表会让人
    以为相机没人；必须告诉用户为什么不能用、该换什么。
    """
    import numpy as np
    import onnx

    # 造一个既非 RTMDet 也非 YOLO 的最小 ONNX（单输出 [1,3,4,4]）。
    node = onnx.helper.make_node("Identity", ["x"], ["y"])
    graph = onnx.helper.make_graph(
        [node], "probe",
        [onnx.helper.make_tensor_value_info("x", onnx.TensorProto.FLOAT,
                                            [1, 3, 4, 4])],
        [onnx.helper.make_tensor_value_info("y", onnx.TensorProto.FLOAT,
                                            [1, 3, 4, 4])])
    model = onnx.helper.make_model(graph)
    target = tmp_path / "legacy.onnx"
    target.write_bytes(model.SerializeToString())

    assert detect_model_kind(str(target)) is None
    with pytest.raises(ValueError) as captured:
        load_detector(str(target))
    message = str(captured.value)
    assert "NanoDet" in message, "必须点名说明它已移除"
    assert "RTMDet" in message, "必须给出可执行的替代方案"


def test_factory_never_returns_a_silently_empty_detector():
    """识别失败必须抛异常——返回一个永远空检出的对象比报错更危险。"""
    with pytest.raises(ValueError):
        load_detector("no-such-file.onnx")


def test_session_options_are_bounded():
    from scam.detect import session_options

    options = session_options()
    assert 1 <= options.intra_op_num_threads <= 4
    assert options.log_severity_level == 3, "加载日志必须降到 ERROR"


def test_runtime_warns_about_rtmdet_limits(capsys):
    """RTMDet 的已知局限必须在加载时说出来：它不能当跌倒检测用。"""
    from scam.win11_convergence import _warn_if_low_accuracy_detector

    class RTMDet:
        pass

    assert _warn_if_low_accuracy_detector(RTMDet()) is True
    out = capsys.readouterr().out
    assert "漏检" in out
    assert "跌倒" in out, "必须明确否认跌倒检测能力"


def test_runtime_does_not_warn_for_unknown_detector(capsys):
    from scam.win11_convergence import _warn_if_low_accuracy_detector

    class SomethingElse:
        pass

    assert _warn_if_low_accuracy_detector(SomethingElse()) is False
    assert capsys.readouterr().out == ""
