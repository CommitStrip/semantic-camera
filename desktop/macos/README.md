# macOS 原生桌面外壳

使用原生 Swift + AppKit + `WKWebView` 构建，零第三方 GUI 依赖，与 Windows 桌面壳共用同一套 `scam.desktop/v1` stdio JSONL 协议（Python 侧在 `scam/win11_desktop.py`）。

## 运行约定
- 仅允许导航到后端登记的 `http://127.0.0.1:<port>` origin；外部 `https://` 链接仅在用户点击后交系统浏览器打开；
- 关闭窗口时提供「继续后台值守 / 停止并退出 / 取消」三选一；
- 顶部菜单栏常驻快捷入口（打开工作台 / 停止并退出）；
- `Info.plist` 已声明 `NSCameraUsageDescription` 与 `NSLocalNetworkUsageDescription`。

## 构建 `.app`

```bash
# 仅构建原生壳（开发联调，可用 SEMANTIC_CAMERA_PYTHON 指定 .venv/bin/python）
python packaging/build_macos.py --shell-only

# 构建完整自包含 .app（含 PyInstaller 冻结后端）
python packaging/build_macos.py

# 构建并打 .dmg 磁盘镜像
python packaging/build_macos.py --dmg
```

## 发布与签名

本地 `python packaging/build_macos.py --dmg` 仍只做 ad-hoc 签名，产物仅用于开发和受控测试。公开发布走 `.github/workflows/release-macos.yml`：它要求 Developer ID Application 证书和 App Store Connect API key，按嵌套代码从内到外签名、启用 Hardened Runtime、加入可信时间戳，再用 Apple `notarytool` 公证并 staple。签名、公证、staple、`spctl` 任一步失败都会停止，且不会上传资产。

在 GitHub 仓库 Actions secrets 中配置 `MACOS_CERTIFICATE_P12_BASE64`、`MACOS_CERTIFICATE_PASSWORD`、`APPLE_API_KEY_P8_BASE64`、`APPLE_API_KEY_ID` 和 `APPLE_API_ISSUER_ID`。随后推送与 `pyproject.toml` 版本一致的 `v<version>` 标签。成功后工作流只创建或更新**草稿** Release；核对 Windows 安装包和 Mac DMG 后，再由发布负责人手动发布。工作流不修改已公开的 Release。

当前 `v0.2.1` 标签早于 macOS 实现，不能用它生成 Mac 包；下一版需在 macOS PR 合并后使用新版本号和新标签。即使 CI 中 Gatekeeper 检查通过，首次公开前仍应在干净 Mac 上做安装/启动验收。

开发模式直接运行壳（指向本机 `.venv`）：
```bash
SEMANTIC_CAMERA_PYTHON="$PWD/.venv/bin/python" open dist/macos/SemanticCamera.app
```

## 检测模型配置

向导和打包版工作台为内置检测模型保存 `@bundled/rtmdet-n-person.onnx`，
移动或重命名 `.app` 后仍从当前安装包加载。若将 `detector.model` 改为自选文件路径，
该文件缺失时会报告检测不可用，不会用同名内置权重代替。

用独立命令检查打包版时，必须指定目标应用路径（也支持移动或改名后的包）：
`scam-macos-preflight --app-bundle "/path/to/SemanticCamera.app"`。
不指定时只检查当前运行环境，不会借用其他安装包的权重。预检不会运行检测或验证精度。

## 排查原生预览

用 `defaults write com.semantic-camera.desktop WebInspectorEnabled -bool true`
启用原生 Web Inspector，重启应用后附加并停用缓存，再刷新首页捕获初始请求。
验证切页是否释放视频连接时，以后端的活动 TCP 连接为准，而不只看画面是否恢复。
