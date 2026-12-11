import Cocoa
import WebKit

final class MainWindowController: NSWindowController, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate {
    private let webView: WKWebView
    private let session: BackendSession
    private var allowedOrigin: String?
    private var forceQuit = false

    init(session: BackendSession) {
        self.session = session

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        self.webView = WKWebView(frame: NSRect(x: 0, y: 0, width: 1280, height: 820), configuration: config)

        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1280, height: 820),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "语义摄像头"
        window.minSize = NSSize(width: 960, height: 640)
        window.center()
        window.contentView = webView

        super.init(window: window)
        window.delegate = self
        webView.navigationDelegate = self
        webView.uiDelegate = self
        loadStatusPage(title: "正在启动值守服务…", detail: "请稍候，本机工作台准备完成后将自动打开。")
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
        alert.addButton(withTitle: "停止并退出")
        alert.addButton(withTitle: "取消")

        let response = alert.runModal()
        switch response {
        case .alertFirstButtonReturn:
            sender.orderOut(nil)
            return false
        case .alertSecondButtonReturn:
            beginGracefulQuit()
            return false
        default:
            return false
        }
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

    private func loadStatusPage(title: String, detail: String) {
        let escTitle = escapeHTML(title)
        let escDetail = escapeHTML(detail)
        let html = """
        <!doctype html>
        <html lang="zh-CN">
        <head><meta charset="utf-8"><style>
        body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#0f172a;color:#e2e8f0;
             display:flex;align-items:center;justify-content:center;height:100vh;margin:0;}
        .card{max-width:460px;padding:28px 32px;border-radius:14px;background:#1e293b;
              box-shadow:0 10px 30px rgba(0,0,0,.35);text-align:center;}
        h1{font-size:18px;margin:0 0 10px 0;font-weight:600;}
        p{font-size:14px;color:#94a3b8;margin:0;line-height:1.6;}
        </style></head>
        <body><div class="card"><h1>\(escTitle)</h1><p>\(escDetail)</p></div></body>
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
