# -*- coding: utf-8 -*-
"""第 70 轮 · 条线 B：理解质量复核落盘验收（只读消费）。

本文件回答的问题：work/p70-quality-review.json 这份复核，能不能被独立核对——
它抄的原文是不是**终盘库里那一行**、kind/gaps 有没有落盘、与
work/p68-quality-verify.json 的矛盾有没有具名登记、风险登记里有没有那条
「弯腰动作真值无法独立复核」、结论有没有被偷偷升级成「质量合格」。

纪律（与本轮任务书一致）：

  * **原文以库为准，不以 JSON 为准**。测试自己去终盘隔离库（sqlite3 + mode=ro +
    PRAGMA query_only，**不用 EventStore**——它会迁移库）读 description_versions.text，
    再与 JSON 里 "终盘原文" 逐字比较。JSON 自己说对了不算数。
  * **默认不写任何受保护文件**。本文件全程只读；需要落盘的一律写到证据目录
    （环境变量 SCAM_P70_EVIDENCE 可覆盖，默认见 EVIDENCE_DIR），
    **不**写 work/ 下的任何 JSON/MD，也**不**写 verify.json。
  * **矛盾必须具名**。p68-quality-verify.json 的 findings 声称本次所有源帧 0 框，
    而终盘库里有 n_boxes=1 的源帧；本文件断言这条矛盾被显式记下来、写明以 /3 为准。
  * **不测「模型全对」**。目视判定已由 p69 给出并被接受；本文件只核对复核文件
    有没有把它如实落盘、有没有越权升级结论。

直接联跑（秒级，不加载模型、不跑推理）：

    python -m pytest tests/test_p70_quality_review.py -q
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

REPO = Path(_REPO_ROOT)

#: 本轮产出的复核（被验收对象）。
REVIEW_PATH = REPO / "work" / "p70-quality-review.json"
REVIEW_MD_PATH = REPO / "work" / "p70-quality-review.md"

#: 终盘隔离库（**唯一**原文来源）。
TERMINAL_DB = Path(r"/tmp/p68b-real-ixa0itrz/real.db")
#: 更早的 0 框库（只作对照，不得倒填）。
OLD_DB = Path(r"/tmp/p68-real-9eotloxp/real.db")
#: 终盘记录（schema /3）。
RECORD_PATH = REPO / "work" / "p68-quality-record.json"
#: 与终盘矛盾的旧验收文件（**只读**，本文件不改它）。
VERIFY_PATH = REPO / "work" / "p68-quality-verify.json"
#: 已被接受、不得回改的 p69 目视对账。
VISUAL_PATH = REPO / "work" / "p69-quality-visual.json"

#: 本轮证据目录（日志/脚本落这里；临时目录可能被清理，缺就 skip）。
EVIDENCE_DIR = Path(os.environ.get(
    "SCAM_P70_EVIDENCE",
    "/tmp/scam-dsh/p70-20261128-evidence"))

#: 原片起帧（记录 slice_start=155，fps=1）。
SLICE_START_FRAME = 155
#: 终盘库里的 3 条描述版本（(event_id, version)）。
EXPECTED_ITEMS = (
    ("24c5fff87c30c974309cfb6d249e4944", 1),
    ("24c5fff87c30c974309cfb6d249e4944", 2),
    ("01fd4a71065075a50fc80cc3c385d672", 1),
)

#: **禁止**出现的升级措辞：出现即说明结论被拔高成「质量合格」。
#: 允许「不证明…合格」这类否定式；所以这里用的是肯定式短语。
FORBIDDEN_UPGRADE_PHRASES = (
    "质量合格", "质量已合格", "质量达标", "质量已达标", "理解质量合格",
    "质量门已关闭", "质量门通过", "门①已关闭", "门①已闭环", "门①关闭",
)

#: 否定前缀：出现这些就说明该短语是被否定的，不算升级。
NEGATIONS = ("不", "未", "无法", "不能", "非", "别", "勿", "禁止")


# ---------------------------------------------------------------------------
# 只读装载
# ---------------------------------------------------------------------------
def _load_json(path):
    """读证据 JSON（缺文件就 skip：缺证据不该 fail，更不该伪造）。"""
    if not Path(path).is_file():
        pytest.skip("缺少证据文件：%s" % (path,))
    with open(str(path), "r", encoding="utf-8") as handle:
        return json.load(handle)


def _connect_readonly(path):
    """只读打开证据库：mode=ro + query_only。本文件不可能改到证据。"""
    uri = Path(path).as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_terminal_rows(db_path):
    """从**终盘库**直接读描述行：(event_id, version) -> {text, kind, gaps, complete}。"""
    conn = _connect_readonly(db_path)
    try:
        rows = {}
        for row in conn.execute(
                "SELECT event_id, version, text, payload FROM description_versions"):
            payload = json.loads(row["payload"] or "{}")
            selection = payload.get("selection") or {}
            rows[(row["event_id"], row["version"])] = {
                "text": row["text"],
                "kind": payload.get("kind"),
                "gaps": [g.get("kind") for g in (selection.get("gaps") or [])],
                "complete": selection.get("complete"),
                "stage": payload.get("stage"),
                "source_frames": payload.get("source_frames") or [],
                "request_digests": payload.get("request_digests") or [],
            }
        return rows
    finally:
        conn.close()


def _read_terminal_runs(db_path):
    conn = _connect_readonly(db_path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM runs")]
    finally:
        conn.close()


def _read_terminal_events(db_path):
    conn = _connect_readonly(db_path)
    try:
        return {r["event_id"]: dict(r) for r in conn.execute("SELECT * FROM events")}
    finally:
        conn.close()


def _sha_or_none(path):
    return _sha256_file(path) if Path(path).is_file() else None


#: 受保护文件（本轮**不许**碰）：终盘记录、旧验收、门槛文件、p69、p66/p67 记录。
PROTECTED_FILES = (
    REPO / "work" / "p68-quality-record.json",
    REPO / "work" / "p68-quality-verify.json",
    REPO / "work" / "p68-quality-gate.json",
    REPO / "work" / "p69-quality-visual.json",
    REPO / "work" / "p69-quality-visual.md",
    REPO / "work" / "p66-longrun-record.json",
    REPO / "work" / "p67-gain-record.json",
)

#: 模块导入时的快照；模块收尾的 fixture 用它断言整个文件的执行窗口内没写过受保护文件。
_MODULE_SNAPSHOT = {str(p): _sha_or_none(p) for p in PROTECTED_FILES}


@pytest.fixture(scope="module", autouse=True)
def _protected_files_untouched():
    """整个模块执行窗口内，受保护文件必须一个字节都没变。

    真实：快照在模块开始与结束时各取一次，覆盖本文件全部用例。
    """
    before = {str(p): _sha_or_none(p) for p in PROTECTED_FILES}
    assert before == _MODULE_SNAPSHOT, "模块开始前受保护文件已与导入时不同"
    yield
    after = {str(p): _sha_or_none(p) for p in PROTECTED_FILES}
    changed = [p for p in before if before[p] != after[p]]
    assert not changed, "本模块执行期间改动了受保护文件：%s" % (changed,)


def _assertive_hits(text, phrases):
    """只挑出**未被否定**的升级短语（"不证明质量合格" 不算）。"""
    hits = []
    for phrase in phrases:
        for match in re.finditer(re.escape(phrase), text):
            window = text[max(0, match.start() - 6):match.start()]
            if any(neg in window[-2:] or window.endswith(neg) for neg in NEGATIONS):
                continue
            hits.append(phrase)
            break
    return hits


# ---------------------------------------------------------------------------
# 1. 结构
# ---------------------------------------------------------------------------
def test_review_parses_and_carries_required_sections():
    """结构：schema / terminal_basis / 3 条 items / 矛盾 / 风险 / limitations 都在。

    真实：JSON 是 p70 脚本从终盘库读出来的落盘；本用例只核对结构。
    """
    doc = _load_json(REVIEW_PATH)
    assert doc.get("schema") == "p70-quality-review/1"
    for key in ("created_at", "terminal_basis", "items", "crosscheck_summary",
                "conflicts_with_verify_json", "what_this_proves",
                "what_this_does_not_prove", "limitations", "risk_register",
                "status_split", "gate_status"):
        assert key in doc, "缺少顶层字段：%s" % (key,)
    assert doc["created_at"], "created_at 不能为空"
    assert len(doc["items"]) == 3, "终盘库只有 3 条描述版本"
    assert [(i["event_id"], i["version"]) for i in doc["items"]] == list(EXPECTED_ITEMS)


def test_terminal_basis_points_at_final_db_and_schema3():
    """基准：terminal_basis 指向终盘库与 /3 记录，且库在这次读取中没被改动。

    真实：路径、散列、mtime 都来自那次真实运行与本次只读读取。
    """
    doc = _load_json(REVIEW_PATH)
    basis = doc["terminal_basis"]
    assert Path(basis["db_path"]) == Path(str(TERMINAL_DB).replace(chr(92), "/"))
    assert basis["record_schema"] == "p68-quality-record/3"
    assert basis["record_created_at"] == "2026-11-28T00:30:33+0800"
    assert basis["slice_start_frame"] == SLICE_START_FRAME
    assert basis["fps"] == 1
    assert "mode=ro" in basis["db_open_mode"]
    assert "query_only" in basis["db_open_mode"]
    assert "EventStore" in basis["db_open_mode"], "必须写明没用 EventStore"
    assert basis["db_unchanged_by_this_round"] is True
    assert re.fullmatch(r"[0-9a-f]{64}", basis["db_sha256"]), "库 sha256 格式不对"
    if TERMINAL_DB.is_file():
        assert basis["db_sha256"] == _sha256_file(TERMINAL_DB), (
            "JSON 里记的库散列与当前库不符：库被改过，或 JSON 不是从这份库生成的")
    if RECORD_PATH.is_file():
        assert basis["record_sha256"] == _sha256_file(RECORD_PATH)
    # 对照库必须只作为对照出现，不能变成读取来源。
    refs = basis.get("reference_only_dbs") or []
    assert refs, "没有登记对照用的 0 框库"
    assert str(OLD_DB).replace(chr(92), "/") in str(refs[0]["path"]).replace(chr(92), "/")


# ---------------------------------------------------------------------------
# 2. 核心：原文逐字等于库
# ---------------------------------------------------------------------------
def test_item_text_equals_terminal_db_verbatim():
    """**核心**：先读终盘库，再逐字比对 JSON 里抄的原文（不是比对记录）。

    真实：库是那次真实运行写下的；本用例只读。
    """
    if not TERMINAL_DB.is_file():
        pytest.skip("终盘隔离库不在（临时目录可能被清理）：%s" % (TERMINAL_DB,))
    doc = _load_json(REVIEW_PATH)
    rows = _read_terminal_rows(TERMINAL_DB)
    assert rows, "终盘库里没有 description_versions"
    seen = []
    for item in doc["items"]:
        key = (item["event_id"], item["version"])
        assert key in rows, "库里没有这条描述：%r" % (key,)
        assert item["终盘原文"] == rows[key]["text"], (
            "JSON 抄的原文与终盘库不一致（%r v%r）" % key)
        # 落盘时同时记了原文散列，也必须对得上。
        assert item["text_sha256"] == hashlib.sha256(
            rows[key]["text"].encode("utf-8")).hexdigest()
        seen.append(key)
    assert sorted(seen) == sorted(rows.keys()), "JSON 没覆盖库里全部描述版本"


def test_item_kind_and_gaps_present_and_match_db():
    """3 条都要有 kind / gaps 字段，且值与库里的 payload 一致（含 complete/stage）。

    真实：kind/gaps 是那次真实运行写进 payload 的；本用例只读比对。
    """
    if not TERMINAL_DB.is_file():
        pytest.skip("终盘隔离库不在：%s" % (TERMINAL_DB,))
    doc = _load_json(REVIEW_PATH)
    rows = _read_terminal_rows(TERMINAL_DB)
    for item in doc["items"]:
        assert "kind" in item, "条目缺少 kind：%r" % (item.get("event_id"),)
        assert "gaps" in item, "条目缺少 gaps：%r" % (item.get("event_id"),)
        assert isinstance(item["kind"], str) and item["kind"].strip(), "kind 不能为空"
        assert isinstance(item["gaps"], list), "gaps 必须是列表"
        key = (item["event_id"], item["version"])
        assert item["kind"] == rows[key]["kind"], "kind 与库不一致：%r" % (key,)
        assert item["gaps"] == rows[key]["gaps"], "gaps 与库不一致：%r" % (key,)
        assert item["complete"] == rows[key]["complete"], "complete 与库不一致"
        assert item["stage"] == rows[key]["stage"], "stage 与库不一致"
    # 已知形状：第 3 条是唯一带缺口的，且缺口就是 detection_gated。
    gaps_by_key = {(i["event_id"], i["version"]): i["gaps"] for i in doc["items"]}
    assert gaps_by_key[("01fd4a71065075a50fc80cc3c385d672", 1)] == ["detection_gated"]
    assert gaps_by_key[("24c5fff87c30c974309cfb6d249e4944", 1)] == []
    assert gaps_by_key[("24c5fff87c30c974309cfb6d249e4944", 2)] == []


def test_source_frame_identity_matches_db():
    """源帧身份（source_id / observed_at / n_boxes / labels / match）逐项等于库。

    真实：源帧账目是那次真实运行写进 payload 的；本用例只读比对。
    """
    if not TERMINAL_DB.is_file():
        pytest.skip("终盘隔离库不在：%s" % (TERMINAL_DB,))
    doc = _load_json(REVIEW_PATH)
    rows = _read_terminal_rows(TERMINAL_DB)
    events = _read_terminal_events(TERMINAL_DB)
    runs = _read_terminal_runs(TERMINAL_DB)
    assert len(runs) == 1, "终盘库应只有一次运行"
    anchor = runs[0]["media_anchor"]
    for item in doc["items"]:
        key = (item["event_id"], item["version"])
        db_frames = rows[key]["source_frames"]
        assert [f["source_id"] for f in item["source_frames"]] == [
            f["source_id"] for f in db_frames], "源帧 id 与库不一致：%r" % (key,)
        assert [f["n_boxes"] for f in item["source_frames"]] == [
            f.get("n_boxes") for f in db_frames], "n_boxes 与库不一致"
        assert [f["labels"] for f in item["source_frames"]] == [
            (f.get("labels") or []) for f in db_frames], "labels 与库不一致"
        assert [f["match_status"] for f in item["source_frames"]] == [
            f.get("match_status") for f in db_frames], "match_status 与库不一致"
        assert [f["observed_at"] for f in item["source_frames"]] == [
            f["observed_at"] for f in db_frames], "observed_at 与库不一致"
        assert item["request_digests"] == rows[key]["request_digests"], "请求图散列不一致"
        # 帧号必须是按 media_anchor 复算出来的。
        for frame in item["source_frames"]:
            expected = SLICE_START_FRAME + round((frame["observed_at"] - anchor) / 1.0)
            assert frame["original_frame_no"] == expected, (
                "复算帧号 %r 与落盘 %r 不符" % (expected, frame["original_frame_no"]))
        # 事件窗口也要与库的 events 表一致。
        ev = events[item["event_id"]]
        assert item["event_window"]["t_last_s"] == round(ev["t_last"] - anchor, 3)
    # 已知形状：v2 的第 1 个源帧确实是 1 个 person 框、confirmed。
    v2 = next(i for i in doc["items"]
              if (i["event_id"], i["version"]) ==
              ("24c5fff87c30c974309cfb6d249e4944", 2))
    assert v2["source_frames"][0]["n_boxes"] == 1
    assert v2["source_frames"][0]["labels"] == ["person"]
    assert v2["source_frames"][0]["match_status"] == "confirmed"


# ---------------------------------------------------------------------------
# 3. 矛盾登记
# ---------------------------------------------------------------------------
def test_conflict_with_p68_verify_json_is_recorded():
    """矛盾必须具名：verify.json 说全 0 框，终盘库里有一条 n_boxes=1。

    真实：两边都是真实落盘；本用例只读比对，**不改** verify.json。
    """
    doc = _load_json(REVIEW_PATH)
    conflict = doc.get("conflicts_with_verify_json") or {}
    assert conflict, "缺少与 p68-quality-verify.json 的矛盾登记"
    assert "p68-quality-verify" in str(conflict.get("path")), "矛盾登记没有指向 verify.json"
    assert "n_boxes=0" in conflict["verify_claim"], "没有逐字记下 verify.json 那条 0 框说法"
    assert "n_boxes=1" in conflict["terminal_truth"], "没有逐字记下终盘库的反证（n_boxes=1）"
    assert "confirmed" in conflict["terminal_truth"]
    assert "/3" in conflict["which_one_wins"], "没有写明以 /3 为准"
    assert conflict["verify_not_modified_by_this_round"] is True
    assert "与终盘对不上" in conflict["retained_but_labeled"], (
        "保留该文件时必须标「与终盘对不上」")
    # 具名矛盾：至少要有字段级 + 自指两条。
    ids = {c["id"] for c in conflict["specific_contradictions"]}
    assert "C1" in ids and "C2" in ids, "矛盾没有拆成具名条目"
    # 读取时刻的 sha256 只能是快照，不能当不变量。
    assert re.fullmatch(r"[0-9a-f]{64}", conflict["verify_sha256_at_this_review"])
    assert conflict["verify_sha256_is_not_an_invariant"] is True
    assert conflict["why_not_invariant"], "没有说明散列为何只是快照"
    # 对照物必须还在：verify.json 里那条 0 框说法、终盘库里的 1 框行。
    if VERIFY_PATH.is_file():
        with open(str(VERIFY_PATH), "r", encoding="utf-8") as handle:
            verify = json.load(handle)
        assert any("n_boxes=0" in line for line in verify.get("findings") or ()), (
            "verify.json 里找不到那条 0 框说法，矛盾登记就失去对照物")
        # 自指矛盾的证据：它消费的记录 sha 就是终盘记录的 sha。
        assert verify["consumed_record"]["sha256"] == _sha256_file(RECORD_PATH), (
            "verify.json 消费的记录与终盘记录不是同一份，C2 的前提不成立")
    if TERMINAL_DB.is_file():
        assert conflict["db_rows_with_boxes"], "JSON 没把库里的反证行抄下来"
        assert conflict["db_rows_with_boxes"][0]["n_boxes"] == 1


# ---------------------------------------------------------------------------
# 4. 风险登记
# ---------------------------------------------------------------------------
def test_risk_register_includes_bend_over_and_sample_and_l2():
    """风险登记必须含「弯腰动作真值无法独立复核」「只有 3 条」「不涉及 L2/成本」。"""
    doc = _load_json(REVIEW_PATH)
    risks = doc["risk_register"]
    assert risks, "缺少风险登记"
    blob = json.dumps(risks, ensure_ascii=False)
    assert "弯腰" in blob, "风险登记里没有那条「弯腰」动作真值风险"
    assert "无法独立复核" in blob, "「弯腰」风险没有写成「无法独立复核」"
    assert "3 条" in blob or "样本不足" in blob, "风险登记没有写样本不足"
    assert all(r.get("status") for r in risks), "每条风险都要有状态"
    assert all(r.get("detail") for r in risks), "每条风险都要有说明"
    assert all(r.get("evidence") for r in risks), "每条风险都要有证据出处"
    # limitations 里必须点明三条底线。
    limits = " ".join(doc["limitations"])
    assert "弯腰" in limits and "无法独立复核" in limits
    assert "3 条" in limits or "样本不足" in limits
    assert "L2" in limits and "成本" in limits


def test_gate_is_explicitly_still_open():
    """质量门不关闭：报告必须明写「门①仍开放」，且不许出现肯定式升级措辞。"""
    doc = _load_json(REVIEW_PATH)
    gate = doc["gate_status"]
    assert gate["closed"] is False, "质量门不许标成已关闭"
    assert gate["state"] == "开放"
    assert "门①仍开放" in gate["statement"], "没有明写「门①仍开放」"
    blob = json.dumps(doc, ensure_ascii=False)
    assert "门①仍开放" in blob
    hits = _assertive_hits(blob, FORBIDDEN_UPGRADE_PHRASES)
    assert not hits, "出现了升级措辞（把质量说成合格/达标/门已关闭）：%s" % (hits,)
    # 结论段里也要有明确的「不证明质量合格线」这一条。
    not_prove = " ".join(doc["what_this_does_not_prove"])
    assert "门①仍开放" in not_prove or "不证明" in not_prove


def test_status_split_distinguishes_closed_and_open():
    """必须分列「已闭环 / 仍开放」，且仍开放里要有门①与弯腰风险。"""
    doc = _load_json(REVIEW_PATH)
    split = doc["status_split"]
    assert split["closed"], "缺少已闭环列表"
    assert split["open"], "缺少仍开放列表"
    open_blob = " ".join(split["open"])
    assert "门①" in open_blob and "仍开放" in open_blob
    assert "弯腰" in open_blob, "仍开放里没有那条弯腰风险"
    assert doc["what_this_proves"], "缺少 what_this_proves"
    assert doc["what_this_does_not_prove"], "缺少 what_this_does_not_prove"
    proves = " ".join(doc["what_this_proves"])
    assert "逐字" in proves or "逐值" in proves, "没写「原文逐字等于库」这件事"


# ---------------------------------------------------------------------------
# 5. p69 已接受，不回改
# ---------------------------------------------------------------------------
def test_p69_visual_accepted_file_is_not_rewritten():
    """p69 目视对账已被接受：本轮只引用、不回改、不另立结论。

    真实：只读比对 p69 的 created_at 与三条目视判定。
    """
    doc = _load_json(REVIEW_PATH)
    if not VISUAL_PATH.is_file():
        pytest.skip("p69 目视对账不在：%s" % (VISUAL_PATH,))
    with open(str(VISUAL_PATH), "r", encoding="utf-8") as handle:
        visual = json.load(handle)
    assert visual["created_at"] == "2026-11-28T04:29:11+0800", (
        "p69 目视对账被改写了（created_at 变了）")
    by_key = {(i["event_id"], i["version"]): i["判定"] for i in visual["items"]}
    for item in doc["items"]:
        key = (item["event_id"], item["version"])
        assert item["判定"]["visual_verdict"] == by_key[key], (
            "本轮复核改写了 p69 的判定（%r）" % (key,))
        assert "p69" in item["visual_verdict_source"], "没有说明判定采信 p69"
    assert any("弯腰" in (i["说明"] or "") or i["判定"] == "不符"
               for i in visual["items"]), "p69 里那条「弯腰=动作错」不见了"
    # 本轮复核文件里那条弯腰判定仍是不符，没有被抹平。
    v2 = next(i for i in doc["items"]
              if (i["event_id"], i["version"]) ==
              ("24c5fff87c30c974309cfb6d249e4944", 2))
    assert v2["判定"]["visual_verdict"] == "不符"


# ---------------------------------------------------------------------------
# 6. 不写受保护文件
# ---------------------------------------------------------------------------
def test_default_run_writes_no_protected_file(tmp_path):
    """默认不写任何受保护文件：跑完这一轮测试，受保护文件的散列都没变。

    真实：快照在用例内部取，只覆盖本用例自己的执行窗口；
    配合模块级快照（见 conftest 之外的 _MODULE_SNAPSHOT）可覆盖整个文件。
    """
    before = {}
    for path in PROTECTED_FILES:
        if Path(path).is_file():
            before[str(path)] = _sha256_file(path)
    # 本用例不写任何东西；把复核文件重新读一遍当"执行了工作"。
    doc = _load_json(REVIEW_PATH)
    assert doc["schema"] == "p70-quality-review/1"
    after = {}
    for path in PROTECTED_FILES:
        if Path(path).is_file():
            after[str(path)] = _sha256_file(path)
    assert before == after, "受保护文件在本轮测试中被改动了"


def test_markdown_view_exists_and_matches_json():
    """人读表要在，且不能与 JSON 漂开（原文/判定/矛盾都出现）。"""
    doc = _load_json(REVIEW_PATH)
    if not REVIEW_MD_PATH.is_file():
        pytest.skip("缺少人读表：%s" % (REVIEW_MD_PATH,))
    with open(str(REVIEW_MD_PATH), "r", encoding="utf-8") as handle:
        markdown = handle.read()
    assert "# p70" in markdown
    assert "门①" in markdown and "仍开放" in markdown
    for item in doc["items"]:
        assert item["判定"]["visual_verdict"] in markdown
        for line in item["终盘原文"].splitlines():
            if line.strip():
                assert line in markdown, "人读表漏了原文行：%r" % (line[:40],)
    assert "p68-quality-verify.json" in markdown
    assert "与终盘对不上" in markdown
    assert "弯腰" in markdown and "无法独立复核" in markdown
    assert "门①仍开放" in markdown


def test_json_is_lf_and_readable_utf8():
    """落盘编码/行尾：UTF-8 可读、LF 行尾（仓库约定）。"""
    raw = Path(REVIEW_PATH).read_bytes()
    assert b"\r\n" not in raw, "JSON 里出现 CRLF"
    raw.decode("utf-8")
    if REVIEW_MD_PATH.is_file():
        md_raw = Path(REVIEW_MD_PATH).read_bytes()
        assert b"\r\n" not in md_raw, "Markdown 里出现 CRLF"
        md_raw.decode("utf-8")
