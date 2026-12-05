# -*- coding: utf-8 -*-
"""叙事缺口的**事件作用域**隔离：补叙事不得借用别的事件的缺口说明。

背景（第 81 轮生产改动）：UnderstandingWorker._run_narrative 此前读实例级的
self._last_gap_note 来决定「这条叙事要不要按覆盖缺口拦截」。那个字段是
**最近一次跑过模型的事件**留下的缺口说明，而补叙事是空闲线程按**另一个**
event_id 走的——直接读它，等于拿 A 事件的缺口给 B 事件的叙事做判定（跨事件
错配），后果两种，都很糟：

  * 误拦：B 事件材料完整，却被 A 的缺口逼着加缺口声明、还被记上命中词；
  * 漏拦：B 事件真有缺口，实例字段却被别的事件的空说明覆盖，拦截静默失效。

修复后 _run_narrative 只在 event_id 作用域内取账目：
事件行 payload[LEDGER_PAYLOAD_KEY] → 最新描述版本 payload["selection"] →
两处都没有就传 None（没有依据，拦截不跑）。依据来源落库为 gap_note_source。

本文件固定三件事（全部走真实的 _run_narrative，不复制它的实现）：

  1. 本事件没有缺口账目、实例上残留别的事件的缺口说明 → 不得被误拦；
  2. 本事件真有缺口 → 仍然要拦；
  3. 对照组：把取账目那段换回旧写法（读实例字段）→ 误拦**能复现**，
     以此证明第 1 条是修复带来的行为变化，而不是断言写松了。
"""

from __future__ import annotations

import json

import numpy as np

from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.l1_material import SelectionLedger
from scam.observation import Observation


#: 完整三段叙事；「推断」段故意写了词表里的确定结论「拿走了」——
#: 这样「有没有被缺口拦截」能从正文与 gap_blocked_terms 两处同时看出来。
GOOD = ("依据：画面里有一名穿浅色上衣的人站在门口，检测到 1 个人。\n"
        "推断：他拿走了门口的包裹，随后离开。\n"
        "不确定：看不清面部，无法判断身份。")

#: 覆盖缺口（L1 账目 gaps 的一条真实形状）。
GAP = {"kind": "detection_gated", "round": 1, "at": 1000.0,
       "detail": {"skipped": 3}}

#: 别的事件的缺口说明（实例级残留 / 对照组注入用）。
STALE_NOTE = ("\n【覆盖缺口，必须遵守】本次材料存在缺口（detection_gated）："
              "这几帧之间可能有未被采集的画面。")


class NarratingProvider:
    """只回一段固定叙事；记录调用次数，用于证明真的跑过模型。"""

    def __init__(self, text=GOOD):
        self.text = text
        self.calls = 0

    def understand_frames(self, prompt, frames, meta=None):
        self.calls += 1
        return {"text": self.text}


def _seed_event(db, *, camera_id="cam1", t_start=1000.0, frame=True):
    """开一个事件并闭合它，附一张帧证据与一版描述；返回 event_id。

    注意：不写任何缺口账目——账目由各用例自己决定写不写，这是被测变量。
    """
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera_id, run_id="r1", kind="motion",
            observed_at=t_start, frame_id="f%s" % (int(t_start),)))
        event_id = [d.event_id for d in decisions
                    if d.action == "opened"][-1]
        store.close_event(event_id, t_end=t_start + 60.0,
                          end_reason="quiesce_timeout")
        store.add_description("desc:%s:v1" % event_id, event_id, 1, "vlm",
                              "一名穿浅色上衣的人站在门口", "low",
                              model_ref="fake", t_created=t_start,
                              payload={"object_facts": ["person×1"]})
    if frame:
        # 帧内容按事件错开，避免两事件共用同一份证据文件（内容哈希去重）。
        image = np.zeros((360, 640, 3), np.uint8)
        image[:, :, 0] = int(t_start) % 251
        evidence_id, reason = save_event_frame(
            str(db), camera_id, event_id, image, observed_at=t_start)
        assert evidence_id, "帧证据没落盘，用例前提不成立：%s" % (reason,)
    return event_id


def _ledger(*, gaps):
    """造一份账目并序列化；gaps 为空 = 这次选材没有覆盖缺口。"""
    ledger = SelectionLedger()
    ledger.record(stage="onset",
                  report={"n_seen": 1, "n_kept": 1, "budget": 3,
                          "complete": True, "dropped": []},
                  kept_frames=())
    for gap in gaps:
        ledger.gaps.append(dict(gap))
    return ledger.as_dict()


def _put_event_ledger(db, event_id, ledger_dict):
    """把账目写进**事件行** payload（_apply_selection_snapshot 的落库形状）。"""
    with EventStore(str(db)) as store:
        assert store.merge_event_payload(
            event_id, {"selection_ledger": ledger_dict}) is True


def _make_worker(db, provider):
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker(str(db), provider, model_ref="m",
                                 narrative_enabled=True)
    worker.retry_interval_s = 0.0
    return worker


def _run(worker, db, event_id):
    """直接跑真实 _run_narrative（不走空闲线程，判定才可复跑）。"""
    store = EventStore(str(db))
    try:
        return worker._run_narrative(store, event_id)
    finally:
        store.close()


def _narratives(db, event_id):
    """该事件的叙事版本：[(row, payload)]。"""
    with EventStore(str(db)) as store:
        rows = [dict(row) for row in store.description_versions(event_id)]
    out = []
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if payload.get("layer") == "narrative":
            out.append((row, payload))
    return out


def _only_narrative(db, event_id):
    rows = _narratives(db, event_id)
    assert len(rows) == 1, "期望恰好一条叙事，实际 %d 条" % (len(rows),)
    return rows[0]


def _assert_not_blocked(text, payload):
    """放行：没有任何命中词，正文也没有缺口声明。"""
    assert payload["gap_blocked_terms"] == [], (
        "本事件没有缺口账目，却被记了命中词：%r"
        % (payload["gap_blocked_terms"],))
    assert "因覆盖缺口无法确认" not in text, (
        "本事件没有缺口账目，正文却被塞了缺口声明：\n%s" % (text,))
    assert "覆盖缺口" not in text, text


def _assert_blocked(text, payload):
    """拦截：命中词非空，正文带缺口声明。"""
    assert payload["gap_blocked_terms"] != [], (
        "本事件真有缺口，却没有被拦（gap_blocked_terms 为空）")
    assert "拿走了" in payload["gap_blocked_terms"], payload["gap_blocked_terms"]
    assert "因覆盖缺口无法确认" in text, (
        "本事件真有缺口，正文却没有缺口声明：\n%s" % (text,))


# ============ 1. 别的事件的缺口不得误拦本事件 ============

def test_stale_instance_gap_does_not_block_clean_event(tmp_path):
    """本事件无缺口账目 + 实例上残留别的事件的缺口说明 → 不得误拦。

    这是跨事件错配最直接的形态：事件 A 有缺口，A 跑完模型把缺口说明写进
    实例字段；空闲线程随后给**没有缺口**的事件 B 补叙事。旧实现会把 A 的
    缺口扣到 B 头上——B 的正文被加声明、payload 被记命中词。
    """
    db = tmp_path / "events.db"
    event_a = _seed_event(db, camera_id="camA", t_start=1000.0)
    _put_event_ledger(db, event_a, _ledger(gaps=[GAP]))
    # B：材料完整，没有任何缺口账目（事件行没有，描述版本里也没有）。
    event_b = _seed_event(db, camera_id="camB", t_start=2000.0)

    provider = NarratingProvider()
    worker = _make_worker(db, provider)
    # 模拟「A 刚跑完模型」留下的实例级残留。
    worker._last_gap_note = STALE_NOTE
    try:
        assert _run(worker, db, event_b) is True, "叙事没有写进去"
    finally:
        worker.close()

    assert provider.calls == 1, "模型没有被调用，用例前提不成立"
    row, payload = _only_narrative(db, event_b)
    _assert_not_blocked(row["text"], payload)
    # 依据来源如实记成「这个事件没有账目」，而不是借用别人的缺口。
    assert payload["gap_note_source"] == "no_ledger", payload["gap_note_source"]
    # 判据来源：无账目时拦截不跑，但落库的 basis 仍是 model_full_text
    # （判据文本确实是模型全文）。真正的区分标志是 gap_note_source。
    assert payload["gap_guard_basis"] == "model_full_text", (
        payload["gap_guard_basis"])
    assert payload["model_text_available"] is True, payload["model_text_available"]
    # B 自己的事件行没有被 A 的账目污染。
    with EventStore(str(db)) as store:
        assert json.loads(store.get_event(event_b)["payload"] or "{}") == {}


def test_clean_event_ledger_yields_no_gap_note(tmp_path):
    """本事件**有**账目、但账目里没有缺口 → 也不算缺口（no_gap）。"""
    db = tmp_path / "events.db"
    event_id = _seed_event(db)
    _put_event_ledger(db, event_id, _ledger(gaps=[]))

    provider = NarratingProvider()
    worker = _make_worker(db, provider)
    worker._last_gap_note = STALE_NOTE      # 别的事件残留，仍不得影响
    try:
        assert _run(worker, db, event_id) is True
    finally:
        worker.close()

    row, payload = _only_narrative(db, event_id)
    _assert_not_blocked(row["text"], payload)
    assert payload["gap_note_source"] == "no_gap", payload["gap_note_source"]


# ============ 2. 本事件真有缺口 → 仍然要拦 ============

def test_event_own_gap_still_blocks_narrative(tmp_path):
    """本事件真有缺口 → 仍然拦（修复不能把该拦的也放掉）。"""
    db = tmp_path / "events.db"
    event_id = _seed_event(db)
    _put_event_ledger(db, event_id, _ledger(gaps=[GAP]))

    provider = NarratingProvider()
    worker = _make_worker(db, provider)
    try:
        assert _run(worker, db, event_id) is True
    finally:
        worker.close()

    row, payload = _only_narrative(db, event_id)
    _assert_blocked(row["text"], payload)
    assert payload["gap_note_source"] == "event_gaps", payload["gap_note_source"]
    assert payload["gap_guard_basis"] == "model_full_text", (
        payload["gap_guard_basis"])


def test_event_own_gap_blocks_even_with_stale_empty_note(tmp_path):
    """反方向错配：本事件真有缺口，实例字段却是别的事件的**空**说明 → 仍要拦。

    旧实现只读实例字段，这一路会**漏拦**（该拦没拦）。修复后依据取自本事件
    账目，与实例状态无关。
    """
    db = tmp_path / "events.db"
    event_id = _seed_event(db)
    _put_event_ledger(db, event_id, _ledger(gaps=[GAP]))

    provider = NarratingProvider()
    worker = _make_worker(db, provider)
    worker._last_gap_note = ""              # 别的事件「没有缺口」留下的空说明
    try:
        assert _run(worker, db, event_id) is True
    finally:
        worker.close()

    row, payload = _only_narrative(db, event_id)
    _assert_blocked(row["text"], payload)
    assert payload["gap_note_source"] == "event_gaps", payload["gap_note_source"]


# ============ 3. 对照组：旧写法能复现误拦 ============

def test_old_instance_field_wiring_reproduces_false_block(tmp_path, monkeypatch):
    """对照组：把取账目那段换回旧写法，误拦**必须复现**。

    这不是在测生产代码的另一种实现，而是在证明第 1 条用例的断言没有写松：
    同一份数据、同一个事件、同一段模型输出，只把「缺口依据从哪来」换回
    getattr(self, "_last_gap_note", None)，误拦就出现。

    做法：monkeypatch 模块级的 _guard_under_gap（真正做拦截的入口），把传进来的
    gap_note 换成 getattr(self, "_last_gap_note", None)——这正是旧代码的取值
    路径；拦截实现 _block_definite_under_gap 与 _run_narrative 其余部分
    （取 event_id、跑模型、落库）全部走真实代码。

    为什么不替换 _render_gaps_for_prompt：新实现只在账目非 None 时才调用它
    （第 2513 行有 `if _narr_ledger is not None` 守卫），本事件无账目时它根本
    不被调用——替换它复现不出旧行为，只会得到一个永远不生效的替身。
    """
    import scam.understanding_worker as worker_module

    db = tmp_path / "events.db"
    event_a = _seed_event(db, camera_id="camA", t_start=1000.0)
    _put_event_ledger(db, event_a, _ledger(gaps=[GAP]))
    event_b = _seed_event(db, camera_id="camB", t_start=2000.0)

    holder = {}
    _real_guard = worker_module._guard_under_gap

    def _old_style_guard(text, _gap_note, *, model_text=None):
        # 旧写法：完全不看事件作用域的账目，只读实例字段。
        return _real_guard(text, getattr(holder["worker"], "_last_gap_note", None),
                           model_text=model_text)

    monkeypatch.setattr(worker_module, "_guard_under_gap", _old_style_guard)

    provider = NarratingProvider()
    worker = _make_worker(db, provider)
    holder["worker"] = worker
    worker._last_gap_note = STALE_NOTE
    try:
        assert _run(worker, db, event_b) is True
    finally:
        worker.close()

    row, payload = _only_narrative(db, event_b)
    # 误拦复现：正文被加缺口声明、payload 记了命中词。
    assert payload["gap_blocked_terms"] != [], (
        "对照组没有复现误拦——说明第 1 条用例的放行可能只是断言写松了")
    assert "拿走了" in payload["gap_blocked_terms"], payload["gap_blocked_terms"]
    assert "因覆盖缺口无法确认" in row["text"], row["text"]


def test_control_and_fixed_path_differ_on_same_data(tmp_path, monkeypatch):
    """同一份数据、同一段模型输出：旧写法拦、新写法放行，差异可复现。

    对照做在**同一个用例**里，避免两次运行之间环境不同导致结论不可比。
    两次都走真实的 _run_narrative，只有「缺口依据从哪取」不同。
    """
    import scam.understanding_worker as worker_module

    def _make_db(name):
        db = tmp_path / name
        event_a = _seed_event(db, camera_id="camA", t_start=1000.0)
        _put_event_ledger(db, event_a, _ledger(gaps=[GAP]))
        event_b = _seed_event(db, camera_id="camB", t_start=2000.0)
        return db, event_b

    # -- 修复后的路径：账目取自事件作用域 --
    db_new, event_new = _make_db("fixed.db")
    provider_new = NarratingProvider()
    worker_new = _make_worker(db_new, provider_new)
    worker_new._last_gap_note = STALE_NOTE
    try:
        assert _run(worker_new, db_new, event_new) is True
    finally:
        worker_new.close()
    row_new, payload_new = _only_narrative(db_new, event_new)
    _assert_not_blocked(row_new["text"], payload_new)

    # -- 对照组：把缺口依据的取值换回实例字段（在真正的拦截入口上替换）--
    holder = {}
    _real_guard = worker_module._guard_under_gap

    def _old_style_guard(text, _gap_note, *, model_text=None):
        return _real_guard(text, getattr(holder["worker"], "_last_gap_note", None),
                           model_text=model_text)

    monkeypatch.setattr(worker_module, "_guard_under_gap", _old_style_guard)
    db_old, event_old = _make_db("old.db")
    provider_old = NarratingProvider()
    worker_old = _make_worker(db_old, provider_old)
    holder["worker"] = worker_old
    worker_old._last_gap_note = STALE_NOTE
    try:
        assert _run(worker_old, db_old, event_old) is True
    finally:
        worker_old.close()
    row_old, payload_old = _only_narrative(db_old, event_old)

    assert payload_old["gap_blocked_terms"] != [], "对照组没有复现误拦"
    assert payload_new["gap_blocked_terms"] == []
    # 同一条模型输出，落库正文一个带声明一个不带——这就是修复的实际差别。
    assert row_old["text"] != row_new["text"]
    assert "因覆盖缺口无法确认" in row_old["text"]
    assert "因覆盖缺口无法确认" not in row_new["text"]
