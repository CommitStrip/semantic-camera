"""relsgg 适配器：解析与失败路径；真实模型测试按可用性跳过。"""

from __future__ import annotations

import os

import numpy as np
import pytest

from scam.p3_l2 import adapt_candidates
from scam.p3_l2_relsgg import (L2Unavailable, RelsggAdapter, _normalize_proxy_env,
                               load_model, parse_triplet)


def _frame():
    return np.full((360, 640, 3), 120, np.uint8)


class _Triplet:
    """与 relsgg.api.Triplet 的真实字段名一致。"""

    def __init__(self, subject, relation, obj, score):
        self.subject_label = subject
        self.predicate = relation
        self.object_label = obj
        self.score = score


def test_parse_tuple_shape():
    entry = parse_triplet(("person", "riding", "horse", 0.76))
    assert entry == {"subject": "person", "relation": "riding",
                     "obj": "horse", "score_raw": 0.76}


def test_parse_object_shape():
    entry = parse_triplet(_Triplet("person", "watching", "screen", 0.37))
    assert entry["subject"] == "person"
    assert entry["obj"] == "screen"
    assert entry["score_raw"] == pytest.approx(0.37)


def test_parse_dict_shape():
    entry = parse_triplet({"subject": "a", "predicate": "beside",
                           "object": "b", "score": 0.5})
    assert entry["relation"] == "beside"
    assert entry["obj"] == "b"


def test_parse_formatted_string():
    """relsgg 默认输出格式化字符串，必须能解析回来。"""
    entry = parse_triplet("(object-a) --below [0.39]--> (object-b)")
    assert entry == {"subject": "object-a", "relation": "below",
                     "obj": "object-b", "score_raw": pytest.approx(0.39)}


def test_parse_formatted_string_with_spaces():
    entry = parse_triplet("(object-b) --to the left of [0.37]--> (object-a)")
    assert entry["relation"] == "to the left of"
    assert entry["obj"] == "object-a"


def test_parse_rejects_incomplete():
    assert parse_triplet(("only-subject",)) is None
    assert parse_triplet({"subject": "a"}) is None


def test_normalize_proxy_env_fixes_ipv6_bracket():
    """NO_PROXY 含 [::1] 会让 httpx 抛 ValueError，必须规范化。"""
    old = os.environ.get("NO_PROXY")
    try:
        os.environ["NO_PROXY"] = "localhost,127.0.0.1,[::1]"
        _normalize_proxy_env()
        assert "[::1]" not in os.environ["NO_PROXY"]
        assert "::1" in os.environ["NO_PROXY"]
    finally:
        if old is None:
            os.environ.pop("NO_PROXY", None)
        else:
            os.environ["NO_PROXY"] = old


def test_adapter_returns_empty_for_single_box():
    """少于两个对象没有关系可言：返回空而不是编造。"""
    adapter = RelsggAdapter(model=object())
    assert adapter.infer(_frame(), [[0, 0, 10, 10]], ["person"], []) == []


def test_adapter_raises_when_frame_missing():
    adapter = RelsggAdapter(model=object())
    with pytest.raises(L2Unavailable, match="frame_missing"):
        adapter.infer(None, [[0, 0, 1, 1], [1, 1, 2, 2]], [], [])


def test_adapter_wraps_predict_failure():
    class Broken:
        def predict(self, *args, **kwargs):
            raise RuntimeError("boom")

    adapter = RelsggAdapter(model=Broken())
    with pytest.raises(L2Unavailable, match="predict_failed:RuntimeError"):
        adapter.infer(_frame(), [[0, 0, 10, 10], [5, 5, 20, 20]],
                      ["a", "b"], [])


def test_adapter_output_feeds_adapt_candidates():
    class Fake:
        def predict(self, image, boxes, box_labels=None, topk=20):
            return [("person", "watching", "screen", 0.37)]

    adapter = RelsggAdapter(model=Fake())
    raw = adapter.infer(_frame(), [[0, 0, 10, 10], [5, 5, 20, 20]],
                        ["a", "b"], [])
    candidates, rejected = adapt_candidates(raw, vocabulary_id="relsgg")
    assert rejected == []
    assert len(candidates) == 1
    assert candidates[0].relation == "watching"
    assert candidates[0].graph == "spatial"


def test_load_model_raises_unavailable_when_missing(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("no network")

    # _load_relsgg 现在接受 repo_path（上游不是 PyPI 包，需按源码根导入）。
    monkeypatch.setattr("scam.p3_l2_relsgg._load_relsgg",
                        lambda *args, **kwargs: type("R", (), {
                            "from_pretrained": staticmethod(boom)}))
    with pytest.raises(L2Unavailable, match="load_failed"):
        load_model()


def _real_model_available():
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        return False
    try:
        from relsgg import RelateAnything   # noqa: F401
    except ImportError:
        return False
    try:
        snapshot_download("maelic/relsgg-vits16plus", local_files_only=True)
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _real_model_available(),
                    reason="本地无 relsgg 权重")
def test_real_model_produces_candidates():
    """真实模型端到端：必须产出可适配的三元组。"""
    model = load_model(device="cpu")
    adapter = RelsggAdapter(model=model, topk=5)
    frame = _frame()
    frame[100:260, 200:320] = 255
    raw = adapter.infer(frame, [[200, 100, 320, 260], [0, 0, 150, 150]],
                        ["object-a", "object-b"],
                        ["beside", "above", "near"])
    candidates, rejected = adapt_candidates(raw, vocabulary_id="relsgg")
    assert adapter.calls == 1
    assert adapter.failures == 0
    assert candidates, "真实模型应产出至少一条关系候选"
    for candidate in candidates:
        assert candidate.subject and candidate.obj
        assert candidate.relation
