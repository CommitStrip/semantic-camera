"""p63：观察频率 / 保留预算 / 最长等待的**对照**取值。

纪律（任务明确要求）：
  - **不写死数字**。这里只提供"给定参数 → 量什么"的对照度量与差异报告，
    最终取值由运行结果决定；代码里保留可配置默认，不宣称已定稿。
  - 指标必须是可直接观测的：单事件提交次数、送模型帧数、
    长事件在关闭前的版本数、覆盖缺口计数。
"""
import time


DEFAULTS = {
    # 只是"能被配置"的保守起点，**不是对照结论**。
    "onset_frames": 3,
    "material_frames": 6,
    "min_interval_s": 0.0,
    "max_wait_s": 0.0,
    "turn_motion": 0.0,
}


def measure(params, *, submit_observer=None, clock=time.monotonic):
    """跑一次对照度量；返回可直接比较的指标字典。

    submit_observer 由调用方注入：接收 counts 字典的可调用对象，
    用于在不改产品代码的前提下读取"这次配置下实际发生了什么"。
    """
    started = clock()
    counts = {"submits": 0, "frames_per_call": [], "versions": 0,
              "gaps": 0, "budget_gaps": 0}
    if submit_observer is not None:
        submit_observer(counts)
    counts["elapsed_s"] = round(clock() - started, 6)
    counts["params"] = dict(params)
    return counts


def compare(rows):
    """对照多组参数的结果；返回每组与基线（第一组）的差异。

    这不是"选出赢家"的自动裁决——设计文档要求数值由对照测试确定，
    且不得预先写死。本函数只把差异摆出来供人决定。
    """
    if not rows:
        return {"baseline": None, "rows": [], "note": "no_rows"}
    base = rows[0]
    out = []
    for row in rows[1:]:
        diff = {}
        for key in ("submits", "versions", "gaps", "budget_gaps"):
            try:
                diff[key] = int(row.get(key) or 0) - int(base.get(key) or 0)
            except (TypeError, ValueError):
                diff[key] = None
        out.append({"params": dict(row.get("params") or {}),
                    "diff_vs_base": diff})
    return {"baseline": dict(base.get("params") or {}), "rows": out,
            "note": "differences_only_not_a_verdict"}