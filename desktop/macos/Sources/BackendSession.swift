import Foundation

enum StopOutcome: String {
    case notRunning
    case normalStopped
    case incompleteFinalization
    case handshakeExitFailure
    case abnormalExitCode
    case exitedWithoutHandshake
    case timeout
    case stopRequestFailed
}

final class BackendSession {
    static let schema = "scam.desktop/v1"
    static let maxLineBytes = 16 * 1024

    var onNavigate: ((String, String) -> Void)?
    var onReady: ((String) -> Void)?
    var onStopped: ((Int, [String]) -> Void)?
    var onFailed: ((String) -> Void)?
    var onFaulted: ((String) -> Void)?

    private var process: Process?
    private var stdinPipe: Pipe?
    private var stdoutPipe: Pipe?
    private var stderrPipe: Pipe?
    private let lock = NSLock()
    private var stopRequested = false
    private var stoppedSeen = false
    private var handshakeExitCode: Int?
    private var handshakeIncomplete: [String] = []
    private var diagnostics: [String] = []
    private let stopSemaphore = DispatchSemaphore(value: 0)

    static func resolveBackendLaunch() -> (executable: String, arguments: [String])? {
        let env = ProcessInfo.processInfo.environment
        if let explicit = env["SEMANTIC_CAMERA_BACKEND"], !explicit.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return (explicit, ["--desktop"])
        }
        if let resDir = Bundle.main.resourcePath {
            let bundled = (resDir as NSString).appendingPathComponent("backend/semantic-camera-backend")
            if FileManager.default.isExecutableFile(atPath: bundled) {
                return (bundled, ["--desktop"])
            }
        }
        let exeDir = (CommandLine.arguments[0] as NSString).deletingLastPathComponent
        let sibling = (exeDir as NSString).appendingPathComponent("../Resources/backend/semantic-camera-backend")
        if FileManager.default.isExecutableFile(atPath: sibling) {
            return (sibling, ["--desktop"])
        }
        if let py = env["SEMANTIC_CAMERA_PYTHON"], FileManager.default.isExecutableFile(atPath: py) {
            return (py, ["-u", "-m", "scam.macos", "--desktop"])
        }
        return nil
    }

    var isRunning: Bool {
        lock.lock()
        defer { lock.unlock() }
        return process?.isRunning ?? false
    }

    /// 后端被强杀时 macOS 没有 Job Object，随包 ffmpeg 会被 launchd 收养；只清理父进程已是 launchd 的随包 ffmpeg，
    /// 仍在收尾的旧后台的录像进程不动。
    static func killOrphanedBundledFFmpeg() {
        guard let resources = Bundle.main.resourcePath else { return }
        let ffmpeg = (resources as NSString).appendingPathComponent("backend/_internal/bin/ffmpeg")
        guard FileManager.default.isExecutableFile(atPath: ffmpeg) else { return }
        let pkill = Process()
        pkill.executableURL = URL(fileURLWithPath: "/usr/bin/pkill")
        pkill.arguments = ["-KILL", "-P", "1", "-f", "^" + NSRegularExpression.escapedPattern(for: ffmpeg) + " "]
        try? pkill.run()
        pkill.waitUntilExit()
    }

    func start() -> Bool {
        Self.killOrphanedBundledFFmpeg()
        guard let launch = Self.resolveBackendLaunch() else {
            DispatchQueue.main.async { [weak self] in
                self?.onFaulted?("未找到本机后端可执行文件（请检查应用包完整性或设置 SEMANTIC_CAMERA_BACKEND）。")
            }
            return false
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: launch.executable)
        proc.arguments = launch.arguments
        var env = ProcessInfo.processInfo.environment
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        let exeDir = (CommandLine.arguments[0] as NSString).deletingLastPathComponent
        let bundledBackend = (exeDir as NSString).appendingPathComponent("../Resources/backend/semantic-camera-backend")
        let appExe = Bundle.main.executablePath ?? CommandLine.arguments[0]
        if FileManager.default.isExecutableFile(atPath: bundledBackend),
           FileManager.default.isExecutableFile(atPath: appExe) {
            env["SEMANTIC_CAMERA_APP_PATH"] = appExe
        }
        proc.environment = env

        let inPipe = Pipe()
        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardInput = inPipe
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        // 上一个进程退出时留下的信号不能让下一次停止等待提前返回。
        while stopSemaphore.wait(timeout: .now()) == .success {}

        lock.lock()
        self.process = proc
        self.stdinPipe = inPipe
        self.stdoutPipe = outPipe
        self.stderrPipe = errPipe
        self.stopRequested = false
        self.stoppedSeen = false
        self.handshakeExitCode = nil
        self.handshakeIncomplete = []
        self.diagnostics = []
        lock.unlock()

        proc.terminationHandler = { [weak self] terminated in
            guard let self = self else { return }
            self.stopSemaphore.signal()
            self.lock.lock()
            let wasStopping = self.stopRequested || self.stoppedSeen
            let code = Int(terminated.terminationStatus)
            self.lock.unlock()
            if !wasStopping {
                Self.killOrphanedBundledFFmpeg()
                DispatchQueue.main.async {
                    self.onFaulted?("后台服务意外退出（退出码 \(code)）。")
                }
            }
        }

        do {
            try proc.run()
        } catch {
            DispatchQueue.main.async { [weak self] in
                self?.onFaulted?("启动后台服务失败：\(error.localizedDescription)")
            }
            return false
        }

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            self?.readStdoutLoop(outPipe.fileHandleForReading)
        }
        DispatchQueue.global(qos: .utility).async { [weak self] in
            self?.drainStderrLoop(errPipe.fileHandleForReading)
        }
        return true
    }

    func requestStop(timeoutSeconds: Double = 10.0) -> StopOutcome {
        lock.lock()
        guard let proc = self.process else {
            lock.unlock()
            return .notRunning
        }
        self.stopRequested = true
        let inPipe = self.stdinPipe
        lock.unlock()

        let cmd = "{\"schema\":\"\(Self.schema)\",\"command\":\"stop\"}\n"
        if let data = cmd.data(using: .utf8), let handle = inPipe?.fileHandleForWriting {
            do {
                try handle.write(contentsOf: data)
                try handle.close()
            } catch {
                if proc.isRunning {
                    return .stopRequestFailed
                }
            }
        }

        if proc.isRunning {
            let waitResult = stopSemaphore.wait(timeout: .now() + timeoutSeconds)
            if waitResult == .timedOut && proc.isRunning {
                return .timeout
            }
        }

        lock.lock()
        let seen = self.stoppedSeen
        let hsCode = self.handshakeExitCode ?? 0
        let incomplete = self.handshakeIncomplete
        lock.unlock()

        if !seen {
            return .exitedWithoutHandshake
        }
        if !incomplete.isEmpty {
            return .incompleteFinalization
        }
        if hsCode != 0 {
            return .handshakeExitFailure
        }
        if proc.terminationStatus != 0 {
            return .abnormalExitCode
        }
        return .normalStopped
    }

    private func readStdoutLoop(_ handle: FileHandle) {
        var buffer = Data()
        while true {
            let chunk = handle.availableData
            if chunk.isEmpty {
                break
            }
            buffer.append(chunk)
            while let nlIndex = buffer.firstIndex(of: 0x0A) {
                let lineData = buffer.subdata(in: buffer.startIndex..<nlIndex)
                buffer.removeSubrange(buffer.startIndex...nlIndex)
                if lineData.count > Self.maxLineBytes {
                    continue
                }
                if let line = String(data: lineData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines),
                   !line.isEmpty {
                    handleEventLine(line)
                }
            }
        }
    }

    private func drainStderrLoop(_ handle: FileHandle) {
        while true {
            let chunk = handle.availableData
            if chunk.isEmpty {
                break
            }
            if let text = String(data: chunk, encoding: .utf8) {
                lock.lock()
                diagnostics.append(String(text.prefix(200)))
                if diagnostics.count > 64 {
                    diagnostics.removeFirst(diagnostics.count - 64)
                }
                lock.unlock()
            }
        }
    }

    private func handleEventLine(_ line: String) {
        guard let data = line.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let schema = obj["schema"] as? String, schema == Self.schema,
              let event = obj["event"] as? String else {
            return
        }

        switch event {
        case "navigate":
            if let url = obj["url"] as? String, !url.isEmpty {
                let page = (obj["page"] as? String) ?? ""
                DispatchQueue.main.async { [weak self] in
                    self?.onNavigate?(url, page)
                }
            }
        case "ready":
            let url = (obj["url"] as? String) ?? ""
            DispatchQueue.main.async { [weak self] in
                self?.onReady?(url)
            }
        case "stopped":
            let code = (obj["exit_code"] as? Int) ?? 0
            let incomplete = (obj["incomplete"] as? [String]) ?? []
            lock.lock()
            self.stoppedSeen = true
            self.handshakeExitCode = code
            self.handshakeIncomplete = incomplete
            lock.unlock()
            DispatchQueue.main.async { [weak self] in
                self?.onStopped?(code, incomplete)
            }
        case "failed":
            let msg = (obj["message"] as? String) ?? (obj["code"] as? String) ?? "启动失败"
            DispatchQueue.main.async { [weak self] in
                self?.onFailed?(msg)
            }
        default:
            break
        }
    }
}
