"""习惯化缓存：只复用已确认模式，任一字段变化即不命中。"""

from __future__ import annotations

import numpy as np
import pytest

from scam.p4_habituation import (HabituationCache, motion_grid_signature,
                                 pattern_key, scene_baseline_hash)


def _frame(value=0, size=(120, 160)):
    return np.full((size[1], size[0], 3), value, np.uint8)


def test_baseline_hash_stable_for_same_frame():
    frame = _frame(90)
    assert scene_baseline_hash(frame) == scene_baseline_hash(frame.copy())


def test_baseline_hash_differs_for_different_scene():
    assert scene_baseline_hash(_frame(20)) != scene_baseline_hash(_frame(200))


def test_baseline_hash_none_for_missing():
    assert scene_baseline_hash(None) is None


def test_grid_signature_order_independent():
    a = motion_grid_signature([[0.1, 0.1, 0.2, 0.2], [0.6, 0.6, 0.1, 0.1]])
    b = motion_grid_signature([[0.6, 0.6, 0.1, 0.1], [0.1, 0.1, 0.2, 0.2]])
    assert a == b


def test_grid_signature_empty():
    assert motion_grid_signature([]) == "empty"


def test_key_requires_all_fields():
    base = dict(camera_id="cam1", baseline_hash="h", grid_signature="g",
                classes=("person",), model_ref="m1")
    assert pattern_key(**base)
    for missing in ("camera_id", "baseline_hash", "grid_signature",
                    "model_ref"):
        broken = dict(base)
        broken[missing] = None
        assert pattern_key(**broken) is None, missing


def test_key_changes_when_class_set_changes():
    base = dict(camera_id="cam1", baseline_hash="h", grid_signature="g",
                model_ref="m1")
    assert pattern_key(classes=("person",), **base) != \
        pattern_key(classes=("person", "cup"), **base)


def test_key_changes_when_model_changes():
    base = dict(camera_id="cam1", baseline_hash="h", grid_signature="g",
                classes=("person",))
    assert pattern_key(model_ref="m1", **base) != \
        pattern_key(model_ref="m2", **base)


def test_unconfirmed_text_not_cached():
    cache = HabituationCache()
    assert cache.put("k", "描述", confirmed=False) is False
    assert cache.get("k") is None
    assert cache.status()["entries"] == 0


def test_confirmed_text_hits_and_marks_source():
    cache = HabituationCache()
    assert cache.put("k", "描述", confirmed=True) is True
    hit = cache.get("k")
    assert hit["text"] == "描述"
    assert hit["source"] == "habituation"
    assert cache.status()["hits"] == 1


def test_miss_counted_for_unknown_key():
    cache = HabituationCache()
    assert cache.get("nope") is None
    assert cache.status()["misses"] == 1


def test_cache_is_bounded_and_evicts_lru():
    # 关闭 TTL：本测试只验证容量淘汰，用伪造时间戳会与真实时间冲突。
    cache = HabituationCache(max_entries=2, ttl_s=None)
    cache.put("a", "A", confirmed=True, now=1.0)
    cache.put("b", "B", confirmed=True, now=2.0)
    cache.get("a", now=3.0)          # a 变最近使用
    cache.put("c", "C", confirmed=True, now=4.0)
    assert cache.get("b") is None, "最久未用的 b 应被淘汰"
    assert cache.get("a") is not None
    assert cache.get("c") is not None
    assert cache.status()["evictions"] >= 1


def test_invalidate_removes_entry():
    cache = HabituationCache()
    cache.put("k", "描述", confirmed=True)
    assert cache.invalidate("k") is True
    assert cache.get("k") is None


def test_invalid_capacity_rejected():
    with pytest.raises(ValueError):
        HabituationCache(max_entries=0)
