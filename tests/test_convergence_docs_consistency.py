"""收敛批次守卫：声明的模块必须真实存在。

模块清单常量是权威：新增/改名收敛模块时同步这里，否则一致性守卫会失败。
"""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

#: 收敛批次声明的模块清单——本清单就是权威。
#: 新增/改名收敛模块时同步这里，否则下面的一致性守卫会失败。
REQUIRED_MODULES = (
    "scam/observation.py",
    "scam/event_store.py",
    "scam/event_projector.py",
    "scam/history_import.py",
    "scam/vus_adapter.py",
    "scam/vus_runtime.py",
    "scam/nvr_runtime.py",
    "scam/convergence_detection.py",
    "scam/convergence_evidence.py",
    "scam/convergence_notify.py",
    "scam/understanding_worker.py",
    "scam/enhancement_gate.py",
    "scripts/vendor_vus.py",
    "scripts/baseline_compare.py",
)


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
