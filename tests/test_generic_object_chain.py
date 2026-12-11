"""阶段 4：通用检测与通用理解结构——走真实转换/组装/解析路径。

覆盖题目要求的五类场景：
  1. 只有非人物对象，无人物
  2. 人物与非人物混合
  3. 空检测结果
  4. 不同检测器的类别编号/名称映射
  5. 原人物场景的兼容性

为了让"非人物不丢"有可核验链条，本文件**分层验证**而非只查提示词是否含某词：
  - 检测层：类别档案 → label_indices 映射 → 检测器输出 cls
  - L2 层：对象进 handoff、关系能力声明（不支持时不编造）
  - L3 层：输出契约 → parse_output 解析 → 结构化字段
  - L4 层：类别 → 中文标签映射

**合成输入声明**：除一处明确标注的本地 COCO 权重结构探测外，
本文件全部使用**合成检测结果与合成文本**。合成输入只验证代码路径，
不构成真实模型推理证据，也不能当作检测精度结论。
"""

from __future__ import annotations

import pytest


# =============================================== 一、检测层类别能力


def test_weight_profiles_declare_classes_and_label_channel():
    """按 ONNX 真实结构声明：人物权重单类但**有** labels 通道；COCO 80 类。

    第 46 轮更正：原断言称人物权重"无标签通道"，读 ONNX 图后确认不成立。
    单类权重无法表达非人物类别，原因在于**支持类别只有 person**
    （配置了别的类别会被 load_detector 拒绝），而不是没有 labels 通道。
    """
    from scam.detector_base import COCO_CLASSES
    from scam.detector_weights import WEIGHT_PROFILES

    person = WEIGHT_PROFILES["rtmdet-n-person"]
    assert person["classes"] == ["person"]
    assert person["input_size"] == 320
    assert person["has_label_output"] is True, \
        "真实 ONNX 有 labels 通道（结构事实），不能沿用旧描述"

    coco = WEIGHT_PROFILES["rtmdet-tiny-coco"]
    assert len(coco["classes"]) == len(COCO_CLASSES) == 80
    assert coco["has_label_output"] is True


def test_unknown_weight_is_rejected_not_guessed():
    """未知权重必须拒绝（不猜类别），这是"不把车辆说成行人"的前提。"""
    from scam.detector_weights import resolve_weight_profile
    with pytest.raises(ValueError):
        resolve_weight_profile("/tmp/some-unknown-weights.onnx")


@pytest.mark.parametrize("index,name", [
    (0, "person"), (2, "car"), (5, "bus"), (16, "dog"),
    (17, "horse"), (24, "backpack"), (56, "chair"), (79, "toothbrush"),
])
def test_coco_index_to_name_mapping(index, name):
    """COCO 类别编号 → 名称映射（检测器按此把 label 翻译成类别名）。"""
    from scam.detector_base import COCO_CLASSES
    assert COCO_CLASSES[index] == name


def test_action_subject_classes_include_non_person():
    """默认作用类别必须含非人物主体，否则车/动物在画面上经过会被完全丢弃。"""
    from scam.detector_base import ACTION_SUBJECT_CLASSES
    assert "person" in ACTION_SUBJECT_CLASSES
    for cls in ("car", "bicycle", "dog", "cat", "horse"):
        assert cls in ACTION_SUBJECT_CLASSES, cls



def test_label_indices_map_by_name_not_position():
    """保留类别按**名称**映射到模型输出索引，不按配置里的位置。"""
    from scam.detector_base import COCO_CLASSES, label_indices_for
    indices = label_indices_for(["car", "dog"])
    assert sorted(indices) == sorted([COCO_CLASSES.index("car"),
                                     COCO_CLASSES.index("dog")])
    # 非人物类别同样可映射（检测层没有"只许 person"的限制）
    # 返回值是排序后的 tuple，按集合语义比较
    assert label_indices_for(["bus", "cat"]) == tuple(sorted([
        COCO_CLASSES.index("bus"), COCO_CLASSES.index("cat")]))


def test_unknown_class_name_fails_closed():
    """未知类别名 fail-closed，不静默当成某类。"""
    from scam.detector_base import label_indices_for
    with pytest.raises(ValueError):
        label_indices_for(["not_a_coco_class"])
    with pytest.raises(ValueError):
        label_indices_for([])


# ============================== 二、检测器输出：非人物类别不被过滤


class _FakeSession:
    """合成推理会话：直接返回构造好的 dets/labels，不跑真实模型。

    这是**合成检测结果**，只用于验证类别过滤逻辑，不是推理证据。
    """

    def __init__(self, dets, labels):
        import numpy as np
        self._dets = np.asarray(dets, dtype=np.float32)
        self._labels = (None if labels is None
                        else np.asarray(labels, dtype=np.int64))

    def run(self, _names, _feeds):
        outputs = [self._dets[None, ...]]
        if self._labels is not None:
            outputs.append(self._labels[None, ...])
        return outputs


def _run_detector(dets, labels, keep_classes):
    """用合成会话驱动真实 RTMDet 后处理，返回 [(cls, conf)]。"""
    import numpy as np
    from scam.detector_base import label_indices_for
    from scam.rtmdet_detector import RTMDet

    detector = object.__new__(RTMDet)
    detector.sess = _FakeSession(dets, labels)
    detector.input_name = "input"
    detector.input_size = 640        # _letterbox 需要
    detector.conf = 0.3
    detector.keep_indices = label_indices_for(keep_classes)
    detector.classes = list(keep_classes)
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    return detector.detect(frame)


def _det_row(x1, y1, x2, y2, score):
    """合成一行检测输出。

    两个契约必须同时满足，否则框会被当成退化框丢弃：
      1) 坐标是**模型输出的原始像素空间**（640×640 letterbox 画布），
         因为 detect() 会先 unletterbox 再 clip_normalise；
      2) 前四个数是 **角点 (x1,y1,x2,y2)**，不是中心点 (cx,cy,w,h)——
         RTMDet 输出即角点格式（实测 col0/col1 为左上、col2/col3 为右下）。
    这是**合成检测结果**，只验证代码路径，不是推理证据。
    """
    assert x2 > x1 and y2 > y1, "合成框必须是有效角点"
    return [x1, y1, x2, y2, score]


def test_only_non_person_objects_survive():
    """画面只有车/狗（无人物）时，检测输出必须保留它们。"""
    from scam.detector_base import COCO_CLASSES
    dets = [_det_row(140.0, 120.0, 260.0, 320.0, 0.9),
            _det_row(355.0, 310.0, 505.0, 490.0, 0.8)]
    labels = [COCO_CLASSES.index("car"), COCO_CLASSES.index("dog")]
    got = _run_detector(dets, labels, ["person", "car", "dog"])
    names = sorted(item["cls"] for item in got)
    assert names == ["car", "dog"], got
    assert all(item["cls"] != "person" for item in got)


def test_mixed_person_and_non_person_both_survive():
    from scam.detector_base import COCO_CLASSES
    dets = [_det_row(105.0, 140.0, 195.0, 360.0, 0.9),
            _det_row(240.0, 260.0, 400.0, 400.0, 0.85),
            _det_row(435.0, 400.0, 565.0, 520.0, 0.7)]
    labels = [COCO_CLASSES.index("person"), COCO_CLASSES.index("car"),
              COCO_CLASSES.index("dog")]
    got = _run_detector(dets, labels, ["person", "car", "dog"])
    names = sorted(item["cls"] for item in got)
    assert names == ["car", "dog", "person"], got


def test_empty_detections_return_empty_list():
    """空检测结果返回空列表，不编造对象。"""
    got = _run_detector([], [], ["person", "car"])
    assert got == []


def test_low_confidence_non_person_filtered_by_score_only():
    """非人物对象只受置信度阈值约束，不因"不是人"被额外丢弃。"""
    from scam.detector_base import COCO_CLASSES
    dets = [_det_row(240.0, 240.0, 400.0, 400.0, 0.1)]   # 低于 conf=0.3
    labels = [COCO_CLASSES.index("car")]
    assert _run_detector(dets, labels, ["person", "car"]) == []
    dets_ok = [_det_row(240.0, 240.0, 400.0, 400.0, 0.35)]
    got = _run_detector(dets_ok, labels, ["person", "car"])
    assert [item["cls"] for item in got] == ["car"]



# ===================================== 三、L2 层：对象传递与关系能力


def test_l2_summary_carries_non_person_labels():
    """L2 摘要按检测类别收录对象，不因非人物被排除。

    对象来自 L1 检测标签，同类计数；summary.objects 是 [{"label","count"}]。
    """
    from scam.slow_path import summarize_l2
    summary = summarize_l2((), labels=("car", "car", "dog"), status="ok")
    got = {item["label"]: item["count"] for item in summary.objects}
    assert got == {"car": 2, "dog": 1}, summary.objects
    assert "person" not in got


def test_l2_relsgg_declares_person_only_training():
    """关系模型如实声明只训练过 person——非人物关系不编造。"""
    from scam.p3_l2_relsgg import RelsggAdapter
    caps = RelsggAdapter.capabilities()
    assert caps["trained_classes"] == ["person"]
    assert caps["supports_generic_objects"] is False, \
        "如实为 False——代码层不支持通用关系推理时不能假装支持"
    assert "vehicle" in caps["unsupported_classes"]


# ==================== 四、L3 层：输出契约与通用对象解析（本轮修复点）


def test_output_contract_asks_for_generic_objects():
    """输出契约的对象行写的是通用对象，不是固定「人」。"""
    from scam.semantic_policy import OUTPUT_CONTRACT
    assert "对象：" in OUTPUT_CONTRACT
    for word in ("人", "车辆", "动物", "设备", "货物"):
        assert word in OUTPUT_CONTRACT, word



def _policy_text(objects_line, description="画面里有对象"):
    """按当前输出契约拼一段合成模型输出。"""
    return ("描述：" + description + "\n"
            + "对象：" + objects_line + "\n"
            + "关系：无\n关注：否\n等级：提示\n类别：秩序\n"
            + "依据：可见\n不确定：无")


NEW_OBJECTS = _policy_text("汽车 1 辆，静止")
EMPTY_OBJECTS = _policy_text("无")
MIXED_OBJECTS = _policy_text("人 1 个站着；狗 1 只")
LEGACY_PERSON = ("描述：有人经过\n人：1 个，站着\n关系：无\n"
                 "关注：是\n等级：注意\n类别：人身安全\n"
                 "依据：人影\n不确定：无")


def test_parse_output_reads_new_objects_line():
    """新契约的「对象：」必须能解析到（修复前恒为空）。"""
    from scam.semantic_policy import parse_output
    parsed = parse_output(NEW_OBJECTS)
    assert parsed["objects_text"] == "汽车 1 辆，静止", parsed
    assert parsed["objects_source"] == "对象"
    assert parsed["problems"] == [], parsed["problems"]


def test_non_person_objects_not_discarded():
    """只有非人物对象时，对象文本必须被保留（不得丢成空串）。"""
    from scam.semantic_policy import parse_output
    parsed = parse_output(NEW_OBJECTS)
    assert parsed["objects_text"].strip(), "非人物对象被丢弃"
    assert "汽车" in parsed["objects_text"]


def test_mixed_objects_preserved_together():
    from scam.semantic_policy import parse_output
    parsed = parse_output(MIXED_OBJECTS)
    assert "人" in parsed["objects_text"]
    assert "狗" in parsed["objects_text"]


def test_empty_objects_line_is_empty_not_invented():
    """空检测时对象文本为"无"，不能编造对象。"""
    from scam.semantic_policy import parse_output
    parsed = parse_output(EMPTY_OBJECTS)
    assert parsed["objects_text"] == "无", parsed
    assert parsed["problems"] == []



# =================================== 五、原人物场景兼容性（关键）


def test_legacy_person_field_still_parsed():
    """旧格式「人：」必须仍能解析（历史记录/旧提示词）。"""
    from scam.semantic_policy import parse_output
    parsed = parse_output(LEGACY_PERSON)
    assert parsed["objects_text"] == "1 个，站着", parsed
    assert parsed["objects_source"] == "人"
    assert parsed["problems"] == []


def test_people_text_key_still_present_for_old_consumers():
    """people_text 键保留（旧消费方依赖），但**语义是人物文本**。

    第 40 轮更正：此前这里断言 people_text == objects_text，把"通用对象
    文本等同于人物文本"当成了兼容标准——那正是污染人物抽取的根因。
    people_text 现在只承载人物主体子句，与 objects_text 必然不同
    （例如「纸箱 1 个」people_text 为空、objects_text 保留原文）。
    """
    from scam.semantic_policy import parse_output
    for text in (NEW_OBJECTS, LEGACY_PERSON, MIXED_OBJECTS):
        parsed = parse_output(text)
        assert "people_text" in parsed, text[:20]
        # 键在、类型是字符串即可；不再要求等于 objects_text。
        assert isinstance(parsed["people_text"], str), parsed
    # 纯非人物对象：人物文本必须为空，对象文本保留
    car_only = parse_output(NEW_OBJECTS)
    assert car_only["objects_text"] == "汽车 1 辆，静止"
    assert car_only["people_text"] == "", car_only


def test_person_scene_still_extracts_count_and_posture():
    """原人物场景的人数/姿态抽取不受影响。"""
    from scam.understanding_extra import extract_people
    count, postures = extract_people("1 个，站着")
    assert count == 1
    assert postures == ["站"]


def test_non_person_scene_yields_no_fake_people():
    """非人物场景不得编造人数（抽不到就是 None）。"""
    from scam.understanding_extra import extract_people
    count, _postures = extract_people("汽车 1 辆，静止")
    assert count is None, "非人物对象不该被当成人数"


# ================================== 六、L4 层：类别 → 中文标签映射


class _LabelRef:
    """最小对象引用：_object_label 只读 label/cls/class_name。"""

    def __init__(self, label):
        self.label = label


@pytest.mark.parametrize("cls,label", [
    ("person", "人"), ("car", "汽车"), ("dog", "狗"),
    ("bicycle", "自行车"), ("bus", "公交车"),
])
def test_l4_object_label_mapping(cls, label):
    """L4 把检测类别翻译成中文，非人物类别同样有映射。"""
    from scam.l4_stage import _object_label
    assert _object_label(_LabelRef(cls)) == label


def test_l4_unknown_class_falls_back_to_neutral():
    """未知类别用中性说法，不编造具体类别。"""
    from scam.l4_stage import _object_label
    assert _object_label(_LabelRef("some_unknown_thing")) == "目标"


# ============== 七、真实权重结构探测（本地已有，非推理精度证据）


def test_local_coco_weight_has_label_channel():
    """本地已有 COCO 权重时，确认它有类别通道（人物权重没有）。

    这是**结构探测**：只读 ONNX 的输入输出签名，不跑推理、不评估精度。
    权重不在仓库 models/ 里（属候选资产），缺失时 skip 而不是失败。
    """
    import os
    ort = pytest.importorskip("onnxruntime")
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(repo, "work", "detector-candidates",
                        "rtmdet-tiny-coco.onnx")
    if not os.path.isfile(path):
        pytest.skip("本地没有 COCO 候选权重，跳过结构探测")
    sess = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
    outputs = sess.get_outputs()
    names = [o.name for o in outputs]
    assert "labels" in names, names
    assert len(names) >= 2, "通用权重应同时输出 dets 与 labels"


def test_person_weight_cannot_expand_beyond_person():
    """出厂人物权重无法表达非人物类别——原因是**支持类别只有 person**。

    第 46 轮更正：原用例名为/断言"没有类别通道"，但那与 ONNX 结构不符。
    真正要守的是：把非 person 类别配给人物权重必须被拒绝，而不是
    静默按 labels 通道解释后永不产出该类（那才是真正的静默错配）。
    """
    from scam.detector_factory import load_detector
    import pytest
    with pytest.raises(ValueError):
        load_detector("models/rtmdet-n-person.onnx",
                      classes=["person", "car"])
