"""scam —— 语义摄像头 Win11 领域核心与收敛运行时。

产品入口是 ``scam.win11``：默认运行 Win11 收敛主链（VUS 变化观察 → 检测/跟踪 → 事件库/理解/提醒）。

层栈：
  T0 门控（逐帧亚毫秒）→ T1 检测（运动触发，RTMDet）→ 裁决（≤1s，零慢层）
  → T2a 嵌入比对（毫秒级自命名）→ T2b VLM 深理解（仅新异事件）
  → T3 沉淀（习惯化批处理）
"""

from .config import load_venue, validate_venue
from .db import connect, init_schema
from .detector_base import COCO_CLASSES, session_options
from .gate import MotionGate
from .rtmdet_detector import RTMDet
from .track import Tracker
from .verdict import ZoneRuntime, rule_fires
from .zones import Grid

__all__ = [
    "COCO_CLASSES",
    "Grid",
    "MotionGate",
    "RTMDet",
    "Tracker",
    "ZoneRuntime",
    "connect",
    "init_schema",
    "load_venue",
    "rule_fires",
    "session_options",
    "validate_venue",
]
