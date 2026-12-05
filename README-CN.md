<div align="center">

<img src="docs/logo.svg" width="104" alt="语义摄像头"/>

# 语义摄像头

**本机优先的摄像头事件记录器 —— Windows 11 值守工作站**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

版本 **0.1.0**（[pyproject.toml](pyproject.toml) 的 `[project].version`）—— 开发版，不是正式发布。

[**简体中文**](README-CN.md) · [**English**](README.md)

</div>

---

摄像头只负责"看见"，不负责说清发生了什么。本项目把摄像头画面里发生的事记成
**可追溯、可审计的事件**，全程在本机完成，并且每条记录都能与产生它的画面核对上。

设计原则：**事件是事实，模型输出是补充**。快路径（帧差门控 + 目标检测）无论是否
配置规则都会发现并记录事件；规则只决定什么值得告警。视觉语言模型可以为进行中的
事件追加明确标注的描述，但永远不能关闭事件、压制提醒或解除告警。

## ✅ 当前可安装即用的范围

用当前构建能真正依赖的，是这条线：

1. 装上，打开工作台；
2. 接入一路相机（RTSP 地址、本机摄像头序号，或一个视频文件）；
3. 开着值守；
4. 事件被自动发现并写入 SQLite —— 不配圈选、不配规则也照常记录；
5. 事件留存的证据与它记录的事实对得上。

这条线之外的能力都是可选项，**出厂关闭**：

- **图片理解（L3 语义描述）**——新建配置写的是 `l3.enabled = false`。启用需要
  本机模型目录，或显式配置的云端端点。
- **增量理解**（`l3.incremental`）——出厂关闭。
- **L2 关系增强**——出厂关闭；只有相机配置显式开启且模型材料就位时才运行。
- **录像**——默认关闭；需要片段证据时按相机显式开启。

**没有检测模型就没有事件与提醒**，这是值守的前提。见下文「模型」一节。

## 🧭 一个产品、一个入口

| 入口 | 用途 | 当前状态 |
|---|---|---|
| `python -m scam.win11` | 本机交互、首次设置、事件与证据审查、桌面打包 | 开发版；**未签名**，用安装器的测试身份构建——使用前请先读下文「已知未完成」 |

桌面壳（`desktop/win11/`）调用的就是同一个入口。`python -m scam.nvr` 保留为
装配层入口（`scam.win11 --legacy` 显式走它），新部署不需要直接引用。

Windows 的安装、备份、卸载与云端隐私见
[Windows 使用说明](docs/windows-user-guide.md)。

## 🚀 安装

### 从源码安装（两版通用）

需要 Python 3.10 或更高版本（见 [pyproject.toml](pyproject.toml) 的
`requires-python`）。

```bash
git clone https://github.com/CommitStrip/semantic-camera.git
cd semantic-camera
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[detect,vision]"                   # 领域核心只依赖 numpy；此二者为检测与视频解码
# 可选：pip install -e ".[discover]"   局域网摄像头发现（WS-Discovery）
# 可选：pip install -e ".[mqtt]"       通知出口
```

Windows 开发者可用 [deploy/install-win11.ps1](deploy/install-win11.ps1) 走同一条
路径：检查 Python >= 3.10、创建 `.venv`、安装
numpy / opencv-python-headless / onnxruntime / pillow、准备
`%LOCALAPPDATA%\semantic-camera` 作为数据目录，并生成 `start-nvr.bat`。
之后用 [deploy/start-win11.bat](deploy/start-win11.bat) 或 `python -m scam.win11` 启动。

### Windows 桌面包

```bat
python packaging\build_win11.py --check-deps     :: 检查构建依赖与版本
python packaging\build_win11.py                  :: PyInstaller one-dir 构建并打 zip
```

产物是 `dist/win11/语义摄像头/`（入口 `语义摄像头.exe`）与压缩包
`语义摄像头-win11-<版本号>.zip`，同时生成 `win11-manifest.json`（逐文件
SHA-256），可用 `--verify <zip>` 离线复核。

安装器脚本 [packaging/windows/semantic-camera.iss](packaging/windows/semantic-camera.iss)
**只在编译期**需要 **Inno Setup 6**；包内不含编译器。它按当前用户安装到
`{localappdata}\Programs\SemanticCamera`（不请求 UAC、不写 Program Files），
创建开始菜单快捷方式，桌面快捷方式可选（默认不勾选），登记正常的卸载项，
不装服务、不开机自启。脚本内有**两套应用身份**：正式的 `Default` 身份，以及用
`/DTestMode=1` 选出的隔离 `Test` 身份（独立名称、安装目录与卸载登记）。当前
产出的包使用的是 **Test** 身份。

## 🧠 模型——决定有没有事件的那一步

**没有检测模型就不会产生事件与提醒。** 下面两条路选一条走完，再期待看到东西。

**（a）安装包已内置检测模型。** 首次向导会预填模型路径，直接下一步即可开始值守。

**（b）未内置检测模型**（这是默认情况，也是从本源码树构建时的唯一情况）。取一次：

```bash
python scripts/fetch_models.py --list                       # 清单与就位状态
python scripts/fetch_models.py --model rtmdet-n-person      # 下载并按冻结哈希校验入位
```

只有 SHA-256 对上才会落位，不一致直接拒绝。然后在工作台的**模型管理**面板里
选用 `rtmdet-n-person` 作为检测模型。想用自己导出的权重：
`python scripts/fetch_models.py --verify-local <路径> --expect <sha256>`。

要构建随包内置模型的发行包，必须有
`packaging/MODEL-PROVENANCE.json`（名称/版本/URL/许可/SHA-256/来源缺一不可），
否则 `build_win11.py --with-model` 直接拒绝构建。该文件不在本源码树中，因此从
本源码构建出来的包一律走（b）。

可选的本地语义模型（L2 关系模型、L3 视觉语言模型）**不随包分发**，需自行提供并
遵守其上游许可：InternVL3.5（Apache-2.0）、RelateAnything（AGPL-3.0 及其模型
条款）。模型路径必须显式配置，程序不内置任何默认路径。

```bash
python scripts/model.py list                 # 有哪些、装没装、许可、缺哪个依赖
python scripts/model.py setup internvl-1b    # 下载 → 写配置 → 真跑一次推理
python scripts/model.py verify internvl-1b   # 再跑一次推理
python scripts/model.py doctor               # 体检当前配置并真跑一次
```

检测器精度（单段真实夜间画面 1259 帧，阈值 0.30）：**有人帧漏检 11%、空场景误报
2.9%**，CPU 上约 96–105 fps。人贴画面边缘、躺倒跪伏容易漏检——**不具备跌倒检测
能力**。单段素材不是全场景结论。

## 🧩 系统依赖

| 组件 | 用途 | 安装包是否自带 |
|---|---|---|
| .NET 8 Desktop Runtime（`Microsoft.WindowsDesktop.App 8.x`） | 桌面壳 | **不带，需自行安装。** 安装器只检测并给出官方下载页，不自动下载或安装 |
| Microsoft Edge WebView2 Evergreen Runtime | 桌面壳的界面 | **不带，需自行安装。** 同样是检测并提示 |
| Python 3.10+ | 仅源码安装路径需要 | **不带。** PyInstaller 包内嵌解释器，不需要系统 Python |
| Inno Setup 6 | 编译安装器 | **不带，仅编译期需要** |

## ⚠️ 已知未完成

1. **安装包未签名，且当前包使用测试身份。** 脚本定义了两套应用身份——正式
   `Default` 与隔离 `Test`；当前构建的是 `Test`，它以独立名称、安装目录和
   卸载登记安装，不能代替正式发布。
2. **真机理解质量未验收。** 样本量极小（3 条描述 / 40 帧 / 1 fps），理解质量门
   仍开放。
3. **L2 增强的净收益方向未定。** 多轮同条件对照的墙钟差符号来回跳，因此不宣称
   省钱、也不宣称加速。
4. **24 小时长跑未验证。** 双相机与真实 RTSP 的 L3/L4 端到端同样未验证；真实
   摄像头只实测到 L1/L2。
5. **理解路径上仍留有后续要削的负担**：防御分支、已删功能残留但运行期仍被引用的
   模块、部分历史设计残留。
6. **Windows 系统通知未接通。** 目前只有工作台页面横幅 + 自动回执，未接入系统
   通知中心。
7. **工作台仅监听 127.0.0.1、无认证。** 远程访问需要 SSH 隧道：
   `ssh -L 8600:127.0.0.1:8600 <主机>`。

## 🔒 隐私边界

- 默认数据不出本机：SQLite、证据、录像、模式档案全部留在本机。
- 云端图片理解需显式配置并同意外发采样图片与提示，可能产生服务费用；启用后运行时
  按配置请求，不是每次另弹确认。本地推理不需要云端 API。
- 工作台仅监听回环地址，且不带鉴权。
- 通知出口（MQTT / webhook）只在管理员显式配置后启动，载荷为最小化固定 schema
  （无凭据、无路径）。
- `cameras.json` 含摄像头凭据，已被 Git 忽略，绝不能提交。

## ↩️ 卸载与回滚

- 从 Windows「已安装的应用」卸载。用户数据
  `%LOCALAPPDATA%\semantic-camera` **不会被删除**；外部模型、录像与自定义路径
  不在安装器管理范围内，一并保留。
- 回滚 = 回到旧版目录或旧包重新启动。数据库不回写：schema 迁移只前向，拒绝降级写入。
- 配置与数据跟代码解耦，升级或回滚都不会触碰它们。

## 📁 仓库结构（主要路径）

```
scam/                   领域核心（纯 Python）：门控、检测、跟踪、网格、
                        裁决、事件事实、语义更新、SQLite、工作台 HTTP、
                        录像、产品入口（win11）
desktop/win11/          WebView2 桌面壳（C#）
packaging/              Windows 构建脚本、安装器脚本、第三方声明
deploy/                 Windows 开发者安装/启动脚本与验收包装脚本
scripts/                模型获取与校验、验收与测量工具
tests/                  pytest 用例
docs/                   运维 Runbook 与 Windows 使用说明
```

## License

项目代码采用 MIT，见 [LICENSE](LICENSE)。第三方代码、模型权重和其他资产分别
适用其条款；项目许可证不代表整包第三方资产均可无条件再分发。