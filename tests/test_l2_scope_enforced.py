"""L2 支持范围必须**真正执行**（先红后绿）。

上一轮只加了 `relation_scope` 辅助函数，没有任何地方调用它。
本文件验证实际 runner 输入与 L3 材料：
1. 混合输入中只把受支持对象送给人物专用模型；
2. 筛选后的局部索引要正确回映到原始对象引用；
3. 不支持的对象仍留在事实材料里，并明确告诉 L3"关系未计算"；
4. 没有可推理组合时报"未执行/输入不足"，不记成"推理后无关系"。
"""

from __future__ import annotations

import pytest


class RecordingAdapter:
    """记录真实收到的输入，用于验证过滤是否发生。"""

    def __init__(self, capabilities=None, result=None):
        self.seen = []
        self._capabilities = capabilities
        self._result = result if result is not None else []

    def capabilities(self):
        return self._capabilities or {"trained_classes": ["person"]}

    def relation_scope(self, labels):
        """与真实 RelsggAdapter 同形：返回受支持/不支持的原始位置索引。"""
        trained = set(self.capabilities()["trained_classes"])
        supported, unsupported, kinds = [], [], []
        for index, label in enumerate(labels or ()):
            kind = str(label or "").split("×")[0].strip().lower()
            if kind in trained:
                supported.append(index)
            else:
                unsupported.append(index)
                if kind and kind not in kinds:
                    kinds.append(kind)
        return {"supported": supported, "unsupported": unsupported,
                "unsupported_kinds": kinds,
                "partial": bool(supported and unsupported)}

    def infer(self, frame, boxes, labels, vocabulary, **kwargs):
        self.seen.append({"boxes": list(boxes),
                          "labels": list(labels),
                          "confidences": kwargs.get("confidences")})
        return list(self._result)


def _frame():
    import numpy as np
    return np.zeros((64, 64, 3), dtype=np.uint8)


def test_mixed_input_filters_to_supported_objects():
    """4 个对象里有 2 个 person：模型只应收到那 2 个。"""
    from scam.p3_l2 import run_l2
    adapter = RecordingAdapter()
    boxes = [[0, 0, 10, 10], [20, 20, 30, 30],
             [40, 40, 50, 50], [60, 60, 70, 70]]
    labels = ["person", "car", "person", "backpack"]
    run_l2(adapter, _frame(), boxes, labels, ["looking at"],
           vocabulary_id="relsgg")
    assert len(adapter.seen) == 1
    seen = adapter.seen[0]
    assert len(seen["boxes"]) == 2, seen["boxes"]
    assert seen["boxes"] == [boxes[0], boxes[2]]


def test_filtered_indices_map_back_to_original_refs():
    """局部索引必须回映到原始位置，不能把关系挂到错误对象上。"""
    from scam.p3_l2 import run_l2
    adapter = RecordingAdapter()
    boxes = [[0, 0, 10, 10], [20, 20, 30, 30], [40, 40, 50, 50]]
    labels = ["person", "car", "person"]
    candidates, rejected, scope = run_l2(
        adapter, _frame(), boxes, labels, ["looking at"],
        vocabulary_id="relsgg", with_scope=True)
    assert scope["supported"] == [0, 2]
    assert scope["unsupported"] == [1]
    assert scope["original_index"] == {0: 0, 1: 2}, scope["original_index"]


def test_unsupported_objects_reported_to_l3():
    """混合输入里有足够 person 时，仍要交代哪些对象的关系没算。"""
    from scam.p3_l2 import run_l2
    adapter = RecordingAdapter()
    boxes = [[0, 0, 10, 10], [20, 20, 30, 30], [40, 40, 50, 50]]
    labels = ["person", "person", "car"]
    _c, _r, scope = run_l2(
        adapter, _frame(), boxes, labels, ["looking at"],
        vocabulary_id="relsgg", with_scope=True)
    assert scope["partial"] is True
    assert "car" in scope["unsupported_kinds"]
    assert scope["unsupported"] == [2]


def test_no_supported_objects_skips_inference_entirely():
    """全是车：模型根本不该被调用。"""
    from scam.p3_l2 import run_l2, L2Unavailable
    adapter = RecordingAdapter()
    boxes = [[0, 0, 10, 10], [20, 20, 30, 30]]
    labels = ["car", "car"]
    with pytest.raises(L2Unavailable) as info:
        run_l2(adapter, _frame(), boxes, labels, ["looking at"],
               vocabulary_id="relsgg", with_scope=True)
    assert "unsupported" in str(info.value)
    assert adapter.seen == [], "全不支持时不得调用模型"


def test_single_supported_object_is_insufficient_not_empty():
    from scam.p3_l2 import run_l2, L2Unavailable
    adapter = RecordingAdapter()
    boxes = [[0, 0, 10, 10], [20, 20, 30, 30]]
    labels = ["person", "car"]
    with pytest.raises(L2Unavailable) as info:
        run_l2(adapter, _frame(), boxes, labels, ["looking at"],
               vocabulary_id="relsgg", with_scope=True)
    assert "insufficient" in str(info.value)
    assert adapter.seen == []


def test_all_supported_passes_through_unchanged():
    from scam.p3_l2 import run_l2
    adapter = RecordingAdapter()
    boxes = [[0, 0, 10, 10], [20, 20, 30, 30]]
    labels = ["person", "person"]
    _c, _r, scope = run_l2(
        adapter, _frame(), boxes, labels, ["looking at"],
        vocabulary_id="relsgg", with_scope=True)
    assert scope["partial"] is False
    assert len(adapter.seen[0]["boxes"]) == 2