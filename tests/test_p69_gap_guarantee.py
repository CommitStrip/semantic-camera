"""条线 A 验收：四条写入路径的缺口拦截 + 完整全文判定 + 真实句子词表。
验证方式：读**隔离库**里的 description_versions，不看辅助函数返回值。
"""
import json
import time

import numpy as np
import pytest

from scam.event_store import EventStore
from scam.event_projector import EventProjector
from scam.observation import Observation
from scam.understanding_worker import (
    UnderstandingWorker,
    _definite_conclusions,
    _definite_in_model_output,
    _guard_under_gap,
    _strip_uncertainty_field,
)

NL = chr(10)
GAP_MARK = "因覆盖缺口无法确认"


class _BoundaryProvider:
    """模型边界桩：返回固定文本，记录收到的 prompt。"""

    def __init__(self, text):
        self.text = text
        self.prompts = []

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.prompts.append(prompt)
        return {"text": self.text}


def _seed(db, at=1000.0, camera="cam1", run="run1"):
    with EventStore(str(db)) as store:
        ds = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=at, frame_id="f1"))
        ev = [d.event_id for d in ds if d.action == "opened"][-1]
        store.conn.commit()
    return ev


def _versions(db, event):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event)]


def _payload(version_row):
    return json.loads(version_row["payload"] or "{}")


def _wait(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _run_main_l3(db, text, *, drops=0, gated=0, enhancement=None):
    """走主 L3 落库路径（_understand）。"""
    ev = _seed(db)
    provider = _BoundaryProvider(text)
    worker = UnderstandingWorker(str(db), provider, model_ref="stub:p69")
    worker.block_when_full = True
    if enhancement is not None:
        worker.enhancement = enhancement
    worker.start()
    try:
        frame = np.full((360, 640, 3), 20, np.uint8)
        assert worker.submit(
            ev, frame, frames=[frame], observed_at=1000.0, stage="onset",
            source_frames=[{"source_id": "frame:cam1:run1:1000.000",
                            "observed_at": 1000.0, "camera_id": "cam1",
                            "run_id": "run1", "facts": ()}],
            detection_drops=drops, gated_skips=gated) is True
        assert _wait(lambda: worker.status()["ok"] >= 1
                     or worker.status()["failed"] >= 1), worker.status()
    finally:
        worker.close(timeout_s=5)
    return ev, _versions(db, ev)


def _run_habituation(db, text):
    """走习惯化早退路径（_persist_description）。"""
    ev = _seed(db)
    provider = _BoundaryProvider("不该被调用")
    worker = UnderstandingWorker(str(db), provider, model_ref="stub:p69")
    worker.block_when_full = True
    worker._habituation_hit = lambda event, frames, facts: text
    worker.start()
    try:
        frame = np.full((360, 640, 3), 20, np.uint8)
        worker.submit(
            ev, frame, frames=[frame], observed_at=1000.0, stage="onset",
            source_frames=[{"source_id": "frame:cam1:run1:1000.000",
                            "observed_at": 1000.0, "camera_id": "cam1",
                            "run_id": "run1", "facts": ()}],
            detection_drops=2)
        assert _wait(lambda: worker.status()["ok"] >= 1), worker.status()
    finally:
        worker.close(timeout_s=5)
    return ev, _versions(db, ev)


# =====================================================================
# 1. 主 L3 路径：拦截触发 + 中性放行（对照组）
# =====================================================================

def test_main_l3_blocks_definite_conclusion_under_gap(tmp_path):
    """真实句子「一个人在夜晚的房屋前忙碌」有缺口时必须被拦。"""
    db = tmp_path / "a.db"
    text = ("描述：一个人在夜晚的房屋前忙碌，背景中有一辆红色汽车。"
            + NL + "对象：人，看不清" + NL + "不确定：无。")
    ev, versions = _run_main_l3(db, text, drops=2)
    assert len(versions) == 1, versions
    payload = _payload(versions[0])
    assert payload["gap_blocked_terms"], (
        "有缺口且正文写「忙碌」，却没有被拦：%r" % (payload,))
    assert "忙碌" in payload["gap_blocked_terms"], payload["gap_blocked_terms"]
    assert GAP_MARK in versions[0]["text"], versions[0]["text"]
    # 原文保留（不是删掉重写）
    assert "一个人在夜晚的房屋前忙碌" in versions[0]["text"]


def test_main_l3_releases_neutral_description_under_gap(tmp_path):
    """中性描述在有缺口时**不得**被改写（主契约）。"""
    db = tmp_path / "b.db"
    text = ("描述：一个人在夜晚的房屋前弯腰，背后有灯光照亮。"
            + NL + "不确定：无。")
    ev, versions = _run_main_l3(db, text, drops=2)
    payload = _payload(versions[0])
    assert payload["gap_blocked_terms"] == [], payload["gap_blocked_terms"]
    assert GAP_MARK not in versions[0]["text"]


def test_main_l3_no_blocking_without_gap(tmp_path):
    """没有缺口时不拦（对照组）。"""
    db = tmp_path / "c.db"
    text = "描述：一个人从门口拿走了包裹。"
    ev, versions = _run_main_l3(db, text, drops=0)
    payload = _payload(versions[0])
    assert payload["gap_blocked_terms"] == [], payload["gap_blocked_terms"]
    assert GAP_MARK not in versions[0]["text"]


# =====================================================================
# 2. 习惯化路径（_persist_description）：早退也不能漏拦
# =====================================================================

def test_habituation_path_blocks_under_gap(tmp_path):
    """习惯化复用走的 `_persist_description` 同样必须拦截。"""
    db = tmp_path / "d.db"
    text = "一个人从门口拿走了包裹。"
    ev, versions = _run_habituation(db, text)
    assert len(versions) == 1, versions
    payload = _payload(versions[0])
    assert payload["gap_blocked_terms"], (
        "习惯化早退路径漏拦：%r" % (payload,))
    assert "拿走了" in payload["gap_blocked_terms"]
    assert GAP_MARK in versions[0]["text"]
    assert "一个人从门口拿走了包裹" in versions[0]["text"]


def test_habituation_path_releases_neutral(tmp_path):
    """习惯化路径的中性放行对照。"""
    db = tmp_path / "e.db"
    ev, versions = _run_habituation(db, "一个人站在门口。")
    payload = _payload(versions[0])
    assert payload["gap_blocked_terms"] == [], payload["gap_blocked_terms"]
    assert GAP_MARK not in versions[0]["text"]


# =====================================================================
# 3. 完整全文判定：抽取丢掉「不确定」字段后仍能判对
# =====================================================================

def test_detection_uses_full_text_not_extracted_description():
    """断言在全文里（含「依据」），抽取后的 description 里看不见也要拦。"""
    model_text = (NL.join([
        "描述：一个人在夜晚的房屋前。",
        "对象：人，看不清",
        "依据：人正在翻找",
        "不确定：无。",
    ]))
    # 抽取后的 description 只有第一行，里面没有「翻找」
    extracted = "一个人在夜晚的房屋前。"
    assert _definite_conclusions(extracted) == []
    # 但全文里能看到
    assert _definite_in_model_output(model_text, extracted) == ["翻找"]
    blocked, terms = _guard_under_gap(extracted, "【缺口】x",
                                      model_text=model_text)
    assert terms == ["翻找"], terms
    assert GAP_MARK in blocked


def test_uncertainty_field_is_stripped_before_judging():
    """模型在「不确定」字段里自报含糊时不算确定结论（避免误拦）。"""
    model_text = (NL.join([
        "描述：一个人在夜晚的房屋前。",
        "不确定：不确定是否有人拿走了东西。",
    ]))
    stripped = _strip_uncertainty_field(model_text)
    assert "拿走了" not in stripped
    assert _definite_in_model_output(model_text, "一个人在夜晚的房屋前。") == []


# =====================================================================
# 4. 词表边界：真实句子（不是只有「拿走了」桩）
# =====================================================================

@pytest.mark.parametrize("text,expect", [
    # 成本 B 库事件 66d1b25e... v1 原文（有 detection_gated、正文写忙碌、当时未拦）
    ("一个人在夜晚的房屋前忙碌，背景中有一辆红色汽车。", ["忙碌"]),
    ("一个人从门口拿走了包裹。", ["拿走了"]),
    ("嫌疑犯撬开窗户。", ["撬开"]),
    ("有人推开门进入室内。", ["推开门", "进入室内"]),
    ("门是关上的。", []),
    ("一扇红色的门。", []),
    ("背景中有一辆红色汽车。", []),
    ("一个人在夜晚的住宅前，似乎在进行某种活动。", []),
    ("门口看不清，只有一团黑影。", []),
    ("画面中检测到目标。", []),
])
def test_term_table_on_real_sentences(text, expect):
    """真实句子上的词表边界：动作断言收，静态状态与含糊措辞不收。

    命中顺序按词表定义顺序，不是文本出现顺序——这里只比较集合，
    顺序不影响拦截语义。
    """
    assert set(_definite_conclusions(text)) == set(expect), (
        text, _definite_conclusions(text))


def test_term_table_does_not_block_static_state():
    """静态状态词不得进表（否则「门是关上的」这类正常描述会被改写）。"""
    for text in ("门是关上的。", "窗户是开的。", "一辆红色的汽车。",
                 "一个人站在门口。", "一个人弯腰。"):
        assert _definite_conclusions(text) == [], text


# =====================================================================
# 5. 覆盖矩阵：哪些路径已覆盖 / 哪些仍开放
# =====================================================================

def test_all_four_write_paths_are_guarded():
    """AST 核查：四条在线写入路径都必须调用同一个拦截入口。

    这不是"辅助函数通过"——它检查的是**生产代码结构**，
    与上面读库的用例互补：结构保证不漏路径，读库保证真的生效。
    """
    import ast
    import inspect
    from scam import understanding_worker as uw

    src = inspect.getsource(uw)
    tree = ast.parse(src)
    lines = src.split(NL)
    want = ("_understand", "_persist_description", "_publish_l4",
            "_run_narrative")
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in want:
                found[node.name] = node
    missing = [name for name in want if name not in found]
    assert not missing, "缺少写入路径函数：%r" % (missing,)
    unguarded = []
    for name in want:
        node = found[name]
        seg = lines[node.lineno - 1:(node.end_lineno or node.lineno)]
        if not any("_guard_under_gap(" in s for s in seg):
            unguarded.append(name)
    assert not unguarded, ("这些写入路径没有接入缺口拦截：%r" % (unguarded,))


def test_offline_tools_are_documented_as_out_of_scope():
    """离线工具（历史导入/重算）不是在线理解写入路径——如实标注，不冒充已覆盖。"""
    # 这两处 add_description 来自离线批处理，不在本轮"理解写入"范围内。
    # 本用例只把这条边界固定下来，避免以后被当成"已覆盖"。
    import os
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in ("scam/history_import.py", "scam/recompute.py"):
        path = os.path.join(repo, rel)
        assert os.path.isfile(path), rel
        text = open(path, encoding="utf-8").read()
        assert "add_description(" in text, rel
        # 它们不经过 UnderstandingWorker，故不受缺口拦截约束（离线/批量）。
        assert "_guard_under_gap" not in text, rel