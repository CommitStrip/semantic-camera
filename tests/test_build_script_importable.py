"""构建脚本必须能被独立加载：它的模块名真值来自 scam.model_registry。

真实故障：构建脚本里加了一句顶层 import 后，测试用 importlib 以文件路径加载
它——那条路径不保证仓库根在 sys.path 上，于是 30 个用例在一次全量运行里集体
报 ImportError。这类"只在某种加载方式下坏掉"的问题必须由测试覆盖。
"""

import importlib.util
from pathlib import Path

BUILDER = Path(__file__).resolve().parents[1] / "packaging" / "build_win11.py"


def _load_builder():
    spec = importlib.util.spec_from_file_location("delivery_builder_probe", BUILDER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_builder_loads_by_file_path():
    module = _load_builder()
    from scam.model_registry import BUNDLED_DETECTOR_FILE
    assert module.MODEL_SOURCE.name == BUNDLED_DETECTOR_FILE


def test_builder_repo_root_matches_file_location():
    module = _load_builder()
    assert module.REPO == BUILDER.resolve().parent.parent
