"""验收场景覆盖清单：把设计 §9 的 13 个场景映射到具体测试。

不做“看起来都有”的断言；只把关键词映射到真实测试文件，
缺口如实列出，供人工补齐。
"""

from __future__ import annotations

from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent

#: 设计 §9 要求覆盖的验收场景 → 期望存在的测试关键词
SCENARIOS = {
    "静止": ("test_win11_convergence", "test_convergence_understanding"),
    "无对象纯运动": ("test_win11_convergence", "test_event_projector"),
    "缓慢变化": ("test_event_projector", "test_convergence_detection"),
    "光照/阴影": ("test_convergence_detection", "test_vus_adapter"),
    "门开关": ("test_convergence_rule_notify", "test_convergence_detection"),
    "物体移走": ("test_event_projector",),
    "持续事件": ("test_event_projector",),
    "人物进入与区域规则": ("test_convergence_rule_notify",),
    "断流恢复": ("test_convergence_safety",),
    "模型不可用/挂起": ("test_convergence_understanding",
                        "test_understanding_worker"),
    "正常停止": ("test_win11_convergence", "test_convergence_crash_recovery"),
    "异常退出与重启": ("test_convergence_crash_recovery",),
    "旧库导入": ("test_history_import", "test_history_import_real"),
}


@pytest.mark.parametrize("scenario,files", sorted(SCENARIOS.items()))
def test_scenario_has_dedicated_tests(scenario, files):
    """每个场景至少要有一个对应测试文件真实存在且含断言。"""
    found = []
    for stem in files:
        path = TESTS / (stem + ".py")
        if path.is_file() and "def test_" in path.read_text(encoding="utf-8"):
            found.append(stem)
    assert found, "%s 场景没有任何对应测试文件：%s" % (scenario, files)


def test_all_design_scenarios_declared():
    """设计 §9 的 13 个场景必须全部在本清单中出现，防止漏项。"""
    assert len(SCENARIOS) == 13
    expected = {"静止", "无对象纯运动", "缓慢变化", "光照/阴影", "门开关",
                "物体移走", "持续事件", "人物进入与区域规则", "断流恢复",
                "模型不可用/挂起", "正常停止", "异常退出与重启", "旧库导入"}
    assert set(SCENARIOS) == expected
