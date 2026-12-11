# -*- coding: utf-8 -*-
"""第 74 轮 · 条线 B：质量门再登记落盘验收（只读消费，只登记不修、不关门）。

本文件回答的问题：work/p74-quality-review.json 这份**第四轮**复核能不能被独立核对——
它抄的原文是不是**终盘库里那一行**、它与 p73 的对账是不是成立、风险段有没有把
「弯腰」真值不可独立复核与「R3-R6 只登记未修」写进去、verify.json 矛盾有没有在、
结论有没有被偷偷升级成「质量合格」，以及**引用的测试数字是否来自现盘仍可再读的日志**。

纪律（与任务书一致）：

  * **原文以库为准，不以 JSON 为准**。测试自己去终盘隔离库（sqlite3 + mode=ro +
    PRAGMA query_only，**不用 EventStore**——它会迁移库）读 description_versions.text，
    再与 JSON 里「终盘原文」逐字比较。
  * **严禁用 p68-quality-verify.json 描述终盘**。verify.json 只作为矛盾对照物。
  * **默认不写任何受保护文件**。本文件全程只读；模块级 autouse fixture 在开始与
    结束时各取一次 sha256，中途任何改动都会让整个模块失败。
  * **改前基线的核对范围只限「记录 / 证据 / 库」这些受保护项**（work/p6*、work/p7* 与两个库），
    **不遍历整份基线去断言产品代码或测试代码**——scam/ 与 tests/ 是同轮其它条线的写域。
  * **日志可再读性**：p74 记录里引用的每个「N passed」都必须能在它自己指向的
    p74 日志里读到；p73 记录里的 20 passed 不得被 p74 当作证据转引。

直接联跑（秒级，不加载模型、不跑推理）：

    python -m pytest tests/test_p74_quality_review.py -q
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

#: 本轮的复核产物（被验收对象）。
REVIEW_PATH = REPO / "work" / "p74-quality-review.json"
REVIEW_MD_PATH = REPO / "work" / "p74-quality-review.md"

#: 终盘隔离库（**唯一**原文来源）。
TERMINAL_DB = Path(r"/tmp/p68b-real-ixa0itrz/real.db")
#: 更早的 0 框库（只作对照，不得倒填）。
OLD_DB = Path(r"/tmp/p68-real-9eotloxp/real.db")
#: 终盘记录（schema /3，只读钉子）。
RECORD_PATH = REPO / "work" / "p68-quality-record.json"
#: 与终盘矛盾的旧验收文件（**只读**，不拿它描述终盘）。
VERIFY_PATH = REPO / "work" / "p68-quality-verify.json"
#: 上一轮复核（**只读**，本轮的对账对象，严禁修改）。
P73_PATH = REPO / "work" / "p73-quality-review.json"
P73_MD_PATH = REPO / "work" / "p73-quality-review.md"
P72_PATH = REPO / "work" / "p72-quality-review.json"
P71_PATH = REPO / "work" / "p71-quality-review.json"
#: p73 记录里被后写覆盖的那份日志（用于证明「20 passed 不可再读」）。
P73_PYTEST_LOG = Path(r"/tmp/scam-dsh/p73-20261129-evidence/logs/pytest_p73.log")

#: 本轮证据目录（日志/脚本落这里；临时目录可能被清理，缺就 skip）。
EVIDENCE_DIR = Path(os.environ.get(
    "SCAM_P74_EVIDENCE",
    "/tmp/scam-dsh/p74-20261129-evidence"))
#: 改前哈希基线（列出本轮受保护文件）。
PRE_CHANGE_HASHES = EVIDENCE_DIR / "p74-pre-change-hashes.json"

#: 原片起帧（记录 slice_start=155，fps=1）。
SLICE_START_FRAME = 155
FPS = 1

#: 终盘库里的 3 条描述版本（(event_id, version)），且顺序固定。
EXPECTED_ITEMS = (
    ("24c5fff87c30c974309cfb6d249e4944", 1),
    ("24c5fff87c30c974309cfb6d249e4944", 2),
    ("01fd4a71065075a50fc80cc3c385d672", 1),
)

#: **禁止**出现的升级措辞：出现即说明结论被拔高成「质量合格 / 达标 / 门已关闭」。
FORBIDDEN_UPGRADE_PHRASES = (
    "质量合格", "质量已合格", "质量达标", "质量已达标", "理解质量合格",
    "质量门已关闭", "质量门通过", "门①已关闭", "门①已闭环", "门①关闭",
)

#: 否定前缀：出现这些就说明该短语是被否定的，不算升级。
NEGATIONS = ("不", "未", "无法", "不能", "非", "别", "勿", "禁止")

#: 受保护记录（本轮**不许**碰）：/3 记录、旧验收、门槛、p69、p70、p71、p72、p73、p66、p67 全部产出。
PROTECTED_RECORDS = (
    REPO / "work" / "p68-quality-record.json",
    REPO / "work" / "p68-quality-verify.json",
    REPO / "work" / "p68-quality-gate.json",
    REPO / "work" / "p69-quality-visual.json",
    REPO / "work" / "p69-quality-visual.md",
    REPO / "work" / "p69-cost-record.json",
    REPO / "work" / "p69-cost-a.sqlite3",
    REPO / "work" / "p69-cost-b.sqlite3",
    REPO / "work" / "p70-quality-review.json",
    REPO / "work" / "p70-quality-review.md",
    REPO / "work" / "p70-cost-record.json",
    REPO / "work" / "p70-cost-a.sqlite3",
    REPO / "work" / "p70-cost-b.sqlite3",
    REPO / "work" / "p70-gap-guarantee.json",
    REPO / "work" / "p70-protected-records.json",
    REPO / "work" / "p71-quality-review.json",
    REPO / "work" / "p71-quality-review.md",
    REPO / "work" / "p71-cost-record.json",
    REPO / "work" / "p71-gap-guarantee.json",
    REPO / "work" / "p71-source-frame-v2.json",
    REPO / "work" / "p71-round.json",
    REPO / "work" / "p72-quality-review.json",
    REPO / "work" / "p72-quality-review.md",
    REPO / "work" / "p72-cost-record.json",
    REPO / "work" / "p72-cost-a-1.sqlite3",
    REPO / "work" / "p72-cost-b-1.sqlite3",
    REPO / "work" / "p72-source-frame-v2.json",
    REPO / "work" / "p72-gap-guarantee.json",
    REPO / "work" / "p72-round.json",
    REPO / "work" / "p73-quality-review.json",
    REPO / "work" / "p73-quality-review.md",
    REPO / "work" / "p73-cost-record.json",
    REPO / "work" / "p73-cost-a-1.sqlite3",
    REPO / "work" / "p73-cost-b-1.sqlite3",
    REPO / "work" / "p73-gap-guarantee.json",
    REPO / "work" / "p73-round.json",
    REPO / "work" / "p73-source-frame-v2.json",
    REPO / "work" / "p66-longrun-record.json",
    REPO / "work" / "p67-gain-record.json",
    TERMINAL_DB,
    OLD_DB,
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


def _load_text(path):
    if not Path(path).is_file():
        pytest.skip("缺少证据文件：%s" % (path,))
    with open(str(path), "r", encoding="utf-8", newline="") as handle:
        return handle.read()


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
    """从**终盘库**直接读描述行：(event_id, version) -> {text, kind, gaps, ...}。"""
    conn = _connect_readonly(db_path)
    try:
        rows = {}
        for row in conn.execute(
                "SELECT event_id, version, text, evidence_refs, payload FROM description_versions"):
            payload = json.loads(row["payload"] or "{}")
            selection = payload.get("selection") or {}
            layers = payload.get("layers") or {}
            l1 = layers.get("l1") or {}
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
                "missing_frames": l1.get("missing_frames") or [],
                "payload_missing_frames": payload.get("missing_frames") or [],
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


#: 模块导入时的快照；模块收尾的 fixture 用它断言整个执行窗口内没写过受保护文件。
_MODULE_SNAPSHOT = {str(p): _sha_or_none(p) for p in PROTECTED_RECORDS}


@pytest.fixture(scope="module", autouse=True)
def _protected_files_untouched():
    """整个模块执行窗口内，受保护记录/库必须一个字节都没变（默认不写受保护文件）。"""
    before = {str(p): _sha_or_none(p) for p in PROTECTED_RECORDS}
    assert before == _MODULE_SNAPSHOT, "模块开始前受保护文件已与导入时不同"
    yield
    after = {str(p): _sha_or_none(p) for p in PROTECTED_RECORDS}
    changed = [p for p in before if before[p] != after[p]]
    assert not changed, "本模块执行期间改动了受保护文件：%s" % (changed,)


def _assertive_hits(text, phrases):
    """只挑出**未被否定**的升级短语（"不宣布质量合格" 不算）。"""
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


def _passed_count_in_log(path):
    """从 pytest 日志里读「N passed」（全文最后出现的那一处）；读不到返回 None。

    失败运行的日志末尾是 short test summary / FAILED 行，所以不能只看最后一行。
    """
    if not Path(path).is_file():
        return None
    text = Path(path).read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    found = re.findall(r"(\d+) passed", text)
    return int(found[-1]) if found else None


# ---------------------------------------------------------------------------
# 1. 结构
# ---------------------------------------------------------------------------
def test_review_parses_and_carries_required_sections():
    """结构：schema / terminal_basis / 3 条 items / p73 对账 / 风险 / 矛盾 / 日志来源 / limitations / status_split 都在。"""
    doc = _load_json(REVIEW_PATH)
    assert doc.get("schema") == "p74-quality-review/1"
    for key in ("created_at", "terminal_basis", "items", "p73_reconciliation",
                "risk_register", "risk_summary", "conflicts_with_verify_json",
                "log_provenance", "what_this_proves", "what_this_does_not_prove",
                "limitations", "status_split", "verification", "gate_status"):
        assert key in doc, "缺少顶层字段：%s" % (key,)
    assert doc["created_at"], "created_at 不能为空"
    assert len(doc["items"]) == 3, "终盘库只有 3 条描述版本"
    assert [(i["event_id"], i["version"]) for i in doc["items"]] == list(EXPECTED_ITEMS), \
        "条目顺序或身份与终盘库不符"


def test_gate_stays_open_and_not_closed():
    """门①必须是开放的，且复核文件不得自我宣布关闭。"""
    doc = _load_json(REVIEW_PATH)
    gate = doc["gate_status"]
    assert gate["state"] == "开放", "本轮不得把门①写成任何非开放状态"
    assert gate["closed"] is False, "closed 必须是 false"
    assert gate.get("statement"), "gate_status 必须有一句口径声明"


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
        assert basis["record_sha256"] == _sha256_file(RECORD_PATH), "记录被改过"
    refs = doc.get("reference_only_dbs") or []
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


def test_item_kind_gaps_complete_match_db():
    """3 条都要有 kind / gaps / complete 等字段，且值与库里的 payload 一致。"""
    if not TERMINAL_DB.is_file():
        pytest.skip("终盘隔离库不在：%s" % (TERMINAL_DB,))
    doc = _load_json(REVIEW_PATH)
    rows = _read_terminal_rows(TERMINAL_DB)
    for item in doc["items"]:
        for field in ("kind", "gaps", "complete", "stage", "covers_close", "missing_frames",
                      "payload_missing_frames", "evidence_refs", "request_digests", "source_frames"):
            assert field in item, "条目缺少 %s：%r" % (field, item.get("description_id"))
        assert isinstance(item["kind"], str) and item["kind"].strip(), "kind 不能为空"
        assert isinstance(item["gaps"], list), "gaps 必须是列表"
        key = (item["event_id"], item["version"])
        db = rows[key]
        assert item["kind"] == db["kind"], "kind 与库不一致：%r" % (key,)
        assert item["gaps"] == db["gaps"], "gaps 与库不一致：%r" % (key,)
        assert item["complete"] == db["complete"], "complete 与库不一致"
        assert item["stage"] == db["stage"], "stage 与库不一致"
        assert item["covers_close"] == db["covers_close"], "covers_close 与库不一致"
        assert item["missing_frames"] == db["missing_frames"], "missing_frames 与库不一致"
        assert item["payload_missing_frames"] == db["payload_missing_frames"], "payload 缺帧与库不一致"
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
    v2 = next(i for i in doc["items"]
              if (i["event_id"], i["version"]) == ("24c5fff87c30c974309cfb6d249e4944", 2))
    assert v2["source_frames"][0]["n_boxes"] == 1
    assert v2["source_frames"][0]["labels"] == ["person"]


def test_record_crosscheck_all_equal():
    """与 /3 记录的逐项比对必须全部 true（原文/字段/源帧/框/状态）。"""
    doc = _load_json(REVIEW_PATH)
    assert doc.get("record_crosscheck_all_equal") is True
    for item in doc["items"]:
        assert item.get("record_crosscheck"), "缺少与 /3 记录的逐项比对明细"
        for key, value in item["record_crosscheck"].items():
            assert value is True, "与 /3 比对项 %s 不为 True：%r" % (key, item["description_id"])
        assert item["record_all_equal"] is True


# ---------------------------------------------------------------------------
# 3. 与 p73 的对账：必须写明「一致 / 不一致」，且 p73 未被改
# ---------------------------------------------------------------------------
def test_p73_reconciliation_section_is_explicit():
    """p73 对账段：结论、正/负清单、口径、被对账文件的 sha 都要在，且 p73/p72/p71 未被改。"""
    doc = _load_json(REVIEW_PATH)
    rec = doc["p73_reconciliation"]
    assert rec["verdict"] in ("一致", "不一致"), "对账结论必须是 一致 / 不一致"
    assert isinstance(rec["consistent"], list) and rec["consistent"], "缺「一致」清单"
    assert isinstance(rec["inconsistent"], list), "缺「不一致」清单（可以为空，但必须有）"
    assert rec["n_consistent"] == len([x for x in rec["consistent"] if x["verdict"] == "一致"])
    assert rec["n_inconsistent"] == len(rec["inconsistent"])
    assert rec["n_consistent"] + rec["n_inconsistent"] == len(rec["consistent"])
    assert rec.get("resolution_rule"), "必须写明出现不一致时以谁为准"
    assert "以终盘库" in rec["resolution_rule"], "口径必须写明以终盘库为准"
    if P73_PATH.is_file():
        assert rec["p73_sha256_at_this_round"] == _sha256_file(P73_PATH), "p73 复核文件被改过"
        assert rec["p73_unchanged_by_this_round"] is True
    if P73_MD_PATH.is_file():
        assert rec["p73_md_sha256_at_this_round"] == _sha256_file(P73_MD_PATH), "p73 md 被改过"
        assert rec["p73_md_unchanged_by_this_round"] is True
    if P72_PATH.is_file():
        assert rec["p72_sha256_at_this_round"] == _sha256_file(P72_PATH), "p72 被改过"
        assert rec["p72_unchanged_by_this_round"] is True
    if P71_PATH.is_file():
        assert rec["p71_sha256_at_this_round"] == _sha256_file(P71_PATH), "p71 被改过"
        assert rec["p71_unchanged_by_this_round"] is True


def test_p73_item_level_crosscheck_all_true():
    """三条逐条：与 p73 的逐项比对必须全部 true。"""
    doc = _load_json(REVIEW_PATH)
    for item in doc["items"]:
        assert item["p73_all_equal"] is True, "某条与 p73 不一致却没进不一致清单"
        detail = item["p73_crosscheck"]
        assert detail, "缺少与 p73 的逐字段比对明细"
        for key, value in detail.items():
            assert value is True, "p73 比对项 %s 不为 True：%r" % (key, item["description_id"])


def test_p73_verdict_is_consistent_and_matches_p73_claims():
    """p73 自称「与 p72 一致、不一致 0 项、门①开放」这件事，本轮要独立成立。"""
    doc = _load_json(REVIEW_PATH)
    p73 = _load_json(P73_PATH)
    rec = doc["p73_reconciliation"]
    assert rec["verdict"] == "一致", "本轮对 p73 的对账结论必须是一致（若不一致需登记）"
    assert rec["n_inconsistent"] == 0
    assert p73["p72_reconciliation"]["verdict"] == "一致"
    assert p73["p72_reconciliation"]["n_inconsistent"] == 0
    assert p73["gate_status"]["state"] == "开放" and p73["gate_status"]["closed"] is False


# ---------------------------------------------------------------------------
# 4. R 系列风险：弯腰必须登记，且不能声明已复核 / 已修
# ---------------------------------------------------------------------------
def test_risk_register_contains_bend_truth_unverifiable():
    """风险段必须含「弯腰」真值不可独立复核，且状态是 open、本轮未复算。"""
    doc = _load_json(REVIEW_PATH)
    risks = doc["risk_register"]
    assert isinstance(risks, list) and len(risks) >= 9, "R 系列风险登记不完整"
    ids = [r["id"] for r in risks]
    assert ids[:9] == ["R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9"], "R1-R9 必须齐"
    r1 = next(r for r in risks if r["id"] == "R1")
    blob = json.dumps(r1, ensure_ascii=False)
    assert "弯腰" in blob, "R1 必须点名「弯腰」"
    assert "无法独立复核" in blob, "R1 必须写明真值不可独立复核"
    assert r1["status"] == "open"
    assert r1["recomputed_this_round"] is False, "弯腰真值本轮不可能被复算，不得写成 True"
    for risk in risks:
        assert risk["status"] == "open", "本轮不修任何风险，状态必须全部 open"
        assert risk.get("fixed_this_round") is False, "本轮不得声称任何风险已修"
    summary = doc["risk_summary"]
    assert summary["all_open"] is True
    assert set(summary["not_fixed_this_round"]) >= {"R1", "R3", "R4", "R5", "R6"}


def test_r3_r4_r5_r6_still_registered_and_recomputed_from_db():
    """R3-R6 只登记未修：条件本轮用终盘库当下重算，落盘值必须与重算一致。"""
    if not TERMINAL_DB.is_file():
        pytest.skip("终盘隔离库不在：%s" % (TERMINAL_DB,))
    doc = _load_json(REVIEW_PATH)
    rows = _read_terminal_rows(TERMINAL_DB)
    events = _read_terminal_events(TERMINAL_DB)
    runs = _read_terminal_runs(TERMINAL_DB)
    anchor = runs[0]["media_anchor"]
    risk = {r["id"]: r for r in doc["risk_register"]}

    v1 = rows[("24c5fff87c30c974309cfb6d249e4944", 1)]
    v2 = rows[("24c5fff87c30c974309cfb6d249e4944", 2)]
    v3 = rows[("01fd4a71065075a50fc80cc3c385d672", 1)]
    event1 = events["24c5fff87c30c974309cfb6d249e4944"]

    # R3：第二个源帧越出该事件自身时间窗
    late = v2["source_frames"][-1]
    late_by_s = late["observed_at"] - event1["t_last"]
    assert risk["R3"]["recompute"]["frame"] == late["source_id"]
    assert risk["R3"]["recompute"]["original_frame_no"] == (
        SLICE_START_FRAME + int(round((late["observed_at"] - anchor) / FPS)))
    assert risk["R3"]["recompute"]["outside_event_window"] is True
    assert risk["R3"]["recompute"]["late_by_s"] > 0
    assert abs(risk["R3"]["recompute"]["late_by_s"] - late_by_s) < 1e-6
    assert "desc:01fd4a71065075a50fc80cc3c385d672:v1" in risk["R3"]["recompute"]["shared_with"]

    # R4：L1 报缺帧但门按无缺口处理
    assert risk["R4"]["recompute"]["missing_frames"] == v1["missing_frames"] == ["pre_frame"]
    assert risk["R4"]["recompute"]["complete"] == v1["complete"] is True
    assert risk["R4"]["recompute"]["gaps"] == v1["gaps"] == []

    # R5：该版本在库里没有挂任何证据引用
    assert risk["R5"]["recompute"]["evidence_refs"] == v2["evidence_refs"] == []

    # R6：kind=unknown 与文本里的关系断言并存
    assert risk["R6"]["recompute"]["kind"] == v3["kind"] == "unknown"
    assert risk["R6"]["recompute"]["relation_asserted"] is True
    assert "站在建筑物前" in v3["text"]

    holders = {rid: risk[rid].get("condition_holds") for rid in ("R3", "R4", "R5", "R6")}
    assert holders == {"R3": True, "R4": True, "R5": True, "R6": True}, (
        "R3-R6 的库侧条件本轮复算必须成立")


# ---------------------------------------------------------------------------
# 5. verify.json 矛盾段：引用前必须先看到
# ---------------------------------------------------------------------------
def test_conflicts_with_verify_json_section_present():
    """矛盾段必须在，且写明「以 /3 为准」「与终盘对不上」「保留不删不改」。"""
    doc = _load_json(REVIEW_PATH)
    conflicts = doc["conflicts_with_verify_json"]
    assert str(VERIFY_PATH) in str(conflicts.get("path")) or \
        "p68-quality-verify.json" in str(conflicts.get("path"))
    assert conflicts["contradicts_terminal_db"] is True, "必须明确标注与终盘矛盾"
    assert "/3" in conflicts["which_one_wins"], "必须以 /3 为准"
    assert "对不上" in conflicts["retained_but_labeled"], "必须打「与终盘对不上」标签"
    assert conflicts["verify_not_modified_by_this_round"] is True
    assert conflicts["used_only_as_contradiction_object"], "必须写明只作矛盾对照物"
    assert conflicts["read_this_before_citing"], "必须写明引用前先读本段"
    rows = conflicts["db_rows_with_boxes"]
    assert rows, "必须列出终盘库里真有框的源帧，否则矛盾不成立"
    assert any(r["n_boxes"] == 1 and r["labels"] == ["person"] for r in rows)
    if VERIFY_PATH.is_file():
        assert conflicts["verify_sha256_at_this_round"] == _sha256_file(VERIFY_PATH), (
            "verify.json 的 sha 与落盘不符（该文件会在测试里被重写，需重跑本轮）")


def test_review_does_not_describe_terminal_with_verify():
    """复核文件不得拿 verify.json 的描述去描述终盘：条目里不许混入 verify 的措辞。"""
    doc = _load_json(REVIEW_PATH)
    for item in doc["items"]:
        blob = json.dumps(item, ensure_ascii=False)
        assert "verify" not in blob.lower() or "p68-quality-verify" in blob, (
            "条目正文混入了 verify.json 的措辞：%r" % (item["description_id"],))


# ---------------------------------------------------------------------------
# 6. 日志可再读性：引用的数字必须来自现盘仍可再读的日志
# ---------------------------------------------------------------------------
def test_verification_logs_exist_and_back_their_numbers():
    """本轮 verification 的每一条都有现盘日志；「N passed」必须能在该日志末行读到。"""
    doc = _load_json(REVIEW_PATH)
    entries = doc["verification"]["entries"]
    assert entries, "verification.entries 不能为空"
    names = [e["name"] for e in entries]
    assert "pytest_p74_quality_review" in names, "必须登记本测试自己的运行"
    checked = 0
    for entry in entries:
        log = Path(entry["log"])
        assert log.is_file(), "日志不在现盘：%s" % (log,)
        assert log.stat().st_size > 0, "日志为空：%s" % (log,)
        result = entry.get("result") or ""
        match = re.search(r"(\d+) passed", result)
        if match:
            in_log = _passed_count_in_log(log)
            assert in_log == int(match.group(1)), (
                "登记的数字 %s 与日志末行 %r 不符（日志：%s）" % (result, in_log, log))
            checked += 1
    assert checked >= 2, "至少要核对到两条 passed 型日志"


def test_p73_log_claims_are_flagged_stale():
    """p73 记录里的 20 passed 必须被登记为「不可由现盘日志再读」，且不得被 p74 转引为证据。"""
    doc = _load_json(REVIEW_PATH)
    stale = {x["id"]: x for x in doc["log_provenance"]["p73_claims_recheck"]}
    assert set(stale) == {"L1", "L2", "L3"}, "L1/L2/L3 必须齐全"
    l1 = stale["L1"]
    assert "20 passed" in json.dumps(l1, ensure_ascii=False)
    assert l1["backs_claim"] is False, "p73 的 20 passed 不得被标成仍可再读"
    if P73_PYTEST_LOG.is_file():
        now = _passed_count_in_log(P73_PYTEST_LOG)
        if now is not None and now != 20:
            assert "%d passed" % now in json.dumps(l1, ensure_ascii=False), (
                "L1 必须写出它引用的日志现在的实际末行")
    rules = "\n".join(doc["verification"]["rules"])
    assert "20 passed" in rules and ("不得" in rules or "不转引" in rules), (
        "verification.rules 必须写明 p73 的 20 passed 不得转引")


def test_provenance_does_not_reuse_p73_test_number_as_evidence():
    """p74 自己的结论里不得把 p73 的 20 passed 当作本轮证据（只能作为「已过期」出现）。"""
    doc = _load_json(REVIEW_PATH)
    proves = "\n".join(doc["what_this_proves"])
    assert "20 passed" not in proves, "what_this_proves 不得出现 p73 的 20 passed"
    for entry in doc["verification"]["entries"]:
        result = entry.get("result") or ""
        if "20 passed" in result:
            assert "p73" in entry["name"], "只有 p73 相关的那一条可以出现 20 passed"


# ---------------------------------------------------------------------------
# 7. 结论边界：what_this_proves / does_not_prove / limitations / status_split
# ---------------------------------------------------------------------------
def test_proves_and_limitations_keep_gate_open():
    """证明与限制两段必须存在，且明确不宣布合格、样本不足、弯腰不可复核。"""
    doc = _load_json(REVIEW_PATH)
    proves = "\n".join(doc["what_this_proves"])
    not_proves = "\n".join(doc["what_this_does_not_prove"])
    limits = "\n".join(doc["limitations"])
    assert proves.strip() and not_proves.strip() and limits.strip()
    assert "不证明理解质量" in not_proves
    assert "弯腰" in limits, "限制段必须出现「弯腰」"
    assert "3 条描述" in limits or "样本不足" in limits
    split = doc["status_split"]
    assert split["closed"] and split["open"], "status_split 必须分已闭环 / 仍开放"
    joined_open = "\n".join(split["open"])
    assert "开放" in joined_open or "未修" in joined_open or "无法" in joined_open


# ---------------------------------------------------------------------------
# 8. 全文不得出现肯定式的「质量合格 / 达标 / 门已关闭」
# ---------------------------------------------------------------------------
def test_no_affirmative_quality_pass_claim_in_json():
    raw = _load_text(REVIEW_PATH)
    hits = _assertive_hits(raw, FORBIDDEN_UPGRADE_PHRASES)
    assert not hits, "复核 JSON 出现肯定式升级措辞：%r" % (hits,)


def test_no_affirmative_quality_pass_claim_in_md():
    raw = _load_text(REVIEW_MD_PATH)
    hits = _assertive_hits(raw, FORBIDDEN_UPGRADE_PHRASES)
    assert not hits, "复核 MD 出现肯定式升级措辞：%r" % (hits,)
    assert "不宣布质量合格" in raw, "MD 必须有一句明确的不宣布质量合格"
    assert "弯腰" in raw, "MD 必须登记「弯腰」风险"


def test_md_and_json_are_consistent_on_core_facts():
    """MD 是给人读的，但关键事实必须与 JSON 一致。"""
    doc = _load_json(REVIEW_PATH)
    md = _load_text(REVIEW_MD_PATH)
    assert "p74-quality-review.json" in md, "MD 必须指向机读文件"
    assert doc["terminal_basis"]["db_sha256"] in md, "MD 必须写出库 sha256"
    for item in doc["items"]:
        assert item["description_id"] in md, "MD 缺少条目：%r" % (item["description_id"],)
    assert "开放" in md
    assert "\r\n" not in md, "MD 不应带 CRLF"
    raw = _load_text(REVIEW_PATH)
    assert "\r\n" not in raw, "JSON 不应带 CRLF"


def test_gate_not_announced_closed_anywhere():
    """全文（JSON + MD）都不许出现「门已关闭 / 已闭环交付」这类完成宣告。"""
    for path in (REVIEW_PATH, REVIEW_MD_PATH):
        raw = _load_text(path)
        hits = _assertive_hits(raw, ("门已关闭", "门①已关闭", "质量门已关闭", "已闭环交付"))
        assert not hits, "%s 出现关闭宣告：%r" % (path.name, hits)


# ---------------------------------------------------------------------------
# 9. 默认不写受保护文件（文件层面 + 记录基线层面，范围仅限记录/证据/库）
# ---------------------------------------------------------------------------
def test_protected_records_match_pre_change_baseline():
    """对照证据目录里的改前哈希基线：**受保护记录 / 库**逐个相等。

    范围口径（重要）：基线文件里同时列了 scam/ 产品代码与 tests/ 测试文件——那些是
    同轮其它条线的写域，**不是**本条的受保护对象。本条只对 work/p6*、work/p7* 记录与
    两个库断言「一个字节都没变」。
    """
    if not PRE_CHANGE_HASHES.is_file():
        pytest.skip("缺少改前哈希基线：%s" % (PRE_CHANGE_HASHES,))
    with open(str(PRE_CHANGE_HASHES), "r", encoding="utf-8") as handle:
        baseline = json.load(handle)
    checked = 0
    mismatched = []
    for rel, meta in sorted(baseline.items()):
        norm = str(rel).replace("\\", "/")
        if not (norm.startswith("work/p6") or norm.startswith("work/p7")):
            continue  # 产品代码 / 测试代码不是本条的受保护对象
        path = REPO / rel
        assert path.is_file(), "受保护记录不见了：%s" % (path,)
        if _sha256_file(path) != meta["sha256"]:
            mismatched.append(rel)
        checked += 1
    assert not mismatched, "受保护记录与改前基线不符（被改过）：%s" % (mismatched,)
    assert checked >= 12, "受保护记录核对项太少（%d），核对不成立" % (checked,)
    for db_path in (TERMINAL_DB, OLD_DB):
        if db_path.is_file():
            assert re.fullmatch(r"[0-9a-f]{64}", _sha256_file(db_path)), "库散列读不出来"
    if TERMINAL_DB.is_file():
        with _connect_readonly(TERMINAL_DB) as conn:
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1


def test_default_run_writes_nothing_outside_work_p74():
    """本轮只允许新增 work/p74-* 与 tests/test_p74_*；受保护项一律不动。"""
    doc = _load_json(REVIEW_PATH)
    assert doc["terminal_basis"]["db_unchanged_by_this_round"] is True
    assert doc["terminal_basis"]["record_unchanged_by_this_round"] is True
    rec = doc["p73_reconciliation"]
    assert rec["p73_unchanged_by_this_round"] is True
    assert rec["p73_md_unchanged_by_this_round"] is True
    assert rec["p72_unchanged_by_this_round"] is True
    assert rec["p72_md_unchanged_by_this_round"] is True
    assert rec["p71_unchanged_by_this_round"] is True
    assert doc["conflicts_with_verify_json"]["verify_not_modified_by_this_round"] is True
