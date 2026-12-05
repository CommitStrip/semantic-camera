"""L1 阈值默认值：必须是校准后的折中，而不是拍脑袋的值。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPO = Path(__file__).resolve().parents[1]


def test_default_detection_threshold_is_calibrated():
    """默认检测阈值必须是人工真值对照选出来的，不是拍脑袋的值。

    实测依据（同一段真实夜间画面，1259 帧；前 400 帧有人、437 帧后为空场景）：
      0.20 → 有人帧漏检 0%，空场景误报 99%
      0.25 → 漏检 1%，误报 31%
      0.30 → 漏检 11%，误报 2.9%   ← 采用
      0.40 → 漏检 20%，误报 0%
    取 0.30：误报会让用户关掉告警，比偶发漏检更伤可用性；
    0.25 的 31% 等于空场景里每三帧就报一次，不可接受。

    **注意**：这是单段素材、单场景的取舍，不是全场景最优；
    换场景或换模型都要重做这份对照。
    """
    source = (REPO / "scam" / "rtmdet_detector.py").read_text(
        encoding="utf-8")
    assert "DEFAULT_CONF = 0.30" in source, (
        "默认阈值改动必须重做人工真值对照，并同步这里的说明")


def test_bundled_detector_stays_permissively_licensed():
    """随包检测模型必须是宽松许可的那一个。

    另一系列检测模型采用强著佐权许可，一旦随包分发会触发整体开源义务，
    与产品的分发方式冲突。自动识别仍然保留：用户自备该模型时可直接指定。
    """
    from scam import model_registry

    packaging = (REPO / "packaging" / "build_win11.py").read_text(
        encoding="utf-8")
    # 不把文件名写成字面量：真值只有 model_registry 一处，构建脚本引用它。
    # 断言文件名会让"包与代码用了不同模型"永远测不出来（真实发生过）。
    assert "BUNDLED_DETECTOR_FILE" in packaging, (
        "构建脚本必须引用 model_registry 的随包模型真值，不得自带字面量")
    entry = model_registry.CATALOG[model_registry.BUNDLED_DETECTOR]
    assert entry["license"] == "Apache-2.0", (
        "随包检测模型必须保持宽松许可（RTMDet 为 Apache-2.0）")
    notices = (REPO / "packaging" / "THIRD-PARTY-NOTICES.txt").read_text(
        encoding="utf-8")
    assert "Apache License 2.0" in notices


def test_calibration_script_does_not_claim_precision():
    """校准脚本不得自动宣称精度：精度必须由人看图标注。"""
    script = (REPO / "scripts" / "l1_calibrate.py").read_text(encoding="utf-8")
    assert '"labeled": False' in script
    assert "未标注前不宣称最优阈值" in script


def test_calibration_script_drops_malformed_boxes():
    """缺坐标的检出条目必须丢弃，不能补成原点零面积框。"""
    script = (REPO / "scripts" / "l1_calibrate.py").read_text(encoding="utf-8")
    assert "len(raw) != 4" in script
    assert "w <= 0.0 or h <= 0.0" in script
