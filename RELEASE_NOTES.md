# 发布说明 / RELEASE NOTES · v0.2.1

> Windows 11 桌面工作站候选发布包。本安装包**未代码签名**，首次运行 Windows SmartScreen 会提示「未知发布者」。

## 版本与形态

| 项目 | 内容 |
|---|---|
| 版本 | `0.2.1`（唯一版本源：`pyproject.toml` `[project].version`） |
| 桌面壳 | 自包含 .NET 8 WPF + WebView2（`语义摄像头.exe`，自带 .NET 8 Desktop Runtime） |
| 后端引擎 | PyInstaller 冻结独立后端（`backend\semantic-camera-backend.exe`） |
| 安装器身份 | 正式生产 AppId（`{BBA9D479-0BB1-4AF0-961A-CE9D645639B9}`），支持安装目录自选、单用户免提权与可选管理员提权安装 |
| 代码签名 | **无**。 |

## 包含与已接通能力

- **安装与启动**：默认仅当前用户安装至 `{localappdata}\Programs\SemanticCamera`（无需 UAC）；安装器支持自选任意目录，选择 `Program Files` / `Windows` 等受保护目录时通过 UAC `runas` 自动提权并继承所选目录继续安装；Windows 原生 `PeekNamedPipe` 命令通道修复了桌面关闭后后端残留问题。
- **检测与混合观察**：默认启用混合模式（随包内置 `rtmdet-n-person.onnx` 目标检测器 + 运动轨迹/帧差纯变化观察），可在设备设置中按路开启/关闭检测器。
- **事件连续归并、增量理解与时间线**：L4 连续事件语义归并（支持 `auto` / `rule` / `off` 热切换），支持事件内增量分段描述并在事件收尾时依据完整时间线汇总（L3）。
- **变化感知与原分辨率切图（L1）**：纯 CPU 双相位块级变化感知与等亮异色兜底，抑制实时流首帧空白事件；支持多变化区原分辨率切图打包、事件内新区域自动补抓，并可在设置页热切换。
- **视觉理解与扩展**：
  - 支持云端多模态服务（需显式开启外发同意并配置 API Key）或本机极速引擎（Ollama / llama.cpp OpenAI 兼容接口一键探测）；
  - 可选 `ERNIE Unlimited-SVG`（L2 视觉结构增强，支持云端/本机/关闭三种方式）。
- **全来源分段录像与回放**：支持网络流（RTSP）、本地视频文件以及本机摄像头（由值守采集线程通过 `ffmpeg` `pipe:0` 管道喂帧编码分段 MP4），并在事件详情联动展示相关录像。
- **Windows 原生集成**：单一系统托盘图标（修复双托盘与图标占位）、HKCU 开机自启（准确启动 `语义摄像头.exe`）、WinRT 原生系统横幅通知及设置内生效重启。

## 已知限制

1. **未签名安装包**：Windows SmartScreen 会弹出未知发布者提示；项目目录下带有沙箱低完整性标签的 `.exe` 需复制到项目目录外（如桌面/下载）后再双击安装。
2. **不包含深度学习全量推理框架（`torch` / `transformers`）**：当前 sideload 打包体积紧凑，直接加载原始 HuggingFace 权重需另行准备运行环境或使用 Ollama / llama.cpp / 云端服务。
3. **未内置 WebView2 运行时引导程序**：依赖目标机已有的 Microsoft Edge WebView2 Evergreen Runtime（Windows 11 默认自带）。
4. **检测器边界**：内置 `rtmdet-n-person` 在人员贴边、身体被遮挡或躺倒/跪伏姿态时可能漏检，**不具备跌倒检测能力**。
5. **交互式 GUI 实机验收边界**：安装器自动提权、托盘、录像与卸载流程已在单测与真实 `ffmpeg` 管线层验证，仍需在真实 Windows 桌面环境下双击完整走一遍安装/使用/卸载体验。
6. **模型描述不作为事实**：界面标注模型描述仅供参考，不自动关闭事件或压制告警；工作台仅监听 `127.0.0.1`。

## 安装、升级与卸载

- **安装与升级**：双击 `SemanticCamera-Setup-0.2.1.exe` 按向导完成安装（同 AppId 可直接覆盖升级，默认保留用户配置与数据目录 `%LOCALAPPDATA%\semantic-camera`）。
- **卸载**：通过 Windows「已安装的应用」或开始菜单卸载入口执行；卸载前若程序仍在后台值守，安装器会引导用户正常关闭而非强杀，且默认保留 `%LOCALAPPDATA%\semantic-camera` 中的用户配置、事件数据库与录像文件。

## 源码开发与构建参考

- 快速开始与源码运行方式见 [README-CN.md](README-CN.md) 与 [README.md](README.md)。
