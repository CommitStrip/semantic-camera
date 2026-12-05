# -*- coding: utf-8 -*-
"""源码安装依赖闭合合同：生产本地模型加载所需依赖必须在
local-model extra 中声明——构建器从开发机收集依赖不能替代声明。

前提锚点：scam/models.py 生产加载路径 import torchvision.transforms；
若该前提移除，本合同应随实际依赖同步修订。
"""
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def _extra_names():
    text = (_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^local-model\s*=\s*\[(.*?)\]', text, re.S | re.M)
    assert match, "pyproject.toml 必须声明 local-model extra"
    return set(re.findall(r'"([^"]+)"', match.group(1)))


def test_torchvision_declared_in_local_model_extra():
    assert "torchvision" in _extra_names(), \
        "local-model 须声明 torchvision（生产加载需要 torchvision.transforms）"


def test_premise_production_load_uses_torchvision():
    models = (_ROOT / "scam" / "models.py").read_text(encoding="utf-8")
    assert "import torchvision.transforms" in models, \
        "前提已变化：生产加载不再使用 torchvision，请同步修订本合同与 extra"


def test_ci_installs_and_imports_local_model_deps():
    ci = (_ROOT / ".github" / "workflows" / "ci.yml") \
        .read_text(encoding="utf-8")
    assert "torchvision" in ci, "CI 须安装 torchvision（CPU 轮）"
    # CI 只有一个 Windows job（Python 3.10/3.12 矩阵），依赖导入自检做一次即覆盖
    # 两个版本；断言改为"至少一处"，避免强行造第二个 job 只为满足计数。
    assert ci.count("torchvision.transforms") >= 1, \
        "CI 须做本地模型依赖导入自检"
