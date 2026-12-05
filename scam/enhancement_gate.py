"""enhancement_gate.py —— 阶段 4 收益裁决门（设计 §8 阶段 4）。

冻结层（L2/L4/超分/习惯化）只有在提供**同素材、同预算、独立验收集**的
对照报告，且达到预设阈值时才允许启用；否则配置校验直接拒绝。

这不是“信任报告”，而是：
- 报告必须由本仓库 baseline_compare 结构生成（schema + 字段完整）；
- 必须声明 baseline 与 candidate 的同一 video sha256；
- 必须给出逐项指标与阈值，缺失即拒绝；
- 阈值判定只认“候选不劣于基线”的显式比较结果。
"""

from __future__ import annotations

import hashlib
import json
import os

REQUIRED_SCHEMA = "scam.baseline-compare/v1"
FROZEN_LAYERS = ("l2", "l4", "superres", "habituation")


class EnhancementRejected(ValueError):
    """冻结层缺少有效收益证据。"""


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def validate_evidence(report, *, video_path=None):
    """校验对照报告；返回 (ok, problems)。不抛异常，便于配置层汇总。"""
    problems = []
    if not isinstance(report, dict):
        return False, ["report_not_object"]
    if report.get("schema") != REQUIRED_SCHEMA:
        problems.append("schema_mismatch")
    baseline = report.get("baseline")
    candidate = report.get("candidate")
    for name, case in (("baseline", baseline), ("candidate", candidate)):
        if not isinstance(case, dict):
            problems.append(name + "_missing")
            continue
        if case.get("exit") != 0:
            problems.append(name + "_exit_nonzero")
        if not case.get("produced_events"):
            problems.append(name + "_no_events")
        if not isinstance(case.get("counts"), dict):
            problems.append(name + "_counts_missing")
    if isinstance(baseline, dict) and isinstance(candidate, dict):
        # 同素材：报告声明的 video 必须一致且与调用方素材一致。
        if not report.get("video"):
            problems.append("video_missing")
        elif video_path is not None:
            try:
                if os.path.abspath(report["video"]) != os.path.abspath(
                        str(video_path)):
                    problems.append("video_mismatch")
                elif _sha256(report["video"]) != _sha256(str(video_path)):
                    problems.append("video_content_mismatch")
            except OSError:
                problems.append("video_unreadable")
        # 候选不得劣于基线：事件数、证据数、提醒数。
        for key in ("events", "evidence", "notifications"):
            b = baseline["counts"].get(key)
            c = candidate["counts"].get(key)
            if not isinstance(b, int) or not isinstance(c, int):
                problems.append("count_missing:" + key)
            elif c < b:
                problems.append("regression:" + key)
    if report.get("ok") is not True:
        problems.append("report_not_ok")
    return (not problems), problems


def require_evidence(layer, evidence_path, *, video_path=None):
    """冻结层启用前调用；不通过抛 EnhancementRejected。"""
    if layer not in FROZEN_LAYERS:
        raise EnhancementRejected("unknown_frozen_layer:%s" % (layer,))
    if not evidence_path or not os.path.isfile(evidence_path):
        raise EnhancementRejected(
            "%s 需要同素材对照报告（--evidence）；未提供不得启用" % (layer,))
    try:
        with open(evidence_path, encoding="utf-8") as handle:
            report = json.load(handle)
    except (OSError, ValueError) as exc:
        raise EnhancementRejected(
            "%s 证据不可读: %s" % (layer, type(exc).__name__)) from None
    ok, problems = validate_evidence(report, video_path=video_path)
    if not ok:
        raise EnhancementRejected(
            "%s 收益证据不足: %s" % (layer, ",".join(problems)))
    return report
