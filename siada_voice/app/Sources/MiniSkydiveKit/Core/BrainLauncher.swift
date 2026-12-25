import Foundation

/// Locates, bootstraps (for standalone DMG installs), and manages the local Python
/// `skydive-agent serve` runtime process.
public final class BrainLauncher {
    public struct InstallRecord: Codable, Equatable, Sendable {
        public let python: String
        public let root: String

        public init(python: String, root: String) {
            self.python = python
            self.root = root
        }
    }

    public struct LaunchPlan: Equatable, Sendable {
        public let pythonExecutable: String
        public let workingDirectory: String
        public let configPath: String
        public let bootstrapScript: String?

        public init(pythonExecutable: String, workingDirectory: String, configPath: String, bootstrapScript: String? = nil) {
            self.pythonExecutable = pythonExecutable
            self.workingDirectory = workingDirectory
            self.configPath = configPath
            self.bootstrapScript = bootstrapScript
        }
    }

    public enum StartOutcome: Equatable, Sendable {
        case alreadyRunning
        case started
        case failed(String)
    }

    public static var supportDirectoryURL: URL {
        if let custom = ProcessInfo.processInfo.environment["SKYDIVE_SUPPORT_DIR"], !custom.isEmpty {
            return URL(fileURLWithPath: custom, isDirectory: true)
        }
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Skydive-Agent", isDirectory: true)
    }

    public static var logDirectoryURL: URL {
        if let custom = ProcessInfo.processInfo.environment["SKYDIVE_LOG_DIR"], !custom.isEmpty {
            return URL(fileURLWithPath: custom, isDirectory: true)
        }
        return FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Logs/Skydive-Agent", isDirectory: true)
    }

    public static var brainLogURL: URL {
        logDirectoryURL.appendingPathComponent("brain.log")
    }

    public static var installRecordURL: URL {
        supportDirectoryURL.appendingPathComponent("brain.json")
    }

    private let lock = NSLock()
    private var childProcess: Process?

    public init() {}

    /// Pure resolution of how to start the local Python runtime:
    /// 1. Embedded backend inside `MiniSkydive.app/Contents/Resources/backend` (standalone `.dmg`)
    /// 2. Registered `~/Library/Application Support/Skydive-Agent/brain.json` (source build)
    /// 3. Ancestor repo `.venv/bin/python` + `config.toml` when launched from `<repo>/app/build/`
    public static func resolvePlan(
        bundlePath: String = Bundle.main.bundlePath,
        supportDir: String = supportDirectoryURL.path,
        installRecord: InstallRecord? = readInstallRecord(),
        fileExists: (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }
    ) -> LaunchPlan? {
        // 1. Standalone DMG embedded backend:
        //    Prefer pre-bundled relocatable Python (`Contents/Resources/backend/python/bin/python3`)
        //    for instant zero-download launch without touching Xcode/CLT or PyPI.
        let embeddedBackend = (bundlePath as NSString).appendingPathComponent("Contents/Resources/backend")
        let embeddedConfig = (embeddedBackend as NSString).appendingPathComponent("config.toml")
        let embeddedPython = (embeddedBackend as NSString).appendingPathComponent("python/bin/python3")
        let setupScript = (embeddedBackend as NSString).appendingPathComponent("setup_runtime.sh")
        if fileExists(embeddedConfig) {
            if fileExists(embeddedPython) {
                return LaunchPlan(
                    pythonExecutable: embeddedPython,
                    workingDirectory: supportDir,
                    configPath: embeddedConfig,
                    bootstrapScript: nil
                )
            }
            let venvPython = (supportDir as NSString).appendingPathComponent("venv/bin/python")
            return LaunchPlan(
                pythonExecutable: venvPython,
                workingDirectory: supportDir,
                configPath: embeddedConfig,
                bootstrapScript: fileExists(setupScript) ? setupScript : nil
            )
        }

        // 2. Registered dev/repo install via brain.json
        if let rec = installRecord, fileExists(rec.python) {
            let cfg = (rec.root as NSString).appendingPathComponent("config.toml")
            if fileExists(cfg) {
                return LaunchPlan(pythonExecutable: rec.python, workingDirectory: rec.root, configPath: cfg)
            }
        }

        // 3. Walk up from bundlePath looking for `.venv/bin/python` + `config.toml`
        var cursor = (bundlePath as NSString).deletingLastPathComponent
        for _ in 0..<5 {
            if cursor.isEmpty || cursor == "/" { break }
            let py = (cursor as NSString).appendingPathComponent(".venv/bin/python")
            let cfg = (cursor as NSString).appendingPathComponent("config.toml")
            if fileExists(py) && fileExists(cfg) {
                return LaunchPlan(pythonExecutable: py, workingDirectory: cursor, configPath: cfg)
            }
            cursor = (cursor as NSString).deletingLastPathComponent
        }

        return nil
    }

    public static func readInstallRecord(at url: URL = installRecordURL) -> InstallRecord? {
        guard let data = try? Data(contentsOf: url) else { return nil }
        return try? JSONDecoder().decode(InstallRecord.self, from: data)
    }

    public static func isLocalURL(_ url: URL) -> Bool {
        guard let host = url.host?.lowercased() else { return false }
        return host == "127.0.0.1" || host == "localhost" || host == "::1"
    }

    public static func healthURL(from wsURL: URL) -> URL? {
        guard var comps = URLComponents(url: wsURL, resolvingAgainstBaseURL: false) else { return nil }
        comps.scheme = (comps.scheme == "wss") ? "https" : "http"
        comps.path = "/health"
        comps.query = nil
        return comps.url
    }

    public func ensureRunning(
        wsURL: URL,
        extraEnv: [String: String] = [:],
        timeoutSeconds: TimeInterval = 35,
        onProgress: (@Sendable (String) -> Void)? = nil
    ) async -> StartOutcome {
        guard Self.isLocalURL(wsURL) else {
            return .alreadyRunning
        }
        if await probeHealth(wsURL: wsURL) {
            return .alreadyRunning
        }
        guard let plan = Self.resolvePlan() else {
            return .failed("Local Python runtime not found. Run ./install.sh or reinstall from the DMG.")
        }

        // Run first-launch bootstrap script if needed (standalone DMG)
        let readyMarker = (Self.supportDirectoryURL.path as NSString).appendingPathComponent("venv/.miniskydive_ready")
        if let setup = plan.bootstrapScript,
           (!FileManager.default.isExecutableFile(atPath: plan.pythonExecutable)
            || !FileManager.default.fileExists(atPath: readyMarker)) {
            onProgress?("First launch: setting up local Python & speech runtime (~30s)…")
            let ok = await runBootstrap(scriptPath: setup, supportDir: Self.supportDirectoryURL.path)
            if !ok {
                return .failed("Failed to initialize Python runtime. Check ~/Library/Logs/Skydive-Agent/brain.log")
            }
        }
        onProgress?("Starting local Siada engine…")

        guard FileManager.default.isExecutableFile(atPath: plan.pythonExecutable) else {
            return .failed("Python executable missing at \(plan.pythonExecutable)")
        }

        let host = wsURL.host ?? "127.0.0.1"
        let port = wsURL.port ?? 8790

        do {
            try FileManager.default.createDirectory(
                at: URL(fileURLWithPath: plan.workingDirectory, isDirectory: true),
                withIntermediateDirectories: true
            )
            try FileManager.default.createDirectory(at: Self.logDirectoryURL, withIntermediateDirectories: true)
            let logURL = Self.brainLogURL
            if !FileManager.default.fileExists(atPath: logURL.path) {
                FileManager.default.createFile(atPath: logURL.path, contents: nil)
            }
            let logHandle = try FileHandle(forWritingTo: logURL)
            try logHandle.seekToEnd()

            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: plan.pythonExecutable)
            proc.currentDirectoryURL = URL(fileURLWithPath: plan.workingDirectory)
            proc.arguments = [
                "-B", "-m", "skydive_agent.cli", "serve",
                "--config", plan.configPath,
                "--host", host,
                "--port", String(port),
            ]
            var env = ProcessInfo.processInfo.environment
            let basePath = env["PATH"] ?? "/usr/bin:/bin"
            env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:\(basePath)"
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            if (env["LANG"] ?? "").isEmpty {
                env["LANG"] = "en_US.UTF-8"
            }
            for (k, v) in extraEnv where !v.isEmpty {
                env[k] = v
            }
            proc.environment = env
            proc.standardOutput = logHandle
            proc.standardError = logHandle

            try proc.run()
            lock.withLock { childProcess = proc }
        } catch {
            return .failed("Could not launch backend: \(error.localizedDescription)")
        }

        let deadline = Date().addingTimeInterval(timeoutSeconds)
        while Date() < deadline {
            if await probeHealth(wsURL: wsURL) {
                return .started
            }
            let terminated = lock.withLock { !(childProcess?.isRunning ?? false) }
            if terminated {
                return .failed("Backend exited during startup. Check ~/Library/Logs/Skydive-Agent/brain.log")
            }
            try? await Task.sleep(nanoseconds: 250_000_000)
        }
        return .failed("Timed out waiting for local backend on \(host):\(port)")
    }

    public func stopIfOwned() {
        let proc: Process? = lock.withLock {
            let p = childProcess
            childProcess = nil
            return p
        }
        guard let proc, proc.isRunning else { return }
        proc.terminate()
    }

    private func probeHealth(wsURL: URL) async -> Bool {
        guard let url = Self.healthURL(from: wsURL) else { return false }
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.5
        do {
            let (_, resp) = try await URLSession.shared.data(for: req)
            if let http = resp as? HTTPURLResponse {
                return (200..<300).contains(http.statusCode)
            }
            return false
        } catch {
            return false
        }
    }

    private func runBootstrap(scriptPath: String, supportDir: String) async -> Bool {
        await withCheckedContinuation { cont in
            DispatchQueue.global(qos: .userInitiated).async {
                let proc = Process()
                proc.executableURL = URL(fileURLWithPath: "/bin/bash")
                proc.arguments = [scriptPath, supportDir]
                do {
                    try FileManager.default.createDirectory(at: Self.logDirectoryURL, withIntermediateDirectories: true)
                    let logURL = Self.brainLogURL
                    if !FileManager.default.fileExists(atPath: logURL.path) {
                        FileManager.default.createFile(atPath: logURL.path, contents: nil)
                    }
                    let handle = try FileHandle(forWritingTo: logURL)
                    try handle.seekToEnd()
                    proc.standardOutput = handle
                    proc.standardError = handle
                    try proc.run()
                    proc.waitUntilExit()
                    cont.resume(returning: proc.terminationStatus == 0)
                } catch {
                    cont.resume(returning: false)
                }
            }
        }
    }
}
