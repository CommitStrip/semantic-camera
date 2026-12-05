# 语义摄像头 Windows 安装器

Inno Setup 6 安装脚本：当前用户安装，中文界面，开始菜单与可选桌面
快捷方式，Windows 卸载登记。不装服务、不自启、不开放远程访问。

## 前置条件

- [Inno Setup 6](https://jrsoftware.org/isinfo.php)（仅编译时需要；
  本包不含编译器，不自动下载）。
- 桌面壳 publish 输出目录（须含 `语义摄像头.exe` 与
  `backend\semantic-camera-backend.exe`），由宿主工程产出。

## 构建

**第一步：装配 staging**（`dotnet publish` 产出的是 `SemanticCamera.Desktop.exe`，
而安装器要求 `语义摄像头.exe`；缺这一步 `iscc` 会 `#error` 失败）：

```bat
dotnet publish desktop\win11 -c Release -p:Version=<版本号> -r win-x64 --self-contained true -o <publish目录>
python scripts\stage_win11_candidate.py --publish <publish目录> --backend <后端目录> --out <staging目录>
```

**壳必须自包含发布**（`--self-contained true -r win-x64`）：这样 .NET 8
运行时随包进入发布目录，目标机器不需要预装 .NET，用户装一个包就能用。
框架依赖发布（不带上述参数）产出的包在干净机器上会缺
`Microsoft.WindowsDesktop.App`，不得作为对外分发的包。体积差约 160 MB。

staging 会：把 apphost 复制为 `语义摄像头.exe`、**保留** `SemanticCamera.Desktop.dll`
等原名、后端整树置于 `backend\`、拒绝 WebView2 用户数据与日志/数据库残留。

**第二步：编译安装器**：

```bat
iscc /DAppVersion=<版本号> /DAppSource=<staging目录> ^
     /DBundledWebView2=<Evergreen引导程序路径> ^
     packaging\windows\semantic-camera.iss
```

- `<版本号>`：构建方必须传入项目版本；版本格式为**三段数字
  `MAJOR.MINOR.PATCH`**，以当前 `pyproject.toml` 的版本为准，每段
  1–4 位数字。脚本在编译期做该格式校验（拒绝空值、非数字段、
  空段、超过三段、路径字符与空白），与 `pyproject.toml` 的实际值
  一致性由构建方自行确认。
  **静态检查通过、ISPP 编译未验证**：本仓库的合同测试只解析脚本文本，
  不执行 ISPP 编译器；编译行为须由构建方在本机实测确认。
  编译成功只说明输入可生成安装器；完整安装、升级、卸载和运行仍须使用对应产品包验证，不能借用其他身份或版本的结果。
- `<发布目录>`：桌面壳 publish 输出目录的完整路径。

安装包输出至发布目录的上一级：`SemanticCamera-Setup-<版本号>.exe`。

## 安装行为

- 当前用户安装到 `{localappdata}\Programs\SemanticCamera`（不请求
  UAC、不写 Program Files）。
- 开始菜单创建"语义摄像头"快捷方式（指向用户桌面 EXE）。
- 桌面快捷方式可选（默认不勾选）。
- Windows"已安装的应用"可正常卸载（卸载登记含名称/版本/图标）。
- 用户数据 `{localappdata}\semantic-camera` 不在安装/卸载范围内；
  不删除用户外部模型、录像或自定义路径。
- 不开机自启、不装 Windows 服务、不开放远程访问。

## 运行条件与验证边界

- WebView2 Runtime 检测已实现：分别检查机器级和用户级注册信息中的
  `pv`；空值与 `0.0.0.0` 不视为可用。缺少运行时时，经用户同意打开
  官方下载页面，不自动下载或安装。
- 卸载前检查桌面壳与后端进程；可见窗口请求正常关闭，最多等待
  45 秒。进程仍在运行则取消卸载；托盘隐藏时提示用户先从托盘退出。
  不强制结束进程，用户数据保留。
- 默认编译采用产品身份；测试编译使用 `/DTestMode=1`，采用独立名称、安装目录和卸载登记。测试包不作为正常用户发布包。
- TestMode 不会自动改变应用运行时的用户数据根，测试启动仍须显式使用独立配置和数据路径。
- 正式产品身份的完整安装与运行应按具体包验收；最小载荷编译、测试身份的安装维护结果不能代替正式产品验收，也不证明功能或数据库迁移。
- 未签名产物须如实标注。安装成功不等于数字签名有效、模型质量达标、长稳通过或第三方再分发条件已满足。
- 用户配置、停机备份、卸载保留数据、云端外发和模型资源说明见[Windows 使用说明](../../docs/windows-user-guide.md)。

## 未接通项

- **安装后启动的实机闭环未验证**：安装、升级、卸载已实测通过（测试身份），
  但"从快捷方式启动 → 后端来自本安装目录 → 正常停止"的完整实机冒烟尚未签收。
- **测试身份与正式身份未切换**：当前产物使用 `SemanticCamera-Test-Setup`
  与测试 GUID；正式发布须改用产品身份重新编译。
- **未签名**：产物无代码签名，安装时会出现系统未知发布者提示。
- **依赖外部运行时**：需要系统 .NET 8 Desktop Runtime 与 WebView2 Runtime；
  安装脚本只检测并提示，不随包分发。
- **模型权重不随包分发**：检测模型经 `scripts/fetch_models.py` 获取；
  L2/L3 模型由使用者自备并遵守其上游许可。
