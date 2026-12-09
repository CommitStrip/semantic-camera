"""L2 本地 RelateAnything 适配器单元测试（不触发真实模型下载与加载）。"""

import time

import numpy as np
import pytest

from scam.win11_l2_backend import (
    AdapterIsolated,
    InferFailed,
    InferTimeout,
    ModelUnavailable,
    RelateAnythingAdapter,
)


def _dummy_frame():
    return np.zeros((100, 200, 3), dtype=np.uint8)


def test_fewer_than_two_boxes_returns_empty_without_loading(tmp_path):
    adapter = RelateAnythingAdapter(tmp_path / "missing_repo", tmp_path / "missing.pth")
    assert adapter.infer(_dummy_frame(), [[0, 0, 10, 10]], ["person"], ("next_to",)) == []
    snap = adapter.snapshot()
    assert snap["loaded"] is False
    assert snap["phase"] == "unloaded"


def test_missing_local_files_raise_model_unavailable(tmp_path):
    adapter = RelateAnythingAdapter(tmp_path / "no_repo", tmp_path / "no.pth")
    with pytest.raises(ModelUnavailable) as exc_info:
        adapter.infer(
            _dummy_frame(),
            [[0, 0, 20, 20], [30, 30, 50, 50]],
            ["person", "car"],
            ("next_to",),
        )
    assert exc_info.value.code == "model_unavailable"
    assert exc_info.value.missing


def test_infer_success_timeout_failure_and_close_isolation(monkeypatch, tmp_path):
    adapter = RelateAnythingAdapter(tmp_path, tmp_path / "m.pth", infer_timeout_s=0.1)
    sentinel_model = object()
    adapter._model = sentinel_model

    def ok_predict(model, frame, boxes, labels, vocab):
        assert model is sentinel_model
        return [{"s": 0, "o": 1, "relation": "next_to", "score": 0.9}]

    monkeypatch.setattr(adapter, "_predict_once", ok_predict)
    out = adapter.infer(
        _dummy_frame(),
        [[0, 0, 20, 20], [30, 30, 50, 50]],
        ["person", "person"],
        ("next_to",),
    )
    assert len(out) == 1 and out[0]["relation"] == "next_to"

    def slow_predict(*_a):
        time.sleep(0.25)
        return []

    monkeypatch.setattr(adapter, "_predict_once", slow_predict)
    with pytest.raises(InferTimeout):
        adapter.infer(
            _dummy_frame(),
            [[0, 0, 20, 20], [30, 30, 50, 50]],
            ["person", "person"],
            ("next_to",),
        )
    time.sleep(0.25)  # wait for single-worker thread to release before next call

    def boom_predict(*_a):
        raise ValueError("bad tensor")

    monkeypatch.setattr(adapter, "_predict_once", boom_predict)
    with pytest.raises(InferFailed):
        adapter.infer(
            _dummy_frame(),
            [[0, 0, 20, 20], [30, 30, 50, 50]],
            ["person", "person"],
            ("next_to",),
        )

    closed = adapter.close(timeout_s=1.0)
    assert closed["closed"] is True
    assert adapter.diagnostic()["phase"] == "isolated"
    with pytest.raises(AdapterIsolated):
        adapter.infer(
            _dummy_frame(),
            [[0, 0, 20, 20], [30, 30, 50, 50]],
            ["person", "person"],
            ("next_to",),
        )
