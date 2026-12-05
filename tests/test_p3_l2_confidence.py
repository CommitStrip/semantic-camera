"""置信度门槛：按框索引配对，低置信参与方的关系必须被丢弃。"""

from __future__ import annotations

import numpy as np
import pytest

from scam.p3_l2_relsgg import RelsggAdapter, _conf_for_label


class _Triplet:
    def __init__(self, subject, relation, obj, score, sidx=0, oidx=1):
        self.subject_label = subject
        self.predicate = relation
        self.object_label = obj
        self.score = score
        self.subject_idx = sidx
        self.object_idx = oidx


class _Fake:
    def __init__(self, triplets):
        self._triplets = triplets
        self.vocabulary = None

    def set_vocabulary(self, predicates, templates=None):
        self.vocabulary = list(predicates)
        return self

    def predict(self, image, boxes, box_labels=None, topk=20):
        return list(self._triplets)


def _frame():
    return np.full((360, 640, 3), 120, np.uint8)


def _boxes():
    return [[0, 0, 100, 100], [200, 200, 300, 300]]


def test_no_floor_keeps_all():
    adapter = RelsggAdapter(
        model=_Fake([_Triplet("person", "beside", "person", 0.6)]))
    raw = adapter.infer(_frame(), _boxes(), ["person", "person"],
                        ["beside"], confidences=[0.9, 0.3])
    assert len(raw) == 1
    assert adapter.dropped_low_confidence == 0


def test_low_confidence_object_dropped_by_index():
    """第二个框置信度低 → 涉及它的关系必须丢弃。"""
    adapter = RelsggAdapter(
        model=_Fake([_Triplet("person", "beside", "person", 0.6,
                              sidx=0, oidx=1)]),
        min_pair_confidence=0.5)
    raw = adapter.infer(_frame(), _boxes(), ["person", "person"],
                        ["beside"], confidences=[0.9, 0.3])
    assert raw == []
    assert adapter.dropped_low_confidence == 1


def test_both_high_kept():
    adapter = RelsggAdapter(
        model=_Fake([_Triplet("person", "beside", "person", 0.6,
                              sidx=0, oidx=1)]),
        min_pair_confidence=0.5)
    raw = adapter.infer(_frame(), _boxes(), ["person", "person"],
                        ["beside"], confidences=[0.9, 0.8])
    assert len(raw) == 1
    assert adapter.dropped_low_confidence == 0


def test_same_label_does_not_dilute():
    """同类多框时不得把低置信框抬到最高分（曾出现该缺陷）。"""
    adapter = RelsggAdapter(
        model=_Fake([_Triplet("person", "beside", "person", 0.6,
                              sidx=1, oidx=0)]),
        min_pair_confidence=0.35)
    # 索引 1 是 0.30（低于门槛），索引 0 是 0.39
    raw = adapter.infer(_frame(), _boxes(), ["person", "person"],
                        ["beside"], confidences=[0.39, 0.30])
    assert raw == [], "低置信框不能被同类高分掩盖"
    assert adapter.dropped_low_confidence == 1


def test_min_score_filter_counts():
    adapter = RelsggAdapter(
        model=_Fake([_Triplet("a", "beside", "b", 0.1, sidx=0, oidx=1)]),
        min_score=0.3)
    raw = adapter.infer(_frame(), _boxes(), ["a", "b"], ["beside"],
                        confidences=[0.9, 0.9])
    assert raw == []
    assert adapter.dropped_low_score == 1


def test_conf_for_label_takes_minimum():
    """按标签回退时取最低置信度（保守，宁可丢弃）。"""
    conf = {0: 0.9, 1: 0.3}
    assert _conf_for_label(conf, ["person", "person"], "person") == 0.3


def test_without_confidences_gate_inactive():
    adapter = RelsggAdapter(
        model=_Fake([_Triplet("a", "beside", "b", 0.6)]),
        min_pair_confidence=0.99)
    raw = adapter.infer(_frame(), _boxes(), ["a", "b"], ["beside"])
    assert len(raw) == 1, "未提供置信度时不做门槛过滤"
