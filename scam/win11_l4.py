"""win11_l4.py —— L4 结构化融合（纯规则：身份校验 + 材料归并 + 冲突保留）。"""

from __future__ import annotations

import re
import time

from scam.win11_l4_contract import (
    COMPARABLE_CLOCK_KIND,
    DEFAULT_COORD_SPACE,
    FusionIdentityRejected,
    FusionItem,
    FusionSource,
    FusionVersion,
    enum_value,
    fusion_fingerprint,
    normalize_failure,
    normalize_gap,
    object_ref_camera_run,
    object_ref_id,
)

__all__ = [
    "FAILURE_STATUS_VALUES",
    "L4Stage",
    "NEGATION_CUES",
    "PERSON_COUNT_RE",
]

FAILURE_STATUS_VALUES = frozenset({
    "unsupported", "model_unavailable", "infer_failed", "timeout",
    "backend_isolated", "identity_rejected",
})

NEGATION_CUES = ("没有", "未见", "并未", "并非", "未检测到", "未观察到",
                 "未出现", "no ", "not ", "without", "n't")

PERSON_COUNT_RE = re.compile(r"([0-9]+|[一二两三四五六七八九十]+)\s*个?\s*人")
_CN_DIGIT = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
             "六": 6, "七": 7, "八": 8, "九": 9}

_L3_FACTOR_TEXTS = (
    ("frame_missing", "缺帧：前后帧缺失，无法确认完整过程"),
    ("frames_truncated", "帧数被预算截断：内容不完整"),
    ("pixels_downscaled", "输入降采样：细节受限"),
)

_CANDIDATE_UNCERTAINTY_FLAGS = (
    "frame_missing_prev", "frame_missing_next", "identity_uncertain",
    "drift", "pair_overlap_high", "low_confidence")

_OBJECT_LABEL = {
    "person": "人", "bicycle": "自行车", "car": "汽车", "motorcycle": "摩托车",
    "bus": "公交车", "train": "列车", "truck": "货车", "boat": "船",
    "bird": "鸟", "cat": "猫", "dog": "狗", "horse": "马", "sheep": "羊",
    "cow": "牛", "elephant": "大象", "bear": "熊", "zebra": "斑马",
    "giraffe": "长颈鹿", "backpack": "背包", "umbrella": "伞",
    "handbag": "手提包", "suitcase": "行李箱", "skateboard": "滑板",
}

_RELATION_LABEL = {
    "wear": "一个主体穿着/覆盖着另一个主体身上的物品",
    "hold": "一个主体持有另一个主体",
    "next_to": "两个主体挨得很近",
    "near": "两个主体相距很近",
    "beside": "两个主体并排",
    "in_front_of": "一个主体在另一个前面",
    "behind": "一个主体在另一个后面",
    "carry": "一个主体在搬运另一个主体",
    "hand": "两个主体之间有递接动作",
    "talk": "两个主体面对面互动",
    "ride": "一个主体骑在另一个上面",
    "walk": "两个主体一前一后移动",
}


def _object_label(ref):
    raw = getattr(ref, "label", None)
    if raw is None:
        raw = getattr(ref, "cls", None)
    if raw in (None, ""):
        raw = getattr(ref, "class_name", None)
    return _OBJECT_LABEL.get(str(raw or "").strip().lower(), "目标")


def _relation_label(relation):
    return _RELATION_LABEL.get(str(relation or "").strip().lower(), "存在互动")


def _person_count(text):
    if not text:
        return None
    m = PERSON_COUNT_RE.search(text)
    if m is None:
        return None
    tok = m.group(1)
    if tok.isdigit():
        return int(tok)
    if tok == "十":
        return 10
    if tok.startswith("十"):
        r = _CN_DIGIT.get(tok[1:])
        return 10 + r if r is not None else None
    if tok.endswith("十"):
        h = _CN_DIGIT.get(tok[0])
        return h * 10 if h is not None else None
    return _CN_DIGIT.get(tok) if len(tok) == 1 else None


def _narrative_negates(relation, text):
    token = str(relation).strip().lower()
    if not token:
        return False
    low = text.lower()
    return token in low and any(cue in low for cue in NEGATION_CUES)


def _branch_ref(branch):
    ref = str(enum_value(getattr(branch, "branch", "")))
    crop_id = getattr(branch, "crop_id", None)
    if crop_id not in (None, ""):
        ref += f"@{crop_id}"
    model_ref = getattr(branch, "model_ref", None)
    if model_ref not in (None, ""):
        ref += f"|{model_ref}"
    return ref


def _candidate_flags_text(cand):
    unc = getattr(cand, "uncertainty", None)
    if unc is None:
        return ""
    active = [name for name in _CANDIDATE_UNCERTAINTY_FLAGS
              if getattr(unc, name, False)]
    return "|flags=" + "+".join(active) if active else ""


class L4Stage:
    """L4 单次结构化融合器：身份校验 → 条目归并 → 冲突保留。"""

    def __init__(self, camera_id, run_id, config_version):
        self.camera_id = camera_id
        self.run_id = run_id
        self.config_version = config_version
        self._versions = []
        self._by_version_id = {}
        self._counters = {"fused": 0, "idempotent_hits": 0, "identity_rejected": 0}

    def versions(self):
        return tuple(self._versions)

    def snapshot(self):
        return {
            "camera_id": self.camera_id,
            "run_id": self.run_id,
            "config_version": self.config_version,
            "fused": self._counters["fused"],
            "idempotent_hits": self._counters["idempotent_hits"],
            "identity_rejected": self._counters["identity_rejected"],
            "versions": len(self._versions),
            "version_ids": tuple(v.version_id for v in self._versions),
        }

    def fuse(self, inp) -> FusionVersion:
        self._check_binding(inp)
        self._check_material_identity(inp)
        version_id = fusion_fingerprint(inp)
        existing = self._by_version_id.get(version_id)
        if existing is not None:
            self._counters["idempotent_hits"] += 1
            return existing
        items = self._build_items(inp)
        has_content = any(it.kind in ("observation", "inference") for it in items)
        has_factors = any(it.kind in ("gap", "conflict") for it in items)
        status = "insufficient" if not has_content else ("partial" if has_factors else "ok")
        version = FusionVersion(
            version_id=version_id,
            status=status,
            items=items,
            created_mono=time.monotonic(),
            camera_id=inp.camera_id,
            run_id=inp.run_id,
            config_version=inp.config_version,
            window_id=inp.window_id,
            coord_space=getattr(inp, "coord_space", DEFAULT_COORD_SPACE),
            frame_refs=tuple(getattr(inp, "frame_refs", ()) or ()),
        )
        self._versions.append(version)
        self._by_version_id[version_id] = version
        self._counters["fused"] += 1
        return version

    def _check_binding(self, inp):
        if (inp.camera_id != self.camera_id
                or inp.run_id != self.run_id
                or inp.config_version != self.config_version):
            self._counters["identity_rejected"] += 1
            raise FusionIdentityRejected(
                "identity_rejected: 窗口 camera/run/config 与阶段绑定不符",
                details={"input": (str(inp.camera_id), str(inp.run_id), str(inp.config_version)),
                         "bound": (str(self.camera_id), str(self.run_id), str(self.config_version))})

    def _check_material_identity(self, inp):
        refs = list(inp.l1_object_refs)
        for cand in inp.l2_candidates:
            refs.append(getattr(cand, "subject", ""))
            refs.append(getattr(cand, "obj", ""))
        for ref in refs:
            prefix = object_ref_camera_run(object_ref_id(ref))
            if prefix is not None and prefix != (inp.camera_id, inp.run_id):
                self._counters["identity_rejected"] += 1
                raise FusionIdentityRejected(
                    "identity_rejected: 对象引用身份与输入窗口不符",
                    details={"object_ref_prefix": prefix,
                             "input": (str(inp.camera_id), str(inp.run_id))})
        want = (inp.camera_id, inp.run_id, inp.config_version, inp.window_id)
        fields = ("camera_id", "run_id", "config_version", "window_id")
        reasons = []
        for idx, branch in enumerate(inp.l3_branches):
            win = getattr(branch, "window", None)
            if win is None:
                continue
            got = tuple(getattr(win, f, None) for f in fields)
            mismatched = [f for f, g, w in zip(fields, got, want) if g != w]
            if mismatched:
                reasons.append({
                    "index": idx,
                    "branch": str(enum_value(getattr(branch, "branch", ""))),
                    "window": tuple(str(v) for v in got),
                    "mismatched_fields": mismatched,
                })
        if reasons:
            self._counters["identity_rejected"] += 1
            raise FusionIdentityRejected(
                "identity_rejected: L3 分支窗口身份与输入不符",
                details={"input": tuple(str(v) for v in want), "reasons": reasons})

    def _build_items(self, inp):
        entries = []
        index_by_key = {}

        def merge_append(key, kind, text, sources, certainty, unstructured=False):
            pos = index_by_key.get(key)
            if pos is None:
                index_by_key[key] = len(entries)
                entries.append(FusionItem(
                    kind=kind, text=text, sources=tuple(sources),
                    certainty=certainty, unstructured=unstructured))
                return
            existing = entries[pos]
            extra = tuple(s for s in sources if s not in existing.sources)
            if extra:
                entries[pos] = FusionItem(
                    kind=kind, text=existing.text,
                    sources=existing.sources + extra,
                    certainty=existing.certainty,
                    unstructured=existing.unstructured)

        for ref in inp.l1_object_refs:
            oid = object_ref_id(ref)
            merge_append(("l1", oid), "observation", f"画面中检测到{_object_label(ref)}",
                         (FusionSource("l1_object", oid),), "observed")

        for idx, cand in enumerate(inp.l2_candidates):
            subj = object_ref_id(getattr(cand, "subject", ""))
            obj = object_ref_id(getattr(cand, "obj", ""))
            rel = getattr(cand, "relation", "")
            graph = getattr(cand, "graph", "")
            score = getattr(cand, "score_raw", 0.0)
            score_repr = f"{float(score):.6f}" if isinstance(score, (int, float)) else str(score)
            merge_append(
                ("l2", subj, rel, obj, graph), "inference",
                f"两个主体之间{_relation_label(rel)}",
                (FusionSource("l2_candidate",
                              f"{idx}:{subj}->{rel}->{obj}@{graph}|raw={score_repr}{_candidate_flags_text(cand)}"),),
                "model_inferred")

        branch_labels = []
        for branch in inp.l3_branches:
            label = _branch_ref(branch)
            st = str(enum_value(getattr(branch, "status", "")))
            source = FusionSource("l3_branch", label)
            if st in FAILURE_STATUS_VALUES:
                err = getattr(branch, "error_code", None)
                merge_append(
                    ("l3fail", label, st, "" if err is None else str(err)), "gap",
                    f"分支不可用：{label} 状态 {st}" + (f"（{err}）" if err else "") + "；无观察/推断产出",
                    (source,), "unknown")
                continue
            branch_labels.append((label, branch))
            obs = getattr(branch, "observation", None)
            inf = getattr(branch, "inference", None)
            if obs:
                merge_append(("l3obs", obs), "observation", obs, (source,), "model_inferred", True)
            if inf:
                merge_append(("l3inf", inf), "inference", inf, (source,), "model_inferred", True)
            unknown = getattr(branch, "model_unknown", None)
            if unknown not in (None, ""):
                merge_append(("l3unknown", unknown), "gap", "模型未确认：" + str(unknown), (source,), "unknown")
            unc = getattr(branch, "uncertainty", None)
            for flag, desc in _L3_FACTOR_TEXTS:
                if getattr(unc, flag, False):
                    merge_append(("l3gap", label, flag), "gap", f"分支不完整：{label} {desc}", (source,), "unknown")

        for entry in inp.failures:
            src, code, detail = normalize_failure(entry)
            merge_append(("failure", src, code, detail), "gap",
                         f"失败：{src} {code}" + (f"：{detail}" if detail else ""),
                         (FusionSource("failure", f"{src}:{code}"),), "unknown")

        for entry in inp.gaps:
            kind, detail = normalize_gap(entry)
            merge_append(("gap", kind, detail), "gap",
                         f"缺失：{kind} {detail}".rstrip(),
                         (FusionSource("gap", f"{kind}:{detail}"),), "unknown")

        counts = [(lbl, _person_count(getattr(b, "observation", None)))
                  for lbl, b in branch_labels]
        counts = [(lbl, c) for lbl, c in counts if c is not None]
        for i in range(len(counts)):
            for j in range(i + 1, len(counts)):
                if counts[i][1] != counts[j][1]:
                    merge_append(
                        ("conflict_count", counts[i][0], counts[i][1], counts[j][0], counts[j][1]),
                        "conflict",
                        f"冲突保留：人数描述不一致（{counts[i][0]}={counts[i][1]}人 vs {counts[j][0]}={counts[j][1]}人）",
                        (FusionSource("l3_branch", counts[i][0]), FusionSource("l3_branch", counts[j][0])),
                        "unknown")

        for idx, cand in enumerate(inp.l2_candidates):
            subj = object_ref_id(getattr(cand, "subject", ""))
            obj = object_ref_id(getattr(cand, "obj", ""))
            rel = getattr(cand, "relation", "")
            cand_src = FusionSource("l2_candidate", f"{idx}:{subj}->{rel}->{obj}@{getattr(cand, 'graph', '')}")
            for lbl, branch in branch_labels:
                texts = (getattr(branch, "observation", None), getattr(branch, "inference", None))
                if any(t and _narrative_negates(rel, t) for t in texts):
                    merge_append(
                        ("conflict_neg", subj, rel, obj, getattr(cand, "graph", ""), lbl),
                        "conflict",
                        f"冲突保留：关系候选 {subj} —{rel}→ {obj} 与分支 {lbl} 叙事否定并存",
                        (cand_src, FusionSource("l3_branch", lbl)), "unknown")

        kinds = sorted({str(k) for k in (inp.clock_kinds or ())})
        if kinds and kinds != [COMPARABLE_CLOCK_KIND]:
            merge_append(
                ("clock", ",".join(kinds)), "gap",
                "时钟类型不可比：" + ",".join(kinds) + "；跨来源时间顺序未知",
                (FusionSource("gap", "clock:" + ",".join(kinds)),), "unknown")
        return tuple(entries)
