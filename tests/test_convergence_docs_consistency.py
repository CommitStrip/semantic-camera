"""收敛批次守卫：声明的模块必须真实存在；本地设计文档缺失时跳过文档类断言。

设计/计划文档是开发期资料，不随仓库分发（全新 clone 里没有它们）。
因此：

- 文档类断言（存在性、占位符、阶段命名）只在文档确实在本机时才跑，
  否则 pytest.skip 并写明原因——跳过的是「资料不在本机」，不是「代码没做」；
- 模块类断言（`REQUIRED_MODULES`）改为读仓库内这份清单常量，不依赖文档，
  在任何 clone 上都会真跑，删掉/改错文件名会直接失败。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SPECS = REPO / "docs" / "superpowers" / "specs"
DESIGN = SPECS / "2026-10-26-win11-convergence-design.md"
PLAN = SPECS / "2026-10-26-win11-convergence-plan.md"

#: 收敛批次声明的模块清单——本清单就是权威，不再从设计文档里解析。
#: 新增/改名收敛模块时同步这里，否则下面的一致性守卫会失败。
REQUIRED_MODULES = (
    "scam/observation.py",
    "scam/event_store.py",
    "scam/event_projector.py",
    "scam/history_import.py",
    "scam/vus_adapter.py",
    "scam/vus_runtime.py",
    "scam/win11_convergence.py",
    "scam/convergence_detection.py",
    "scam/convergence_evidence.py",
    "scam/convergence_notify.py",
    "scam/understanding_worker.py",
    "scam/enhancement_gate.py",
    "scripts/vendor_vus.py",
    "scripts/stage3_acceptance.py",
    "scripts/baseline_compare.py",
)

#: 收敛阶段的对外命名，模块实现必须按这些阶段可追溯。
REQUIRED_STAGES = ("阶段 0", "阶段 1", "阶段 2", "阶段 3", "阶段 4")

_SKIP_REASON = "本地设计文档未随仓库分发（docs/superpowers/ 为开发期资料）"


def _read_doc(path):
    """读本地设计/计划文档；文件不在本机就跳过（不是失败）。"""
    if not path.is_file():
        pytest.skip(_SKIP_REASON)
    return path.read_text(encoding="utf-8")


# -- 模块守卫：任何 clone 上都真跑 -------------------------------------
def test_required_modules_exist():
    missing = [rel for rel in REQUIRED_MODULES if not (REPO / rel).is_file()]
    assert missing == [], missing


def test_required_module_list_is_not_empty():
    """清单被清空会让上面的守卫变成永远通过的空壳。"""
    assert len(REQUIRED_MODULES) >= 10


def test_convergence_modules_are_importable_packages():
    """模块所在目录必须是有 __init__.py 的包（scam/），避免散落成脚本。"""
    assert (REPO / "scam" / "__init__.py").is_file()
    assert (REPO / "scripts").is_dir()


# -- 文档守卫：文档不在本机则跳过 -------------------------------------
def test_design_and_plan_exist():
    if not (DESIGN.is_file() and PLAN.is_file()):
        pytest.skip(_SKIP_REASON)


def test_no_unfinished_placeholders_in_plan():
    text = _read_doc(PLAN)
    assert "TBD" not in text
    assert "TODO" not in text


def test_plan_does_not_claim_stage3_complete():
    """阶段 3 安装验收未完成，文档不得宣称完成。"""
    text = _read_doc(PLAN)
    if "阶段 3" in text:
        # 允许“待/未/阻塞”，禁止“阶段 3 已完成/通过”这类绝对声明。
        assert not re.search(r"阶段 3[^\n]{0,20}(已完成|已通过)", text)


def test_design_references_real_stage_names():
    text = _read_doc(DESIGN)
    for stage in REQUIRED_STAGES:
        assert stage in text
