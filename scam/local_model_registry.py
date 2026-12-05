"""本地已下载模型的登记簿：把"扫到的"变成"可选的"。

为什么单独一份登记簿，而不是写进 CATALOG
----------------------------------------
``model_registry.CATALOG`` 是**随代码发布**的清单：它有固定的下载来源、
校验哈希、许可信息。用户自己放在本机的模型这三样都没有，混进去会让
"清单里的都能下载校验"这个前提失效。

所以分两处：
* ``CATALOG``：发布清单，只读，随版本走；
* ``本地登记簿``：用户本机的事实，``models_root()/local-models.json``，可写。

两者在"列出可用模型"时合并，来源标记不同（``builtin`` / ``local``）。

纪律
----
* **只登记实际存在的目录**：写入前重新校验一次，不登记幻觉路径；
* **不覆盖已有条目**：同名但路径不同的模型拒绝登记并说明原因，让用户自己
  决定删哪个，而不是悄悄替换；
* 原子写（临时文件 + 替换），崩溃不会留下半个 JSON；
* 注销只改登记簿，**不删模型文件**——删数据必须由用户显式操作。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

#: 登记簿文件名（位于 models_root 下）
REGISTRY_FILENAME = "local-models.json"

#: 登记簿 schema 版本
SCHEMA = "scam.local-model-registry/v1"


def registry_path(models_root):
    return Path(models_root) / REGISTRY_FILENAME


def _read_raw(path):
    if not path.is_file():
        return {"schema": SCHEMA, "models": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": SCHEMA, "models": {}}
    if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
        return {"schema": SCHEMA, "models": {}}
    data.setdefault("schema", SCHEMA)
    return data


def _write_atomic(path, data):
    """临时文件 + os.replace：崩溃不会留下半个 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), delete=False,
        prefix=".local-models-", suffix=".tmp")
    try:
        json.dump(data, handle, ensure_ascii=False, indent=1)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.replace(handle.name, path)
    except BaseException:
        try:
            handle.close()
        finally:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
        raise


def load(models_root):
    """读登记簿；返回 {name: {path, model_type, ...}}。"""
    return dict(_read_raw(registry_path(models_root)).get("models") or {})


def register(models_root, name, path, *, model_type=None, note=None):
    """登记一个本机模型。

    校验：
    * ``name`` 非空；**允许** ``org/model`` 这种 HF 仓库名（扫描结果就是
      这个形态，一刀切禁掉 ``/`` 会让 HF 缓存里的模型全都无法采用）；
      但必须拦真正的路径穿越：``..``、绝对路径、反斜杠、控制字符；
    * ``path`` 是**已存在**且通过模型目录识别的目录；
    * 同名条目若指向别的路径则**拒绝**（不静默覆盖）。

    返回登记后的条目；失败抛 ``ValueError`` 并说明原因。
    """
    from .local_models import classify_model_dir

    text = str(name or "").strip()
    if not text:
        raise ValueError("模型名不能为空")
    # 只拦真正会造成路径穿越或显示错乱的写法：
    #   ..       → 父目录段
    #   \\       → Windows 分隔符（与 / 混用会出现歧义）
    #   :        → 盘符或流名
    #   首尾 /   → 绝对路径
    #   控制字符 → 渲染与日志污染
    if ".." in text or "\\" in text or ":" in text:
        raise ValueError("模型名不能包含 ..、反斜杠或冒号")
    if text.startswith("/") or text.endswith("/"):
        raise ValueError("模型名不能以 / 开头或结尾")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError("模型名包含控制字符")
    if len(text) > 64:
        raise ValueError("模型名过长（最多 64 字符）")

    target = Path(str(path or "")).expanduser()
    ok, reason, detail = classify_model_dir(target)
    if not ok:
        raise ValueError("不是可用的模型目录（%s）：%s" % (reason, target))

    # 没显式给 model_type 时就地读一次（读不到留 None，不猜）
    if model_type is None:
        from .local_models import _read_model_type
        model_type = _read_model_type(target)

    store = _read_raw(registry_path(models_root))
    models = store.get("models") or {}
    existing = models.get(text)
    if isinstance(existing, dict):
        old = str(existing.get("path") or "")
        if old and Path(old).resolve() != target.resolve():
            raise ValueError(
                "同名模型已登记到另一处：%s；请先注销或换个名字" % (old,))
    models[text] = {
        "path": str(target.resolve()),
        "model_type": model_type,
        "note": note,
        "detail": detail,
    }
    store["models"] = models
    _write_atomic(registry_path(models_root), store)
    return dict(models[text])


def unregister(models_root, name):
    """从登记簿移除（**不删模型文件**）。返回被移除的条目或 None。"""
    store = _read_raw(registry_path(models_root))
    models = store.get("models") or {}
    removed = models.pop(str(name), None)
    if removed is None:
        return None
    store["models"] = models
    _write_atomic(registry_path(models_root), store)
    return dict(removed) if isinstance(removed, dict) else {}


def as_catalog_entries(models_root):
    """把登记簿转成与 CATALOG 同形状的条目，供界面合并展示。"""
    out = {}
    for name, item in load(models_root).items():
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        try:
            exists = bool(path) and Path(path).is_dir()
        except OSError:
            exists = False
        out[name] = {
            "kind": "vlm",
            "title": "%s（本机）" % (name,),
            "hf_repo": None,
            "approx_size_mb": None,
            "license": None,
            "requires": (),
            "note": item.get("note"),
            "source": "local",
            "model_path": path,
            "installed": exists,
            "model_type": item.get("model_type"),
        }
    return out
