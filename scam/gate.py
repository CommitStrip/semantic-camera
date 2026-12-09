"""gate.py —— T0 帧差门控（快系统，常驻逐帧）。

移植自 vus 已验证实现（web/core.js MotionGate）：降采样灰度逐像素帧差，
阈值+面积双闸，输出运动框与 motion_ratio；软重置用于成像突变抑制。

纯 Python 实现（P0 可测）；生产如需提速可换 numpy 向量化，行为不变。
"""

MOTION_THRESH = 25          # 帧差阈值（vus 边界实测：25 不触发、26 触发）
MIN_AREA_RATIO = 0.003      # 运动面积门槛（占门控网格比例）


class MotionGate:
    def __init__(self, thresh=MOTION_THRESH, min_area_ratio=MIN_AREA_RATIO):
        self.thresh = thresh
        self.min_area_ratio = min_area_ratio
        self.prev = None
        self.last_ratio = 0.0

    def detect(self, gray, gw, gh):
        """gray: 扁平灰度序列（行优先）；返回运动框列表（降采样坐标系）。

        首帧仅建立基准不触发；motion_ratio 逐帧更新（漂移监控输入）。
        """
        self.last_ratio = 0.0
        if self.prev is None or len(self.prev) != len(gray):
            self.prev = list(gray) if not isinstance(gray, list) else gray[:]
            return []
        cnt = 0
        min_x, max_x = gw, 0
        min_y, max_y = gh, 0
        thresh = self.thresh
        prev = self.prev
        for i in range(len(gray)):
            d = gray[i] - prev[i]
            if d < 0:
                d = -d
            if d > thresh:
                cnt += 1
                x = i % gw
                y = i // gw
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
        self.prev = list(gray)
        self.last_ratio = cnt / gw / gh
        if not cnt or self.last_ratio <= self.min_area_ratio:
            return []
        return [{"x": min_x, "y": min_y, "w": max_x - min_x, "h": max_y - min_y}]

    def reset_background(self, gray=None):
        """软重置（成像突变窗专用）：以当前帧为新背景基准，抑制帧差爆炸。"""
        if gray is not None:
            self.prev = list(gray) if not isinstance(gray, list) else gray[:]
        self.last_ratio = 0.0


# ---- 语义门控：区分"有意义的运动"与"原地抖动/光线变化" ----------
#
# 只用帧差判"有没有动"是不够的：摇晃的树枝、飘动的窗帘、缓慢变亮的天光
# 都会持续产生像素差，全被当成事件会让列表被噪声淹没。
# 而活动的判断**不能靠检测类别**——类别范围窄（只有 person）、误检率高，
# 换成通用模型也只是把问题换个地方。这里改看运动本身的形态：
#
#   1. 位移性：真实活动会让变化区域**整体迁移**（人从门口走到桌边），
#      原地抖动只在小范围来回，质心几乎不动。
#   2. 面积稳定性：真实物体的变化面积平滑增减；噪声/光线会整片跳变。
#   3. 局部性：光线变化通常是**全画面**或大面积的亮度平移，
#      真实活动集中在画面的一小块区域。
#
# 三条都不依赖检测模型，计算量是一次质心累加，可逐帧跑。

#: 质心位移低于此值（格）视为原地抖动，不构成活动。
TRAJECTORY_MIN_SHIFT = 1.2
#: 变化面积占比超过此值视为整片亮度变化（光线），不当作目标活动。
AREA_WHOLE_FRAME = 0.55

# 注意这几个阈值只是**粗筛**：几何判据分不清"树枝在风里晃"和"人在原地
# 转身"——两者质心都近似不动。真正能分清的只有看到画面的一方。
# 所以它们的取法偏**宽松**：宁可多放过去一些，让模型去判；
# 漏掉的真实动作是永远找不回来的，多花的是一次模型调用。


class TrajectoryGate:
    """在帧差结果之上判断运动是否"有意义"。

    给 MotionGate 的输出补一层语义判定：变化区域的**中心是否在迁移**。
    只回答"值得让慢系统看吗"，不判断是什么物体。
    """

    def __init__(self, min_shift=TRAJECTORY_MIN_SHIFT,
                 whole_frame_ratio=AREA_WHOLE_FRAME):
        self.min_shift = float(min_shift)
        self.whole_frame_ratio = float(whole_frame_ratio)
        self._last_center = None
        self._still_streak = 0

    def judge(self, boxes, ratio, gw, gh):
        """返回 (meaningful, reason)。boxes/ratio 来自 MotionGate.detect。

        boxes 为空（没有达到面积闸）→ 不重要；全画面变化 → 视为光线；
        质心连续不动 → 视为原地抖动。其余视为有意义活动。
        """
        if not boxes:
            self._last_center = None
            self._still_streak = 0
            return False, "no_area"
        # 有点动静就先交给模型判：几何判据只拦"连面积闸都没过"和"整片亮度"，
        # 这两类基本不可能是目标活动，拦掉没有风险。
        if ratio >= self.whole_frame_ratio:
            # 整片变化：优先解释为光照/曝光突变，而不是"有东西在动"。
            self._last_center = None
            self._still_streak = 0
            return False, "whole_frame_brightness"
        box = boxes[0]
        cx = float(box.get("x", 0)) + float(box.get("w", 0)) / 2.0
        cy = float(box.get("y", 0)) + float(box.get("h", 0)) / 2.0
        if self._last_center is None:
            self._last_center = (cx, cy)
            self._still_streak = 0
            return True, "first_motion"
        dx = cx - self._last_center[0]
        dy = cy - self._last_center[1]
        shift = (dx * dx + dy * dy) ** 0.5
        self._last_center = (cx, cy)
        if shift >= self.min_shift:
            self._still_streak = 0
            return True, "moving"
        # 位移不足：**不再直接判死**。原地不动可能是人在原地动作（弯腰、蹲下、
        # 摆弄东西），也可能是树枝晃。几何量分不清这两者，交给模型看画面。
        # 这里只标记"需要模型复核"，由上层决定是否真的调用。
        self._still_streak += 1
        return True, "needs_model_verdict"

    def reset(self):
        self._last_center = None
        self._still_streak = 0
