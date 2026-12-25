import AppKit
import ApplicationServices
import AVFoundation
import Combine
import CoreGraphics
import Foundation
import MiniSkydiveKit
import SwiftUI

/// Central `@MainActor` state store driving the Floating Bar, Menu Bar, Settings, History,
/// OverlayController, BrainLauncher, and SkydiveSessionClient.
@MainActor
final class MiniSkydiveViewModel: ObservableObject {
    private static let defaultLLMSource = "siada"
    private static let defaultSiadaModel = "tencent-deepseek-v4.1-flash-1214"

    private let defaults = UserDefaults.standard
    private let speakerKey = "ms.saved.speakerFilterEnabled"
    @Published var speaker = SpeakerFilter()

    func setSpeaker(_ enabled: Bool) {
        defaults.set(enabled, forKey: speakerKey)
        session.configureSpeaker(enabled)
    }

    func resetSpeaker() {
        session.configureSpeaker()
    }

    var speakerPreference: Bool {
        defaults.object(forKey: speakerKey) as? Bool ?? speaker.enabled
    }

    var speakerStatus: String {
        guard connection == .connected else { return "未连接" }
        switch speaker.reason {
        case "intent_required": return "需要启用 Intent Mode"
        case "silero_required": return "需要 16 kHz Silero VAD"
        case "model_invalid": return "声纹模型或校准清单不可用，连续语音已暂停"
        case "inference_failed": return "声纹识别失败，请重新识别或关闭过滤"
        case "ack_timeout": return "后端确认超时，连续语音已暂停"
        case "uncertain", "timeout", "recognition_failed", "overflow", "epoch_changed": return "请说完整一点"
        default: break
        }
        switch speaker.state {
        case "applying": return "应用中…"
        case "off": return "已关闭"
        case "empty": return liveEnabled ? "等待第一条清晰指令" : "监听已暂停"
        case "provisional": return "已建立临时声纹，等待再次确认"
        case "active": return "正在过滤其他说话人"
        case "unsupported": return speaker.enabled ? "后端不支持，连续语音已暂停" : "后端不支持"
        default: return "不可用"
        }
    }
    private let llmKeyAccount = "vision_llm_api_key"
    private let asrKeyAccount = "remote_asr_api_key"
    private let cliCommandPreference = "ms.saved.siadaCLICommand"

    let brainLauncher = BrainLauncher()
    let session: SkydiveSessionClient
    let overlay = OverlayController()
    let hotkeys = GlobalHotkeyMonitor()

    // Connection & live runtime state
    @Published var connection: ConnectionStatus = .offline
    @Published var connectionNote: String? = nil
    @Published var phase: AgentPhase = .idle
    @Published var phaseLabel: String = "Listening"
    @Published var phaseDetail: String? = nil
    @Published var liveEnabled: Bool = true
    @Published var isSpeaking: Bool = false
    @Published var micLevel: Float = 0
    @Published var draftText: String = ""
    var siadaDockActive = false
    @Published var bubble: LiveBubble? = nil
    @Published var tasks: [TaskRecord] = []
    @Published var activeTask: TaskRecord? = nil

    // Persisted configuration
    @Published var brainWSURL: String {
        didSet { defaults.set(brainWSURL, forKey: "ms.brainWSURL") }
    }
    @Published var driveMode: Bool {
        didSet {
            defaults.set(driveMode, forKey: "ms.driveMode")
            session.setDriveMode(driveMode)
            refreshPermissions()
        }
    }
    @Published var letModelSeeOwnWindow: Bool {
        didSet {
            defaults.set(letModelSeeOwnWindow, forKey: "ms.seeOwnWindow")
            session.setIncludeOwnWindows(letModelSeeOwnWindow)
            overlay.setVisibleToCapture(letModelSeeOwnWindow)
        }
    }
    @Published var routeRepliesToCaptions: Bool {
        didSet {
            defaults.set(routeRepliesToCaptions, forKey: "ms.routeCaptions")
            overlay.model.routeRepliesToCaptions = routeRepliesToCaptions
        }
    }

    // Vision LLM + ASR API config
    @Published var llmSource: String
    @Published var siadaModel = ""
    @Published var siadaModelOverride: String
    @Published var siadaProvider = ""
    @Published var siadaError = ""
    @Published var siadaStatusRefreshing = false
    @Published var llmBaseURL: String = ""
    @Published var llmModel: String = ""
    @Published var llmTokenInput: String = ""
    @Published var hasSavedLLMToken: Bool = false

    @Published var asrMode: String = "local" // "local" | "siada" | "http"
    @Published var siadaASRProvider = ""
    @Published var siadaASRError = ""
    @Published var asrEndpoint: String = "https://api.siliconflow.cn/v1/audio/transcriptions"
    @Published var asrModel: String = "FunAudioLLM/SenseVoiceSmall"
    @Published var asrTokenInput: String = ""
    @Published var hasSavedASRToken: Bool = false

    @Published var configBanner: String? = nil
    @Published var isSavingConfig: Bool = false

    // Multi-device target (macOS Desktop vs Android Phone via ADB)
    @Published var deviceTarget: String = "auto"
    @Published var adbSerial: String = ""
    @Published var adbDevices: [String] = []

    // macOS Permissions snapshot
    @Published var hasScreenPermission: Bool = false
    @Published var hasAccessibilityPermission: Bool = false
    @Published var hasMicPermission: Bool = false
    @Published var micAuthStatus: AVAuthorizationStatus = .notDetermined
    @Published var screenCaptureBlocked: Bool = false
    @Published var micCaptureBlocked: Bool = false
    @Published var micSilentWarning: Bool = false
    @Published var accessibilityBlocked: Bool = false
    @Published var permissionBannerDismissed: Bool = false

    private let permissionGuide = PermissionGuideController()
    private var bubbleDismissWork: DispatchWorkItem?
    private var permissionTimer: Timer?
    private var lastScreenRetryAt: Date = .distantPast
    private var cancellables = Set<AnyCancellable>()
    var onToggleBarRequested: (() -> Void)?

    init() {
        let savedWS = defaults.string(forKey: "ms.brainWSURL") ?? MiniSkydiveConstants.defaultBrainWSURL
        if let command = ProcessInfo.processInfo.environment["SIADA_VOICE_CLI"],
           (command as NSString).isAbsolutePath,
           URL(fileURLWithPath: command).lastPathComponent == "siada-cli",
           FileManager.default.isExecutableFile(atPath: command) {
            defaults.set(command, forKey: "ms.saved.siadaCLICommand")
        }
        self.brainWSURL = savedWS
        self.driveMode = defaults.object(forKey: "ms.driveMode") == nil ? true : defaults.bool(forKey: "ms.driveMode")
        self.letModelSeeOwnWindow = defaults.bool(forKey: "ms.seeOwnWindow")
        self.routeRepliesToCaptions = defaults.bool(forKey: "ms.routeCaptions")
        self.llmSource = defaults.string(forKey: "ms.saved.llmSource") ?? Self.defaultLLMSource
        self.siadaModelOverride = defaults.string(forKey: "ms.saved.siadaModelOverride") ?? Self.defaultSiadaModel
        self.llmBaseURL = defaults.string(forKey: "ms.saved.llmBaseURL") ?? ""
        self.llmModel = defaults.string(forKey: "ms.saved.llmModel") ?? ""
        self.asrMode = defaults.string(forKey: "ms.saved.asrMode") ?? "local"
        self.asrEndpoint = defaults.string(forKey: "ms.saved.asrEndpoint") ?? "https://api.siliconflow.cn/v1/audio/transcriptions"
        self.asrModel = defaults.string(forKey: "ms.saved.asrModel") ?? "FunAudioLLM/SenseVoiceSmall"
        self.hasSavedLLMToken = KeychainStore.load(account: llmKeyAccount) != nil
        self.hasSavedASRToken = KeychainStore.load(account: asrKeyAccount) != nil

        let url = URL(string: savedWS) ?? URL(string: MiniSkydiveConstants.defaultBrainWSURL)!
        self.session = SkydiveSessionClient(wsURL: url)
        self.session.delegate = self
        let preference = defaults.object(forKey: speakerKey) as? Bool
        speaker = SpeakerFilter(preference: preference)
        session.restoreSpeakerPreference(preference)

        overlay.model.routeRepliesToCaptions = routeRepliesToCaptions
        overlay.model.objectWillChange
            .sink { [weak self] _ in self?.objectWillChange.send() }
            .store(in: &cancellables)

        NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)
            .merge(with: NotificationCenter.default.publisher(for: NSWindow.didBecomeKeyNotification))
            .sink { [weak self] _ in
                Task { @MainActor [weak self] in
                    self?.pollPermissionsAndRecover()
                }
            }
            .store(in: &cancellables)

        wireHotkeys()
        refreshPermissions()
    }

    var parsedWSURL: URL {
        URL(string: brainWSURL.trimmingCharacters(in: .whitespacesAndNewlines))
            ?? URL(string: MiniSkydiveConstants.defaultBrainWSURL)!
    }

    func startApp() {
        overlay.install()
        overlay.setVisibleToCapture(letModelSeeOwnWindow)
        hotkeys.start()
        refreshPermissions()
        proactivelyRequestMicIfNeeded()
        proactivelyRequestAccessibilityIfNeeded()
        startPermissionWatchdog()
        bootAndConnect()
    }

    private func proactivelyRequestAccessibilityIfNeeded() {
        guard !siadaDockActive, driveMode, !AXIsProcessTrusted(), !defaults.bool(forKey: "ms.promptedAccessibilityOnce") else { return }
        defaults.set(true, forKey: "ms.promptedAccessibilityOnce")
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.9) { [weak self] in
            guard let self, !self.siadaDockActive, self.driveMode, !AXIsProcessTrusted() else { return }
            let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
            _ = AXIsProcessTrustedWithOptions(opts)
            self.refreshPermissions()
        }
    }

    /// On fresh macOS installs (`LSUIElement = true`), proactively activate and trigger the native
    /// Microphone TCC prompt immediately instead of waiting for backend WebSocket handshake.
    private func proactivelyRequestMicIfNeeded() {
        guard liveEnabled, AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { [weak self] in
            guard let self else { return }
            guard AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined else {
                self.refreshPermissions()
                return
            }
            NSApp.activate(ignoringOtherApps: true)
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    self.refreshPermissions()
                    if granted && self.liveEnabled && self.connection == .connected && !self.session.micCapture.isRunning {
                        self.session.micCapture.start()
                    }
                }
            }
        }
    }

    func shutdown() {
        permissionGuide.dismiss()
        permissionTimer?.invalidate()
        permissionTimer = nil
        hotkeys.stop()
        session.disconnect()
        brainLauncher.stopIfOwned()
    }

    func bootAndConnect() {
        let wsURL = parsedWSURL
        session.updateEndpoint(wsURL)
        connection = .connecting
        connectionNote = "Starting local runtime..."

        var env: [String: String] = [:]
        env["SKYDIVE_LLM_SOURCE"] = defaults.string(forKey: "ms.saved.llmSource") ?? Self.defaultLLMSource
        env["SKYDIVE_SIADA_MODEL"] = defaults.string(forKey: "ms.saved.siadaModelOverride") ?? Self.defaultSiadaModel
        if let command = defaults.string(forKey: cliCommandPreference),
           FileManager.default.isExecutableFile(atPath: command) {
            env["SIADA_VOICE_CLI"] = command
        }
        if let savedURL = defaults.string(forKey: "ms.saved.llmBaseURL"), !savedURL.isEmpty {
            env["SKYDIVE_API_BASE_URL"] = savedURL
        }
        if let savedModel = defaults.string(forKey: "ms.saved.llmModel"), !savedModel.isEmpty {
            env["SKYDIVE_MODEL"] = savedModel
        }
        if let savedASRMode = defaults.string(forKey: "ms.saved.asrMode"), !savedASRMode.isEmpty {
            env["SKYDIVE_ASR_MODE"] = savedASRMode
        }
        if let savedASREndpoint = defaults.string(forKey: "ms.saved.asrEndpoint"), !savedASREndpoint.isEmpty {
            env["SKYDIVE_ASR_URL"] = savedASREndpoint
        }
        if let savedASRModel = defaults.string(forKey: "ms.saved.asrModel"), !savedASRModel.isEmpty {
            env["SKYDIVE_ASR_MODEL"] = savedASRModel
        }
        if let llmTok = KeychainStore.load(account: llmKeyAccount) {
            let cleanTok = Self.sanitizeASCIIIdentifier(llmTok)
            if !cleanTok.isEmpty {
                env["SKYDIVE_API_TOKEN"] = cleanTok
            }
        }
        if let asrTok = KeychainStore.load(account: asrKeyAccount) {
            let cleanAsrTok = Self.sanitizeASCIIIdentifier(asrTok)
            if !cleanAsrTok.isEmpty {
                env["SKYDIVE_ASR_TOKEN"] = cleanAsrTok
            }
        }

        Task {
            let outcome = await brainLauncher.ensureRunning(
                wsURL: wsURL,
                extraEnv: env,
                onProgress: { [weak self] msg in
                    Task { @MainActor in self?.connectionNote = msg }
                }
            )
            switch outcome {
            case .alreadyRunning, .started:
                self.connectionNote = nil
                await self.syncConfigFromBackend()
                Task { await self.syncDeviceFromBackend() }
                self.session.connect(
                    liveOn: self.liveEnabled,
                    driveMode: self.driveMode,
                    includeOwnWindows: self.letModelSeeOwnWindow
                )
            case .failed(let msg):
                self.connection = .unreachable
                self.connectionNote = msg
            }
        }
    }

    @discardableResult
    func syncConfigFromBackend() async -> Bool {
        guard !isSavingConfig,
              let cfg = await SkydiveSessionClient.fetchRuntimeConfig(wsURL: parsedWSURL),
              !isSavingConfig else { return false }
        llmSource = cfg.llmSource
        siadaModel = cfg.siadaModel
        siadaModelOverride = cfg.siadaModelOverride
        siadaProvider = cfg.siadaProvider
        siadaError = cfg.siadaError
        llmBaseURL = cfg.llmBaseURL
        llmModel = cfg.llmModel
        hasSavedLLMToken = cfg.llmHasToken || (KeychainStore.load(account: llmKeyAccount) != nil)
        asrMode = cfg.asrMode
        siadaASRProvider = cfg.siadaASRProvider
        siadaASRError = cfg.siadaASRError
        asrEndpoint = cfg.asrEndpoint
        asrModel = cfg.asrModel
        hasSavedASRToken = cfg.asrHasToken || (KeychainStore.load(account: asrKeyAccount) != nil)
        return true
    }

    /// Refresh only the CLI-derived fields, without replacing unsaved form edits.
    func refreshSiadaModelStatus() async {
        guard llmSource == "siada", !isSavingConfig, !siadaStatusRefreshing else { return }
        siadaStatusRefreshing = true
        defer { siadaStatusRefreshing = false }
        let cfg = await SkydiveSessionClient.fetchRuntimeConfig(wsURL: parsedWSURL)
        guard llmSource == "siada", !isSavingConfig else { return }
        guard let cfg else {
            siadaError = "暂时无法刷新模型信息，请稍后重试。"
            return
        }
        guard cfg.llmSource == "siada" else {
            siadaError = "保存并应用后即可查看当前 CLI 模型。"
            return
        }
        if !cfg.siadaModel.isEmpty {
            siadaModel = cfg.siadaModel
            siadaProvider = cfg.siadaProvider
        }
        siadaError = cfg.siadaError
    }

    private var backendHTTPBase: URL {
        var comps = URLComponents(url: parsedWSURL, resolvingAgainstBaseURL: false) ?? URLComponents()
        comps.scheme = (comps.scheme == "wss") ? "https" : "http"
        comps.path = ""
        comps.query = nil
        return comps.url ?? URL(string: "http://127.0.0.1:8790")!
    }

    func syncDeviceFromBackend(scanADB: Bool = false) async {
        var comps = URLComponents(url: backendHTTPBase.appendingPathComponent("v1/device"), resolvingAgainstBaseURL: false)
        if scanADB {
            comps?.queryItems = [URLQueryItem(name: "scan_adb", value: "1")]
        }
        guard let url = comps?.url,
              let (data, resp) = try? await URLSession.shared.data(for: URLRequest(url: url, timeoutInterval: 8)),
              (resp as? HTTPURLResponse)?.statusCode == 200,
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return }
        updateDevice(obj)
    }

    private func updateDevice(_ obj: [String: Any]) {
        let rawTarget = (obj["configured_target"] as? String) ?? "auto"
        self.deviceTarget = (rawTarget == "android") ? "android" : "auto"
        self.adbSerial = (obj["adb_serial"] as? String) ?? ""
        if let devs = obj["adb_devices"] as? [[String: Any]] {
            self.adbDevices = devs.compactMap { $0["serial"] as? String }
        }
    }

    func applyDeviceTarget(target: String? = nil, serial: String? = nil) {
        let target = target ?? deviceTarget
        let serial = serial ?? adbSerial
        deviceTarget = target
        adbSerial = serial
        Task {
            try? await saveDeviceTarget(target: target, serial: serial)
        }
    }

    func saveDeviceTarget(target: String, serial: String) async throws {
        let url = backendHTTPBase.appendingPathComponent("v1/device")
        var request = URLRequest(url: url, timeoutInterval: 8)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(["device_target": target, "adb_serial": serial])
        let (data, response) = try await URLSession.shared.data(for: request)
        guard (response as? HTTPURLResponse)?.statusCode == 200,
              let device = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw URLError(.badServerResponse)
        }
        updateDevice(device)
    }

    func openPhoneConsole() {
        let url = backendHTTPBase.appendingPathComponent("console")
        NSWorkspace.shared.open(url)
    }

    private static func sanitizeASCIIIdentifier(_ raw: String) -> String {
        let dashChars: Set<Character> = ["\u{2010}", "\u{2011}", "\u{2012}", "\u{2013}", "\u{2014}", "\u{2015}", "\u{2212}", "\u{FE58}", "\u{FE63}", "\u{FF0D}"]
        var normalized = String(raw.map { dashChars.contains($0) ? "-" : $0 })
        normalized = normalized.replacingOccurrences(of: "：", with: ":").replacingOccurrences(of: "／", with: "/")
        // Strip whitespace, zero-width chars, and stray macOS Option-key characters (e.g. Option+S -> 'ß' \xdf)
        let scalars = normalized.unicodeScalars.filter { $0.value >= 0x21 && $0.value <= 0x7E }
        return String(String.UnicodeScalarView(scalars))
    }

    func applyConfig(clearLLMToken: Bool = false, clearASRToken: Bool = false) {
        Task {
            _ = await saveRuntimeConfig(clearLLMToken: clearLLMToken, clearASRToken: clearASRToken)
        }
    }

    func saveRuntimeConfig(clearLLMToken: Bool, clearASRToken: Bool) async -> Bool {
        guard !isSavingConfig else { return false }
        isSavingConfig = true
        configBanner = nil
        defer { isSavingConfig = false }

        llmBaseURL = Self.sanitizeASCIIIdentifier(llmBaseURL)
        llmModel = Self.sanitizeASCIIIdentifier(llmModel)
        asrEndpoint = Self.sanitizeASCIIIdentifier(asrEndpoint)
        asrModel = Self.sanitizeASCIIIdentifier(asrModel)
        let newLLMTok = Self.sanitizeASCIIIdentifier(llmTokenInput)
        let newASRTok = Self.sanitizeASCIIIdentifier(asrTokenInput)

        let effectiveLLMTok: String? = clearLLMToken ? nil : (newLLMTok.isEmpty ? nil : newLLMTok)
        let effectiveASRTok: String? = clearASRToken ? nil : (newASRTok.isEmpty ? nil : newASRTok)

        let result = await SkydiveSessionClient.postRuntimeConfig(
            wsURL: parsedWSURL,
            llmSource: llmSource,
            llmBaseURL: llmBaseURL,
            llmModel: llmModel,
            siadaModelOverride: siadaModelOverride,
            llmToken: effectiveLLMTok,
            clearLLMToken: clearLLMToken,
            asrMode: asrMode,
            asrEndpoint: asrEndpoint,
            asrModel: asrModel,
            asrToken: effectiveASRTok,
            clearASRToken: clearASRToken
        )
        switch result {
        case .success(let updated):
            if clearLLMToken { KeychainStore.delete(account: llmKeyAccount) }
            else if let effectiveLLMTok { KeychainStore.save(account: llmKeyAccount, secret: effectiveLLMTok) }
            if clearASRToken { KeychainStore.delete(account: asrKeyAccount) }
            else if let effectiveASRTok { KeychainStore.save(account: asrKeyAccount, secret: effectiveASRTok) }
            llmTokenInput = ""
            asrTokenInput = ""
            llmSource = updated.llmSource
            siadaModel = updated.siadaModel
            siadaModelOverride = updated.siadaModelOverride
            siadaProvider = updated.siadaProvider
            siadaError = updated.siadaError
            defaults.set(updated.llmSource, forKey: "ms.saved.llmSource")
            defaults.set(updated.siadaModelOverride, forKey: "ms.saved.siadaModelOverride")
            llmBaseURL = updated.llmBaseURL
            llmModel = updated.llmModel
            asrMode = updated.asrMode
            siadaASRProvider = updated.siadaASRProvider
            siadaASRError = updated.siadaASRError
            asrEndpoint = updated.asrEndpoint
            asrModel = updated.asrModel
            hasSavedLLMToken = updated.llmHasToken || KeychainStore.load(account: llmKeyAccount) != nil
            hasSavedASRToken = updated.asrHasToken || KeychainStore.load(account: asrKeyAccount) != nil
            defaults.set(updated.llmBaseURL, forKey: "ms.saved.llmBaseURL")
            defaults.set(updated.llmModel, forKey: "ms.saved.llmModel")
            defaults.set(updated.asrMode, forKey: "ms.saved.asrMode")
            defaults.set(updated.asrEndpoint, forKey: "ms.saved.asrEndpoint")
            defaults.set(updated.asrModel, forKey: "ms.saved.asrModel")
            configBanner = "Saved & applied"
            return true
        case .failure(let err):
            configBanner = "Save failed: \(err.localizedDescription)"
            return false
        }
    }

    func toggleLive() {
        setLive(!liveEnabled)
    }

    func setLive(_ enabled: Bool) {
        liveEnabled = enabled
        session.setLive(enabled)
        if !enabled {
            isSpeaking = false
            micLevel = 0
        }
    }

    func submitDraft() {
        let text = draftText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        draftText = ""
        session.sendText(text)
    }

    func stopCurrentTask(scope: String = "user") {
        session.sendStop(scope: scope)
        if scope == "escape" {
            setLive(false)
        }
    }

    func dismissBubble() {
        bubbleDismissWork?.cancel()
        bubble = nil
    }

    func rerunTask(_ task: TaskRecord) {
        session.sendTaskAction("task.activate", taskId: task.id)
    }

    func dismissTask(_ task: TaskRecord) {
        session.sendTaskAction("task.dismiss", taskId: task.id)
        if activeTask?.id == task.id {
            activeTask = nil
        }
    }

    func clearCompletedTasks() {
        tasks.removeAll { !$0.isActive }
    }

    func refreshPermissions() {
        hasScreenPermission = CGPreflightScreenCaptureAccess()
        if hasScreenPermission && session.screenCapture.permissionDenied {
            session.screenCapture.clearPermissionDenied()
        }
        hasAccessibilityPermission = AXIsProcessTrusted()
        micAuthStatus = AVCaptureDevice.authorizationStatus(for: .audio)
        hasMicPermission = (micAuthStatus == .authorized)
        screenCaptureBlocked = !hasScreenPermission || session.screenCapture.permissionDenied
        micCaptureBlocked = liveEnabled && !hasMicPermission
        micSilentWarning = liveEnabled && hasMicPermission && session.micCapture.isDeliveringZeroSilence
        accessibilityBlocked = driveMode && !hasAccessibilityPermission
        if !screenCaptureBlocked && !micCaptureBlocked && !micSilentWarning && !accessibilityBlocked {
            permissionBannerDismissed = false
        }
    }

    func dismissPermissionBanner() {
        permissionBannerDismissed = true
    }

    func retryMicCapture() {
        if speaker.enabled { resetSpeaker() }
        session.micCapture.stop()
        if liveEnabled && hasMicPermission {
            session.micCapture.start()
        }
        refreshPermissions()
    }

    private func startPermissionWatchdog() {
        permissionTimer?.invalidate()
        permissionTimer = Timer.scheduledTimer(withTimeInterval: 2.5, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.pollPermissionsAndRecover()
            }
        }
    }

    private func pollPermissionsAndRecover() {
        refreshPermissions()
        guard connection == .connected else { return }

        // Only auto-start ScreenCaptureKit when preflight says authorized AND it did not already fail with TCC -3801,
        // so macOS never repeatedly pops the system Screen Recording modal while the user is opening System Settings.
        if (!siadaDockActive || liveEnabled) && hasScreenPermission && !session.screenCapture.permissionDenied && !session.screenCapture.isCapturing &&
            Date().timeIntervalSince(lastScreenRetryAt) >= 4.0 {
            lastScreenRetryAt = Date()
            Task {
                await session.retryScreenCaptureIfNeeded()
                await MainActor.run { self.refreshPermissions() }
            }
        }
        if liveEnabled && hasMicPermission && !session.micCapture.isRunning {
            session.micCapture.start()
        }
    }

    func relaunchApp() {
        let bundlePath = Bundle.main.bundleURL.path
        shutdown()
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/sh")
        proc.arguments = ["-c", "sleep 0.65 && /usr/bin/open -n \"$1\"", "--", bundlePath]
        try? proc.run()
        NSApp.terminate(nil)
    }

    func dismissPermissionGuide() {
        permissionGuide.dismiss()
    }

    func ensurePermissionsForDockListen() {
        refreshPermissions()
        let micStatus = AVCaptureDevice.authorizationStatus(for: .audio)
        if micStatus == .notDetermined {
            NSApp.activate(ignoringOtherApps: true)
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    self.refreshPermissions()
                    if granted {
                        if self.liveEnabled && self.connection == .connected {
                            self.session.micCapture.start()
                        }
                        self.guideMissingDesktopPermissions(chainAccessibility: true)
                    } else {
                        self.overlay.showCaption("请在系统设置中允许 Siada Voice 访问麦克风", ttlMs: 6000, isTranscript: false)
                        self.openPrivacyPane("Privacy_Microphone")
                    }
                }
            }
            return
        }
        if micStatus != .authorized {
            overlay.showCaption("请在系统设置中允许 Siada Voice 访问麦克风", ttlMs: 6000, isTranscript: false)
            openPrivacyPane("Privacy_Microphone")
            return
        }
        guideMissingDesktopPermissions(chainAccessibility: true)
    }

    private func guideMissingDesktopPermissions(chainAccessibility: Bool) {
        refreshPermissions()
        if !hasScreenPermission {
            overlay.showCaption("请将浮条中的 Siada Voice.app 拖入系统设置以允许录屏", ttlMs: 7000, isTranscript: false)
            requestScreenPermission(chainAccessibility: chainAccessibility)
        } else if driveMode && !hasAccessibilityPermission {
            overlay.showCaption("请将浮条中的 Siada Voice.app 拖入系统设置以允许辅助功能", ttlMs: 7000, isTranscript: false)
            requestAccessibilityPermission()
        }
    }

    func requestScreenPermission(chainAccessibility: Bool = false) {
        permissionGuide.present(
            kind: .screenRecording,
            onGranted: { [weak self] in
                guard let self else { return }
                self.session.screenCapture.clearPermissionDenied()
                self.refreshPermissions()
                Task {
                    await self.session.retryScreenCaptureIfNeeded()
                    await MainActor.run { self.refreshPermissions() }
                }
                if chainAccessibility && self.driveMode && !AXIsProcessTrusted() {
                    self.overlay.showCaption("录屏已授权，请继续拖入以允许辅助功能", ttlMs: 6000, isTranscript: false)
                    self.requestAccessibilityPermission()
                } else if self.siadaDockActive {
                    self.overlay.showCaption("录屏权限已就绪", ttlMs: 3500, isTranscript: false)
                }
            },
            onRelaunch: { [weak self] in
                self?.relaunchApp()
            }
        )
    }

    func requestAccessibilityPermission() {
        permissionGuide.present(
            kind: .accessibility,
            onGranted: { [weak self] in
                guard let self else { return }
                self.refreshPermissions()
                if self.siadaDockActive {
                    self.overlay.showCaption("辅助功能已授权，可以语音操作桌面了", ttlMs: 4000, isTranscript: false)
                }
            },
            onRelaunch: { [weak self] in
                self?.relaunchApp()
            }
        )
    }

    func requestMicPermission() {
        let status = AVCaptureDevice.authorizationStatus(for: .audio)
        switch status {
        case .notDetermined:
            // Activate first so macOS presents the native TCC prompt cleanly without System Settings covering it.
            NSApp.activate(ignoringOtherApps: true)
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    self.refreshPermissions()
                    if granted && self.liveEnabled && self.connection == .connected {
                        self.session.micCapture.start()
                    } else if !granted {
                        self.openPrivacyPane("Privacy_Microphone")
                    }
                }
            }
        case .denied, .restricted:
            openPrivacyPane("Privacy_Microphone")
        case .authorized:
            retryMicCapture()
        @unknown default:
            openPrivacyPane("Privacy_Microphone")
        }
    }

    func openSoundInputSettings() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.Sound-Settings.extension") {
            NSWorkspace.shared.open(url)
        }
    }

    private func openPrivacyPane(_ anchor: String) {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(anchor)") {
            NSWorkspace.shared.open(url)
        }
    }

    private func wireHotkeys() {
        hotkeys.onToggleVoiceMute = { [weak self] in
            Task { @MainActor in self?.toggleLive() }
        }
        hotkeys.onToggleFloatingBar = { [weak self] in
            Task { @MainActor in self?.onToggleBarRequested?() }
        }
        hotkeys.onToggleDrawMode = { [weak self] in
            Task { @MainActor in self?.overlay.toggleDrawMode() }
        }
        hotkeys.onEscapePressed = { [weak self] isDouble in
            Task { @MainActor in
                guard let self else { return }
                if self.overlay.handlesEscape && !isDouble {
                    self.overlay.clearInk()
                }
                if self.activeTask != nil || self.phase == .working || isDouble {
                    self.stopCurrentTask(scope: isDouble ? "escape" : "user")
                }
            }
        }
    }

    private func presentBubble(_ newBubble: LiveBubble, autoDismissAfter seconds: Double?) {
        bubbleDismissWork?.cancel()
        bubble = newBubble
        if let seconds {
            let work = DispatchWorkItem { [weak self] in
                if self?.bubble?.id == newBubble.id {
                    self?.bubble = nil
                }
            }
            bubbleDismissWork = work
            DispatchQueue.main.asyncAfter(deadline: .now() + seconds, execute: work)
        }
    }
}

// MARK: - SkydiveSessionDelegate

extension MiniSkydiveViewModel: SkydiveSessionDelegate {
    nonisolated func sessionDidUpdateSpeaker(_ filter: SpeakerFilter) {
        Task { @MainActor in
            self.speaker = filter
            if ["uncertain", "timeout", "recognition_failed", "overflow", "epoch_changed"].contains(filter.reason) {
                self.presentBubble(LiveBubble(text: "请说完整一点", isTranscript: false, isFinal: true,
                                              usesScreenCaption: self.siadaDockActive), autoDismissAfter: 2)
            }
        }
    }

    nonisolated func sessionDidChangeConnection(_ status: ConnectionStatus, detail: String?) {
        Task { @MainActor in
            self.connection = status
            self.connectionNote = (status == .connected) ? nil : detail
            if status == .connected {
                await self.syncConfigFromBackend()
            }
        }
    }

    nonisolated func sessionDidUpdatePhase(_ phase: AgentPhase, label: String, detail: String?) {
        Task { @MainActor in
            self.phase = phase
            self.phaseLabel = detail?.isEmpty == false ? detail! : label
            self.phaseDetail = detail
        }
    }

    nonisolated func sessionDidChangeLiveState(_ on: Bool, provider: String?) {
        Task { @MainActor in
            self.liveEnabled = on
            if !on {
                self.isSpeaking = false
                self.micLevel = 0
            }
        }
    }

    nonisolated func sessionDidUpdateVoiceActivity(speaking: Bool) {
        Task { @MainActor in
            self.isSpeaking = speaking
        }
    }

    nonisolated func sessionDidReceiveTranscript(_ text: String, final: Bool) {
        Task { @MainActor in
            let useCaption = self.siadaDockActive || (self.routeRepliesToCaptions && text.count <= 140)
            if useCaption {
                self.overlay.showCaption(text, ttlMs: final ? 4500 : nil, isTranscript: true)
            }
            self.presentBubble(
                LiveBubble(text: text, isTranscript: true, isFinal: final, usesScreenCaption: useCaption),
                autoDismissAfter: final ? 5.0 : nil
            )
        }
    }

    nonisolated func sessionDidReceiveReply(_ text: String) {
        Task { @MainActor in
            let useCaption = self.siadaDockActive || (self.routeRepliesToCaptions && text.count <= 180)
            if useCaption {
                self.overlay.showCaption(text, ttlMs: 8000, isTranscript: false)
            }
            self.presentBubble(
                LiveBubble(text: text, isTranscript: false, isFinal: true, usesScreenCaption: useCaption),
                autoDismissAfter: text.count > 160 ? nil : 12.0
            )
        }
    }

    nonisolated func sessionDidReceiveInk(_ instruction: InkDrawInstruction) {
        Task { @MainActor in
            self.overlay.applyInk(instruction)
        }
    }

    nonisolated func sessionDidUpdateTask(_ task: TaskRecord) {
        Task { @MainActor in
            if let idx = self.tasks.firstIndex(where: { $0.id == task.id }) {
                self.tasks[idx] = task
            } else {
                self.tasks.insert(task, at: 0)
                if self.tasks.count > 60 {
                    self.tasks.removeLast(self.tasks.count - 60)
                }
            }
            if task.isActive {
                self.activeTask = task
            } else if self.activeTask?.id == task.id {
                self.activeTask = nil
            }
        }
    }

    nonisolated func sessionDidExecuteClick(atDisplayPoint point: CGPoint) {
        Task { @MainActor in
            self.overlay.showClickRipple(atDisplayPoint: point)
        }
    }

    nonisolated func sessionDidUpdateMicLevel(_ level: Float) {
        Task { @MainActor in
            self.micLevel = level
        }
    }

    nonisolated func sessionDidReceiveError(code: String, message: String) {
        Task { @MainActor in
            self.refreshPermissions()
            if code == "screen" || code == "mic" {
                // Keep the compact permission strip visible rather than spamming transient toast bubbles
                return
            }
            let cleanMsg = message.trimmingCharacters(in: .whitespacesAndNewlines)
            if self.siadaDockActive {
                self.overlay.showCaption(cleanMsg.isEmpty ? "Request failed" : cleanMsg, ttlMs: 9000, isTranscript: false)
            }
            self.presentBubble(
                LiveBubble(text: cleanMsg.isEmpty ? "Request failed" : cleanMsg, isTranscript: false, isFinal: true, usesScreenCaption: self.siadaDockActive),
                autoDismissAfter: 9.0
            )
        }
    }
}
