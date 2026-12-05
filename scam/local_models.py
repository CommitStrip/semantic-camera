"""本地模型扫描：把"已经下载在本机"的模型变成可选项。

解决的问题
----------
此前 ``model_registry.CATALOG`` 是硬编码的四个模型，``models_root()`` 只拼固定
路径。用户把 Qwen3.5-2B 下载到本地后，**界面里看不到它**，只能手工在配置里填
绝对路径。这不是"能力不足"，是"发现了却用不上"。

本模块只做一件事：扫描、识别、报告。它**不下载、不修改、不猜测**。

识别规则（保守）
----------------
一个目录被视为可用模型，当且仅当：

* 含 ``config.json``（HF 模型根的硬标志）；且
* 含至少一个权重文件（``*.safetensors`` / ``*.bin`` / ``*.gguf``）**或**
  含 ``model.safetensors.index.json``（分片模型的索引）。

不满足就跳过，并在 ``skipped`` 里写明原因——**不把半个目录当模型**。

扫描位置
--------
1. ``models_root()`` 下的任意子目录（用户自己放的）；
2. HF 缓存（``HF_HOME`` / ``TRANSFORMERS_CACHE`` / ``~/.cache/huggingface/hub``）
   里的 ``models--<org>--<name>/snapshots/<rev>`` 形目录。

两处都只读；符号链接与重解析点一律跳过（避免把别处的大盘拖进来）。
"""

from __future__ import annotations

import os
from pathlib import Path

#: 权重文件后缀（顺序无关，只用于识别"是不是一个能加载的模型目录"）
WEIGHT_SUFFIXES = (".safetensors", ".bin", ".gguf", ".onnx")

#: 分片模型索引：有它也算"有完整权重"
SHARD_INDEX = "model.safetensors.index.json"

#: 扫描深度上限：防止在深层目录上耗尽时间
MAX_DEPTH = 4

#: 单次扫描最多返回的候选数（防御性上限）
MAX_CANDIDATES = 200


def _is_link(path):
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return os.path.islink(path) or bool(
        getattr(st, "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


def _has_weights(directory):
    """目录内是否有可用权重（含分片索引）。只看本层，不递归。"""
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return False, "unreadable"
    for entry in entries:
        name = entry.name.lower()
        if name == SHARD_INDEX:
            return True, None
        if name.endswith(WEIGHT_SUFFIXES):
            try:
                if entry.stat().st_size > 0:
                    return True, None
            except OSError:
                continue
    return False, "no_weights"


def classify_model_dir(path):
    """判断一个目录是不是可用模型。

    返回 ``(ok, reason, detail)``；reason 在 ok=False 时说明原因，便于如实上报
    "为什么没把它列进来"，而不是静默丢弃。
    """
    directory = Path(path)
    if not directory.is_dir():
        return False, "not_a_directory", None
    if _is_link(directory):
        return False, "symlink_or_reparse", None
    config = directory / "config.json"
    if not config.is_file():
        return False, "no_config_json", None
    ok, reason = _has_weights(directory)
    if not ok:
        return False, reason, None
    return True, None, {"config_bytes": config.stat().st_size}


def _read_model_type(path):
    """读 config.json 的 model_type；失败返回 None（不猜）。"""
    import json
    try:
        data = json.loads((Path(path) / "config.json").read_text(
            encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("model_type")
    return str(value) if isinstance(value, str) else None


def _scan_tree(root, found, skipped, depth=0):
    """广度有限地遍历 root，遇到可用模型目录即收集。"""
    if depth > MAX_DEPTH or len(found) >= MAX_CANDIDATES:
        return
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return
    for entry in entries:
        if len(found) >= MAX_CANDIDATES:
            return
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        if _is_link(entry.path):
            continue
        ok, reason, detail = classify_model_dir(entry.path)
        if ok:
            found.append({
                "path": entry.path,
                "name": entry.name,
                "model_type": _read_model_type(entry.path),
                "detail": detail,
            })
            continue
        # 不是模型目录：可能是容器目录（如 snapshots 的上一层），继续往下找
        if reason in ("no_config_json",):
            _scan_tree(entry.path, found, skipped, depth + 1)
        elif reason not in ("not_a_directory", "symlink_or_reparse"):
            skipped.append({"path": entry.path, "reason": reason})


def _hf_cache_roots():
    """HF 缓存可能的位置（按优先级）。只返回真实存在的。"""
    roots = []
    for key in ("HF_HOME", "HUGGINGFACE_HUB_CACHE", "TRANSFORMERS_CACHE"):
        value = os.environ.get(key)
        if value:
            candidate = Path(value)
            roots.append(candidate if "hub" in candidate.name else candidate / "hub")
    home = Path.home()
    roots.append(home / ".cache" / "huggingface" / "hub")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "huggingface" / "hub")
    seen, unique = set(), []
    for root in roots:
        try:
            resolved = str(root.resolve())
        except OSError:
            continue
        if resolved not in seen and Path(resolved).is_dir():
            seen.add(resolved)
            unique.append(Path(resolved))
    return unique


def scan_hf_cache():
    """扫描 HF 缓存里的 snapshots。返回 (found, skipped)。"""
    found, skipped = [], []
    for root in _hf_cache_roots():
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.name.startswith("models--"):
                continue
            if _is_link(entry.path):
                continue
            snapshots = Path(entry.path) / "snapshots"
            if not snapshots.is_dir():
                continue
            try:
                revisions = sorted(os.scandir(snapshots), key=lambda e: e.name)
            except OSError:
                continue
            # 一次下载可能有多个 revision：全部列出，让用户看到实际存在哪几份
            for rev in revisions:
                ok, reason, detail = classify_model_dir(rev.path)
                if ok:
                    found.append({
                        "path": rev.path,
                        "name": entry.name[len("models--"):].replace("--", "/"),
                        "revision": rev.name,
                        "model_type": _read_model_type(rev.path),
                        "source": "hf_cache",
                        "detail": detail,
                    })
                elif reason not in ("no_config_json",):
                    skipped.append({"path": rev.path, "reason": reason})
    return found, skipped


def scan_local_models(models_root=None):
    """扫描本机可用模型。

    返回 ``{"models": [...], "skipped": [...], "roots": [...]}``。

    纪律：
    * 只读，不改任何文件；
    * 识别不了就写进 skipped 并给出原因，不假装找到；
    * 同一路径只出现一次（models_root 与缓存可能重叠）。
    """
    from .model_registry import models_root as default_root

    root = Path(models_root) if models_root else default_root()
    found, skipped = [], []

    if root.is_dir():
        _scan_tree(root, found, skipped)
    for item in found:
        item.setdefault("source", "models_root")

    cache_found, cache_skipped = scan_hf_cache()
    found.extend(cache_found)
    skipped.extend(cache_skipped)

    seen, unique = set(), []
    for item in found:
        try:
            key = str(Path(item["path"]).resolve())
        except OSError:
            key = item["path"]
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)

    roots = [str(root)] + [str(p) for p in _hf_cache_roots()]
    return {
        "schema": "scam.local-models/v1",
        "models": unique,
        "skipped": skipped[:50],
        "roots": roots,
    }
