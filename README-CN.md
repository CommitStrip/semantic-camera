<div align="center">

<img src="docs/logo.svg" width="160" alt="语义摄像头 — Semantic Camera"/>

[**English**](README.md) · 简体中文 · [Windows 使用说明](docs/windows-user-guide.md)

[![CI](https://github.com/CommitStrip/semantic-camera/actions/workflows/ci.yml/badge.svg)](https://github.com/CommitStrip/semantic-camera/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-0.2.1-blue)](https://github.com/CommitStrip/semantic-camera/releases)
[![Tests](https://img.shields.io/badge/tests-4400%2B%20passed-brightgreen)](https://github.com/CommitStrip/semantic-camera/actions)

**把摄像头画面里的"发生了什么"记成事实 · Turn what happens on camera into facts**

</div>

---

摄像头只负责**看见**，不负责说清发生了什么。语义摄像头把画面里发生的事记成**可追溯、可审计的事件**，全程在本机完成——每条记录都能与产生它的画面逐帧核对。

设计原则是**事件是事实，模型输出是补充**：快路径（帧差门控 + 目标检测）无论是否配置规则都会发现并记录事件，规则只决定什么值得告警；视觉语言模型可以为进行中的事件追加明确标注的描述，但**永远不能关闭事件、压制提醒或解除告警**。

## ✨ 核心特性

- **无规则事件发现**——帧差门控 + 目标检测自动发现变化并落库，不配圈选、不配规则也照常记录。规则只负责"值不值得告警"。
- **快路径零模型**——告警链路只有检测 + 网格规则，理解模型完全不参与，断模型不影响值守。
- **事件事实不可变**——初始观察写入后只追加不改写；后续理解为版本化追加，历史版本随时可回看对照。
- **提醒双事实**——"客户端已显示"（自动回执）与"用户已确认"（主动点击）分离，均持久化、幂等、重启保持。
- **崩溃不丢账**——启动时按最后活动时刻收口遗留记录，宽限窗后做一次性 CAS 复核，补账恰一次。
- **证据可核对**——事件留存的画面证据与其记录的事实可逐条对照，篡改可被逐字节检出。
- **首次环境基线**——向导式版本化场景基线，原始画面哈希核验，历史端点可回看。
- **隐私默认不出机**——SQLite、证据、录像、模式档案全部本机；工作台只监听回环，无认证也不对外。
- **单机可交付**——WebView2 桌面壳 + PyInstaller 冻结后端 + Inno Setup 安装器，装一个包即可运行。

## 📦 安装

### 桌面安装包（普通用户）

从 [Releases](https://github.com/CommitStrip/semantic-camera/releases) 下载
`SemanticCamera-Setup-0.2.1.exe`，双击安装。默认安装到
`{localappdata}\Programs\SemanticCamera`；也可以改选其他目录，选到
`Program Files` 这类受保护位置时会以管理员身份重新安装，装完照常可用。
不装服务、不开机自启。

> ⚠️ 安装包**未签名**，Windows 会提示未知发布者；当前使用安装器的**测试身份**构建。

### 从源码安装（开发者）

```bash
git clone https://github.com/CommitStrip/semantic-camera.git
cd semantic-camera
python -m venv .venv && . .venv\Scripts\activate

pip install -e ".[detect,vision]"    # 核心只需 numpy；此二者为检测与视频解码
pip install -e ".[discover]"         # 可选：局域网摄像头发现（WS-Discovery）
pip install -e ".[mqtt]"             # 可选：通知出口
pip install -e ".[local-model]"      # 可选：本地 VLM 理解栈（torch/torchvision/transformers）
```

Windows 开发者也可用 `deploy/install-win11.ps1` 走同一条路径：检查 Python ≥ 3.10、
创建 `.venv`、装好依赖、准备 `%LOCALAPPDATA%\semantic-camera` 数据目录并生成
`start-nvr.bat`。

### 系统依赖

| 组件 | 用途 | 安装包是否自带 |
|---|---|---|
| .NET 8 Desktop Runtime | 桌面壳 | **自带。** 壳按自包含方式发布，运行时在发布目录内 |
| Microsoft Edge WebView2 Evergreen | 桌面壳界面 | **自带。** 安装器随包分发官方引导程序，安装期静默安装；已装则跳过 |
| Python 3.10+ | 仅源码安装路径 | **不带。** PyInstaller 包内嵌解释器 |
| Inno Setup 6 | 编译安装器 | **不带，仅编译期需要** |

## 🧠 模型——决定有没有事件的那一步

**没有检测模型就不会产生事件与提醒。** 这是值守的前提，不是可选项。

```bash
python scripts/fetch_models.py --list                       # 清单与就位状态
python scripts/fetch_models.py --model rtmdet-n-person      # 下载并按冻结哈希校验入位
```

只有 SHA-256 对上才会落位，不一致直接拒绝。装好后在工作台的**模型管理**面板里选用
`rtmdet-n-person`。用自己的权重：`python scripts/fetch_models.py --verify-local <路径> --expect <sha256>`。

要构建随包内置模型的发行包，必须有 `packaging/MODEL-PROVENANCE.json`（名称/版本/
URL/许可/SHA-256/来源缺一不可），否则 `build_win11.py --with-model` 直接拒绝构建。

可选的理解模型**不随包分发**，需自备并遵守上游许可。本地理解走的是通用
Hugging Face transformers 通道（`AutoProcessor` + `generate`），**不绑定某个
模型族**：千问视觉模型（Qwen-VL / Qwen2.5-VL / Qwen3-VL）、InternVL、MiniCPM-V
等标准接口模型都能接，换模型通常不需要改代码。

路径必须显式配置，程序不内置默认路径。本地推理不出网。

```bash
python scripts/model.py list                 # 有哪些、装没装、许可、缺哪个依赖
python scripts/model.py setup internvl-1b    # 清单内模型：下载 → 写配置 → 真跑一次推理
python scripts/model.py doctor               # 体检当前配置并真跑一次
```

清单之外的模型（例如自己下载的千问视觉模型）不走 `pull`：把目录填进工作台模型面板
即可，见下一段。

本地模型的接入顺序：把千问视觉模型（或其它标准接口模型）下载到本机，在工作台
**设置**页的模型面板里填入目录并选中，会自动登记为可选模型。`scripts/model.py`
是同一套能力在命令行里的入口，适合批量或自动化场景。

本机实测参考：本地视觉模型在 CPU 上约 2.8 秒/帧，分辨率不影响耗时，并行无收益；
云端视觉模型约 5 秒/帧。选本地还是云端，看你要不要外发画面。

检测器精度（单段真实夜间画面 1259 帧，阈值 0.30）：**有人帧漏检 11%、空场景误报
2.9%**，CPU 上约 96–105 fps。人贴画面边缘、躺倒跪伏容易漏检——**不具备跌倒检测能力**。
单段素材不是全场景结论。

## 🚀 快速开始

```bash
# 1. 启动值守（首次会打开接入向导，摄像头地址等由向导写入用户目录）
python -m scam.win11

# 桌面应用同理，双击 语义摄像头.exe 即走同一入口

# 2. 浏览器打开工作台（仅回环，远程走 SSH 隧道）
#    http://127.0.0.1:8600
ssh -L 8600:127.0.0.1:8600 <主机>

# 3. 验收与测量
python scripts/measure_report.py --db %LOCALAPPDATA%/semantic-camera/storage/events-v3.db
python scripts/pkg_soak.py --exe build/staging/语义摄像头.exe   # 发行包独立运行验收
```

## 🏗️ 工作原理

```mermaid
flowchart LR
    SRC["视频 / RTSP / 摄像头"] --> GATE["T0 门控<br/>帧差 · 亚毫秒"]
    GATE -->|有变化| DET["T1 检测<br/>RTMDet · 运动触发"]
    DET --> RULE["裁决<br/>网格规则 · 告警 ≤1s · 零模型"]
    DET --> OBS["对象观察<br/>源帧身份 · 证据"]
    RULE --> FACT["📋 事件事实<br/>不可变初始观察"]
    OBS --> FACT
    FACT --> UI["🖥 工作台<br/>时间线 · 详情 · 提醒"]
    FACT -.->|出厂关闭| L2["T2a/b 关系与理解<br/>嵌入比对 · VLM"]
    L2 -.->|追加，不改写| FACT2["补充描述<br/>版本化 · 标注可能有误"]
    FACT2 --> UI
```

| 层 | 内容 | 默认 | 说明 |
|---|---|---|---|
| T0 | 帧差门控 | **开** | 逐帧亚毫秒，决定要不要看 |
| T1 | 目标检测（RTMDet） | **需模型** | 缺模型只跑门控，不产生对象 |
| 裁决 | 网格规则告警 | **开** | 结构条件，告警路径零模型 |
| 事实 | 事件事实 + 初始观察 | **开** | 不可变、可审计、带证据 |
| T2a | 嵌入比对（关系） | 关 | 需显式开启且模型材料就位 |
| T2b | VLM 深理解 | 关 | 需本机模型或显式云端端点 |
| T3 | 习惯化沉淀 | 关 | 降低长期理解调用量 |

## 📁 仓库结构

```
scam/                      领域核心（纯 Python，141 个模块）
  gate.py                  T0 帧差门控（含轨迹判据）
  motion_verdict.py        门控拿不准时由理解模型判"值不值得记"
  rtmdet_detector.py       T1 RTMDet 检测适配
  convergence_factory.py   运行时装配（L1—L4 统一在这里接线）
  win11_convergence.py     值守运行时（相机、事件、理解、推送）
  verdict.py, zones.py     网格裁决与区域
  db.py                    SQLite schema（四层事件真值）
  event_store.py           事件库（迁移钉版、幂等、生命周期）
  event_projector.py       观察 → 事件事实投影
  evidence.py              证据资产（哈希、引用、围栏）
  server.py, server_routes.py, server_state.py   工作台 HTTP（API + 内嵌界面）
  ui/                      工作台前端（原生 JS，无构建链）
  recorder.py              分段录像（默认关闭）
  understanding_worker.py  理解 worker（逐段描述、时间线、L4 汇总）
  understanding_layers.py  L3/L4 分层编排与事件内增量理解
  l3_narrative.py          L4 叙事（按整条时间线汇总）
  hf_vlm.py                通用 transformers 视觉模型通道（不限模型族）
  local_openai_l3.py       本机 OpenAI 兼容端点（Ollama / llama.cpp）
  l2_unlimited_svg.py      L2 视觉结构增强（MIT）
  slow_path.py             慢系统抽象
  win11*.py                Windows 交付链：入口、收敛运行时、桌面壳桥、
                           首次设置、L2/L3/L4、验收
desktop/win11/             WebView2 桌面壳（C#，自包含发布）
packaging/                 PyInstaller 构建、Inno Setup 安装器、第三方声明
deploy/                    Windows 安装/启动脚本、R3 原生重启验收包装
scripts/                   模型获取与校验、验收、测量、长稳与基准工具
tests/                     pytest 用例（4400+）
docs/                      Windows 使用说明、logo
```

## ⚠️ 已知未完成

1. **安装包未签名，且当前使用测试身份。** 脚本定义 `Default` 与 `Test` 两套应用身份；
   当前包用 `Test`，以独立名称、安装目录与卸载登记安装，不能代替正式发布。
2. **真机理解质量未验收。** 样本量极小（3 条描述 / 40 帧 / 1 fps），理解质量门仍开放。
3. **L2 增强净收益方向未定。** 多轮同条件对照的墙钟差符号来回跳，不宣称省钱也不宣称加速。
4. **24 小时长跑未验证。** 双相机与真实 RTSP 的 L3/L4 端到端同样未验证；真实摄像头
   只实测到 L1/L2。
5. **Windows 系统通知未接通。** 目前只有工作台页面横幅 + 自动回执。
6. **工作台仅监听 127.0.0.1、无认证。** 远程访问需 SSH 隧道。
7. **模型描述不作为事实。** 界面一律标注"模型补充描述，可能有误，待结合证据核对"；
   模型文本不能关闭事件、压制提醒或解除告警。
8. **三项测试失败为既有问题**（与本仓库首个版本无关）：2 项浏览器用例缺
   `SCAM_CANDIDATE_SCREENSHOT_DIR` 环境变量；1 项事件库水位断言数值不符。

## 🔒 隐私边界

- 默认数据不出本机：SQLite、证据、录像、模式档案全部留在本机。
- 云端图片理解需显式配置并同意外发采样图片与提示，可能产生服务费用；启用后按配置
  请求，不是每次另弹确认。本地推理不需要云端 API。
- 通知出口（MQTT / webhook）只在管理员显式配置后启动，载荷为最小化固定 schema
  （无凭据、无路径）。
- `cameras.json` 含摄像头凭据，已被 Git 忽略，绝不能提交。

## ↩️ 卸载与回滚

- 从 Windows「已安装的应用」卸载。用户数据 `%LOCALAPPDATA%\semantic-camera`
  **不会被删除**；外部模型、录像与自定义路径不在安装器管理范围内，一并保留。
- 回滚 = 回到旧版目录或旧包重新启动。数据库不回写：schema 迁移只前向，拒绝降级写入。
- 配置与数据跟代码解耦，升级或回滚都不会触碰它们。

## 🙏 致谢

- [vus / video-understanding-skill](https://github.com/CommitStrip/video-understanding-skill)——
  变化观察的上游（本项目唯一上游：VUS）。
- [RTMDet](https://github.com/open-mmlab/mmdetection)——目标检测。权重按各自许可单独分发，
  路径由使用者显式配置。
- [Transformers](https://github.com/huggingface/transformers)（Apache-2.0）——本地视觉模型
  的通用接入层：`AutoProcessor` + `generate`，可接千问视觉模型（Qwen-VL 系列）、
  InternVL、MiniCPM-V 等标准接口模型，不绑定单一模型族。权重不随包分发，
  各自遵守上游许可。
- [Unlimited-SVG](https://github.com/PaddlePaddle/PaddleMIX)（MIT）——L2 视觉结构增强。
- [RelateAnything / relsgg](https://huggingface.co/maelic/relsgg-vits16plus)（AGPL-3.0 及其
  模型条款）——可选的 L2 关系后端，不随包分发。
- [OpenCV](https://opencv.org/)（Apache-2.0）、[onnxruntime](https://github.com/microsoft/onnxruntime)（MIT）、
  [SQLite](https://sqlite.org/)（Public Domain）、[Inno Setup](https://jrsoftware.org/isinfo.php)。

## License

MIT © 2026
