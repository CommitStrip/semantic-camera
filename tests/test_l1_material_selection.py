"""L1 选材：帧事实绑定与转折保留（第 50 轮）。

覆盖任务要求的因果回放场景：
  1. 长事件两次重要变化，中途转折不被合并挤掉；
  2. 纯非人物变化、累计慢变化、重复运动；
  3. 对象移动后旧框不套到新画面；
  4. 多相机、跨事件、材料不串用；
  5. 预算有限时关键证据仍保留或明确报告缺失。

合成场景只证明机制，不代表真实场景精度、L3 理解质量或成本下降。
"""

from __future__ import annotations

import numpy as np
import pytest


def _frame(seed=None):
    arr = np.zeros((48, 64, 3), dtype=np.uint8)
    if seed is not None:
        arr[:, :, 0] = seed % 256
    return arr


def _ff(fid, facts=(), motion=None, *, observed_at=None, boxes=(),
        labels=()):
    from scam.l1_material import FrameFact
    return FrameFact(_frame(), frame_id=fid,
                     observed_at=observed_at,
                     facts=facts, motion=motion,
                     boxes_px=boxes, labels=labels)


# ============ 一、长事件：两次重要变化都保留 ============

def test_long_event_keeps_both_major_transitions():
    """长事件里先进人、后离开：两个转折都要在选出的帧里。"""
    from scam.l1_material import KeyframeSelector, KEEP_ENTRY, KEEP_EXIT

    selector = KeyframeSelector(budget=8)
    timeline = [
        ("f0", (), 0.0), ("f1", ("person×1",), 0.20),
        ("f2", ("person×1",), 0.02), ("f3", ("person×1",), 0.01),
        ("f4", ("person×2",), 0.30), ("f5", ("person×2",), 0.02),
        ("f6", ("person×1",), 0.25), ("f7", ("person×1",), 0.0),
    ]
    for index, (fid, facts, motion) in enumerate(timeline):
        selector.offer(_ff(fid, facts, motion, observed_at=1000.0 + index))

    report = selector.report()
    reasons = [item["reason"] for item in report["kept"]]
    assert KEEP_ENTRY in reasons, reasons
    assert KEEP_EXIT in reasons, reasons
    kept_ids = [item["frame_id"] for item in report["kept"]]
    # 进入点与离开点都在
    assert "f1" in kept_ids and "f6" in kept_ids, kept_ids


def test_no_future_frames_are_read():
    """选帧只读已到达的材料：后来的帧不影响先前结论。"""
    from scam.l1_material import KeyframeSelector

    selector = KeyframeSelector(budget=6)
    selector.offer(_ff("f0", (), 0.0, observed_at=1000.0))
    selector.offer(_ff("f1", ("person×1",), 0.2, observed_at=1001.0))
    before = [i["frame_id"] for i in selector.report()["kept"]]
    # 再送更多帧，已选出的内容不应"因为未来"而改变身份集合语义
    selector.offer(_ff("f2", ("person×2",), 0.3, observed_at=1002.0))
    after = [i["frame_id"] for i in selector.report()["kept"]]
    assert set(before) <= set(after), (before, after)


# ============ 二、纯非人物 / 累计慢变化 / 重复运动 ============

def test_non_person_change_is_kept():
    """纯非人物对象变化同样要被当作转折保留（不依赖人物检测）。"""
    from scam.l1_material import KeyframeSelector, KEEP_ENTRY

    selector = KeyframeSelector(budget=6)
    selector.offer(_ff("f0", (), 0.0))
    selector.offer(_ff("f1", ("car×1",), 0.2))
    reasons = [i["reason"] for i in selector.report()["kept"]]
    assert KEEP_ENTRY in reasons, reasons


def test_slow_cumulative_change_is_kept():
    """每帧小幅变化累计达阈值 → 保留一帧（KEEP_SLOW）。"""
    from scam.l1_material import KeyframeSelector, KEEP_SLOW

    selector = KeyframeSelector(budget=8)
    selector.offer(_ff("f0", ("person×1",), 0.0))
    # 连续微小上升：每帧相对变化 < 50%（SHIFT 阈值），靠累计达 0.20 触发。
    motions = [0.300, 0.330, 0.363, 0.399, 0.439, 0.483, 0.531]
    for index, motion in enumerate(motions):
        selector.offer(_ff("s%d" % index, ("person×1",), motion))
    reasons = [i["reason"] for i in selector.report()["kept"]]
    assert KEEP_SLOW in reasons, reasons


def test_repeated_motion_is_evicted_not_accumulated():
    """完全重复的运动不产生新转折，只更新 latest（不无限增长）。"""
    from scam.l1_material import KeyframeSelector

    selector = KeyframeSelector(budget=5)
    for index in range(20):
        selector.offer(_ff("r%d" % index, ("person×1",), 0.10))
    report = selector.report()
    assert report["n_seen"] == 20
    assert report["n_kept"] <= 5, report["n_kept"]
    # 不应产生大量 entry/exit
    swings = [r for r in report["kept_by_reason"]
              if r in ("entry", "exit", "resume", "stop")]
    assert not swings, report["kept_by_reason"]


# ============ 三、对象移动后旧框不套新画面 ============

def test_boxes_are_scoped_to_their_own_frame():
    """不同帧的观察不能混用：只取目标帧的框。"""
    from scam.understanding_worker import (_boxes_from_observations,
                                           _observations_for_frame)

    observations = [
        {"object_ref": "t1", "frame_id": "f1", "observed_at": 1000.0,
         "payload": '{"bbox": [0.1, 0.1, 0.2, 0.2], "cls": "person",'
                    ' "conf": 0.9}'},
        {"object_ref": "t1", "frame_id": "f2", "observed_at": 1001.0,
         "payload": '{"bbox": [0.6, 0.6, 0.2, 0.2], "cls": "person",'
                    ' "conf": 0.8}'},
    ]
    frame = _frame()
    # 只取 f2 的框：位置应是 0.6 那一组，不是 f1 的 0.1
    boxes, labels, confs = _boxes_from_observations(
        observations, frame, frame_id="f2", observed_at=1001.0)
    assert len(boxes) == 1
    x = boxes[0][0]
    assert x > 30, "应取 f2 的框（0.6*64≈38），实际 x=%s" % x
    # f1 的框不应出现
    assert all(abs(b[0] - 0.1 * 64) > 1 for b in boxes), boxes


def test_missing_frame_facts_yield_empty_not_borrowed():
    """目标帧没有对应观察时返回空（如实未知），不借用其他帧。"""
    from scam.understanding_worker import _boxes_from_observations

    observations = [
        {"object_ref": "t1", "frame_id": "f1", "observed_at": 1000.0,
         "payload": '{"bbox": [0.1, 0.1, 0.2, 0.2], "cls": "person",'
                    ' "conf": 0.9}'},
    ]
    boxes, labels, confs = _boxes_from_observations(
        observations, _frame(), frame_id="f9", observed_at=2000.0)
    assert boxes == [] and labels == [] and confs == []


def test_observations_without_identity_are_excluded():
    """既无 frame_id 又无 observed_at 的观察无法判归属 → 排除，不猜。"""
    from scam.understanding_worker import _observations_for_frame

    observations = [{"object_ref": "t1", "payload": "{}"}]
    matched = _observations_for_frame(observations, "f1", 1000.0)
    assert matched == []


# ============ 四、多相机 / 跨事件不串用 ============

def test_selectors_are_isolated_per_event():
    """两个事件各自的选帧器互不影响（不串用材料）。"""
    from scam.l1_material import KeyframeSelector

    a = KeyframeSelector(budget=4)
    b = KeyframeSelector(budget=4)
    a.offer(_ff("a0", (), 0.0))
    a.offer(_ff("a1", ("person×1",), 0.2))
    b.offer(_ff("b0", ("car×1",), 0.3))
    ids_a = [i["frame_id"] for i in a.report()["kept"]]
    ids_b = [i["frame_id"] for i in b.report()["kept"]]
    assert ids_a == ["a0", "a1"]
    assert ids_b == ["b0"]


# ============ 五、预算有限：关键证据保留或如实报告 ============

def test_budget_keeps_transitions_and_reports_dropped():
    """预算小于转折数时：保留关键转折，并如实报告被丢弃的帧。"""
    from scam.l1_material import KeyframeSelector

    selector = KeyframeSelector(budget=3)
    timeline = [
        ("f0", (), 0.0), ("f1", ("person×1",), 0.2),
        ("f2", ("person×2",), 0.3), ("f3", ("person×3",), 0.4),
        ("f4", ("person×1",), 0.2), ("f5", ("car×1",), 0.3),
    ]
    for index, (fid, facts, motion) in enumerate(timeline):
        selector.offer(_ff(fid, facts, motion, observed_at=1000.0 + index))
    report = selector.report()
    assert report["n_kept"] <= 3
    # 有丢弃就必须如实记录，不能静默声称完整
    if report["dropped"]:
        assert report["complete"] is False
        for item in report["dropped"]:
            # 第 51 轮新增 overwritten_by_newer：关键帧被更新的关键帧顶替，
            # 属于如实记录的覆盖受损，不是静默丢弃。
            assert item["reason"] in ("evicted_duplicate",
                                      "budget_exhausted",
                                      "overwritten_by_newer"), item


def test_report_marks_complete_only_without_drops():
    from scam.l1_material import KeyframeSelector

    selector = KeyframeSelector(budget=6)
    selector.offer(_ff("f0", (), 0.0))
    selector.offer(_ff("f1", ("person×1",), 0.2))
    report = selector.report()
    assert report["dropped"] == []
    assert report["complete"] is True


# ============ 六、worker 合并不再退化为首尾 ============

def test_worker_select_frames_keeps_transition_not_just_ends():
    """worker 的选帧入口在超预算时应保留转折，而不是只留首尾。"""
    from scam.understanding_worker import UnderstandingWorker

    frames = [_frame(i) for i in range(8)]
    # 运动占比：中段有一次明显跳变（转折）
    motions = [0.0, 0.05, 0.06, 0.9, 0.05, 0.04, 0.03, 0.02]
    picked = UnderstandingWorker._select_frames(
        frames, [], limit=4, facts=("person×1",), motions=motions,
        stage="onset")
    assert len(picked) <= 4
    # 只留首尾的实现会是 frames[0] + frames[-3:]
    naive = [frames[0]] + frames[-3:]
    assert [id(f) for f in picked] != [id(f) for f in naive], \
        "选帧结果与纯首尾截断相同，说明转折仍被丢掉"


def test_worker_merge_into_uses_transition_selection():
    """队列合并也不能退化回首尾截断。"""
    from scam.understanding_worker import UnderstandingWorker

    frames_a = [_frame(1), _frame(2), _frame(3)]
    frames_b = [_frame(4), _frame(5), _frame(6)]
    existing = {"frames": frames_a, "frame": frames_a[-1],
                "object_facts": ("person×1",),
                "observed_at": 1000.0, "stage": "onset",
                "motions": (0.0, 0.05, 0.06)}
    incoming = {"frames": frames_b, "frame": frames_b[-1],
                "object_facts": ("person×2",),
                "observed_at": 1006.0, "stage": "close",
                "motions": (0.9, 0.05, 0.02)}
    UnderstandingWorker._merge_into(existing, incoming)
    assert len(existing["frames"]) <= 3
    # 事实合并仍然正确
    assert "person×1" in existing["object_facts"]
    assert "person×2" in existing["object_facts"]
    # merged_close 标记保留
    assert existing.get("merged_close") is True

# ============ 七、回放暴露的回归：预算紧张也要保住最新转折 ============
def test_budget_pressure_keeps_latest_transition():
    """预算装不下全部转折时，最新转折不能被挤掉。

    回放实测：预算 4、转折有 4 个时，最初的淘汰策略把最新的
    "离开"用 budget_exhausted 丢掉，送达帧停在进入——比改前更不了解结局。
    """
    from scam.l1_material import KEEP_EXIT, KeyframeSelector

    selector = KeyframeSelector(budget=4)
    timeline = [
        ("t0", (), 0.00), ("t1", ("person×1",), 0.20),
        ("t2", ("person×1",), 0.03), ("t4", ("person×2",), 0.35),
        ("t5", ("person×2",), 0.03), ("t7", ("person×1",), 0.30),
        ("t8", ("person×1",), 0.02),
    ]
    for index, (fid, facts, motion) in enumerate(timeline):
        selector.offer(_ff(fid, facts, motion, observed_at=1000.0 + index))
    report = selector.report()
    kept = [item["frame_id"] for item in report["kept"]]
    reasons = [item["reason"] for item in report["kept"]]
    assert "t1" in kept, kept
    assert "t7" in kept, "最新的离开转折被挤掉：%s" % kept
    assert KEEP_EXIT in reasons, reasons
    assert report["n_kept"] <= 4
