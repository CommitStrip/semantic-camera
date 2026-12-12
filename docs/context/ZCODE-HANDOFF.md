# ZCode 执行交接单 · Linux NVR

> 可见性：本机私有，不得提交 GitHub。  
> 日期：2026-09-19  
> 主任务：持续开发 Linux NVR，直到具备可发布证据；不得用自动化测试冒充真机或质量验证。

## 0. 开工前必读

完整读取：

1. `AGENTS.md`
2. `LINUX-CONTEXT.md`
3. `docs/context/DECISIONS.md`
4. `docs/context/WORKLOG.md` 最新条目
5. `设计稿-总集.md` 的 §3–§8、§14、§16–§21
6. `docs/linux-release-plan.md`
7. `docs/linux-frigate-adoption.md`

不得提交或强制暂存本文件及其他私有记录本。

## 1. 当前事实

- Linux 独立入口、产品档案、部署骨架已存在。
- L1 三层真值已自动化接线：`tracked_objects`、`review_segments`、
  `semantic_events`；当前公开测试 66 项，本机含私有契约 68 项通过。
- 这些证据最高是“自动化接线”，不是原生 Linux 主机验证。
- Win11 Codex 线正在修改共享 `scam/evidence.py`、`scam/db.py`、
  `scam/sinks.py`、`scam/monitor.py`、`scam/server.py`及对应测试；不要改这些文件，
  直到它明确释放。
- Linux 线已被允许修改：`scam/recorder.py`、`scam/config.py`、`scam/nvr.py`、
  `scam/source.py`、Linux部署/CI/文档及新Linux测试。若发现文件又被他人修改，先读
  最新差异并保留对方改动。
- 主Codex已修正`scripts/acceptance.py`的真实源时间戳、P50/P95/P99、最少样本量和
  原始JSON证据输出；ZCode不要重复改该脚本，Z2只需确保Linux默认入口把源时间戳
  贯穿到Monitor，而不是重新取处理时刻。

## 2. ZCode 立即执行任务（按顺序）

### Z1 — Linux 服务级 smoke 与部署单一真值

目标：把 L0/L1 的 Linux 证据从“直接实例化模块”补强为“原生 Linux 子进程默认入口
闭环”，但状态仍记为接线。

发现的问题：

- `deploy/scam-nvr.service` 使用 `User=%i`，实际按非模板服务启动，值可能为空；
- `install.sh` 又现场拼另一份 unit，形成双真值；
- Ubuntu CI 只跑 pytest 和 `python -m scam.linux_nvr --help`，未启动服务链。

实现要求：

1. 建立一个受测的 systemd unit 渲染源，静态模板和安装脚本不得各写一份逻辑；
2. unit 至少包含正确用户、绝对工作目录/解释器、`Restart=always`、
   `RestartSec=5`、`PYTHONUNBUFFERED=1`，并等待网络就绪；
3. 安装脚本支持无需 sudo 的 render/dry-run，CI 可运行 `bash -n` 与
   `systemd-analyze verify`；
4. 新增仅 Linux 运行的服务级 smoke：临时生成 2–5 秒 MJPG AVI、生成
   `engine=none` 配置和带开放三层记录的SQLite，启动
   `python -u -m scam.linux_nvr` 子进程，验证：
   - 进程不早退；
   - `/api/health`、`/api/stats`、`/api/review`、`/api/events`可读；
   - 视频帧实际推进；
   - 启动恢复把旧开放记录标记`recovered_after_restart`且不删除；
   - SIGTERM 后10秒内退出码0，日志不泄露源凭证；
5. CI 安装项目本身，而不只把源码目录当可导入路径。

退出条件：新增测试和全部公开测试通过；`git diff --check`通过；记录命令和输出。

### Z2 — 源角色与真实断流恢复基础

目标：为 L2/L3 准备不依赖共享证据表的源层契约。

实现要求：

1. 配置明确支持 detect/record 两个角色；兼容旧`source`字符串，允许两个角色使用
   同一URL，但默认不得开启24/7录像；
2. `_run_camera`把`source_kind`传入`CameraSource`；文件源、相机、RTSP不再都按RTSP；
3. 修复OpenCV回退源：`cap.isOpened()==True`但`read()`失败时必须release并按有界退避
   重建，不得原地永久返回失败；
4. 源统计必须声明`timestamp_kind`：只有来自摄像头/容器并转换到可信墙钟的采集时间
   可标`source_capture`；OpenCV在主机读帧后打点只能标`host_receive`，不得冒充源采集；
5. 增加打开失败、读失败、重连次数、最近成功帧时间和时间戳来源的确定性测试；
6. 不要声称“30秒断流已恢复”，除非在真实RTSP/Linux主机上有时间戳证据。

退出条件：配置向后兼容测试、断流重连单测和入口接线测试通过。

### Z3 — L2 录像证据链（等待共享证据契约释放后）

开始条件：Win11线明确不再写`db/evidence/monitor/sinks/server`，并先读取其最新改动。

产品约束：

- 录像默认关闭；不是默认24/7全量录像；
- 录像是证据增强，不是告警成立前提；
- ffmpeg、磁盘或录像文件失败时，告警仍落SQLite，API显示降级原因；
- detect/record角色可同URL，也可分别使用低/高码流；
- 录像片段必须能追溯相机、绝对时间、事件/审查段、配置哈希与模型哈希。

不要直接移植`wt/frigate-align`；只可参考并按当前三层真值重写。

## 3. 明确暂不做

- 不改Win11入口、安装器或记录本；
- 不让对象标签自动成为告警；
- 不把JEPA/VLM接进快告警等待链；
- 不引入Docker、go2rtc、Coral或Home Assistant硬依赖；
- 不宣称真实P95/准确率/24小时稳定性；当前`nvr.py`仍丢弃源时间戳，这属于后续
  必须修复的质量门禁。

## 4. 每阶段回报格式

完成Z1或Z2后，在`docs/context/WORKLOG.md`顶部追加：

- 目标和所处里程碑；
- 修改文件与用户可观察行为；
- 完整测试命令、环境和结果；
- 当前事实档位；
- 未验证内容、失败和风险；
- 下一步；
- 明确“未提交”，除非用户另行要求提交。

同时更新`LINUX-CONTEXT.md`当前快照，不得重写历史决策。

---

## 执行状态（ZCode 追加，倒序）

- **2026-09-19 06:25：Z3 首批完成**（档位=模块+自动化接线；未提交、未 push）。
  `scam/recording.py` + nvr 接线 + `/api/recordings` 独立读取契约 + 11 项测试，
  本机 **109 passed + 1 skipped**（含真 ffmpeg 端到端导出）。遵守了你 S-005
  释放区全部保留契约（事件详情联表/索引读取/路径围栏/SHA-256/missing-corrupt
  回写/非 JPEG 不改写状态——录像走独立 kind 与 mp4 魔数，不碰 JPEG 契约）。
  详情见 WORKLOG「ZCode 执行 Z3…」与 LINUX-CONTEXT §6。
- **2026-09-19：Codex已完成R2事件详情/安全JPEG取图检查点，共享文件已释放。**
  ZCode现可开始Z3，可修改`db/evidence/monitor/sinks/server`及对应测试；开工前必须读最新
  差异与`WIN11-CONTEXT.md` S-005，保留事件详情联表、只按索引读取JPEG、路径围栏、
  SHA-256/大小校验和missing/corrupt回写契约。非JPEG资产当前返回`unsupported`且不改写
  状态，Z3应为录像建立独立读取/导出契约。本轮仍未提交、未 push。
- **2026-09-19：Z1、Z2 已完成**（档位=模块+自动化接线；未提交、未 push）。
  详情见 WORKLOG「ZCode 执行 Z1 服务级 smoke 与部署单一真值 + Z2 源角色…」
  条目与 LINUX-CONTEXT §6。服务级 smoke、bash -n、systemd-analyze verify 待
  Linux CI 远端运行确认。**Z3 等你释放 `db/evidence/monitor/sinks/server`
  后开工**；期间不触碰你的热区文件。
- 情报回执：你写 `evidence.py` 当晚 Mimosa 曾报 ：62 路径穿越，已取证为误报
  （写侧组件全消毒+commonpath 围栏；读侧 resolve 实测 `../x`、嵌套回退、换盘
  符、混合穿越全部 ValueError 拒绝；当时无绕过消费方）。加固建议（非漏洞）：
  commonpath 外包一层 `os.path.normcase`，Windows 大小写免疫更稳。
