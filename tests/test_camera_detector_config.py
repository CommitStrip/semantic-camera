"""按相机选择通用检测的配置闭环（第 46 轮）。

覆盖：
  1. 新配置默认仍是人物；旧配置不被迁移。
  2. 单相机显式选通用权重 + 类别，其他相机不受影响。
  3. 保存 → 重新加载 → 编辑无关字段 → 再次加载，配置保持。
  4. 不支持类别 / 未知权重 / 缺失权重的拒绝与提示。
  5. 通用权重配 person 与配通用类别的实际检测差异。

配置测试走真实保存与加载路径（write_config_atomic → 读回 JSON）。
检测测试用真实 ONNX 权重与 p44 的 CC0 公开图。
"""

from __future__ import annotations

import json

import pytest


COCO = "work/detector-candidates/rtmdet-tiny-coco.onnx"
PERSON = "models/rtmdet-n-person.onnx"


def _payload(**kw):
    base = {"name": "相机", "source_kind": "file", "source": "C:/m.mp4",
            "detector_model": PERSON, "monitor_only": False,
            "record_enabled": False, "record_retention_days": 30}
    base.update(kw)
    return base


# ==================== 一、权重档案结构事实 ====================

def test_person_weight_profile_matches_onnx_structure():
    """人物权重的档案必须与 ONNX 真实结构一致（320 输入、有 labels 通道）。"""
    from scam.detector_weights import WEIGHT_PROFILES
    person = WEIGHT_PROFILES["rtmdet-n-person"]
    assert person["classes"] == ["person"]
    assert person["input_size"] == 320, "ONNX 输入是 [1,3,320,320]"
    assert person["has_label_output"] is True, "ONNX 输出含 labels 通道"


def test_generic_weight_profile_is_multi_class():
    from scam.detector_weights import WEIGHT_PROFILES
    coco = WEIGHT_PROFILES["rtmdet-tiny-coco"]
    assert len(coco["classes"]) == 80
    assert coco["has_label_output"] is True
    assert coco["input_size"] == 640


def test_profile_input_size_not_silently_overridden():
    """档案 input_size 与实际构造出的检测器一致（避免档案与现实脱节）。"""
    from scam.detector_factory import load_detector
    det = load_detector(PERSON, classes=["person"])
    assert det.input_size == 320


# ==================== 二、类别校验 ====================

def test_person_weight_rejects_non_person_class():
    """单类权重配非 person 类别必须被拒绝，不能静默按 labels 解释。"""
    from scam.detector_factory import load_detector
    with pytest.raises(ValueError):
        load_detector(PERSON, classes=["person", "car"])
    with pytest.raises(ValueError):
        load_detector(PERSON, classes=["car"])


def test_generic_weight_accepts_supported_classes():
    from scam.detector_factory import load_detector
    det = load_detector(COCO, classes=["person", "car", "dog"])
    from scam.detector_base import COCO_CLASSES
    assert sorted(det.keep_indices) == sorted([
        COCO_CLASSES.index("person"), COCO_CLASSES.index("car"),
        COCO_CLASSES.index("dog")])


def test_unknown_weight_is_rejected():
    from scam.detector_factory import load_detector
    with pytest.raises(ValueError):
        load_detector("models/definitely-unknown.onnx", classes=["person"])


def test_normalize_classes_rejects_empty_and_bad_names():
    from scam.detector_config import normalize_classes
    with pytest.raises(ValueError):
        normalize_classes(PERSON, [""])
    with pytest.raises(ValueError):
        normalize_classes(COCO, ["not_a_coco_class"])


def test_normalize_classes_defaults_to_weight_classes():
    from scam.detector_config import normalize_classes
    assert normalize_classes(PERSON, None) == ["person"]
    assert len(normalize_classes(COCO, None)) == 80


# ==================== 三、能力提示（"仅检测人物" vs 通用） ====================

def test_generic_weight_with_person_only_reports_person_only():
    """通用权重只选 person 时，提示必须说"仅检测人物"，不能凭权重名宣称通用。"""
    from scam.detector_config import describe_scope
    info = describe_scope(COCO, ["person"])
    assert info["known"] is True
    assert info["generic_weight"] is True
    assert info["only_person"] is True
    assert "仅检测人物" in info["message"]
    assert "80" in info["message"], "应说明权重本身支持 80 类"


def test_person_weight_reports_person_only():
    from scam.detector_config import describe_scope
    info = describe_scope(PERSON, ["person"])
    assert info["only_person"] is True
    assert info["generic_weight"] is False
    assert "仅检测人物" in info["message"]


def test_generic_classes_report_generic_detection():
    from scam.detector_config import describe_scope
    info = describe_scope(COCO, ["person", "car", "dog"])
    assert info["only_person"] is False
    assert "通用检测" in info["message"]


def test_l2_scope_notice_mentions_person_only():
    """关系分析范围提示：只说人物，且说明非人物事实仍保留。

    第 47 轮：文案去掉内部术语（原含 L2/L3），断言随之更新；
    要守的语义不变——只分析人物、非人物信息不丢。
    """
    from scam.detector_config import L2_SCOPE_NOTICE
    assert "只分析人物" in L2_SCOPE_NOTICE
    assert "写进描述" in L2_SCOPE_NOTICE
    assert "关系不会被判断" in L2_SCOPE_NOTICE


# ==================== 四、新建：默认与显式选择 ====================

def test_new_camera_defaults_to_person():
    """新配置继续使用出厂人物默认。"""
    from scam.win11_setup import build_initial_venue
    venue = build_initial_venue(_payload())
    det = venue["cameras"][0]["detector"]
    assert det["classes"] == ["person"]
    assert det["engine"] == "onnx"


def test_new_camera_can_choose_generic_weight_and_classes():
    from scam.win11_setup import build_initial_venue
    venue = build_initial_venue(_payload(
        detector_model=COCO, detector_classes=["person", "car", "dog"]))
    det = venue["cameras"][0]["detector"]
    assert det["classes"] == ["person", "car", "dog"]


def test_new_camera_rejects_unsupported_class():
    from scam.win11_setup import build_initial_venue
    with pytest.raises(ValueError):
        build_initial_venue(_payload(detector_classes=["person", "car"]))


def test_unknown_weight_is_left_to_runtime_rejection():
    """未建档的权重**不在向导阶段**拒绝，交给运行时 load_detector 拒绝。

    为什么这样分工：向导只负责清洗与持久化路径。真实场景里用户可能先
    填好路径再把模型文件放进去；向导阶段读不到文件就报"未知权重"，会把
    "文件还没放"误报成"配置错误"。运行期 load_detector 解析不到档案时
    明确拒绝（不猜类别），那才是该拦住的地方。
    """
    from scam.detector_factory import load_detector
    from scam.win11_setup import build_initial_venue
    venue = build_initial_venue(_payload(detector_model="models/nope.onnx"))
    det = venue["cameras"][0]["detector"]
    assert det["model"].endswith("nope.onnx")
    assert det["classes"] == ["person"], "未建档权重不校验类别、也不扩大"
    with pytest.raises(ValueError):
        load_detector("models/nope.onnx", classes=det["classes"])


def test_old_config_single_class_is_untouched():
    """旧配置（已是 person 单类）编辑时不被静默迁移成通用类别。

    注：config.py 要求 engine=onnx 时 classes 必须是非空数组，
    所以"detector 完全没有 classes"不是合法配置，不能拿它当用例前提。
    这里用真实合法的旧配置（单类 person）验证不被扩大。
    """
    from scam.win11_setup import merge_venue_for_edit
    existing = {"version": "0.3", "cameras": [
        {"id": "old", "name": "旧相机", "enabled": True,
         "source": "C:/o.mp4", "source_kind": "file",
         "detector": {"engine": "onnx", "model": PERSON,
                      "classes": ["person"]},
         "grid": {"rows": 18, "cols": 22}, "zones": [],
         "schedule": [{"from": "00:00", "to": "23:59"}]}]}
    merged = merge_venue_for_edit(existing, {
        "camera_id": "old", "name": "旧相机改", "source_kind": "file",
        "source": "C:/o.mp4", "detector_model": PERSON,
        "monitor_only": False, "record_enabled": False,
        "record_retention_days": 30})
    det = merged["cameras"][0]["detector"]
    assert det["classes"] == ["person"], "旧配置不应被迁移成多类"


# ==================== 五、保存 / 重载 / 编辑 / 相机隔离 ====================

def _write(tmp_path, venue):
    from scam.win11_setup import write_config_atomic
    path = tmp_path / "venue.json"
    write_config_atomic(str(path), venue, overwrite=True)
    return str(path)


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def test_config_persists_across_reload(tmp_path):
    """真实写盘 → 读回：类别与模型原样保留。"""
    from scam.win11_setup import build_initial_venue
    venue = build_initial_venue(_payload(
        camera_id="cama", detector_model=COCO,
        detector_classes=["person", "car", "dog"]))
    path = _write(tmp_path, venue)
    back = _read(path)
    det = back["cameras"][0]["detector"]
    assert det["model"].endswith("rtmdet-tiny-coco.onnx")
    assert det["classes"] == ["person", "car", "dog"]


def test_two_cameras_keep_separate_detector_config(tmp_path):
    """单相机显式选通用权重与类别，其他相机不变。"""
    from scam.win11_setup import build_initial_venue, merge_venue_for_edit
    venue = build_initial_venue(_payload(
        camera_id="cama", name="A", detector_model=COCO,
        detector_classes=["person", "car"]))
    venue = merge_venue_for_edit(venue, _payload(
        camera_id="camb", name="B", detector_model=PERSON))
    path = _write(tmp_path, venue)
    back = _read(path)
    by_id = {c["id"]: c for c in back["cameras"]}
    assert by_id["cama"]["detector"]["classes"] == ["person", "car"]
    assert by_id["camb"]["detector"]["classes"] == ["person"]


def test_prefill_returns_saved_classes(tmp_path):
    """重新打开页面时能回填已保存类别（否则保存会退回默认）。"""
    from scam.win11_setup import build_initial_venue, prefill_from_venue
    venue = build_initial_venue(_payload(
        camera_id="cama", detector_model=COCO,
        detector_classes=["person", "car", "dog"]))
    path = _write(tmp_path, venue)
    back = _read(path)
    prefill = prefill_from_venue(back)
    assert prefill["detector_classes"] == ["person", "car", "dog"]


def test_editing_unrelated_field_keeps_detector_config(tmp_path):
    """只改名不会把类别改掉，也不会影响另一台相机。"""
    from scam.win11_setup import build_initial_venue, merge_venue_for_edit
    venue = build_initial_venue(_payload(
        camera_id="cama", name="A", detector_model=COCO,
        detector_classes=["person", "car"]))
    venue = merge_venue_for_edit(venue, _payload(
        camera_id="camb", name="B", detector_model=PERSON))
    path = _write(tmp_path, venue)
    back = _read(path)

    edited = merge_venue_for_edit(back, _payload(
        camera_id="cama", name="A改名", detector_model=COCO))
    path = _write(tmp_path, edited)
    final = _read(path)
    by_id = {c["id"]: c for c in final["cameras"]}
    assert by_id["cama"]["name"] == "A改名"
    assert by_id["cama"]["detector"]["classes"] == ["person", "car"]
    assert by_id["camb"]["detector"]["classes"] == ["person"]


def test_edit_rejects_switching_to_weight_unsupported_classes(tmp_path):
    """换到人物权重但原类别含 car：必须拒绝，不保留无效类别。"""
    from scam.win11_setup import SetupRejected, build_initial_venue, merge_venue_for_edit
    venue = build_initial_venue(_payload(
        camera_id="cama", detector_model=COCO,
        detector_classes=["person", "car"]))
    path = _write(tmp_path, venue)
    back = _read(path)
    with pytest.raises(SetupRejected):
        merge_venue_for_edit(back, _payload(
            camera_id="cama", detector_model=PERSON))


def test_edit_can_explicitly_change_classes(tmp_path):
    """编辑时显式提交新类别 → 采用（校验通过的前提下）。"""
    from scam.win11_setup import build_initial_venue, merge_venue_for_edit
    venue = build_initial_venue(_payload(
        camera_id="cama", detector_model=COCO,
        detector_classes=["person"]))
    path = _write(tmp_path, venue)
    back = _read(path)
    edited = merge_venue_for_edit(back, _payload(
        camera_id="cama", detector_model=COCO,
        detector_classes=["person", "dog"]))
    path = _write(tmp_path, edited)
    final = _read(path)
    assert final["cameras"][0]["detector"]["classes"] == ["person", "dog"]


# ==================== 六、实际检测差异 ====================

IMGDIR = (r"C:/Users/Mr.X/AppData/Local/Temp/scam-dsh/"
          r"p45-l3-request-capture-20261123-0308-evidence/images")


def _detect_counts(classes, image_name, conf=0.30):
    import os
    import cv2
    from scam.rtmdet_detector import RTMDet
    path = os.path.join(IMGDIR, image_name)
    if not os.path.isfile(path):
        pytest.skip("测试图片不可用")
    frame = cv2.imread(path)
    if frame is None:
        pytest.skip("测试图片读取失败")
    det = RTMDet(COCO, classes=list(classes), conf=conf)
    counts = {}
    for item in det.detect(frame):
        counts[item["cls"]] = counts.get(item["cls"], 0) + 1
    return counts


def test_generic_classes_detect_more_than_person_only():
    """同一张含车辆图：通用类别能检出 car，只配 person 则只有 person。"""
    person_only = _detect_counts(["person"], "vehicle.jpg")
    generic = _detect_counts(["person", "bicycle", "car", "motorcycle",
                              "bus", "truck"], "vehicle.jpg")
    assert set(person_only) <= {"person"}, person_only
    assert "car" in generic, generic
    assert generic.get("car", 0) >= 1


def test_person_weight_detects_only_person_class():
    """人物权重无论怎么配都只可能出 person（配置非 person 会先被拒绝）。"""
    from scam.detector_factory import load_detector
    det = load_detector(PERSON, classes=["person"])
    import cv2
    import os
    path = os.path.join(IMGDIR, "vehicle.jpg")
    if not os.path.isfile(path):
        pytest.skip("测试图片不可用")
    frame = cv2.imread(path)
    for item in det.detect(frame):
        assert item["cls"] == "person", item
