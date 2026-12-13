import Cocoa
import WebKit

final class MainWindowController: NSWindowController, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
    private static let themeDefaultsKey = "scam.ui.theme"
    private let webView: WKWebView
    private let session: BackendSession
    private var allowedOrigin: String?
    private var forceQuit = false
    private var restarting = false

    init(session: BackendSession) {
        self.session = session

        let savedMode = UserDefaults.standard.string(forKey: Self.themeDefaultsKey) ?? "system"
        let safeMode = (savedMode == "dark" || savedMode == "light" || savedMode == "system") ? savedMode : "system"

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        Self.installPlatformScript(config.userContentController, mode: safeMode)
        self.webView = WKWebView(frame: NSRect(x: 0, y: 0, width: 1280, height: 820), configuration: config)

        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1280, height: 820),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "语义摄像头"
        window.titlebarAppearsTransparent = true
        window.backgroundColor = .windowBackgroundColor
        window.minSize = NSSize(width: 960, height: 640)
        window.center()
        window.contentView = webView

        super.init(window: window)
        config.userContentController.add(self, name: "theme")
        applyWindowAppearance(mode: safeMode)
        window.delegate = self
        webView.navigationDelegate = self
        webView.uiDelegate = self
        if #available(macOS 13.3, *) {
            webView.isInspectable = UserDefaults.standard.bool(forKey: "WebInspectorEnabled")
        }
        loadStatusPage(title: "正在启动值守服务…", detail: "请稍候，本机工作台准备完成后将自动打开。")
    }

    private static func installPlatformScript(_ controller: WKUserContentController, mode: String) {
        controller.removeAllUserScripts()
        let script = WKUserScript(
            source: """
            document.documentElement.setAttribute('data-platform','macos');
            document.documentElement.setAttribute('data-macos-app','true');
            try { localStorage.setItem('scam.ui.theme', '\(mode)'); } catch (e) {}
            """,
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true
        )
        controller.addUserScript(script)
    }

    private func applyWindowAppearance(mode: String) {
        switch mode {
        case "dark":
            window?.appearance = NSAppearance(named: .darkAqua)
        case "light":
            window?.appearance = NSAppearance(named: .aqua)
        default:
            window?.appearance = nil
        }
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "theme",
              let payload = message.body as? [String: Any],
              let mode = payload["mode"] as? String,
              mode == "dark" || mode == "light" || mode == "system" else {
            return
        }
        UserDefaults.standard.set(mode, forKey: Self.themeDefaultsKey)
        Self.installPlatformScript(userContentController, mode: mode)
        applyWindowAppearance(mode: mode)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    func navigate(to urlString: String) {
        guard let url = URL(string: urlString),
              url.scheme == "http",
              url.host == "127.0.0.1",
              let port = url.port else {
            return
        }
        allowedOrigin = "http://127.0.0.1:\(port)"
        webView.load(URLRequest(url: url))
    }

    func showError(_ message: String) {
        loadStatusPage(title: "运行提示", detail: message)
        showAndActivate()
    }

    func showAndActivate() {
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func restartBackend() {
        showAndActivate()
        guard !restarting else { return }
        guard session.isRunning else {
            loadStatusPage(title: "正在启动值守服务…", detail: "请稍候，本机工作台准备完成后将自动打开。")
            _ = session.start()
            return
        }
        restarting = true
        loadStatusPage(title: "正在重新启动后台服务…", detail: "正在收口事件与关闭摄像头，完成后自动重新启动。")
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }
            let outcome = self.session.requestStop(timeoutSeconds: 10.0)
            // 收尾超过 10 秒时继续等旧后台退出，而不是放弃重启。
            let deadline = Date().addingTimeInterval(120)
            while outcome != .stopRequestFailed && self.session.isRunning && Date() < deadline {
                Thread.sleep(forTimeInterval: 0.5)
            }
            DispatchQueue.main.async {
                self.restarting = false
                if self.session.isRunning {
                    self.showError("后台尚未完全收口（状态：\(outcome.rawValue)），未重新启动。")
                    return
                }
                self.loadStatusPage(title: "正在启动值守服务…", detail: "请稍候，本机工作台准备完成后将自动打开。")
                _ = self.session.start()
            }
        }
    }

    func beginGracefulQuit() {
        loadStatusPage(title: "正在安全停止值守…", detail: "正在收口事件与关闭摄像头，请稍候。")
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }
            let outcome = self.session.requestStop(timeoutSeconds: 10.0)
            DispatchQueue.main.async {
                switch outcome {
                case .notRunning, .normalStopped, .exitedWithoutHandshake, .abnormalExitCode, .handshakeExitFailure:
                    self.forceQuit = true
                    NSApp.terminate(nil)
                case .timeout, .incompleteFinalization, .stopRequestFailed:
                    self.showError("后台尚未完全收口（状态：\(outcome.rawValue)），窗口保持打开以便核对。")
                }
            }
        }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if forceQuit || !session.isRunning {
            return true
        }
        let alert = NSAlert()
        alert.messageText = "关闭语义摄像头窗口"
        alert.informativeText = "值守服务仍在后台运行。请选择要执行的操作："
        alert.alertStyle = .informational
        alert.addButton(withTitle: "继续后台值守")
        let quitBtn = alert.addButton(withTitle: "停止并退出")
        if #available(macOS 11.0, *) {
            quitBtn.hasDestructiveAction = true
        }
        alert.addButton(withTitle: "取消")

        alert.beginSheetModal(for: sender) { [weak self] response in
            guard let self = self else { return }
            switch response {
            case .alertFirstButtonReturn:
                sender.orderOut(nil)
            case .alertSecondButtonReturn:
                self.beginGracefulQuit()
            default:
                break
            }
        }
        return false
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard let url = navigationAction.request.url else {
            decisionHandler(.cancel)
            return
        }
        if url.scheme == "about" {
            decisionHandler(.allow)
            return
        }
        if let allowed = allowedOrigin,
           url.scheme == "http",
           url.host == "127.0.0.1",
           let port = url.port,
           "http://127.0.0.1:\(port)" == allowed {
            decisionHandler(.allow)
            return
        }
        if url.scheme == "https", navigationAction.navigationType == .linkActivated {
            NSWorkspace.shared.open(url)
        }
        decisionHandler(.cancel)
    }

    func webView(
        _ webView: WKWebView,
        createWebViewWith configuration: WKWebViewConfiguration,
        for navigationAction: WKNavigationAction,
        windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        guard let url = navigationAction.request.url else {
            return nil
        }
        if let allowed = allowedOrigin,
           url.scheme == "http",
           url.host == "127.0.0.1",
           let port = url.port,
           "http://127.0.0.1:\(port)" == allowed {
            NSWorkspace.shared.open(url)
            return nil
        }
        if url.scheme == "https" {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptAlertPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping () -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "好")
        presentPanel(alert) { _ in completionHandler() }
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptConfirmPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (Bool) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        presentPanel(alert) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptTextInputPanelWithPrompt prompt: String,
        defaultText: String?,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (String?) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = prompt
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
        field.stringValue = defaultText ?? ""
        alert.accessoryView = field
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        presentPanel(alert) {
            completionHandler($0 == .alertFirstButtonReturn ? field.stringValue : nil)
        }
    }

    private func presentPanel(_ alert: NSAlert, _ done: @escaping (NSApplication.ModalResponse) -> Void) {
        if let window = window, window.isVisible {
            alert.beginSheetModal(for: window, completionHandler: done)
        } else {
            done(alert.runModal())
        }
    }

    private func loadStatusPage(title: String, detail: String) {
        let escTitle = escapeHTML(title)
        let escDetail = escapeHTML(detail)
        let html = """
        <!doctype html>
        <html lang="zh-CN">
        <head><meta charset="utf-8"><meta name="color-scheme" content="dark light"><style>
        :root{--bg:#1C1C1E;--card:rgba(44,44,46,.88);--border:rgba(255,255,255,.14);--t1:rgba(255,255,255,.92);--t2:rgba(235,235,245,.66);--accent:#0A84FF;--track:rgba(255,255,255,.12);}
        @media (prefers-color-scheme: light){:root{--bg:#F5F5F7;--card:rgba(255,255,255,.92);--border:rgba(0,0,0,.10);--t1:rgba(0,0,0,.88);--t2:rgba(60,60,67,.70);--accent:#007AFF;--track:rgba(0,0,0,.08);}}
        body{font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC",sans-serif;background:var(--bg);color:var(--t1);
             display:flex;align-items:center;justify-content:center;height:100vh;margin:0;-webkit-font-smoothing:antialiased;}
        .card{max-width:440px;width:calc(100% - 48px);padding:28px 32px;border-radius:14px;background:var(--card);
              border:.5px solid var(--border);backdrop-filter:saturate(180%) blur(24px);-webkit-backdrop-filter:saturate(180%) blur(24px);
              box-shadow:0 18px 46px rgba(0,0,0,.22);text-align:center;}
        h1{font-size:17px;margin:0 0 8px 0;font-weight:600;letter-spacing:-.01em;}
        p{font-size:13px;color:var(--t2);margin:0;line-height:1.6;}
        .bar{height:4px;width:180px;margin:18px auto 0;border-radius:999px;background:var(--track);overflow:hidden;}
        .bar i{display:block;height:100%;width:42%;border-radius:999px;background:var(--accent);animation:slide 1.3s ease-in-out infinite alternate;}
        @keyframes slide{from{transform:translateX(-15%)}to{transform:translateX(155%)}}
        </style></head>
        <body><div class="card"><h1>\(escTitle)</h1><p>\(escDetail)</p><div class="bar"><i></i></div></div></body>
        </html>
        """
        webView.loadHTMLString(html, baseURL: nil)
    }

    private func escapeHTML(_ text: String) -> String {
        text
            .replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
            .replacingOccurrences(of: ">", with: "&gt;")
            .replacingOccurrences(of: "\"", with: "&quot;")
    }
}
