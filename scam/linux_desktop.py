"""Linux 原生桌面壳（纯 PySide6 QtWidgets 实现）：python -m scam.linux_desktop。

本模块仅使用 PySide6 QtWidgets 构建原生桌面界面，不依赖任何浏览器内核、
嵌入式网页视图、系统托盘或窗口管理器交互协议；QT_QPA_PLATFORM 完全由
运行环境决定，代码内部不做强制覆盖。

本刀范围与实现取舍：
1. 已落壳 + 首页 + 事件页 + 回放页 + 设备页 + 设置页（导航 5 项全部可用；
   左侧导航栏严格保持 5 项，不含高级入口）+ 设置高级子页（第 11 条，非
   导航项）。设备页镜像 pages/devices.js
   （分状态计数行 + 卡片网格 + 详情对话框 + 4 步添加向导 + 关注区域圈选
   编辑器，见第 10 条），设置页镜像 pages/settings.js 六分区
   （understanding/storage/notify/rules/facts/general，storage 与 notify 经
   save_settings 真实读写）。**统一性未宣称：事件页部分详情块展开仍为
   后续刀；整组页面是否「已统一」以待独立验收为准。**
2. 顶栏保留标题、状态胶囊与实时时钟；因尚未接入真实检索后端，
   不放置无功能的假搜索输入框。
3. 所有界面文案均在启动时从 scam/ui/js/copy.js 实时解析，不硬编码中文字面量；
   状态语义严格对齐 scam/ui/js/lib/states.js。
4. 数据面通过 stdlib http.client 访问本机 loopback API，后台线程拉取并通过
   Qt 信号回传主线程刷新，绝不阻塞 UI 事件循环。
5. 回放页播放器优先尝试 PySide6 QMediaPlayer + QVideoWidget 播放后端录像
   Range 端点；若本机多媒体后端不可用（如 QT_QPA_PLATFORM=offscreen、缺少
   QtMultimedia/codec 或播放报错），自动降级为「当前时间点关键帧静帧展示」
   （QLabel + QPixmap，展示当前事件关键帧或录像区间端点帧），并在页内显式
   展示降级说明（取 COPY.playback.noVideoSupport，缺键时使用英文短语），
   绝不假装能播。
6. 解法⑤桌面块（数据来自 loopback 端点 source_playback /
   analyze/source_frame / observations/unattached / coverage/at /
   analyze/runs / analyze/reanalyze）：
   - 事件详情「跳回原片」：recorded 事件列录像区间并提供「在回放中查看」
     （经 MainWindow 注入钩子切回放页，把日期设为事件日并经
     PlaybackPage.focus_second 定位到事件当日秒位）；analyze 运行显示片内
     偏移（COPY.common.seconds）与「定位到源片偏移」按钮——按钮在
     **工作线程**调 GET /api/ui/analyze/source_frame（偏移取事件级
     event_media_offset_s，缺省回退 run 级 media_offset_s 水印），JPEG
     回主线程经 QPixmap 显示在详情区内，成功时附 offset 标注
     （desktop.sourceOffsetNote + 秒值）；「用系统播放器打开源片」
     （desktop.openSource）降为次要动作保留。取帧失败三态如实显示：
     source_missing / source_unreadable 走 desktop.reason*，
     offset_beyond_media 暂无授权键用英文短语（见文末文案缺口登记）；
     未知 reason_kind 不进映射，如实显示原码。
   - 事件详情「未归属对象观察」小节（解法③桌面可见）：按事件相机与
     [t_start, t_last + merge_gap 缓冲] 时间窗调
     GET /api/ui/observations/unattached；有观察逐行列出
     （observed_at · kind · object_ref），列表下追加一行「为什么未归属」
     说明（COPY.desktop.unattachedWhy：对象迟到且当时无开放事件可挂，
     保持未归属，可按时间核对）；空窗如实一行（英文短语，见文案缺口
     登记），查询失败如实显示失败（error.unreadable）而非空白。
   - 事件详情「同源关联」小节（解法②桌面可见）：调
     GET /api/ui/events/<id>/links；有 link 逐行「与事件 {对侧 id}
     同源（静默拆分）」（COPY.desktop.linkedSplit）并附对侧事件状态
     （described a/b 侧基本字段 state/t_start；无授权词条键，如实显示
     原码）；无 link 整节不显示（不造假），查询失败如实显示
     error.unreadable 而非空白。
   - 回放页「某一秒在哪一层」查询：秒数（QSpinBox）+ 查询按钮
     （COPY.desktop.query），按层列出中文层名（COPY.desktop.layer*，
     未知 kind 如实显示原码）与起止。
   - 设置页「文件分析运行」：源片路径输入 → 运行并排列表（每运行两行：
     run_index·config_fingerprint / state·source_state）+ 显式重跑按钮
     （COPY.desktop.reanalyze）。reanalyze 为同步长调用，桌面在**工作线程**
     执行，经 Qt 信号回主线程刷新，绝不阻塞 UI 事件循环。
7. 解法④桌面块「回看补拍」（补读段/回看证据；数据随
   /api/ui/events/<id> 详情 payload 的 reread 块透出，nvr_runtime 慢队列
   回看落账）：
   - 事件详情小节仅当 reread 块存在时显示，无块整节不显示（不造假）；
   - 标题行 desktop.rereadTitle；状态行 status → desktop.rereadStatus*
     四键（completed/partial/failed/skipped）映射，未知 status 如实显示
     原码，status 缺失不伪造状态行；
   - 秒列表 seconds 逐秒展示：saved_evidence 的 second 标记 ✓（已取回）、
     unsaved_seconds 标记 ✗（未取回）；两者都不在的秒不加标记（不猜测）；
     ✓/✗ 为符号标记非文案，取回/未取回的语义说明由
     desktop.rereadUnsavedNote 一行承载（unsaved 非空时显示）；
   - 未确认行优先后端 reread.unconfirmed 原文（与
     desktop.rereadUnconfirmedNote 内容一致），缺失回退词表键；
   - 素材注优先后端 reread.note 原文（与 desktop.rereadRealFootageNote
     内容一致），缺失回退词表键。
8. 解法④桌面延伸「淘汰帧取回账」（事件详情小节；数据来自 loopback
   端点 GET /api/ui/materials/retrieval?event_id=<id>，DesktopApi.
   materials_retrieval）：
   - 两层口径分开成行、并排可见：探测层结论（服务端 isfile 存在性，
     可能乐观）在条目行内（desktop.evictedRetrievable 或
     desktop.evictedUnavailable + unavailable_reason 原码）；取回层结果
     （真值）在「取回此帧」按钮的结果行；desktop.evictedNote 固定注记
     说明探测层只查存在性，以实际取回为准；
   - 计数行 desktop.evictedCount（如实透传 count）；gaps 有则逐原码
     列出（desktop.evictedGaps 前缀 + kind 原码）；条目最多
     EVICTED_SHOW_MAX 行 + desktop.evictedRest 其余计数（有界展示）；
   - 「取回此帧」（desktop.evictedFetch）按钮只给探测层 retrievable
     条目：工作线程调 DesktopApi.source_frame(source.path,
     media_offset_s)，经 evicted_fetch_done 信号（序号防迟到）回主线程
     渲染——成功为缩略 QPixmap + desktop.evictedFetched，失败为
     desktop.evictedUnavailable + 取回层 reason_kind 原码（未知原码
     直显）；字节解不出图如实 error.unreadable。本节无播放器，只有行
     与结果，不给黑播放器/空壳；取回全程在工作线程，不阻塞 UI；
   - 查询失败（ok=False）整节不显示（不造假）；count=0 且无 gaps →
     desktop.evictedEmpty 如实空态。
9. 首页「最近事件」时间线小节（首页第四块卡；数据=首页刷新 worker 调
   DesktopApi.events_page 第一页，截前 RECENT_EVENTS_SHOW_MAX 条 →
   snapshot["recent_events"]，最新在前）：
   - 标题 COPY.home.recentTitle；每行=「MM-DD HH:MM · 相机名 · 文本首
     RECENT_EVENT_TEXT_MAX_CHARS 字」（t_start 经 _parse_timestamp，缺失或
     不可解析时时间位如实留空）；无事件（或 items 全部缺 event_id）显示
     COPY.home.recentEmpty 空态，不造假数据；
   - 行可点（左键）：经 EventsPage.navigate_to_events 注入回调切事件页
     （MainWindow 装配注入 _switch_nav("events") 同构回调，与
     request_open_in_playback 注入点同构），随后 EventsPage.focus_event
     定位 event_list 中该事件行并触发详情联动；未命中按约定选第 0 行；
   - COPY.home.recentMore 为事件页入口授权词条，本刀仅授权入表并以钉值
     测试锁定，首页暂不接动作（不放假按钮）。
10. 设备详情「关注区域」圈选编辑器（ZonesEditorDialog；入口=详情对话框
   「编辑圈选」按钮 desktop.zonesEdit）：
   - 打开即以 GET /api/zones/<cam> 快照为准（DesktopApi.zones_raw 原样返回
     status+payload 供错误原码透出）：grid 决定网格行列（缺省 18×22，同
     server._camera_grid 缺省）；zones 整份载入（severity 等未识别键原样
     保留，提交 payload 除 cells 外其余键原样带回）；runtime/revision 存
     快照；GET 失败（404/网络中断）→ 对话框内如实显示服务器 error 原码、
     不可编辑、不造网格不造数据。
   - 左侧帧+网格覆盖画布（DesktopApi.frame_bytes；无帧/解不出图灰底如实
     标注 devices.readFailed，不造假帧）；格子点/拖切换归属当前选中区域
     （归属切换由对话框模型处理，单测走 dialog._toggle_cell 程序化路径，
     不依赖合成鼠标拖动）；右侧区域列表（选中高亮其 cells，其余区域淡显，
     允许重叠——normalize_zones 不禁止跨区域共享格子）+ 新增（默认 id 唯一
     zone-N，可改名）+ 删除 + 保存/取消（common.save/common.cancel）。
   - 保存经 DesktopApi.save_zones 整份提交 zones（服务器第 45 轮红线：
     zones 键缺失≠清空，客户端整份提交防既有区域及规则被覆盖；
     expected_revision 以快照 revision 透传——当前 server.py
     /api/zones/save 处理器尚未从 body 读取该键，桌面只透传、不声称并发
     保护）。成功且快照 runtime == "restart_required" → 对话框内提示
     settings.restartRequired（保持打开，由用户关闭）；快照
     runtime == "active" → devices.detailSaved 后关闭；400/503 → 显示
     服务器 error 原码、保留未保存编辑不关闭。
11. 设置高级子页（AdvancedPage；入口=设置页底部「分隔线 + 高级 ›」按钮
   objectName=SettingsAdvancedBtn，词条 settings.navAdvanced；主窗栈第 7 页
   index 6，settings 导航保持高亮=子页语义；页内左上「‹ 返回设置」
   desktop.advancedBack 切回 index 5；「刷新」复用 common.refresh 重拉四节）：
   - 运行状态：客户端 uptime（open_page 起算，如实「已运行 X」，
     advanced.kpiUptime + common.durationHM）+ /api/health 要点
     （DesktopApi.health 原样 (status, payload)：count→common.camerasCount、
     runtime.understanding.queued→advanced.kpiQueue、recording 列表长度
     以字段名原样承载（无授权标签词条，copy.js 头注允许高级页出现内部
     字段名），失败优先响应体 error 原码否则 HTTP 状态码、缺键
     「未测」，不造数据）；
   - 处理流程：L1–L4 阶段展示（advanced.stage*），首刀无逐阶段计量
     端点，逐项如实「未测」不造假状态；
   - 模型：DesktopApi.models 原样透传 catalog_view；models 逐行
     「名称 · 状态」（installed 三态：true→capabilityOk、false→
     capabilityMissing、缺失→未测，与 pages/advanced.js 同措辞）；
     503 {"error": "models_unavailable"} 或失败原码展示；空/缺失如实
     advanced.modelsEmpty；
   - 能力清单：DesktopApi.capabilities 原样透传 probe dict（结构以实测
     为准：{schema, items:[{id,title,status,reason,how}], summary:
     {available,requires,unavailable}}）；summary 计数行（缺失以
     common.dash 占位）、items 逐行「标题 · 状态 · 原因 · 办法」（状态
     三键映射 advanced.capability*，未识别状态码直显原码，status 缺失
     「未测」，reason/how 缺失整段跳过），items 空/缺失如实
     common.noData；
   - 各节独立 try/容错显示，一节端点失败不影响其余节；
   - 未做（登记，不实现）：任务记录/操作记录/调试信息/旧版数据节、
     事件调试直达、状态胶囊「运行详情」弹层、Ctrl+Shift+D 快捷键、
     copyDiagnostics/openDataDir 动作。

文案口径：解法⑤桌面文案已由 copy.js 顶层 desktop 段授权（reanalyze /
query / openSource / sourceOffsetNote / layer* / reason* / noCoverage），
界面一律从词表取，不硬编码中文字面量；「运行列表」按钮复用
COPY.common.refresh；未知 kind / 未知 reason_kind 不进映射，如实显示原码
或后端 reason 原文。解法④回看补拍文案已由 copy.js desktop 段授权
（rereadTitle / rereadStatus* 四键 / rereadUnsavedNote /
rereadUnconfirmedNote / rereadRealFootageNote）。解法④⑤延伸批新增授权：
reasonOffsetBeyondMedia（offset_beyond_media 缺因，词表键缺失时回退英文
常量 SOURCE_FRAME_OFFSET_BEYOND_TEXT，仅回退用）、unattachedWhy（未归属
说明行）与淘汰帧取回账 evicted* 十键（evictedTitle / evictedCount /
evictedEmpty / evictedNote / evictedRetrievable / evictedFetch /
evictedFetched / evictedUnavailable / evictedGaps / evictedRest）。
desktop.unattachedTitle / unattachedNone 已授权入表且界面已换用
（EventsPage._t_or 键优先、UNATTACHED_* 英文常量仅回退），锁定这两条
文案的既有对拍断言已同批切换到词表键文本。
解法②桌面延伸新增授权：按段拆问小节 segq* 九键（segqTitle /
segqStatusAnswered / segqStatusSkipped / segqTruncated / segqRest /
segqFrames / segqMetaTotal / segqMetaUnlabeled / segqNote）。status 行
只有 answered 用授权词，error:<ExcKind> / skipped_budget /
skipped_queue_busy / 未知 status 一律直显原码；segqStatusSkipped
授权词用于 meta 行跳过段数部分。
设备详情圈选编辑器新增授权：desktop.zones* 六键（zonesEdit /
zonesAdd / zonesDelete / zonesEmpty / zonesLoadFail / zonesSaveFail，
后两键为前缀、后接服务器原码或 HTTP 状态）；保存/取消复用
common.save/common.cancel，重启生效提示复用 settings.restartRequired，
区域格数复用 devices.zoneCells，无帧注记复用 devices.readFailed，
区域名标签复用 devices.detailName。
设置高级子页新增授权：desktop.advancedBack 一键（「‹」方向符号由界面
拼接，不在词表内）；高级页其余词条全部复用既有词条（advanced.statusTitle /
pipelineTitle / modelsTitle / capabilitiesTitle / stage* / kpiUptime /
kpiQueue / capability* / modelsEmpty、common.refresh / common.notMeasured /
common.dash / common.noData / common.durationHM / common.camerasCount、
settings.navAdvanced），不新增中文标签键。

文案缺口登记（copy.js 尚无对应授权键，界面暂以英文短语承载；补键授权后
方可换词表中文，在此之前绝不硬编码中文）：

| 缺口用途 | 现用英文短语（模块常量） | 建议 copy.js 键 |
|---|---|---|
| analyze 偏移定位取帧按钮 | Locate frame at offset（SOURCE_FRAME_LOCATE_LABEL） | desktop.locateSourceFrame |
| 事件详情同源关联小节标题 | Same-origin links（EVENT_LINKS_TITLE_TEXT） | desktop.linkedTitle |
| desktop.sourceOffsetNote 语义替换（旧措辞「打开后需手动定位到该偏移」已不成立：桌面现按偏移自动取帧定位；暂复用原键作 offset 标注） | 复用 desktop.sourceOffsetNote + common.seconds 组合 | desktop.sourceOffsetLocated |

相机热加载第二片状态词（设计合同钉值中文词，copy.js 冻结暂无授权键；
四态词条已授权入词表（desktop.cameraHot*，copy.js desktop 段）；渲染经
_t 查词表，常量名承载词表键路径
切换测试钉值）：

| 缺口用途 | 现用词（模块常量） | 建议 copy.js 键 |
|---|---|---|
| 设备页/向导 queued 提示 | 热加载中… | desktop.cameraHotQueued（已授权换词表） |
| 设备页 applying 提示 | 正在接入… | desktop.cameraHotApplying（同上） |
| 设备页 active 提示 | 已接入 | desktop.cameraHotActive（同上） |
| 设备页 failed 前缀（后接 ：error 原码） | 接入失败 | desktop.cameraHotFailed（同上） |
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime
import http.client
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import quote, urlencode


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8600
RAIL_WIDTH = 72
TOPBAR_HEIGHT = 56
DETAIL_PANEL_WIDTH = 420
REFRESH_INTERVAL_MS = 3000

NAV_KEYS = ("home", "events", "playback", "devices", "settings")
CATEGORIES = ("object", "vehicle", "animal", "person", "scene")
EVENT_CARD_FIELDS = (
    "event_id",
    "camera_name",
    "camera",
    "state",
    "category",
    "text",
    "t_start",
    "t_last",
)
# 首页「最近事件」小节：行数上限（worker 取 /api/ui/events 第一页后截前 N 条）
# 与单行文本截断字数（「文本首 40 字」）。
RECENT_EVENTS_SHOW_MAX = 8
RECENT_EVENT_TEXT_MAX_CHARS = 40
EVENT_DETAIL_BLOCKS = (
    "analysis",
    "keyframes",
    "recordings",
    "notifications",
    "learning",
)
COVERAGE_SPAN_FIELDS = (
    "start",
    "end",
    "ref_id",
    "available",
    "reason",
    "offset_start_s",
    "offset_end_s",
    "url",
)
CAMERA_WHITELIST_FIELDS = (
    "id",
    "camera",
    "name",
    "named",
    "state",
    "online",
    "enabled",
    "has_frame",
    "frame_at",
    "frame_url",
    "stalled_seconds",
    "last_change_s",
    "today_events",
    "recording",
    "recording_enabled",
    "source_kind",
    "file_mode",
    "capability",
    "detector_unavailable",
    "monitor_only",
    "detector_issue",
    "detector_detail",
)

# 颜色令牌（对齐 scam/ui/assets/tokens.css 深色默认主题）
TONE_COLORS: dict[str, tuple[str, str]] = {
    "ok": ("rgba(61, 186, 111, 0.14)", "#3DBA6F"),
    "warn": ("rgba(229, 165, 10, 0.14)", "#E5A50A"),
    "danger": ("rgba(240, 82, 79, 0.14)", "#F0524F"),
    "info": ("rgba(76, 154, 255, 0.14)", "#4C9AFF"),
    "neutral": ("rgba(138, 146, 156, 0.14)", "#8A929C"),
    "outline": ("transparent", "#A1A7B0"),
}

# 「某一秒在哪一层」覆盖层 kind → COPY.desktop.layer* 词条键（键=kind，
# 值=copy.js 键路径）。未知 kind 不进映射，渲染时如实显示原码。
COVERAGE_LAYER_COPY_KEYS: dict[str, str] = {
    "observe_change": "desktop.layerObserveChange",
    "detect_run": "desktop.layerDetectRun",
    "gated_skip": "desktop.layerGatedSkip",
    "source_frame": "desktop.layerSourceFrame",
    "object_observation": "desktop.layerObjectObservation",
    "material_sent": "desktop.layerMaterialSent",
    "conclusion_referenced": "desktop.layerConclusionReferenced",
}

# 事件详情跳回块不可回放 reason_kind → COPY.desktop.reason* 词条键。
# 未知 reason_kind 不进映射，如实显示后端 reason 原文（缺失时显示原码）。
SOURCE_PLAYBACK_REASON_COPY_KEYS: dict[str, str] = {
    "not_recorded": "desktop.reasonNotRecorded",
    "source_missing": "desktop.reasonSourceMissing",
    "source_replaced": "desktop.reasonSourceReplaced",
    "source_unreadable": "desktop.reasonSourceUnreadable",
}

# analyze 偏移定位取帧失败 reason_kind → COPY.desktop.reason* 词条键。
# offset_beyond_media 已授权 desktop.reasonOffsetBeyondMedia；词表键缺失
# 时回退英文常量 SOURCE_FRAME_OFFSET_BEYOND_TEXT（仅回退用）；
# 未知 reason_kind 不进映射，如实显示原码。
SOURCE_FRAME_REASON_COPY_KEYS: dict[str, str] = {
    "source_missing": "desktop.reasonSourceMissing",
    "source_unreadable": "desktop.reasonSourceUnreadable",
    "offset_beyond_media": "desktop.reasonOffsetBeyondMedia",
}

# 解法④「回看补拍」reread.status → COPY.desktop.rereadStatus* 词条键。
# 未知 status 不进映射，渲染时如实显示原码；status 缺失不画状态行。
REREAD_STATUS_COPY_KEYS: dict[str, str] = {
    "completed": "desktop.rereadStatusCompleted",
    "partial": "desktop.rereadStatusPartial",
    "failed": "desktop.rereadStatusFailed",
    "skipped": "desktop.rereadStatusSkipped",
}

# —— 文案缺口（copy.js 无授权键，英文短语承载；详见模块 docstring 登记表）——
# 「定位到源片偏移」按钮字
SOURCE_FRAME_LOCATE_LABEL = "Locate frame at offset"
# source_frame 失败 reason_kind=offset_beyond_media 的缺因英文短语——
# 已授权 desktop.reasonOffsetBeyondMedia，本常量仅作词表键缺失时回退
# （回退序见 EventsPage._t_or），不再是主用文案。
SOURCE_FRAME_OFFSET_BEYOND_TEXT = "Offset beyond media duration"
# 事件详情「未归属对象观察」小节标题——主用文案已换授权键
# desktop.unattachedTitle（EventsPage._t_or 键优先）；本英文常量仅作词表
# 键缺失时的回退，不再是主用文案。
UNATTACHED_TITLE_TEXT = "Unattached observations"
# 未归属观察空窗如实一行——主用文案已换授权键 desktop.unattachedNone；
# 本英文常量仅作回退（同上）。
UNATTACHED_NONE_TEXT = "No unattached observations in this window"
# 事件详情「同源关联」小节标题（解法②；文案缺口登记见模块 docstring）
EVENT_LINKS_TITLE_TEXT = "Same-origin links"

# —— 相机热加载第二片状态词（copy.js 冻结暂无授权键；设计合同钉值，
# 模块常量承载；补键授权后换词表，登记见模块 docstring 文案缺口表）——
# 行 runtime_status → 设备页卡片状态行文案；failed 接 runtime_error 原码。
CAMERA_HOT_STATUS_QUEUED_KEY = "desktop.cameraHotQueued"
CAMERA_HOT_STATUS_APPLYING_KEY = "desktop.cameraHotApplying"
CAMERA_HOT_STATUS_ACTIVE_KEY = "desktop.cameraHotActive"
CAMERA_HOT_STATUS_FAILED_KEY = "desktop.cameraHotFailed"

# 事件窗右端的 merge_gap 缓冲（秒）：对齐 event_projector 归并窗默认值，
# 覆盖闭合后缓冲尾内仍未归属的迟到观察。
UNATTACHED_WINDOW_PAD_S = 10.0

# 源帧 QPixmap 显示最大宽度（详情面板 420 - 左右边距 32）。
SOURCE_FRAME_MAX_WIDTH = 388

# 「淘汰帧取回账」条目展示上限：最多 8 行 + 「其余 N 条」计数行（有界）。
EVICTED_SHOW_MAX = 8

# 「按段拆问」条目展示上限：最多 6 行 + 「其余 N 条」计数行（有界）。
SEGQ_SHOW_MAX = 6

# 「淘汰帧取回账」取回结果缩略 QPixmap 最大宽度。
EVICTED_THUMB_MAX_WIDTH = 160


# ------------------------------------------------------------------ copy.js 解析


def _default_copy_js_path() -> Path:
    return Path(__file__).resolve().parent / "ui" / "js" / "copy.js"


class _JsObjectParser:
    """将 JS 对象字面量（允许注释、单/双引号、转义、裸键、尾逗号）解析为 dict。"""

    def __init__(self, text: str, pos: int = 0) -> None:
        self.text = text
        self.pos = pos
        self.length = len(text)

    def _skip_ws_and_comments(self) -> None:
        while self.pos < self.length:
            ch = self.text[self.pos]
            if ch in " \t\r\n":
                self.pos += 1
            elif ch == "/" and self.pos + 1 < self.length:
                nxt = self.text[self.pos + 1]
                if nxt == "/":
                    nl = self.text.find("\n", self.pos + 2)
                    self.pos = self.length if nl == -1 else nl + 1
                elif nxt == "*":
                    end = self.text.find("*/", self.pos + 2)
                    if end == -1:
                        raise ValueError("Unterminated block comment in copy.js")
                    self.pos = end + 2
                else:
                    break
            else:
                break

    def _parse_string(self) -> str:
        quote_ch = self.text[self.pos]
        self.pos += 1
        chars: list[str] = []
        while self.pos < self.length:
            ch = self.text[self.pos]
            self.pos += 1
            if ch == "\\":
                if self.pos >= self.length:
                    raise ValueError("Unterminated escape sequence in copy.js")
                esc = self.text[self.pos]
                self.pos += 1
                if esc == "n":
                    chars.append("\n")
                elif esc == "r":
                    chars.append("\r")
                elif esc == "t":
                    chars.append("\t")
                elif esc in ("'", '"', "\\"):
                    chars.append(esc)
                elif esc == "u" and self.pos + 4 <= self.length:
                    hex_digits = self.text[self.pos : self.pos + 4]
                    chars.append(chr(int(hex_digits, 16)))
                    self.pos += 4
                else:
                    chars.append(esc)
            elif ch == quote_ch:
                return "".join(chars)
            else:
                chars.append(ch)
        raise ValueError("Unterminated string literal in copy.js")

    def _parse_key(self) -> str:
        self._skip_ws_and_comments()
        if self.pos >= self.length:
            raise ValueError("Unexpected EOF while parsing key")
        ch = self.text[self.pos]
        if ch in ("'", '"'):
            return self._parse_string()
        match = re.match(r"[A-Za-z0-9_$]+", self.text[self.pos :])
        if not match:
            raise ValueError(f"Invalid object key at pos {self.pos}")
        self.pos += len(match.group(0))
        return match.group(0)

    def _parse_number_or_literal(self) -> Any:
        match = re.match(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", self.text[self.pos :])
        if match:
            raw = match.group(0)
            self.pos += len(raw)
            return float(raw) if "." in raw else int(raw)
        for token, val in (("true", True), ("false", False), ("null", None)):
            if self.text.startswith(token, self.pos):
                self.pos += len(token)
                return val
        raise ValueError(f"Unsupported value at pos {self.pos}")

    def parse_value(self) -> Any:
        self._skip_ws_and_comments()
        if self.pos >= self.length:
            raise ValueError("Unexpected EOF while parsing value")
        ch = self.text[self.pos]
        if ch == "{":
            return self.parse_object()
        if ch in ("'", '"'):
            parts = [self._parse_string()]
            while True:
                saved = self.pos
                self._skip_ws_and_comments()
                if self.pos < self.length and self.text[self.pos] == "+":
                    self.pos += 1
                    self._skip_ws_and_comments()
                    if self.pos < self.length and self.text[self.pos] in ("'", '"'):
                        parts.append(self._parse_string())
                        continue
                self.pos = saved
                break
            return "".join(parts)
        return self._parse_number_or_literal()

    def parse_object(self) -> dict[str, Any]:
        self._skip_ws_and_comments()
        if self.pos >= self.length or self.text[self.pos] != "{":
            raise ValueError(f"Expected '{{' at pos {self.pos}")
        self.pos += 1
        result: dict[str, Any] = {}
        while True:
            self._skip_ws_and_comments()
            if self.pos >= self.length:
                raise ValueError("Unterminated object literal in copy.js")
            if self.text[self.pos] == "}":
                self.pos += 1
                return result
            key = self._parse_key()
            self._skip_ws_and_comments()
            if self.pos >= self.length or self.text[self.pos] != ":":
                raise ValueError(f"Expected ':' after key {key!r} at pos {self.pos}")
            self.pos += 1
            value = self.parse_value()
            result[key] = value
            self._skip_ws_and_comments()
            if self.pos < self.length and self.text[self.pos] == ",":
                self.pos += 1


def _load_copy(js_path: str | Path | None = None) -> dict[str, Any]:
    """解析 scam/ui/js/copy.js 中的 ``COPY = {...}`` 对象字面量为嵌套字典。"""
    target = Path(js_path) if js_path is not None else _default_copy_js_path()
    text = target.read_text(encoding="utf-8")
    marker = re.search(r"\bCOPY\s*=\s*\{", text)
    if not marker:
        raise ValueError(f"COPY object not found in {target}")
    brace_pos = text.index("{", marker.start())
    parser = _JsObjectParser(text, brace_pos)
    return parser.parse_object()


def _flatten_copy(node: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in node.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            flat.update(_flatten_copy(value, path))
        else:
            flat[path] = value
    return flat


def _copy_t(
    copy_dict: dict[str, Any],
    path: str,
    vars_dict: dict[str, Any] | None = None,
) -> str:
    node: Any = copy_dict
    for part in str(path).split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            node = None
            break
    if not isinstance(node, str):
        return str(path)
    if not vars_dict:
        return node

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return str(vars_dict[key]) if key in vars_dict else match.group(0)

    return re.sub(r"\{(\w+)\}", _replace, node)


# ------------------------------------------------------------------ 状态语义


class States:
    """对齐 scam/ui/js/lib/states.js 的 Python 状态映射器。"""

    EVENT_STATES: dict[str, dict[str, Any]] = {
        "analyzing": {"label": "state.event.analyzing", "tone": "info", "spin": True},
        "queued": {"label": "state.event.queued", "tone": "info"},
        "described": {"label": None, "tone": None},
        "no_finding": {"label": "state.event.noFinding", "tone": "neutral"},
        "partial": {"label": "state.event.partial", "tone": "neutral"},
        "retry": {"label": "state.event.retry", "tone": "warn"},
        "failed": {"label": "state.event.failed", "tone": "danger"},
        "disabled": {"label": "state.event.disabled", "tone": "neutral"},
        "no_evidence": {"label": "state.event.noEvidence", "tone": "neutral"},
        "pending": {"label": "state.event.pending", "tone": "warn"},
        "confirmed": {"label": "state.event.confirmed", "tone": "ok"},
        "delivered": {"label": "state.event.delivered", "tone": "outline"},
        "unknown": {"label": "state.event.unknown", "tone": "neutral"},
    }

    CAMERA_STATES: dict[str, dict[str, Any]] = {
        "online": {"tone": "ok", "label": "state.camera.online"},
        "stalled": {"tone": "warn", "label": "state.camera.stalled"},
        "offline": {"tone": "danger", "label": "state.camera.offline"},
        "disabled": {"tone": "neutral", "label": "state.camera.disabled"},
        "detector_unavailable": {
            "tone": "warn",
            "label": "state.camera.detectorUnavailable",
        },
    }

    APP_STATES: dict[str, dict[str, Any]] = {
        "starting": {"tone": "info", "label": "state.app.starting"},
        "disconnected": {"tone": "warn", "label": "state.app.reconnecting"},
        "down": {"tone": "danger", "label": "state.app.serviceDown"},
        "stale": {"tone": "warn", "label": "state.app.allNormal"},
        "disk_full": {"tone": "danger", "label": "state.app.diskFull"},
        "restart_required": {"tone": "neutral", "label": "state.app.allNormal"},
        "unconfigured": {"tone": "neutral", "label": "state.app.allNormal"},
        "paused": {"tone": "neutral", "label": "state.app.paused"},
        "detector_degraded": {"tone": "warn", "label": "state.app.detectorDegraded"},
        "partial": {"tone": "warn", "label": "state.app.onlineCount"},
        "ok": {"tone": "ok", "label": "state.app.allNormal"},
    }

    def __init__(self, copy_dict: dict[str, Any] | None = None) -> None:
        self.copy = copy_dict if copy_dict is not None else _load_copy()

    @staticmethod
    def _first_description(row: dict[str, Any]) -> str | None:
        for field in ("text", "description"):
            val = row.get(field)
            if isinstance(val, str) and val.strip():
                return val
        descriptions = row.get("descriptions")
        if isinstance(descriptions, list) and descriptions:
            latest = descriptions[-1]
            if isinstance(latest, dict):
                val = latest.get("text")
                if isinstance(val, str) and val.strip():
                    return val
        return None

    @classmethod
    def event_status_of(cls, state: Any, delivered: bool | None = None) -> str:
        """后端事件行或 (state, delivered) → 显示用状态键。"""
        if isinstance(state, dict):
            row = state
            understanding = row.get("understanding")
            u_dict = understanding if isinstance(understanding, dict) else {}
            text = cls._first_description(row)
            pending = (
                row.get("pending") is True
                or row.get("notification_state") == "pending"
            )
            confirmed = (
                row.get("confirmed") is True
                or row.get("notification_state") == "confirmed"
            )
            if pending:
                return "pending"
            if confirmed:
                return "confirmed"
            if text:
                return "described"
            if row.get("state") == "open":
                return "queued" if row.get("queued") is True else "analyzing"
            u_state = str(u_dict.get("state") or "")
            reason = str(u_dict.get("reason") or "")
            if u_state == "described":
                return "described"
            if row.get("disabled") is True:
                return "disabled"
            if reason == "skip" or reason.startswith("skip") or reason == "partial":
                return "partial"
            if reason in ("failed", "throttled", "dropped", "provider_unavailable"):
                return "failed"
            if u_state == "not_described":
                return "failed"
            if u_state == "not_requested":
                return "disabled"
            if (
                row.get("evidence_state") == "metadata_only"
                and row.get("has_frame") is False
            ):
                return "no_evidence"
            if understanding == "not_requested":
                return "disabled"
            if understanding == "described":
                return "described"
            if delivered is True:
                return "delivered"
            return "unknown"

        raw = str(state or "").strip()
        if raw == "pending":
            return "pending"
        if raw == "confirmed":
            return "confirmed"
        if raw == "open":
            return "analyzing"
        if raw == "queued":
            return "queued"
        if raw == "described":
            return "described"
        if raw in ("failed", "throttled", "dropped", "provider_unavailable"):
            return "failed"
        if raw in ("partial", "skip") or raw.startswith("skip"):
            return "partial"
        if raw in ("disabled", "not_requested"):
            return "disabled"
        if raw == "no_evidence":
            return "no_evidence"
        if raw == "no_finding":
            return "no_finding"
        if raw == "retry":
            return "retry"
        if delivered is True:
            return "delivered"
        return "unknown"

    @staticmethod
    def camera_status_of(row: dict[str, Any] | None) -> str:
        """后端摄像头运行态行 → 显示用状态键（对齐 states.js cameraStatusOf）。"""
        if not row:
            return "offline"
        if row.get("enabled") is False:
            return "disabled"
        raw = str(row.get("state") or "")
        if raw == "disabled":
            return "disabled"
        if raw == "detector_unavailable":
            return "detector_unavailable"
        if raw == "online" and row.get("online") is False:
            return "stalled"
        if raw == "online" or row.get("online") is True:
            return "online"
        if raw in ("connecting", "connecting_but_no_frame", "degraded", "stalled"):
            return "stalled"
        if raw in ("offline", "stopped"):
            return "offline"
        return "online" if row.get("online") is True else "offline"

    def status_pill(
        self,
        kind: str,
        key: str,
        vars_dict: dict[str, Any] | None = None,
    ) -> tuple[str, str, str]:
        """返回 ``(bg, fg, text)`` 三元组；未知 key 显式落入「状态未知」分支。"""
        table: dict[str, dict[str, Any]] | None
        if kind == "event":
            table = self.EVENT_STATES
        elif kind == "camera":
            table = self.CAMERA_STATES
        elif kind == "app":
            table = self.APP_STATES
        else:
            table = None

        entry = table.get(key) if table is not None else None
        if entry is None:
            bg, fg = TONE_COLORS["neutral"]
            return bg, fg, _copy_t(self.copy, "state.event.unknown")

        tone = entry.get("tone") or "neutral"
        bg, fg = TONE_COLORS.get(tone, TONE_COLORS["neutral"])
        label_path = entry.get("label")
        text = _copy_t(self.copy, label_path, vars_dict) if label_path else ""
        return bg, fg, text


# ------------------------------------------------------------------ Loopback API


Requester = Callable[[str, str], tuple[int, bytes]]
Poster = Callable[[str, str, dict[str, Any]], tuple[int, bytes]]


class DesktopApi:
    """本机 loopback HTTP 客户端（stdlib http.client，支持注入 requester 单测）。"""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        timeout: float = 3.0,
        requester: Requester | None = None,
        poster: Poster | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self._requester = requester
        self._poster = poster

    def _request(self, method: str, path: str) -> tuple[int, bytes]:
        if self._requester is not None:
            return self._requester(method, path)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(method, path)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def _get_json(self, path: str) -> tuple[int, Any]:
        try:
            status, body = self._request("GET", path)
        except Exception:  # noqa: BLE001
            return 0, None
        if not body:
            return status, None
        try:
            return status, json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return status, None

    def _post_json(
        self, path: str, payload: dict[str, Any]
    ) -> tuple[int, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if self._poster is not None:
            try:
                status, raw = self._poster(path, body, payload)
            except Exception:  # noqa: BLE001
                return 0, None
        else:
            conn = http.client.HTTPConnection(
                self.host, self.port, timeout=self.timeout
            )
            try:
                conn.request(
                    "POST",
                    path,
                    body=body,
                    headers={"Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                status, raw = resp.status, resp.read()
            finally:
                conn.close()
        if not raw:
            return status, None
        try:
            return status, json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return status, None

    def ready(self) -> dict[str, Any]:
        """探测 /api/ready，映射为三态：ready / starting / unavailable。"""
        status, data = self._get_json("/api/ready")
        if status == 0 or not isinstance(data, dict):
            return {
                "status": "unavailable",
                "ready": False,
                "starting": False,
                "database": False,
                "runtime": False,
                "stage": None,
            }
        if status == 200 and data.get("ready") is True:
            return {
                "status": "ready",
                "ready": True,
                "starting": False,
                "database": bool(data.get("database", True)),
                "runtime": bool(data.get("runtime", True)),
                "stage": data.get("stage"),
            }
        if data.get("starting") is True or data.get("ready") is False:
            return {
                "status": "starting",
                "ready": False,
                "starting": True,
                "database": bool(data.get("database", False)),
                "runtime": bool(data.get("runtime", False)),
                "stage": data.get("stage"),
            }
        return {
            "status": "unavailable",
            "ready": False,
            "starting": False,
            "database": False,
            "runtime": False,
            "stage": None,
        }

    def cameras(self) -> list[dict[str, Any]]:
        """获取 /api/ui/cameras，并过滤为界面所需白名单字段子集。"""
        status, data = self._get_json("/api/ui/cameras")
        if status != 200:
            return []
        if isinstance(data, list):
            raw_rows = data
        elif isinstance(data, dict) and isinstance(data.get("cameras"), list):
            raw_rows = data["cameras"]
        else:
            return []
        result: list[dict[str, Any]] = []
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            item = {k: row[k] for k in CAMERA_WHITELIST_FIELDS if k in row}
            if "id" not in item and "camera" in item:
                item["id"] = item["camera"]
            result.append(item)
        return result

    def today_summary(self) -> dict[str, Any]:
        """获取 /api/summary/today，规范化 by_hour(24) 与 by_category(五分类)。"""
        empty = {
            "available": False,
            "day": None,
            "total": None,
            "pending": None,
            "online": None,
            "camera_total": None,
            "by_hour": None,
            "by_category": None,
            "compare": None,
            "events": [],
            "attention": [],
        }
        status, data = self._get_json("/api/summary/today")
        if status != 200 or not isinstance(data, dict):
            return empty
        available = data.get("available") is True
        raw_hours = data.get("by_hour")
        if isinstance(raw_hours, list):
            by_hour: list[int] | None = [
                int(raw_hours[i]) if i < len(raw_hours) and raw_hours[i] is not None else 0
                for i in range(24)
            ]
        else:
            by_hour = None

        raw_cats = data.get("by_category")
        if isinstance(raw_cats, dict):
            by_category: dict[str, int] | None = {
                cat: int(raw_cats.get(cat) or 0) for cat in CATEGORIES
            }
        else:
            by_category = None

        return {
            "available": available,
            "day": data.get("day"),
            "total": data.get("total"),
            "pending": data.get("pending"),
            "online": data.get("online"),
            "camera_total": data.get("camera_total"),
            "by_hour": by_hour,
            "by_category": by_category,
            "compare": data.get("compare"),
            "events": data.get("events") if isinstance(data.get("events"), list) else [],
            "attention": (
                data.get("attention") if isinstance(data.get("attention"), list) else []
            ),
        }

    def attention(self, limit: int | None = None) -> list[dict[str, Any]]:
        """获取 /api/ui/attention 需要关注的事件列表。

        limit 为服务器既有 query 参数的纯透传（服务器接受 1..20）；缺省
        不带 query（服务器默认 3），首页刷新 worker 显式传 20 供顶栏铃铛
        计数与首页卡共用一次拉取。
        """
        path = (
            "/api/ui/attention?limit=%d" % max(1, min(int(limit), 20))
            if limit is not None
            else "/api/ui/attention"
        )
        status, data = self._get_json(path)
        if status != 200:
            return []
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
        if isinstance(data, dict):
            for key in ("items", "events", "attention"):
                val = data.get(key)
                if isinstance(val, list):
                    return [r for r in val if isinstance(r, dict)]
        return []

    def frame_bytes(self, cam: str) -> bytes | None:
        """获取 /api/frame/<cam> 原始图像字节；失败返回 None。"""
        if not cam:
            return None
        path = f"/api/frame/{quote(str(cam), safe='')}?w=640"
        try:
            status, body = self._request("GET", path)
        except Exception:  # noqa: BLE001
            return None
        if status != 200 or not body:
            return None
        return body

    @staticmethod
    def _normalize_event_card(row: dict[str, Any]) -> dict[str, Any]:
        """仅消费行渲染与详情查询所需子集：event_id/camera_name/camera/
        state/category/text/t_start/t_last（camera 与 t_last 供「未归属对象
        观察」小节按事件相机与事件窗查询）。"""
        event_id = row.get("event_id") if "event_id" in row else row.get("id")
        camera_name = (
            row.get("camera_name") if "camera_name" in row else row.get("camera")
        )
        camera = row.get("camera") if "camera" in row else row.get("camera_id")
        if "state" in row and row["state"] is not None:
            state: Any = row["state"]
        elif any(
            k in row
            for k in ("pending", "confirmed", "notification_state", "understanding")
        ):
            state = States.event_status_of(row)
        else:
            state = None
        category = row.get("category")
        text = row.get("text") if "text" in row else States._first_description(row)
        t_start = row.get("t_start") if "t_start" in row else row.get("started_at")
        t_last = row.get("t_last")
        return {
            "event_id": event_id,
            "camera_name": camera_name,
            "camera": camera,
            "state": state,
            "category": category,
            "text": text,
            "t_start": t_start,
            "t_last": t_last,
        }

    def events_page(
        self,
        cursor: str | None = None,
        camera: str | None = None,
        category: str | None = None,
        state: str | None = None,
        day: str | None = None,
    ) -> dict[str, Any]:
        """获取 /api/ui/events 游标分页数据，返回 {items: [...], next_cursor}。"""
        params: list[tuple[str, str]] = []
        if cursor is not None and str(cursor) != "":
            params.append(("cursor", str(cursor)))
        if camera is not None and str(camera) != "":
            params.append(("camera", str(camera)))
        if category is not None and str(category) != "":
            params.append(("category", str(category)))
        if state is not None and str(state) != "":
            params.append(("state", str(state)))
        if day is not None and str(day) != "":
            params.append(("day", str(day)))
        path = f"/api/ui/events?{urlencode(params)}" if params else "/api/ui/events"
        status, data = self._get_json(path)
        if status != 200 or not isinstance(data, dict):
            return {"items": [], "next_cursor": None}
        # /api/ui/events 合同键是 events（ui_api.event_page）；items 为容错回退。
        raw_items = data.get("events")
        if not isinstance(raw_items, list):
            raw_items = data.get("items")
        items = (
            [self._normalize_event_card(r) for r in raw_items if isinstance(r, dict)]
            if isinstance(raw_items, list)
            else []
        )
        raw_cursor = data.get("next_cursor")
        next_cursor = (
            str(raw_cursor) if raw_cursor is not None and str(raw_cursor) != "" else None
        )
        return {"items": items, "next_cursor": next_cursor}

    def event_detail(self, event_id: str) -> dict[str, Any]:
        """获取 /api/ui/events/<id>，仅保留实际存在的五信息块子集，不编造缺键。"""
        if not event_id:
            return {}
        path = f"/api/ui/events/{quote(str(event_id), safe='')}"
        status, data = self._get_json(path)
        if status != 200 or not isinstance(data, dict):
            return {}
        subset = {
            k: data[k]
            for k in EVENT_DETAIL_BLOCKS
            if k in data and data[k] is not None
        }
        # 解法④：reread 块随详情透传（dict 才收；缺键/非 dict 不伪造，
        # 由 _render_reread 按「无块整节隐藏」处理）。
        reread = data.get("reread")
        if isinstance(reread, dict):
            subset["reread"] = reread
        # 解法②延伸：按段拆问块随详情透传（list 才收；缺键/非 list 不伪造，
        # 条目剔除与展示由 _render_segment_questions 处理）；meta 计数 dict
        # 同批透传（缺键/非 dict 不带）。
        segq = data.get("segment_questions")
        if isinstance(segq, list):
            subset["segment_questions"] = segq
        segq_meta = data.get("segment_questions_meta")
        if isinstance(segq_meta, dict):
            subset["segment_questions_meta"] = segq_meta
        return subset

    def event_links(self, event_id: str) -> dict[str, Any]:
        """GET /api/ui/events/<id>/links（解法②：同源关联最小查询面）。

        返回 {"ok": bool, "links": [row...], "described": [row...]}；
        ok=True 时 links 仅保留含 a_event_id/b_event_id 的 dict 行，
        described 仅保留 dict 行；查询失败（网络/非 200，含事件不存在
        404）→ ok=False，调用方如实显示失败而非空白。
        """
        fail: dict[str, Any] = {"ok": False, "links": [], "described": []}
        if not event_id:
            return fail
        path = f"/api/ui/events/{quote(str(event_id), safe='')}/links"
        status, data = self._get_json(path)
        if status != 200 or not isinstance(data, dict):
            return fail
        raw_links = data.get("links")
        links = (
            [
                r
                for r in raw_links
                if isinstance(r, dict)
                and r.get("a_event_id")
                and r.get("b_event_id")
            ]
            if isinstance(raw_links, list)
            else []
        )
        raw_described = data.get("described")
        described = (
            [r for r in raw_described if isinstance(r, dict)]
            if isinstance(raw_described, list)
            else []
        )
        return {"ok": True, "links": links, "described": described}

    def create_camera(self, payload: dict[str, Any]) -> tuple[int, Any]:
        return self._post_json("/api/ui/cameras/create", payload)

    def update_camera(self, payload: dict[str, Any]) -> tuple[int, Any]:
        return self._post_json("/api/ui/cameras/update", payload)

    def delete_camera(self, camera_id: str) -> tuple[int, Any]:
        return self._post_json("/api/ui/cameras/delete", {"id": camera_id})

    def probe_camera(self, payload: dict[str, Any]) -> tuple[int, Any]:
        return self._post_json("/api/ui/cameras/test", payload)

    def zones(self, camera_id: str) -> dict[str, Any] | None:
        """获取 /api/zones/<cam> 圈选配置；读不到如实返回 None。"""
        if not camera_id:
            return None
        path = f"/api/zones/{quote(str(camera_id), safe='')}"
        status, data = self._get_json(path)
        return data if status == 200 and isinstance(data, dict) else None

    def zones_raw(self, camera_id: str) -> tuple[int, Any]:
        """GET /api/zones/<cam> 原样返回 (status, payload)，供圈选编辑器读取。

        与 zones() 的差别：失败时把 HTTP 状态码与响应体（含
        {"error": 原码}，未知相机 404 → "camera not found"）交给调用方如实
        展示，不吞成 None；网络异常 → (0, None)。
        """
        if not camera_id:
            return 0, None
        path = f"/api/zones/{quote(str(camera_id), safe='')}"
        return self._get_json(path)

    def feedback(
        self,
        event_id: str,
        *,
        misreport: bool | None = None,
        display_name: str | None = None,
        request_id: str | None = None,
    ) -> tuple[int, Any]:
        """POST /api/v2/events/feedback 纯透传（understanding 写路径）。

        body 仅携带非 None 字段。合同：200 {"ok": true, "status":
        "recorded"|"idempotent", ...}；404 event_not_found；409
        request_id_conflict；400 invalid_event_id/invalid_feedback/
        invalid_request_id；503 feedback_unavailable。收敛链写新库并驱动
        误报学习，事件不在新库由服务器落回旧库。display_name 桌面暂无
        显示位，本客户端不主动使用（透传能力保留）。
        """
        body: dict[str, Any] = {"event_id": str(event_id)}
        if misreport is not None:
            body["misreport"] = bool(misreport)
        if display_name is not None:
            body["display_name"] = str(display_name)
        if request_id is not None:
            body["request_id"] = str(request_id)
        return self._post_json("/api/v2/events/feedback", body)

    def save_zones(
        self,
        camera_id: str,
        zones: list[dict[str, Any]],
        expected_revision: int | None = None,
    ) -> tuple[int, Any]:
        """POST /api/zones/save 整份透传 zones 列表（服务器第 45 轮红线）。

        zones 键缺失≠清空：客户端必须整份提交（含未改动区域与 severity 等
        未识别字段），否则既有区域及其规则被覆盖——列表内容由调用方保证
        完整，本方法不裁剪不合并。expected_revision 非 None 时原样加入
        body 透传；注：当前 server.py 的 /api/zones/save 处理器尚未从 body
        读取该键（state.save_zones 支持乐观锁但 HTTP 层未接线），本客户端
        只透传，不声称并发保护。成功 200 {"ok": true, ...result}；
        400 {"error": 原码}；503 {"error": "db_unavailable"}。
        """
        body: dict[str, Any] = {"camera": camera_id, "zones": zones}
        if expected_revision is not None:
            body["expected_revision"] = expected_revision
        return self._post_json("/api/zones/save", body)

    def settings_view(self) -> dict[str, Any]:
        """获取 /api/ui/settings 只读视图；读不到如实返回空 dict。"""
        status, data = self._get_json("/api/ui/settings")
        return data if status == 200 and isinstance(data, dict) else {}

    def save_settings(self, payload: dict[str, Any]) -> tuple[int, Any]:
        return self._post_json("/api/ui/settings", payload)

    def storage_usage(self) -> dict[str, Any]:
        """获取 /api/storage/usage（运行时缓存快照；未接线时 cache_pending）。"""
        status, data = self._get_json("/api/storage/usage")
        return data if status == 200 and isinstance(data, dict) else {}

    def rules_view(self) -> dict[str, Any]:
        """获取 /api/ui/rules 提醒规则视图；读不到如实返回空 dict。"""
        status, data = self._get_json("/api/ui/rules")
        return data if status == 200 and isinstance(data, dict) else {}

    def venue_facts(self) -> dict[str, Any]:
        """获取 /api/venue/facts 场所常识；读不到如实返回空 dict。"""
        status, data = self._get_json("/api/venue/facts")
        return data if status == 200 and isinstance(data, dict) else {}

    def open_data_dir(self) -> tuple[int, Any]:
        return self._post_json("/api/ui/open-data-dir", {})

    def save_rule(self, body: dict[str, Any]) -> tuple[int, Any]:
        return self._post_json("/api/ui/rules", body)

    def delete_rule(self, body: dict[str, Any]) -> tuple[int, Any]:
        return self._post_json(
            "/api/ui/rules", {**body, "action": "delete"}
        )

    def add_fact(self, body: dict[str, Any]) -> tuple[int, Any]:
        return self._post_json("/api/venue/facts", body)

    def delete_fact(self, fact_id: str) -> tuple[int, Any]:
        return self._post_json(
            "/api/venue/facts", {"action": "delete", "fact_id": fact_id}
        )

    def cleanup_preview(self) -> tuple[int, Any]:
        return self._post_json("/api/ui/storage/cleanup", {"confirm": False})

    def cleanup_confirm(self, token: str | None = None) -> tuple[int, Any]:
        body: dict[str, Any] = {"token": token} if token else {"confirm": True}
        return self._post_json("/api/ui/storage/cleanup/confirm", body)

    @staticmethod
    def _safe_float(val: Any) -> float | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _normalize_coverage_span(cls, span: dict[str, Any]) -> dict[str, Any]:
        """规范化单段录像 coverage 投影，缺键容错为 None/False。"""
        url = span.get("url") if isinstance(span.get("url"), str) else None
        if "available" in span:
            available = bool(span.get("available"))
        else:
            available = bool(url)
        reason = span.get("reason")
        if reason is not None and not isinstance(reason, str):
            reason = str(reason)
        return {
            "start": cls._safe_float(span.get("start")),
            "end": cls._safe_float(span.get("end")),
            "ref_id": span.get("ref_id"),
            "available": available,
            "reason": reason,
            "offset_start_s": cls._safe_float(span.get("offset_start_s")),
            "offset_end_s": cls._safe_float(span.get("offset_end_s")),
            "url": url,
        }

    @classmethod
    def _normalize_playback_event(cls, row: dict[str, Any]) -> dict[str, Any]:
        """规范化回放时间线中的事件行，兼容事件页行渲染字段并保留起止/缩略图。"""
        card = cls._normalize_event_card(row)
        t_end = row.get("t_end") if row.get("t_end") is not None else row.get("t_last")
        thumb_url = row.get("thumb_url")
        if not isinstance(thumb_url, str) or not thumb_url:
            thumb_url = (
                row.get("keyframe_url")
                if isinstance(row.get("keyframe_url"), str) and row.get("keyframe_url")
                else None
            )
        card["t_end"] = t_end
        card["pending"] = bool(
            row.get("pending") is True or card.get("state") == "pending"
        )
        card["thumb_url"] = thumb_url
        card["camera"] = row.get("camera") or row.get("camera_id")
        return card

    def playback_timeline(
        self,
        day: str | None = None,
        camera: str | None = None,
    ) -> dict[str, Any]:
        """获取 /api/playback/timeline?day=... 投影；缺键容错如实空。"""
        params: list[tuple[str, str]] = []
        if day is not None and str(day) != "":
            params.append(("day", str(day)))
        if camera is not None and str(camera) != "":
            params.append(("camera", str(camera)))
        path = (
            f"/api/playback/timeline?{urlencode(params)}"
            if params
            else "/api/playback/timeline"
        )
        empty = {
            "day": day,
            "start": None,
            "end": None,
            "camera": camera,
            "available": False,
            "reason": None,
            "events": [],
            "coverage": [],
        }
        status, data = self._get_json(path)
        if status != 200 or not isinstance(data, dict):
            return empty
        raw_events = data.get("events")
        events = (
            [self._normalize_playback_event(r) for r in raw_events if isinstance(r, dict)]
            if isinstance(raw_events, list)
            else []
        )
        raw_cov = data.get("coverage")
        coverage = (
            [self._normalize_coverage_span(s) for s in raw_cov if isinstance(s, dict)]
            if isinstance(raw_cov, list)
            else []
        )
        available = (
            bool(data.get("available"))
            if "available" in data
            else bool(events or coverage)
        )
        return {
            "day": data.get("day") if data.get("day") is not None else day,
            "start": self._safe_float(data.get("start")),
            "end": self._safe_float(data.get("end")),
            "camera": data.get("camera") if data.get("camera") is not None else camera,
            "available": available,
            "reason": data.get("reason"),
            "events": events,
            "coverage": coverage,
        }

    def source_playback(self, event_id: str) -> dict[str, Any] | None:
        """获取 /api/ui/events/<id>/source_playback（跳回原片状态）；读不到如实返回 None。

        recorded/not_recorded → 实时录像区间（recording_intervals）；analyze 运行
        → event_media_offset_s（事件观察最大偏移，定位优先用）+ media_offset_s
        （run 级水印回退）+ source_ref。reason_kind ∈ recorded|not_recorded|
        source_missing|source_unreadable|source_replaced，缺因文案由页面如实呈现。
        """
        if not event_id:
            return None
        path = f"/api/ui/events/{quote(str(event_id), safe='')}/source_playback"
        status, data = self._get_json(path)
        if status != 200 or not isinstance(data, dict):
            return None
        raw_intervals = data.get("recording_intervals")
        intervals: list[dict[str, Any]] = []
        if isinstance(raw_intervals, list):
            for item in raw_intervals:
                if not isinstance(item, dict):
                    continue
                url = item.get("url") if isinstance(item.get("url"), str) else None
                intervals.append(
                    {
                        "offset_start_s": self._safe_float(
                            item.get("offset_start_s")
                        ),
                        "offset_end_s": self._safe_float(item.get("offset_end_s")),
                        "url": url,
                    }
                )
        reason_kind = data.get("reason_kind")
        reason = data.get("reason")
        source_ref = (
            data.get("source_ref")
            if isinstance(data.get("source_ref"), str)
            else None
        )
        return {
            "event_id": data.get("event_id"),
            "playback_available": bool(data.get("playback_available")),
            "reason_kind": str(reason_kind) if reason_kind is not None else None,
            "reason": str(reason) if reason is not None else None,
            "media_offset_s": self._safe_float(data.get("media_offset_s")),
            "event_media_offset_s": self._safe_float(
                data.get("event_media_offset_s")
            ),
            "has_event_offset": bool(data.get("has_event_offset")),
            "source_ref": source_ref,
            "recording_intervals": intervals,
        }

    def source_frame(self, source_ref: str, offset_s: float) -> dict[str, Any]:
        """GET /api/ui/analyze/source_frame?source_ref=&offset_s=（解法⑤定位取帧）。

        成功 → {"ok": True, "image": <解码后 JPEG bytes>, "width", "height",
        "offset_s"}；失败 → {"ok": False, "reason_kind": <str>, "status"}。
        reason_kind 透传后端三态（source_missing / source_unreadable /
        offset_beyond_media）；非法 offset 后端回 400 {"error": ...}，桌面
        如实以 error 文本作 reason_kind 透传；网络失败/非 JSON →
        reason_kind="unavailable"；base64 解不出图像 → "invalid_payload"。
        """
        try:
            off = float(offset_s)
        except (TypeError, ValueError):
            return {"ok": False, "reason_kind": "invalid_offset", "status": 0}
        params = [
            ("source_ref", str(source_ref or "")),
            ("offset_s", str(off)),
        ]
        path = f"/api/ui/analyze/source_frame?{urlencode(params)}"
        status, data = self._get_json(path)
        if status != 200 or not isinstance(data, dict) or data.get("ok") is not True:
            if isinstance(data, dict):
                reason_kind = data.get("reason_kind")
                if reason_kind is None and data.get("error") is not None:
                    reason_kind = str(data["error"])
                if reason_kind is not None:
                    return {
                        "ok": False,
                        "reason_kind": str(reason_kind),
                        "status": status,
                    }
            return {"ok": False, "reason_kind": "unavailable", "status": status}
        image_b64 = data.get("image_base64")
        try:
            image = base64.b64decode(str(image_b64)) if image_b64 else b""
        except (TypeError, ValueError):
            image = b""
        if not image:
            return {"ok": False, "reason_kind": "invalid_payload", "status": status}
        return {
            "ok": True,
            "image": image,
            "width": data.get("width"),
            "height": data.get("height"),
            "offset_s": self._safe_float(data.get("offset_s")),
        }

    def unattached_observations(
        self, camera_id: str, from_ts: float, to_ts: float
    ) -> dict[str, Any]:
        """GET /api/ui/observations/unattached?camera_id=&from_ts=&to_ts=（解法③）。

        返回 {"ok": bool, "observations": [row...], "count": <行数>}；ok=True
        时只保留 dict 行（非法行剔除）；查询本身失败（网络/非 200，含非法
        时间 400 与库不可用 503）→ ok=False，调用方如实显示失败而非空白。
        """
        fail: dict[str, Any] = {"ok": False, "observations": [], "count": 0}
        params = [
            ("camera_id", str(camera_id or "")),
            ("from_ts", str(float(from_ts))),
            ("to_ts", str(float(to_ts))),
        ]
        path = f"/api/ui/observations/unattached?{urlencode(params)}"
        status, data = self._get_json(path)
        if status != 200 or not isinstance(data, dict):
            return fail
        raw_rows = data.get("observations")
        rows = (
            [r for r in raw_rows if isinstance(r, dict)]
            if isinstance(raw_rows, list)
            else []
        )
        return {"ok": True, "observations": rows, "count": len(rows)}

    def materials_retrieval(
        self,
        event_id: str | None = None,
        camera_id: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """GET /api/ui/materials/retrieval（解法④：容量淘汰账可取回核对面）。

        参数拼串：None/空串不带（服务端无过滤语义）；非法 limit 服务端
        400 → 如实 ok=False。成功 → {"ok": True, "items": [dict...],
        "count": <服务端计数透传>, "gaps": [dict...]}（items/gaps 剔除非
        dict 行；count 非 int 时以 len(items) 如实计）；查询失败（网络/
        非 200）→ {"ok": False, "items": [], "count": 0, "gaps": []}，
        调用方整节隐藏（不造假空账）。
        """
        fail: dict[str, Any] = {"ok": False, "items": [], "count": 0, "gaps": []}
        params: list[tuple[str, str]] = []
        if event_id is not None and str(event_id) != "":
            params.append(("event_id", str(event_id)))
        if camera_id is not None and str(camera_id) != "":
            params.append(("camera_id", str(camera_id)))
        if limit is not None:
            params.append(("limit", str(limit)))
        path = "/api/ui/materials/retrieval"
        if params:
            path = f"{path}?{urlencode(params)}"
        status, data = self._get_json(path)
        if status != 200 or not isinstance(data, dict):
            return fail
        raw_items = data.get("items")
        items = (
            [r for r in raw_items if isinstance(r, dict)]
            if isinstance(raw_items, list)
            else []
        )
        raw_gaps = data.get("gaps")
        gaps = (
            [g for g in raw_gaps if isinstance(g, dict)]
            if isinstance(raw_gaps, list)
            else []
        )
        count = data.get("count")
        if not isinstance(count, int) or isinstance(count, bool):
            count = len(items)
        return {"ok": True, "items": items, "count": count, "gaps": gaps}

    def coverage_at(self, camera_id: str, ts: float) -> dict[str, Any]:
        """获取 /api/ui/coverage/at?camera_id=&ts=（某一秒在哪一层）；读不到如实空层。"""
        empty: dict[str, Any] = {
            "camera_id": camera_id,
            "ts": ts,
            "layers": [],
            "reason": None,
        }
        params = [
            ("camera_id", str(camera_id or "")),
            ("ts", str(float(ts))),
        ]
        path = f"/api/ui/coverage/at?{urlencode(params)}"
        status, data = self._get_json(path)
        if status != 200 or not isinstance(data, dict):
            return empty
        raw_layers = data.get("layers")
        layers: list[dict[str, Any]] = []
        if isinstance(raw_layers, list):
            for layer in raw_layers:
                if not isinstance(layer, dict):
                    continue
                layers.append(
                    {
                        "kind": str(layer.get("kind") or ""),
                        "start": self._safe_float(layer.get("start")),
                        "end": self._safe_float(layer.get("end")),
                    }
                )
        reason = data.get("reason")
        return {
            "camera_id": data.get("camera_id"),
            "ts": self._safe_float(data.get("ts")),
            "layers": layers,
            "reason": str(reason) if reason else None,
        }

    def analyze_runs(self, path: str) -> dict[str, Any]:
        """获取 /api/ui/analyze/runs?path=<源片路径>（并排运行列表）；读不到如实空。

        桌面只持有源片路径；camera_id 由后端按同一身份算法换算，运行行原样
        透传（run_index/config_fingerprint/state/source_state 等由行自带）。
        """
        empty = {"camera_id": None, "runs": []}
        if not path:
            return empty
        quoted = f"/api/ui/analyze/runs?{urlencode([('path', str(path))])}"
        status, data = self._get_json(quoted)
        if status != 200 or not isinstance(data, dict):
            return empty
        raw_runs = data.get("runs")
        runs = (
            [r for r in raw_runs if isinstance(r, dict)]
            if isinstance(raw_runs, list)
            else []
        )
        return {"camera_id": data.get("camera_id"), "runs": runs}

    def reanalyze(self, path: str, camera_id: str | None = None) -> tuple[int, Any]:
        """POST /api/ui/analyze/reanalyze（同步长调用；调用方必须在工作线程执行）。

        后端 force_new_run=True 开新运行、旧运行保留可并排；camera_id 可省略
        （由后端按源片路径身份换算）。
        """
        body: dict[str, Any] = {"path": str(path)}
        if camera_id:
            body["camera_id"] = str(camera_id)
        return self._post_json("/api/ui/analyze/reanalyze", body)

    def health(self) -> tuple[int, Any]:
        """GET /api/health 原样返回 (status, payload)，高级页运行状态节读取。

        与 zones_raw 同构：失败时把 HTTP 状态码与响应体交给调用方如实
        展示，不吞不造；网络异常 → (0, None)。
        """
        return self._get_json("/api/health")

    def models(self) -> tuple[int, Any]:
        """GET /api/models 原样返回 (status, payload)（catalog_view）。

        成功 200 {"schema", "models": [...], ...}（逐行 name/installed/
        selected 等字段由行自带）；503 {"schema", "models": [],
        "error": "models_unavailable"} 或其它失败把原码交给调用方如实
        展示；网络异常 → (0, None)。
        """
        return self._get_json("/api/models")

    def capabilities(self) -> tuple[int, Any]:
        """GET /api/capabilities 原样返回 (status, payload)（probe dict）。

        结构以实测为准：{"schema": "scam.capabilities/v1", "items":
        [{id, title, status: available|requires|unavailable, reason, how}],
        "summary": {available, requires, unavailable}}；reason/how 可缺席，
        调用方按键有无渲染、缺失不造；网络异常 → (0, None)。
        """
        return self._get_json("/api/capabilities")

    def audit(self, limit: int = 50) -> tuple[int, Any]:
        """GET /api/audit?limit=N 原样返回 (status, payload)。

        合同：{"entries": [{audit_id, actor, role, action, target, result,
        detail, t_audit}, ...]}；服务器夹取 1..500。access 控制未启用
        （单用户场景）默认允许；启用后无能力 → 403 {"error": "forbidden"}，
        调用方原码展示。网络异常 → (0, None)。
        """
        return self._get_json(
            "/api/audit?limit=%d" % max(1, min(int(limit), 500))
        )

    def legacy_review(self) -> tuple[int, Any]:
        """GET /api/review 原样透传（旧版数据节；无旧库时失败原码展示）。"""
        return self._get_json("/api/review")

    def legacy_patterns(self) -> tuple[int, Any]:
        """GET /api/patterns 原样透传（旧版数据节计数卡）。"""
        return self._get_json("/api/patterns")

    def legacy_events(self) -> tuple[int, Any]:
        """GET /api/events 原样透传（旧版数据节计数卡）。"""
        return self._get_json("/api/events")

    def fetch_bytes(self, path: str) -> bytes | None:
        """获取本机 API 二进制资源（如关键帧/录像端点），自动剥离 #t= 片段。"""
        if not path or not isinstance(path, str):
            return None
        clean = path.split("#", 1)[0].strip()
        if not clean.startswith("/"):
            return None
        try:
            status, body = self._request("GET", clean)
        except Exception:  # noqa: BLE001
            return None
        if status not in (200, 206) or not body:
            return None
        return body


def _format_event_row(card: dict[str, Any]) -> str:
    """事件页与回放页共用的事件行文本格式。

    时间位经 _parse_timestamp 格式化为「MM-DD HH:MM」（与首页时间线行同
    约定；缺失或不可解析如实留空）；非空段以「 · 」连接；第二行文本仅
    非空才追加（text 缺失不产生空行）。
    """
    ts = _parse_timestamp(card.get("t_start"))
    time_str = (
        datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts is not None else ""
    )
    parts = [
        time_str,
        "" if card.get("camera_name") is None else str(card["camera_name"]),
        "" if card.get("category") is None else str(card["category"]),
        "" if card.get("state") is None else str(card["state"]),
    ]
    head = " · ".join(p for p in parts if p)
    text = "" if card.get("text") is None else str(card["text"])
    return f"{head}\n{text}" if text else head


def _format_recent_event_line(card: dict[str, Any]) -> str:
    """首页「最近事件」单行文本：MM-DD HH:MM · 相机名 · 文本首 40 字。

    t_start 兼容 epoch 秒与 ISO 字符串（经 _parse_timestamp）；缺失或不可
    解析时时间位如实留空，不伪造时间。
    """
    ts = _parse_timestamp(card.get("t_start"))
    time_str = (
        datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts is not None else ""
    )
    camera_name = str(card.get("camera_name") or card.get("camera") or "")
    text = "" if card.get("text") is None else str(card.get("text"))
    return (
        f"{time_str} · {camera_name} · "
        f"{text[:RECENT_EVENT_TEXT_MAX_CHARS]}"
    )


def _parse_timestamp(val: Any) -> float | None:
    """将 epoch 秒或 ISO 日期时间字符串解析为 float 时间戳。"""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    text = str(val).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _format_clock(ts: float | None, *, with_seconds: bool = False) -> str:
    if ts is None:
        return "--:--"
    try:
        dt = datetime.fromtimestamp(float(ts))
    except (OSError, OverflowError, ValueError):
        return "--:--"
    return dt.strftime("%H:%M:%S" if with_seconds else "%H:%M")


def _span_offset_s(span: dict[str, Any] | None) -> float:
    """对齐 playback.js spanOffset：优先 offset_start_s，其次解析 url#t=。"""
    if not isinstance(span, dict):
        return 0.0
    direct = DesktopApi._safe_float(span.get("offset_start_s"))
    if direct is not None and direct >= 0.0:
        return direct
    url = str(span.get("url") or "")
    match = re.search(r"#t=([\d.]+)", url)
    if match:
        parsed = DesktopApi._safe_float(match.group(1))
        if parsed is not None and parsed >= 0.0:
            return parsed
    return 0.0


def _media_backend_probe_ok(cache_key: str) -> bool:
    """子进程探针：QMediaPlayer 构造即段错误的平台必须先在子进程里试。"""
    cached = _MEDIA_PROBE_OK.get(cache_key)
    if cached is not None:
        return cached
    script = (
        "import sys;"
        "from PySide6.QtCore import QTimer, QCoreApplication;"
        "from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer;"
        "app = QCoreApplication(sys.argv);"
        "player = QMediaPlayer();"
        "audio = QAudioOutput();"
        "QTimer.singleShot(200, app.quit);"
        "app.exec();"
        "print('MEDIA_PROBE_OK')"
    )
    ok = False
    try:
        import subprocess as _subprocess

        completed = _subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=25,
        )
        ok = "MEDIA_PROBE_OK" in (completed.stdout or "")
    except Exception:  # noqa: BLE001
        ok = False
    _MEDIA_PROBE_OK[cache_key] = ok
    return ok


_MEDIA_PROBE_OK: dict[str, bool] = {}


def _try_create_media_backend(
    parent: Any,
    *,
    allow_offscreen: bool = False,
) -> tuple[Any, Any, Any, str]:
    """尝试初始化 QMediaPlayer + QVideoWidget，不可用时返回降级原因。

    构造前先跑子进程探针：某些平台（如本容器 wayland+FFmpeg 后端缺
    pipewire 客户端配置）下 QMediaPlayer **构造即段错误**——段错误无法在
    进程内捕获，必须在子进程里试；探针失败一律走静帧降级，绝不假装能播。
    """
    from PySide6.QtGui import QGuiApplication

    platform_env = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
    app = QGuiApplication.instance()
    platform_name = app.platformName().strip().lower() if app is not None else ""
    if not allow_offscreen and (
        platform_env == "offscreen" or platform_name == "offscreen"
    ):
        return None, None, None, "offscreen"

    if not _media_backend_probe_ok(platform_env or platform_name or "default"):
        return None, None, None, "media_backend_probe_failed"

    try:
        from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
        from PySide6.QtMultimediaWidgets import QVideoWidget
    except Exception:  # noqa: BLE001
        return None, None, None, "qt_multimedia_unavailable"

    try:
        player = QMediaPlayer(parent)
        if not player.isAvailable():
            return None, None, None, "media_backend_unavailable"
        video_widget = QVideoWidget(parent)
        player.setVideoOutput(video_widget)
        audio_output = None
        try:
            audio_output = QAudioOutput(parent)
            player.setAudioOutput(audio_output)
        except Exception:  # noqa: BLE001
            audio_output = None
        return player, video_widget, audio_output, ""
    except Exception:  # noqa: BLE001
        return None, None, None, "media_backend_error"


# ------------------------------------------------------------------ QtWidgets UI

_EVENTS_PAGE_CLASS = None
_PLAYBACK_PAGE_CLASS = None
_MAIN_WINDOW_CLASS = None


def _create_events_page_class():
    global _EVENTS_PAGE_CLASS
    if _EVENTS_PAGE_CLASS is not None:
        return _EVENTS_PAGE_CLASS

    from PySide6.QtCore import Qt, QUrl, Signal
    from PySide6.QtGui import QDesktopServices, QPixmap
    from PySide6.QtWidgets import (
        QComboBox,
        QFrame,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QListWidget,
        QListWidgetItem,
        QPushButton,
        QScrollArea,
        QSplitter,
        QVBoxLayout,
        QWidget,
    )

    class EventsPage(QWidget):
        """事件列表与详情浏览页（水平 QSplitter：左栏列表区，右栏详情区）。

        注：本阶段详情面板对于 keyframes / recordings / notifications / learning
        四类块只呈现「块名 + 条数」计数行，不展开块内明细数据；analysis 块仅展示
        截断至 400 字的文本。
        """

        # 「定位到源片偏移」取帧完成信号（工作线程 → 主线程；
        # payload 为 {"event_id","seq","offset_s","result"} dict）
        source_frame_done = Signal(object)

        # 「淘汰帧取回账」单帧取回完成信号（工作线程 → 主线程；
        # payload 为 {"event_id","seq","row_id","result"} dict）
        evicted_fetch_done = Signal(object)

        # 「标记为误报」提交完成信号（工作线程 → 主线程；
        # payload 为 {"event_id","result"} dict，result=(status, data)）
        misreport_done = Signal(object)

        def __init__(
            self,
            api: DesktopApi | None = None,
            copy: dict[str, Any] | None = None,
            parent: QWidget | None = None,
        ) -> None:
            super().__init__(parent)
            self.api = api if api is not None else DesktopApi()
            self.copy = copy if copy is not None else _load_copy()
            self._cursor: str | None = None
            self._next_cursor: str | None = None
            self._events: list[dict[str, Any]] = []
            self._loaded = False
            self.detail_blocks: dict[str, QLabel] = {}
            self.source_playback_widgets: list[QWidget] = []
            self._source_playback_label: QLabel | None = None
            self._source_playback_buttons: list[QPushButton] = []
            self._source_playback_event_id: str | None = None
            # analyze 偏移定位取帧：帧视图 / offset 标注 / 请求序号（迟到旧
            # 响应按序号丢弃）与 QPixmap 构造注入点（单测替换）。
            self._source_frame_view: QLabel | None = None
            self._source_frame_note: QLabel | None = None
            self._source_frame_seq = 0
            self._make_pixmap: Callable[[bytes], Any] | None = None
            # 「未归属对象观察」小节（解法③）
            self.unattached_label: QLabel | None = None
            # 「同源关联」小节（解法②）
            self.event_links_label: QLabel | None = None
            # 「回看补拍」小节（解法④）
            self.reread_label: QLabel | None = None
            # 「按段拆问」小节（解法②桌面延伸）
            self.segment_questions_label: QLabel | None = None
            # 「淘汰帧取回账」小节（解法④延伸）：小节文本 / 取回按钮 /
            # row_id → (缩略 QLabel, 状态 QLabel) / 请求序号 → row_id
            # （迟到旧响应按序号丢弃）/ 当前小节事件号。
            self._evicted_section_label: QLabel | None = None
            self._evicted_buttons: list[QPushButton] = []
            self._evicted_result_rows: dict[int, tuple[QLabel, QLabel]] = {}
            self._evicted_pending: dict[int, int] = {}
            self._evicted_seq = 0
            self._evicted_event_id: str | None = None
            # MainWindow 注入：把事件日与当日秒位交给回放页切换机制
            # （见 _open_in_playback）
            self.request_open_in_playback: (
                Callable[[str | None, int | None], None] | None
            ) = None
            # MainWindow 注入：首页「最近事件」行点击时切到事件页
            # （lambda: MainWindow._switch_nav("events") 同构回调）。未注入时
            # 行点击只做事件页内 focus_event 定位，不跳转也不崩。
            self.navigate_to_events: Callable[[], None] | None = None
            # 「在高级页调试」回调：MainWindow 装配注入；未注入点击不动作。
            self.request_debug_in_advanced: (
                Callable[[str], None] | None
            ) = None
            # QDesktopServices.openUrl 注入点（单测替换，避免真开系统播放器）
            self._url_opener = QDesktopServices.openUrl
            self.source_frame_done.connect(self._on_source_frame_done)
            self.evicted_fetch_done.connect(self._on_evicted_fetch_done)
            self.misreport_done.connect(self._on_misreport_done)
            self._build_ui()

        @property
        def has_loaded(self) -> bool:
            return self._loaded

        def _t(self, path: str, vars_dict: dict[str, Any] | None = None) -> str:
            return _copy_t(self.copy, path, vars_dict)

        def _t_or(self, path: str, fallback: str) -> str:
            """词表取词；键缺失（_copy_t 回显键路径）时回退给定英文常量。

            回退序=copy 键优先、英文常量兜底，缺键不崩也不显键路径。
            """
            text = self._t(path)
            return fallback if text == path else text

        def _build_ui(self) -> None:
            root_layout = QVBoxLayout(self)
            root_layout.setContentsMargins(16, 16, 16, 16)
            root_layout.setSpacing(0)

            self.splitter = QSplitter(Qt.Orientation.Horizontal, self)

            # 左栏（列表区）
            left_pane = QWidget(self.splitter)
            left_layout = QVBoxLayout(left_pane)
            left_layout.setContentsMargins(0, 0, 12, 0)
            left_layout.setSpacing(10)

            filter_row = QHBoxLayout()
            filter_row.setSpacing(8)

            self.date_filter = QComboBox(left_pane)
            self.date_filter.addItem(self._t("events.filterDateAll"), None)
            from datetime import timedelta

            today = datetime.now()
            self.date_filter.addItem(
                self._t("common.today"), today.strftime("%Y-%m-%d")
            )
            self.date_filter.addItem(
                self._t("common.yesterday"),
                (today - timedelta(days=1)).strftime("%Y-%m-%d"),
            )

            self.camera_filter = QComboBox(left_pane)
            self.camera_filter.addItem(self._t("events.filterCameraAll"), None)

            self.category_filter = QComboBox(left_pane)
            self.category_filter.addItem(self._t("events.filterCategoryAll"), None)
            for cat in CATEGORIES:
                self.category_filter.addItem(self._t(f"cat.{cat}"), cat)

            self.status_filter = QComboBox(left_pane)
            self.status_filter.addItem(self._t("events.filterStatusAll"), None)
            self.status_filter.addItem(
                self._t("events.filterStatusPending"), "pending"
            )
            self.status_filter.addItem(
                self._t("events.filterStatusConfirmed"), "confirmed"
            )
            self.status_filter.addItem(
                self._t("events.filterStatusUnfinished"), "unfinished"
            )

            for combo in (
                self.date_filter,
                self.camera_filter,
                self.category_filter,
                self.status_filter,
            ):
                combo.currentIndexChanged.connect(self._on_filter_changed)
                filter_row.addWidget(combo)

            left_layout.addLayout(filter_row)

            self.event_list = QListWidget(left_pane)
            self.event_list.currentItemChanged.connect(self._on_event_selected)
            left_layout.addWidget(self.event_list, 1)

            self.empty_state_label = QLabel("", left_pane)
            self.empty_state_label.setStyleSheet(
                "color: #A1A7B0; padding: 24px 8px;"
            )
            self.empty_state_label.setWordWrap(True)
            self.empty_state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.empty_state_label.setVisible(False)
            left_layout.addWidget(self.empty_state_label)

            footer_row = QHBoxLayout()
            footer_row.addStretch(1)
            self.load_more_btn = QPushButton(self._t("events.loadMore"), left_pane)
            self.load_more_btn.setObjectName("LoadMoreBtn")
            self.load_more_btn.setVisible(False)
            self.load_more_btn.clicked.connect(self.load_more)
            footer_row.addWidget(self.load_more_btn)

            events_copy = (
                self.copy.get("events")
                if isinstance(self.copy.get("events"), dict)
                else {}
            )
            no_more_raw = events_copy.get("noMore")
            self._no_more_text = no_more_raw if isinstance(no_more_raw, str) else ""
            self.no_more_label = QLabel(self._no_more_text, left_pane)
            self.no_more_label.setStyleSheet("color: #A1A7B0; font-size: 12px;")
            self.no_more_label.setVisible(False)
            footer_row.addWidget(self.no_more_label)
            footer_row.addStretch(1)
            left_layout.addLayout(footer_row)

            # 右栏（详情区）
            right_pane = QFrame(self.splitter)
            right_pane.setObjectName("Card")
            right_pane.setMinimumWidth(DETAIL_PANEL_WIDTH)
            right_layout = QVBoxLayout(right_pane)
            right_layout.setContentsMargins(16, 14, 16, 14)
            right_layout.setSpacing(10)

            # 「在高级页调试」：选中事件后可见（回调由 MainWindow 装配注入；
            # 未注入时点击仅页内不动作不崩）。
            self.debug_advanced_btn = QPushButton(
                "› " + self._t("advanced.debugTitle"), right_pane
            )
            self.debug_advanced_btn.setObjectName("DebugInAdvancedBtn")
            self.debug_advanced_btn.setVisible(False)
            self.debug_advanced_btn.clicked.connect(
                self._emit_debug_in_advanced
            )
            right_layout.addWidget(
                self.debug_advanced_btn, 0, Qt.AlignmentFlag.AlignRight
            )

            self.detail_hint_label = QLabel(self._t("events.selectHint"), right_pane)
            self.detail_hint_label.setStyleSheet("color: #A1A7B0; padding: 16px;")
            self.detail_hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.detail_hint_label.setWordWrap(True)
            right_layout.addWidget(self.detail_hint_label)

            self.detail_scroll = QScrollArea(right_pane)
            self.detail_scroll.setWidgetResizable(True)
            self.detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
            self.detail_blocks_host = QWidget()
            self.detail_blocks_layout = QVBoxLayout(self.detail_blocks_host)
            self.detail_blocks_layout.setContentsMargins(0, 0, 0, 0)
            self.detail_blocks_layout.setSpacing(10)
            self.detail_blocks_layout.addStretch(1)
            self.detail_scroll.setWidget(self.detail_blocks_host)
            self.detail_scroll.setVisible(False)
            right_layout.addWidget(self.detail_scroll, 1)

            self.splitter.addWidget(left_pane)
            self.splitter.addWidget(right_pane)
            self.splitter.setStretchFactor(0, 3)
            self.splitter.setStretchFactor(1, 2)
            root_layout.addWidget(self.splitter, 1)

        def populate_cameras(
            self, cameras: list[dict[str, Any]] | None = None
        ) -> None:
            """用 cameras() 结果填充摄像头筛选下拉项（离线测试可注入空列表）。"""
            cams = self.api.cameras() if cameras is None else cameras
            prev_data = self.camera_filter.currentData()
            self.camera_filter.blockSignals(True)
            try:
                self.camera_filter.clear()
                self.camera_filter.addItem(self._t("events.filterCameraAll"), None)
                for cam in cams:
                    if not isinstance(cam, dict):
                        continue
                    cam_id = cam.get("id") or cam.get("camera")
                    if not cam_id:
                        continue
                    label = str(cam.get("name") or cam_id)
                    self.camera_filter.addItem(label, str(cam_id))
                if prev_data is not None:
                    idx = self.camera_filter.findData(prev_data)
                    if idx >= 0:
                        self.camera_filter.setCurrentIndex(idx)
            finally:
                self.camera_filter.blockSignals(False)

        @staticmethod
        def _format_event_row(card: dict[str, Any]) -> str:
            return _format_event_row(card)

        def _current_filters(self) -> dict[str, str | None]:
            return {
                "day": self.date_filter.currentData(),
                "camera": self.camera_filter.currentData(),
                "category": self.category_filter.currentData(),
                "state": self.status_filter.currentData(),
            }

        def _on_filter_changed(self, _index: int = 0) -> None:
            self._cursor = None
            self._next_cursor = None
            self.load_events(reset=True)

        def load_events(self, reset: bool = True) -> None:
            """拉取当前筛选条件的事件分页；reset=True 时清空重拉。"""
            if reset:
                self._cursor = None
                self._events = []
                self.event_list.blockSignals(True)
                try:
                    self.event_list.clear()
                finally:
                    self.event_list.blockSignals(False)
                self._clear_detail()

            filters = self._current_filters()
            page = self.api.events_page(
                cursor=self._cursor,
                camera=filters["camera"],
                category=filters["category"],
                state=filters["state"],
                day=filters["day"],
            )
            self._loaded = True
            items = page.get("items") or []
            for card in items:
                if not isinstance(card, dict):
                    continue
                self._events.append(card)
                row_item = QListWidgetItem(self._format_event_row(card))
                row_item.setData(Qt.ItemDataRole.UserRole, card.get("event_id"))
                self.event_list.addItem(row_item)

            next_cursor = page.get("next_cursor")
            self._next_cursor = str(next_cursor) if next_cursor else None
            has_more = self._next_cursor is not None
            self.load_more_btn.setVisible(has_more)
            self.no_more_label.setVisible((not has_more) and bool(self._no_more_text))
            if reset:
                has_any_filters = any(
                    filters[k] for k in ("camera", "category", "state", "day")
                )
                if not self._events:
                    if has_any_filters:
                        self.empty_state_label.setText(self._t("events.noResult"))
                    else:
                        self.empty_state_label.setText(
                            self._t("events.emptyAll")
                            + "\n"
                            + self._t("events.emptyAllHint")
                        )
                    self.empty_state_label.setVisible(True)
                else:
                    self.empty_state_label.setVisible(False)

        def load_more(self) -> None:
            """使用上次返回的 next_cursor 追加加载下一页事件。"""
            if not self._next_cursor:
                return
            self._cursor = self._next_cursor
            self.load_events(reset=False)

        def focus_event(self, event_id: str) -> bool:
            """定位并选中 event_list 中事件 id 对应行（触发详情联动）。

            命中则 setCurrentRow 选中该行（currentItemChanged →
            _on_event_selected 拉取详情）；未命中且列表非空时按约定选第 0 行；
            列表为空保持无选中。返回是否精确命中该事件行。
            """
            target = str(event_id)
            for row in range(self.event_list.count()):
                item = self.event_list.item(row)
                if item is None:
                    continue
                row_id = item.data(Qt.ItemDataRole.UserRole)
                if row_id is not None and str(row_id) == target:
                    self.event_list.setCurrentRow(row)
                    return True
            if self.event_list.count() > 0:
                self.event_list.setCurrentRow(0)
            return False

        def _clear_detail(self) -> None:
            self.debug_advanced_btn.setVisible(False)
            self.detail_blocks.clear()
            self.source_playback_widgets.clear()
            self._source_playback_label = None
            self._source_playback_buttons = []
            self._source_playback_event_id = None
            self._source_frame_view = None
            self._source_frame_note = None
            self._misreport_btn = None
            self._learning_status_label = None
            self._learning_event_id = None
            self.unattached_label = None
            self.event_links_label = None
            self.reread_label = None
            self.segment_questions_label = None
            # 使在途取帧/取回请求失效（迟到旧响应按序号丢弃）
            self._source_frame_seq += 1
            self._evicted_seq += 1
            self._evicted_pending.clear()
            self._evicted_result_rows.clear()
            self._evicted_buttons.clear()
            self._evicted_section_label = None
            self._evicted_event_id = None
            while self.detail_blocks_layout.count() > 1:
                item = self.detail_blocks_layout.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()
            self.detail_scroll.setVisible(False)
            self.detail_hint_label.setVisible(True)

        def _on_event_selected(
            self,
            current: QListWidgetItem | None,
            _previous: QListWidgetItem | None = None,
        ) -> None:
            if current is None:
                self._clear_detail()
                return
            event_id = current.data(Qt.ItemDataRole.UserRole)
            if not event_id:
                self._clear_detail()
                return
            detail = self.api.event_detail(str(event_id))
            self._render_detail(detail, event_id=str(event_id))
            self.debug_advanced_btn.setVisible(True)

        def _emit_debug_in_advanced(self) -> None:
            """当前选中事件 → 高级页调试节（回调未注入则不动作不崩）。"""
            current = self.event_list.currentItem()
            if current is None:
                return
            event_id = current.data(Qt.ItemDataRole.UserRole)
            if not event_id:
                return
            callback = self.request_debug_in_advanced
            if callable(callback):
                callback(str(event_id))

        @staticmethod
        def _block_count(val: Any) -> int:
            if isinstance(val, (list, tuple)):
                return len(val)
            if isinstance(val, dict):
                items = val.get("items")
                if isinstance(items, list):
                    return len(items)
                return len(val)
            if isinstance(val, int):
                return val
            return 1

        def _render_detail(
            self, detail: dict[str, Any], event_id: str | None = None
        ) -> None:
            self._clear_detail()
            if not isinstance(detail, dict) or not detail:
                return
            for block_key in EVENT_DETAIL_BLOCKS:
                if block_key not in detail or detail[block_key] is None:
                    continue
                val = detail[block_key]
                if block_key == "analysis":
                    if isinstance(val, str):
                        raw_text = val
                    elif isinstance(val, dict):
                        raw_text = str(
                            val.get("text")
                            or val.get("summary")
                            or json.dumps(val, ensure_ascii=False)
                        )
                    else:
                        raw_text = str(val)
                    lbl = QLabel(raw_text[:400], self.detail_blocks_host)
                    lbl.setWordWrap(True)
                else:
                    if block_key == "learning":
                        # learning 块由 _render_learning 专用渲染（真实展开
                        # + 误报标记写路径），不走通用计数标题占位。
                        continue
                    count = self._block_count(val)
                    if block_key == "keyframes":
                        title = self._t("events.keyframe", {"i": 1, "n": count})
                    elif block_key == "recordings":
                        title = (
                            self._t("events.recordingNone")
                            if count == 0
                            else self._t("events.relatedRecording")
                            + f" · {count}"
                        )
                    elif block_key == "notifications":
                        title = self._t("events.yourJudgement") + f" · {count}"
                    else:
                        # learning：本刀不展开，用 common.notMeasured 明确占位
                        title = self._t("common.notMeasured") + f" · {count}"
                    lbl = QLabel(title, self.detail_blocks_host)
                lbl.setObjectName(f"DetailBlock_{block_key}")
                lbl.setStyleSheet(
                    "background-color: #1B1F25; "
                    "border: 1px solid rgba(255, 255, 255, 0.08); "
                    "border-radius: 6px; padding: 8px 10px;"
                )
                self.detail_blocks_layout.insertWidget(
                    self.detail_blocks_layout.count() - 1, lbl
                )
                self.detail_blocks[block_key] = lbl

            if self.detail_blocks:
                self.detail_hint_label.setVisible(False)
                self.detail_scroll.setVisible(True)

            if event_id and self._render_source_playback(event_id):
                self.detail_hint_label.setVisible(False)
                self.detail_scroll.setVisible(True)

            if event_id and self._render_unattached_observations(event_id):
                self.detail_hint_label.setVisible(False)
                self.detail_scroll.setVisible(True)

            if event_id and self._render_event_links(event_id):
                self.detail_hint_label.setVisible(False)
                self.detail_scroll.setVisible(True)

            if event_id and self._render_reread(detail.get("reread")):
                self.detail_hint_label.setVisible(False)
                self.detail_scroll.setVisible(True)

            if event_id and self._render_segment_questions(
                detail.get("segment_questions"),
                detail.get("segment_questions_meta"),
            ):
                self.detail_hint_label.setVisible(False)
                self.detail_scroll.setVisible(True)

            if event_id and self._render_evicted_retrieval(event_id):
                self.detail_hint_label.setVisible(False)
                self.detail_scroll.setVisible(True)

            if event_id and self._render_learning(
                detail.get("learning"), event_id
            ):
                self.detail_hint_label.setVisible(False)
                self.detail_scroll.setVisible(True)

        def _render_learning(
            self, block: Any, event_id: str
        ) -> bool:
            """learning 块真实展开 + 「标记为误报」写路径（understanding）。

            对任意事件详情渲染（标题+按钮=写入口；新事件无反馈行也要能
            标记第一次误报）。字段行只在数据存在时出现——不造数据；label/
            display_name 原样显示不翻译；misreport=true 时按钮转「已标记
            误报」禁用（诚实幂等）。点击经工作线程 POST v2 feedback，绝不
            阻塞 UI 事件循环。
            """
            if not isinstance(block, dict):
                block = {}
            host = QWidget(self.detail_blocks_host)
            lay = QVBoxLayout(host)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(6)
            title = QLabel(self._t("desktop.learnTitle"), host)
            title.setObjectName("DetailBlock_learning")
            title.setStyleSheet(
                "background-color: #1B1F25; "
                "border: 1px solid rgba(255, 255, 255, 0.08); "
                "border-radius: 6px; padding: 8px 10px; font-weight: bold;"
            )
            lay.addWidget(title)

            lines: list[str] = []
            if block.get("quiet"):
                lines.append(self._t("desktop.learnQuiet"))
            if block.get("label") is not None:
                lines.append(str(block["label"]))
            if block.get("display_name") is not None:
                lines.append(str(block["display_name"]))
            marked = block.get("misreport") is True
            if lines:
                fields = QLabel("\n".join(lines), host)
                fields.setObjectName("DetailBlock_learning_fields")
                fields.setWordWrap(True)
                fields.setStyleSheet("color: #A1A7B0; padding: 0 2px;")
                lay.addWidget(fields)

            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            self._misreport_btn = QPushButton(
                self._t(
                    "desktop.misreportMarked"
                    if marked
                    else "desktop.misreportMark"
                ),
                host,
            )
            self._misreport_btn.setObjectName("MisreportBtn")
            self._misreport_btn.setEnabled(not marked)
            self._misreport_btn.clicked.connect(self._mark_misreport)
            row.addWidget(self._misreport_btn)
            row.addStretch(1)
            lay.addLayout(row)

            # 改名行（display_name 写入口；列表级显示位缓议登记）
            name_row = QHBoxLayout()
            name_row.setContentsMargins(0, 0, 0, 0)
            self._rename_input = QLineEdit(host)
            self._rename_input.setObjectName("RenameInput")
            self._rename_input.setPlaceholderText(
                self._t("devices.detailName")
            )
            if block.get("display_name") is not None:
                self._rename_input.setText(str(block["display_name"]))
            name_row.addWidget(self._rename_input, 1)
            self._rename_btn = QPushButton(self._t("common.save"), host)
            self._rename_btn.setObjectName("RenameSaveBtn")
            self._rename_btn.clicked.connect(self._save_rename)
            name_row.addWidget(self._rename_btn)
            lay.addLayout(name_row)

            status = QLabel("", host)
            status.setObjectName("MisreportStatus")
            status.setStyleSheet("color: #F0524F; font-size: 12px;")
            status.setWordWrap(True)
            status.setVisible(False)
            lay.addWidget(status)
            self._learning_status_label = status
            self._learning_event_id = str(event_id)

            self.detail_blocks_layout.insertWidget(
                self.detail_blocks_layout.count() - 1, host
            )
            return True

        def _mark_misreport(self) -> None:
            """误报标记：工作线程 POST v2 feedback（request_id 幂等键）。"""
            btn = getattr(self, "_misreport_btn", None)
            if btn is not None:
                btn.setEnabled(False)
            eid = getattr(self, "_learning_event_id", None)
            if not eid:
                return
            request_id = "desktop-misreport-%s-%d" % (
                eid,
                int(time.time() * 1000),
            )

            def _worker() -> None:
                result = self.api.feedback(
                    str(eid), misreport=True, request_id=request_id
                )
                self.misreport_done.emit(
                    {"event_id": str(eid), "result": result,
                     "kind": "misreport"}
                )

            threading.Thread(target=_worker, daemon=True).start()

        def _save_rename(self) -> None:
            """改名保存：工作线程 POST v2 feedback display_name（空文本不动作）。"""
            btn = getattr(self, "_rename_btn", None)
            if btn is not None:
                btn.setEnabled(False)
            eid = getattr(self, "_learning_event_id", None)
            if not eid:
                return
            input_box = getattr(self, "_rename_input", None)
            name = (
                input_box.text().strip()
                if input_box is not None
                else ""
            )
            if not name:
                if btn is not None:
                    btn.setEnabled(True)
                return
            request_id = "desktop-rename-%s-%d" % (
                eid,
                int(time.time() * 1000),
            )

            def _worker() -> None:
                result = self.api.feedback(
                    str(eid), display_name=name, request_id=request_id
                )
                self.misreport_done.emit(
                    {"event_id": str(eid), "result": result,
                     "kind": "rename"}
                )

            threading.Thread(target=_worker, daemon=True).start()

        def _on_misreport_done(self, payload: dict[str, Any]) -> None:
            """误报标记回传：成功重拉详情刷新块；失败行内原码不造成功。"""
            eid = str(payload.get("event_id") or "")
            status, data = payload.get("result") or (0, None)
            ok = (
                status == 200
                and isinstance(data, dict)
                and data.get("ok") is True
            )
            if ok:
                current = self.event_list.currentItem()
                cur_id = (
                    str(current.data(Qt.ItemDataRole.UserRole))
                    if current is not None
                    else None
                )
                if cur_id == eid:
                    detail = self.api.event_detail(eid)
                    self._render_detail(detail, event_id=eid)
                return
            code = (
                str(data.get("error"))
                if isinstance(data, dict) and data.get("error")
                else f"HTTP {status}"
            )
            kind = payload.get("kind") or "misreport"
            fail_key = (
                "desktop.renameFail" if kind == "rename"
                else "desktop.misreportFail"
            )
            status_label = getattr(self, "_learning_status_label", None)
            if status_label is not None:
                status_label.setText(self._t(fail_key) + code)
                status_label.setVisible(True)
            btn = getattr(self, "_misreport_btn", None)
            if btn is not None and self._learning_event_id == eid:
                btn.setEnabled(True)
            if kind == "rename":
                rename_btn = getattr(self, "_rename_btn", None)
                if rename_btn is not None:
                    rename_btn.setEnabled(True)

        def _find_event_card(self, event_id: str) -> dict[str, Any] | None:
            """从列表缓存中找事件卡片（event_id 字符串比对）。"""
            for card in self._events:
                if (
                    card.get("event_id") is not None
                    and str(card.get("event_id")) == event_id
                ):
                    return card
            return None

        def _event_day_and_second_of(
            self, event_id: str
        ) -> tuple[str | None, int | None]:
            """从列表缓存的事件卡片 t_start 推事件日（YYYY-MM-DD）与当日秒位。

            本地时区；当日秒位 = t_start − 当日零点（用于回放页 focus_second
            定位）。推不出时按 (None, None) 如实返回。
            """
            card = self._find_event_card(event_id)
            if card is None:
                return None, None
            ts = _parse_timestamp(card.get("t_start"))
            if ts is None:
                return None, None
            try:
                day_dt = datetime.fromtimestamp(ts)
                day_start = datetime(
                    day_dt.year, day_dt.month, day_dt.day
                ).timestamp()
                second = int(max(0.0, ts - day_start))
                return day_dt.strftime("%Y-%m-%d"), second
            except (OSError, OverflowError, ValueError):
                return None, None

        def _open_in_playback(
            self, day: str | None, seconds_in_day: int | None = None
        ) -> None:
            """「在回放中查看」：经 MainWindow 注入钩子切回放页并携带当日
            秒位；未接线时如实不动。"""
            if self.request_open_in_playback is not None:
                self.request_open_in_playback(day, seconds_in_day)

        def _render_source_playback(self, event_id: str) -> bool:
            """事件详情「跳回原片」块（解法⑤）。返回是否实际画了内容。

            - recorded 且有录像区间：列区间（offset_start_s–offset_end_s，秒）
              + 「在回放中查看」按钮（COPY.events.openInPlayback，经 MainWindow
              注入钩子切回放页：日期设为事件日并经 focus_second 定位到事件
              当日秒位）；
            - analyze 运行（事件级 event_media_offset_s 或 run 级
              media_offset_s 非 None，事件级优先）：片内偏移行
              （COPY.common.seconds）+ offset 说明（desktop.sourceOffsetNote，
              语义已由「打开后手动定位」替换为「按该偏移自动取帧定位」）+
              「定位到源片偏移」按钮（英文短语，见文案缺口登记）——工作线程
              调 DesktopApi.source_frame，JPEG 回主线程经 QPixmap 显示；
              「用系统播放器打开源片」（desktop.openSource）保留为次要动作；
            - playback_available=False：reason_kind 命中 COPY.desktop.reason*
              四键（not_recorded / source_missing / source_replaced /
              source_unreadable）显示对应中文；未知 reason_kind 如实显示
              后端 reason 原文（缺失时显示 reason_kind 原码）。
            """
            data = self.api.source_playback(event_id)
            if not isinstance(data, dict) or not data:
                return False
            self._source_playback_event_id = str(event_id)
            raw_intervals = data.get("recording_intervals")
            interval_lines: list[str] = []
            if isinstance(raw_intervals, list):
                for iv in raw_intervals:
                    if not isinstance(iv, dict):
                        continue
                    start_s = iv.get("offset_start_s")
                    end_s = iv.get("offset_end_s")
                    if start_s is None or end_s is None:
                        continue
                    interval_lines.append(f"{float(start_s):g}–{float(end_s):g}")

            text_lines: list[str] = []
            buttons: list[QPushButton] = []
            locate_offset: float | None = None
            if data.get("playback_available") and interval_lines:
                text_lines.extend(interval_lines)
                day, second = self._event_day_and_second_of(event_id)
                open_btn = QPushButton(
                    self._t("events.openInPlayback"), self.detail_blocks_host
                )
                open_btn.setObjectName("SourcePlaybackOpenBtn")
                open_btn.clicked.connect(
                    lambda _checked=False, d=day, s=second: (
                        self._open_in_playback(d, s)
                    )
                )
                buttons.append(open_btn)
            elif not data.get("playback_available"):
                # 不可播：reason_kind 命中 desktop.reason* 时显示词表中文；
                # 未知 reason_kind 如实显示后端 reason 原文（缺失时显示
                # 原码）。analyze 运行源片丢失也归此分支，不再提供
                # 「打开源片」假入口。
                reason_kind = str(data.get("reason_kind") or "")
                reason = data.get("reason")
                reason_key = SOURCE_PLAYBACK_REASON_COPY_KEYS.get(reason_kind)
                if reason_key is not None:
                    text_lines.append(self._t(reason_key))
                elif isinstance(reason, str) and reason.strip():
                    # 未知 reason_kind：后端 reason 原文
                    text_lines.append(reason)
                elif reason_kind:
                    text_lines.append(reason_kind)
                else:
                    return False
            elif (
                data.get("event_media_offset_s") is not None
                or data.get("media_offset_s") is not None
            ):
                # analyze 运行：偏移取事件级（该事件观察最大 media_offset_s）
                # 优先，回退 run 级水印偏移。桌面按偏移自动取帧定位，不再
                # 让用户打开文件手动找。
                raw_offset = data.get("event_media_offset_s")
                if raw_offset is None:
                    raw_offset = data.get("media_offset_s")
                offset = float(raw_offset)
                locate_offset = offset
                n = int(offset) if offset.is_integer() else round(offset, 2)
                text_lines.append(self._t("common.seconds", {"n": n}))
                text_lines.append(self._t("desktop.sourceOffsetNote"))
                source_ref = data.get("source_ref")
                locate_btn = QPushButton(
                    SOURCE_FRAME_LOCATE_LABEL, self.detail_blocks_host
                )
                locate_btn.setObjectName("SourcePlaybackLocateBtn")
                locate_btn.setToolTip(self._t("desktop.sourceOffsetNote"))
                if not source_ref:
                    locate_btn.setEnabled(False)
                else:
                    locate_btn.clicked.connect(
                        lambda _checked=False, ref=str(source_ref), off=offset: (
                            self._start_source_frame_locate(ref, off)
                        )
                    )
                buttons.append(locate_btn)
                open_btn = QPushButton(
                    self._t("desktop.openSource"), self.detail_blocks_host
                )
                open_btn.setObjectName("SourcePlaybackOpenBtn")
                open_btn.setToolTip(self._t("desktop.sourceOffsetNote"))
                if not source_ref:
                    open_btn.setEnabled(False)
                else:
                    open_btn.clicked.connect(
                        lambda _checked=False, ref=str(source_ref): (
                            self._url_opener(QUrl.fromLocalFile(ref))
                        )
                    )
                buttons.append(open_btn)
            else:
                return False

            if not text_lines and not buttons:
                return False
            label = QLabel("\n".join(text_lines), self.detail_blocks_host)
            label.setObjectName("DetailBlock_source_playback")
            label.setWordWrap(True)
            label.setStyleSheet(
                "background-color: #1B1F25; "
                "border: 1px solid rgba(255, 255, 255, 0.08); "
                "border-radius: 6px; padding: 8px 10px;"
            )
            self.detail_blocks_layout.insertWidget(
                self.detail_blocks_layout.count() - 1, label
            )
            self.source_playback_widgets.append(label)
            self._source_playback_label = label
            for btn in buttons:
                self.detail_blocks_layout.insertWidget(
                    self.detail_blocks_layout.count() - 1, btn
                )
                self.source_playback_widgets.append(btn)
            self._source_playback_buttons = buttons
            if locate_offset is not None:
                # 取帧结果视图（初始隐藏；点击定位后先显示「正在读取…」，
                # 完成后显示 QPixmap 或缺因）与 offset 标注行。
                view = QLabel("", self.detail_blocks_host)
                view.setObjectName("SourceFrameView")
                view.setWordWrap(True)
                view.setStyleSheet(
                    "background-color: #1B1F25; "
                    "border: 1px solid rgba(255, 255, 255, 0.08); "
                    "border-radius: 6px; padding: 8px 10px;"
                )
                view.setVisible(False)
                self.detail_blocks_layout.insertWidget(
                    self.detail_blocks_layout.count() - 1, view
                )
                self.source_playback_widgets.append(view)
                self._source_frame_view = view
                note = QLabel("", self.detail_blocks_host)
                note.setObjectName("SourceFrameNote")
                note.setWordWrap(True)
                note.setStyleSheet("color: #A1A7B0; font-size: 12px; padding: 2px 4px;")
                note.setVisible(False)
                self.detail_blocks_layout.insertWidget(
                    self.detail_blocks_layout.count() - 1, note
                )
                self.source_playback_widgets.append(note)
                self._source_frame_note = note
            return True

        def _default_make_pixmap(self, data: bytes) -> QPixmap | None:
            """JPEG bytes → QPixmap；解不出图如实返回 None（显示 error.unreadable）。"""
            pm = QPixmap()
            try:
                if not pm.loadFromData(bytes(data)):
                    return None
            except Exception:  # noqa: BLE001
                return None
            return pm

        def _start_source_frame_locate(self, source_ref: str, offset_s: float) -> None:
            """「定位到源片偏移」：工作线程 GET source_frame，信号回主线程渲染。

            每次点击使序号自增；清详情也自增——迟到的旧响应按序号与事件号
            双重丢弃，绝不覆盖新请求结果或另一事件的详情。
            """
            if not source_ref:
                return
            self._source_frame_seq += 1
            seq = self._source_frame_seq
            event_id = self._source_playback_event_id
            view = self._source_frame_view
            if view is not None:
                view.setVisible(True)
                view.setText(self._t("common.loading"))
            note = self._source_frame_note
            if note is not None:
                note.setVisible(False)

            def _worker() -> None:
                try:
                    result = self.api.source_frame(str(source_ref), float(offset_s))
                except Exception:  # noqa: BLE001
                    result = {"ok": False, "reason_kind": "unavailable", "status": 0}
                self.source_frame_done.emit(
                    {
                        "event_id": event_id,
                        "seq": seq,
                        "offset_s": float(offset_s),
                        "result": result,
                    }
                )

            threading.Thread(target=_worker, daemon=True).start()

        def _on_source_frame_done(self, payload: object) -> None:
            """取帧完成（主线程）：成功显示 QPixmap + offset 标注；失败如实显示缺因。"""
            if not isinstance(payload, dict):
                return
            if payload.get("seq") != self._source_frame_seq:
                return
            if payload.get("event_id") != self._source_playback_event_id:
                return
            view = self._source_frame_view
            if view is None:
                return
            result = payload.get("result")
            if not isinstance(result, dict) or result.get("ok") is not True:
                reason_kind = str(result.get("reason_kind") or "unknown")
                reason_key = SOURCE_FRAME_REASON_COPY_KEYS.get(reason_kind)
                if reason_key is not None:
                    # offset_beyond_media 走授权键 desktop.reasonOffsetBeyondMedia
                    # （键缺失回退英文常量）；其余命中键直取词表。
                    fallback = (
                        SOURCE_FRAME_OFFSET_BEYOND_TEXT
                        if reason_kind == "offset_beyond_media"
                        else reason_key
                    )
                    view.setText(self._t_or(reason_key, fallback))
                else:
                    # 未知 reason_kind 不进映射，如实显示原码
                    view.setText(reason_kind)
                return
            maker = self._make_pixmap or self._default_make_pixmap
            try:
                pm = maker(result.get("image") or b"")
            except Exception:  # noqa: BLE001
                pm = None
            if pm is None:
                view.setText(self._t("error.unreadable"))
                return
            if pm.width() > SOURCE_FRAME_MAX_WIDTH:
                pm = pm.scaledToWidth(
                    SOURCE_FRAME_MAX_WIDTH, Qt.TransformationMode.SmoothTransformation
                )
            view.setText("")
            view.setPixmap(pm)
            note = self._source_frame_note
            if note is not None:
                # offset 标注：desktop.sourceOffsetNote + 秒值
                note_text = self._t("desktop.sourceOffsetNote")
                try:
                    off = float(payload.get("offset_s"))
                    n = int(off) if off.is_integer() else round(off, 2)
                    note_text += "\n" + self._t("common.seconds", {"n": n})
                except (TypeError, ValueError):
                    pass
                note.setText(note_text)
                note.setVisible(True)

        def _render_unattached_observations(self, event_id: str) -> bool:
            """事件详情「未归属对象观察」小节（解法③）。返回是否实际画了内容。

            查询窗 = [t_start, t_last + UNATTACHED_WINDOW_PAD_S]（缓冲对齐
            event_projector 归并窗默认 10s，覆盖闭合后缓冲尾内仍未归属的
            迟到观察）。事件卡缺 camera / t_start 推不出查询窗时整节跳过；
            查询失败如实显示 error.unreadable 而非空白；空窗如实一行
            （desktop.unattachedNone，键缺失回退 UNATTACHED_NONE_TEXT）；
            有观察逐行 observed_at · kind · object_ref，列表下追加一行
            desktop.unattachedWhy「为什么未归属」说明（诚实一句，不虚构
            归属结论）。
            """
            card = self._find_event_card(event_id)
            if card is None:
                return False
            camera_id = card.get("camera") or card.get("camera_id")
            if not camera_id:
                return False
            t_start = _parse_timestamp(card.get("t_start"))
            if t_start is None:
                return False
            t_last = _parse_timestamp(card.get("t_last"))
            if t_last is None:
                t_last = t_start
            data = self.api.unattached_observations(
                str(camera_id),
                from_ts=t_start,
                to_ts=t_last + UNATTACHED_WINDOW_PAD_S,
            )
            lines: list[str] = [
                self._t_or("desktop.unattachedTitle", UNATTACHED_TITLE_TEXT)
            ]
            if not isinstance(data, dict) or data.get("ok") is not True:
                lines.append(self._t("error.unreadable"))
            else:
                rows = data.get("observations")
                rows = (
                    [r for r in rows if isinstance(r, dict)]
                    if isinstance(rows, list)
                    else []
                )
                if not rows:
                    lines.append(
                        self._t_or(
                            "desktop.unattachedNone", UNATTACHED_NONE_TEXT
                        )
                    )
                else:
                    for row in rows:
                        lines.append(
                            " · ".join(
                                "" if v is None else str(v)
                                for v in (
                                    row.get("observed_at"),
                                    row.get("kind"),
                                    row.get("object_ref"),
                                )
                            )
                        )
                    # 「为什么未归属」说明行（授权键 unattachedWhy）：渲染在
                    # 列表下；空窗/查询失败态不追加（无行可解释，不硬凑）。
                    lines.append(self._t("desktop.unattachedWhy"))
            label = QLabel("\n".join(lines), self.detail_blocks_host)
            label.setObjectName("DetailBlock_unattached")
            label.setWordWrap(True)
            label.setStyleSheet(
                "background-color: #1B1F25; "
                "border: 1px solid rgba(255, 255, 255, 0.08); "
                "border-radius: 6px; padding: 8px 10px;"
            )
            self.detail_blocks_layout.insertWidget(
                self.detail_blocks_layout.count() - 1, label
            )
            self.unattached_label = label
            return True

        def _render_event_links(self, event_id: str) -> bool:
            """事件详情「同源关联」小节（解法②）。返回是否实际画了内容。

            调 GET /api/ui/events/<id>/links：有 link 逐行「与事件 {对侧
            id} 同源（静默拆分）」（COPY.desktop.linkedSplit，对侧 id 从
            link 的 a/b 取非本事件侧），并附对侧事件状态（described a/b
            侧事件基本字段 state/t_start；无授权词条键，如实显示原码）；
            无 link 整节不显示（不造假）；查询失败如实显示
            error.unreadable 而非空白。
            """
            data = self.api.event_links(event_id)
            if not isinstance(data, dict) or data.get("ok") is not True:
                lines: list[str] = [
                    EVENT_LINKS_TITLE_TEXT,
                    self._t("error.unreadable"),
                ]
            else:
                links = data.get("links")
                links = (
                    [r for r in links if isinstance(r, dict)]
                    if isinstance(links, list)
                    else []
                )
                # 无 link：小节整体不显示（"查无关联"不等于"有关联"）
                if not links:
                    return False
                described = data.get("described")
                described = (
                    [r for r in described if isinstance(r, dict)]
                    if isinstance(described, list)
                    else []
                )
                lines = [EVENT_LINKS_TITLE_TEXT]
                for row in links:
                    a_id = row.get("a_event_id")
                    b_id = row.get("b_event_id")
                    other = b_id if str(a_id) == str(event_id) else a_id
                    if not other:
                        other = a_id or b_id or ""
                    lines.append(
                        self._t("desktop.linkedSplit", {"id": str(other)})
                    )
                    # 对侧事件状态：从 described 的 a/b 侧基本字段取
                    # state/t_start（原码如实，无授权词条键）。
                    peer = None
                    for desc in described:
                        if not isinstance(desc, dict):
                            continue
                        for side in ("a", "b"):
                            side_ev = desc.get(side)
                            if (
                                isinstance(side_ev, dict)
                                and str(side_ev.get("event_id"))
                                == str(other)
                            ):
                                peer = side_ev
                                break
                        if peer is not None:
                            break
                    if peer is not None:
                        lines.append(
                            " · ".join(
                                "" if v is None else str(v)
                                for v in (peer.get("state"),
                                          peer.get("t_start"))
                            )
                        )
            label = QLabel("\n".join(lines), self.detail_blocks_host)
            label.setObjectName("DetailBlock_event_links")
            label.setWordWrap(True)
            label.setStyleSheet(
                "background-color: #1B1F25; "
                "border: 1px solid rgba(255, 255, 255, 0.08); "
                "border-radius: 6px; padding: 8px 10px;"
            )
            self.detail_blocks_layout.insertWidget(
                self.detail_blocks_layout.count() - 1, label
            )
            self.event_links_label = label
            return True

        def _render_reread(self, block: Any) -> bool:
            """事件详情「回看补拍」小节（解法④）。返回是否实际画了内容。

            数据来自 /api/ui/events/<id> 详情 payload 的 reread 块
            （nvr_runtime 解法④慢队列回看落账）。无块（None/非 dict/空）
            整节不显示（不造假）：
            - 标题行 COPY.desktop.rereadTitle；
            - 状态行：status 命中 desktop.rereadStatus* 四键显示中文；
              未知 status 如实显示原码；status 缺失/空白不伪造状态行；
            - 秒列表：seconds 逐秒展示，saved_evidence 的 second 标记
              ✓（已取回）、unsaved_seconds 标记 ✗（未取回）；两个集合都
              不含的秒不加标记（不猜测）；unsaved 非空时追加
              desktop.rereadUnsavedNote 一行（✓/✗ 是符号标记，取回与否
              的语义说明由该词表行承载）；
            - 未确认行：优先后端 reread.unconfirmed 原文（与
              desktop.rereadUnconfirmedNote 内容一致），缺失回退词表键；
            - 素材注：优先后端 reread.note 原文（与
              desktop.rereadRealFootageNote 内容一致），缺失回退词表键。
            """
            if not isinstance(block, dict) or not block:
                return False
            lines: list[str] = [self._t("desktop.rereadTitle")]
            status = block.get("status")
            status_key = REREAD_STATUS_COPY_KEYS.get(str(status or ""))
            if status_key is not None:
                lines.append(self._t(status_key))
            elif isinstance(status, str) and status.strip():
                lines.append(status)
            saved_seconds, unsaved_seconds = self._reread_second_sets(block)
            seconds = block.get("seconds")
            if isinstance(seconds, (list, tuple)):
                for sec in seconds:
                    if sec in saved_seconds:
                        lines.append(f"✓ {self._format_second(sec)}")
                    elif sec in unsaved_seconds:
                        lines.append(f"✗ {self._format_second(sec)}")
                    else:
                        lines.append(self._format_second(sec))
            if unsaved_seconds:
                lines.append(self._t("desktop.rereadUnsavedNote"))
            unconfirmed = block.get("unconfirmed")
            if isinstance(unconfirmed, str) and unconfirmed.strip():
                lines.append(unconfirmed)
            else:
                lines.append(self._t("desktop.rereadUnconfirmedNote"))
            note = block.get("note")
            if isinstance(note, str) and note.strip():
                lines.append(note)
            else:
                lines.append(self._t("desktop.rereadRealFootageNote"))
            label = QLabel("\n".join(lines), self.detail_blocks_host)
            label.setObjectName("DetailBlock_reread")
            label.setWordWrap(True)
            label.setStyleSheet(
                "background-color: #1B1F25; "
                "border: 1px solid rgba(255, 255, 255, 0.08); "
                "border-radius: 6px; padding: 8px 10px;"
            )
            self.detail_blocks_layout.insertWidget(
                self.detail_blocks_layout.count() - 1, label
            )
            self.reread_label = label
            return True

        @staticmethod
        def _reread_second_sets(
            block: dict[str, Any],
        ) -> tuple[set[Any], set[Any]]:
            """从 reread 块取「已取回秒集合 / 未取回秒集合」（容错非法行）。"""
            saved_rows = block.get("saved_evidence")
            saved = (
                {
                    row.get("second")
                    for row in saved_rows
                    if isinstance(row, dict)
                }
                if isinstance(saved_rows, list)
                else set()
            )
            unsaved_raw = block.get("unsaved_seconds")
            unsaved = (
                set(unsaved_raw)
                if isinstance(unsaved_raw, (list, tuple, set))
                else set()
            )
            return saved, unsaved

        @staticmethod
        def _format_second(sec: Any) -> str:
            """秒值展示：数值去掉多余的 .0（3.0 → 3），非数值如实 str。"""
            try:
                return f"{float(sec):g}"
            except (TypeError, ValueError):
                return str(sec)

        # -------------------------- 「按段拆问」小节（解法②桌面延伸） ----

        def _format_segment_question_line(self, row: dict[str, Any]) -> str:
            """按段补问条目行：seg{段号} · {帧数} · status · answer。

            status 只有 answered 用授权词（segqStatusAnswered）；
            error:<ExcKind> / skipped_budget / skipped_queue_busy / 未知
            status 一律直显原码不翻译。answer 只有在字符串非空才展示；
            answer_truncated 为真时在答案后追加 segqTruncated。缺字段不编
            （缺失部分整段不出现，不补 0 或占位文案）。
            """
            parts: list[str] = []
            index = row.get("segment_index")
            if index is not None:
                parts.append(f"seg{index}")
            count = row.get("frame_count")
            if count is not None:
                parts.append(self._t("desktop.segqFrames", {"n": count}))
            status = row.get("status")
            if status == "answered":
                parts.append(self._t("desktop.segqStatusAnswered"))
            elif status is not None and str(status).strip():
                parts.append(str(status))
            answer = row.get("answer")
            if isinstance(answer, str) and answer.strip():
                text = answer
                if row.get("answer_truncated"):
                    text += self._t("desktop.segqTruncated")
                parts.append(text)
            return " · ".join(parts)

        def _render_segment_questions(self, block: Any, meta: Any) -> bool:
            """事件详情「按段拆问」小节（解法②桌面延伸）。返回是否实际画了内容。

            数据来自 /api/ui/events/<id> 详情 payload 的 segment_questions
            块（understanding_worker 按段补问经 merge_event_payload 落账）。
            无块（None/非 list/剔除非 dict 后无有效条目）整节不显示
            （不造假）：
            - 标题行 desktop.segqTitle；
            - 逐条行（_format_segment_question_line），展示有界：
              最多 SEGQ_SHOW_MAX 行 + segqRest「其余 N 条」计数行；
            - meta 行：total_segments / skipped_segments / unlabeled_frames
              计数（desktop.segqMetaTotal / segqStatusSkipped「跳过」/
              desktop.segqMetaUnlabeled）；键缺失的计数不编，缺失部分不显示；
            - segqNote 注记：按段补问答案为事件进行中的补充理解，不改动
              初报（诚实边界，固定一行）。
            """
            rows = (
                [row for row in block if isinstance(row, dict)]
                if isinstance(block, list)
                else []
            )
            if not rows:
                return False
            lines: list[str] = [self._t("desktop.segqTitle")]
            for row in rows[:SEGQ_SHOW_MAX]:
                text = self._format_segment_question_line(row)
                if text:
                    lines.append(text)
            if len(rows) > SEGQ_SHOW_MAX:
                lines.append(
                    self._t(
                        "desktop.segqRest",
                        {"n": len(rows) - SEGQ_SHOW_MAX},
                    )
                )
            meta_parts: list[str] = []
            if isinstance(meta, dict):
                total = meta.get("total_segments")
                skipped = meta.get("skipped_segments")
                unlabeled = meta.get("unlabeled_frames")
                if total is not None:
                    meta_parts.append(
                        self._t("desktop.segqMetaTotal", {"n": total})
                    )
                if skipped is not None:
                    # segqStatusSkipped「跳过」授权词用于 meta 跳过段数
                    # 部分；status 行不用它（除 answered 外直显原码）。
                    meta_parts.append(
                        f"{self._t('desktop.segqStatusSkipped')} {skipped}"
                    )
                if unlabeled is not None:
                    meta_parts.append(
                        self._t("desktop.segqMetaUnlabeled", {"n": unlabeled})
                    )
            if meta_parts:
                lines.append(" · ".join(meta_parts))
            lines.append(self._t("desktop.segqNote"))
            label = QLabel("\n".join(lines), self.detail_blocks_host)
            label.setObjectName("DetailBlock_segment_questions")
            label.setWordWrap(True)
            label.setStyleSheet(
                "background-color: #1B1F25; "
                "border: 1px solid rgba(255, 255, 255, 0.08); "
                "border-radius: 6px; padding: 8px 10px;"
            )
            self.detail_blocks_layout.insertWidget(
                self.detail_blocks_layout.count() - 1, label
            )
            self.segment_questions_label = label
            return True

        # -------------------------- 「淘汰帧取回账」小节（解法④延伸） ----

        def _format_evicted_item_line(self, row: dict[str, Any]) -> str:
            """淘汰条目行：frame_id · evict_reason 原码 · media_offset_s ·
            探测层状态（evictedRetrievable 或 evictedUnavailable+原码）。

            探测层状态是服务端 isfile 结论（可能乐观），真值在取回结果行。
            """
            frame_id = row.get("frame_id")
            evict_reason = row.get("evict_reason")
            parts: list[str] = [
                "" if frame_id is None else str(frame_id),
                "" if evict_reason is None else str(evict_reason),
            ]
            offset = row.get("media_offset_s")
            if not isinstance(offset, bool):
                try:
                    parts.append(f"{float(offset):g} s")
                except (TypeError, ValueError):
                    pass
            if row.get("retrievable") is True:
                parts.append(self._t("desktop.evictedRetrievable"))
            else:
                code = row.get("unavailable_reason")
                parts.append(
                    self._t("desktop.evictedUnavailable")
                    + ("" if code is None else str(code))
                )
            return " · ".join(parts)

        def _render_evicted_retrieval(self, event_id: str) -> bool:
            """事件详情「淘汰帧取回账」小节（解法④延伸）。返回是否实际画了内容。

            数据 GET /api/ui/materials/retrieval?event_id=<id>（容量淘汰账 +
            服务端 isfile 探测层结论）。查询失败（ok=False）整节不显示
            （不造假）；count=0 且无 gaps → evictedEmpty 如实空态；gaps 有
            则逐原码列出；条目最多 EVICTED_SHOW_MAX 行 + evictedRest 其余
            计数。「取回此帧」按钮只给探测层 retrievable 条目（工作线程
            source_frame → evicted_fetch_done 回主线程，见
            _start_evicted_fetch / _on_evicted_fetch_done）；探测层结论与
            取回层结果分开成行，evictedNote 固定注记说明探测层只查存在性。
            本节无播放器，只有行与结果。
            """
            data = self.api.materials_retrieval(event_id=str(event_id))
            if not isinstance(data, dict) or data.get("ok") is not True:
                return False
            self._evicted_event_id = str(event_id)
            items_raw = data.get("items")
            items = items_raw if isinstance(items_raw, list) else []
            gaps_raw = data.get("gaps")
            gaps = gaps_raw if isinstance(gaps_raw, list) else []
            count = data.get("count")
            if not isinstance(count, int) or isinstance(count, bool):
                count = len(items)
            lines: list[str] = [self._t("desktop.evictedTitle")]
            if not items and not gaps and count == 0:
                # 池/库都在且无淘汰行：如实空态（不是"查不到"）。
                lines.append(self._t("desktop.evictedEmpty"))
            else:
                lines.append(self._t("desktop.evictedCount", {"n": count}))
                for gap in gaps:
                    if not isinstance(gap, dict):
                        continue
                    kind = gap.get("kind")
                    lines.append(
                        self._t("desktop.evictedGaps")
                        + ("" if kind is None else str(kind))
                    )
                for row in items[:EVICTED_SHOW_MAX]:
                    if not isinstance(row, dict):
                        continue
                    lines.append(self._format_evicted_item_line(row))
                if len(items) > EVICTED_SHOW_MAX:
                    lines.append(
                        self._t(
                            "desktop.evictedRest",
                            {"n": len(items) - EVICTED_SHOW_MAX},
                        )
                    )
            # 固定注记：探测层只查存在性（可能乐观），以实际取回为准。
            lines.append(self._t("desktop.evictedNote"))
            label = QLabel("\n".join(lines), self.detail_blocks_host)
            label.setObjectName("DetailBlock_evicted")
            label.setWordWrap(True)
            label.setStyleSheet(
                "background-color: #1B1F25; "
                "border: 1px solid rgba(255, 255, 255, 0.08); "
                "border-radius: 6px; padding: 8px 10px;"
            )
            self.detail_blocks_layout.insertWidget(
                self.detail_blocks_layout.count() - 1, label
            )
            self._evicted_section_label = label

            # 取回按钮 + 逐条目结果行：只给探测层 retrievable 的展示条目。
            row_id = 0
            for row in items[:EVICTED_SHOW_MAX]:
                if not isinstance(row, dict) or row.get("retrievable") is not True:
                    continue
                source = row.get("source")
                source_path = (
                    source.get("path") if isinstance(source, dict) else None
                )
                btn = QPushButton(
                    self._t("desktop.evictedFetch"), self.detail_blocks_host
                )
                btn.setObjectName("EvictedFetchBtn")
                btn.clicked.connect(
                    lambda _checked=False, rid=row_id, p=source_path,
                    off=row.get("media_offset_s"): self._start_evicted_fetch(
                        rid, p, off
                    )
                )
                self.detail_blocks_layout.insertWidget(
                    self.detail_blocks_layout.count() - 1, btn
                )
                self._evicted_buttons.append(btn)
                container = QWidget(self.detail_blocks_host)
                container.setObjectName("EvictedFetchResult")
                row_layout = QHBoxLayout(container)
                row_layout.setContentsMargins(8, 4, 8, 4)
                row_layout.setSpacing(8)
                thumb = QLabel("", container)
                thumb.setObjectName("EvictedFetchThumb")
                thumb.setVisible(False)
                status = QLabel("", container)
                status.setObjectName("EvictedFetchStatus")
                status.setWordWrap(True)
                status.setVisible(False)
                row_layout.addWidget(thumb)
                row_layout.addWidget(status, 1)
                container.setVisible(False)
                self.detail_blocks_layout.insertWidget(
                    self.detail_blocks_layout.count() - 1, container
                )
                self._evicted_result_rows[row_id] = (thumb, status)
                row_id += 1
            return True

        def _start_evicted_fetch(
            self, row_id: int, source_path: Any, offset_s: Any
        ) -> None:
            """「取回此帧」：工作线程 GET source_frame，信号回主线程渲染。

            复用定位取帧的 Thread+Signal+序号防迟到模式；每个展示条目有
            独立结果行，序号 → row_id 挂账，清详情即作废全部在途请求。
            参数非法（缺路径/偏移）不预判成败：source_frame 结构化失败后
            如实显示取回层 reason_kind 原码。
            """
            row = self._evicted_result_rows.get(row_id)
            if row is None:
                return
            self._evicted_seq += 1
            seq = self._evicted_seq
            self._evicted_pending[seq] = row_id
            event_id = self._evicted_event_id
            thumb, status = row
            container = status.parentWidget()
            if container is not None:
                container.setVisible(True)
            status.setVisible(True)
            status.setText(self._t("common.loading"))

            def _worker() -> None:
                try:
                    result = self.api.source_frame(
                        str(source_path) if source_path else "", offset_s
                    )
                except Exception:  # noqa: BLE001
                    result = {"ok": False, "reason_kind": "unavailable", "status": 0}
                self.evicted_fetch_done.emit(
                    {
                        "event_id": event_id,
                        "seq": seq,
                        "row_id": row_id,
                        "result": result,
                    }
                )

            threading.Thread(target=_worker, daemon=True).start()

        def _on_evicted_fetch_done(self, payload: object) -> None:
            """单帧取回完成（主线程）：成功=缩略 QPixmap+已取回；失败=
            evictedUnavailable+取回层 reason_kind 原码（未知原码直显）。

            探测层结论（条目行内）不动——两层口径分开成行：探测层可能
            乐观，取回层是真值。
            """
            if not isinstance(payload, dict):
                return
            seq = payload.get("seq")
            row_id = payload.get("row_id")
            if self._evicted_pending.get(seq) != row_id:
                return
            if payload.get("event_id") != self._evicted_event_id:
                return
            row = self._evicted_result_rows.get(row_id)
            if row is None:
                return
            self._evicted_pending.pop(seq, None)
            thumb, status = row
            result = payload.get("result")
            if isinstance(result, dict) and result.get("ok") is True:
                maker = self._make_pixmap or self._default_make_pixmap
                try:
                    pm = maker(result.get("image") or b"")
                except Exception:  # noqa: BLE001
                    pm = None
                if pm is None:
                    # 字节解不出图：如实失败文案，不伪造缩略图。
                    thumb.setVisible(False)
                    status.setText(self._t("error.unreadable"))
                    return
                if pm.width() > EVICTED_THUMB_MAX_WIDTH:
                    pm = pm.scaledToWidth(
                        EVICTED_THUMB_MAX_WIDTH,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                thumb.setPixmap(pm)
                thumb.setVisible(True)
                status.setText(self._t("desktop.evictedFetched"))
                return
            reason_kind = (
                str(result.get("reason_kind") or "unknown")
                if isinstance(result, dict)
                else "unknown"
            )
            thumb.setVisible(False)
            status.setText(self._t("desktop.evictedUnavailable") + reason_kind)

    _EVENTS_PAGE_CLASS = EventsPage
    return _EVENTS_PAGE_CLASS


def get_events_page_class():
    """延迟导入 PySide6 并返回 EventsPage 类。"""
    return _create_events_page_class()


def _create_playback_page_class():
    global _PLAYBACK_PAGE_CLASS
    if _PLAYBACK_PAGE_CLASS is not None:
        return _PLAYBACK_PAGE_CLASS

    from PySide6.QtCore import QDate, Qt, QUrl
    from PySide6.QtGui import QBrush, QColor, QPainter, QPen, QPixmap
    from PySide6.QtWidgets import (
        QComboBox,
        QDateEdit,
        QFrame,
        QHBoxLayout,
        QLabel,
        QListWidget,
        QListWidgetItem,
        QPushButton,
        QSizePolicy,
        QSpinBox,
        QSplitter,
        QStackedWidget,
        QVBoxLayout,
        QWidget,
    )

    class _HatchSwatch(QWidget):
        """图例斜纹块（表示无录像缺口）。"""

        def __init__(self, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self.setFixedSize(12, 12)

        def paintEvent(self, _event) -> None:
            painter = QPainter(self)
            painter.fillRect(self.rect(), QColor("#1E2229"))
            painter.fillRect(
                self.rect(),
                QBrush(QColor(255, 255, 255, 110), Qt.BrushStyle.BDiagPattern),
            )
            painter.setPen(QColor(255, 255, 255, 70))
            painter.drawRect(self.rect().adjusted(0, 0, -1, -1))

    class _CoverageBlockWidget(QWidget):
        """录像轨区间块：available 为实色绿块，缺口段为斜纹暗块。"""

        def __init__(
            self,
            span: dict[str, Any],
            tooltip: str,
            parent: QWidget | None = None,
        ) -> None:
            super().__init__(parent)
            self.span = dict(span)
            self.is_gap = not bool(span.get("available"))
            self.reason = span.get("reason")
            self.setProperty("segment_kind", "gap" if self.is_gap else "available")
            self.setObjectName(
                "CoverageGapBlock" if self.is_gap else "CoverageAvailableBlock"
            )
            self.setToolTip(tooltip)

        def paintEvent(self, _event) -> None:
            painter = QPainter(self)
            rect = self.rect()
            if self.is_gap:
                painter.fillRect(rect, QColor("#1E2229"))
                painter.fillRect(
                    rect,
                    QBrush(QColor(255, 255, 255, 95), Qt.BrushStyle.BDiagPattern),
                )
                painter.setPen(QColor(229, 165, 10, 140))
                painter.drawRect(rect.adjusted(0, 0, -1, -1))
            else:
                painter.fillRect(rect, QColor(61, 186, 111, 140))
                painter.setPen(QColor("#3DBA6F"))
                painter.drawRect(rect.adjusted(0, 0, -1, -1))

    class _TrackContainer(QFrame):
        """按时间比例定位子块并绘制播放头红线的单条时间轴轨道。"""

        def __init__(
            self,
            on_seek: Callable[[float], None] | None = None,
            parent: QWidget | None = None,
        ) -> None:
            super().__init__(parent)
            self._on_seek = on_seek
            self._view_start = 0.0
            self._view_end = 86400.0
            self._position: float | None = None
            self._entries: list[tuple[QWidget, float, float, int]] = []
            self.setStyleSheet(
                "background-color: #101318; "
                "border: 1px solid rgba(255, 255, 255, 0.08); "
                "border-radius: 4px;"
            )

        def set_bounds(
            self, start: float, end: float, position: float | None
        ) -> None:
            self._view_start = float(start)
            self._view_end = max(self._view_start + 1.0, float(end))
            self._position = position
            self._relayout_items()
            self.update()

        def set_position(self, position: float | None) -> None:
            self._position = position
            self.update()

        def clear_entries(self) -> None:
            for widget, _, _, _ in self._entries:
                widget.setParent(None)
                widget.deleteLater()
            self._entries.clear()
            self.update()

        def add_entry(
            self,
            widget: QWidget,
            seg_start: float,
            seg_end: float,
            min_width: int = 4,
        ) -> None:
            widget.setParent(self)
            widget.show()
            self._entries.append((widget, float(seg_start), float(seg_end), min_width))
            self._relayout_items()

        def _relayout_items(self) -> None:
            width = max(self.width(), 400)
            height = max(self.height(), 20)
            span = max(1.0, self._view_end - self._view_start)
            pad_y = 3
            bar_h = max(8, height - pad_y * 2)
            for widget, seg_start, seg_end, min_width in self._entries:
                lo = max(self._view_start, min(self._view_end, seg_start))
                hi = max(lo, min(self._view_end, seg_end))
                x = int(((lo - self._view_start) / span) * width)
                raw_w = int(((hi - lo) / span) * width)
                w = max(min_width, raw_w)
                if x + w > width:
                    x = max(0, width - w)
                widget.setGeometry(x, pad_y, w, bar_h)

        def resizeEvent(self, event) -> None:
            super().resizeEvent(event)
            self._relayout_items()

        def paintEvent(self, event) -> None:
            super().paintEvent(event)
            if self._position is None:
                return
            span = max(1.0, self._view_end - self._view_start)
            ratio = (self._position - self._view_start) / span
            if ratio < 0.0 or ratio > 1.0:
                return
            x = int(ratio * max(1, self.width() - 1))
            painter = QPainter(self)
            painter.setPen(QPen(QColor("#F0524F"), 2))
            painter.drawLine(x, 0, x, self.height())

        def mousePressEvent(self, event) -> None:
            if self._on_seek is not None and self.width() > 0:
                x = float(event.position().x())
                ratio = max(0.0, min(1.0, x / float(self.width())))
                span = max(1.0, self._view_end - self._view_start)
                self._on_seek(self._view_start + ratio * span)
            super().mousePressEvent(event)

    class _PlaybackTimelineWidget(QFrame):
        """双轨回放时间轴（对齐 timeline.js：刻度 + 事件轨 + 录像覆盖轨 + 图例）。"""

        def __init__(
            self,
            copy: dict[str, Any],
            on_seek: Callable[[float], None] | None = None,
            on_select_event: Callable[[dict[str, Any]], None] | None = None,
            parent: QWidget | None = None,
        ) -> None:
            super().__init__(parent)
            self.copy = copy
            self._on_seek = on_seek
            self._on_select_event = on_select_event
            self.event_blocks: list[QPushButton] = []
            self.coverage_blocks: list[_CoverageBlockWidget] = []
            self._view_start = 0.0
            self._view_end = 86400.0
            self._build_ui()

        def _t(self, path: str, vars_dict: dict[str, Any] | None = None) -> str:
            return _copy_t(self.copy, path, vars_dict)

        @property
        def available_blocks(self) -> list[_CoverageBlockWidget]:
            return [b for b in self.coverage_blocks if not b.is_gap]

        @property
        def gap_blocks(self) -> list[_CoverageBlockWidget]:
            return [b for b in self.coverage_blocks if b.is_gap]

        def _build_ui(self) -> None:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(6)

            # 刻度尺
            ruler_row = QHBoxLayout()
            ruler_row.setContentsMargins(0, 0, 0, 0)
            self.ruler_labels: list[QLabel] = []
            for idx in range(5):
                lbl = QLabel("--:--", self)
                lbl.setStyleSheet("color: #8A929C; font-size: 11px;")
                if idx == 4:
                    lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
                elif idx > 0:
                    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                ruler_row.addWidget(lbl, 1)
                self.ruler_labels.append(lbl)
            layout.addLayout(ruler_row)

            # 轨 1：事件轨
            ev_label = QLabel(self._t("playback.legendEvent"), self)
            ev_label.setStyleSheet("color: #A1A7B0; font-size: 11px;")
            layout.addWidget(ev_label)

            self.events_track = _TrackContainer(on_seek=self._on_seek, parent=self)
            self.events_track.setObjectName("EventsTrack")
            self.events_track.setFixedHeight(26)
            layout.addWidget(self.events_track)

            # 轨 2：录像覆盖轨
            rec_label = QLabel(self._t("playback.legendRecorded"), self)
            rec_label.setStyleSheet("color: #A1A7B0; font-size: 11px;")
            layout.addWidget(rec_label)

            self.recording_track = _TrackContainer(on_seek=self._on_seek, parent=self)
            self.recording_track.setObjectName("RecordingTrack")
            self.recording_track.setFixedHeight(26)
            layout.addWidget(self.recording_track)

            # 图例
            self.legend_widget = QWidget(self)
            legend_row = QHBoxLayout(self.legend_widget)
            legend_row.setContentsMargins(0, 4, 0, 0)
            legend_row.setSpacing(12)

            for color_css, copy_key in (
                ("#E5A50A", "playback.legendPending"),
                ("#8A929C", "playback.legendEvent"),
                ("rgba(61, 186, 111, 0.55)", "playback.legendRecorded"),
            ):
                swatch = QFrame(self.legend_widget)
                swatch.setFixedSize(12, 12)
                swatch.setStyleSheet(
                    f"background-color: {color_css}; border-radius: 2px;"
                )
                txt = QLabel(self._t(copy_key), self.legend_widget)
                txt.setStyleSheet("color: #A1A7B0; font-size: 11px;")
                legend_row.addWidget(swatch)
                legend_row.addWidget(txt)

            gap_swatch = _HatchSwatch(self.legend_widget)
            gap_txt = QLabel(self._t("playback.legendGap"), self.legend_widget)
            gap_txt.setStyleSheet("color: #A1A7B0; font-size: 11px;")
            legend_row.addWidget(gap_swatch)
            legend_row.addWidget(gap_txt)

            legend_row.addStretch(1)
            hint_lbl = QLabel(self._t("playback.hint"), self.legend_widget)
            hint_lbl.setStyleSheet("color: #8A929C; font-size: 11px;")
            legend_row.addWidget(hint_lbl)
            layout.addWidget(self.legend_widget)

        def _gap_tooltip(
            self, start_ts: float, end_ts: float, reason: str | None
        ) -> str:
            start_s = _format_clock(start_ts)
            end_s = _format_clock(end_ts)
            if reason == "camera_offline":
                return self._t("playback.gapTip", {"start": start_s, "end": end_s})
            base = self._t("playback.gapTipUnknown", {"start": start_s, "end": end_s})
            if reason:
                return f"{base} ({reason})"
            return base

        def set_position(self, position: float | None) -> None:
            self.events_track.set_position(position)
            self.recording_track.set_position(position)

        def set_timeline_data(
            self,
            *,
            start: float,
            end: float,
            events: list[dict[str, Any]],
            coverage: list[dict[str, Any]],
            position: float | None = None,
            selected_event_id: str | None = None,
        ) -> None:
            self._view_start = float(start)
            self._view_end = max(self._view_start + 1.0, float(end))
            span = self._view_end - self._view_start
            for idx, lbl in enumerate(self.ruler_labels):
                lbl.setText(_format_clock(self._view_start + span * (idx / 4.0)))

            self.events_track.clear_entries()
            self.recording_track.clear_entries()
            self.event_blocks = []
            self.coverage_blocks = []

            self.events_track.set_bounds(self._view_start, self._view_end, position)
            self.recording_track.set_bounds(self._view_start, self._view_end, position)

            # 事件轨块
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                ev_start = _parse_timestamp(ev.get("t_start"))
                if ev_start is None:
                    continue
                ev_end = _parse_timestamp(ev.get("t_end"))
                if ev_end is None or ev_end < ev_start:
                    ev_end = ev_start
                is_pending = bool(ev.get("pending") is True or ev.get("state") == "pending")
                is_selected = bool(
                    selected_event_id and ev.get("event_id") == selected_event_id
                )
                btn = QPushButton("", self.events_track)
                btn.setObjectName("EventTrackBlock")
                btn.setProperty("track_kind", "event")
                btn.setProperty("event_id", str(ev.get("event_id") or ""))
                color = "#E5A50A" if is_pending else "#4C9AFF"
                border = "#FFFFFF" if is_selected else color
                btn.setStyleSheet(
                    f"background-color: {color}; border: 1px solid {border}; "
                    "border-radius: 3px; padding: 0;"
                )
                btn.setToolTip(
                    f"{_format_clock(ev_start, with_seconds=True)} · {ev.get('text') or ''}"
                )
                btn.clicked.connect(
                    lambda _checked=False, item=ev: (
                        self._on_select_event(item)
                        if self._on_select_event is not None
                        else None
                    )
                )
                self.events_track.add_entry(btn, ev_start, ev_end, min_width=6)
                self.event_blocks.append(btn)

            # 录像覆盖轨块（available 实块 + gap 斜纹块）
            for cov in coverage:
                if not isinstance(cov, dict):
                    continue
                seg_start = _parse_timestamp(cov.get("start"))
                seg_end = _parse_timestamp(cov.get("end"))
                if seg_start is None or seg_end is None or seg_end <= seg_start:
                    continue
                if cov.get("available"):
                    tip = (
                        f"{_format_clock(seg_start)}–{_format_clock(seg_end)} · "
                        f"{self._t('playback.legendRecorded')}"
                    )
                else:
                    tip = self._gap_tooltip(seg_start, seg_end, cov.get("reason"))
                block = _CoverageBlockWidget(cov, tip, parent=self.recording_track)
                self.recording_track.add_entry(block, seg_start, seg_end, min_width=4)
                self.coverage_blocks.append(block)

    class PlaybackPage(QWidget):
        """回放页（镜像 playback.js：顶部日期/空态 + 播放器/静帧降级 + 双轨时间轴 + 当天事件列表）。

        播放器优先尝试 PySide6 QMediaPlayer + QVideoWidget；在 offscreen 或本机
        缺少多媒体后端/解码器时自动降级为当前时间点关键帧静帧展示（QLabel + QPixmap），
        并在页内显式展示降级说明（COPY.playback.noVideoSupport），不假装能播。
        """

        def __init__(
            self,
            api: DesktopApi | None = None,
            copy: dict[str, Any] | None = None,
            parent: QWidget | None = None,
            media_backend_factory: Callable[[QWidget], tuple[Any, Any, Any, str]]
            | None = None,
        ) -> None:
            super().__init__(parent)
            self.api = api if api is not None else DesktopApi()
            self.copy = copy if copy is not None else _load_copy()
            self._media_backend_factory = media_backend_factory
            self._loaded = False
            self._playing = False
            self._day_start: float = 0.0
            self._day_end: float = 86400.0
            self._position: float = 0.0
            self._events: list[dict[str, Any]] = []
            self._coverage: list[dict[str, Any]] = []
            self._available: bool = False
            self._fetch_frames: bool = False
            # focus_second 预约的当日秒位：页面尚未加载时先记下，
            # 待 apply_timeline 初始定位时落位（见 apply_timeline / focus_second）
            self._pending_focus_seconds: float | None = None
            self.media_player: Any = None
            self.video_widget: Any = None
            self._audio_output: Any = None
            self.player_degraded: bool = False
            self.degraded_reason: str = ""
            self._build_ui()
            self._init_media_backend()

        @property
        def has_loaded(self) -> bool:
            return self._loaded

        def _t(self, path: str, vars_dict: dict[str, Any] | None = None) -> str:
            return _copy_t(self.copy, path, vars_dict)

        def _degraded_copy_text(self) -> str:
            pb_copy = (
                self.copy.get("playback")
                if isinstance(self.copy.get("playback"), dict)
                else {}
            )
            no_video = pb_copy.get("noVideoSupport")
            if isinstance(no_video, str) and no_video.strip():
                return no_video
            return "Video playback backend unavailable; showing keyframe still preview."

        def _build_ui(self) -> None:
            root_layout = QVBoxLayout(self)
            root_layout.setContentsMargins(16, 16, 16, 16)
            root_layout.setSpacing(12)

            # 顶部工具栏：摄像头选择 + 日期选择（默认当天）+ 空态提示
            toolbar = QHBoxLayout()
            toolbar.setSpacing(8)

            self.camera_filter = QComboBox(self)
            self.camera_filter.addItem(self._t("playback.eventListAll"), None)
            self.camera_filter.currentIndexChanged.connect(self._on_query_changed)
            toolbar.addWidget(self.camera_filter)

            self.prev_day_btn = QPushButton(self._t("playback.prevDay"), self)
            self.prev_day_btn.setObjectName("LayoutBtn")
            self.prev_day_btn.clicked.connect(lambda: self._shift_day(-1))
            toolbar.addWidget(self.prev_day_btn)

            self.date_edit = QDateEdit(self)
            self.date_edit.setCalendarPopup(True)
            self.date_edit.setDisplayFormat("yyyy-MM-dd")
            self.date_edit.setDate(QDate.currentDate())
            self.date_edit.setToolTip(self._t("playback.pickDate"))
            self.date_edit.dateChanged.connect(self._on_query_changed)
            toolbar.addWidget(self.date_edit)

            self.next_day_btn = QPushButton(self._t("playback.nextDay"), self)
            self.next_day_btn.setObjectName("LayoutBtn")
            self.next_day_btn.clicked.connect(lambda: self._shift_day(1))
            toolbar.addWidget(self.next_day_btn)

            self.today_btn = QPushButton(self._t("playback.today"), self)
            self.today_btn.setObjectName("LayoutBtn")
            self.today_btn.clicked.connect(self._jump_today)
            toolbar.addWidget(self.today_btn)

            toolbar.addStretch(1)

            self.empty_state_label = QLabel(self._t("playback.noRecording"), self)
            self.empty_state_label.setObjectName("PlaybackEmptyState")
            self.empty_state_label.setStyleSheet(
                "color: #E5A50A; background-color: rgba(229, 165, 10, 0.12); "
                "padding: 4px 10px; border-radius: 6px; font-size: 12px;"
            )
            toolbar.addWidget(self.empty_state_label)

            root_layout.addLayout(toolbar)

            # 主内容水平分栏：左播放器+时间轴，右当天事件列表
            self.splitter = QSplitter(Qt.Orientation.Horizontal, self)

            left_pane = QWidget(self.splitter)
            left_layout = QVBoxLayout(left_pane)
            left_layout.setContentsMargins(0, 0, 12, 0)
            left_layout.setSpacing(10)

            # 播放器卡片
            self.player_card = QFrame(left_pane)
            self.player_card.setObjectName("Card")
            player_layout = QVBoxLayout(self.player_card)
            player_layout.setContentsMargins(12, 10, 12, 10)
            player_layout.setSpacing(8)

            player_meta = QHBoxLayout()
            self.camera_title_label = QLabel(
                self._t("playback.eventListAll"), self.player_card
            )
            self.camera_title_label.setStyleSheet("font-weight: bold;")
            player_meta.addWidget(self.camera_title_label)
            player_meta.addStretch(1)
            self.position_time_label = QLabel("--:--:--", self.player_card)
            self.position_time_label.setStyleSheet("color: #A1A7B0; font-size: 12px;")
            player_meta.addWidget(self.position_time_label)
            player_layout.addLayout(player_meta)

            self.player_stack = QStackedWidget(self.player_card)
            self.player_stack.setMinimumHeight(220)
            self.player_stack.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
            )

            self.still_frame_label = QLabel(
                self._t("playback.noRecording"), self.player_stack
            )
            self.still_frame_label.setObjectName("PlaybackStillFrame")
            self.still_frame_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.still_frame_label.setWordWrap(True)
            self.still_frame_label.setStyleSheet(
                "background-color: #0B0D10; color: #A1A7B0; "
                "border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 6px; "
                "padding: 16px;"
            )
            self.player_stack.addWidget(self.still_frame_label)
            player_layout.addWidget(self.player_stack, 1)

            self.degraded_notice_label = QLabel(
                self._degraded_copy_text(), self.player_card
            )
            self.degraded_notice_label.setObjectName("DegradedNotice")
            self.degraded_notice_label.setWordWrap(True)
            self.degraded_notice_label.setStyleSheet(
                "background-color: rgba(229, 165, 10, 0.14); color: #E5A50A; "
                "border: 1px solid rgba(229, 165, 10, 0.35); border-radius: 6px; "
                "padding: 6px 10px; font-size: 12px;"
            )
            self.degraded_notice_label.setVisible(False)
            player_layout.addWidget(self.degraded_notice_label)

            left_layout.addWidget(self.player_card, 3)

            # 控件 + 双轨时间轴卡片
            timeline_card = QFrame(left_pane)
            timeline_card.setObjectName("Card")
            tl_layout = QVBoxLayout(timeline_card)
            tl_layout.setContentsMargins(12, 10, 12, 10)
            tl_layout.setSpacing(8)

            controls_row = QHBoxLayout()
            controls_row.setSpacing(8)
            self.prev_event_btn = QPushButton(
                self._t("playback.prevEvent"), timeline_card
            )
            self.prev_event_btn.setObjectName("LayoutBtn")
            self.prev_event_btn.clicked.connect(lambda: self.jump_event(-1))
            controls_row.addWidget(self.prev_event_btn)

            self.play_btn = QPushButton(self._t("playback.play"), timeline_card)
            self.play_btn.setObjectName("LayoutBtn")
            self.play_btn.clicked.connect(self._toggle_play)
            controls_row.addWidget(self.play_btn)

            self.next_event_btn = QPushButton(
                self._t("playback.nextEvent"), timeline_card
            )
            self.next_event_btn.setObjectName("LayoutBtn")
            self.next_event_btn.clicked.connect(lambda: self.jump_event(1))
            controls_row.addWidget(self.next_event_btn)

            self.playback_hint_label = QLabel(
                self._t("playback.noRecording"), timeline_card
            )
            self.playback_hint_label.setStyleSheet("color: #A1A7B0; font-size: 12px;")
            controls_row.addWidget(self.playback_hint_label, 1)
            tl_layout.addLayout(controls_row)

            self.timeline = _PlaybackTimelineWidget(
                self.copy,
                on_seek=lambda ts: self.seek_to(ts, play=self._playing),
                on_select_event=self._on_timeline_event_clicked,
                parent=timeline_card,
            )
            tl_layout.addWidget(self.timeline)

            # 「某一秒在哪一层」查询（解法⑤-D）：秒数输入 + 查询按钮 + 按层结果。
            # 层名取 COPY.desktop.layer*（未知 kind 如实显示原码）。
            coverage_row = QHBoxLayout()
            coverage_row.setSpacing(8)
            self.coverage_spin = QSpinBox(timeline_card)
            self.coverage_spin.setRange(0, 2147483647)
            self.coverage_query_btn = QPushButton(
                self._t("desktop.query"), timeline_card
            )
            self.coverage_query_btn.setObjectName("LayoutBtn")
            self.coverage_query_btn.clicked.connect(self.query_coverage_at)
            self.coverage_result_label = QLabel("", timeline_card)
            self.coverage_result_label.setWordWrap(True)
            self.coverage_result_label.setStyleSheet(
                "color: #A1A7B0; font-size: 12px;"
            )
            coverage_row.addWidget(self.coverage_spin)
            coverage_row.addWidget(self.coverage_query_btn)
            coverage_row.addWidget(self.coverage_result_label, 1)
            tl_layout.addLayout(coverage_row)
            left_layout.addWidget(timeline_card, 1)

            # 右栏：当天事件列表（复用事件页同行渲染风格）
            right_pane = QFrame(self.splitter)
            right_pane.setObjectName("Card")
            right_pane.setMinimumWidth(320)
            right_layout = QVBoxLayout(right_pane)
            right_layout.setContentsMargins(14, 12, 14, 12)
            right_layout.setSpacing(8)

            ev_header = QHBoxLayout()
            self.events_title_label = QLabel(
                self._t("playback.eventListTitle"), right_pane
            )
            self.events_title_label.setStyleSheet("font-size: 14px; font-weight: bold;")
            ev_header.addWidget(self.events_title_label)
            ev_header.addStretch(1)
            self.events_meta_label = QLabel("", right_pane)
            self.events_meta_label.setStyleSheet("color: #A1A7B0; font-size: 12px;")
            ev_header.addWidget(self.events_meta_label)
            right_layout.addLayout(ev_header)

            self.events_empty_label = QLabel(
                self._t("playback.eventListEmpty"), right_pane
            )
            self.events_empty_label.setStyleSheet("color: #A1A7B0; padding: 12px;")
            self.events_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.events_empty_label.setWordWrap(True)
            right_layout.addWidget(self.events_empty_label)

            self.event_list = QListWidget(right_pane)
            self.event_list.currentItemChanged.connect(self._on_event_row_selected)
            right_layout.addWidget(self.event_list, 1)

            self.splitter.addWidget(left_pane)
            self.splitter.addWidget(right_pane)
            self.splitter.setStretchFactor(0, 3)
            self.splitter.setStretchFactor(1, 2)
            root_layout.addWidget(self.splitter, 1)

        def _init_media_backend(self) -> None:
            factory = (
                self._media_backend_factory
                if self._media_backend_factory is not None
                else _try_create_media_backend
            )
            try:
                player, video_widget, audio_output, reason = factory(self.player_stack)
            except Exception:  # noqa: BLE001
                player, video_widget, audio_output, reason = (
                    None,
                    None,
                    None,
                    "media_backend_error",
                )
            if player is not None and video_widget is not None:
                self.media_player = player
                self.video_widget = video_widget
                self._audio_output = audio_output
                self.player_degraded = False
                self.degraded_reason = ""
                self.player_stack.addWidget(video_widget)
                self.player_stack.setCurrentWidget(video_widget)
                self.degraded_notice_label.setVisible(False)
                self.play_btn.setEnabled(True)
                if hasattr(player, "errorOccurred"):
                    player.errorOccurred.connect(self._on_media_error)
            else:
                self._activate_degraded_mode(reason or "media_backend_unavailable")

        def _activate_degraded_mode(self, reason: str) -> None:
            self.player_degraded = True
            self.degraded_reason = reason
            self._playing = False
            self.media_player = None
            self.player_stack.setCurrentWidget(self.still_frame_label)
            self.degraded_notice_label.setText(self._degraded_copy_text())
            self.degraded_notice_label.setVisible(True)
            self.play_btn.setEnabled(False)
            self.play_btn.setToolTip(self._degraded_copy_text())

        def _on_media_error(self, *_args) -> None:
            self._activate_degraded_mode("codec_unavailable")
            self._update_still_frame()

        def populate_cameras(
            self, cameras: list[dict[str, Any]] | None = None
        ) -> None:
            cams = self.api.cameras() if cameras is None else cameras
            prev_data = self.camera_filter.currentData()
            self.camera_filter.blockSignals(True)
            try:
                self.camera_filter.clear()
                self.camera_filter.addItem(self._t("playback.eventListAll"), None)
                for cam in cams:
                    if not isinstance(cam, dict):
                        continue
                    cam_id = cam.get("id") or cam.get("camera")
                    if not cam_id:
                        continue
                    label = str(cam.get("name") or cam_id)
                    self.camera_filter.addItem(label, str(cam_id))
                if prev_data is not None:
                    idx = self.camera_filter.findData(prev_data)
                    if idx >= 0:
                        self.camera_filter.setCurrentIndex(idx)
            finally:
                self.camera_filter.blockSignals(False)

        def selected_day(self) -> str:
            return self.date_edit.date().toString("yyyy-MM-dd")

        def _shift_day(self, delta: int) -> None:
            self.date_edit.setDate(self.date_edit.date().addDays(delta))

        def _jump_today(self) -> None:
            self.date_edit.setDate(QDate.currentDate())

        def _on_query_changed(self, *_args) -> None:
            self.load_day()

        def load_day(
            self,
            day: str | None = None,
            camera: str | None = None,
        ) -> dict[str, Any]:
            target_day = day if day is not None else self.selected_day()
            target_cam = (
                camera if camera is not None else self.camera_filter.currentData()
            )
            payload = self.api.playback_timeline(day=target_day, camera=target_cam)
            self.apply_timeline(payload, fetch_frames=True)
            return payload

        def _resolve_day_bounds(
            self,
            payload: dict[str, Any],
            events: list[dict[str, Any]],
            coverage: list[dict[str, Any]],
        ) -> tuple[float, float]:
            start = DesktopApi._safe_float(payload.get("start"))
            end = DesktopApi._safe_float(payload.get("end"))
            if start is not None and end is not None and end > start:
                return start, end
            stamps: list[float] = []
            for cov in coverage:
                for key in ("start", "end"):
                    ts = _parse_timestamp(cov.get(key))
                    if ts is not None:
                        stamps.append(ts)
            for ev in events:
                for key in ("t_start", "t_end"):
                    ts = _parse_timestamp(ev.get(key))
                    if ts is not None:
                        stamps.append(ts)
            if stamps:
                lo = min(stamps)
                hi = max(stamps)
                if hi <= lo:
                    hi = lo + 3600.0
                return lo, hi
            qdate = self.date_edit.date()
            day_dt = datetime(qdate.year(), qdate.month(), qdate.day())
            lo = day_dt.timestamp()
            return lo, lo + 86400.0

        def apply_timeline(
            self,
            payload: dict[str, Any] | None,
            *,
            fetch_frames: bool | None = None,
        ) -> None:
            """应用时间线投影（可由 load_day 调用或单测直接注入假 payload）。"""
            data = payload if isinstance(payload, dict) else {}
            raw_events = data.get("events")
            self._events = (
                [
                    DesktopApi._normalize_playback_event(r)
                    for r in raw_events
                    if isinstance(r, dict)
                ]
                if isinstance(raw_events, list)
                else []
            )
            raw_cov = data.get("coverage")
            self._coverage = (
                [
                    DesktopApi._normalize_coverage_span(s)
                    for s in raw_cov
                    if isinstance(s, dict)
                ]
                if isinstance(raw_cov, list)
                else []
            )
            self._available = bool(data.get("available"))
            self._loaded = True
            self._fetch_frames = (
                bool(fetch_frames)
                if fetch_frames is not None
                else (self.api._requester is not None)
            )
            self._day_start, self._day_end = self._resolve_day_bounds(
                data, self._events, self._coverage
            )

            cam_label = str(
                data.get("camera")
                or self.camera_filter.currentText()
                or self._t("playback.eventListAll")
            )
            self.camera_title_label.setText(cam_label)
            self.events_meta_label.setText(
                self._t(
                    "playback.eventListMeta",
                    {"camera": cam_label, "n": len(self._events)},
                )
            )

            # 更新当天事件列表（复用 _format_event_row）
            self.event_list.blockSignals(True)
            try:
                self.event_list.clear()
                for ev in self._events:
                    row_item = QListWidgetItem(_format_event_row(ev))
                    row_item.setData(Qt.ItemDataRole.UserRole, ev)
                    self.event_list.addItem(row_item)
            finally:
                self.event_list.blockSignals(False)

            has_events = bool(self._events)
            has_recordings = any(
                bool(s.get("available")) for s in self._coverage
            )
            self.events_empty_label.setVisible(not has_events)

            if not has_recordings and not has_events:
                self.empty_state_label.setText(
                    f"{self._t('playback.noRecording')} · "
                    f"{self._t('playback.eventListEmpty')}"
                )
                self.empty_state_label.setVisible(True)
            elif not has_recordings:
                self.empty_state_label.setText(
                    f"{self._t('playback.noRecording')} · "
                    f"{self._t('playback.noRecordingHint')}"
                )
                self.empty_state_label.setVisible(True)
            elif not has_events:
                self.empty_state_label.setText(self._t("playback.eventListEmpty"))
                self.empty_state_label.setVisible(True)
            else:
                self.empty_state_label.setVisible(False)

            # 初始定位：优先 focus_second 预约的当日秒位，其次当天第一个事件，
            # 再次第一段可用录像，否则当天起点
            pending_focus = self._pending_focus_seconds
            self._pending_focus_seconds = None
            first_ev_ts = (
                _parse_timestamp(self._events[0].get("t_start"))
                if self._events
                else None
            )
            first_cov = next(
                (s for s in self._coverage if s.get("available") and s.get("start") is not None),
                None,
            )
            if pending_focus is not None:
                init_pos = self._day_start + float(pending_focus)
            elif first_ev_ts is not None:
                init_pos = first_ev_ts
            elif first_cov is not None and first_cov.get("start") is not None:
                init_pos = float(first_cov["start"])
            else:
                init_pos = self._day_start

            self._position = max(self._day_start, min(self._day_end, init_pos))
            self._render_timeline()
            self.seek_to(self._position, play=False)

        def _coverage_at(self, at: float) -> dict[str, Any] | None:
            for span in self._coverage:
                lo = _parse_timestamp(span.get("start"))
                hi = _parse_timestamp(span.get("end"))
                if lo is not None and hi is not None and lo <= at <= hi:
                    return span
            return None

        def _current_event(self) -> dict[str, Any] | None:
            for ev in self._events:
                start = _parse_timestamp(ev.get("t_start"))
                if start is None:
                    continue
                end = _parse_timestamp(ev.get("t_end"))
                if end is None or end < start:
                    end = start
                if start <= self._position <= end:
                    return ev
            return None

        def _render_timeline(self) -> None:
            cur = self._current_event()
            self.timeline.set_timeline_data(
                start=self._day_start,
                end=self._day_end,
                events=self._events,
                coverage=self._coverage,
                position=self._position,
                selected_event_id=str(cur.get("event_id")) if cur and cur.get("event_id") else None,
            )

        def seek_to(self, at: float, *, play: bool = False) -> None:
            self._position = max(self._day_start, min(self._day_end, float(at)))
            self.position_time_label.setText(
                _format_clock(self._position, with_seconds=True)
            )
            self.timeline.set_position(self._position)

            cur_event = self._current_event()
            here_span = self._coverage_at(self._position)
            has_footage_here = bool(
                here_span and here_span.get("available") and here_span.get("url")
            )
            has_footage_today = any(
                bool(s.get("available") and s.get("url")) for s in self._coverage
            )

            if cur_event is not None:
                hint = self._t(
                    "playback.nowPlaying",
                    {
                        "text": cur_event.get("text")
                        or _format_clock(_parse_timestamp(cur_event.get("t_start")))
                    },
                )
            elif has_footage_here:
                hint = self._t("playback.noEventHere")
            elif has_footage_today:
                hint = self._t("playback.noRecordingHere")
            else:
                hint = self._t("playback.noRecording")
            self.playback_hint_label.setText(hint)

            if not self.player_degraded and self.media_player is not None:
                if has_footage_here and here_span is not None:
                    base_path = str(here_span["url"]).split("#", 1)[0]
                    source_url = QUrl(
                        f"http://{self.api.host}:{self.api.port}{base_path}"
                    )
                    if self.media_player.source() != source_url:
                        self.media_player.setSource(source_url)
                    offset_s = _span_offset_s(here_span) + max(
                        0.0, self._position - float(here_span["start"] or self._position)
                    )
                    self.media_player.setPosition(int(offset_s * 1000))
                    if play:
                        self._playing = True
                        self.media_player.play()
                        self.play_btn.setText(self._t("playback.pause"))
                else:
                    self.media_player.stop()
                    self._playing = False
                    self.play_btn.setText(self._t("playback.play"))
            else:
                self._update_still_frame(cur_event, here_span)

        def _update_still_frame(
            self,
            cur_event: dict[str, Any] | None = None,
            here_span: dict[str, Any] | None = None,
        ) -> None:
            self.degraded_notice_label.setVisible(True)
            if cur_event is None:
                cur_event = self._current_event()
            if here_span is None:
                here_span = self._coverage_at(self._position)

            pix_loaded = False
            if self._fetch_frames:
                candidate_urls: list[str] = []
                if cur_event and cur_event.get("thumb_url"):
                    candidate_urls.append(str(cur_event["thumb_url"]))
                if here_span and here_span.get("available") and here_span.get("url"):
                    candidate_urls.append(str(here_span["url"]))
                for url in candidate_urls:
                    raw = self.api.fetch_bytes(url)
                    if raw:
                        pix = QPixmap()
                        if pix.loadFromData(raw):
                            self.still_frame_label.setPixmap(
                                pix.scaled(
                                    640,
                                    360,
                                    Qt.AspectRatioMode.KeepAspectRatio,
                                    Qt.TransformationMode.SmoothTransformation,
                                )
                            )
                            pix_loaded = True
                            break

            if not pix_loaded:
                self.still_frame_label.setPixmap(QPixmap())
                ts_str = _format_clock(self._position, with_seconds=True)
                if cur_event is not None:
                    summary = cur_event.get("text") or str(
                        cur_event.get("event_id") or ""
                    )
                    self.still_frame_label.setText(f"{ts_str}\n{summary}")
                elif here_span and here_span.get("available"):
                    self.still_frame_label.setText(
                        f"{ts_str} · {self._t('playback.legendRecorded')}"
                    )
                elif here_span and not here_span.get("available"):
                    self.still_frame_label.setText(
                        f"{ts_str} · {self._t('playback.noRecordingHere')}"
                    )
                else:
                    self.still_frame_label.setText(
                        f"{ts_str} · {self._t('playback.noRecording')}"
                    )

        def _toggle_play(self) -> None:
            if self.player_degraded or self.media_player is None:
                self._playing = False
                return
            self._playing = not self._playing
            if self._playing:
                self.media_player.play()
                self.play_btn.setText(self._t("playback.pause"))
            else:
                self.media_player.pause()
                self.play_btn.setText(self._t("playback.play"))

        def jump_event(self, direction: int) -> None:
            if not self._events:
                return
            if direction > 0:
                for ev in self._events:
                    ts = _parse_timestamp(ev.get("t_start"))
                    if ts is not None and ts > self._position + 1.0:
                        self.seek_to(ts, play=self._playing)
                        return
            else:
                for ev in reversed(self._events):
                    ts = _parse_timestamp(ev.get("t_start"))
                    if ts is not None and ts < self._position - 1.0:
                        self.seek_to(ts, play=self._playing)
                        return

        def focus_second(self, seconds_in_day: float, day: str | None = None) -> None:
            """定位到指定日内的秒位（「在回放中查看」跳时段，公开方法）。

            - day 给出时先把 date_edit 设为对应日：日期变化会经 dateChanged →
              load_day 重拉当天（复用 apply_timeline 初始定位管线）；
            - 把播放头定位到该日内的秒位：复用 seek_to 现有实现（时间轨、
              播放头、提示行与播放器定位一并更新），不另造定位实现；
            - 页面尚未加载时先记下预约秒位（_pending_focus_seconds），
              待 apply_timeline 初始定位时落位。
            """
            if day:
                qdate = QDate.fromString(str(day), "yyyy-MM-dd")
                if qdate.isValid() and qdate != self.date_edit.date():
                    self.date_edit.setDate(qdate)
            target = max(0.0, float(seconds_in_day))
            if not self.has_loaded:
                self._pending_focus_seconds = target
                return
            self.seek_to(self._day_start + target, play=False)

        def _on_timeline_event_clicked(self, ev: dict[str, Any]) -> None:
            ts = _parse_timestamp(ev.get("t_start"))
            if ts is not None:
                self.seek_to(ts, play=not self.player_degraded)

        def _on_event_row_selected(
            self,
            current: QListWidgetItem | None,
            _previous: QListWidgetItem | None = None,
        ) -> None:
            if current is None:
                return
            ev = current.data(Qt.ItemDataRole.UserRole)
            if isinstance(ev, dict):
                ts = _parse_timestamp(ev.get("t_start"))
                if ts is not None:
                    self.seek_to(ts, play=False)

        def query_coverage_at(self) -> None:
            """查询当前回放相机在输入秒（epoch 秒）处的覆盖层（同步短调用）。"""
            cam = self.camera_filter.currentData()
            data = self.api.coverage_at(
                str(cam) if cam else "", float(self.coverage_spin.value())
            )
            self.render_coverage_at(data)

        def render_coverage_at(self, data: dict[str, Any] | None) -> None:
            """渲染 coverage_at 结果：每层一行（中文层名 + start–end）。

            层名取 COPY.desktop.layer*（COVERAGE_LAYER_COPY_KEYS 映射），
            未知 kind 如实显示原码；空层如实显示后端 reason 原文，无 reason
            时显示 COPY.desktop.noCoverage。
            """
            layers = data.get("layers") if isinstance(data, dict) else None
            lines: list[str] = []
            if isinstance(layers, list):
                for layer in layers:
                    if not isinstance(layer, dict):
                        continue
                    kind = str(layer.get("kind") or "")
                    layer_key = COVERAGE_LAYER_COPY_KEYS.get(kind)
                    layer_label = self._t(layer_key) if layer_key else kind
                    start = layer.get("start")
                    end = layer.get("end")
                    if start is None or end is None:
                        lines.append(layer_label)
                    else:
                        lines.append(
                            f"{layer_label}: "
                            f"{float(start):.12g}–{float(end):.12g}"
                        )
            if not lines:
                reason = data.get("reason") if isinstance(data, dict) else None
                if isinstance(reason, str) and reason.strip():
                    self.coverage_result_label.setText(reason)
                else:
                    self.coverage_result_label.setText(
                        self._t("desktop.noCoverage")
                    )
                return
            self.coverage_result_label.setText("\n".join(lines))

    _PLAYBACK_PAGE_CLASS = PlaybackPage
    return _PLAYBACK_PAGE_CLASS


def get_playback_page_class():
    """延迟导入 PySide6 并返回 PlaybackPage 类。"""
    return _create_playback_page_class()


def _create_devices_page_class():
    """延迟导入 PySide6 构建 DevicesPage（镜像 pages/devices.js 信息架构）。"""
    from PySide6.QtCore import QPoint, QRectF, Qt
    from PySide6.QtGui import QColor, QPainter, QPixmap
    from PySide6.QtWidgets import (
        QCheckBox,
        QDialog,
        QFileDialog,
        QFormLayout,
        QFrame,
        QGridLayout,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QListWidget,
        QMessageBox,
        QPushButton,
        QRadioButton,
        QScrollArea,
        QVBoxLayout,
        QWidget,
    )

    # 圈选编辑器网格常量：缺省行列与 server._camera_grid（zones.py
    # DEFAULT_ROWS/DEFAULT_COLS）一致；单格边长只影响画布像素尺寸。
    ZONES_GRID_DEFAULT_ROWS = 18
    ZONES_GRID_DEFAULT_COLS = 22
    ZONES_GRID_CELL_PX = 22
    # 新增区域默认 id 前缀 zone-N（与 pages/devices.js 的 zone-{Date.now()}
    # 同族；N 从 1 起跳过既有 id，保证唯一且匹配 zones.py ZONE_ID_RE）。
    ZONES_NEW_ID_PREFIX = "zone-"

    class _ZonesGridCanvas(QWidget):
        """帧+网格覆盖画布：rows×cols 格，点/拖切换当前选中区域的格子归属。

        画布只做坐标转译与着色：鼠标按下/左键拖入新格时回调 on_cell(idx)，
        归属切换由 ZonesEditorDialog 模型处理（单测走 dialog._toggle_cell
        程序化路径，不依赖合成鼠标拖动）。无帧/字节解不出图时如实灰底
        （帧注记由对话框负责），不造假帧。
        """

        def __init__(self, rows: int, cols: int, on_cell, parent=None) -> None:
            super().__init__(parent)
            self._rows = int(rows)
            self._cols = int(cols)
            self._on_cell = on_cell
            self._pixmap: QPixmap | None = None
            # zone 行下标 → 该区域成员格集合（仅 dict 行；非 dict 行不上色）。
            self._members_by_zone: dict[int, set[int]] = {}
            self._selected: int | None = None
            self._last_cell: int | None = None
            self.setFixedSize(
                self._cols * ZONES_GRID_CELL_PX,
                self._rows * ZONES_GRID_CELL_PX,
            )

        @property
        def rows(self) -> int:
            return self._rows

        @property
        def cols(self) -> int:
            return self._cols

        def set_frame(self, raw: bytes | None) -> None:
            pix: QPixmap | None = None
            if raw:
                candidate = QPixmap()
                # 字节解不出图 → pix 保持 None，灰底如实，不造假帧。
                if candidate.loadFromData(bytes(raw)):
                    pix = candidate
            self._pixmap = pix
            self.update()

        def set_state(
            self,
            members_by_zone: dict[int, set[int]],
            selected: int | None,
        ) -> None:
            self._members_by_zone = members_by_zone
            self._selected = selected
            self.update()

        def _cell_at(self, pos: QPoint) -> int:
            col = int(pos.x() * self._cols / max(1, self.width()))
            row = int(pos.y() * self._rows / max(1, self.height()))
            col = min(self._cols - 1, max(0, col))
            row = min(self._rows - 1, max(0, row))
            return row * self._cols + col

        def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt 槽命名)
            if event.button() == Qt.MouseButton.LeftButton:
                idx = self._cell_at(event.position().toPoint())
                self._last_cell = idx
                self._on_cell(idx)
            super().mousePressEvent(event)

        def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt 槽命名)
            if event.buttons() & Qt.MouseButton.LeftButton:
                idx = self._cell_at(event.position().toPoint())
                if idx != self._last_cell:
                    self._last_cell = idx
                    self._on_cell(idx)
            super().mouseMoveEvent(event)

        def paintEvent(self, event) -> None:  # noqa: N802 (Qt 槽命名)
            painter = QPainter(self)
            painter.fillRect(self.rect(), QColor("#101216"))
            if self._pixmap is not None:
                scaled = self._pixmap.scaled(
                    self.width(),
                    self.height(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                painter.drawPixmap(
                    (self.width() - scaled.width()) // 2,
                    (self.height() - scaled.height()) // 2,
                    scaled,
                )
            selected_cells = (
                self._members_by_zone.get(self._selected)
                if self._selected is not None
                else None
            )
            other_cells: set[int] = set()
            for zi, cells in self._members_by_zone.items():
                if zi != self._selected:
                    other_cells |= cells
            cw = self.width() / self._cols
            ch = self.height() / self._rows
            for idx in range(self._rows * self._cols):
                row, col = divmod(idx, self._cols)
                rect = QRectF(
                    col * cw + 1.0, row * ch + 1.0, cw - 2.0, ch - 2.0
                )
                if selected_cells and idx in selected_cells:
                    # 选中区域：accent 高亮（同导航蓝）。
                    painter.fillRect(rect, QColor(61, 139, 253, 150))
                elif idx in other_cells:
                    # 其余区域：中性淡显，提示已被别的区域占用。
                    painter.fillRect(rect, QColor(138, 146, 156, 90))
                painter.setPen(QColor(255, 255, 255, 28))
                painter.drawRect(rect)
            painter.end()

    class ZonesEditorDialog(QDialog):
        """关注区域圈选编辑器（设备详情对话框「编辑圈选」进入）。

        数据面（详见模块 docstring 第 10 条）：
        - 打开即 GET /api/zones/<cam>（zones_raw）快照：grid 行列（缺省
          18×22）；zones 整份载入，severity 等未识别键原样保留；
          runtime/revision 存快照。加载失败 → 如实显示 error 原码、
          _editable=False，不造网格不造数据，保存/新增/删除/圈选全部拒绝。
        - _zones 为整份行列表（含非 dict 行原样保留——仅展示与删除，避免
          保存时静默丢行）；dict 行 cells 载入即规范化为 sorted(unique int)，
          与 normalize_zones 落库形态一致（合同内数据无差异，异常旧行以
          服务器 400 原码如实回显）。
        - 保存整份提交（每行 dict(z) 后仅替换 cells），400/503 显示服务器
          error 原码并保留未保存编辑不关闭；成功且快照 runtime ==
          "restart_required" → settings.restartRequired 提示并保持打开；
          快照 runtime == "active" → devices.detailSaved 后 accept() 关闭。
        """

        def __init__(
            self,
            api,
            camera_id: str,
            states,
            parent: QWidget | None = None,
        ) -> None:
            super().__init__(parent)
            self._api = api
            self._camera_id = str(camera_id)
            self._states = states
            self.was_saved = False
            self._editable = False
            self._selected: int | None = None
            self._syncing = False
            self._zones: list[Any] = []
            self._snapshot_runtime = ""
            self._snapshot_revision: Any = None
            self._rows = ZONES_GRID_DEFAULT_ROWS
            self._cols = ZONES_GRID_DEFAULT_COLS
            self._load_error: str | None = None
            self._refs: dict[str, Any] = {}
            self.setWindowTitle(self._t("devices.detailZones"))
            self._load_snapshot()
            self._build_ui()
            if self._editable:
                self._load_frame()
                self._refresh_list(select=0 if self._zones else None)

        # ---- 文案辅助 -------------------------------------------------
        def _t(self, path: str, vars_dict=None) -> str:
            return _copy_t(self._states.copy, path, vars_dict)

        # ---- 加载与快照 ------------------------------------------------
        def _load_snapshot(self) -> None:
            status, payload = self._api.zones_raw(self._camera_id)
            if status == 200 and isinstance(payload, dict):
                grid = payload.get("grid")
                if isinstance(grid, dict):
                    rows = grid.get("rows")
                    cols = grid.get("cols")
                    # 行列非法（非 int/非正）→ 回退合同缺省 18×22，不造第三套数。
                    if (
                        isinstance(rows, int)
                        and not isinstance(rows, bool)
                        and rows > 0
                    ):
                        self._rows = rows
                    if (
                        isinstance(cols, int)
                        and not isinstance(cols, bool)
                        and cols > 0
                    ):
                        self._cols = cols
                raw_rows = payload.get("zones")
                # GET 合同恒含 zones 键（zone_config）；缺键/非 list 按空表
                # 处理——保存红线（缺失≠清空）约束的是请求体，客户端永远
                # 整份提交本次载入内容，此处不回读服务器以外的隐藏数据。
                for z in raw_rows if isinstance(raw_rows, list) else []:
                    if isinstance(z, dict):
                        row = dict(z)
                        cells = row.get("cells")
                        row["cells"] = (
                            sorted(
                                {
                                    c
                                    for c in cells
                                    if isinstance(c, int)
                                    and not isinstance(c, bool)
                                }
                            )
                            if isinstance(cells, list)
                            else []
                        )
                        self._zones.append(row)
                    else:
                        # 非 dict 行原样保留（保存时原样带回，不静默丢行）。
                        self._zones.append(z)
                runtime = payload.get("runtime")
                self._snapshot_runtime = (
                    str(runtime) if runtime is not None else ""
                )
                revision = payload.get("revision")
                if isinstance(revision, int) and not isinstance(revision, bool):
                    self._snapshot_revision = revision
                self._editable = True
            else:
                # GET 失败：如实透出服务器 error 原码（body 无 error 时按
                # HTTP 状态显示），不可编辑、不造数据。
                self._load_error = self._t("desktop.zonesLoadFail") + (
                    str(payload.get("error"))
                    if isinstance(payload, dict) and payload.get("error")
                    else f"HTTP {status}"
                )

        def _load_frame(self) -> None:
            raw = None
            try:
                raw = self._api.frame_bytes(self._camera_id)
            except Exception:  # noqa: BLE001  # 取帧失败按无帧灰底，如实注记
                raw = None
            grid = self._refs.get("grid")
            if grid is not None:
                grid.set_frame(raw)
            note = self._refs.get("frame_note")
            if note is not None:
                note.setText("" if raw else self._t("devices.readFailed"))

        # ---- 界面 ------------------------------------------------------
        def _build_ui(self) -> None:
            layout = QVBoxLayout(self)
            status_label = QLabel(self._load_error or "", self)
            status_label.setWordWrap(True)
            status_label.setStyleSheet("color: #F0524F; font-size: 12px;")
            self._refs["status"] = status_label
            if not self._editable:
                # 加载失败：只有错误行与关闭键，不画空网格（不造数据）。
                layout.addWidget(status_label)
                close_btn = QPushButton(self._t("common.close"), self)
                close_btn.clicked.connect(self.reject)
                layout.addWidget(close_btn, 0, Qt.AlignRight)
                self._refs["close_btn"] = close_btn
                return
            body = QHBoxLayout()
            left = QVBoxLayout()
            grid = _ZonesGridCanvas(
                self._rows, self._cols, self._toggle_cell, self
            )
            self._refs["grid"] = grid
            left.addWidget(grid)
            frame_note = QLabel("", self)
            frame_note.setStyleSheet("color: #A1A7B0; font-size: 12px;")
            self._refs["frame_note"] = frame_note
            left.addWidget(frame_note)
            body.addLayout(left, 0)

            right = QVBoxLayout()
            hint = QLabel(
                self._t("desktop.zonesEmpty")
                if not self._zones
                else self._t("devices.detailZonesHint"),
                self,
            )
            hint.setWordWrap(True)
            hint.setStyleSheet("color: #A1A7B0; font-size: 12px;")
            self._refs["hint"] = hint
            right.addWidget(hint)
            zone_list = QListWidget(self)
            zone_list.itemSelectionChanged.connect(self._on_selection_changed)
            self._refs["list"] = zone_list
            right.addWidget(zone_list, 1)
            name_row = QHBoxLayout()
            name_label = QLabel(self._t("devices.detailName"), self)
            name_row.addWidget(name_label)
            name_input = QLineEdit("", self)
            name_input.textChanged.connect(self._on_name_changed)
            self._refs["name_input"] = name_input
            name_row.addWidget(name_input, 1)
            right.addLayout(name_row)
            btn_row = QHBoxLayout()
            add_btn = QPushButton(self._t("desktop.zonesAdd"), self)
            add_btn.clicked.connect(self._add_zone)
            self._refs["add_btn"] = add_btn
            btn_row.addWidget(add_btn)
            del_btn = QPushButton(self._t("desktop.zonesDelete"), self)
            del_btn.clicked.connect(self._delete_zone)
            self._refs["del_btn"] = del_btn
            btn_row.addWidget(del_btn)
            btn_row.addStretch(1)
            right.addLayout(btn_row)
            body.addLayout(right, 1)
            layout.addLayout(body, 1)

            action_row = QHBoxLayout()
            cancel_btn = QPushButton(self._t("common.cancel"), self)
            cancel_btn.clicked.connect(self.reject)
            self._refs["cancel_btn"] = cancel_btn
            action_row.addWidget(cancel_btn)
            action_row.addStretch(1)
            save_btn = QPushButton(self._t("common.save"), self)
            save_btn.clicked.connect(self._save)
            self._refs["save_btn"] = save_btn
            action_row.addWidget(save_btn)
            layout.addLayout(action_row)
            layout.addWidget(status_label)

        # ---- 模型同步 --------------------------------------------------
        def _zone_label(self, z: Any) -> str:
            if isinstance(z, dict):
                name = z.get("name") or z.get("id") or self._t("common.dash")
                cells = (
                    z.get("cells") if isinstance(z.get("cells"), list) else []
                )
                return (
                    f"{name} · {self._t('devices.zoneCells', {'n': len(cells)})}"
                )
            return json.dumps(z, ensure_ascii=False)[:80]

        @staticmethod
        def _row_cell_set(z: dict[str, Any]) -> set[int]:
            """dict 行的成员格集合（唯一真值源是 z["cells"]，无并行状态）。"""
            cells = z.get("cells")
            if not isinstance(cells, list):
                return set()
            return {
                c for c in cells if isinstance(c, int) and not isinstance(c, bool)
            }

        def _member_map(self) -> dict[int, set[int]]:
            return {
                i: self._row_cell_set(z)
                for i, z in enumerate(self._zones)
                if isinstance(z, dict)
            }

        def _dict_row_selected(self) -> tuple[int, dict[str, Any]] | None:
            if self._selected is None:
                return None
            if not (0 <= self._selected < len(self._zones)):
                return None
            z = self._zones[self._selected]
            if not isinstance(z, dict):
                return None
            return self._selected, z

        def _refresh_cells_view(self) -> None:
            """圈选/改名后同步画布与列表行文本（不动选中与输入框）。"""
            grid = self._refs.get("grid")
            if grid is not None:
                grid.set_state(self._member_map(), self._selected)
                grid.update()
            lst = self._refs.get("list")
            if (
                lst is not None
                and self._selected is not None
                and 0 <= self._selected < lst.count()
            ):
                item = lst.item(self._selected)
                if item is not None:
                    self._syncing = True
                    try:
                        item.setText(
                            self._zone_label(self._zones[self._selected])
                        )
                    finally:
                        self._syncing = False

        def _refresh_list(self, select: int | None) -> None:
            lst = self._refs.get("list")
            if lst is None:
                self._selected = None
                return
            target = -1
            if select is not None and 0 <= select < len(self._zones):
                target = select
            self._syncing = True
            try:
                lst.clear()
                for z in self._zones:
                    lst.addItem(self._zone_label(z))
                hint = self._refs.get("hint")
                if hint is not None:
                    hint.setText(
                        self._t("desktop.zonesEmpty")
                        if not self._zones
                        else self._t("devices.detailZonesHint")
                    )
                lst.setCurrentRow(target)
            finally:
                self._syncing = False
            self._selected = target if target >= 0 else None
            self._sync_selection_side()

        def _sync_selection_side(self) -> None:
            """把当前选中行同步到输入框与画布（列表信号已由 _syncing 抑制）。"""
            name_input = self._refs.get("name_input")
            found = self._dict_row_selected()
            self._syncing = True
            try:
                if name_input is not None:
                    name_input.setText(
                        str(found[1].get("name") or "")
                        if found is not None
                        else ""
                    )
                    name_input.setEnabled(found is not None)
            finally:
                self._syncing = False
            grid = self._refs.get("grid")
            if grid is not None:
                grid.set_state(self._member_map(), self._selected)
                grid.update()

        # ---- 槽 --------------------------------------------------------
        def _on_selection_changed(self) -> None:
            if self._syncing or not self._editable:
                return
            lst = self._refs.get("list")
            if lst is None:
                return
            row = lst.currentRow()
            self._selected = row if 0 <= row < len(self._zones) else None
            self._sync_selection_side()

        def _on_name_changed(self, text: str) -> None:
            if self._syncing or not self._editable:
                return
            found = self._dict_row_selected()
            if found is None:
                return
            idx, z = found
            z["name"] = str(text)
            # 改名实时反映到列表行（不重建列表，避免打断输入）。
            lst = self._refs.get("list")
            item = lst.item(idx) if lst is not None else None
            if item is not None:
                self._syncing = True
                try:
                    item.setText(self._zone_label(z))
                finally:
                    self._syncing = False

        def _toggle_cell(self, idx: int) -> None:
            """格子归属切换核心（点/拖与单测共用）：加入/移出当前选中区域。"""
            if not self._editable:
                return
            found = self._dict_row_selected()
            if found is None:
                return  # 未选中区域不动作（先新增/选中再圈选）。
            _, z = found
            cells = self._row_cell_set(z)
            if idx in cells:
                cells.discard(idx)
            else:
                cells.add(int(idx))
            z["cells"] = sorted(cells)
            self._refresh_cells_view()

        def _add_zone(self) -> None:
            if not self._editable:
                return
            taken = {
                z.get("id")
                for z in self._zones
                if isinstance(z, dict) and isinstance(z.get("id"), str)
            }
            n = 1
            while f"{ZONES_NEW_ID_PREFIX}{n}" in taken:
                n += 1
            new_id = f"{ZONES_NEW_ID_PREFIX}{n}"
            self._zones.append({"id": new_id, "name": new_id, "cells": []})
            self._refresh_list(select=len(self._zones) - 1)

        def _delete_zone(self) -> None:
            if not self._editable:
                return
            if self._selected is None or not (
                0 <= self._selected < len(self._zones)
            ):
                return
            del self._zones[self._selected]
            self._refresh_list(
                select=min(self._selected, len(self._zones) - 1)
                if self._zones
                else None
            )

        # ---- 保存 ------------------------------------------------------
        def build_payload(self) -> list[Any]:
            """整份提交的 zones 列表：dict 行仅替换 cells，其余键原样保留。"""
            payload: list[Any] = []
            for z in self._zones:
                if isinstance(z, dict):
                    out = dict(z)
                    out["cells"] = sorted(self._row_cell_set(z))
                    payload.append(out)
                else:
                    payload.append(z)
            return payload

        def _save(self) -> None:
            if not self._editable:
                return
            payload = self.build_payload()
            expected = self._snapshot_revision
            status, data = self._api.save_zones(
                self._camera_id, payload, expected_revision=expected
            )
            status_label = self._refs.get("status")
            if status == 200 and isinstance(data, dict) and data.get("ok") is True:
                self.was_saved = True
                if self._snapshot_runtime == "restart_required":
                    # 以打开对话框时的快照为准：对话框内提示重启生效，
                    # 保持打开由用户关闭（不静默关闭、不假装已生效）。
                    if status_label is not None:
                        status_label.setText(
                            self._t("settings.restartRequired")
                        )
                else:
                    if status_label is not None:
                        status_label.setText(self._t("devices.detailSaved"))
                    self.accept()
            else:
                # 400/503（含网络 0/None）：显示服务器 error 原码，保留
                # 未保存编辑不关闭。
                error = (
                    str(data.get("error"))
                    if isinstance(data, dict) and data.get("error")
                    else f"HTTP {status}"
                )
                if status_label is not None:
                    status_label.setText(
                        self._t("desktop.zonesSaveFail") + error
                    )

    class DevicesPage(QWidget):
        """设备页：计数行 + 4 列卡片网格 + 详情/添加向导对话框。

        镜像 pages/devices.js 与 pages/device-add.js 的信息架构：计数行把
        online / detector_unavailable / offline / disabled 分开计数；
        卡片 = 画面区（有帧才贴帧，否则如实显示离线/停用/读不到）
        + 名称（状态点 + 未命名标记）+ 状态行 + 检测故障注记；
        详情对话框 = 名称/源地址（凭据隐藏）/启用开关/关注区域（只读列表
        + 「编辑圈选」按钮打开 ZonesEditorDialog）/删除（确认后删除）；
        添加向导 4 步（来源→连接测试→命名→完成）。写入成功后提示
        「重启分析服务后生效」（相机热加载第二片：响应 hot_reload=queued
        时改提示「热加载中…」），不假装已经生效。卡片状态行带
        runtime_status 时按热加载五态呈现（queued/applying/active/failed
        +error 原码/restart_required 复用 settings.restartRequired）。
        """

        def __init__(self, api, states, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self.api = api
            self.states = states
            self.rows: list[dict[str, Any]] = []
            self._load_error: str | None = None
            self.has_loaded = False
            self._build_ui()

        # ---- 文案辅助 -------------------------------------------------
        def _t(self, path: str, vars_dict=None) -> str:
            return _copy_t(self.states.copy, path, vars_dict)

        def _build_ui(self) -> None:
            outer = QVBoxLayout(self)
            outer.setContentsMargins(24, 20, 24, 20)

            head = QHBoxLayout()
            self.count_label = QLabel("", self)
            self.count_label.setStyleSheet("font-size: 14px; font-weight: 600;")
            head.addWidget(self.count_label)
            self.count_detail_label = QLabel("", self)
            self.count_detail_label.setStyleSheet("color: #A1A7B0; font-size: 13px;")
            head.addWidget(self.count_detail_label)
            head.addStretch(1)
            self.add_btn = QPushButton(self._t("devices.add"), self)
            self.add_btn.clicked.connect(self._open_add_wizard)
            head.addWidget(self.add_btn)
            outer.addLayout(head)

            self.body_label = QLabel("", self)
            self.body_label.setWordWrap(True)
            outer.addWidget(self.body_label)

            self.grid_host = QWidget(self)
            self.grid = QGridLayout(self.grid_host)
            self.grid.setContentsMargins(0, 12, 0, 0)
            self.grid.setSpacing(12)
            scroll = QScrollArea(self)
            scroll.setWidgetResizable(True)
            scroll.setWidget(self.grid_host)
            outer.addWidget(scroll, 1)

        # ---- 数据 -----------------------------------------------------
        def reload_rows(self) -> None:
            self.rows = self.api.cameras()
            self._load_error = None
            if not self.rows:
                probe = self.api.ready()
                if probe.get("status") == "unavailable":
                    self._load_error = self._t("devices.unavailable") if self._t(
                        "devices.unavailable"
                    ) != "devices.unavailable" else self._t(
                        "error.backendDownHint"
                    )
            self.has_loaded = True
            self.repaint_cards()

        def _camera_meta(self, row: dict[str, Any]) -> str:
            """镜像 devices.js metaText：状态行文案（含今天事件数/录像中）。

            相机热加载第二片：行带 runtime_status 时优先按热加载状态呈现
            ——queued/applying/active/failed 用本刀钉值词（failed 接
            runtime_error 原码，缺原码只显示「接入失败」不造码）；
            restart_required 复用既有 settings.restartRequired 词条。
            runtime_status 缺席或不在五值内 → 既有 metaText 逻辑零改动。
            """
            hot = row.get("runtime_status")
            if hot == "queued":
                return self._t(CAMERA_HOT_STATUS_QUEUED_KEY)
            if hot == "applying":
                return self._t(CAMERA_HOT_STATUS_APPLYING_KEY)
            if hot == "active":
                return self._t(CAMERA_HOT_STATUS_ACTIVE_KEY)
            if hot == "failed":
                error = row.get("runtime_error")
                failed = self._t(CAMERA_HOT_STATUS_FAILED_KEY)
                return failed + "：" + str(error) if error else failed
            if hot == "restart_required":
                return self._t("settings.restartRequired")
            status = self.states.camera_status_of(row)
            events = row.get("today_events")
            events = self._t("common.dash") if events in (None, "") else str(events)
            if status == "disabled":
                return self._t("devices.cardMetaDisabled")
            if status == "offline":
                return self._t("devices.cardMetaOffline")
            if status == "stalled":
                return self._t(
                    "devices.cardMetaStalled",
                    {"n": int(row.get("stalled_seconds") or 0)},
                )
            if row.get("recording") is True:
                return self._t("devices.cardMetaOnline", {"n": events})
            return self._t("devices.cardMetaOnlineNoRec", {"n": events})

        def _counts_line(self) -> str:
            """镜像 devices.js countsLine：分状态计数，检测不可用单列。"""
            statuses = [self.states.camera_status_of(r) for r in self.rows]
            online = statuses.count("online")
            offline = statuses.count("offline")
            disabled = statuses.count("disabled")
            detector_down = statuses.count("detector_unavailable")
            parts = [self._t("devices.countOnline", {"n": online})]
            if detector_down:
                parts.append(
                    self._t("devices.countDetectorUnavailable", {"n": detector_down})
                )
            if offline:
                parts.append(self._t("devices.countOffline", {"n": offline}))
            if disabled:
                parts.append(self._t("devices.countDisabled", {"n": disabled}))
            return " · ".join(parts)

        # ---- 渲染 -----------------------------------------------------
        def repaint_cards(self) -> None:
            while self.grid.count():
                item = self.grid.takeAt(0)
                widget = item.widget() if item else None
                if widget is not None:
                    widget.deleteLater()
            total = len(self.rows)
            self.count_label.setText(
                self._t("devices.countLine", {"total": total})
            )
            self.count_detail_label.setText(self._counts_line())
            if self._load_error:
                self.body_label.setText(self._load_error)
                return
            self.body_label.setText("")
            if not self.rows:
                self.body_label.setText(
                    self._t("devices.empty") + "\n" + self._t("devices.emptyHint")
                )
                return
            for idx, row in enumerate(self.rows):
                self.grid.addWidget(self._build_card(row), idx // 4, idx % 4)

        def _build_card(self, row: dict[str, Any]) -> QFrame:
            status = self.states.camera_status_of(row)
            card = QFrame(self)
            card.setFixedSize(280, 250)
            card.setStyleSheet(
                "QFrame { background: #1B1E24; border: 1px solid "
                "rgba(255,255,255,0.08); border-radius: 8px; }"
            )
            layout = QVBoxLayout(card)
            layout.setContentsMargins(10, 10, 10, 10)
            feed = QLabel(self._feed_text(row, status), card)
            feed.setAlignment(Qt.AlignCenter)
            feed.setFixedHeight(130)
            feed.setStyleSheet(
                "background: #101216; border-radius: 6px; color: #A1A7B0;"
            )
            if (
                row.get("frame_url")
                and status not in ("offline", "disabled")
            ):
                raw = self.api.frame_bytes(str(row.get("id") or ""))
                if raw:
                    pix = QPixmap()
                    pix.loadFromData(raw)
                    feed.setPixmap(
                        pix.scaled(
                            feed.width(), feed.height(),
                            Qt.KeepAspectRatio, Qt.SmoothTransformation,
                        )
                    )
                    feed.setText("")
            layout.addWidget(feed)
            name_label = QLabel(str(row.get("name") or row.get("id") or ""), card)
            if row.get("named") is not True and row.get("name"):
                name_label.setText(
                    name_label.text() + " · " + self._t("devices.unnamed")
                )
            name_label.setStyleSheet("font-weight: 600;")
            layout.addWidget(name_label)
            meta_label = QLabel(self._camera_meta(row), card)
            meta_label.setStyleSheet("color: #A1A7B0; font-size: 12px;")
            meta_label.setWordWrap(True)
            layout.addWidget(meta_label)
            if row.get("online") is True and (
                row.get("detector_unavailable") is True
                or row.get("monitor_only") is True
            ):
                note = row.get("detector_detail")
                note_label = QLabel(
                    self._t(
                        "state.camera.detectorUnavailable"
                        if row.get("detector_unavailable") is True
                        else "state.camera.detectorMonitorOnly"
                    )
                    + "："
                    + str(note or "")
                )
                note_label.setStyleSheet("color: #F0524F; font-size: 12px;")
                note_label.setWordWrap(True)
                layout.addWidget(note_label)
            layout.addStretch(1)
            detail_btn = QPushButton(self._t("devices.detailTitle"), card)
            detail_btn.clicked.connect(
                lambda _checked=False, r=dict(row): self._open_detail(r)
            )
            layout.addWidget(detail_btn)
            return card

        def _feed_text(self, row: dict[str, Any], status: str) -> str:
            if status == "offline":
                return self._t("state.camera.offline")
            if status == "disabled":
                return self._t("state.camera.disabled")
            return self._t("devices.readFailed")

        # ---- 详情对话框 ------------------------------------------------
        def _open_detail(self, row: dict[str, Any]) -> None:
            dialog = self._build_detail_dialog(row)
            dialog.exec()

        def _build_detail_dialog(self, row: dict[str, Any]) -> QDialog:
            camera_id = str(row.get("id") or "")
            dialog = QDialog(self)
            dialog.setWindowTitle(self._t("devices.detailTitle"))
            form = QFormLayout(dialog)
            name_input = QLineEdit(str(row.get("name") or camera_id), dialog)
            form.addRow(self._t("devices.detailName"), name_input)
            source_value = (
                str(row.get("file_mode") or "file")
                if row.get("source_kind") == "file"
                else "••••••"
            )
            source_label = QLabel(source_value, dialog)
            source_label.setText(
                source_label.text() + "  " + self._t("devices.sourceHidden")
            )
            form.addRow(self._t("devices.detailSource"), source_label)
            enabled_box = QCheckBox(self._t("devices.detailEnable"), dialog)
            enabled_box.setChecked(
                self.states.camera_status_of(row) != "disabled"
            )
            form.addRow("", enabled_box)
            zones = self.api.zones(camera_id) or {}
            zone_list = zones.get("zones") if isinstance(zones, dict) else None
            zone_rows = zone_list if isinstance(zone_list, list) else []
            zones_label = QLabel(self._zones_list_text(zone_rows), dialog)
            zones_label.setWordWrap(True)
            form.addRow(self._t("devices.detailZones"), zones_label)
            zones_edit_btn = QPushButton(self._t("desktop.zonesEdit"), dialog)
            zones_edit_btn.clicked.connect(
                lambda: self._open_zones_editor(dialog, camera_id, zones_label)
            )
            form.addRow("", zones_edit_btn)
            buttons = QHBoxLayout()
            delete_btn = QPushButton(self._t("devices.detailDelete"), dialog)
            delete_btn.clicked.connect(
                lambda: self._delete_camera(dialog, camera_id)
            )
            buttons.addWidget(delete_btn)
            buttons.addStretch(1)
            save_btn = QPushButton(self._t("common.save"), dialog)
            save_btn.clicked.connect(
                lambda: self._save_camera(
                    dialog, camera_id, name_input.text(), enabled_box.isChecked()
                )
            )
            buttons.addWidget(save_btn)
            form.addRow(buttons)
            return dialog

        def _zones_list_text(self, zone_rows: list[Any]) -> str:
            """详情对话框关注区域只读列表文本（有区域逐行「名称 (格数)」）。"""
            if zone_rows:
                return "\n".join(
                    str(z.get("name") or z.get("id") or "—")
                    + f" ({len(z.get('cells') or [])})"
                    for z in zone_rows
                    if isinstance(z, dict)
                )
            return self._t("devices.detailZonesHint")

        def _build_zones_editor(self, camera_id: str) -> "ZonesEditorDialog":
            """构建圈选编辑器对话框（测试直接调用；入口按钮经 _open_zones_editor）。"""
            return ZonesEditorDialog(self.api, camera_id, self.states, self)

        def _open_zones_editor(
            self, parent_dialog: QDialog, camera_id: str, zones_label: QLabel
        ) -> None:
            """打开圈选编辑器；保存成功关闭后重读一次刷新只读列表（如实回读）。"""
            editor = self._build_zones_editor(camera_id)
            editor.exec()
            if editor.was_saved:
                zones = self.api.zones(camera_id) or {}
                zone_list = (
                    zones.get("zones") if isinstance(zones, dict) else None
                )
                zone_rows = zone_list if isinstance(zone_list, list) else []
                zones_label.setText(self._zones_list_text(zone_rows))

        def _save_camera(
            self, dialog: QDialog, camera_id: str, name: str, enabled: bool
        ) -> None:
            status, data = self.api.update_camera(
                {"id": camera_id, "name": name or camera_id, "enabled": enabled}
            )
            if status == 200:
                restart = bool(isinstance(data, dict) and data.get("restart_required"))
                self.body_label.setText(
                    self._t("settings.restartRequired")
                    if restart
                    else self._t("devices.detailSaved")
                )
                dialog.accept()
                self.reload_rows()
            else:
                self.body_label.setText(self._t("devicesAdd.saveFail"))

        def _delete_camera(self, dialog: QDialog, camera_id: str) -> None:
            if getattr(self, "confirm_delete", True):
                confirm = QMessageBox.question(
                    self,
                    self._t("devices.detailDelete"),
                    self._t("devices.detailDeleteConfirm"),
                )
                if confirm != QMessageBox.Yes:
                    return
            status, _data = self.api.delete_camera(camera_id)
            if status == 200:
                self.body_label.setText(self._t("settings.restartRequired"))
                dialog.accept()
                self.reload_rows()
            else:
                self.body_label.setText(self._t("devicesAdd.saveFail"))

        # ---- 添加向导（4 步） ------------------------------------------
        def _open_add_wizard(self) -> None:
            wizard = self._build_add_wizard()
            wizard.exec()

        def _build_add_wizard(self) -> QDialog:
            wizard = QDialog(self)
            wizard.setWindowTitle(self._t("devicesAdd.title"))
            layout = QVBoxLayout(wizard)
            step = {"index": 1}
            source = {"kind": "network"}
            test_result = {"ok": False, "text": ""}

            step_bar = QLabel("", wizard)
            layout.addWidget(step_bar)
            body = QVBoxLayout()
            layout.addLayout(body)
            footer = QHBoxLayout()
            back_btn = QPushButton(self._t("common.cancel"), wizard)
            next_btn = QPushButton(self._t("devicesAdd.nextTest"), wizard)
            footer.addStretch(1)
            footer.addWidget(back_btn)
            footer.addWidget(next_btn)
            layout.addLayout(footer)

            address_input = QLineEdit(wizard)
            address_input.setPlaceholderText(
                self._t("devicesAdd.addressPlaceholder")
            )
            file_input = QLineEdit(wizard)
            file_input.setPlaceholderText(self._t("devicesAdd.filePlaceholder"))
            local_input = QLineEdit(wizard)
            local_input.setPlaceholderText(self._t("devicesAdd.localPlaceholder"))
            name_input = QLineEdit(wizard)
            privacy = QLabel(self._t("devicesAdd.addressPrivacy"), wizard)
            privacy.setWordWrap(True)
            protocol_hint = QLabel(self._t("devicesAdd.protocolHint"), wizard)
            protocol_hint.setWordWrap(True)
            test_label = QLabel(self._t("devicesAdd.testIdle"), wizard)
            test_label.setWordWrap(True)
            error_label = QLabel("", wizard)
            error_label.setWordWrap(True)
            error_label.setStyleSheet("color: #EF4444;")
            done_label = QLabel(self._t("settings.restartRequired"), wizard)
            done_label.setWordWrap(True)

            radio_network = QRadioButton(self._t("devicesAdd.sourceNetwork"), wizard)
            radio_local = QRadioButton(self._t("devicesAdd.sourceLocal"), wizard)
            radio_file = QRadioButton(self._t("devicesAdd.sourceFile"), wizard)
            radio_network.setChecked(True)

            _source_kind_map = {
                "network": "rtsp",
                "local": "camera",
                "file": "file",
            }

            def build_source_payload() -> dict[str, str]:
                kind = source["kind"]
                api_kind = _source_kind_map.get(kind, "rtsp")
                if kind == "network":
                    src = address_input.text().strip()
                elif kind == "local":
                    src = local_input.text().strip() or "0"
                else:
                    src = file_input.text().strip()
                return {
                    "source_kind": api_kind,
                    "source": src,
                }

            def format_api_error(status: int, data: Any, fallback_key: str) -> str:
                detail = ""
                if isinstance(data, dict):
                    reason = (
                        data.get("reason")
                        or data.get("error")
                        or data.get("detail")
                    )
                    if isinstance(reason, str) and reason.strip():
                        detail = reason.strip()
                    elif isinstance(data.get("reasons"), list) and data["reasons"]:
                        detail = ", ".join(str(r) for r in data["reasons"] if r)
                base = (
                    self._t("error.unreadable")
                    if status == 0 and not detail
                    else self._t(fallback_key)
                )
                if detail:
                    return f"{base} ({detail})"
                if status and status != 200:
                    return f"{base} (HTTP {status})"
                return base

            def pick_source(kind: str, checked: bool) -> None:
                if checked:
                    source["kind"] = kind

            radio_network.toggled.connect(
                lambda checked: pick_source("network", checked)
            )
            radio_local.toggled.connect(
                lambda checked: pick_source("local", checked)
            )
            radio_file.toggled.connect(
                lambda checked: pick_source("file", checked)
            )

            def paint_step() -> None:
                index = step["index"]
                step_bar.setText(
                    self._t(
                        "devicesAdd.stepOf", {"i": index, "n": 4}
                    )
                    + " · "
                    + self._t(f"devicesAdd.step{['Source', 'Test', 'Name', 'Done'][index - 1]}")
                )
                for widget in (
                    radio_network, radio_local, radio_file,
                    address_input, file_input, local_input,
                    privacy, protocol_hint, test_label, name_input,
                    error_label, done_label,
                ):
                    widget.setParent(None)
                    widget.hide()
                body.addWidget(test_label)
                test_label.hide()
                if index == 1:
                    for widget in (
                        radio_network, radio_local, radio_file,
                        address_input, file_input, local_input,
                        privacy, protocol_hint,
                    ):
                        body.addWidget(widget)
                        widget.show()
                    address_input.setVisible(source["kind"] == "network")
                    file_input.setVisible(source["kind"] == "file")
                    local_input.setVisible(source["kind"] == "local")
                    back_btn.setText(self._t("common.cancel"))
                    next_btn.setText(self._t("devicesAdd.nextTest"))
                    next_btn.setEnabled(True)
                elif index == 2:
                    body.addWidget(test_label)
                    test_label.show()
                    back_btn.setText(self._t("common.cancel"))
                    next_btn.setText(self._t("devicesAdd.nextName"))
                    next_btn.setEnabled(test_result["ok"])
                elif index == 3:
                    body.addWidget(name_input)
                    name_input.show()
                    if error_label.text():
                        body.addWidget(error_label)
                        error_label.show()
                    back_btn.setText(self._t("common.cancel"))
                    next_btn.setText(self._t("common.save"))
                    next_btn.setEnabled(True)
                else:
                    body.addWidget(done_label)
                    done_label.show()
                    back_btn.setText(self._t("common.cancel"))
                    next_btn.setText(self._t("common.save"))
                    next_btn.setEnabled(False)

            def run_test() -> None:
                test_label.setText(self._t("devicesAdd.testing"))
                payload = build_source_payload()
                status, data = self.api.probe_camera(payload)
                if status == 200 and isinstance(data, dict) and data.get("ok"):
                    width = data.get("width")
                    height = data.get("height")
                    if width and height:
                        test_result["text"] = self._t(
                            "devicesAdd.testOk", {"w": width, "h": height}
                        )
                    else:
                        test_result["text"] = self._t("devicesAdd.testOkNoResolution")
                    test_result["ok"] = True
                else:
                    test_result["ok"] = False
                    test_result["text"] = format_api_error(
                        status, data, "devicesAdd.testFail"
                    )
                test_label.setText(test_result["text"])
                next_btn.setEnabled(test_result["ok"])

            def advance() -> None:
                index = step["index"]
                if index == 1:
                    step["index"] = 2
                    run_test()
                elif index == 2:
                    if test_result["ok"]:
                        error_label.setText("")
                        step["index"] = 3
                elif index == 3:
                    src_payload = build_source_payload()
                    status, data = self.api.create_camera(
                        {
                            "id": name_input.text().strip() or "camera",
                            "name": name_input.text().strip(),
                            "enabled": True,
                            "source_kind": src_payload["source_kind"],
                            "source": src_payload["source"],
                        }
                    )
                    ok = (
                        status == 200
                        and isinstance(data, dict)
                        and data.get("ok") is True
                    )
                    if ok:
                        error_label.setText("")
                        # 相机热加载第二片：完成步提示按响应 hot_reload
                        # 择词——"queued" → 热加载中提示（词表
                        # desktop.cameraHotQueued）；其余（含
                        # restart_required 与缺席）→ 既有重启生效词条。
                        done_label.setText(
                            self._t(CAMERA_HOT_STATUS_QUEUED_KEY)
                            if data.get("hot_reload") == "queued"
                            else self._t("settings.restartRequired")
                        )
                        step["index"] = 4
                        self.reload_rows()
                    else:
                        error_label.setText(
                            format_api_error(status, data, "devicesAdd.saveFail")
                        )
                paint_step()

            back_btn.clicked.connect(lambda: wizard.reject())
            next_btn.clicked.connect(advance)
            radio_network.toggled.connect(lambda _checked=False: paint_step())
            radio_local.toggled.connect(lambda _checked=False: paint_step())
            radio_file.toggled.connect(lambda _checked=False: paint_step())
            paint_step()
            wizard._wizard_refs = {
                "step_bar": step_bar,
                "next_btn": next_btn,
                "advance": advance,
                "address_input": address_input,
                "local_input": local_input,
                "file_input": file_input,
                "radio_network": radio_network,
                "radio_local": radio_local,
                "radio_file": radio_file,
                "name_input": name_input,
                "test_label": test_label,
                "error_label": error_label,
                "done_label": done_label,
            }
            return wizard

    return DevicesPage


def get_devices_page_class():
    """延迟导入 PySide6 并返回 DevicesPage 类。"""
    return _create_devices_page_class()


def _create_settings_page_class():
    """延迟导入 PySide6 构建 SettingsPage（镜像 pages/settings.js 六分区）。"""
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import (
        QCheckBox,
        QComboBox,
        QFormLayout,
        QFrame,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QListWidget,
        QPushButton,
        QScrollArea,
        QSpinBox,
        QStackedWidget,
        QVBoxLayout,
        QWidget,
    )

    SECTION_KEYS = (
        "understanding",
        "storage",
        "notify",
        "rules",
        "facts",
        "general",
    )
    SECTION_TITLE_KEYS = {
        "understanding": "settings.understandingTitle",
        "storage": "settings.storageTitle",
        "notify": "settings.notifyTitle",
        "rules": "settings.rulesTitle",
        "facts": "settings.factsTitle",
        "general": "settings.generalTitle",
    }
    SECTION_NAV_KEYS = {
        "understanding": "settings.navUnderstanding",
        "storage": "settings.navStorage",
        "notify": "settings.navNotify",
        "rules": "settings.navRules",
        "facts": "settings.navFacts",
        "general": "settings.navGeneral",
    }

    class SettingsPage(QWidget):
        """设置页：左侧六分区导航 + 右侧分区内容（镜像 pages/settings.js）。

        - understanding：本地/云端/关闭三选卡的呈现（当前模式标记）+ 云端
          字段只读（provider/apiKey/限额/同意）——写路径走 /api/config，
          本刀不做（后续刀），不做假开关。
        - storage：录像开关 + 保留天数 + 容量上限（可空=不封顶）+ 用量行
          + 数据目录（真实 open-data-dir）+ 清理（预览确认后真清理）；
          变更即经 save_settings 写 record_enabled/retention_days/
          record_cap_gb。
        - notify：桌面通知如实「暂不可用」；提醒级别三选 chip 真实写
          notify.push；webhook/mqtt 状态标签；发送测试按钮。
        - rules/facts：规则与场所常识列表（copy.js 空态）+ 添加/删除真实
          端点。
        - general：外观主题三选（本刀置灰，主题切换为后续刀）+ aboutLine。
          通用分区末尾追加「文件分析运行」块（解法⑤）：源片路径输入（默认
          空，用户粘贴）→ 运行并排列表（每运行两行：run_index·
          config_fingerprint / state·source_state）+ 显式重跑
          （COPY.desktop.reanalyze，同步长调用在工作线程执行，经信号回主
          线程刷新）。节名无 copy.js 键，块标题由运行状态行本身承载信息；
          「运行列表」按钮复用 COPY.common.refresh。
        - 高级子页入口：设置页底部「分隔线 + 高级 ›」按钮
          （objectName=SettingsAdvancedBtn，词条 settings.navAdvanced）；
          点击经 navigate_to_advanced 注入回调切主窗第 7 页（index 6，
          AdvancedPage），settings 导航保持高亮（子页语义）。
        """

        # 重跑完成信号（工作线程 → 主线程；payload 为 (status, data) 元组）
        reanalyze_done = Signal(object)

        def __init__(self, api, states, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self.api = api
            self.states = states
            self.view: dict[str, Any] = {}
            self.usage: dict[str, Any] = {}
            self.rules: dict[str, Any] = {}
            self.facts: dict[str, Any] = {}
            self.has_loaded = False
            self._reanalyze_running = False
            self.reanalyze_done.connect(self._on_reanalyze_done)
            self._build_ui()

        def _t(self, path: str, vars_dict: dict[str, Any] | None = None) -> str:
            return _copy_t(self.states.copy, path, vars_dict)

        def _build_ui(self) -> None:
            outer = QVBoxLayout(self)
            outer.setContentsMargins(24, 20, 24, 20)
            body = QHBoxLayout()
            self.section_list = QListWidget(self)
            self.section_list.setFixedWidth(200)
            for key in SECTION_KEYS:
                self.section_list.addItem(self._t(SECTION_NAV_KEYS[key]))
            self.section_list.currentRowChanged.connect(self._switch_section)
            body.addWidget(self.section_list)
            self.section_stack = QStackedWidget(self)
            body.addWidget(self.section_stack, 1)
            outer.addLayout(body, 1)

            # ---- 高级子页入口（设置页底部：分隔线 + 「高级 ›」按钮） ----
            # 点击经 navigate_to_advanced 注入回调切主窗 content_stack 第 7
            # 页（index 6）；回调由 MainWindow 装配注入（与
            # EventsPage.navigate_to_events 同构），未注入时不动作。
            self.navigate_to_advanced: Callable[[], None] | None = None
            separator = QFrame(self)
            separator.setFrameShape(QFrame.Shape.HLine)
            separator.setStyleSheet("background-color: rgba(255, 255, 255, 0.08);")
            separator.setFixedHeight(1)
            outer.addWidget(separator)
            adv_row = QHBoxLayout()
            self.advanced_btn = QPushButton(
                self._t("settings.navAdvanced") + " ›", self
            )
            self.advanced_btn.setObjectName("SettingsAdvancedBtn")
            self.advanced_btn.clicked.connect(self._open_advanced)
            adv_row.addWidget(self.advanced_btn)
            adv_row.addStretch(1)
            outer.addLayout(adv_row)
            self._section_bodies: dict[str, QVBoxLayout] = {}
            self._section_hosts: dict[str, QWidget] = {}
            for key in SECTION_KEYS:
                host = QWidget(self)
                layout = QVBoxLayout(host)
                layout.setContentsMargins(0, 0, 0, 0)
                title = QLabel(self._t(SECTION_TITLE_KEYS[key]), host)
                title.setStyleSheet("font-size: 16px; font-weight: 600;")
                layout.addWidget(title)
                body_host = QWidget(host)
                self._section_bodies[key] = QVBoxLayout(body_host)
                scroll = QScrollArea(host)
                scroll.setWidgetResizable(True)
                scroll.setFrameShape(QFrame.Shape.NoFrame)
                scroll.setWidget(body_host)
                layout.addWidget(scroll, 1)
                self.section_stack.addWidget(host)
            self._section_forms: dict[str, QFormLayout] = {}
            for key in SECTION_KEYS:
                form = QFormLayout()
                self._section_bodies[key].addLayout(form)
                self._section_forms[key] = form

            # ---- 文件分析运行（解法⑤，通用分区末尾追加；无节名键） ----
            analyze_row = QHBoxLayout()
            analyze_row.setSpacing(8)
            self._analyze_path_input = QLineEdit()
            self._analyze_reanalyze_btn = QPushButton(
                self._t("desktop.reanalyze")
            )
            self._analyze_reanalyze_btn.setObjectName("LayoutBtn")
            self._analyze_reanalyze_btn.clicked.connect(self._start_reanalyze)
            self._analyze_runs_btn = QPushButton(self._t("common.refresh"))
            self._analyze_runs_btn.setObjectName("LayoutBtn")
            self._analyze_runs_btn.clicked.connect(self._load_analyze_runs)
            analyze_row.addWidget(self._analyze_path_input, 1)
            analyze_row.addWidget(self._analyze_reanalyze_btn)
            analyze_row.addWidget(self._analyze_runs_btn)
            self._analyze_runs_label = QLabel("")
            self._analyze_runs_label.setWordWrap(True)
            self._analyze_runs_label.setStyleSheet(
                "color: #A1A7B0; font-size: 12px;"
            )
            self._section_bodies["general"].addLayout(analyze_row)
            self._section_bodies["general"].addWidget(self._analyze_runs_label)

        def _switch_section(self, row: int) -> None:
            if 0 <= row < len(SECTION_KEYS):
                self.section_stack.setCurrentIndex(row)

        def _open_advanced(self) -> None:
            """「高级 ›」点击：经 MainWindow 注入回调切高级子页（index 6）。"""
            navigate = self.navigate_to_advanced
            if callable(navigate):
                navigate()

        @staticmethod
        def _bytes_label(value: Any) -> str:
            try:
                size = float(value)
            except (TypeError, ValueError):
                return "—"
            for unit in ("B", "KB", "MB", "GB", "TB"):
                if size < 1024 or unit == "TB":
                    return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
                size /= 1024.0
            return "—"

        def load_settings(self) -> None:
            self.view = self.api.settings_view()
            self.usage = self.api.storage_usage()
            self.rules = self.api.rules_view()
            self.facts = self.api.venue_facts()
            self.has_loaded = True
            self._render()

        def _status_flash(self, text: str) -> None:
            self._flash_label.setText(text)

        def _save_settings(self, payload: dict[str, Any]) -> None:
            status, data = self.api.save_settings(payload)
            if status == 200 and isinstance(data, dict) and data.get("ok") is True:
                self._status_flash(self._t("settings.restartRequired"))
            else:
                self._status_flash(self._t("error.unreadable"))

        def _clear_form(self, key: str) -> None:
            form = self._section_forms[key]
            while form.count():
                item = form.takeAt(0)
                widget = item.widget() if item else None
                if widget is not None:
                    widget.deleteLater()

        def _understanding_provider_label(self, model: Any) -> str:
            code = str(model or "").lower()
            for key in ("deepseek", "zhipu", "dashscope", "ark", "moonshot", "custom"):
                if key in code:
                    return self._t(f"settings.providerNames.{key}")
            return self._t("settings.providerUnknown")

        def _render(self) -> None:
            storage = (
                self.view.get("storage")
                if isinstance(self.view.get("storage"), dict)
                else {}
            )
            notify = (
                self.view.get("notify")
                if isinstance(self.view.get("notify"), dict)
                else {}
            )
            understanding = (
                self.view.get("understanding")
                if isinstance(self.view.get("understanding"), dict)
                else {}
            )
            cameras = (
                self.view.get("cameras")
                if isinstance(self.view.get("cameras"), list)
                else []
            )
            mode = str(understanding.get("mode") or "off")

            # ---- understanding：本地 / 云端 / 关闭 三选卡（只读呈现） ----
            form = self._section_forms["understanding"]
            self._clear_form("understanding")
            current_row = {"row": 0}
            for key, title_key, hint_key in (
                ("local", "settings.optionLocal", "settings.optionLocalHint"),
                ("cloud", "settings.optionCloud", "settings.optionCloudHint"),
                ("off", "settings.optionOff", "settings.optionOffHint"),
            ):
                mark = "● " if mode == key else "○ "
                row_label = QLabel(
                    mark + self._t(title_key) + " —— " + self._t(hint_key)
                )
                row_label.setWordWrap(True)
                form.addRow(row_label)
                current_row["row"] += 1
            dash = self._t("common.dash")
            if mode == "cloud":
                provider_value = (
                    self._understanding_provider_label(understanding.get("model"))
                    if understanding.get("model")
                    else dash
                )
                form.addRow(self._t("settings.provider"), QLabel(provider_value))
                provider_note = QLabel(
                    self._t(
                        "settings.providerNote",
                        {"date": understanding.get("provider_verified_at") or dash},
                    )
                )
                provider_note.setWordWrap(True)
                form.addRow(provider_note)
                form.addRow(
                    self._t("settings.apiKey"),
                    QLabel(
                        self._t("settings.apiKeySaved")
                        if understanding.get("key_saved") is True
                        else self._t("settings.apiKeyMissing")
                    ),
                )
                limit_unit = self._t("settings.limitUnit")
                hour_val = understanding.get("hour_limit")
                form.addRow(
                    self._t("settings.limitHour"),
                    QLabel(
                        f"{hour_val if hour_val is not None else dash} {limit_unit}"
                    ),
                )
                day_val = understanding.get("day_limit")
                form.addRow(
                    self._t("settings.limitDay"),
                    QLabel(
                        f"{day_val if day_val is not None else dash} {limit_unit}"
                    ),
                )
                consent_prefix = "✓ " if understanding.get("consent") is True else ""
                consent_label = QLabel(
                    consent_prefix
                    + self._t("settings.consent")
                    + " "
                    + self._t("settings.consentOnce")
                )
                consent_label.setWordWrap(True)
                form.addRow(consent_label)

            # ---- storage：录像开关 + 保留天数 + 容量上限 + 用量/清理 ----
            form = self._section_forms["storage"]
            self._clear_form("storage")
            self._record_enabled = QCheckBox(self._t("settings.recordToggle"))
            self._record_enabled.setChecked(storage.get("record_enabled") is True)
            self._record_enabled.toggled.connect(self._save_record_enabled)
            form.addRow(self._record_enabled)
            if storage.get("record_enabled") is not True:
                off_hint = QLabel(self._t("settings.recordOffHint"))
                off_hint.setWordWrap(True)
                form.addRow(off_hint)
            self._retention_spin = QSpinBox()
            self._retention_spin.setRange(1, 3650)
            self._retention_spin.setValue(int(storage.get("retention_days") or 0) or 30)
            form.addRow(self._t("settings.retention"), self._retention_spin)
            self._cap_gb_spin = QSpinBox()
            self._cap_gb_spin.setRange(0, 1024 * 1024)
            cap_value = storage.get("record_cap_gb")
            self._cap_gb_spin.setValue(int(cap_value) if cap_value else 0)
            self._cap_gb_spin.setSpecialValueText(self._t("settings.capUnlimited"))
            form.addRow(self._t("settings.capGb"), self._cap_gb_spin)
            hint = QLabel(self._t("settings.retentionHint"))
            hint.setWordWrap(True)
            form.addRow(hint)
            usage = (
                storage.get("usage") if isinstance(storage.get("usage"), dict) else {}
            )
            used = usage.get("used")
            usage_text = (
                self._t(
                    "settings.usageValue",
                    {"size": self._bytes_label(used),
                     "free": self._bytes_label(usage.get("free"))},
                )
                if used is not None
                else self._t("settings.usageUnknown")
            )
            form.addRow(self._t("settings.usage"), QLabel(usage_text))
            data_dir = QLabel(str(usage.get("path") or dash))
            form.addRow(self._t("settings.dataDir"), data_dir)
            actions = QHBoxLayout()
            open_dir_btn = QPushButton(self._t("settings.openDataDir"))
            open_dir_btn.clicked.connect(self._open_data_dir)
            actions.addWidget(open_dir_btn)
            cleanup_btn = QPushButton(self._t("settings.cleanup"))
            cleanup_btn.clicked.connect(self._run_cleanup)
            actions.addWidget(cleanup_btn)
            actions.addStretch(1)
            form.addRow(actions)
            save_btn = QPushButton(self._t("common.save"))
            save_btn.clicked.connect(self._save_storage_fields)
            form.addRow(save_btn)

            # ---- notify：级别三选 chip 真实写 + webhook/mqtt 状态 ----
            form = self._section_forms["notify"]
            self._clear_form("notify")
            form.addRow(
                self._t("settings.desktopNotify") + " —— "
                + self._t("settings.desktopNotifyHint"),
                QLabel(self._t("settings.desktopNotifyOff")),
            )
            chips = QHBoxLayout()
            current_push = str(notify.get("push") or "auto")
            self._push_buttons: dict[str, QPushButton] = {}
            for value, label_key in (
                ("auto", "settings.levelNormal"),
                ("objects", "settings.levelQuiet"),
                ("rules", "settings.levelUrgent"),
            ):
                btn = QPushButton(self._t(label_key))
                btn.setCheckable(True)
                btn.setChecked(current_push == value)
                btn.clicked.connect(
                    lambda _checked=False, v=value: self._save_notify_push(v)
                )
                chips.addWidget(btn)
                self._push_buttons[value] = btn
            chips.addStretch(1)
            form.addRow(self._t("settings.level"), chips)
            form.addRow(
                self._t("settings.webhook"),
                QLabel(
                    self._t("settings.apiKeySaved")
                    if notify.get("webhook") is True
                    else self._t("settings.desktopNotifyOff")
                ),
            )
            form.addRow(
                self._t("settings.mqtt"),
                QLabel(
                    self._t("settings.apiKeySaved")
                    if notify.get("mqtt") is True
                    else self._t("settings.desktopNotifyOff")
                ),
            )

            # ---- rules：添加行 + 列表（copy.js 空态） ----
            form = self._section_forms["rules"]
            self._clear_form("rules")
            intro = QLabel(self._t("settings.rulesIntro"))
            intro.setWordWrap(True)
            form.addRow(intro)
            self._rule_camera_combo = QComboBox()
            for cam in cameras:
                if isinstance(cam, dict) and cam.get("id"):
                    self._rule_camera_combo.addItem(
                        str(cam.get("name") or cam.get("id")), str(cam.get("id"))
                    )
            self._rule_class_combo = QComboBox()
            for value, key in (
                ("object", "cat.object"),
                ("person", "cat.person"),
                ("vehicle", "cat.vehicle"),
                ("animal", "cat.animal"),
            ):
                self._rule_class_combo.addItem(self._t(key), value)
            self._rule_template_combo = QComboBox()
            for value, key in (
                ("enter-dwell", "settings.ruleTemplateObject"),
                ("loiter", "settings.ruleTemplateVehicle"),
                ("immediate", "settings.ruleTemplateScene"),
            ):
                self._rule_template_combo.addItem(self._t(key), value)
            add_row = QHBoxLayout()
            add_row.addWidget(self._rule_camera_combo)
            add_row.addWidget(self._rule_class_combo)
            add_row.addWidget(self._rule_template_combo)
            rule_add_btn = QPushButton(self._t("settings.ruleAdd"))
            rule_add_btn.clicked.connect(self._add_rule)
            add_row.addWidget(rule_add_btn)
            add_row.addStretch(1)
            form.addRow(add_row)
            self._rules_list_label = QLabel(self._rules_list_text())
            self._rules_list_label.setWordWrap(True)
            form.addRow(self._rules_list_label)

            # ---- facts：添加行 + 列表（copy.js 空态） ----
            form = self._section_forms["facts"]
            self._clear_form("facts")
            facts_intro = QLabel(self._t("settings.factsIntro"))
            facts_intro.setWordWrap(True)
            form.addRow(facts_intro)
            self._fact_input = QLineEdit()
            self._fact_input.setPlaceholderText(
                self._t("settings.factTextPlaceholder")
            )
            self._fact_camera_combo = QComboBox()
            self._fact_camera_combo.addItem(self._t("settings.factCameraAll"), "")
            for cam in cameras:
                if isinstance(cam, dict) and cam.get("id"):
                    self._fact_camera_combo.addItem(
                        str(cam.get("name") or cam.get("id")), str(cam.get("id"))
                    )
            fact_add_btn = QPushButton(self._t("settings.factsAdd"))
            fact_add_btn.clicked.connect(self._add_fact)
            fact_row = QHBoxLayout()
            fact_row.addWidget(self._fact_input, 1)
            fact_row.addWidget(self._fact_camera_combo)
            fact_row.addWidget(fact_add_btn)
            form.addRow(fact_row)
            self._facts_list_label = QLabel(self._facts_list_text())
            self._facts_list_label.setWordWrap(True)
            form.addRow(self._facts_list_label)

            # ---- general：主题三选置灰（后续刀） + aboutLine ----
            form = self._section_forms["general"]
            self._clear_form("general")
            theme_row = QHBoxLayout()
            for label_key in (
                "settings.themeSystem",
                "settings.themeDark",
                "settings.themeLight",
            ):
                theme_btn = QPushButton(self._t(label_key))
                theme_btn.setEnabled(False)
                theme_row.addWidget(theme_btn)
            theme_row.addStretch(1)
            form.addRow(self._t("settings.theme"), theme_row)
            theme_hint = QLabel(self._t("settings.themeHint"))
            theme_hint.setWordWrap(True)
            form.addRow(theme_hint)
            form.addRow(self._t("settings.aboutLine"), QLabel(
                self._t("settings.aboutLine")))

            self._flash_label = QLabel("", self)
            self._flash_label.setStyleSheet("color: #A1A7B0;")
            self._section_bodies["general"].addWidget(self._flash_label)
            self.section_list.setCurrentRow(0)

        # ---- storage 行为 ------------------------------------------------
        def _save_record_enabled(self, enabled: bool) -> None:
            self._save_settings({"storage": {"record_enabled": bool(enabled)}})
            self.load_settings()

        def _save_storage_fields(self) -> None:
            cap = self._cap_gb_spin.value()
            self._save_settings(
                {
                    "storage": {
                        "record_enabled": self._record_enabled.isChecked(),
                        "retention_days": int(self._retention_spin.value()),
                        "record_cap_gb": cap if cap > 0 else None,
                    }
                }
            )

        def _open_data_dir(self) -> None:
            self.api.open_data_dir()

        def _run_cleanup(self) -> None:
            status, preview = self.api.cleanup_preview()
            if status != 200 or not isinstance(preview, dict):
                self._status_flash(self._t("error.unreadable"))
                return
            confirm = QMessageBox.question(
                self,
                self._t("settings.cleanup"),
                self._t(
                    "settings.cleanupPreview",
                    {"n": preview.get("events") or 0,
                     "size": self._bytes_label(preview.get("bytes") or 0)},
                ),
            )
            if confirm != QMessageBox.Yes:
                return
            token = preview.get("confirmation_token")
            status, result = self.api.cleanup_confirm(token)
            if status == 200 and isinstance(result, dict):
                self._status_flash(
                    self._t("settings.cleanupDone",
                            {"n": result.get("events") or 0})
                )
                self.load_settings()
            else:
                stale = status == 409
                self._status_flash(
                    self._t("settings.cleanupStale")
                    if stale
                    else self._t("error.unreadable")
                )

        # ---- notify 行为 --------------------------------------------------
        def _save_notify_push(self, value: str) -> None:
            for key, btn in self._push_buttons.items():
                btn.setChecked(key == value)
            self._save_settings({"notify": {"push": value}})

        # ---- rules 行为 ---------------------------------------------------
        def _rules_list_text(self) -> str:
            rules = (
                self.rules.get("rules")
                if isinstance(self.rules.get("rules"), list)
                else []
            )
            if not rules:
                return (
                    self._t("settings.rulesEmpty") + "\n"
                    + self._t("settings.rulesEmptyHint")
                )
            lines = []
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                lines.append(
                    f"{rule.get('camera_name')} · "
                    f"{rule.get('zone_name') or rule.get('zone_id')} · "
                    f"{rule.get('cls')} · {rule.get('template')} · "
                    f"{rule.get('severity')}"
                )
            return "\n".join(lines)

        def _add_rule(self) -> None:
            camera = self._rule_camera_combo.currentData()
            if not camera:
                return
            status, _data = self.api.save_rule(
                {
                    "camera": camera,
                    "cls": self._rule_class_combo.currentData(),
                    "template": self._rule_template_combo.currentData(),
                }
            )
            if status == 200:
                self._status_flash(self._t("settings.restartRequired"))
                self.load_settings()
            else:
                self._status_flash(self._t("error.unreadable"))

        # ---- facts 行为 ---------------------------------------------------
        def _facts_list_text(self) -> str:
            facts = (
                self.facts.get("facts")
                if isinstance(self.facts.get("facts"), list)
                else []
            )
            if not facts:
                return self._t("settings.factsEmpty")
            lines = []
            for fact in facts:
                if not isinstance(fact, dict):
                    continue
                lines.append(
                    f"{fact.get('value') or fact.get('key')} · "
                    + (str(fact.get("camera_id"))
                       or self._t("settings.factCameraAll"))
                )
            return "\n".join(lines)

        def _add_fact(self) -> None:
            text = self._fact_input.text().strip()
            if not text:
                return
            status, _data = self.api.add_fact(
                {
                    "key": text[:40],
                    "value": text,
                    "camera_id": self._fact_camera_combo.currentData() or None,
                    "ttl_days": 0,
                }
            )
            if status == 200:
                self._fact_input.setText("")
                self._status_flash(self._t("common.save"))
                self.load_settings()
            else:
                self._status_flash(self._t("error.unreadable"))

        # ---- 文件分析运行（reanalyze 长调用在工作线程，不阻塞 UI） ---------
        def _load_analyze_runs(self) -> None:
            """按当前输入的源片路径拉取全部分析运行（同步短调用 GET）。"""
            path = self._analyze_path_input.text().strip()
            if not path:
                return
            self._render_analyze_runs(self.api.analyze_runs(path))

        def _render_analyze_runs(self, data: dict[str, Any] | None) -> None:
            """每运行两行并排：run_index·config_fingerprint / state·source_state。"""
            runs = data.get("runs") if isinstance(data, dict) else None
            lines: list[str] = []
            if isinstance(runs, list):
                for run in runs:
                    if not isinstance(run, dict):
                        continue
                    lines.append(
                        f"#{run.get('run_index')} · {run.get('config_fingerprint')}"
                    )
                    lines.append(f"{run.get('state')} · {run.get('source_state')}")
            self._analyze_runs_label.setText("\n".join(lines))

        def _start_reanalyze(self) -> None:
            """显式重跑：POST reanalyze（同步长调用）→ 工作线程执行。

            桌面只持有源片路径；camera_id 不传，由后端按身份换算。完成后经
            reanalyze_done 信号回主线程刷新运行列表。
            """
            if self._reanalyze_running:
                return
            path = self._analyze_path_input.text().strip()
            if not path:
                return
            self._reanalyze_running = True
            self._analyze_reanalyze_btn.setEnabled(False)
            self._analyze_runs_label.setText(self._t("common.loading"))

            def _worker() -> None:
                try:
                    result = self.api.reanalyze(path)
                except Exception:  # noqa: BLE001
                    result = (0, None)
                self.reanalyze_done.emit(result)

            threading.Thread(target=_worker, daemon=True).start()

        def _on_reanalyze_done(self, result: object) -> None:
            self._reanalyze_running = False
            self._analyze_reanalyze_btn.setEnabled(True)
            if isinstance(result, tuple) and len(result) == 2:
                status, data = result
            else:
                status, data = 0, None
            if status == 200 and isinstance(data, dict):
                self._load_analyze_runs()
            else:
                self._analyze_runs_label.setText(self._t("error.unreadable"))

    return SettingsPage

    return SettingsPage


def get_settings_page_class():
    """延迟导入 PySide6 并返回 SettingsPage 类。"""
    return _create_settings_page_class()


def _create_advanced_page_class():
    """延迟导入 PySide6 构建 AdvancedPage（设置高级子页，镜像 pages/advanced.js）。

    首刀范围（四节，上下 QScrollArea 内依次，每节一张 DetailBlock 同款卡）：
    - 运行状态（advanced.statusTitle）：客户端 uptime（页面打开时刻起算，
      如实「已运行 X」，不冒充服务端进程 uptime）+ /api/health 要点
      （DesktopApi.health 原样 (status, payload)，失败优先响应体 error 原码、
      否则 HTTP 状态码，缺键「未测」，不造数据）；
    - 处理流程（advanced.pipelineTitle）：L1–L4 阶段展示（advanced.stage*
      词条）；首刀无逐阶段计量数据，逐项如实「未测」（common.notMeasured），
      不造假状态；
    - 模型（advanced.modelsTitle）：DesktopApi.models 原样透传；models 列表
      逐行「名称 · 状态」（installed=true→advanced.capabilityOk、false→
      advanced.capabilityMissing、键缺失→未测，与 pages/advanced.js 措辞
      一致）；503 {"error": "models_unavailable"} 或失败原码展示；列表空/
      缺失如实 advanced.modelsEmpty；
    - 能力清单（advanced.capabilitiesTitle）：DesktopApi.capabilities 原样
      透传（probe dict，结构以实测为准）：summary 计数行（键缺失以
      common.dash 占位不造数）+ items 逐行「标题 · 状态 · 原因 · 办法」，
      状态三键映射 advanced.capability*，未识别状态码直显原码，status 键
      缺失「未测」，reason/how 键缺失整段跳过不造；items 空/缺失如实
      common.noData。
    - 「刷新」（common.refresh）重拉四节；各节独立 try/容错显示，一节
      端点失败不影响其余节。
    - 二刀（2026-12-12）补三节：任务记录（health.runtime.understanding/
      maintenance 键在才有行，全缺 tasksEmpty）、操作记录（/api/audit?limit=50
      行渲染 result·action·t_audit，空 auditEmpty）、旧版数据（三 legacy
      GET 计数卡，失败原码或 common.unavailable）。仍未做（登记）：调试信息
      节（需跨页事件上下文导航机制）、状态胶囊「运行详情」弹层、Ctrl+Shift+D。
    """

    # 每节一张卡：DetailBlock 同款视觉（背景/边框/圆角/内边距）。
    card_style = (
        "background-color: #1B1F25; "
        "border: 1px solid rgba(255, 255, 255, 0.08); "
        "border-radius: 6px; padding: 10px 12px;"
    )
    # 处理流程四阶段（词条 advanced.stage*；与 pages/advanced.js 同序）。
    pipeline_stages = (
        ("stageL1Code", "stageL1Name", "stageL1Hint"),
        ("stageL2Code", "stageL2Name", "stageL2Hint"),
        ("stageL3Code", "stageL3Name", "stageL3Hint"),
        ("stageL4Code", "stageL4Name", "stageL4Hint"),
    )
    # 能力清单 summary 计数三键 → 词表标签（与 pages/advanced.js 同映射）。
    capability_status_keys = (
        ("available", "capabilityOk"),
        ("requires", "capabilityNeedsConfig"),
        ("unavailable", "capabilityMissing"),
    )
    section_defs = (
        ("status", "advanced.statusTitle"),
        ("pipeline", "advanced.pipelineTitle"),
        ("models", "advanced.modelsTitle"),
        ("capabilities", "advanced.capabilitiesTitle"),
        ("tasks", "advanced.tasksTitle"),
        ("audit", "advanced.auditTitle"),
        ("legacy", "advanced.legacyTitle"),
        ("debug", "advanced.debugTitle"),
    )

    from PySide6.QtWidgets import (
        QFrame,
        QHBoxLayout,
        QLabel,
        QPushButton,
        QScrollArea,
        QVBoxLayout,
        QWidget,
    )

    class AdvancedPage(QWidget):
        """设置高级子页：左上「‹ 返回设置」+ 刷新 + 四节卡片（见外层 docstring）。"""

        def __init__(
            self, api, states, parent: QWidget | None = None
        ) -> None:
            super().__init__(parent)
            self.api = api
            self.states = states
            # MainWindow 装配注入：「‹ 返回设置」→ 切回设置页（index 5）。
            self.navigate_back: Callable[[], None] | None = None
            # 客户端 uptime 起点：每次进入本页（open_page）重置。
            self._opened_monotonic: float | None = None
            # 调试事件：仅经 open_page_for_debug 显式设置（快照语义）。
            self._debug_event_id: str | None = None
            self._build_ui()

        def _t(self, path: str, vars_dict: dict[str, Any] | None = None) -> str:
            return _copy_t(self.states.copy, path, vars_dict)

        def _build_ui(self) -> None:
            outer = QVBoxLayout(self)
            outer.setContentsMargins(24, 20, 24, 20)
            outer.setSpacing(10)

            top_row = QHBoxLayout()
            self.back_btn = QPushButton(
                "‹ " + self._t("desktop.advancedBack"), self
            )
            self.back_btn.setObjectName("AdvancedBackBtn")
            self.back_btn.clicked.connect(self._go_back)
            top_row.addWidget(self.back_btn)
            top_row.addStretch(1)
            self.refresh_btn = QPushButton(self._t("common.refresh"), self)
            self.refresh_btn.setObjectName("AdvancedRefreshBtn")
            self.refresh_btn.clicked.connect(self.refresh_all)
            top_row.addWidget(self.refresh_btn)
            outer.addLayout(top_row)

            scroll = QScrollArea(self)
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            host = QWidget(scroll)
            self._cards_layout = QVBoxLayout(host)
            self._cards_layout.setContentsMargins(0, 0, 0, 0)
            self._cards_layout.setSpacing(10)
            scroll.setWidget(host)
            outer.addWidget(scroll, 1)

            self._section_bodies: dict[str, QLabel] = {}
            for key, title_key in section_defs:
                card = QFrame(host)
                card.setStyleSheet(card_style)
                card_layout = QVBoxLayout(card)
                card_layout.setContentsMargins(0, 0, 0, 0)
                title = QLabel(self._t(title_key), card)
                title.setStyleSheet("font-size: 15px; font-weight: 600;")
                card_layout.addWidget(title)
                body_label = QLabel("", card)
                body_label.setWordWrap(True)
                card_layout.addWidget(body_label, 1)
                self._cards_layout.addWidget(card)
                self._section_bodies[key] = body_label
            self._cards_layout.addStretch(1)

        # ---- 导航 ------------------------------------------------------------

        def open_page(self) -> None:
            """进入本页：重置客户端 uptime 起点并重拉四节。"""
            self._opened_monotonic = time.monotonic()
            self.refresh_all()

        def _go_back(self) -> None:
            navigate = self.navigate_back
            if callable(navigate):
                navigate()

        def refresh_all(self) -> None:
            """重拉四节；各节独立容错，单节异常不拖垮其余节。"""
            for key, loader in (
                ("status", self._render_status),
                ("pipeline", self._render_pipeline),
                ("models", self._render_models),
                ("capabilities", self._render_capabilities),
                ("tasks", self._render_tasks),
                ("audit", self._render_audit),
                ("legacy", self._render_legacy),
                ("debug", self._render_debug),
            ):
                try:
                    loader()
                except Exception:  # noqa: BLE001
                    self._section_bodies[key].setText(
                        self._t("common.notMeasured")
                    )

        # ---- 渲染 ------------------------------------------------------------

        def _failure_line(self, status: int, data: Any) -> str:
            """端点失败如实展示：优先响应体 error 原码，否则 HTTP 状态码。"""
            if isinstance(data, dict) and data.get("error"):
                return str(data["error"])
            return f"HTTP {status}"

        @staticmethod
        def _health_queued(data: dict[str, Any]) -> int | None:
            """取 /api/health runtime.understanding.queued 计数；缺键/非数不造。"""
            runtime = data.get("runtime")
            if not isinstance(runtime, dict):
                return None
            understanding = runtime.get("understanding")
            if not isinstance(understanding, dict):
                return None
            queued = understanding.get("queued")
            if isinstance(queued, bool) or not isinstance(queued, (int, float)):
                return None
            return int(queued)

        def _render_status(self) -> None:
            """运行状态：客户端 uptime + /api/health 要点（失败原样透出）。"""
            lines: list[str] = []
            if self._opened_monotonic is None:
                self._opened_monotonic = time.monotonic()
            elapsed = max(0.0, time.monotonic() - self._opened_monotonic)
            lines.append(
                self._t("advanced.kpiUptime")
                + " "
                + self._t(
                    "common.durationHM",
                    {"h": int(elapsed // 3600), "m": int((elapsed % 3600) // 60)},
                )
            )
            try:
                status, data = self.api.health()
            except Exception:  # noqa: BLE001
                status, data = 0, None
            not_measured = self._t("common.notMeasured")
            if status == 200 and isinstance(data, dict):
                count = data.get("count")
                if isinstance(count, int) and not isinstance(count, bool):
                    lines.append(self._t("common.camerasCount", {"n": count}))
                else:
                    lines.append(not_measured)
                queued = self._health_queued(data)
                lines.append(
                    self._t("advanced.kpiQueue")
                    + " "
                    + (str(queued) if queued is not None else not_measured)
                )
                recording = data.get("recording")
                if isinstance(recording, list):
                    # 「内部字段名只在高级页出现」（copy.js 头注）：无授权
                    # 标签词条时以字段名原样承载计数，不造中文标签。
                    lines.append(f"recording: {len(recording)}")
                else:
                    lines.append(not_measured)
            else:
                lines.append(self._failure_line(status, data))
                lines.append(not_measured)
            self._section_bodies["status"].setText("\n".join(lines))

        def _render_pipeline(self) -> None:
            """处理流程四阶段展示；首刀无逐阶段计量，逐项如实「未测」。"""
            not_measured = self._t("common.notMeasured")
            lines = [self._t("advanced.pipelineMeta")]
            for code_key, name_key, hint_key in pipeline_stages:
                lines.append(
                    " · ".join(
                        (
                            self._t(f"advanced.{code_key}"),
                            self._t(f"advanced.{name_key}"),
                            self._t(f"advanced.{hint_key}"),
                            not_measured,
                        )
                    )
                )
            self._section_bodies["pipeline"].setText("\n".join(lines))

        def _render_models(self) -> None:
            """模型表：models 逐行「名称 · 状态」；失败/缺键不造数据。"""
            try:
                status, data = self.api.models()
            except Exception:  # noqa: BLE001
                status, data = 0, None
            if status != 200 or not isinstance(data, dict):
                self._section_bodies["models"].setText(
                    self._failure_line(status, data)
                )
                return
            not_measured = self._t("common.notMeasured")
            dash = self._t("common.dash")
            raw_models = data.get("models")
            rows: list[str] = []
            if isinstance(raw_models, list):
                for row in raw_models:
                    if not isinstance(row, dict):
                        continue
                    name = row.get("name")
                    name_text = (
                        name
                        if isinstance(name, str) and name
                        else dash
                    )
                    installed = row.get("installed")
                    if installed is True:
                        state_text = self._t("advanced.capabilityOk")
                    elif installed is False:
                        state_text = self._t("advanced.capabilityMissing")
                    else:
                        # installed 键缺失：不造状态
                        state_text = not_measured
                    rows.append(f"{name_text} · {state_text}")
            if not rows:
                # models 键缺失或列表为空：如实空态，不造行
                self._section_bodies["models"].setText(
                    self._t("advanced.modelsEmpty")
                )
                return
            self._section_bodies["models"].setText("\n".join(rows))

        def _render_capabilities(self) -> None:
            """能力清单：summary 计数 + items 逐行；键缺失不造数据。"""
            try:
                status, data = self.api.capabilities()
            except Exception:  # noqa: BLE001
                status, data = 0, None
            if status != 200 or not isinstance(data, dict):
                self._section_bodies["capabilities"].setText(
                    self._failure_line(status, data)
                )
                return
            not_measured = self._t("common.notMeasured")
            dash = self._t("common.dash")
            lines: list[str] = []
            summary = data.get("summary")
            if isinstance(summary, dict):
                tags: list[str] = []
                for status_code, label_key in capability_status_keys:
                    value = summary.get(status_code)
                    if isinstance(value, int) and not isinstance(value, bool):
                        tags.append(f"{self._t(f'advanced.{label_key}')} {value}")
                    else:
                        tags.append(
                            f"{self._t(f'advanced.{label_key}')} {dash}"
                        )
                lines.append(" · ".join(tags))
            raw_items = data.get("items")
            items = (
                [row for row in raw_items if isinstance(row, dict)]
                if isinstance(raw_items, list)
                else []
            )
            for row in items:
                title = row.get("title")
                title_text = (
                    title if isinstance(title, str) and title else dash
                )
                item_status = row.get("status")
                if item_status == "available":
                    state_text = self._t("advanced.capabilityOk")
                elif item_status == "unavailable":
                    state_text = self._t("advanced.capabilityMissing")
                elif item_status == "requires":
                    state_text = self._t("advanced.capabilityNeedsConfig")
                elif isinstance(item_status, str) and item_status:
                    # 未识别状态码如实直显，不进映射
                    state_text = item_status
                else:
                    # status 键缺失：不造状态
                    state_text = not_measured
                line = f"{title_text} · {state_text}"
                reason = row.get("reason")
                if isinstance(reason, str) and reason:
                    line += f" · {reason}"
                how = row.get("how")
                if isinstance(how, str) and how:
                    line += f" · {how}"
                lines.append(line)
            if not lines:
                # summary 与 items 都缺失/为空：如实空态，不造行
                lines.append(self._t("common.noData"))
            self._section_bodies["capabilities"].setText("\n".join(lines))

        def _render_tasks(self) -> None:
            """任务记录：health.runtime.understanding/maintenance 键在才有行。"""
            body = self._section_bodies["tasks"]
            try:
                status, data = self.api.health()
            except Exception:  # noqa: BLE001
                status, data = 0, None
            if status != 200 or not isinstance(data, dict):
                body.setText(self._failure_line(status, data))
                return
            runtime = data.get("runtime")
            if not isinstance(runtime, dict):
                body.setText(self._t("advanced.tasksEmpty"))
                return
            rows: list[str] = []
            understanding = runtime.get("understanding")
            if isinstance(understanding, dict) and (
                understanding.get("queued") is not None
            ):
                rows.append(
                    self._t("advanced.kpiQueue")
                    + " "
                    + self._t(
                        "queue.summary",
                        {
                            "waiting": understanding.get("queued") or 0,
                            "running": 1 if understanding.get("running") else 0,
                            "failed": understanding.get("failed") or 0,
                        },
                    )
                )
            maintenance = runtime.get("maintenance")
            if isinstance(maintenance, dict) and (
                maintenance.get("runs") is not None
            ):
                rows.append(
                    self._t("advanced.navTasks")
                    + " "
                    + self._t(
                        "advancedExtra.maintenance",
                        {
                            "runs": maintenance.get("runs") or 0,
                            "segments": maintenance.get("segments_removed")
                            or 0,
                            "events": maintenance.get("events_removed") or 0,
                        },
                    )
                )
            if not rows:
                body.setText(self._t("advanced.tasksEmpty"))
                return
            body.setText("\n".join(rows))

        def _render_audit(self) -> None:
            """操作记录：/api/audit 最近 50 条（result · action · t_audit）。"""
            body = self._section_bodies["audit"]
            try:
                status, data = self.api.audit(limit=50)
            except Exception:  # noqa: BLE001
                status, data = 0, None
            if status != 200 or not isinstance(data, dict):
                body.setText(self._failure_line(status, data))
                return
            entries = data.get("entries")
            if not isinstance(entries, list) or not entries:
                body.setText(self._t("advanced.auditEmpty"))
                return
            lines: list[str] = []
            for entry in entries[:50]:
                if not isinstance(entry, dict):
                    continue
                lines.append(
                    " · ".join(
                        str(entry.get(key))
                        for key in ("result", "action", "t_audit")
                        if entry.get(key) is not None
                    )
                )
            if not lines:
                body.setText(self._t("advanced.auditEmpty"))
                return
            body.setText("\n".join(lines))

        def open_page_for_debug(self, event_id: str) -> None:
            """事件详情「在高级页调试」入口：设置调试事件并拉全节。

            调试节为显式动作进入的快照语义（与 web URL 参数一致）：事件
            切换后调试节不自动跟随，再次点按钮才更新；其余七节照常重拉
            （从事件页直接落入本页时其余节尚未拉取，不能留空页）。
            """
            self._debug_event_id = str(event_id)
            self.refresh_all()

        def _render_debug(self) -> None:
            """调试信息：事件详情原始载荷 JSON 展开；无事件 → debugEmpty。"""
            body = self._section_bodies["debug"]
            eid = getattr(self, "_debug_event_id", None)
            if not eid:
                body.setText(self._t("advanced.debugEmpty"))
                return
            try:
                detail = self.api.event_detail(eid)
            except Exception:  # noqa: BLE001
                detail = None
            if not isinstance(detail, dict) or not detail:
                body.setText(self._t("advanced.debugEmpty"))
                return
            body.setText(
                self._t("advanced.debugEventLabel")
                + " "
                + eid
                + "\n"
                + json.dumps(detail, ensure_ascii=False, indent=2,
                             default=str)
            )

        def _render_legacy(self) -> None:
            """旧版数据：三计数卡行；失败/无旧库 → common.unavailable 原样。"""
            body = self._section_bodies["legacy"]
            lines: list[str] = []
            for label_key, loader, list_key in (
                ("advanced.legacyReview", self.api.legacy_review,
                 "segments"),
                ("advanced.legacyPatterns", self.api.legacy_patterns,
                 "patterns"),
                ("advanced.legacyEvents", self.api.legacy_events, "events"),
            ):
                count: str | None = None
                try:
                    status, data = loader()
                except Exception:  # noqa: BLE001
                    status, data = 0, None
                if status == 200 and isinstance(data, dict):
                    raw = data.get(list_key) if list_key else data
                    if isinstance(raw, list):
                        count = str(len(raw))
                    elif isinstance(data.get("count"), int):
                        count = str(data["count"])
                    elif isinstance(data, dict):
                        count = None
                if count is None:
                    # 失败优先取响应体 error 原码（200 但 body 带 error 亦是
                    # 失败语义）；真 200 无数（无旧库空体）才用通用「暂时读不到」。
                    has_error = isinstance(data, dict) and bool(
                        data.get("error")
                    )
                    lines.append(
                        self._t(label_key)
                        + " · "
                        + (
                            self._failure_line(status, data)
                            if has_error or status != 200
                            else self._t("common.unavailable")
                        )
                    )
                else:
                    lines.append(f"{self._t(label_key)} · {count}")
            body.setText("\n".join(lines))

    return AdvancedPage


def get_advanced_page_class():
    """延迟导入 PySide6 并返回 AdvancedPage 类。"""
    return _create_advanced_page_class()


def _create_main_window_class():
    global _MAIN_WINDOW_CLASS
    if _MAIN_WINDOW_CLASS is not None:
        return _MAIN_WINDOW_CLASS

    EventsPage = _create_events_page_class()
    PlaybackPage = _create_playback_page_class()
    from PySide6.QtCore import QObject, QDate, Qt, QTimer, Signal
    from PySide6.QtGui import QPixmap
    from PySide6.QtWidgets import (
        QFrame,
        QGridLayout,
        QHBoxLayout,
        QLabel,
        QMainWindow,
        QPushButton,
        QScrollArea,
        QSizePolicy,
        QStackedWidget,
        QVBoxLayout,
        QWidget,
    )

    class _RefreshSignals(QObject):
        updated = Signal(object)

    class _RecentEventRow(QLabel):
        """首页「最近事件」可点行：左键点击回调携带事件 id，其余按键走 QLabel。"""

        def __init__(
            self,
            text: str,
            event_id: str,
            on_open: Callable[[str], None] | None,
            parent: QWidget | None = None,
        ) -> None:
            super().__init__(text, parent)
            self._event_id = str(event_id)
            self._on_open = on_open
            self.setCursor(Qt.CursorShape.PointingHandCursor)

        def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt 槽命名)
            if (
                event.button() == Qt.MouseButton.LeftButton
                and self._on_open is not None
            ):
                self._on_open(self._event_id)
            super().mousePressEvent(event)

    class MainWindow(QMainWindow):
        """原生 Linux 桌面壳主窗口（无边框全屏、72px 左导航、56px 顶栏、首页/事件栈）。"""

        def __init__(
            self,
            api: DesktopApi | None = None,
            copy_dict: dict[str, Any] | None = None,
            refresh_ms: int = REFRESH_INTERVAL_MS,
            auto_refresh: bool = True,
        ) -> None:
            super().__init__()
            self.api = api if api is not None else DesktopApi()
            self.copy = copy_dict if copy_dict is not None else _load_copy()
            self.states = States(self.copy)
            self._layout_mode = "2x2"
            self._active_nav = "home"
            self._auto_refresh = bool(auto_refresh)
            self._refresh_lock = threading.Lock()
            self._refreshing = False
            self._attention_rows: list[dict[str, Any]] = []
            self._signals = _RefreshSignals(self)
            self._signals.updated.connect(self._apply_snapshot)

            self.setWindowTitle(self._t("app.name"))
            self.setWindowFlags(Qt.WindowType.FramelessWindowHint)
            self._apply_theme()
            self._build_ui()

            self._clock_timer = QTimer(self)
            self._clock_timer.setInterval(1000)
            self._clock_timer.timeout.connect(self._update_clock)
            self._update_clock()

            self._refresh_timer = QTimer(self)
            self._refresh_timer.setInterval(max(2000, int(refresh_ms)))
            self._refresh_timer.timeout.connect(self.trigger_refresh)

            if auto_refresh:
                self._clock_timer.start()
                self._refresh_timer.start()
                self.trigger_refresh()

        def _t(self, path: str, vars_dict: dict[str, Any] | None = None) -> str:
            return _copy_t(self.copy, path, vars_dict)

        def _apply_theme(self) -> None:
            self.setStyleSheet(
                """
                QMainWindow, QWidget {
                    background-color: #0E1013;
                    color: #E6E8EB;
                    font-family: 'Noto Sans CJK SC', 'WenQuanYi Zen Hei', sans-serif;
                    font-size: 13px;
                }
                QFrame#NavRail {
                    background-color: #121519;
                    border-right: 1px solid rgba(255, 255, 255, 0.06);
                }
                QFrame#TopBar {
                    background-color: #15181D;
                    border-bottom: 1px solid rgba(255, 255, 255, 0.06);
                }
                QFrame#Card {
                    background-color: #15181D;
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    border-radius: 8px;
                }
                QPushButton#NavBtn {
                    background-color: transparent;
                    color: #A1A7B0;
                    border: none;
                    border-radius: 6px;
                    padding: 8px 4px;
                    font-size: 12px;
                }
                QPushButton#NavBtn[active="true"] {
                    background-color: rgba(61, 139, 253, 0.14);
                    color: #6AABFF;
                    font-weight: bold;
                }
                QPushButton#NavBtn:disabled {
                    color: #6B727C;
                }
                QPushButton#LayoutBtn {
                    background-color: #1B1F25;
                    color: #A1A7B0;
                    border: 1px solid rgba(255, 255, 255, 0.10);
                    border-radius: 4px;
                    padding: 4px 10px;
                }
                QPushButton#LayoutBtn[active="true"] {
                    background-color: rgba(61, 139, 253, 0.14);
                    color: #6AABFF;
                    border-color: #3D8BFD;
                }
                QPushButton#BellBtn {
                    background-color: #1B1F25;
                    color: #A1A7B0;
                    border: 1px solid rgba(255, 255, 255, 0.10);
                    border-radius: 4px;
                    padding: 4px 10px;
                    font-size: 12px;
                }
                QPushButton#BellBtn[has_attention="true"] {
                    background-color: rgba(240, 82, 79, 0.14);
                    color: #F0524F;
                    border-color: rgba(240, 82, 79, 0.55);
                    font-weight: bold;
                }
                QPushButton#BellBtn:disabled {
                    color: #6B727C;
                }
                QComboBox, QDateEdit {
                    background-color: #1B1F25;
                    color: #E6E8EB;
                    border: 1px solid rgba(255, 255, 255, 0.10);
                    border-radius: 4px;
                    padding: 4px 8px;
                }
                QListWidget {
                    background-color: #15181D;
                    color: #E6E8EB;
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    border-radius: 6px;
                    padding: 4px;
                }
                QListWidget::item {
                    padding: 8px;
                    border-bottom: 1px solid rgba(255, 255, 255, 0.05);
                }
                QListWidget::item:selected {
                    background-color: rgba(61, 139, 253, 0.18);
                    color: #E6E8EB;
                }
                QPushButton#LoadMoreBtn {
                    background-color: #1B1F25;
                    color: #E6E8EB;
                    border: 1px solid rgba(255, 255, 255, 0.12);
                    border-radius: 4px;
                    padding: 6px 16px;
                }
                """
            )

        def _build_ui(self) -> None:
            root = QWidget(self)
            self.setCentralWidget(root)
            outer = QHBoxLayout(root)
            outer.setContentsMargins(0, 0, 0, 0)
            outer.setSpacing(0)

            # 左侧导航栏（固定 72px，5 项，不含高级入口）
            self.nav_rail = QFrame(root)
            self.nav_rail.setObjectName("NavRail")
            self.nav_rail.setFixedWidth(RAIL_WIDTH)
            rail_layout = QVBoxLayout(self.nav_rail)
            rail_layout.setContentsMargins(6, 12, 6, 12)
            rail_layout.setSpacing(8)

            self.nav_buttons: dict[str, QPushButton] = {}
            for idx, key in enumerate(NAV_KEYS):
                if key == "settings":
                    rail_layout.addStretch(1)
                btn = QPushButton(self._t(f"nav.{key}"), self.nav_rail)
                btn.setObjectName("NavBtn")
                btn.setFixedHeight(44)
                if key in ("home", "events", "playback", "devices", "settings"):
                    btn.setProperty("active", "true" if key == "home" else "false")
                    btn.setEnabled(True)
                    btn.clicked.connect(
                        lambda _checked=False, k=key: self._switch_nav(k)
                    )
                else:
                    btn.setEnabled(False)
                rail_layout.addWidget(btn)
                self.nav_buttons[key] = btn

            outer.addWidget(self.nav_rail)

            # 右侧主列：顶栏 + 内容区
            right = QWidget(root)
            right_layout = QVBoxLayout(right)
            right_layout.setContentsMargins(0, 0, 0, 0)
            right_layout.setSpacing(0)

            # 顶栏（固定 56px：标题 + 状态胶囊 + 时钟）
            self.topbar = QFrame(right)
            self.topbar.setObjectName("TopBar")
            self.topbar.setFixedHeight(TOPBAR_HEIGHT)
            top_layout = QHBoxLayout(self.topbar)
            top_layout.setContentsMargins(20, 0, 20, 0)
            top_layout.setSpacing(12)

            self.title_label = QLabel(self._t("app.name"), self.topbar)
            self.title_label.setStyleSheet("font-size: 16px; font-weight: bold;")
            top_layout.addWidget(self.title_label)

            self.status_pill_label = QLabel("", self.topbar)
            self.status_pill_label.setStyleSheet(
                "padding: 4px 10px; border-radius: 10px; font-size: 12px;"
            )
            self._set_status_pill("app", "starting")
            top_layout.addWidget(self.status_pill_label)

            top_layout.addStretch(1)

            # 顶栏铃铛（需要关注入口）：计数=len(attention)，0 时禁用（灰）；
            # 点击切事件页并直达最新需要关注事件（与首页时间线行点击同构）。
            self.bell_btn = QPushButton(self._t("desktop.bellTip"), self.topbar)
            self.bell_btn.setObjectName("BellBtn")
            self.bell_btn.setToolTip(self._t("desktop.bellTip"))
            self.bell_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.bell_btn.setEnabled(False)
            self.bell_btn.setProperty("has_attention", "false")
            self.bell_btn.clicked.connect(self._open_attention)
            top_layout.addWidget(self.bell_btn)

            self.clock_label = QLabel("", self.topbar)
            self.clock_label.setStyleSheet("color: #A1A7B0; font-size: 13px;")
            top_layout.addWidget(self.clock_label)

            right_layout.addWidget(self.topbar)

            # 内容区 QStackedWidget：0=首页，1=非就绪屏，2=事件页，3=回放页，
            # 4=设备页，5=设置页，6=高级子页（设置页子页，非导航项）
            self.content_stack = QStackedWidget(right)
            self.home_page = self._build_home_page()
            self.not_ready_page = self._build_not_ready_page()
            self.events_page = EventsPage(self.api, self.copy, self.content_stack)
            self.playback_page = PlaybackPage(self.api, self.copy, self.content_stack)
            self.devices_page = get_devices_page_class()(
                self.api, self.states, self.content_stack
            )
            self.settings_page = get_settings_page_class()(
                self.api, self.states, self.content_stack
            )
            self.advanced_page = get_advanced_page_class()(
                self.api, self.states, self.content_stack
            )
            self.content_stack.addWidget(self.home_page)
            self.content_stack.addWidget(self.not_ready_page)
            self.content_stack.addWidget(self.events_page)
            self.content_stack.addWidget(self.playback_page)
            self.content_stack.addWidget(self.devices_page)
            self.content_stack.addWidget(self.settings_page)
            self.content_stack.addWidget(self.advanced_page)
            self.content_stack.setCurrentIndex(0)

            # 事件详情「在回放中查看」→ 切回放页、日期设为事件日并定位当日秒位
            self.events_page.request_open_in_playback = self._open_event_in_playback
            # 首页「最近事件」行点击 → 切事件页（回调属性由 EventsPage 承载，
            # 装配注入，与 request_open_in_playback 同构）
            self.events_page.navigate_to_events = lambda: self._switch_nav("events")
            # 设置页「高级 ›」→ 高级子页；高级页「‹ 返回设置」→ 设置页
            # （同为装配注入回调，settings 导航项保持高亮：子页语义）
            self.settings_page.navigate_to_advanced = self._open_advanced
            self.advanced_page.navigate_back = self._close_advanced
            # 事件详情「在高级页调试」→ 切高级子页并定位调试节
            # （与 request_open_in_playback 注入点同构）。
            self.events_page.request_debug_in_advanced = (
                self._open_event_debug
            )

            right_layout.addWidget(self.content_stack, 1)
            outer.addWidget(right, 1)

        def _switch_nav(self, key: str) -> None:
            page_map = {
                "home": 0,
                "events": 2,
                "playback": 3,
                "devices": 4,
                "settings": 5,
            }
            if key not in page_map:
                return
            self._active_nav = key
            for k, btn in self.nav_buttons.items():
                btn.setProperty("active", "true" if k == key else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)
            self.content_stack.setCurrentIndex(page_map[key])
            if key == "events" and self._auto_refresh and not self.events_page.has_loaded:
                self.events_page.populate_cameras()
                self.events_page.load_events(reset=True)
            elif (
                key == "playback"
                and self._auto_refresh
                and not self.playback_page.has_loaded
            ):
                self.playback_page.populate_cameras()
                self.playback_page.load_day()
            elif key == "devices":
                # 每次导航都重拉（相机热加载状态演进可见；首载语义由
                # has_loaded 保留给旧调用方）。
                self.devices_page.reload_rows()
            elif key == "settings" and not self.settings_page.has_loaded:
                self.settings_page.load_settings()

        def _open_advanced(self) -> None:
            """设置页「高级 ›」→ 高级子页（栈 index 6）。

            子页语义：不新增导航项，settings 导航按钮保持高亮；进入时经
            AdvancedPage.open_page 重置客户端 uptime 起点并重拉四节。
            """
            self._active_nav = "settings"
            for k, btn in self.nav_buttons.items():
                btn.setProperty("active", "true" if k == "settings" else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)
            self.content_stack.setCurrentIndex(6)
            self.advanced_page.open_page()

        def _close_advanced(self) -> None:
            """高级页「‹ 返回设置」→ 切回设置页（栈 index 5）。"""
            self.content_stack.setCurrentIndex(5)

        def _open_event_debug(self, event_id: str) -> None:
            """「在高级页调试」：切高级子页并定位调试节（快照语义）。"""
            self._active_nav = "settings"
            for k, btn in self.nav_buttons.items():
                btn.setProperty("active", "true" if k == "settings" else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)
            self.content_stack.setCurrentIndex(6)
            self.advanced_page.open_page_for_debug(event_id)

        def _open_recent_event(self, event_id: str) -> None:
            """首页「最近事件」行点击：切事件页并定位选中该事件。

            切页走 EventsPage.navigate_to_events 注入回调（MainWindow 装配时
            注入 _switch_nav("events") 同构回调；未注入则不跳转，仅做页内
            定位）。事件页尚未加载时在此显式首载（与 _switch_nav 的事件首载
            机制衔接，auto_refresh=False 场景也可靠），随后 focus_event 定位
            行并触发详情联动。
            """
            navigate = self.events_page.navigate_to_events
            if navigate is not None:
                navigate()
            if not self.events_page.has_loaded:
                self.events_page.populate_cameras()
                self.events_page.load_events(reset=True)
            self.events_page.focus_event(event_id)

        def _update_bell(self, att: list[dict[str, Any]]) -> None:
            """顶栏铃铛计数更新：0 条禁用（灰），>0 可用红调显示「需要关注 N」。

            计数=len(rows)（worker 拉 limit=20；服务器上限 20——显示 20 即
            20+，工具提示如实注明，不伪造精确总数）。
            """
            n = len(att or [])
            self.bell_btn.setText(
                "%s %d" % (self._t("desktop.bellTip"), n) if n else self._t("desktop.bellTip")
            )
            self.bell_btn.setEnabled(n > 0)
            self.bell_btn.setProperty("has_attention", "true" if n else "false")
            self.bell_btn.style().unpolish(self.bell_btn)
            self.bell_btn.style().polish(self.bell_btn)
            self.bell_btn.setToolTip(
                self._t("desktop.bellTip")
                + ("（最多显示 20，完整清单见首页需要关注）" if n >= 20 else "")
            )
            self._attention_rows = list(att or [])

        def _open_attention(self) -> None:
            """铃铛点击：切事件页并直达最新需要关注事件（行选中+详情联动）。

            事件页未就绪（无 rows 或无 attention 行）不动作。多行只直达
            最新一条（attention[0]），其余经首页需要关注卡可见——诚实边界。
            """
            rows = getattr(self, "_attention_rows", None) or []
            if not rows:
                return
            eid = rows[0].get("event_id")
            if not eid:
                return
            navigate = self.events_page.navigate_to_events
            if navigate is not None:
                navigate()
            if not self.events_page.has_loaded:
                self.events_page.populate_cameras()
                self.events_page.load_events(reset=True)
            self.events_page.focus_event(str(eid))

        def _open_event_in_playback(
            self, day: str | None, seconds_in_day: int | None = None
        ) -> None:
            """事件详情「在回放中查看」：回放页日期设为事件日、切页并定位到
            事件当日秒位。

            设日期会经 dateChanged 触发 load_day 重拉当天；日期未变且页面
            尚未加载时在此显式首载（与 _switch_nav 的回放首载机制衔接）。
            秒位经 PlaybackPage.focus_second 落位（复用其 seek_to 定位实现）。
            """
            qdate = QDate.fromString(str(day or ""), "yyyy-MM-dd")
            if qdate.isValid() and qdate != self.playback_page.date_edit.date():
                self.playback_page.date_edit.setDate(qdate)
            self._switch_nav("playback")
            if not self.playback_page.has_loaded:
                self.playback_page.populate_cameras()
                self.playback_page.load_day()
            if seconds_in_day is not None:
                self.playback_page.focus_second(seconds_in_day)

        def _build_home_page(self) -> QWidget:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)

            container = QWidget()
            layout = QVBoxLayout(container)
            layout.setContentsMargins(24, 20, 24, 20)
            layout.setSpacing(16)

            # 1. 实时画面网格区
            live_card = QFrame(container)
            live_card.setObjectName("Card")
            live_layout = QVBoxLayout(live_card)
            live_layout.setContentsMargins(16, 14, 16, 14)
            live_layout.setSpacing(10)

            live_header = QHBoxLayout()
            live_title = QLabel(self._t("home.liveTitle"), live_card)
            live_title.setStyleSheet("font-size: 15px; font-weight: bold;")
            live_header.addWidget(live_title)
            live_header.addStretch(1)

            self._layout_buttons: dict[str, QPushButton] = {}
            for mode, copy_key in (
                ("single", "home.layoutSingle"),
                ("2x2", "home.layout2x2"),
                ("1+5", "home.layout1p5"),
                ("3x3", "home.layout3x3"),
            ):
                btn = QPushButton(self._t(copy_key), live_card)
                btn.setObjectName("LayoutBtn")
                btn.setProperty("active", "true" if mode == self._layout_mode else "false")
                btn.clicked.connect(lambda _checked=False, m=mode: self._set_grid_mode(m))
                live_header.addWidget(btn)
                self._layout_buttons[mode] = btn

            live_layout.addLayout(live_header)

            self.camera_grid_host = QWidget(live_card)
            self.camera_grid = QGridLayout(self.camera_grid_host)
            self.camera_grid.setContentsMargins(0, 0, 0, 0)
            self.camera_grid.setSpacing(10)
            live_layout.addWidget(self.camera_grid_host)
            layout.addWidget(live_card)

            # 2. 需要关注 + 今天摘要（左右两栏）
            bottom_row = QHBoxLayout()
            bottom_row.setSpacing(16)

            # 需要关注
            att_card = QFrame(container)
            att_card.setObjectName("Card")
            att_layout = QVBoxLayout(att_card)
            att_layout.setContentsMargins(16, 14, 16, 14)
            att_layout.setSpacing(8)
            att_title = QLabel(self._t("home.attention"), att_card)
            att_title.setStyleSheet("font-size: 15px; font-weight: bold;")
            att_layout.addWidget(att_title)

            self.attention_list_host = QWidget(att_card)
            self.attention_list_layout = QVBoxLayout(self.attention_list_host)
            self.attention_list_layout.setContentsMargins(0, 0, 0, 0)
            self.attention_list_layout.setSpacing(6)
            self.attention_empty_label = QLabel(self._t("home.attentionNone"), att_card)
            self.attention_empty_label.setStyleSheet("color: #A1A7B0;")
            self.attention_list_layout.addWidget(self.attention_empty_label)
            att_layout.addWidget(self.attention_list_host)
            att_layout.addStretch(1)
            bottom_row.addWidget(att_card, 1)

            # 今天摘要
            today_card = QFrame(container)
            today_card.setObjectName("Card")
            today_layout = QVBoxLayout(today_card)
            today_layout.setContentsMargins(16, 14, 16, 14)
            today_layout.setSpacing(10)

            today_title = QLabel(self._t("home.today"), today_card)
            today_title.setStyleSheet("font-size: 15px; font-weight: bold;")
            today_layout.addWidget(today_title)

            stats_row = QHBoxLayout()
            self.stat_events_val = QLabel(self._t("common.dash"), today_card)
            self.stat_pending_val = QLabel(self._t("common.dash"), today_card)
            self.stat_online_val = QLabel(self._t("common.dash"), today_card)
            for title_key, val_lbl in (
                ("home.statEvents", self.stat_events_val),
                ("home.statPending", self.stat_pending_val),
                ("home.statOnline", self.stat_online_val),
            ):
                box = QVBoxLayout()
                val_lbl.setStyleSheet("font-size: 20px; font-weight: bold;")
                lbl = QLabel(self._t(title_key), today_card)
                lbl.setStyleSheet("color: #A1A7B0; font-size: 12px;")
                box.addWidget(val_lbl)
                box.addWidget(lbl)
                stats_row.addLayout(box)
            today_layout.addLayout(stats_row)

            self.compare_label = QLabel(self._t("home.compareUnknown"), today_card)
            self.compare_label.setStyleSheet("color: #A1A7B0; font-size: 12px;")
            today_layout.addWidget(self.compare_label)

            # 按小时 24 柱
            hour_title = QLabel(self._t("home.byHour"), today_card)
            hour_title.setStyleSheet("color: #A1A7B0; font-size: 12px;")
            today_layout.addWidget(hour_title)
            hour_bar_row = QHBoxLayout()
            hour_bar_row.setSpacing(2)
            self.hour_bars: list[QFrame] = []
            for _ in range(24):
                bar = QFrame(today_card)
                bar.setFixedHeight(4)
                bar.setStyleSheet("background-color: #3D8BFD; border-radius: 2px;")
                bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
                hour_bar_row.addWidget(bar, 1, Qt.AlignmentFlag.AlignBottom)
                self.hour_bars.append(bar)
            today_layout.addLayout(hour_bar_row)

            # 按内容五分类
            cat_title = QLabel(self._t("home.byCategory"), today_card)
            cat_title.setStyleSheet("color: #A1A7B0; font-size: 12px;")
            today_layout.addWidget(cat_title)
            cat_row = QHBoxLayout()
            cat_row.setSpacing(10)
            self.category_labels: dict[str, QLabel] = {}
            for cat in CATEGORIES:
                lbl = QLabel(f"{self._t(f'cat.{cat}')}: {self._t('common.dash')}", today_card)
                lbl.setStyleSheet("color: #E6E8EB; font-size: 12px;")
                cat_row.addWidget(lbl)
                self.category_labels[cat] = lbl
            cat_row.addStretch(1)
            today_layout.addLayout(cat_row)

            bottom_row.addWidget(today_card, 2)
            layout.addLayout(bottom_row)

            # 3. 最近事件（时间线小节：首页刷新 worker 取 /api/ui/events 第一页）
            recent_card = QFrame(container)
            recent_card.setObjectName("Card")
            recent_layout = QVBoxLayout(recent_card)
            recent_layout.setContentsMargins(16, 14, 16, 14)
            recent_layout.setSpacing(8)
            recent_title = QLabel(self._t("home.recentTitle"), recent_card)
            recent_title.setStyleSheet("font-size: 15px; font-weight: bold;")
            recent_layout.addWidget(recent_title)

            self.recent_list_host = QWidget(recent_card)
            self.recent_list_layout = QVBoxLayout(self.recent_list_host)
            self.recent_list_layout.setContentsMargins(0, 0, 0, 0)
            self.recent_list_layout.setSpacing(6)
            self.recent_empty_label = QLabel(self._t("home.recentEmpty"), recent_card)
            self.recent_empty_label.setStyleSheet("color: #A1A7B0;")
            self.recent_list_layout.addWidget(self.recent_empty_label)
            recent_layout.addWidget(self.recent_list_host)
            recent_layout.addStretch(1)
            layout.addWidget(recent_card)

            layout.addStretch(1)

            scroll.setWidget(container)
            return scroll

        def _build_not_ready_page(self) -> QWidget:
            page = QWidget()
            layout = QVBoxLayout(page)
            layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.setSpacing(12)

            self.not_ready_title = QLabel(self._t("app.starting"), page)
            self.not_ready_title.setStyleSheet("font-size: 20px; font-weight: bold;")
            self.not_ready_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(self.not_ready_title)

            self.not_ready_hint = QLabel(self._t("app.startingHint"), page)
            self.not_ready_hint.setStyleSheet("color: #A1A7B0; font-size: 13px;")
            self.not_ready_hint.setWordWrap(True)
            self.not_ready_hint.setMaximumWidth(560)
            self.not_ready_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(self.not_ready_hint)

            return page

        def _set_status_pill(
            self,
            kind: str,
            key: str,
            vars_dict: dict[str, Any] | None = None,
        ) -> None:
            bg, fg, text = self.states.status_pill(kind, key, vars_dict)
            self.status_pill_label.setText(text)
            self.status_pill_label.setStyleSheet(
                f"background-color: {bg}; color: {fg}; "
                "padding: 4px 10px; border-radius: 10px; font-size: 12px;"
            )

        def _set_grid_mode(self, mode: str) -> None:
            self._layout_mode = mode
            for m, btn in self._layout_buttons.items():
                btn.setProperty("active", "true" if m == mode else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)

        def _update_clock(self) -> None:
            self.clock_label.setText(datetime.now().strftime("%H:%M:%S"))

        def trigger_refresh(self) -> None:
            with self._refresh_lock:
                if self._refreshing:
                    return
                self._refreshing = True

            def _worker() -> None:
                try:
                    ready_info = self.api.ready()
                    if ready_info.get("status") != "ready":
                        snapshot = {
                            "ready": ready_info,
                            "cameras": [],
                            "summary": None,
                            "attention": [],
                            "frames": {},
                            "recent_events": [],
                        }
                    else:
                        cams = self.api.cameras()
                        summary = self.api.today_summary()
                        att = self.api.attention(limit=20)
                        # 首页「最近事件」：第一页（最新在前）截前 N 条；
                        # events_page 内部已容错（失败返回空 items），不造数据。
                        recent_events = (
                            self.api.events_page().get("items") or []
                        )[:RECENT_EVENTS_SHOW_MAX]
                        frames: dict[str, bytes] = {}
                        for cam in cams[:9]:
                            cam_id = cam.get("id")
                            if cam_id and cam.get("has_frame"):
                                raw = self.api.frame_bytes(str(cam_id))
                                if raw:
                                    frames[str(cam_id)] = raw
                        snapshot = {
                            "ready": ready_info,
                            "cameras": cams,
                            "summary": summary,
                            "attention": att,
                            "frames": frames,
                            "recent_events": recent_events,
                        }
                    self._signals.updated.emit(snapshot)
                finally:
                    with self._refresh_lock:
                        self._refreshing = False

            threading.Thread(target=_worker, daemon=True).start()

        def _apply_snapshot(self, snapshot: dict[str, Any]) -> None:
            ready_info = snapshot.get("ready") or {}
            status = ready_info.get("status", "unavailable")
            if status == "starting":
                self._set_status_pill("app", "starting")
                self.not_ready_title.setText(self._t("app.starting"))
                self.not_ready_hint.setText(self._t("app.startingHint"))
                self.content_stack.setCurrentIndex(1)
                return
            if status != "ready":
                self._set_status_pill("app", "down")
                self.not_ready_title.setText(self._t("app.unavailable"))
                self.not_ready_hint.setText(self._t("app.unavailableHint"))
                self.content_stack.setCurrentIndex(1)
                return

            if self.content_stack.currentIndex() == 1:
                self.content_stack.setCurrentIndex(
                    {"home": 0, "events": 2, "playback": 3}.get(self._active_nav, 0)
                )
            cams = snapshot.get("cameras") or []
            frames = snapshot.get("frames") or {}
            summary = snapshot.get("summary") or {}
            att = snapshot.get("attention") or []
            self.events_page.populate_cameras(cams)
            self.playback_page.populate_cameras(cams)

            total_cams = len(cams)
            online_cams = sum(
                1 for c in cams if self.states.camera_status_of(c) == "online"
            )
            detector_down = sum(
                1
                for c in cams
                if self.states.camera_status_of(c) == "detector_unavailable"
            )
            if total_cams > 0 and detector_down > 0:
                self._set_status_pill(
                    "app", "detector_degraded", {"n": detector_down, "total": total_cams}
                )
            elif total_cams > 0 and online_cams < total_cams:
                self._set_status_pill(
                    "app", "partial", {"online": online_cams, "total": total_cams}
                )
            elif total_cams > 0:
                self._set_status_pill("app", "ok")
            else:
                self._set_status_pill("app", "unconfigured")

            self._render_cameras(cams, frames)
            self._render_attention(att)
            self._render_summary(summary)
            self._render_recent_events(snapshot.get("recent_events") or [])
            self._update_bell(att)
            if self._active_nav == "devices":
                # 设备页在场时随快照刷新（相机热加载第二片：热加载状态
                # queued→active/failed 需在页内可见演进，本页无独立轮询）。
                self.devices_page.reload_rows()

        def _render_cameras(
            self, cams: list[dict[str, Any]], frames: dict[str, bytes]
        ) -> None:
            while self.camera_grid.count():
                item = self.camera_grid.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()

            if not cams:
                empty = QLabel(self._t("home.empty"), self.camera_grid_host)
                empty.setStyleSheet("color: #A1A7B0; padding: 24px;")
                empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
                self.camera_grid.addWidget(empty, 0, 0)
                return

            cols = {"single": 1, "2x2": 2, "1+5": 3, "3x3": 3}.get(
                self._layout_mode, 2
            )
            limit = {"single": 1, "2x2": 4, "1+5": 6, "3x3": 9}.get(
                self._layout_mode, 4
            )
            for idx, cam in enumerate(cams[:limit]):
                tile = QFrame(self.camera_grid_host)
                tile.setStyleSheet(
                    "background-color: #0B0D10; border: 1px solid rgba(255,255,255,0.08); "
                    "border-radius: 6px;"
                )
                t_layout = QVBoxLayout(tile)
                t_layout.setContentsMargins(8, 8, 8, 8)
                t_layout.setSpacing(4)

                img_lbl = QLabel(tile)
                img_lbl.setMinimumHeight(140)
                img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                cam_id = str(cam.get("id") or "")
                raw = frames.get(cam_id)
                if raw:
                    pix = QPixmap()
                    if pix.loadFromData(raw):
                        img_lbl.setPixmap(
                            pix.scaled(
                                320,
                                180,
                                Qt.AspectRatioMode.KeepAspectRatio,
                                Qt.TransformationMode.SmoothTransformation,
                            )
                        )
                t_layout.addWidget(img_lbl)

                name = str(cam.get("name") or self._t("camera.unnamed"))
                st_key = self.states.camera_status_of(cam)
                st_vars = (
                    {"n": int(cam.get("stalled_seconds") or 0)}
                    if st_key == "stalled"
                    else None
                )
                bg, fg, st_text = self.states.status_pill("camera", st_key, st_vars)
                meta = QHBoxLayout()
                name_lbl = QLabel(name, tile)
                name_lbl.setStyleSheet("font-weight: bold;")
                pill = QLabel(st_text, tile)
                pill.setStyleSheet(
                    f"background-color: {bg}; color: {fg}; "
                    "padding: 2px 6px; border-radius: 4px; font-size: 11px;"
                )
                meta.addWidget(name_lbl)
                meta.addStretch(1)
                meta.addWidget(pill)
                t_layout.addLayout(meta)

                if self._layout_mode == "1+5" and idx == 0:
                    self.camera_grid.addWidget(tile, 0, 0, 2, 2)
                else:
                    row_idx = idx // cols
                    col_idx = idx % cols
                    self.camera_grid.addWidget(tile, row_idx, col_idx)

        def _render_attention(self, items: list[dict[str, Any]]) -> None:
            while self.attention_list_layout.count():
                item = self.attention_list_layout.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()
            if not items:
                lbl = QLabel(self._t("home.attentionNone"), self.attention_list_host)
                lbl.setStyleSheet("color: #A1A7B0;")
                self.attention_list_layout.addWidget(lbl)
                return
            for row in items[:5]:
                ev_key = self.states.event_status_of(row)
                bg, fg, st_text = self.states.status_pill("event", ev_key)
                line = QLabel(
                    f"[{st_text}] {row.get('camera_name') or row.get('camera') or ''}",
                    self.attention_list_host,
                )
                line.setStyleSheet(
                    f"background-color: {bg}; color: {fg}; padding: 6px 8px; border-radius: 4px;"
                )
                self.attention_list_layout.addWidget(line)

        def _render_recent_events(self, items: list[dict[str, Any]]) -> None:
            """首页「最近事件」行渲染（最新在前，最多 RECENT_EVENTS_SHOW_MAX 行）。

            行点击经 _open_recent_event 切事件页并定位该事件；无事件（或
            items 全部缺 event_id）如实显示 home.recentEmpty 空态。
            """
            while self.recent_list_layout.count():
                item = self.recent_list_layout.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()
            rows: list[tuple[str, str]] = []
            for card in (items or [])[:RECENT_EVENTS_SHOW_MAX]:
                if not isinstance(card, dict):
                    continue
                event_id = card.get("event_id")
                if not event_id:
                    continue
                rows.append((str(event_id), _format_recent_event_line(card)))
            if not rows:
                lbl = QLabel(self._t("home.recentEmpty"), self.recent_list_host)
                lbl.setStyleSheet("color: #A1A7B0;")
                self.recent_list_layout.addWidget(lbl)
                return
            for event_id, line_text in rows:
                row = _RecentEventRow(
                    line_text, event_id, self._open_recent_event, self.recent_list_host
                )
                self.recent_list_layout.addWidget(row)

        def _render_summary(self, summary: dict[str, Any]) -> None:
            dash = self._t("common.dash")
            if not summary or not summary.get("available"):
                self.stat_events_val.setText(dash)
                self.stat_pending_val.setText(dash)
                self.stat_online_val.setText(dash)
                self.compare_label.setText(self._t("home.statUnavailable"))
                return
            self.stat_events_val.setText(
                dash if summary.get("total") is None else str(summary["total"])
            )
            self.stat_pending_val.setText(
                dash if summary.get("pending") is None else str(summary["pending"])
            )
            if summary.get("online") is not None and summary.get("camera_total") is not None:
                self.stat_online_val.setText(f"{summary['online']}/{summary['camera_total']}")
            else:
                self.stat_online_val.setText(dash)

            by_hour = summary.get("by_hour") or []
            peak = max(by_hour) if by_hour else 0
            for idx, bar in enumerate(self.hour_bars):
                val = by_hour[idx] if idx < len(by_hour) else 0
                h = 4 if peak <= 0 else max(4, int(36 * val / peak))
                bar.setFixedHeight(h)

            by_cat = summary.get("by_category") or {}
            for cat, lbl in self.category_labels.items():
                val = by_cat.get(cat)
                lbl.setText(
                    f"{self._t(f'cat.{cat}')}: {dash if val is None else val}"
                )

            compare = summary.get("compare")
            if isinstance(compare, dict) and compare.get("baseline") is not None:
                direction = compare.get("direction")
                key = {
                    "more": "home.compareMore",
                    "less": "home.compareLess",
                    "normal": "home.compareNormal",
                }.get(str(direction), "home.compareNormal")
                self.compare_label.setText(self._t(key, {"n": compare["baseline"]}))
            else:
                self.compare_label.setText(self._t("home.compareUnknown"))

    _MAIN_WINDOW_CLASS = MainWindow
    return _MAIN_WINDOW_CLASS


def get_main_window_class():
    """延迟导入 PySide6 并返回 MainWindow 类（确保调用方可先配置 QT_QPA_PLATFORM）。"""
    return _create_main_window_class()


# ------------------------------------------------------------------ CLI 入口


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scam.linux_desktop",
        description="Linux 原生桌面壳（PySide6 QtWidgets）",
    )
    parser.add_argument("--root", default=None, help="实例根目录（预留，与 linux_shell 同风格）")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"服务监听地址（默认 {DEFAULT_HOST}）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"服务端口（默认 {DEFAULT_PORT}）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv[:1])
    MainWindow = get_main_window_class()
    api = DesktopApi(host=args.host, port=args.port)
    win = MainWindow(api=api)
    win.showFullScreen()
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
