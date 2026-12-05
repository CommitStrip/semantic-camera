"""缓存复用真实路径：带缓存走 _habituation_hit 的命中与拒绝。

第 37 轮补验收缺口。此前 tests/test_confirm_reuse_real_paths.py 的缓存用例只做两件事：
  - habituation=None 后调用 _habituation_hit（证明"不尝试"，但缓存是空的）；
  - 直接调 experience.can_reuse()（跳过生产路径）。
都没有"先向缓存写入带指纹的条目，再经 _habituation_hit 命中或拒绝"。

本文件补的六条路径：
  1. 有缓存 + 指纹一致 + 已确认  → **命中**，返回条目文本，计数 experience_hits+1
  2. 有缓存 + 指纹不符        → **拒绝**，计数 experience_rejected+1
  3. 开关关闭（habituation=None）→ 不尝试，直接 None
  4. 未确认条目（confirmed=False）→ **写入即被拒绝**，缓存里没有它
  5. 条目无 fact_signature     → **拒绝**，计数 experience_rejected+1
  6. 没有 frames               → 不尝试（无法算基线，不猜）

强制门槛（本轮不动）：
  - p4_habituation.put() 的 `if not confirmed: return False`
  - _habituation_hit() 的 `if not (hit or {}).get("fact_signature"): return None`
  - experience.can_reuse() 的指纹相等校验
"""

from __future__ import annotations

import threading

import numpy as np
import pytest


# ------------------------------------------------------------------ 工具


def _frame(value=90):
    """固定内容的帧：同一份内容才能算出同一个场景基线哈希。"""
    return np.full((36, 64, 3), value, dtype=np.uint8)


def _make_worker(cache):
    """只装配 _habituation_hit 需要的字段，不启动任何线程。"""
    from scam.understanding_worker import UnderstandingWorker
    worker = object.__new__(UnderstandingWorker)
    worker.habituation = cache
    worker._lock = threading.Lock()
    worker._stats = {}
    worker.model_ref = "local/test"
    return worker


def _pattern_key(*, frame, facts, camera="cam1", model_ref="local/test"):
    from scam.p4_habituation import motion_grid_signature, pattern_key
    from scam.p4_habituation import scene_baseline_hash
    classes = tuple(str(item).split("×")[0] for item in facts)
    return pattern_key(camera_id=camera,
                       baseline_hash=scene_baseline_hash(frame),
                       grid_signature=motion_grid_signature([]),
                       classes=classes, model_ref=model_ref)


def _seed_cache(cache, *, frame, facts, camera="cam1", text="地垫上有个纸箱",
                with_signature=True, confirmed=True):
    """向缓存写入一条带（或不带）事实指纹的条目。返回写入用的 key。"""
    from scam.experience import fact_signature
    key = _pattern_key(frame=frame, facts=facts, camera=camera)
    assert key, "未能构造模式键"
    extra = {"camera_id": camera}
    if with_signature:
        extra["fact_signature"] = fact_signature(None, facts)
    cache.put(key, text, confirmed=confirmed, extra=extra)
    return key


EVENT = {"camera_id": "cam1", "event_id": "e1"}


# ------------------------------ 1. 带缓存命中（真实复用路径）


def test_hit_with_cache_and_matching_signature():
    """缓存里有已确认且指纹一致的条目 → _habituation_hit 命中并返回文本。"""
    from scam.p4_habituation import HabituationCache
    frame = _frame()
    cache = HabituationCache()
    _seed_cache(cache, frame=frame, facts=["person"], text="地垫上有个纸箱")
    worker = _make_worker(cache)
    hit = worker._habituation_hit(EVENT, [frame], ["person"])
    assert hit == "地垫上有个纸箱", hit
    assert worker._stats.get("experience_hits") == 1, worker._stats
    assert "experience_rejected" not in worker._stats, worker._stats


def test_hit_uses_copy_of_cache_entry():
    """命中时 _habituation_hit 经 cache.get() 拿到的是**副本**。

    观测到的事实（p37 实测）：get() 返回 dict(entry, source='habituation')，
    因此 record_reuse() 只改副本，缓存内条目的 reuse_count 不随之增长。

    本用例只固定「拿到的是副本」这一事实与当前的复用计数表现，
    **不**把它当作正确契约：内存命中不计入 reuse_count 可能是计数缺口，
    将来若改成回写缓存，本用例应随之调整（断言会明确失败，提示复核）。
    """
    from scam.p4_habituation import HabituationCache
    frame = _frame()
    cache = HabituationCache()
    key = _seed_cache(cache, frame=frame, facts=["person"])
    first = cache.get(key)
    assert first is not cache.get(key), "get() 应返回副本"
    worker = _make_worker(cache)
    assert worker._habituation_hit(EVENT, [frame], ["person"]) is not None
    after = cache.get(key)
    assert after.get("reuse_count") is None, after


# ------------------------------------- 2. 指纹不符必须拒绝


def test_other_facts_produce_different_key_so_no_hit():
    """facts 变了 → 模式键随之变 → 查不到条目（提前返回，不计数）。

    这只是普通类别输入下的**实测表现**：key 与 fact_signature 都由同一套
    classes 规则派生，所以换了类别通常先因键不同而不命中。
    但有限样本不能推出一般结论——键的派生规则将来若变化，或结构化字段
    （人数/姿态/关系）参与 key 之外的分歧，都可能出现"键命中而指纹不符"。
    该情形由 test_reject_dirty_entry_with_mismatched_signature 单独覆盖。
    """
    from scam.p4_habituation import HabituationCache
    frame = _frame()
    cache = HabituationCache()
    _seed_cache(cache, frame=frame, facts=["person"])
    worker = _make_worker(cache)
    hit = worker._habituation_hit(EVENT, [frame], ["car"])
    assert hit is None, hit
    # 键不同 → cache.get 未命中 → 提前返回，不进入 can_reuse 判定
    assert worker._stats == {}, worker._stats


def test_reject_dirty_entry_with_mismatched_signature():
    """模拟持久化脏数据：key 对得上但指纹属于别的场景 → can_reuse 拒绝。

    这是 can_reuse 拒绝分支**在生产路径上唯一可到达**的方式
    （正常写入下 key 与指纹同源，不会分歧）。
    """
    from scam.p4_habituation import HabituationCache
    frame = _frame()
    cache = HabituationCache()
    key = _pattern_key(frame=frame, facts=["person"])
    cache.put(key, "脏数据结论", confirmed=True,
              extra={"fact_signature": "deadbeef" * 4,
                     "camera_id": "cam1"})
    worker = _make_worker(cache)
    hit = worker._habituation_hit(EVENT, [frame], ["person"])
    assert hit is None, hit
    assert worker._stats.get("experience_rejected") == 1, worker._stats
    assert "experience_hits" not in worker._stats, worker._stats


# ------------------------- 3. 开关关闭：不尝试复用（缓存非空也不看）


def test_switch_off_does_not_attempt_even_with_populated_cache():
    """关键对照：缓存里**有**可命中的条目，但开关关闭（habituation=None）→ 不命中。"""
    from scam.p4_habituation import HabituationCache
    frame = _frame()
    cache = HabituationCache()
    _seed_cache(cache, frame=frame, facts=["person"], text="不该被用到")
    # 同一个缓存实例单独验证"如果接上就会命中"，确保对照有效
    assert _make_worker(cache)._habituation_hit(
        EVENT, [frame], ["person"]) == "不该被用到"
    # 开关关闭：不接缓存
    worker_off = _make_worker(None)
    assert worker_off._habituation_hit(EVENT, [frame], ["person"]) is None
    assert worker_off._stats == {}, worker_off._stats


def test_cache_reuse_switch_governs_construction(tmp_path):
    """生产开关 _cache_reuse_switch：新配置默认关、旧配置默认开、显式覆盖。"""
    from scam.win11_convergence import _cache_reuse_switch
    # 新配置默认关闭 → 不构造缓存 → _habituation_hit 不尝试
    assert _cache_reuse_switch({}, {"policy_defaults": "generic"}) is False
    # 旧配置默认开启
    assert _cache_reuse_switch({}, {"version": "0.4"}) is True
    # 显式覆盖
    assert _cache_reuse_switch(
        {"confirmation": {"cache_reuse_enabled": True}},
        {"policy_defaults": "generic"}) is True
    assert _cache_reuse_switch(
        {"confirmation": {"cache_reuse_enabled": False}},
        {"version": "0.4"}) is False


# ------------------- 4. 未确认条目：写入口槛（强制，不得放宽）


def test_unconfirmed_entry_cannot_be_written():
    """put(confirmed=False) 必须拒绝写入——未确认不得入缓存。"""
    from scam.p4_habituation import HabituationCache
    frame = _frame()
    cache = HabituationCache()
    key = _seed_cache(cache, frame=frame, facts=["person"],
                      text="未确认的结论", confirmed=False)
    assert cache.get(key) is None, "未确认条目不该出现在缓存里"
    worker = _make_worker(cache)
    assert worker._habituation_hit(EVENT, [frame], ["person"]) is None


def test_confirmed_entry_can_be_written():
    """对照组：confirmed=True 才写得进去。"""
    from scam.p4_habituation import HabituationCache
    frame = _frame()
    cache = HabituationCache()
    key = _seed_cache(cache, frame=frame, facts=["person"],
                      text="已确认的结论", confirmed=True)
    assert cache.get(key) is not None
    assert cache.get(key)["text"] == "已确认的结论"


# ----------------------- 5. 条目缺指纹：拒绝复用（强制门槛）


def test_reject_entry_without_fact_signature_before_can_reuse():
    """条目在缓存里但没带 fact_signature → **提前拦截**，不进入 can_reuse。

    为什么要 spy 而不是只看结果：无指纹条目若继续走 can_reuse，
    也会因为 expected 为空而返回 False —— 两条路径结果相同，只看 None
    无法区分。这里断言 can_reuse **一次都没被调用**，才真正钉住提前拦截。
    """
    from scam.p4_habituation import HabituationCache
    import scam.experience as experience
    frame = _frame()
    cache = HabituationCache()
    _seed_cache(cache, frame=frame, facts=["person"],
                text="无指纹条目", with_signature=False)
    worker = _make_worker(cache)
    calls = {"n": 0}
    original = experience.can_reuse

    def spy(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    experience.can_reuse = spy
    try:
        hit = worker._habituation_hit(EVENT, [frame], ["person"])
    finally:
        experience.can_reuse = original
    assert hit is None, hit
    assert calls["n"] == 0, "无指纹条目应在 can_reuse 之前被拦截"
    assert worker._stats.get("experience_rejected") == 1, worker._stats


def test_verified_entry_does_reach_can_reuse():
    """对照：带指纹且一致的条目**会**进入 can_reuse（证明上面 0 次不是恒为 0）。"""
    from scam.p4_habituation import HabituationCache
    import scam.experience as experience
    frame = _frame()
    cache = HabituationCache()
    _seed_cache(cache, frame=frame, facts=["person"])
    worker = _make_worker(cache)
    calls = {"n": 0}
    original = experience.can_reuse

    def spy(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    experience.can_reuse = spy
    try:
        hit = worker._habituation_hit(EVENT, [frame], ["person"])
    finally:
        experience.can_reuse = original
    assert hit is not None, "带指纹条目应命中"
    assert calls["n"] == 1, calls


# ----------------------------- 6. 无 frames / 键不完整：不猜


def test_no_frames_does_not_attempt():
    from scam.p4_habituation import HabituationCache
    frame = _frame()
    cache = HabituationCache()
    _seed_cache(cache, frame=frame, facts=["person"])
    worker = _make_worker(cache)
    assert worker._habituation_hit(EVENT, [], ["person"]) is None
    assert worker._stats == {}, worker._stats


def test_missing_camera_does_not_attempt():
    """事件缺 camera_id → pattern_key 返回 None → 不猜。"""
    from scam.p4_habituation import HabituationCache
    frame = _frame()
    cache = HabituationCache()
    _seed_cache(cache, frame=frame, facts=["person"])
    worker = _make_worker(cache)
    assert worker._habituation_hit({"event_id": "e1"}, [frame],
                                   ["person"]) is None


# --------------- 强制门槛仍在源码里（防止日后被静默删掉）


def test_put_guard_still_present():
    import inspect
    from scam.p4_habituation import HabituationCache
    src = inspect.getsource(HabituationCache.put)
    assert "if not confirmed:" in src
    assert "return False" in src


def test_hit_signature_guard_still_present():
    """源码层守卫：无指纹提前返回 与 can_reuse 调用必须同时存在。"""
    import inspect
    from scam.understanding_worker import UnderstandingWorker
    src = inspect.getsource(UnderstandingWorker._habituation_hit)
    assert "fact_signature" in src
    assert "can_reuse" in src
    # 提前拦截那行必须真的存在（不是被注释/短路掉）
    assert 'if not (hit or {}).get("fact_signature"):' in src


def test_can_reuse_not_weakened():
    from scam.experience import can_reuse
    assert can_reuse(None) is False
    assert can_reuse({}) is False
    assert can_reuse({"fact_signature": "a"}, signature="b") is False
    assert can_reuse({"fact_signature": "a"}, signature="a") is True


def test_identity_gate_not_touched():
    from scam.win11_l3_tasks import _text_item
    assert _text_item("门口有人", True)["certainty"] == "model_inferred"
