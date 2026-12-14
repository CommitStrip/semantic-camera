"""model_registry.py —— 模型清单与安装位置。

为什么要这个：换模型现在要手改 5 个配置字段、还得猜目录对不对、跑起来才知道行不行。
这里把"有哪些模型、装在哪、怎么装、许可是什么"变成一份声明式清单，
让 pull / use / verify 三个动作有共同的事实来源。

约定：

- 安装根目录可由环境变量 SEMANTIC_CAMERA_MODELS 覆盖，默认在用户数据目录下。
- 每个模型装在 <根>/<名字>/，目录内 .installed.json 记录来源与文件清单。
- 清单里写不清楚的东西（未经实测的精度、速度）一律不写，只写实测过的。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

#: 注册表版本；条目结构变化时递增。
REGISTRY_VERSION = 1

#: 模型种类：理解（看图说话）、关系（L2）、检测（画框）、嵌入（特征）。
KINDS = ("vlm", "relation", "detector", "embedding")


def models_root():
    """安装根目录。环境变量优先，便于把模型放到大盘上。"""
    override = os.environ.get("SEMANTIC_CAMERA_MODELS")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME")
    if base:
        return Path(base) / "semantic-camera" / "models"
    from .platform import app_data_dir
    return Path(app_data_dir()) / "models"


#: 已知模型清单。只收录实测过或正在使用的；未实测的精度不写。
CATALOG = {
    "internvl-1b": {
        "kind": "vlm",
        "title": "InternVL 3.5 1B（本地理解）",
        "hf_repo": "OpenGVLab/InternVL3_5-1B-Instruct",
        "approx_size_mb": 2030,
        "license": "随上游模型卡",
        "requires": ("transformers", "torch", "safetensors", "tokenizers"),
        "note": "本机实测约 2.8 秒/帧，分辨率不影响耗时；CPU 上并行无收益。",
    },
    "relsgg-vits16plus": {
        "kind": "relation",
        "title": "RelateAnything（L2 关系）",
        "hf_repo": "maelic/relsgg-vits16plus",
        "approx_size_mb": 508,
        "license": "AGPL-3.0（上游仓库）",
        "requires": ("torch",),
        "note": "给出两人之间的关系描述；缺目标框时只描述整体关系。",
    },
    "rtmdet-n-person": {
        "kind": "detector",
        "title": "RTMDet-n 人体检测（默认）",
        "hf_repo": "bukuroo/RTMDet-ONNX",
        "hf_file": "rtmdet-n-person.onnx",
        "url": ("https://huggingface.co/bukuroo/RTMDet-ONNX/resolve/main/"
                "rtmdet-n-person.onnx"),
        "sha256": "02c067786c150044fea7ede0e802dd18a1114ee7d776a3125d2d2989b846eb26",
        "approx_size_mb": 4,
        "license": "Apache-2.0",
        "requires": ("onnxruntime",),
        "note": ("真实夜间画面人工真值对照：约 96–105 fps，有人帧漏检 11%、"
                 "空场景误报 2.9%（阈值 0.30）。人贴画面边缘、身体被裁掉一半时"
                 "容易漏检，躺倒跪伏也有漏检——不具备跌倒检测能力。"),
    },
    "rtmdet-m-person": {
        "kind": "detector",
        "title": "RTMDet-m 人体检测（更准、更慢）",
        "hf_repo": "bukuroo/RTMDet-ONNX",
        "hf_file": "rtmdet-m-person.onnx",
        "url": ("https://huggingface.co/bukuroo/RTMDet-ONNX/resolve/main/"
                "rtmdet-m-person.onnx"),
        "sha256": "a97c18335d99de33662cab14f865af7732c38548b264f7083cef9a8e9538d111",
        "approx_size_mb": 105,
        "license": "Apache-2.0",
        "requires": ("onnxruntime",),
        "note": ("同素材对照：漏检 6%、误报 7%，但只有约 2 fps（CPU），"
                 "且误报比 n 版更多；除非算力充裕否则不建议。"),
    },
}

#: 随包分发的检测模型文件（构建脚本、启动预填、安装根补查共用）。
#: 三处各写一个字面量时，改名后互相不一致：包里有模型、预填却按旧名找不到，
#: 用户被要求手填路径。这里只留一处真值。
BUNDLED_DETECTOR = "rtmdet-n-person"
BUNDLED_DETECTOR_FILE = "rtmdet-n-person.onnx"
BUNDLED_DETECTOR_REF = "@bundled/" + BUNDLED_DETECTOR_FILE
MACOS_BACKEND_LAYOUT = ("Contents", "Resources", "backend")


def bundled_detector_path(base):
    """给定发行包根目录，返回随包检测模型的路径（不检查存在性）。"""
    return Path(base) / "models" / BUNDLED_DETECTOR_FILE


def catalog():
    """返回清单副本，避免调用方改到模块常量。"""
    return {name: dict(entry) for name, entry in CATALOG.items()}


class UnknownModel(KeyError):
    """未知模型名。用专用类型，避免与普通字典缺键混淆。"""


def entry(name):
    """按名字取条目；不存在抛 UnknownModel 并给出可选名。"""
    if name not in CATALOG:
        raise UnknownModel("未知模型 %s；可选：%s"
                           % (name, ", ".join(sorted(CATALOG))))
    return dict(CATALOG[name])


def install_dir(name):
    """该模型的安装目录（不保证存在）。内置模型返回仓库内路径。"""
    item = entry(name)
    bundled = item.get("bundled")
    if bundled:
        return Path(bundled)
    return models_root() / name


def model_file(name):
    """该模型的主文件路径；不是单文件模型（如 VLM 目录）返回 None。"""
    item = entry(name)
    if item.get("bundled"):
        return Path(item["bundled"])
    filename = item.get("hf_file")
    if not filename:
        return None
    return install_dir(name) / filename


def is_installed(name):
    """是否可用：单文件模型看该文件；目录模型看目录非空。"""
    item = entry(name)
    single = model_file(name)
    if single is not None:
        return single.is_file()
    target = install_dir(name)
    if not target.is_dir():
        return False
    return any(child.is_file() for child in target.iterdir())


def installed_size_mb(name):
    """已安装体积；未安装返回 0。单文件模型只算那个文件。"""
    single = model_file(name)
    if single is not None:
        return (round(single.stat().st_size / 1048576, 1)
                if single.is_file() else 0)
    target = install_dir(name)
    if not target.exists():
        return 0
    files = [target] if target.is_file() else list(target.rglob("*"))
    total = sum(f.stat().st_size for f in files if f.is_file())
    return round(total / 1048576, 1)


def read_installed(name):
    """读 .installed.json；没有就返回 None（不假装装过）。"""
    marker = install_dir(name) / ".installed.json"
    if not marker.is_file():
        return None
    try:
        return json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_installed(name, payload):
    """写入安装标记（原子替换，避免半截文件）。"""
    target = install_dir(name)
    marker = target / ".installed.json"
    from .platform import write_text_atomic
    write_text_atomic(marker, json.dumps(payload, ensure_ascii=False, indent=2))
    return marker


def missing_requirements(name):
    """返回缺失的 Python 依赖名列表（空列表表示齐全）。"""
    import importlib.util

    item = entry(name)
    missing = []
    for module in item.get("requires") or ():
        try:
            found = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            missing.append(module)
    return missing


def describe(name):
    """一行状态摘要，供 list 使用。"""
    item = entry(name)
    if is_installed(name):
        state = "已安装 %.1f MB" % (installed_size_mb(name),)
    else:
        state = "未安装（约 %s MB）" % (item.get("approx_size_mb", "?"),)
    missing = missing_requirements(name)
    if missing:
        state += " · 缺依赖 " + ",".join(missing)
    return "%-20s %-10s %s" % (name, item["kind"], state)
