"""detector_weights.py —— 检测权重的类别能力声明（不靠猜）。

要解决的问题：
rtmdet_detector 在模型不输出类别通道时，把每个框都当成 keep_indices[0]；
默认配置第一类是 person，于是"看不见类别就假定是人"。人物专用权重这样
没问题（本来只有人），但通用 COCO 权重必须按真实标签通道解释；两者混淆
会把车辆说成行人。

做法：把"这个权重认识哪些类别"写成显式档案，加载时按档案校验。
未知权重直接拒绝，不猜——猜错的代价是整条链路的语义被污染。

本轮不替换默认权重：生产仍是 rtmdet-n-person，通用权重作为可选配置。
"""

from __future__ import annotations

import os

from .detector_base import COCO_CLASSES

#: 权重档案：文件名（不含扩展名）-> 能力声明。
WEIGHT_PROFILES = {
    "rtmdet-n-person": {
        "classes": ["person"],
        # 第 46 轮按 ONNX 真实结构更正：
        #   输入 [1,3,320,320]（此前误写 640）；
        #   输出含 labels 通道 [1,num_dets]（此前误写 False）。
        # 这是结构事实（读 ONNX 图得到），不是样本观察。
        "has_label_output": True,
        "input_size": 320,
        # 已核实的结构事实：ONNX 有 labels 通道（[1, num_dets]）。
        # 该通道的**取值**我们只在有限样本上观察过（见 p43 记录）；
        # 不能因为应用层类别表只有一个类别，就推断模型输出必然恒为 0——
        # 那是模型的输出行为，不是配置能决定的。如实限定为：
        #   结构：有 labels 通道（已核实）；
        #   取值：样本观察为 0，未做全量确认。
        "note": "生产默认权重；单类，320 输入，约 4MB，CPU 约 12ms/帧"
                "（labels 通道存在已核实；其取值仅在有限样本上观察过）",
    },
    "rtmdet-tiny-coco": {
        "classes": list(COCO_CLASSES),
        "has_label_output": True,
        "input_size": 640,
        "note": "COCO 80 类通用权重；约 195ms/帧；非人物精度未验证",
    },
    "rtmdet-s-coco": {
        "classes": list(COCO_CLASSES),
        "has_label_output": True,
        "input_size": 640,
        "note": "COCO 80 类，约 261ms/帧；精度未验证",
    },
    "rtmdet-m-person": {
        "classes": ["person"],
        # 第 46 轮按 ONNX 真实结构更正：输出含 labels 通道。
        "has_label_output": True,
        "input_size": 640,
        "note": "更大的 person 权重（单类），约 477ms/帧"
                "（labels 通道存在已核实；取值未全量确认）",
    },
}


def resolve_weight_profile(model_path):
    """按文件名查权重档案；未知权重抛 ValueError（不猜、不默认）。"""
    name = os.path.splitext(os.path.basename(str(model_path or "")))[0]
    profile = WEIGHT_PROFILES.get(name)
    if profile is None:
        raise ValueError(
            "未知检测权重 %r：没有类别能力声明，拒绝按猜测的类别运行"
            % (name,))
    return dict(profile, name=name)


def describe_weight(*, classes, has_label_output, input_size=640,
                   name=None, note=""):
    """为**自定义权重**构造能力声明（不写进冻结白名单）。

    为什么需要它：把能力声明做成可扩展的，而不是永久只认两个硬编码文件名。
    用户自己导出 COCO 权重时，必须能明确告诉我们：认哪些类、有没有类别通道。

    安全边界（不因为"可扩展"就放松）：
    - `classes` 必须是**非空字符串列表**，且每一项都要能在 COCO 名称表里找到——
      未知类别名直接拒绝，避免拼错后被静默忽略；
    - `has_label_output=False` 时只允许单类（否则无法区分，见
      assert_label_channel_consistent）；
    - 声明本身**不改变**模型输出结构：结构不认识时仍然拒绝，不默认当人物。
    """
    values = list(classes or ())
    if not values:
        raise ValueError("自定义权重必须显式声明类别列表")
    known = {str(name).lower() for name in COCO_CLASSES}
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("类别名必须是非空字符串")
        if item.strip().lower() not in known:
            raise ValueError(
                "未知类别名 %r（应为 COCO 英文名，如 person/car/dog）"
                % (item,))
    # `or 640` 会把 0 当成"没给"而静默换成默认值——显式的坏值必须报错，
    # 否则用户写了 input_size=0 会以为生效了（实测被测试抓到）。
    if input_size is None:
        value = 640
    else:
        value = int(input_size)
    if value <= 0 or value > 2048:
        raise ValueError("input_size 必须在 1..2048，收到 %r" % (input_size,))
    assert_label_channel_consistent(has_label_output=bool(has_label_output),
                                    classes=values)
    return {"classes": values,
            "has_label_output": bool(has_label_output),
            "input_size": value,
            "name": name or "custom",
            "note": note or "用户声明的自定义权重",
            "custom": True}
def assert_label_channel_consistent(*, has_label_output, classes):
    """类别通道与配置类别数必须自洽。

    无类别通道 + 多类配置 = 无法区分，必须报错；
    有类别通道 + 任意配置 = 按通道解释，允许。
    """
    values = list(classes or ())
    if not has_label_output and len(values) > 1:
        raise ValueError(
            "该权重不输出类别通道，只能单类运行；配置给了 %d 个类别，"
            "拒绝默认成第一个类别" % (len(values),))


def validate_detector_classes(*, model_path, classes):
    """返回问题列表（配置校验用）；空表示没有问题。"""
    problems = []
    try:
        profile = resolve_weight_profile(model_path)
    except ValueError as exc:
        return [str(exc)]
    try:
        assert_label_channel_consistent(
            has_label_output=profile["has_label_output"], classes=classes)
    except ValueError as exc:
        problems.append(str(exc))
    supported = {name.lower() for name in profile["classes"]}
    for name in (classes or ()):
        if isinstance(name, str) and name.strip().lower() not in supported:
            problems.append(
                "权重 %s 不支持类别 %r" % (profile["name"], name))
    return problems