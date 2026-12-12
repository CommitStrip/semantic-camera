# -*- coding: utf-8 -*-
"""第 64 轮：**纯遮挡在预算内是否仍为"完整"**的口径声明与验收。

## 口径声明（本文件的验收基准，读代码确认，非猜测）

`selection.complete` 的语义是"**没有覆盖缺口**"，**不是**"每一帧都确认
有对象"。判据见 `scam/l1_material.py: SelectionLedger.as_dict`：
`complete = (dropped 为空) and (damage is None) and (gaps 为空)`。
即：只有**候选被预算/重复淘汰**、**账目自身落库受损**、或**存在覆盖缺口**
（`gaps`）时才会是 False；对象在某一帧被遮挡、消失了，但三帧都在预算内
被正常处理，**不构成覆盖缺口**，因此 `complete` 仍然可以为 True、
`gaps` 为空。

"对象在这一帧看不见"这件事由**逐帧状态**承载，而不是由 complete 承载：
`source_frames[].match_status` / `request.images[].match_status` 取词表
`confirmed | unknown | unmatched | carried_forward`（第 64 轮起逐帧必有值、
不再留 None）。因此：

  * `complete=True` + 若干帧 `match_status != confirmed` 是**自洽的**，
    它表示"材料没丢"，而不是"每帧都看到了对象"；
  * 反过来，覆盖受损（`detection_drops>0` / `gated_skips>0` / 预算淘汰 /
    材料回收）必须落到 `selection.gaps` 且 `complete=False`；
  * `request.complete` 是请求清单自身的标记（生产实现里恒为 True，
    见 `l1_material.build_request_manifest` 的返回），它描述"清单已生成"，
    与覆盖无关，不能拿来代替 `selection.complete`。

本文件**按当前口径验收，不要求产品改语义**。

验收口径：所有断言都读**生产入库结果**
（`description_versions.payload` 的 `selection` / `source_frames` /
`request`，以及 `events.payload` 的 `selection_ledger`），
不用辅助函数的返回值代替入库。

模型边界桩：走真实提交路径的用例只给一个"返回固定文本"的 provider 桩
（`_BoundaryProvider`），它不参与任何语义判读；预算淘汰用例里的 L2 也只有
固定候选桩（`_L2Stub`）。其余全部走生产代码（EventStore / EventProjector /
UnderstandingWorker / EnhancementPipeline / SelectionLedger）。
"""

from __future__ import annotations

import json
import time

import numpy as np

FRAME_W, FRAME_H = 640, 360

#: 逐帧匹配状态词表（与 scam/l1_material.py 的 MATCH_* 常量一致）。
_STATUS_VOCAB = frozenset({"confirmed", "unknown", "unmatched",
                           "carried_forward"})


# ============ 基础构件 ============


def _frame(seed=0):
    """一张 640x360 合成帧：只为满足生产入口的最小像素门槛。"""
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    arr[0, 0, 0] = seed % 256
    return arr


class _BoundaryProvider:
    """模型边界桩：只返回一句固定文本，不做任何语义判读。"""

    def __init__(self, text="画面中有一名人员经过。"):
        self.text = text
        self.calls = 0

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.calls += 1
        return {"text": self.text}


class _L2Stub:
    """L2 关系推理是模型能力，这里用明确标注的固定候选代替。"""

    def __call__(self, _context):
        from scam.l2_contract import RelationCandidate, Uncertainty

        return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                  "v1", Uncertainty())]


def _seed_event(db, *, camera, run, t=1000.0, tag, observations=()):
    """真实投影器开一个事件，并挂上对象观察。"""
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation

    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion", observed_at=t,
            frame_id="f0-%s" % tag))
        opened = [d.event_id for d in decisions if d.action == "opened"]
        assert opened, "投影器没有开出事件：%r" % (decisions,)
        event = opened[-1]
        for index, spec in enumerate(observations):
            at = spec["at"]
            payload = json.dumps(spec["payload"])
            observation_id = "%s:o%d" % (tag, index)
            store.conn.execute(
                "insert into observations (observation_id, camera_id,"
                " run_id, frame_id, observed_at, time_kind, kind, object_ref,"
                " sub, payload, evidence_refs, received_at)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                (observation_id, camera, run, "f%d-%s" % (index, tag), at,
                 "host_receive", "object", "p%d" % index, 0,
                 payload, "[]", at))
            store.conn.execute(
                "insert into event_observations (event_id, observation_id,"
                " role, attached_at) values (?,?,?,?)",
                (event, observation_id, "member", at))
        store.conn.commit()
        return event


def _source_frames(stamps, *, camera, run):
    """生产提交入口要的源帧描述（身份、采样时刻、相机、批次）。"""
    return [{"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
             "observed_at": stamp, "camera_id": camera, "run_id": run,
             "facts": ()}
            for stamp in stamps]


def _wait(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _run_worker(db, event, stamps, *, camera, run, budget=None,
                enhancement=False, submit_kwargs=None):
    """走**真实提交路径**跑一次理解，返回 (payload, event_payload)。

    payload 取该事件最后一条描述版本（生产落库记录）；
    event_payload 取 events.payload（累计账目落库位置）。
    """
    from scam.understanding_worker import UnderstandingWorker

    provider = _BoundaryProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    if budget is not None:
        worker.l1_budget = budget
    if enhancement:
        from scam.p3_pipeline import EnhancementPipeline

        worker.enhancement = EnhancementPipeline(
            l2_runner=_L2Stub(), l4_fuser=lambda context, relations: None)
    worker.start()
    try:
        frames = [_frame(int(round(stamp * 1000)) % 251) for stamp in stamps]
        worker.submit(event, frames[-1], frames=frames,
                      observed_at=stamps[-1], stage="onset",
                      source_frames=_source_frames(stamps, camera=camera,
                                                   run=run),
                      **(submit_kwargs or {}))
        assert _wait(lambda: worker.status()["ok"] >= 1), (
            "理解线程没有产出描述：%r" % (worker.status(),))
    finally:
        worker.close(timeout_s=5.0)

    from scam.event_store import EventStore

    with EventStore(str(db)) as store:
        versions = store.description_versions(event)
        row = store.conn.execute(
            "select payload from events where event_id=?", (event,)).fetchone()
    assert versions, "事件没有落库描述"
    return (json.loads(versions[-1]["payload"]),
            json.loads((row["payload"] if row is not None else None) or "{}"))


def _selection(payload):
    """落库的累计选材账目（描述版本 payload.selection）。"""
    selection = payload.get("selection")
    assert isinstance(selection, dict), "落库缺少累计选材账目：%r" % (payload,)
    return selection


def _event_ledger(event_payload):
    """事件账目（events.payload.selection_ledger），与描述里同一份累计值。"""
    ledger = event_payload.get("selection_ledger")
    assert isinstance(ledger, dict), (
        "事件 payload 缺少累计账目：%r" % (sorted(event_payload),))
    return ledger


def _gap_kinds(selection):
    return [gap.get("kind") for gap in selection.get("gaps") or ()]


def _statuses(payload):
    """逐帧状态（源帧记录）：[(observed_at, match_status, n_boxes)]。"""
    return [(entry.get("observed_at"), entry.get("match_status"),
             entry.get("n_boxes"))
            for entry in payload.get("source_frames") or ()]


def _two_object_observations():
    """同一个采样时刻的两条对象观察（一次采样产生整帧的多目标）。"""
    return [{"at": 1000.0,
             "payload": {"bbox": [0.10, 0.10, 0.20, 0.30], "cls": "person"}},
            {"at": 1000.0,
             "payload": {"bbox": [0.45, 0.45, 0.20, 0.20], "cls": "person"}}]


# ============ (a) 纯遮挡、预算充足 → 仍为"完整" ============


def test_pure_occlusion_stays_complete_but_not_all_confirmed(tmp_path):
    """口径：纯遮挡不产生覆盖缺口，complete 仍为 True。

    构造：1000.0 有两条对象观察（整帧两个目标）；1001.0 / 1002.0 没有任何
    对象观察（对象被遮挡或离开），三帧全部在提交/材料预算内、无检测丢弃。

    断言（读库）：
      - `selection.complete is True` **且** `selection.gaps` 为空、
        `gap_count == 0`、`dropped` 为空——"材料没丢"；
      - 同一份账目在 events.payload 里也是 complete=True（两处一致）；
      - **同时**逐帧 `match_status` 里有非 confirmed 的状态——证明
        "完整"不等于"每帧都确认有对象"；
      - 三帧都在 `selection.final` 与请求清单里（确实是被处理过，而不是
        被静默减少张数）。
    """
    db = tmp_path / "pure_occlusion.db"
    camera, run = "cam-p64-pure", "run-p64-pure"
    event = _seed_event(db, camera=camera, run=run, tag="p64pure",
                        observations=_two_object_observations())
    payload, event_payload = _run_worker(
        db, event, [1000.0, 1001.0, 1002.0], camera=camera, run=run)

    # 1) 覆盖账目：没有缺口，也没有候选淘汰
    selection = _selection(payload)
    assert selection["complete"] is True, selection
    assert selection.get("gaps") == [], selection
    assert selection.get("gap_count") == 0, selection
    assert selection.get("dropped") == [], selection
    assert selection.get("detection_drops") == 0, selection
    assert selection.get("gated_skips") == 0, selection
    assert selection.get("budget_gaps") == 0, selection
    assert selection.get("damage") is None, selection

    # 2) 同一事实在事件 payload 的累计账目里也成立（不是只有描述里好看）
    ledger = _event_ledger(event_payload)
    assert ledger["complete"] is True, ledger
    assert ledger.get("gaps") == [], ledger

    # 3) 三帧都真的被处理过：final 里有三条，请求清单也是 3 张
    final_ids = [item.get("frame_id") for item in selection.get("final") or ()]
    assert len(final_ids) == 3, (final_ids, selection)
    assert payload["request"]["n_images"] == 3, payload["request"]

    # 4) 逐帧状态承载"对象消失"：confirmed 之后必须出现非 confirmed
    statuses = _statuses(payload)
    assert statuses[0][1] == "confirmed", statuses  # 有检测那一帧是确认的
    assert statuses[0][2] == 2, statuses            # 且真的带着两个框
    for _, status, n_boxes in statuses[1:]:
        assert status is not None, statuses
        assert status in _STATUS_VOCAB, statuses
        assert status != "confirmed", statuses
        assert n_boxes == 0, statuses               # 不借用前帧的框
    assert any(status != "confirmed" for _, status, _ in statuses), statuses

    # 5) "完整"≠"都确认"：整份账目是 complete 的，但确有帧不 confirmed。
    #    这两条同时成立才是本文件声明的口径。
    assert selection["complete"] is True
    assert any(status != "confirmed" for _, status, _ in statuses)


# ============ (b) 同样遮挡 + 覆盖受损 → 必须不完整 ============


def test_coverage_damage_under_occlusion_is_incomplete(tmp_path):
    """口径：覆盖受损必须让 `complete=False` 且留下可审计的 gap。

    与 (a) 的场景相同（1000.0 有检测、后两帧没有），只在其中一条覆盖维度
    上受损，三种受损路径各验一次（同一库、不同 camera+run）：
      1) 快系统侧检测被丢弃（submit 的 detection_drops）→
         gaps 有 detection_dropped、detection_drops>0；
      2) 门控跳过检测（submit 的 gated_skips）→ gaps 有 detection_gated；
      3) 预算淘汰（增强链 + 材料预算）→ gaps 有 budget_insufficient、
         dropped 里能查到被淘汰那一帧的身份与时刻。
    三者都断言 `complete is False`、gaps 非空，且 events.payload 里的累计
    账目同样不完整。
    """
    db = tmp_path / "damaged.db"

    # 1) 检测丢弃
    camera_d, run_d = "cam-p64-drop", "run-p64-drop"
    event_d = _seed_event(db, camera=camera_d, run=run_d, tag="p64drop",
                          observations=_two_object_observations())
    payload_d, event_payload_d = _run_worker(
        db, event_d, [1000.0, 1001.0, 1002.0], camera=camera_d, run=run_d,
        submit_kwargs={"detection_drops": 4})
    selection_d = _selection(payload_d)
    assert selection_d["complete"] is False, selection_d
    assert _gap_kinds(selection_d), selection_d
    assert "detection_dropped" in _gap_kinds(selection_d), selection_d["gaps"]
    assert selection_d.get("detection_drops") == 4, selection_d
    dropped_gap = [gap for gap in selection_d["gaps"]
                   if gap.get("kind") == "detection_dropped"]
    assert dropped_gap[0]["detail"]["count"] == 4, dropped_gap
    ledger_d = _event_ledger(event_payload_d)
    assert ledger_d["complete"] is False, ledger_d
    kinds_d = [gap.get("kind") for gap in ledger_d.get("gaps") or ()]
    assert "detection_dropped" in kinds_d, ledger_d

    # 2) 门控跳过检测（静物/无变化时段的证据空档）
    camera_g, run_g = "cam-p64-gate", "run-p64-gate"
    event_g = _seed_event(db, camera=camera_g, run=run_g, tag="p64gate",
                          observations=_two_object_observations())
    payload_g, event_payload_g = _run_worker(
        db, event_g, [1000.0, 1001.0, 1002.0], camera=camera_g, run=run_g,
        submit_kwargs={"gated_skips": 3})
    selection_g = _selection(payload_g)
    assert selection_g["complete"] is False, selection_g
    assert _gap_kinds(selection_g), selection_g
    assert "detection_gated" in _gap_kinds(selection_g), selection_g["gaps"]
    assert selection_g.get("gated_skips") == 3, selection_g
    ledger_g = _event_ledger(event_payload_g)
    assert ledger_g["complete"] is False, ledger_g

    # 3) 预算淘汰：有候选没能进入理解
    from scam.slow_path import L1Budget

    camera_b, run_b = "cam-p64-budget", "run-p64-budget"
    event_b = _seed_event(db, camera=camera_b, run=run_b, tag="p64budget",
                          observations=_two_object_observations())
    payload_b, event_payload_b = _run_worker(
        db, event_b, [1000.0, 1001.0, 1002.0], camera=camera_b, run=run_b,
        enhancement=True,
        budget=L1Budget(max_frames=2, max_crops=1, crop_max_side=64,
                        material_frames=2))
    selection_b = _selection(payload_b)
    assert selection_b["complete"] is False, selection_b
    assert _gap_kinds(selection_b), selection_b
    assert "budget_insufficient" in _gap_kinds(selection_b), \
        selection_b["gaps"]
    assert selection_b.get("budget_gaps") >= 1, selection_b
    evicted = [item for item in selection_b["dropped"]
               if item.get("reason") == "budget_exhausted"]
    assert evicted, selection_b["dropped"]
    # 被淘汰的是遮挡之后那一帧，身份与时刻都留在账目里
    assert evicted[0]["observed_at"] == 1002.0, evicted
    assert payload_b["request"]["n_images"] < 3, payload_b["request"]
    ledger_b = _event_ledger(event_payload_b)
    assert ledger_b["complete"] is False, ledger_b

    # 受损与"对象消失"是两件事：三种受损场景下逐帧状态依旧逐帧有值
    for payload in (payload_d, payload_g, payload_b):
        for _, status, _n_boxes in _statuses(payload):
            assert isinstance(status, str) and status, payload
            assert status in _STATUS_VOCAB, (status, payload)


# ============ (c) 逐帧状态词表完整性（本轮新修行为）============


def test_every_source_frame_has_vocab_status_not_none(tmp_path):
    """口径：`source_frames[].match_status` **逐帧必有值且落在词表内**。

    四类事件（互不相同 camera+run，同一库）分别制造四种状态，并逐一核对
    **每一条** source_frames：
      1) 同毫秒且有可读框   -> confirmed
      2) 同毫秒但观察坏掉   -> unknown
      3) 事件里有观察但非此帧 -> unmatched
      4) 本批无观察、更早有一次真实检测 -> carried_forward（且 delta>0）
    任何一条为 None、空串或表外词都算失败——这正是本轮修掉的行为。
    """
    db = tmp_path / "vocab.db"
    seen = {}

    # 1) confirmed
    camera_ok, run_ok = "cam-p64-ok", "run-p64-ok"
    event_ok = _seed_event(db, camera=camera_ok, run=run_ok, tag="p64ok",
                           observations=_two_object_observations())
    payload_ok, _ = _run_worker(db, event_ok, [1000.0], camera=camera_ok,
                                run=run_ok)
    seen["confirmed"] = payload_ok

    # 2) 同毫秒但观察内容读不出：unknown
    camera_blind, run_blind = "cam-p64-blind", "run-p64-blind"
    event_blind = _seed_event(
        db, camera=camera_blind, run=run_blind, tag="p64blind",
        observations=[{"at": 1000.0, "payload": {"bbox": None, "cls": None}}])
    payload_blind, _ = _run_worker(db, event_blind, [1000.0],
                                   camera=camera_blind, run=run_blind)
    seen["unknown"] = payload_blind

    # 3) 事件里有观察，但不是这一帧：unmatched
    camera_late, run_late = "cam-p64-late", "run-p64-late"
    event_late = _seed_event(
        db, camera=camera_late, run=run_late, tag="p64late",
        observations=[{"at": 1000.5,
                       "payload": {"bbox": [0.10, 0.10, 0.20, 0.30],
                                   "cls": "person"}}])
    payload_late, _ = _run_worker(db, event_late, [1000.0],
                                  camera=camera_late, run=run_late)
    seen["unmatched"] = payload_late

    # 4) 本批帧都没有观察，但更早有一次真实检测：carried_forward
    camera_stale, run_stale = "cam-p64-stale", "run-p64-stale"
    event_stale = _seed_event(
        db, camera=camera_stale, run=run_stale, tag="p64stale",
        observations=[{"at": 1000.0,
                       "payload": {"bbox": [0.10, 0.10, 0.20, 0.30],
                                   "cls": "person"}}])
    payload_stale, _ = _run_worker(db, event_stale, [1001.0, 1002.0],
                                   camera=camera_stale, run=run_stale)
    seen["carried_forward"] = payload_stale

    # 逐事件：每一条源帧状态都非空、都在词表内
    for expected, payload in seen.items():
        frames = payload.get("source_frames") or ()
        assert frames, expected
        for entry in frames:
            status = entry.get("match_status")
            assert status is not None, (expected, entry)
            assert isinstance(status, str) and status, (expected, entry)
            assert status in _STATUS_VOCAB, (expected, status, entry)
        # 该事件自己的期望状态确实出现了（词表不是靠猜写满的）
        statuses = [entry["match_status"] for entry in frames]
        assert expected in statuses, (expected, statuses)

    # 四种状态在同一份词表里互不相同
    assert set(seen) == set(_STATUS_VOCAB), set(seen)

    # 携带必须露出真实陈旧度，不能显示成距离 0
    carried = [entry for entry in
               (payload_stale.get("source_frames") or ())
               if entry.get("match_status") == "carried_forward"]
    assert carried, payload_stale.get("source_frames")
    assert carried[0]["match_delta_ms"] > 0, carried

    # 逐帧状态完整不影响覆盖口径：这批事件都没有覆盖缺口
    for payload in seen.values():
        assert _selection(payload)["complete"] is True, payload["selection"]
