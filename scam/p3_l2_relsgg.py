"""p3_l2_relsgg.py —— RelateAnything（relsgg）真实 L2 推理适配器。

与既有 `l2_backend.RelateAnythingAdapter` 的区别：
- 那个适配器假设 repo+checkpoint 的旧式加载；
- 本模块按 `repo_id` 定位 HF 快照加载模型（离线优先，必要时才下载），
  并把 `predict` 的三元组输出转成契约里的 `RelationCandidate`。

加载路径（任何路径都不调用 `relsgg.RelateAnything.from_pretrained`：
它内部 snapshot_download 不带 cache_dir，且会把额外 kw 转发给
`from_checkpoint` 引发 TypeError）：
- 默认 `allow_download=False`：离线路径，只读本地快照
  （`_local_snapshot_path`，不联网），再走
  `RelateAnything.from_checkpoint`；
- 显式 `allow_download=True`：同样先找本地快照，找不到才
  `snapshot_download(repo_id, cache_dir=hf_cache_dir())`（缓存落点与
  拉取/加载合同同源），拿到快照后仍走 `from_checkpoint`。

纪律：
- 模型缺失/加载失败抛 `L2Unavailable`，**不返回空列表冒充“没有关系”**；
- 输出逐条适配，字段非法交由 `p3_l2.adapt_candidates` 拒绝并记录；
- 词表由调用方提供，未提供则用模型默认词表（不擅自扩展）。
"""

from __future__ import annotations

import os
import sys

from .model_fetch import hf_cache_dir

#: httpx 解析 NO_PROXY 里的 [::1] 会崩（ValueError: ':1]'），
#: 因此在导入任何网络库前规范化。
_NO_PROXY_SAFE = "localhost,127.0.0.1,::1"


class L2Unavailable(RuntimeError):
    """L2 模型不可用：明确拒绝，不退回猜测。"""


def _normalize_proxy_env():
    current = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if "[::1]" in current or "[::" in current:
        os.environ["NO_PROXY"] = _NO_PROXY_SAFE
        os.environ["no_proxy"] = _NO_PROXY_SAFE


#: 上游 relsgg 不是 PyPI 包，只能从源码目录导入。查找顺序：
#: 1) 环境变量 SCAM_RELSGG_ROOT（显式指定，便于部署到别的机器）；
#: 2) 场所档案 l2.repo_path（用户配置的上游克隆根）；
#: 3) 已安装在 sys.path 上的情形（打包/开发环境）。
RELSGG_ROOT_ENV = "SCAM_RELSGG_ROOT"


def _relsgg_roots(repo_path=None):
    """候选源码根目录（按优先级，去重后返回）。"""
    roots = []
    override = os.environ.get(RELSGG_ROOT_ENV)
    if override:
        roots.append(override)
    if repo_path:
        roots.append(repo_path)
    return [r for i, r in enumerate(roots) if r and r not in roots[:i]]


def _load_relsgg(repo_path=None):
    """导入 relsgg 并返回 RelateAnything 类；失败抛 L2Unavailable。

    此前只做裸 from relsgg import，而上游不是 PyPI 包——所以在任何没手动
    设过 PYTHONPATH 的机器上，L2 永远报"模型缺失"，实际是**包没导入成功**。
    这里按候选根目录补 sys.path 再导，失败信息里带上试过哪些路径。
    """
    _normalize_proxy_env()
    tried = []
    for root in _relsgg_roots(repo_path):
        if not os.path.isdir(os.path.join(root, "relsgg")):
            tried.append(root + "(无 relsgg/)")
            continue
        if root not in sys.path:
            sys.path.insert(0, root)
        tried.append(root)
    try:
        from relsgg import RelateAnything
    except ImportError as exc:
        hint = ("；已尝试:%s" % "、".join(tried)) if tried else (
            "；未配置 %s 或 l2.repo_path" % RELSGG_ROOT_ENV)
        raise L2Unavailable("relsgg_missing:" + str(exc) + hint) from None
    return RelateAnything


def _local_snapshot_path(repo_id):
    """解析已缓存的 HF 快照目录（**不联网**）；没有就返回 None。

    为什么需要它：上游 `from_pretrained` 内部先 `snapshot_download`，
    默认会联网，且它把多余 kw 转发给 `from_checkpoint`（后者不认
    `local_files_only`，于是 TypeError）。所以离线路径不能走它——
    必须先自己定位本地快照，再直接 `from_checkpoint`。

    缓存落点与 model_fetch.pull 同源（hf_cache_dir）：Linux 未设覆盖
    变量时查 models_root()/hf-cache，不落 ~/.cache/huggingface。
    """
    try:
        from huggingface_hub import snapshot_download
    except Exception:  # noqa: BLE001
        return None
    cache_dir = hf_cache_dir()
    try:
        return snapshot_download(
            repo_id, local_files_only=True,
            cache_dir=str(cache_dir) if cache_dir else None)
    except Exception:  # noqa: BLE001
        return None


def _load_model_offline(RelateAnything, repo_id, predicates, device):
    """禁止下载时的加载路径：只用本地快照 + from_checkpoint。"""
    local = _local_snapshot_path(repo_id)
    if not local:
        raise L2Unavailable(
            "load_failed:not_cached:" + str(repo_id)[:80]
            + "（本地无快照且禁止下载）")
    ckpt = os.path.join(local, "model.pth")
    if not os.path.isfile(ckpt):
        raise L2Unavailable(
            "load_failed:no_checkpoint:" + str(repo_id)[:80])
    try:
        return RelateAnything.from_checkpoint(
            ckpt, predicates=predicates, device=device)
    except Exception as exc:  # noqa: BLE001
        raise L2Unavailable(
            "load_failed:" + type(exc).__name__ + ":"
            + str(exc)[:120]) from None


def _load_model_download(RelateAnything, repo_id, predicates, device):
    """显式允许下载时的加载路径：自取快照，仍走离线同形 from_checkpoint。

    为什么也不走 from_pretrained：它内部 snapshot_download 不带
    cache_dir（会落 ~/.cache/huggingface，违背"落点由 WorkingDirectory
    决定"的部署合同），且它把多余 kw 转发给 from_checkpoint（后者不认，
    会 TypeError）。所以这里先复用本地快照；没有才用
    snapshot_download 自取，cache_dir 仍由 hf_cache_dir 决定；拿到
    快照目录后与禁止下载路径完全同形地检查 model.pth 并直连
    from_checkpoint —— 任何路径都绝不调用 from_pretrained。
    """
    local = _local_snapshot_path(repo_id)
    if not local:
        try:
            from huggingface_hub import snapshot_download
        except ImportError as exc:
            raise L2Unavailable(
                "load_failed:no_snapshot:" + str(repo_id)[:80]
                + "（本地无快照，且缺 huggingface_hub 依赖无法下载；"
                  "可 pip install huggingface_hub 或预置模型缓存）") from None
        cache_dir = hf_cache_dir()
        try:
            local = snapshot_download(
                repo_id, cache_dir=str(cache_dir) if cache_dir else None)
        except Exception as exc:  # noqa: BLE001 - 上游异常类型不稳定
            raise L2Unavailable(
                "load_failed:download:" + type(exc).__name__ + ":"
                + str(exc)[:120]) from None
        if not local:
            raise L2Unavailable(
                "load_failed:download:" + str(repo_id)[:80]
                + "（下载未返回快照目录）")
    ckpt = os.path.join(local, "model.pth")
    if not os.path.isfile(ckpt):
        raise L2Unavailable(
            "load_failed:no_checkpoint:" + str(repo_id)[:80])
    try:
        return RelateAnything.from_checkpoint(
            ckpt, predicates=predicates, device=device)
    except Exception as exc:  # noqa: BLE001
        raise L2Unavailable(
            "load_failed:" + type(exc).__name__ + ":"
            + str(exc)[:120]) from None


def load_model(*, repo_id="maelic/relsgg-vits16plus", device="cpu",
               predicates=None, repo_path=None, allow_download=False):
    """加载模型；失败抛 L2Unavailable（附原因）。

    allow_download=False（默认）时只读本地缓存，绝不联网下载：
    部署环境可能没有外网，静默下载会卡住启动并产生意外流量。

    离线路径必须绕开 from_pretrained：上游它内部先 snapshot_download
    （默认联网），再把多余 kw 转发给 from_checkpoint（不认
    local_files_only，会 TypeError）。所以离线时自己定位快照再直连
    from_checkpoint —— 任何失败都不重试联网（第 23 轮修复）。

    allow_download=True（显式开启）时同样不走 from_pretrained：先复用
    本地快照，没有才用 snapshot_download 自取快照——cache_dir 仍由
    hf_cache_dir 决定（未设覆盖变量时落 models/hf-cache，任一
    显式覆盖变量设置时交上游默认），且不带 local_files_only /
    ignore_patterns 等其他 kw；拿到快照后与离线路径完全同形地检查
    model.pth 并直连 from_checkpoint。缺 huggingface_hub 或下载失败
    一律抛 L2Unavailable，绝不回退 from_pretrained。
    """
    RelateAnything = _load_relsgg(repo_path=repo_path)
    if not allow_download:
        return _load_model_offline(RelateAnything, repo_id, predicates, device)
    return _load_model_download(RelateAnything, repo_id, predicates, device)


#: relsgg 默认把三元组格式化成
#: "(subject) --relation [0.39]--> (object)"，需要正则解析回来。
import re as _re
_TRIPLET_RE = _re.compile(
    r"^\((?P<subject>.+?)\)\s*--(?P<relation>.+?)\s*\[(?P<score>[0-9.]+)\]"
    r"\s*-->\s*\((?P<object>.+?)\)\s*$")


def parse_triplet(item):
    """把 relsgg 的三元组解析成适配器需要的 dict。

    relsgg 返回 `(subject) --relation [score]--> (object)` 形式的对象或元组；
    这里兼容元组 `(subject, relation, obj, score)` 与具名属性两种形状。
    """
    subject = relation = obj = None
    score = None
    if isinstance(item, dict):
        subject = item.get("subject")
        relation = item.get("relation") or item.get("predicate")
        obj = item.get("object") or item.get("obj")
        score = item.get("score")
    else:
        # relsgg.api.Triplet 的真实字段名：
        # subject_label / predicate / object_label / score
        # （不是 subject/relation/object，按属性名猜会全部解析失败）
        if hasattr(item, "subject_label"):
            subject = getattr(item, "subject_label", None)
            relation = getattr(item, "predicate", None)
            obj = getattr(item, "object_label", None)
            score = getattr(item, "score", None)
        elif hasattr(item, "subject"):
            subject = getattr(item, "subject", None)
            relation = (getattr(item, "relation", None)
                        or getattr(item, "predicate", None))
            obj = (getattr(item, "object", None)
                   or getattr(item, "obj", None))
            score = getattr(item, "score", None)
        if subject is None and isinstance(item, (tuple, list)):
            values = list(item)
            if len(values) >= 3:
                subject, relation, obj = values[0], values[1], values[2]
                if len(values) >= 4 and isinstance(values[3], (int, float)):
                    score = values[3]
    if subject is None and isinstance(item, str):
        matched = _TRIPLET_RE.match(item.strip())
        if matched is not None:
            subject = matched.group("subject")
            relation = matched.group("relation")
            obj = matched.group("object")
            try:
                score = float(matched.group("score"))
            except (TypeError, ValueError):
                score = None
    if subject is None or relation is None or obj is None:
        return None
    return {"subject": str(subject), "relation": str(relation),
            "obj": str(obj),
            "score_raw": float(score) if isinstance(score, (int, float))
            else 0.0}


def _conf_for_label(conf_by_index, labels, label):
    """按标签找置信度：取该标签下**最低**的一个（保守，宁可丢弃）。"""
    if not labels:
        return None
    matches = [conf_by_index[i] for i, name in enumerate(labels)
               if str(name) == str(label) and i in conf_by_index]
    return min(matches) if matches else None


class RelsggAdapter:
    """把 relsgg 模型包装成 `infer(frame, boxes, labels, vocabulary)`。"""

    @staticmethod
    def relation_scope(labels):
        """给定一批对象的类别，返回哪些对象参与关系推理。

        关键：不能因为"画面里存在一个 person"，就认为车辆/包裹之间的关系
        也算过——那会把"未支持"伪装成"已计算且无关系"。显式区分：
          - supported：本模型训练过的类别（person）；
          - unsupported：不支持的类别（车辆/包裹/动物）；
          - partial：混合输入时为 True，调用方据此向 L3 交代缺口。

        返回的是**原始位置索引**，便于调用方映射回 L1 的对象引用。
        """
        trained = {name.lower() for name in
                   RelsggAdapter.capabilities()["trained_classes"]}
        supported = []
        unsupported = []
        kinds = []
        for index, label in enumerate(labels or ()):
            kind = str(label or "").split("×")[0].strip().lower()
            if kind in trained:
                supported.append(index)
            else:
                unsupported.append(index)
                if kind and kind not in kinds:
                    kinds.append(kind)
        return {"supported": supported, "unsupported": unsupported,
                "unsupported_kinds": kinds,
                "partial": bool(supported and unsupported)}

    @staticmethod
    def capabilities():
        """如实声明本关系模型的能力边界（**不冒充通用关系模型**）。

        relsgg 只在 person 类别上训练过。给它车辆、包裹、动物的框，
        它没有对应的关系语义，输出的三元组不可信。这里把这件事写成
        机器可读的能力声明，供上层决定"跳过"而不是"编造"。

        返回的 unsupported_classes 不是"一定出错"，而是"没有训练证据"——
        上层据此标 skipped_unsupported，而不是记成推理后无关系。
        """
        return {
            "kind": "relation",
            "model": "relsgg-vits16plus",
            "trained_classes": ["person"],
            "unsupported_classes": [
                "vehicle", "bicycle", "car", "motorcycle", "bus",
                "truck", "animal", "package", "object"],
            "supports_generic_objects": False,
            "note": ("人物专用关系模型：非人物对象的关系不推理，"
                     "按 skipped_unsupported 上报，不记为 empty"),
        }

    def __init__(self, model, *, topk=10, graph="spatial",
                 min_score=0.0, min_pair_confidence=None):
        self.model = model
        self.topk = int(topk)
        self.graph = graph
        self.calls = 0
        self.failures = 0
        # 关系原始分下限：低于此值视为噪声，不进候选（默认不过滤）。
        self.min_score = float(min_score)
        # 参与双方的检测置信度下限：真实画面实测中，衣服/瓶子被误检成
        # person（0.34/0.30），会把「人 looking at 衣服」污染成
        # 「人 looking at 人」。给出该值时，任一方低于门槛即丢弃关系。
        self.min_pair_confidence = (None if min_pair_confidence is None
                                    else float(min_pair_confidence))
        self.dropped_low_score = 0
        self.dropped_low_confidence = 0

    def infer(self, frame_bgr, boxes_px, labels, vocabulary, *, confidences=None):
        """返回 dict 列表（供 p3_l2.adapt_candidates 严格校验）。

        confidences：与 boxes_px 等长的检测置信度；给出且设置了
        min_pair_confidence 时，任一方低于门槛的关系会被丢弃并计数。
        """
        if frame_bgr is None:
            raise L2Unavailable("frame_missing")
        if not boxes_px or len(boxes_px) < 2:
            # 少于两个对象没有“关系”可言：返回空而不是编造。
            return []
        import numpy as np
        from PIL import Image

        # 关键：relsgg 的三元组用 box_labels 作标识。若直接传类别名
        # （如 "person"），多个同类对象会得到相同 label，拆图侧按
        # object_ref 查找框必然失败（boxes_by_ref 的键是 object_ref）。
        # 因此这里把 labels 替换为**唯一引用**，并保留原名供展示。
        refs = list(labels or ())
        unique_refs = []
        seen = {}
        for index, name in enumerate(refs):
            base = str(name)
            count = seen.get(base, 0)
            seen[base] = count + 1
            unique_refs.append("%s#%d" % (base, count) if count else base)
        if unique_refs:
            labels = unique_refs
        if vocabulary:
            try:
                self.model.set_vocabulary(list(vocabulary))
            except Exception as exc:  # noqa: BLE001
                self.failures += 1
                raise L2Unavailable(
                    "set_vocabulary_failed:" + type(exc).__name__) from None
        rgb = frame_bgr[:, :, ::-1]
        image = Image.fromarray(np.ascontiguousarray(rgb))
        array = np.asarray(boxes_px, dtype=float)
        try:
            triplets = list(self.model.predict(
                image, array, box_labels=list(labels or ()),
                topk=self.topk))
            self.calls += 1
        except Exception as exc:  # noqa: BLE001
            self.failures += 1
            raise L2Unavailable(
                "predict_failed:" + type(exc).__name__) from None
        # 必须按**框索引**配对：同类多框时按 label 聚合会把低置信框
        # 抬到最高分（实测三个 person 全被抬到 0.39，门槛完全失效）。
        conf_by_label = {}
        if confidences is not None and labels:
            for index, (label, conf) in enumerate(zip(labels, confidences)):
                try:
                    conf_by_label[index] = float(conf)
                except (TypeError, ValueError):
                    continue
        parsed = []
        for item in triplets:
            entry = parse_triplet(item)
            if entry is None:
                continue
            if entry["score_raw"] < self.min_score:
                self.dropped_low_score += 1
                continue
            if self.min_pair_confidence is not None and conf_by_label:
                floor = self.min_pair_confidence
                # 用框索引定位置信度（relsgg 的 Triplet 自带 subject_idx/
                # object_idx；没有就退回按 label 查找）。
                subject_idx = getattr(item, "subject_idx", None)
                object_idx = getattr(item, "object_idx", None)
                subject_conf = conf_by_label.get(subject_idx)
                object_conf = conf_by_label.get(object_idx)
                if subject_conf is None:
                    subject_conf = _conf_for_label(conf_by_label, labels,
                                                   entry["subject"])
                if object_conf is None:
                    object_conf = _conf_for_label(conf_by_label, labels,
                                                  entry["obj"])
                if (subject_conf is not None and subject_conf < floor) or (
                        object_conf is not None and object_conf < floor):
                    self.dropped_low_confidence += 1
                    continue
            entry["graph"] = self.graph
            parsed.append(entry)
        return parsed