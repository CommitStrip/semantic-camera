# -*- coding: utf-8 -*-
"""第 69 轮 · 条线 B：理解质量门①的**目视对账**落盘验收（只读消费）。

本文件回答的问题：work/p69-quality-visual.json 这份目视对账，能不能被独立核对——
它抄的原文是不是**终盘库里那一行**、每条是不是都能落到具体原片帧且帧真的导出过、
与 work/p68-quality-verify.json 的矛盾有没有被如实登记。

纪律（与本轮任务书一致）：

  * **原文以库为准，不以 JSON 为准**。测试自己去终盘隔离库（sqlite3 + mode=ro + 查
    PRAGMA query_only，**不用 EventStore**——它会迁移库）读 description_versions.text，
    再与 JSON 里抄的"终盘原文"逐字比较。JSON 自己说对了不算数。
  * **帧必须真的存在**。每条都要有导出帧文件，文件存在、是 1920x1080 的 PNG、
    与 JSON 里记的 sha256 一致；文件名里的帧号要与按 media_anchor 复算出的帧号相符。
  * **矛盾必须登记**。p68-quality-verify.json 的 findings 声称本次所有源帧 0 框，
    而终盘库里有 n_boxes=1 的源帧；本文件断言这条矛盾在 JSON 里被显式记下来、
    且写明以 /3 为准。
  * **不测"模型全对"**。目视判定是人工给的，本文件只核对"判定与依据有没有落盘"
    （值域、依据非空、有错项与可用项互斥），**不**断言模型每条都对。
  * **不重跑模型**。本文件没有任何桩 provider，也没有一次真实推理：它只读上一轮
    真实运行留下的库、记录与导出的帧。文件里的"真实/桩"标注见每个用例的 docstring。

直接联跑（秒级，不加载模型）：

    python -m pytest tests/test_p69_quality_visual.py -q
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

#: 本轮产出的目视对账（被验收对象）。
VISUAL_PATH = REPO / "work" / "p69-quality-visual.json"
#: 人读表（与 JSON 同源，由脚本重排）。
VISUAL_MD_PATH = REPO / "work" / "p69-quality-visual.md"

#: 终盘隔离库（**唯一**原文来源）。
TERMINAL_DB = Path(r"/tmp/p68b-real-ixa0itrz/real.db")
#: 更早的 0 框库（只作对照，不得倒填进 /3）。
OLD_DB = Path(r"/tmp/p68-real-9eotloxp/real.db")
#: 终盘记录（schema /3）。
RECORD_PATH = REPO / "work" / "p68-quality-record.json"
#: 与终盘矛盾的旧验收文件（只读，本文件不改它）。
VERIFY_PATH = REPO / "work" / "p68-quality-verify.json"

#: 证据目录（导出帧在这里；临时目录可能被清理，缺就 skip）。
EVIDENCE_DIR = Path("/tmp/scam-dsh"
                     "/p69-guarantee-20261128-0237-evidence")
FRAMES_DIR = EVIDENCE_DIR / "frames"

#: 原片起帧与帧数（记录里 slice_start=155 / slice_frames=40，fps=1）。
SLICE_START_FRAME = 155

#: 判定的合法取值。只有这三种：不给"说不清"留后门。
VERDICTS = ("一致", "不符", "无法判断")

#: 每条必须落盘的中文键（任务书字段表）。
REQUIRED_ITEM_KEYS = (
    "event_id", "version", "终盘原文", "kind", "gaps", "源帧号",
    "导出帧文件名", "画面动作(人工)", "模型动作", "判定", "说明",
)

#: 终盘原文里必须出现的三个片段：证明拿到的是**终盘库**而不是更早的 0 框库。
#: 第 1 条终盘是"房屋前"，更早的 0 框库那次是"住宅前"。
TERMINAL_TEXT_MARKERS = ("房屋前", "弯腰", "红色汽车")
#: 更早 0 框库的特征写法：出现即说明抄错库了。
STALE_MARKERS = ("住宅前",)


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


def _read_terminal_texts(db_path):
    """从**终盘库**直接读 (event_id, version) -> text（只读，不迁移）。"""
    conn = _connect_readonly(db_path)
    try:
        rows = {}
        for row in conn.execute(
                "SELECT event_id, version, text FROM description_versions"):
            rows[(row["event_id"], row["version"])] = row["text"]
        runs = [dict(r) for r in conn.execute(
            "SELECT run_id, media_anchor, frames FROM runs")]
        return rows, runs
    finally:
        conn.close()


def _read_terminal_boxes(db_path):
    """终盘库里 n_boxes > 0 的源帧（用来核对与 verify.json 的矛盾）。"""
    conn = _connect_readonly(db_path)
    try:
        found = []
        for row in conn.execute(
                "SELECT event_id, version, payload FROM description_versions"
                " ORDER BY event_id, version"):
            payload = json.loads(row["payload"] or "{}")
            for frame in payload.get("source_frames") or ():
                if frame.get("n_boxes"):
                    found.append({"event_id": row["event_id"],
                                  "version": row["version"],
                                  "n_boxes": frame.get("n_boxes"),
                                  "labels": frame.get("labels"),
                                  "match_status": frame.get("match_status")})
        return found
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------
def test_artifact_parses_and_carries_required_sections():
    """结构：schema / terminal_basis / items / 矛盾 / limitations 都在。

    真实：JSON 是上一轮脚本从终盘库读出来的落盘；本用例只核对结构。
    """
    doc = _load_json(VISUAL_PATH)
    assert doc.get("schema") == "p69-quality-visual/1"
    for key in ("terminal_basis", "items", "summary",
                "conflicts_with_verify_json", "limitations"):
        assert key in doc, "缺少顶层字段：%s" % (key,)
    assert doc["created_at"], "created_at 不能为空"
    assert len(doc["items"]) == 3, "终盘库只有 3 条描述版本"
    for item in doc["items"]:
        for key in REQUIRED_ITEM_KEYS:
            assert key in item, "条目缺少字段 %s：%r" % (key, item.get("event_id"))
        assert item["判定"] in VERDICTS, "非法判定值：%r" % (item["判定"],)
        assert item["画面动作(人工)"].strip(), "画面动作(人工) 不能为空"
        assert item["模型动作"].strip(), "模型动作不能为空"
        assert item["说明"].strip(), "说明不能为空"
        assert isinstance(item["gaps"], list)
        assert isinstance(item["导出帧文件名"], list) and item["导出帧文件名"]


def test_terminal_basis_points_at_final_db_and_schema3():
    """基准：basline 指向终盘库与 /3 记录，且库在这次读取中没被改动。

    真实：路径、散列、mtime 都来自那次真实运行与本次只读读取。
    """
    doc = _load_json(VISUAL_PATH)
    basis = doc["terminal_basis"]
    assert Path(basis["db_path"]) == Path(str(TERMINAL_DB).replace(chr(92), "/"))
    assert basis["record_schema"] == "p68-quality-record/3"
    assert basis["record_created_at"] == "2026-11-28T00:30:33+0800"
    assert basis["slice_start_frame"] == SLICE_START_FRAME
    assert basis["fps"] == 1
    assert "mode=ro" in basis["db_open_mode"]
    assert "query_only" in basis["db_open_mode"]
    assert "EventStore" in basis["db_open_mode"], "必须写明没用 EventStore"
    # 只读读取不该改动库文件（时间戳与散列都必须自洽）。
    assert basis["db_unchanged_by_this_round"] is True
    if TERMINAL_DB.is_file():
        assert basis["db_sha256"] == _sha256_file(TERMINAL_DB), (
            "JSON 里记的库散列与当前库不符：库被改过，或 JSON 不是从这份库生成的")
    if RECORD_PATH.is_file():
        assert basis["record_sha256"] == _sha256_file(RECORD_PATH)


def test_item_text_equals_terminal_db_verbatim():
    """**核心**：先读终盘库，再逐字比对 JSON 里抄的原文（不是比对记录）。

    真实：库是那次真实运行写下的；本用例只读。
    """
    if not TERMINAL_DB.is_file():
        pytest.skip("终盘隔离库不在（临时目录可能被清理）：%s" % (TERMINAL_DB,))
    doc = _load_json(VISUAL_PATH)
    texts, _runs = _read_terminal_texts(TERMINAL_DB)
    assert texts, "终盘库里没有 description_versions"
    seen = []
    for item in doc["items"]:
        key = (item["event_id"], item["version"])
        assert key in texts, "库里没有这条描述：%r" % (key,)
        assert item["终盘原文"] == texts[key], (
            "JSON 抄的原文与终盘库不一致（%r v%r）" % key)
        seen.append(key)
    assert sorted(seen) == sorted(texts.keys()), "JSON 没覆盖库里全部描述版本"


def test_text_markers_prove_terminal_db_not_old_zero_box_db():
    """防串库：终盘写法在、更早 0 框库的写法不在。

    真实：两个库都是真实运行的产物；这里只读比对字符串，不动任何库。
    """
    doc = _load_json(VISUAL_PATH)
    blob = json.dumps(doc, ensure_ascii=False)
    for marker in TERMINAL_TEXT_MARKERS:
        assert marker in blob, "终盘原文特征片段缺失：%s" % (marker,)
    for stale in STALE_MARKERS:
        assert stale not in blob, (
            "出现了更早 0 框库的写法 %s——说明抄到了 %s，不是终盘库"
            % (stale, OLD_DB))
    if OLD_DB.is_file():
        old_texts, _ = _read_terminal_texts(OLD_DB)
        first = next((text for text in old_texts.values() if "住宅前" in text), None)
        if first is not None:
            assert first not in blob, "旧库原文被整段抄进了本轮产物"


def test_every_item_maps_to_exported_frame_files():
    """每条都要有导出帧：文件在、尺寸对、散列对、文件名帧号与复算帧号一致。

    真实：帧是从原片解码出来导出的 PNG；本用例只核对文件属性与命名。
    """
    if not FRAMES_DIR.is_dir():
        pytest.skip("导出帧目录不在（临时目录可能被清理）：%s" % (FRAMES_DIR,))
    doc = _load_json(VISUAL_PATH)
    anchor = doc["terminal_basis"]["media_anchor"]
    checked = 0
    for item in doc["items"]:
        files = item["导出帧"]
        assert files, "条目没有导出帧记录"
        assert len(files) == len(item["源帧号"]), (
            "导出帧数量与源帧号数量不符：%r" % (item["event_id"],))
        for index, entry in enumerate(files):
            path = FRAMES_DIR / entry["file"]
            assert path.is_file(), "导出帧不存在：%s" % (path,)
            assert entry["bytes"] == path.stat().st_size
            assert entry["sha256"] == _sha256_file(path), "导出帧散列不符：%s" % (path,)
            assert (entry["width"], entry["height"]) == (1920, 1080), (
                "导出帧不是原片 1920x1080：%s" % (path,))
            # 文件名里的帧号，必须等于"按 media_anchor 复算出的帧号"。
            match = re.search(r"f(\d{4})", entry["file"])
            assert match, "导出帧文件名没有帧号：%s" % (entry["file"],)
            expected = item["源帧号"][index]
            assert int(match.group(1)) == expected, (
                "文件名帧号 %s 与源帧号 %s 不符" % (match.group(1), expected))
            # 复算：帧号 = 155 + round((observed_at - anchor) / fps)
            observed = item["source_frame_observed_at"][index]
            recomputed = SLICE_START_FRAME + round((observed - anchor) / 1.0)
            assert recomputed == expected, (
                "按 media_anchor 复算的帧号 %r 与 JSON 的 %r 不符"
                % (recomputed, expected))
            checked += 1
    assert checked == 5, "三次调用共 5 个源帧（1 + 2 + 2），实际核对 %d 个" % checked


def test_request_frame_exports_exist_and_are_named():
    """同一请求里实际送出的图也要留证（否则"模型看到了什么"无从核对）。

    真实：这些图是从 slice.mp4 里按字节复现后导出的，帧号经全片比对确认。
    """
    if not FRAMES_DIR.is_dir():
        pytest.skip("导出帧目录不在：%s" % (FRAMES_DIR,))
    doc = _load_json(VISUAL_PATH)
    total = 0
    for item in doc["items"]:
        names = item["同一请求里的实际送图"]
        assert names, "条目没有记录实际送出的请求图"
        for name in names:
            path = FRAMES_DIR / name
            assert path.is_file(), "请求图导出缺失：%s" % (path,)
            total += 1
    assert total >= 3


def test_verdicts_are_recorded_with_basis_and_are_not_all_green():
    """判定要落盘、要有依据；并且**不许**写成"模型全对"。

    真实：判定是人工目视给出的结论，本用例只核对"有没有如实落盘"。
    """
    doc = _load_json(VISUAL_PATH)
    assert len(doc["items"]) == 3
    for item in doc["items"]:
        assert item["judgement_basis"].strip(), "判定没有依据：%r" % (item["event_id"],)
    counts = doc["summary"]["verdict_counts"]
    assert set(counts) == set(VERDICTS)
    assert sum(counts.values()) == len(doc["items"])
    # 已知第 2 条"弯腰"是动作错：如果这里变成全"一致"，说明判定被抹平了。
    assert counts["不符"] >= 1, "终盘里那条「弯腰」是动作错，判定不能全绿"
    assert counts["一致"] >= 1
    verdicts = {item["判定"] for item in doc["items"]}
    assert verdicts != {"一致"}, "不许把三条都判成一致"
    # 可用 / 有错 必须互斥且覆盖全部条目。
    usable = set(doc["summary"]["usable_items"])
    broken = set(doc["summary"]["error_items"])
    all_ids = {item["event_id"] + ":v" + str(item["version"]) for item in doc["items"]}
    assert usable & broken == set(), "同一条不能既算可用又算有错"
    assert usable | broken == all_ids


def test_conflict_with_p68_verify_json_is_recorded():
    """矛盾必须显式登记：verify.json 说全 0 框，终盘库里有一条 n_boxes=1。

    真实：两边都是真实落盘；本用例只读比对，**不改** verify.json。
    """
    doc = _load_json(VISUAL_PATH)
    conflict = doc.get("conflicts_with_verify_json") or {}
    assert conflict, "缺少与 p68-quality-verify.json 的矛盾登记"
    assert "n_boxes=0" in conflict["verify_claim"], (
        "没有逐字记下 verify.json 那条 0 框说法")
    assert "n_boxes=1" in conflict["terminal_truth"], (
        "没有逐字记下终盘库的反证（n_boxes=1）")
    assert "confirmed" in conflict["terminal_truth"]
    assert "/3" in conflict["which_one_wins"], "没有写明以 /3 为准"
    assert conflict["verify_json_left_unmodified"] is True
    snapshot = conflict.get("verify_sha256_at_read_time") or ""
    assert re.fullmatch(r"[0-9a-f]{64}", snapshot), (
        "没有记下 verify.json 的读取时刻快照散列")
    # 快照**不能**当成不变量断言：work/p68-quality-verify.json 每次跑
    # tests/test_p68_real_quality.py 都会被重写（created_at 变、sha 跟着变）。
    # 真正要守住的是“矛盾那句话还在”，而不是文件字节不变。
    assert conflict["verify_sha_is_not_an_invariant"], (
        "没有说明这个散列只是快照、不是不变量")
    assert conflict["verify_json_left_unmodified_meaning"], (
        "没有说明“未改动”的准确含义（本轮没写它，但它会被自己的测试重写）")
    assert "与终盘对不上" in conflict["retained_but_labeled"], (
        "保留该文件时必须标“与终盘对不上”")
    if VERIFY_PATH.is_file():
        with open(str(VERIFY_PATH), "r", encoding="utf-8") as handle:
            verify = json.load(handle)
        assert any("n_boxes=0" in line for line in verify.get("findings") or ()), (
            "verify.json 里找不到那条 0 框说法，矛盾登记就失去对照物")
    if TERMINAL_DB.is_file():
        rows = _read_terminal_boxes(TERMINAL_DB)
        assert rows, "终盘库里应当有 n_boxes>0 的源帧"
        assert conflict["db_rows_with_boxes"], "JSON 没把库里的反证行抄下来"
        assert len(conflict["db_rows_with_boxes"]) == len(rows)


def test_markdown_view_exists_and_matches_json():
    """人读表要在，且不能与 JSON 漂开（原文/判定/矛盾都出现）。

    真实：md 由 JSON 重排生成；本用例只核对同源。
    """
    doc = _load_json(VISUAL_PATH)
    if not VISUAL_MD_PATH.is_file():
        pytest.skip("缺少人读表：%s" % (VISUAL_MD_PATH,))
    with open(str(VISUAL_MD_PATH), "r", encoding="utf-8") as handle:
        markdown = handle.read()
    assert "# p69" in markdown
    for item in doc["items"]:
        assert item["判定"] in markdown
        assert item["模型动作"] in markdown
        # 原文按行出现（md 里是 ```text 代码块，逐行抄）
        for line in item["终盘原文"].splitlines():
            if line.strip():
                assert line in markdown, "人读表漏了原文行：%r" % (line[:40],)
    assert "p68-quality-verify.json" in markdown
    assert "与终盘对不上" in markdown or "以" in markdown


def test_limitations_state_what_is_not_proven():
    """局限必须写清"不证明什么"：样本量、1 fps、旁证与真值方向不一致等。

    真实：局限是对这批证据的自我限定，不是免责套话。
    """
    doc = _load_json(VISUAL_PATH)
    text = " ".join(doc["limitations"])
    assert doc["limitations"], "缺少 limitations"
    assert "1 fps" in text or "秒" in text
    assert "3 条" in text or "40 帧" in text
    assert doc["what_this_does_not_prove"], "缺少 what_this_does_not_prove"
    joined = " ".join(doc["what_this_does_not_prove"])
    assert "看懂了" in joined or "不证明" in joined


def test_json_is_lf_and_readable_utf8():
    """落盘编码/行尾：UTF-8 可读、LF 行尾（仓库约定）。

    真实：直接读自己这一轮的产物。
    """
    raw = Path(VISUAL_PATH).read_bytes()
    assert b"\r\n" not in raw, "JSON 里出现 CRLF"
    raw.decode("utf-8")
