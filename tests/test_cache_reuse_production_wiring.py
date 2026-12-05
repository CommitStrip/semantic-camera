"""缓存复用开关的**生产装配**路径测试。

为什么要这个文件：p37 的 tests/test_cache_reuse_hit_path.py 是这样验证开关的——
先证明「缓存接上能命中」，再手工传 None 模拟关闭。那只证明 _habituation_hit 的行为，
**没有证明配置真的控制了生产缓存装配**。

本文件跑真实生产入口 main()，只替换外部依赖（摄像头/模型/阻塞循环），
**不替换**待验证的三段：
  1. 开关解析   —— win11_convergence._cache_reuse_switch
  2. 缓存构造   —— HabituationCache(event_db=...)
  3. 传给 worker —— build_runtime(habituation=...)

做法：把 build_runtime 换成只记录 kwargs 的桩，于是能在不启动相机、
不加载模型、不进阻塞循环的前提下，看到 main() **实际传给运行时**的 habituation。
缓存是否为 None **完全由产品代码决定**，测试不参与该决策。

覆盖四种配置：
  A 新配置无显式开关 → 不装配，不尝试复用
  B 新配置显式开启   → 实际装配，写入已确认+指纹一致条目后经真实 _habituation_hit 命中
  C 旧配置无开关     → 保留原有开启行为
  D 旧配置显式关闭   → 不装配，不尝试复用
"""

from __future__ import annotations

import contextlib
import io
import json
import threading

import numpy as np
import pytest


# ------------------------------------------------------------ 外部依赖替身


class _StubRuntime:
    """替代真实运行时：不启动相机线程、不加载模型、不阻塞。

    只实现 main() 实际会用到的成员（register_aux_thread / snapshot / status /
    stop / stop_event / understanding）。产品若新增依赖会立刻显式报错，
    不会被静默吞掉。
    """

    understanding_provider = None
    understanding = None

    def __init__(self):
        self.started = False
        self.stopped = False
        # 主循环 runtime.stop_event.wait(...) 等停机信号；置位后立即退出。
        self.stop_event = threading.Event()
        self.stop_event.set()
        self.aux_threads = []

    def start(self):
        self.started = True
        return self

    def stop(self, *args, **kwargs):
        self.stopped = True
        return []          # 存活线程列表：空表示全部退出

    def status(self):
        # main() 的收尾分支会读 status["errors"]（错误计数）。
        return {"state": "stopped", "cameras": [], "errors": []}

    def snapshot(self):
        return {}

    def register_aux_thread(self, thread, *, timeout_s=None):
        self.aux_threads.append(thread)
        return thread

@pytest.fixture()
def captured(monkeypatch):
    """把 build_runtime 换成记录桩，返回 (captured, runtime_holder)。

    只替换「运行时的其余装配」，`habituation=` 这个 kwargs 由产品入口决定并原样传进来，
    所以 captured["habituation"] 就是生产入口真实的装配结果。
    """
    from scam import win11_convergence as convergence

    record = {}
    holder = {}

    def stub_build_runtime(venue, cameras, **kwargs):
        record["habituation"] = kwargs.get("habituation")
        record["n_cameras"] = len(cameras)
        record["called"] = True
        runtime = _StubRuntime()
        holder["runtime"] = runtime
        return runtime

    monkeypatch.setattr(convergence, "build_runtime", stub_build_runtime)
    return record


# ---------------------------------------------------------------- 配置夹具


def _write_venue(tmp_path, extra):
    """写一份可用配置：一个本地文件相机、检测器 none、不录像。"""
    media = tmp_path / "media.mp4"
    if not media.is_file():
        media.write_bytes(b"\x00" * 4096)
    venue = {
        "version": "0.4",
        "venue": "win11-workstation",
        "cameras": [{
            "id": "c1", "name": "装配验证", "enabled": True,
            "source": str(media), "source_kind": "file",
            "detector": {"engine": "none"},
            "grid": {"rows": 18, "cols": 22}, "zones": [],
            "schedule": [{"from": "00:00", "to": "23:59"}],
            "record_enabled": False,
        }],
    }
    venue.update(extra)
    path = tmp_path / "venue.json"
    path.write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")
    return str(path), str(media)


def _run_main(captured, config_path, db_path):
    """跑真实 main()（绕过单实例锁），返回退出码。"""
    from scam import win11_convergence as convergence
    stop = threading.Event()
    stop.set()          # 立刻置位：主循环尽快退出，不真的常驻
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        return convergence.main.__wrapped__(
            ["--config", config_path, "--db", db_path, "--no-workbench"],
            stop_event=stop)


NEW_BASE = {"policy_defaults": "generic"}
OLD_BASE = {}



# ------------------------------------------- A. 新配置无显式开关：不装配


def test_new_config_without_switch_does_not_assemble(tmp_path, captured):
    """新配置（policy_defaults=generic）未写 cache_reuse_enabled → 生产入口不装配缓存。"""
    config_path, _media = _write_venue(tmp_path, dict(NEW_BASE))
    rc = _run_main(captured, config_path, str(tmp_path / "e.db"))
    assert captured.get("called") is True, "main() 未跑到运行时装配点"
    assert captured["habituation"] is None, \
        "新配置默认应不装配缓存，实际装配了 %r" % (captured["habituation"],)
    assert rc in (0, None), rc


def test_new_config_without_switch_does_not_attempt_reuse(tmp_path, captured):
    """不装配的直接后果：worker 侧 _habituation_hit 不尝试复用。"""
    from scam.understanding_worker import UnderstandingWorker
    config_path, _media = _write_venue(tmp_path, dict(NEW_BASE))
    _run_main(captured, config_path, str(tmp_path / "e.db"))
    worker = object.__new__(UnderstandingWorker)
    worker.habituation = captured["habituation"]
    worker._lock = threading.Lock()
    worker._stats = {}
    worker.model_ref = "local/test"
    assert worker._habituation_hit(
        {"camera_id": "c1", "event_id": "e1"}, [], ["person"]) is None
    assert worker._stats == {}, worker._stats


# ------------------------- B. 新配置显式开启：实际装配 + 真实命中


def _seed_confirmed_pattern(cache, camera="c1", facts=("person",),
                            text="地垫上有个纸箱"):
    """向**生产装配出来的那个缓存实例**写入已确认且指纹一致的条目。

    返回 (frame, key)：frame 供 _habituation_hit 算同一基线，key 供事后核对。
    """
    from scam.p4_habituation import (motion_grid_signature, pattern_key,
                                     scene_baseline_hash)
    from scam.experience import fact_signature
    frame = np.full((36, 64, 3), 90, dtype=np.uint8)
    classes = tuple(str(item).split("×")[0] for item in facts)
    key = pattern_key(camera_id=camera,
                      baseline_hash=scene_baseline_hash(frame),
                      grid_signature=motion_grid_signature([]),
                      classes=classes, model_ref="local/test")
    assert key, "未能构造模式键"
    cache.put(key, text, confirmed=True,
              extra={"fact_signature": fact_signature(None, list(facts)),
                     "camera_id": camera})
    return frame, key


def test_new_config_explicit_on_assembles_real_cache(tmp_path, captured):
    """新配置显式 cache_reuse_enabled=true → 生产入口实际装配 HabituationCache。"""
    from scam.p4_habituation import HabituationCache
    extra = dict(NEW_BASE)
    extra["l3"] = {"confirmation": {"cache_reuse_enabled": True}}
    config_path, _media = _write_venue(tmp_path, extra)
    _run_main(captured, config_path, str(tmp_path / "e.db"))
    cache = captured["habituation"]
    assert isinstance(cache, HabituationCache), \
        "显式开启应装配 HabituationCache，实际 %r" % (cache,)


def test_new_config_explicit_on_hits_through_real_path(tmp_path, captured):
    """装配出来的缓存写入条目后，经真实 _habituation_hit 命中。"""
    from scam.understanding_worker import UnderstandingWorker
    extra = dict(NEW_BASE)
    extra["l3"] = {"confirmation": {"cache_reuse_enabled": True}}
    config_path, _media = _write_venue(tmp_path, extra)
    _run_main(captured, config_path, str(tmp_path / "e.db"))
    cache = captured["habituation"]
    assert cache is not None, "显式开启应装配缓存"
    frame, key = _seed_confirmed_pattern(cache)
    assert cache.get(key) is not None, "条目未写入装配出来的缓存"
    worker = object.__new__(UnderstandingWorker)
    worker.habituation = cache
    worker._lock = threading.Lock()
    worker._stats = {}
    worker.model_ref = "local/test"
    hit = worker._habituation_hit(
        {"camera_id": "c1", "event_id": "e1"}, [frame], ["person"])
    assert hit == "地垫上有个纸箱", hit
    assert worker._stats.get("experience_hits") == 1, worker._stats



# --------------------------------- C. 旧配置无开关：保留原有开启行为


def test_legacy_config_without_switch_keeps_assembling(tmp_path, captured):
    """旧配置（无 policy_defaults 标记）→ 保持原行为：装配缓存。"""
    from scam.p4_habituation import HabituationCache
    config_path, _media = _write_venue(tmp_path, dict(OLD_BASE))
    _run_main(captured, config_path, str(tmp_path / "e.db"))
    cache = captured["habituation"]
    assert isinstance(cache, HabituationCache), \
        "旧配置应保持装配，实际 %r" % (cache,)


def test_legacy_config_without_switch_can_still_hit(tmp_path, captured):
    """旧配置装配出的缓存同样能经真实路径命中（证明不是空壳）。"""
    from scam.understanding_worker import UnderstandingWorker
    config_path, _media = _write_venue(tmp_path, dict(OLD_BASE))
    _run_main(captured, config_path, str(tmp_path / "e.db"))
    cache = captured["habituation"]
    assert cache is not None, "旧配置应装配缓存"
    frame, _key = _seed_confirmed_pattern(cache)
    worker = object.__new__(UnderstandingWorker)
    worker.habituation = cache
    worker._lock = threading.Lock()
    worker._stats = {}
    worker.model_ref = "local/test"
    hit = worker._habituation_hit(
        {"camera_id": "c1", "event_id": "e1"}, [frame], ["person"])
    assert hit == "地垫上有个纸箱", hit


# ------------------------------- D. 旧配置显式关闭：不装配


def test_legacy_config_explicit_off_does_not_assemble(tmp_path, captured):
    """旧配置显式 cache_reuse_enabled=false → 不装配。"""
    extra = dict(OLD_BASE)
    extra["l3"] = {"confirmation": {"cache_reuse_enabled": False}}
    config_path, _media = _write_venue(tmp_path, extra)
    _run_main(captured, config_path, str(tmp_path / "e.db"))
    assert captured["habituation"] is None, \
        "显式关闭应不装配，实际 %r" % (captured["habituation"],)


def test_legacy_config_explicit_off_does_not_attempt_reuse(tmp_path, captured):
    from scam.understanding_worker import UnderstandingWorker
    extra = dict(OLD_BASE)
    extra["l3"] = {"confirmation": {"cache_reuse_enabled": False}}
    config_path, _media = _write_venue(tmp_path, extra)
    _run_main(captured, config_path, str(tmp_path / "e.db"))
    worker = object.__new__(UnderstandingWorker)
    worker.habituation = captured["habituation"]
    worker._lock = threading.Lock()
    worker._stats = {}
    worker.model_ref = "local/test"
    assert worker._habituation_hit(
        {"camera_id": "c1", "event_id": "e1"}, [], ["person"]) is None
    assert worker._stats == {}, worker._stats


# ------------------ 交叉验证：证明本文件的断言依赖真实开关解析


def test_switch_resolution_is_what_controls_assembly(tmp_path, captured,
                                                   monkeypatch):
    """把 _cache_reuse_switch 恒定为 True，新配置「无开关」必须变成装配。

    这个用例不是测产品，而是**证明上面的断言真的依赖开关解析**：
    如果生产入口忽略开关，这里的结果就与期望不符。
    """
    from scam import win11_convergence as convergence
    from scam.p4_habituation import HabituationCache
    monkeypatch.setattr(convergence, "_cache_reuse_switch",
                        lambda l3, venue: True)
    config_path, _media = _write_venue(tmp_path, dict(NEW_BASE))
    _run_main(captured, config_path, str(tmp_path / "e.db"))
    assert isinstance(captured["habituation"], HabituationCache), \
        "开关被固定为 True 时必须装配——否则说明入口没看开关"


def test_switch_forced_false_disables_all_assembly(tmp_path, captured,
                                                    monkeypatch):
    """反向：把开关恒定为 False，旧配置「无开关」也必须变成不装配。"""
    from scam import win11_convergence as convergence
    monkeypatch.setattr(convergence, "_cache_reuse_switch",
                        lambda l3, venue: False)
    config_path, _media = _write_venue(tmp_path, dict(OLD_BASE))
    _run_main(captured, config_path, str(tmp_path / "e.db"))
    assert captured["habituation"] is None, \
        "开关被固定为 False 时必须不装配"
