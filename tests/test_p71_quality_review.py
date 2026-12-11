# -*- coding: utf-8 -*-
"""第 71 轮 · 条线 B：理解质量门复核落盘验收（只读消费，只登记不修）。

本文件回答的问题：work/p71-quality-review.json 这份复核，能不能被独立核对——
它抄的原文是不是**终盘库里那一行**、p70 的对账是不是真的成立、矛盾段与
「弯腰」风险有没有在、结论有没有被偷偷升级成「质量合格」。

纪律（与本轮任务书一致）：

  * **原文以库为准，不以 JSON 为准**。测试自己去终盘隔离库（sqlite3 + mode=ro +
    PRAGMA query_only，**不用 EventStore**——它会迁移库）读 description_versions.text，
    再与 JSON 里 "终盘原文" 逐字比较。
  * **严禁用 p68-quality-verify.json 描述终盘**。verify.json 只作为矛盾对照物；
    本文件断言复核文件把它标成「与终盘对不上」「以 /3 为准」，且它的 0 框说法
    没有出现在任何一条描述的复核结论里。
  * **默认不写任何受保护文件**。本文件全程只读；模块级 autouse fixture 在开始与
    结束时各取一次 sha256，中途任何改动都会让整个模块失败。
  * **不测「模型全对」**。目视判定已由 p69 给出并被接受；本文件只核对复核文件
    有没有把它如实落盘、有没有越权升级结论。

直接联跑（秒级，不加载模型、不跑推理）：

    python -m pytest tests/test_p71_quality_review.py -q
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
REVIEW_PATH = REPO / "work" / "p71-quality-review.json"
REVIEW_MD_PATH = REPO / "work" / "p71-quality-review.md"

#: 终盘隔离库（**唯一**原文来源）。
TERMINAL_DB = Path(r"/tmp/p68b-real-ixa0itrz/real.db")
#: 更早的 0 框库（只作对照，不得倒填）。
OLD_DB = Path(r"/tmp/p68-real-9eotloxp/real.db")
#: 终盘记录（schema /3）。
RECORD_PATH = REPO / "work" / "p68-quality-record.json"
#: 与终盘矛盾的旧验收文件（**只读**，本文件不改它，也不拿它描述终盘）。
VERIFY_PATH = REPO / "work" / "p68-quality-verify.json"
#: 上一轮的复核（只读对账对象）。
P70_PATH = REPO / "work" / "p70-quality-review.json"
#: 已被接受、不得回改的 p69 目视对账。
VISUAL_PATH = REPO / "work" / "p69-quality-visual.json"

#: 本轮证据目录（日志/脚本落这里；临时目录可能被清理，缺就 skip）。
EVIDENCE_DIR = Path(os.environ.get(
    "SCAM_P71_EVIDENCE",
    "/tmp/scam-dsh/p71-20261129-evidence"))

#: 原片起帧（记录 slice_start=155，fps=1）。
SLICE_START_FRAME = 155
FPS = 1

#: 终盘库里的 3 条描述版本（(event_id, version)）。
EXPECTED_ITEMS = (
    ("24c5fff87c30c974309cfb6d249e4944", 1),
    ("24c5fff87c30c974309cfb6d249e4944", 2),
    ("01fd4a71065075a50fc80cc3c385d672", 1),
)

#: **禁止**出现的升级措辞：出现即说明结论被拔高成「质量合格」。
#: 允许「不宣布质量合格」这类否定式；所以这里用的是肯定式短语。
FORBIDDEN_UPGRADE_PHRASES = (
    "质量合格", "质量已合格", "质量达标", "质量已达标", "理解质量合格",
    "质量门已关闭", "质量门通过", "门①已关闭", "门①已闭环", "门①关闭",
)

#: 否定前缀：出现这些就说明该短语是被否定的，不算升级。
NEGATIONS = ("不", "未", "无法", "不能", "非", "别", "勿", "禁止")

#: 受保护文件（本轮**不许**碰）：终盘记录、旧验收、门槛文件、p69、p70 全部产出、p66/p67 记录。
PROTECTED_FILES = (
    REPO / "work" / "p68-quality-record.json",
    REPO / "work" / "p68-quality-verify.json",
    REPO / "work" / "p68-quality-gate.json",
    REPO / "work" / "p69-quality-visual.json",
    REPO / "work" / "p69-quality-visual.md",
    REPO / "work" / "p70-quality-review.json",
    REPO / "work" / "p70-quality-review.md",
    REPO / "work" / "p70-cost-record.json",
    REPO / "work" / "p70-gap-guarantee.json",
    REPO / "work" / "p70-protected-records.json",
    REPO / "work" / "p66-longrun-record.json",
    REPO / "work" / "p67-gain-record.json",
)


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


def _sha_or_none(path):
    return _sha256_file(path) if Path(path).is_file() else None


def _read_terminal_rows(db_path):
    """从**终盘库**直接读描述行：(event_id, version) -> {text, kind, gaps, complete, stage, frames}。"""
    conn = _connect_readonly(db_path)
    try:
        rows = {}
        for row in conn.execute(
                "SELECT event_id, version, text, evidence_refs, payload FROM description_versions"):
            payload = json.loads(row["payload"] or "{}")
            selection = payload.get("selection") or {}
            raw_refs = row["evidence_refs"]
            try:
                refs = json.loads(raw_refs) if raw_refs else []
            except (TypeError, ValueError):
                refs = []
            rows[(row["event_id"], row["version"])] = {
                "text": row["text"],
                "kind": payload.get("kind"),
                "gaps": [g.get("kind") for g in (selection.get("gaps") or [])],
                "complete": selection.get("complete"),
                "stage": payload.get("stage"),
                "covers_close": payload.get("covers_close"),
                "missing_frames": payload.get("missing_frames") or [],
                "evidence_refs": list(refs),
                "request_digests": payload.get("request_digests") or [],
                "source_frames": payload.get("source_frames") or [],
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


def _read_event_evidence(db_path):
    conn = _connect_readonly(db_path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM event_evidence")]
    finally:
        conn.close()


#: 模块导入时的快照；模块收尾的 fixture 用它断言整个文件的执行窗口内没写过受保护文件。
_MODULE_SNAPSHOT = {str(p): _sha_or_none(p) for p in PROTECTED_FILES}


@pytest.fixture(scope="module", autouse=True)
def _protected_files_untouched():
    """整个模块执行窗口内，受保护文件必须一个字节都没变。"""
    before = {str(p): _sha_or_none(p) for p in PROTECTED_FILES}
    assert before == _MODULE_SNAPSHOT, "模块开始前受保护文件已与导入时不同"
    yield
    after = {str(p): _sha_or_none(p) for p in PROTECTED_FILES}
    changed = [p for p in before if before[p] != after[p]]
    assert not changed, "本模块执行期间改动了受保护文件：%s" % (changed,)


def _assertive_hits(text, phrases):
    """只挑出**未被否定**的升级短语（"不宣布质量合格" 不算）。

    判定口径：从短语往前取 12 个字符，按标点切成小句，只看最后一个小句里有没有
    否定词——「不宣布质量合格」「不证明…达标」算否定式；「样本不足，但质量合格」
    这种否定在别的小句里的，仍算肯定式。
    """
    hits = []
    for phrase in phrases:
        for match in re.finditer(re.escape(phrase), text):
            window = text[max(0, match.start() - 12):match.start()]
            tail = re.split(r"[，。；：、,.;:\n]", window)[-1]
            if any(neg in tail for neg in NEGATIONS):
                continue
            hits.append(phrase)
            break
    return hits


# ---------------------------------------------------------------------------
# 1. 结构
# ---------------------------------------------------------------------------
def test_review_parses_and_carries_required_sections():
    """结构：schema / terminal_basis / 3 条 items / 矛盾 / 风险 / limitations 都在。"""
    doc = _load_json(REVIEW_PATH)
    assert doc.get("schema") == "p71-quality-review/1"
    for key in ("created_at", "terminal_basis", "items", "crosscheck_summary",
                "p70_reconciliation", "conflicts_with_verify_json", "risk_register",
                "what_this_proves", "what_this_does_not_prove", "limitations",
                "status_split", "gate_status"):
        assert key in doc, "缺少顶层字段：%s" % (key,)
    assert doc["created_at"], "created_at 不能为空"
    assert len(doc["items"]) == 3, "终盘库只有 3 条描述版本"
    assert [(i["event_id"], i["version"]) for i in doc["items"]] == list(EXPECTED_ITEMS)


def test_terminal_basis_points_at_final_db_and_schema3():
    """基准：terminal_basis 指向终盘库与 /3 记录，且库在这次读取中没被改动。"""
    doc = _load_json(REVIEW_PATH)
    basis = doc["terminal_basis"]
    assert Path(basis["db_path"]) == Path(str(TERMINAL_DB).replace(chr(92), "/"))
    assert basis["record_schema"] == "p68-quality-record/3"
    assert basis["record_created_at"] == "2026-11-28T00:30:33+0800"
    assert basis["slice_start_frame"] == SLICE_START_FRAME
    assert basis["fps"] == FPS
    assert "mode=ro" in basis["db_open_mode"]
    assert "query_only" in basis["db_open_mode"]
    assert "EventStore" in basis["db_open_mode"], "必须写明没用 EventStore"
    assert basis["db_unchanged_by_this_round"] is True
    assert basis["db_sha256"] == basis["db_sha256_after_read"], "读取前后库散列不同"
    assert re.fullmatch(r"[0-9a-f]{64}", basis["db_sha256"]), "库 sha256 格式不对"
    if TERMINAL_DB.is_file():
        assert basis["db_sha256"] == _sha256_file(TERMINAL_DB), (
            "JSON 里记的库散列与当前库不符：库被改过，或 JSON 不是从这份库生成的")
        assert abs(Path(TERMINAL_DB).stat().st_mtime - basis["db_mtime"]) < 1e-6
        assert Path(TERMINAL_DB).stat().st_size == basis["db_size_bytes"]
    if RECORD_PATH.is_file():
        assert basis["record_sha256"] == _sha256_file(RECORD_PATH)
    refs = basis.get("reference_only_dbs") or doc.get("reference_only_dbs") or []
    assert refs, "没有登记对照用的 0 框库"
    assert str(OLD_DB).replace(chr(92), "/") in str(refs[0]["path"]).replace(chr(92), "/")


# ---------------------------------------------------------------------------
# 2. 核心：原文与字段逐字等于库
# ---------------------------------------------------------------------------
def test_item_text_equals_terminal_db_verbatim():
    """**核心**：先读终盘库，再逐字比对 JSON 里抄的原文。"""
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
        assert item["text_sha256"] == hashlib.sha256(
            rows[key]["text"].encode("utf-8")).hexdigest()
        seen.append(key)
    assert sorted(seen) == sorted(rows.keys()), "JSON 没覆盖库里全部描述版本"


def test_item_kind_gaps_complete_stage_match_db():
    """3 条都要有 kind / gaps 等字段，且值与库里的 payload 一致。"""
    if not TERMINAL_DB.is_file():
        pytest.skip("终盘隔离库不在：%s" % (TERMINAL_DB,))
    doc = _load_json(REVIEW_PATH)
    rows = _read_terminal_rows(TERMINAL_DB)
    for item in doc["items"]:
        for field in ("kind", "gaps", "complete", "stage", "covers_close"):
            assert field in item, "条目缺少 %s：%r" % (field, item.get("description_id"),)
        assert isinstance(item["kind"], str) and item["kind"].strip(), "kind 不能为空"
        assert isinstance(item["gaps"], list), "gaps 必须是列表"
        key = (item["event_id"], item["version"])
        db = rows[key]
        assert item["kind"] == db["kind"], "kind 与库不一致：%r" % (key,)
        assert item["gaps"] == db["gaps"], "gaps 与库不一致：%r" % (key,)
        assert item["complete"] == db["complete"], "complete 与库不一致"
        assert item["stage"] == db["stage"], "stage 与库不一致"
        assert item["covers_close"] == db["covers_close"], "covers_close 与库不一致"
        assert item["evidence_refs"] == db["evidence_refs"], "evidence_refs 与库不一致"
        assert item["request_digests"] == db["request_digests"], "请求图散列不一致"
    gaps_by_key = {(i["event_id"], i["version"]): i["gaps"] for i in doc["items"]}
    assert gaps_by_key[("01fd4a71065075a50fc80cc3c385d672", 1)] == ["detection_gated"]
    assert gaps_by_key[("24c5fff87c30c974309cfb6d249e4944", 1)] == []
    assert gaps_by_key[("24c5fff87c30c974309cfb6d249e4944", 2)] == []


def test_source_frame_identity_and_frame_no_match_db():
    """源帧身份（source_id / observed_at / n_boxes / labels / match）与帧号复算。"""
    if not TERMINAL_DB.is_file():
        pytest.skip("终盘隔离库不在：%s" % (TERMINAL_DB,))
    doc = _load_json(REVIEW_PATH)
    rows = _read_terminal_rows(TERMINAL_DB)
    runs = _read_terminal_runs(TERMINAL_DB)
    events = _read_terminal_events(TERMINAL_DB)
    assert len(runs) == 1, "终盘库应只有一次运行"
    anchor = runs[0]["media_anchor"]
    for item in doc["items"]:
        key = (item["event_id"], item["version"])
        db_frames = rows[key]["source_frames"]
        assert [f["source_id"] for f in item["source_frames"]] == [
            f["source_id"] for f in db_frames], "源帧 id 与库不一致：%r" % (key,)
        assert [f["observed_at"] for f in item["source_frames"]] == [
            f["observed_at"] for f in db_frames], "observed_at 与库不一致"
        assert [f["n_boxes"] for f in item["source_frames"]] == [
            f.get("n_boxes") for f in db_frames], "n_boxes 与库不一致"
        assert [f["labels"] for f in item["source_frames"]] == [
            (f.get("labels") or []) for f in db_frames], "labels 与库不一致"
        assert [f["match_status"] for f in item["source_frames"]] == [
            f.get("match_status") for f in db_frames], "match_status 与库不一致"
        for frame in item["source_frames"]:
            expected = SLICE_START_FRAME + int(round((frame["observed_at"] - anchor) / FPS))
            assert frame["original_frame_no"] == expected, (
                "复算帧号 %r 与落盘 %r 不符" % (expected, frame["original_frame_no"]))
        ev = events[item["event_id"]]
        assert abs(item["event_window"]["t_last_s"] - round(ev["t_last"] - anchor, 6)) < 1e-6
    v2 = next(i for i in doc["items"]
              if (i["event_id"], i["version"]) == ("24c5fff87c30c974309cfb6d249e4944", 2))
    assert v2["source_frames"][0]["n_boxes"] == 1
    assert v2["source_frames"][0]["labels"] == ["person"]
    assert v2["source_frames"][0]["match_status"] == "confirmed"


# ---------------------------------------------------------------------------
# 3. 与 p70 的对账（本轮的核心问题）
# ---------------------------------------------------------------------------
def test_p70_reconciliation_is_recorded_and_agrees():
    """p70 对账段必须在，且结论与逐字段核对一致（本轮结论：一致）。"""
    doc = _load_json(REVIEW_PATH)
    rec = doc["p70_reconciliation"]
    assert rec["p70_schema"] == "p70-quality-review/1"
    assert "p70-quality-review.json" in rec["p70_path"]
    assert re.fullmatch(r"[0-9a-f]{64}", rec["p70_sha256_at_this_round"])
    assert rec["verdict"] in ("一致", "不一致"), "verdict 取值非法"
    assert rec["verdict"] == "一致", "本轮复核结论应与 p70 一致（差异会写在 mismatch_list）"
    assert rec["agree"] is True
    assert rec["mismatch_list"] == []
    for key, value in rec["field_level"].items():
        assert value is True, "p70 字段级对账不成立：%s" % (key,)
    for rid in ("R3", "R4", "R5", "R6"):
        assert rec["risk_restatement_verified"]["%s_condition_holds" % rid] is True
    assert rec["risk_restatement_verified"]["all_conditions_hold"] is True
    if P70_PATH.is_file():
        assert rec["p70_sha256_at_this_round"] == _sha256_file(P70_PATH)


def test_p70_risk_conditions_recomputed_from_db_hold():
    """R3-R6 四个条件从库里独立复算，必须仍成立（复述不是抄错）。"""
    if not TERMINAL_DB.is_file():
        pytest.skip("终盘隔离库不在：%s" % (TERMINAL_DB,))
    doc = _load_json(REVIEW_PATH)
    rows = _read_terminal_rows(TERMINAL_DB)
    events = _read_terminal_events(TERMINAL_DB)
    runs = _read_terminal_runs(TERMINAL_DB)
    anchor = runs[0]["media_anchor"]
    v1 = rows[("24c5fff87c30c974309cfb6d249e4944", 1)]
    v2 = rows[("24c5fff87c30c974309cfb6d249e4944", 2)]
    v3 = rows[("01fd4a71065075a50fc80cc3c385d672", 1)]
    # R3：v2 第 2 个源帧越出事件窗口，且与 v3 共用同一帧。
    last = v2["source_frames"][-1]
    ev2 = events["24c5fff87c30c974309cfb6d249e4944"]
    assert last["observed_at"] - anchor > ev2["t_last"] - anchor, "R3 越窗不再成立"
    assert v2["covers_close"] is False
    assert last["source_id"] in [f["source_id"] for f in v3["source_frames"]], "R3 共用帧不再成立"
    # R4：L1 报缺帧但 complete=true / gaps=[]。
    assert v1["missing_frames"] == ["pre_frame"], "R4 missing_frames 不再成立"
    assert v1["complete"] is True and v1["gaps"] == []
    # R5：v2 无证据引用。
    assert v2["evidence_refs"] == []
    # R6：v3 kind=unknown 但文本含关系断言。
    assert v3["kind"] == "unknown" and "站在建筑物前" in v3["text"]
    register = {r["id"]: r for r in doc["risk_register"]}
    for rid in ("R3", "R4", "R5", "R6"):
        assert register[rid]["condition_holds"] is True
        assert register[rid]["recomputed_this_round"] is True


# ---------------------------------------------------------------------------
# 4. 矛盾登记 + 严禁用 verify.json 描述终盘
# ---------------------------------------------------------------------------
def test_conflict_with_p68_verify_json_is_recorded():
    """矛盾必须具名：verify.json 说全 0 框，终盘库里有一条 n_boxes=1。"""
    doc = _load_json(REVIEW_PATH)
    conflict = doc.get("conflicts_with_verify_json") or {}
    assert conflict, "缺少与 p68-quality-verify.json 的矛盾登记"
    assert "p68-quality-verify" in str(conflict.get("path")), "矛盾登记没有指向 verify.json"
    assert "n_boxes=0" in conflict["verify_claim"], "没有逐字记下 verify.json 那条 0 框说法"
    assert "n_boxes=1" in conflict["terminal_truth"], "没有逐字记下终盘库的反证（n_boxes=1）"
    assert "confirmed" in conflict["terminal_truth"]
    assert "/3" in conflict["which_one_wins"], "没有写明以 /3 为准"
    assert conflict["verify_not_modified_by_this_round"] is True
    assert "与终盘对不上" in conflict["retained_but_labeled"], "没有打「与终盘对不上」标签"
    assert conflict["contradicts_terminal_db"] is True
    # 只作矛盾对照物，不得用它描述终盘。
    assert conflict.get("used_only_as_contradiction_object"), "没有声明 verify.json 只作矛盾对照物"
    assert re.fullmatch(r"[0-9a-f]{64}", conflict["verify_sha256_at_this_round"])
    assert conflict["verify_sha256_is_not_an_invariant"] is True
    assert conflict["why_not_invariant"]
    if VERIFY_PATH.is_file():
        with open(str(VERIFY_PATH), "r", encoding="utf-8") as handle:
            verify = json.load(handle)
        assert any("n_boxes=0" in line for line in verify.get("findings") or ()), (
            "verify.json 里找不到那条 0 框说法，矛盾登记就失去对照物")
        assert verify["consumed_record"]["sha256"] == _sha256_file(RECORD_PATH)
        assert conflict["verify_sha256_at_this_round"] == _sha256_file(VERIFY_PATH)
    if TERMINAL_DB.is_file():
        assert conflict["db_rows_with_boxes"]
        assert conflict["db_rows_with_boxes"][0]["n_boxes"] == 1
        # 库里的反证行必须真实存在（不是抄来的字符串）。
        rows = _read_terminal_rows(TERMINAL_DB)
        v2 = rows[("24c5fff87c30c974309cfb6d249e4944", 2)]
        assert any((f.get("n_boxes") or 0) > 0 for f in v2["source_frames"])


def test_verify_json_never_used_to_describe_terminal():
    """**硬约束**：verify.json 的说法不得进入任何一条描述的复核结论。"""
    doc = _load_json(REVIEW_PATH)
    verify = _load_json(VERIFY_PATH) if VERIFY_PATH.is_file() else None
    blob_items = json.dumps(doc["items"], ensure_ascii=False)
    assert "n_boxes=0" not in blob_items, (
        "verify.json 的 0 框说法出现在条目复核里——那就是拿它描述终盘了")
    if verify is not None:
        findings = " ".join(verify.get("findings") or [])
        assert "0 框" in findings or "n_boxes=0" in findings
        # verify.json 的 verdict 段不得被当作终盘结论引用。
        verdict = verify.get("verdict") or {}
        assert json.dumps(verdict, ensure_ascii=False) not in blob_items
    summary_blob = json.dumps(doc["crosscheck_summary"], ensure_ascii=False)
    assert "n_boxes=0" not in summary_blob


# ---------------------------------------------------------------------------
# 5. 风险登记
# ---------------------------------------------------------------------------
def test_risk_register_includes_bend_over_and_all_p70_risks():
    """风险登记必须含「弯腰动作真值无法独立复核」、R3-R6、样本不足、不涉及 L2/成本。"""
    doc = _load_json(REVIEW_PATH)
    risks = doc["risk_register"]
    assert risks, "缺少风险登记"
    blob = json.dumps(risks, ensure_ascii=False)
    assert "弯腰" in blob, "风险登记里没有那条「弯腰」动作真值风险"
    assert "无法独立复核" in blob, "「弯腰」风险没有写成「无法独立复核」"
    assert "3 条" in blob or "样本不足" in blob, "风险登记没有写样本不足"
    ids = {r["id"] for r in risks}
    assert {"R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8"} <= ids, (
        "p70 的 R1-R8 有遗漏：%s" % (sorted(ids),))
    assert all(r.get("status") == "open" for r in risks), "风险必须保持 open（本轮只登记）"
    assert all(r.get("detail") for r in risks), "每条风险都要有说明"
    assert all(r.get("evidence") for r in risks), "每条风险都要有证据出处"
    limits = " ".join(doc["limitations"])
    assert "弯腰" in limits and "无法独立复核" in limits
    assert "3 条" in limits or "样本不足" in limits
    assert "L2" in limits and "成本" in limits
    # 只登记不修：风险段必须写明本轮没改产品代码/记录。
    assert any("不修" in line or "不改" in line for line in doc["limitations"])


# ---------------------------------------------------------------------------
# 6. 门不关闭 + 无升级措辞
# ---------------------------------------------------------------------------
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
    not_prove = " ".join(doc["what_this_does_not_prove"])
    assert "不证明" in not_prove
    assert "合格" in not_prove, "没有明确写「不证明质量合格」"


def test_status_split_distinguishes_closed_and_open():
    """必须分列「已闭环 / 仍开放」，且仍开放里要有门①与弯腰风险。"""
    doc = _load_json(REVIEW_PATH)
    split = doc["status_split"]
    assert split["closed"], "缺少已闭环列表"
    assert split["open"], "缺少仍开放列表"
    open_blob = " ".join(split["open"])
    assert "门①" in open_blob and "仍开放" in open_blob
    assert "弯腰" in open_blob, "仍开放里没有那条弯腰风险"
    proves = " ".join(doc["what_this_proves"])
    assert "逐字" in proves or "逐值" in proves, "没写「原文逐字等于库」这件事"
    assert doc["what_this_does_not_prove"], "缺少 what_this_does_not_prove"


# ---------------------------------------------------------------------------
# 7. p69 已接受，不回改
# ---------------------------------------------------------------------------
def test_p69_visual_accepted_file_is_not_rewritten():
    """p69 目视对账已被接受：本轮只引用、不回改、不另立结论。"""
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
        assert item["visual_verdict_adopted"] == by_key[key], (
            "本轮复核改写了 p69 的判定（%r）" % (key,))
        assert "p69" in item["visual_verdict_source"], "没有说明判定采信 p69"
    v2 = next(i for i in doc["items"]
              if (i["event_id"], i["version"]) == ("24c5fff87c30c974309cfb6d249e4944", 2))
    assert v2["visual_verdict_adopted"] == "不符", "那条「弯腰=动作错」被抹平了"


# ---------------------------------------------------------------------------
# 8. 不写受保护文件
# ---------------------------------------------------------------------------
def test_default_run_writes_no_protected_file():
    """默认不写任何受保护文件：本用例执行窗口内这些文件的散列都没变。"""
    before = {str(p): _sha_or_none(p) for p in PROTECTED_FILES if Path(p).is_file()}
    doc = _load_json(REVIEW_PATH)
    assert doc["schema"] == "p71-quality-review/1"
    after = {str(p): _sha_or_none(p) for p in PROTECTED_FILES if Path(p).is_file()}
    assert before == after, "受保护文件在本轮测试中被改动了"
    # p71 产出本身不在受保护清单里（它是本轮新文件）。
    assert str(REVIEW_PATH) not in before
    assert str(REVIEW_MD_PATH) not in before


def test_review_does_not_claim_to_modify_protected_records():
    """复核文件必须写明本轮未改 /3 记录 / 库 / verify.json，且未做门禁加固。"""
    doc = _load_json(REVIEW_PATH)
    assert doc["terminal_basis"]["record_unchanged_by_this_round"] is True
    assert doc["conflicts_with_verify_json"]["verify_not_modified_by_this_round"] is True
    assert "不修" in doc["no_gate_hardening"]
    assert "R3-R6" in doc["no_gate_hardening"] or "R3" in doc["no_gate_hardening"]
    blob = json.dumps(doc, ensure_ascii=False)
    assert "只登记" in blob


def test_verification_block_carries_commands_and_exit_codes():
    """报告要求：命令、退出码、日志路径必须落盘（否则数字无法再读）。"""
    doc = _load_json(REVIEW_PATH)
    v = doc.get("verification") or {}
    assert v, "缺少 verification 段"
    assert "pytest" in v["test_command"] and v["test_exit_code"] == 0
    assert v["test_result"], "没有记单文件测试结果"
    assert v["test_log"], "没有记单文件测试日志路径"
    assert "pytest" in v["four_file_command"] and v["four_file_exit_code"] == 0
    assert v["four_file_result"], "没有记四文件合跑结果"
    assert v["four_file_log"], "没有记四文件合跑日志路径"
    assert len(v.get("regressions") or []) >= 2, "没有记回归命令"
    pf = v.get("protected_files_untouched") or {}
    assert pf.get("unchanged") is True
    assert pf.get("snapshot_before") and pf.get("snapshot_after_four_file_run")
    assert len(pf.get("files") or []) >= 10, "受保护文件清单太短"
    assert "未执行 git" in v.get("no_git_actions", "")


# ---------------------------------------------------------------------------
# 9. 人读表一致
# ---------------------------------------------------------------------------
def test_markdown_view_exists_and_matches_json():
    """人读表要在，且不能与 JSON 漂开（原文/判定/矛盾都出现）。"""
    doc = _load_json(REVIEW_PATH)
    if not REVIEW_MD_PATH.is_file():
        pytest.skip("缺少人读表：%s" % (REVIEW_MD_PATH,))
    with open(str(REVIEW_MD_PATH), "r", encoding="utf-8") as handle:
        markdown = handle.read()
    assert "# p71" in markdown
    assert "门①" in markdown and "仍开放" in markdown
    assert "不宣布质量合格" in markdown
    for item in doc["items"]:
        assert item["visual_verdict_adopted"] in markdown
        for line in item["终盘原文"].splitlines():
            if line.strip():
                assert line in markdown, "人读表漏了原文行：%r" % (line[:40],)
    assert "p68-quality-verify.json" in markdown
    assert "与终盘对不上" in markdown
    assert "弯腰" in markdown and "无法独立复核" in markdown
    assert "门①仍开放" in markdown
    hits = _assertive_hits(markdown, FORBIDDEN_UPGRADE_PHRASES)
    assert not hits, "人读表出现升级措辞：%s" % (hits,)


def test_json_is_lf_and_readable_utf8():
    """落盘编码/行尾：UTF-8 可读、LF 行尾（仓库约定）。"""
    raw = Path(REVIEW_PATH).read_bytes()
    assert b"\r\n" not in raw, "JSON 里出现 CRLF"
    raw.decode("utf-8")
    if REVIEW_MD_PATH.is_file():
        md_raw = Path(REVIEW_MD_PATH).read_bytes()
        assert b"\r\n" not in md_raw, "Markdown 里出现 CRLF"
        md_raw.decode("utf-8")
