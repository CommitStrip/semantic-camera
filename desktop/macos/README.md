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

当前构建脚本只做 ad-hoc 签名，生成的 `.dmg` 用于开发和受控测试，不是可公开分发的发布包。公开分发前，需要用 Developer ID Application 签署所有可执行文件、启用 Hardened Runtime 并加入可信时间戳；随后用 Apple `notarytool` 公证、staple 票据，并在干净的 Mac 上通过 Gatekeeper 验证。单独通过 `codesign --verify` 不代表 Gatekeeper 会接受该应用。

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
