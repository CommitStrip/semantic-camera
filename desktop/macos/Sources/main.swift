import Cocoa

final class AppDelegate: NSObject, NSApplicationDelegate {
    private let session = BackendSession()
    private var windowController: MainWindowController?
    private var statusItem: NSStatusItem?

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMenuBar()

        let controller = MainWindowController(session: session)
        self.windowController = controller
        controller.showAndActivate()

        session.onNavigate = { [weak controller] url, _ in
            controller?.navigate(to: url)
        }
        session.onReady = { [weak controller] url in
            if !url.isEmpty {
                controller?.navigate(to: url)
            }
        }
        session.onFailed = { [weak controller] msg in
            controller?.showError(msg)
        }
        session.onFaulted = { [weak controller] msg in
            controller?.showError(msg)
        }

        _ = session.start()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        windowController?.showAndActivate()
        return true
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if !session.isRunning {
            return .terminateNow
        }
        windowController?.beginGracefulQuit()
        return .terminateCancel
    }

    private func setupMenuBar() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "语义摄像头"
        let menu = NSMenu()
        menu.addItem(NSMenuItem(title: "打开工作台", action: #selector(openWorkbench), keyEquivalent: "o"))
        menu.addItem(NSMenuItem(title: "重新启动后台服务", action: #selector(restartBackend), keyEquivalent: "r"))
        menu.addItem(NSMenuItem.separator())
        menu.addItem(NSMenuItem(title: "停止并退出", action: #selector(quitApp), keyEquivalent: "q"))
        item.menu = menu
        self.statusItem = item
    }

    @objc private func openWorkbench() {
        windowController?.showAndActivate()
    }

    @objc private func restartBackend() {
        windowController?.showAndActivate()
        if !session.isRunning {
            _ = session.start()
        }
    }

    @objc private func quitApp() {
        windowController?.beginGracefulQuit()
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
