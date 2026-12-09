"""win11_l4_contract.py —— L4 融合层精简数据形状与状态合同。"""

import hashlib
import json

__all__ = [
    "COMPARABLE_CLOCK_KIND",
    "COORD_SPACES",
    "DEFAULT_COORD_SPACE",
    "FUSION_CERTAINTIES",
    "FUSION_KINDS",
    "FUSION_SOURCE_KINDS",
    "FUSION_STATUS",
    "FUSION_TIME_KINDS",
    "FusionFrameRef",
    "FusionIdentityRejected",
    "FusionInput",
    "FusionItem",
    "FusionSource",
    "FusionVersion",
    "enum_value",
    "fusion_fingerprint",
    "fusion_version_from_json",
    "fusion_version_to_json",
    "normalize_failure",
    "normalize_gap",
    "object_ref_camera_run",
    "object_ref_id",
    "object_ref_stable",
]

FUSION_KINDS = ("observation", "inference", "conflict", "gap")
FUSION_CERTAINTIES = ("observed", "model_inferred", "unknown")
FUSION_STATUS = ("ok", "partial", "insufficient")
FUSION_SOURCE_KINDS = ("l1_object", "l2_candidate", "l3_branch", "failure", "gap")
COMPARABLE_CLOCK_KIND = "source_capture"
FUSION_TIME_KINDS = ("source_capture", "host_receive", "unknown")
DEFAULT_COORD_SPACE = "normalized"
COORD_SPACES = ("normalized", "pixels")

_TWO_SEGMENT_RUN_PREFIXES = ("analyze", "legacy")
_RUN_DIGEST_LEN = 16
_RUN_DIGEST_CHARS = frozenset("0123456789abcdefABCDEF")


class FusionIdentityRejected(Exception):
    """融合身份不匹配：拒绝产出版本。"""

    def __init__(self, reason, details=None):
        super().__init__(reason)
        self.reason = reason
        self.details = details


def enum_value(x):
    return getattr(x, "value", x)


def object_ref_id(ref):
    return str(getattr(ref, "object_id", ref))


def object_ref_stable(ref):
    return bool(getattr(ref, "stable", ":track:" in object_ref_id(ref)))


def object_ref_camera_run(object_id):
    """从 object_id 解析 (camera, run_id)；不可判则返回 None。"""
    text = str(object_id)
    first = text.find(":")
    if first <= 0:
        return None
    camera = text[:first]
    rest = text[first + 1:]
    if not rest:
        return None
    if rest.startswith("run:"):
        segments = rest.split(":")
        if len(segments) >= 3 and segments[1] == camera:
            return (camera, ":".join(segments[:3]))
    head, _sep, tail = rest.partition(":")
    if head in _TWO_SEGMENT_RUN_PREFIXES and tail:
        seg = tail.split(":", 1)[0]
        if len(seg) == _RUN_DIGEST_LEN and set(seg) <= _RUN_DIGEST_CHARS:
            return (camera, f"{head}:{seg}")
    second = rest.find(":")
    return None if second <= 0 else (camera, rest[:second])


def normalize_failure(entry):
    if isinstance(entry, dict):
        return (str(entry.get("source", "caller")),
                str(entry.get("code", "unknown")),
                str(entry.get("detail", "")))
    if hasattr(entry, "code") or hasattr(entry, "source"):
        return (str(getattr(entry, "source", "caller")),
                str(getattr(entry, "code", "unknown")),
                str(getattr(entry, "detail", "")))
    return ("caller", str(entry), "")


def normalize_gap(entry):
    if isinstance(entry, dict):
        return (str(entry.get("kind", "missing")), str(entry.get("detail", "")))
    if hasattr(entry, "kind") or hasattr(entry, "detail"):
        return (str(getattr(entry, "kind", "missing")),
                str(getattr(entry, "detail", "")))
    return ("missing", str(entry))


class FusionFrameRef:
    """帧身份与可选对齐字段。"""

    __slots__ = ("frame_id", "t_ms", "time_kind", "bbox_norm", "crop_ref",
                 "stable_ref", "coord_space")

    def __init__(self, frame_id, t_ms=None, time_kind="unknown",
                 bbox_norm=None, crop_ref=None, stable_ref=None,
                 coord_space=DEFAULT_COORD_SPACE):
        if time_kind not in FUSION_TIME_KINDS:
            raise ValueError(f"unknown fusion time kind: {time_kind!r}")
        if coord_space not in COORD_SPACES:
            raise ValueError(f"unknown coord_space: {coord_space!r}")
        if bbox_norm is not None:
            bbox_norm = tuple(float(v) for v in bbox_norm)
            if len(bbox_norm) != 4:
                raise ValueError(f"bbox_norm must be [x,y,w,h], got {bbox_norm!r}")
        self.frame_id = str(frame_id)
        self.t_ms = None if t_ms is None else float(t_ms)
        self.time_kind = time_kind
        self.bbox_norm = bbox_norm
        self.crop_ref = None if crop_ref is None else str(crop_ref)
        self.stable_ref = None if stable_ref is None else str(stable_ref)
        self.coord_space = coord_space


class FusionInput:
    """单次 L4 融合输入。"""

    __slots__ = ("camera_id", "run_id", "config_version", "window_id",
                 "l1_object_refs", "l2_candidates", "l3_branches",
                 "failures", "gaps", "clock_kinds", "coord_space",
                 "frame_refs")

    def __init__(self, camera_id, run_id, config_version, window_id,
                 l1_object_refs=(), l2_candidates=(), l3_branches=(),
                 failures=(), gaps=(), clock_kinds=(),
                 coord_space=DEFAULT_COORD_SPACE, frame_refs=()):
        if coord_space not in COORD_SPACES:
            raise ValueError(f"unsupported coord_space: {coord_space!r}")
        self.camera_id = camera_id
        self.run_id = run_id
        self.config_version = config_version
        self.window_id = window_id
        self.l1_object_refs = tuple(l1_object_refs)
        self.l2_candidates = tuple(l2_candidates)
        self.l3_branches = tuple(l3_branches)
        self.failures = tuple(failures)
        self.gaps = tuple(gaps)
        self.clock_kinds = tuple(clock_kinds)
        self.coord_space = coord_space
        self.frame_refs = tuple(frame_refs)


class FusionSource:
    """融合条目来源引用。"""

    __slots__ = ("kind", "ref")

    def __init__(self, kind, ref):
        if kind not in FUSION_SOURCE_KINDS:
            raise ValueError(f"unknown fusion source kind: {kind!r}")
        self.kind = kind
        self.ref = str(ref)

    def __eq__(self, other):
        if not isinstance(other, FusionSource):
            return NotImplemented
        return self.kind == other.kind and self.ref == other.ref

    def __hash__(self):
        return hash((self.kind, self.ref))

    def __repr__(self):
        return f"FusionSource({self.kind!r}, {self.ref!r})"


class FusionItem:
    """单条融合条目。"""

    __slots__ = ("kind", "text", "sources", "certainty", "unstructured")

    def __init__(self, kind, text, sources, certainty, unstructured=False):
        if kind not in FUSION_KINDS:
            raise ValueError(f"unknown fusion item kind: {kind!r}")
        if certainty not in FUSION_CERTAINTIES:
            raise ValueError(f"unknown fusion certainty: {certainty!r}")
        self.kind = kind
        self.text = text if isinstance(text, str) else str(text)
        self.sources = tuple(sources)
        self.certainty = certainty
        self.unstructured = bool(unstructured)


class FusionVersion:
    """单次 L4 融合产出版本。"""

    __slots__ = ("version_id", "status", "items", "created_mono",
                 "camera_id", "run_id", "config_version", "window_id",
                 "coord_space", "frame_refs", "archived", "parent_version_id")

    def __init__(self, version_id, status, items, created_mono,
                 camera_id, run_id, config_version, window_id,
                 coord_space=DEFAULT_COORD_SPACE, frame_refs=(),
                 archived=False, parent_version_id=None):
        if status not in FUSION_STATUS:
            raise ValueError(f"unknown fusion status: {status!r}")
        self.version_id = str(version_id)
        self.status = status
        self.items = tuple(items)
        self.created_mono = created_mono
        self.camera_id = camera_id
        self.run_id = run_id
        self.config_version = config_version
        self.window_id = window_id
        self.coord_space = coord_space
        self.frame_refs = tuple(frame_refs)
        self.archived = bool(archived)
        self.parent_version_id = parent_version_id


def fusion_fingerprint(inp: FusionInput) -> str:
    """计算融合输入的确定性 sha256 指纹。"""
    payload = {
        "camera_id": inp.camera_id,
        "run_id": inp.run_id,
        "config_version": inp.config_version,
        "window_id": inp.window_id,
        "coord_space": inp.coord_space,
        "clock_kinds": sorted(str(k) for k in inp.clock_kinds),
        "l1": [[object_ref_id(r), object_ref_stable(r)] for r in inp.l1_object_refs],
        "l2": [[object_ref_id(getattr(c, "subject", "")),
                object_ref_id(getattr(c, "obj", "")),
                getattr(c, "relation", ""), getattr(c, "graph", ""),
                float(getattr(c, "score_raw", 0.0)),
                getattr(c, "vocabulary_id", "")] for c in inp.l2_candidates],
        "l3": [[str(enum_value(getattr(b, "branch", ""))),
                str(enum_value(getattr(b, "status", ""))),
                getattr(b, "crop_id", None), getattr(b, "model_ref", None),
                getattr(b, "observation", None), getattr(b, "inference", None),
                getattr(b, "model_unknown", None)] for b in inp.l3_branches],
        "failures": [list(normalize_failure(f)) for f in inp.failures],
        "gaps": [list(normalize_gap(g)) for g in inp.gaps],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def fusion_version_to_json(version: FusionVersion) -> dict:
    return {
        "version_id": version.version_id,
        "status": version.status,
        "parent_version_id": version.parent_version_id,
        "camera_id": version.camera_id,
        "run_id": version.run_id,
        "config_version": version.config_version,
        "window_id": version.window_id,
        "coord_space": version.coord_space,
        "items": [{
            "kind": it.kind,
            "text": it.text,
            "certainty": it.certainty,
            "unstructured": bool(it.unstructured),
            "sources": [{"kind": s.kind, "ref": s.ref} for s in it.sources],
        } for it in version.items],
        "frame_refs": [{
            "frame_id": getattr(fr, "frame_id", None),
            "t_ms": getattr(fr, "t_ms", None),
            "time_kind": getattr(fr, "time_kind", None),
            "bbox_norm": list(fr.bbox_norm) if getattr(fr, "bbox_norm", None) is not None else None,
            "coord_space": getattr(fr, "coord_space", DEFAULT_COORD_SPACE),
            "crop_ref": getattr(fr, "crop_ref", None),
            "stable_ref": getattr(fr, "stable_ref", None),
        } for fr in version.frame_refs],
        "archived": version.archived,
    }


def fusion_version_from_json(data: dict) -> FusionVersion:
    if not isinstance(data, dict):
        raise ValueError("fusion_version_from_json expects a dict")
    items = [
        FusionItem(
            kind=row["kind"], text=row["text"],
            sources=[FusionSource(s["kind"], s["ref"]) for s in row.get("sources", ())],
            certainty=row["certainty"], unstructured=bool(row.get("unstructured", False)),
        ) for row in data.get("items", ())
    ]
    frame_refs = [
        FusionFrameRef(
            frame_id=fr["frame_id"], t_ms=fr.get("t_ms"),
            time_kind=fr.get("time_kind") or "unknown",
            bbox_norm=fr.get("bbox_norm"), crop_ref=fr.get("crop_ref"),
            stable_ref=fr.get("stable_ref"),
            coord_space=fr.get("coord_space") or DEFAULT_COORD_SPACE,
        ) for fr in data.get("frame_refs", ())
    ]
    return FusionVersion(
        version_id=data["version_id"], status=data["status"], items=items,
        created_mono=None, camera_id=data["camera_id"], run_id=data["run_id"],
        config_version=data["config_version"], window_id=data["window_id"],
        coord_space=data.get("coord_space") or DEFAULT_COORD_SPACE,
        frame_refs=frame_refs, archived=bool(data.get("archived", False)),
        parent_version_id=data.get("parent_version_id"),
    )
