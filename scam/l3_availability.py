"""本地理解模型的能力探测。

发行包为控制体积不随带 transformers / torch（两者合计数百 MB 到数 GB），
因此"本地理解"在发行包里**不可用**。这不是可以靠重试解决的问题。

问题在于：配置界面允许选择本地模型路径，用户选完以后只会看到
一条条 `ModuleNotFoundError` 记在数据库里，界面上就像正常在跑——
核心功能已经全面失效，却没有任何地方说明原因。

因此把"能不能跑"变成启动时就能回答的问题：
- 缺依赖 → 启动即打印明确原因，并让配置界面看到同样的结论；
- 依赖齐全 → 正常返回可用。

只做 `find_spec` 探测，不导入：导入 torch 会拖慢启动数秒。
"""

from __future__ import annotations

import importlib.util

#: 本地理解链路的必需依赖（缺任一即不可用）。
REQUIRED_MODULES = ("transformers", "torch")


def _has_module(name):
    """只查模块是否可定位，不导入——导入 torch 要数秒。"""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def local_understanding_availability():
    """返回 (available, reason)。

    reason 是给人看的一句话，会直接出现在启动日志与配置界面里，
    所以要说清"缺什么"和"该怎么办"，不要只丢一个模块名。
    """
    missing = [name for name in REQUIRED_MODULES if not _has_module(name)]
    if not missing:
        return True, ""
    reason = ("当前发行包未随带本地理解依赖（%s），本地理解不可用；"
              "原因通常是发行包为控制体积未内置这些组件。"
              "请改用云端理解，或改用随带依赖的完整安装包。"
              % ("、".join(missing),))
    return False, reason


def local_understanding_available():
    return local_understanding_availability()[0]
