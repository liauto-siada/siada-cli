import AppKit
import CoreGraphics
import Foundation
import os

/// Callbacks delivered on the main queue from `SkydiveSessionClient`.
public protocol SkydiveSessionDelegate: AnyObject {
    func sessionDidUpdateSpeaker(_ filter: SpeakerFilter)
    func sessionDidChangeConnection(_ status: ConnectionStatus, detail: String?)
    func sessionDidUpdatePhase(_ phase: AgentPhase, label: String, detail: String?)
    func sessionDidChangeLiveState(_ on: Bool, provider: String?)
    func sessionDidUpdateVoiceActivity(speaking: Bool)
    func sessionDidReceiveTranscript(_ text: String, final: Bool)
    func sessionDidReceiveReply(_ text: String)
    func sessionDidReceiveInk(_ instruction: InkDrawInstruction)
    func sessionDidUpdateTask(_ task: TaskRecord)
    func sessionDidExecuteClick(atDisplayPoint point: CGPoint)
    func sessionDidUpdateMicLevel(_ level: Float)
    func sessionDidReceiveError(code: String, message: String)
}

/// Clean-room WebSocket + HTTP client connecting MiniSkydive macOS UI, ScreenCaptureEngine,
/// MicCaptureEngine, and QuartzActionExecutor to the Python `skydive-agent` backend.
public final class SkydiveSessionClient: NSObject, URLSessionWebSocketDelegate {
    public weak var delegate: SkydiveSessionDelegate?

    public let screenCapture = ScreenCaptureEngine()
    public let micCapture = MicCaptureEngine()
    public let executor = QuartzActionExecutor()

    private var urlSession: URLSession!
    private var webSocket: URLSessionWebSocketTask?
    private var wsURL: URL
    private var driveMode: Bool = true
    private var wantLive: Bool = true
    public var voiceOnlyMode = false
    private var captureTransition: Task<Void, Never>?
    private var includeOwnWindows: Bool = false
    private var isStopped: Bool = true
    private var reconnectAttempt: Int = 0
    private var reconnectTask: Task<Void, Never>?
    private var receiveTask: Task<Void, Never>?
    private var sessionId: String = ""
    private var sessionStartTime: CFAbsoluteTime = CFAbsoluteTimeGetCurrent()
    private var audioSeq: UInt32 = 0
    private var lastLevelReportTime: CFAbsoluteTime = 0
    private let listeningSpan = OSAllocatedUnfairLock(initialState: VoiceTiming.ListeningSpan())
    private let speaker = OSAllocatedUnfairLock(initialState: SpeakerFilter())

    public func restoreSpeakerPreference(_ preference: Bool?) {
        speaker.withLock { $0 = SpeakerFilter(preference: preference) }
    }

    public func configureSpeaker(_ enabled: Bool? = nil) {
        let snapshot = speaker.withLock { filter in
            filter.change(enabled)
            return filter
        }
        publishSpeaker(snapshot)
        guard snapshot.supported else { return }
        var data: [String: Any] = ["request_id": snapshot.request]
        data["enabled"] = enabled
        sendJSON(type: enabled == nil ? "speaker.reset" : "speaker.configure", data: data)
    }

    private func publishSpeaker(_ snapshot: SpeakerFilter) {
        guard let socket = webSocket else { return }
        notifyMain { [weak self] delegate in
            guard self?.webSocket === socket else { return }
            delegate.sessionDidUpdateSpeaker(snapshot)
        }
        guard snapshot.state == "applying" else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 10) { [weak self] in
            guard let self, self.webSocket === socket else { return }
            let timedOut = self.speaker.withLock { filter -> SpeakerFilter? in
                guard filter.request == snapshot.request, filter.state == "applying" else { return nil }
                filter.timeout()
                return filter
            }
            if let timedOut { self.publishSpeaker(timedOut) }
        }
    }

    public init(wsURL: URL = URL(string: MiniSkydiveConstants.defaultBrainWSURL)!) {
        self.wsURL = wsURL
        super.init()
        let config = URLSessionConfiguration.default
        config.waitsForConnectivity = false
        self.urlSession = URLSession(configuration: config, delegate: self, delegateQueue: nil)
        wireMediaCallbacks()
    }

    public func updateEndpoint(_ url: URL) {
        wsURL = url
    }

    public func setDriveMode(_ enabled: Bool) {
        driveMode = enabled
    }

    public func setIncludeOwnWindows(_ include: Bool) {
        guard includeOwnWindows != include else { return }
        includeOwnWindows = include
        if !isStopped && (!voiceOnlyMode || wantLive) {
            Task { await screenCapture.start(includeOwnWindows: include) }
        }
    }

    public func connect(liveOn: Bool, driveMode: Bool, includeOwnWindows: Bool) {
        updateListeningTiming(enabled: false)
        self.wantLive = liveOn
        self.driveMode = driveMode
        self.includeOwnWindows = includeOwnWindows
        self.isStopped = false
        self.reconnectAttempt = 0
        openSocket()
    }

    public func disconnect() {
        isStopped = true
        updateListeningTiming(enabled: false)
        reconnectTask?.cancel()
        reconnectTask = nil
        receiveTask?.cancel()
        receiveTask = nil
        webSocket?.cancel(with: .goingAway, reason: nil)
        webSocket = nil
        micCapture.stop()
        updateScreenCapture(enabled: false)
        notifyMain { $0.sessionDidChangeConnection(.offline, detail: nil) }
    }

    private func updateScreenCapture(enabled: Bool) {
        let previous = captureTransition
        captureTransition = Task { [weak self] in
            await previous?.value
            guard let self else { return }
            if enabled && !self.isStopped && (!self.voiceOnlyMode || self.wantLive) {
                if !self.screenCapture.isCapturing {
                    await self.screenCapture.start(includeOwnWindows: self.includeOwnWindows)
                }
            } else {
                await self.screenCapture.stop()
            }
        }
    }

    public func setLive(_ enabled: Bool) {
        updateListeningTiming(enabled: enabled && !isStopped)
        wantLive = enabled
        micCapture.isMuted = !enabled
        if enabled && !isStopped {
            if voiceOnlyMode { updateScreenCapture(enabled: true) }
            micCapture.start()
            sendJSON(type: "live.start", data: [:])
        } else {
            if voiceOnlyMode {
                micCapture.stop()
                updateScreenCapture(enabled: false)
            }
            sendJSON(type: "live.stop", data: ["stop_task": voiceOnlyMode])
        }
    }

    private func updateListeningTiming(enabled: Bool) {
        if let startNs = listeningSpan.withLock({ $0.setEnabled(enabled) }) {
            VoiceTiming.log.info("event=listen.enabled mono_ns=\(startNs)")
        }
    }

    public func sendText(_ text: String) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        sendJSON(type: "input.text.append", data: ["text": trimmed])
    }

    public func sendStop(scope: String = "user") {
        sendJSON(type: "computer.input.nack", data: ["scope": scope])
    }

    public func sendTaskAction(_ type: String, taskId: String) {
        sendJSON(type: type, data: ["task_id": taskId])
    }

    // MARK: - HTTP Runtime Config (/v1/config)

    public static func httpBaseURL(from wsURL: URL) -> URL {
        var comps = URLComponents(url: wsURL, resolvingAgainstBaseURL: false) ?? URLComponents()
        comps.scheme = (comps.scheme == "wss") ? "https" : "http"
        comps.path = ""
        comps.query = nil
        return comps.url ?? URL(string: MiniSkydiveConstants.defaultBrainHTTPURL)!
    }

    public static func fetchRuntimeConfig(wsURL: URL) async -> BackendRuntimeConfig? {
        let url = httpBaseURL(from: wsURL).appendingPathComponent("v1/config")
        var req = URLRequest(url: url)
        req.timeoutInterval = 5.0
        do {
            let (data, resp) = try await URLSession.shared.data(for: req)
            guard let http = resp as? HTTPURLResponse, (200..<300).contains(http.statusCode),
                  let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                return nil
            }
            let llm = obj["llm"] as? [String: Any] ?? [:]
            let asr = obj["asr"] as? [String: Any] ?? [:]
            let siada = llm["siada"] as? [String: Any] ?? [:]
            let siadaASR = asr["siada"] as? [String: Any] ?? [:]
            return BackendRuntimeConfig(
                llmSource: llm["source"] as? String ?? "custom",
                siadaModel: siada["model"] as? String ?? "",
                siadaModelOverride: llm["siada_model"] as? String ?? "",
                siadaProvider: siada["provider"] as? String ?? "",
                siadaError: siada["error"] as? String ?? "",
                llmBaseURL: (llm["base_url"] as? String) ?? (obj["url"] as? String) ?? "",
                llmModel: (llm["model"] as? String) ?? (obj["model"] as? String) ?? "",
                llmHasToken: (llm["has_api_key"] as? Bool) ?? (obj["has_token"] as? Bool) ?? false,
                asrMode: (asr["mode"] as? String) ?? "local",
                siadaASRProvider: siadaASR["provider"] as? String ?? "",
                siadaASRError: siadaASR["error"] as? String ?? "",
                asrEndpoint: (asr["endpoint"] as? String) ?? "https://api.siliconflow.cn/v1/audio/transcriptions",
                asrModel: (asr["model"] as? String) ?? "FunAudioLLM/SenseVoiceSmall",
                asrHasToken: (asr["has_api_key"] as? Bool) ?? (obj["asr_has_token"] as? Bool) ?? false
            )
        } catch {
            return nil
        }
    }

    public static func fetchSiadaModels(wsURL: URL) async throws -> [String] {
        struct Catalogue: Decodable {
            let models: [String]
        }
        struct CatalogueError: Decodable {
            let error: String
        }

        let url = httpBaseURL(from: wsURL).appendingPathComponent("v1/siada/models")
        var request = URLRequest(url: url)
        request.timeoutInterval = 14
        let (data, response) = try await URLSession.shared.data(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        let decoder = JSONDecoder()
        guard (200..<300).contains(status) else {
            let message = (try? decoder.decode(CatalogueError.self, from: data))?.error
            throw NSError(domain: "Siada", code: status, userInfo: [
                NSLocalizedDescriptionKey: message ?? "暂时无法读取 Siada 模型列表。",
            ])
        }
        return try decoder.decode(Catalogue.self, from: data).models
    }

    public static func postRuntimeConfig(
        wsURL: URL,
        llmSource: String = "custom",
        llmBaseURL: String,
        llmModel: String,
        siadaModelOverride: String = "",
        llmToken: String?,
        clearLLMToken: Bool,
        asrMode: String,
        asrEndpoint: String,
        asrModel: String,
        asrToken: String?,
        clearASRToken: Bool
    ) async -> Result<BackendRuntimeConfig, Error> {
        let url = httpBaseURL(from: wsURL).appendingPathComponent("v1/config")
        var payload: [String: Any] = [
            "source": llmSource,
            "url": llmBaseURL.trimmingCharacters(in: .whitespacesAndNewlines),
            "model": llmModel.trimmingCharacters(in: .whitespacesAndNewlines),
            "siada_model": siadaModelOverride,
        ]
        if clearLLMToken {
            payload["token"] = ""
        } else if let tok = llmToken?.trimmingCharacters(in: .whitespacesAndNewlines), !tok.isEmpty {
            payload["token"] = tok
        }

        var asrPayload: [String: Any] = [
            "mode": asrMode,
            "endpoint": asrEndpoint.trimmingCharacters(in: .whitespacesAndNewlines),
            "model": asrModel.trimmingCharacters(in: .whitespacesAndNewlines),
        ]
        if clearASRToken {
            asrPayload["token"] = ""
        } else if let atok = asrToken?.trimmingCharacters(in: .whitespacesAndNewlines), !atok.isEmpty {
            asrPayload["token"] = atok
        }
        payload["asr"] = asrPayload

        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.timeoutInterval = 6.0
        do {
            req.httpBody = try JSONSerialization.data(withJSONObject: payload)
            let (data, resp) = try await URLSession.shared.data(for: req)
            guard let http = resp as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
                let msg = String(data: data, encoding: .utf8) ?? "HTTP error"
                return .failure(NSError(domain: "Siada", code: 10, userInfo: [NSLocalizedDescriptionKey: msg]))
            }
            if let fetched = await fetchRuntimeConfig(wsURL: wsURL) {
                return .success(fetched)
            }
            return .success(BackendRuntimeConfig(
                llmSource: llmSource,
                siadaModelOverride: siadaModelOverride,
                llmBaseURL: llmBaseURL,
                llmModel: llmModel,
                llmHasToken: !clearLLMToken && !(llmToken ?? "").isEmpty,
                asrMode: asrMode,
                asrEndpoint: asrEndpoint,
                asrModel: asrModel,
                asrHasToken: !clearASRToken && !(asrToken ?? "").isEmpty
            ))
        } catch {
            return .failure(error)
        }
    }

    // MARK: - Internal Socket Management

    private func openSocket() {
        guard !isStopped else { return }
        updateListeningTiming(enabled: wantLive)
        receiveTask?.cancel()
        webSocket?.cancel(with: .goingAway, reason: nil)

        notifyMain { $0.sessionDidChangeConnection(.connecting, detail: "Connecting to \(self.wsURL.host ?? "127.0.0.1")") }

        sessionStartTime = CFAbsoluteTimeGetCurrent()
        audioSeq = 0
        let task = urlSession.webSocketTask(with: wsURL)
        task.maximumMessageSize = 32 * 1024 * 1024
        self.webSocket = task
        task.resume()
    }

    public func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didOpenWithProtocol protocol: String?
    ) {
        guard webSocketTask === self.webSocket else { return }
        reconnectAttempt = 0
        sendHandshake()
        startReceiving(on: webSocketTask)
    }

    public func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didCloseWith closeCode: URLSessionWebSocketTask.CloseCode,
        reason: Data?
    ) {
        guard webSocketTask === self.webSocket else { return }
        scheduleReconnect(reason: "Connection closed")
    }

    public func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard task === self.webSocket else { return }
        if let error, !isStopped {
            scheduleReconnect(reason: error.localizedDescription)
        }
    }

    private func sendHandshake() {
        let displays = screenCapture.currentDisplays().map { d -> [String: Any] in
            ["id": d.id, "width": d.width, "height": d.height, "scale": d.scale]
        }
        var data: [String: Any] = [
            "client": MiniSkydiveConstants.clientName,
            "mode": driveMode ? "drive" : "dry-run",
            "live": wantLive,
            "modes": ["drive", "dry-run"],
            "displays": displays,
            "capabilities": ["fresh_frame", "speaker_filter_v1"],
        ]
        data["speaker_filter_enabled"] = speaker.withLock { filter in
            filter = SpeakerFilter(preference: filter.preference)
            return filter.preference
        }
        sendJSON(type: "session.create", data: data)
    }

    private func startReceiving(on task: URLSessionWebSocketTask) {
        receiveTask?.cancel()
        receiveTask = Task { [weak self] in
            while let self, !Task.isCancelled, !self.isStopped {
                do {
                    let message = try await task.receive()
                    let receivedNs = VoiceTiming.now()
                    switch message {
                    case .string(let text):
                        self.handleIncomingJSON(text, receivedNs: receivedNs, on: task)
                    case .data(let data):
                        if let text = String(data: data, encoding: .utf8), text.first == "{" {
                            self.handleIncomingJSON(text, receivedNs: receivedNs, on: task)
                        }
                    @unknown default:
                        break
                    }
                } catch {
                    if !self.isStopped && !Task.isCancelled {
                        self.scheduleReconnect(reason: error.localizedDescription)
                    }
                    break
                }
            }
        }
    }

    private func scheduleReconnect(reason: String) {
        guard !isStopped else { return }
        webSocket = nil
        updateListeningTiming(enabled: false)
        receiveTask?.cancel()
        micCapture.stop()
        updateScreenCapture(enabled: false)

        reconnectAttempt += 1
        let delay = min(6.0, pow(1.5, Double(min(reconnectAttempt, 5))) * 0.5)
        notifyMain { $0.sessionDidChangeConnection(.unreachable, detail: reason) }

        reconnectTask?.cancel()
        reconnectTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
            guard let self, !Task.isCancelled, !self.isStopped else { return }
            self.openSocket()
        }
    }

    private func wireMediaCallbacks() {
        screenCapture.onFrame = { [weak self] jpegData, meta in
            guard let self, !self.isStopped, !self.voiceOnlyMode || self.wantLive else { return }
            let ts = max(0, CFAbsoluteTimeGetCurrent() - self.sessionStartTime)
            let packet = MediaPacketCodec.encode(
                channel: .jpegFrame,
                timestamp: ts,
                sequence: meta.sequence,
                payload: jpegData
            )
            self.sendBinary(packet)
            self.sendJSON(type: "media.frame.meta", data: [
                "seq": Int(meta.sequence),
                "display": meta.displayId,
                "width": meta.width,
                "height": meta.height,
                "changed_rect": meta.changedRect,
                "change_ratio": meta.changeRatio,
            ])
        }

        micCapture.onRouteChange = { [weak self] in
            guard let self, self.speaker.withLock({ $0.enabled && $0.supported }) else { return }
            self.configureSpeaker()
        }
        micCapture.onPCMChunk = { [weak self] pcmData, level in
            guard let self, !self.isStopped, !self.voiceOnlyMode || self.wantLive else { return }
            let now = CFAbsoluteTimeGetCurrent()
            if (now - self.lastLevelReportTime) >= 0.05 {
                self.lastLevelReportTime = now
                self.notifyMain { $0.sessionDidUpdateMicLevel(level) }
            }
            guard !pcmData.isEmpty, !self.wantLive || self.speaker.withLock({ $0.allowsAudio }) else { return }
            self.audioSeq &+= 1
            let ts = max(0, now - self.sessionStartTime)
            let packet = MediaPacketCodec.encode(
                channel: .pcm24kMono,
                timestamp: ts,
                sequence: self.audioSeq,
                payload: pcmData
            )
            self.sendMicPacket(packet)
        }

        micCapture.onError = { [weak self] msg in
            self?.micCapture.onRouteChange?()
            self?.notifyMain { $0.sessionDidReceiveError(code: "mic", message: msg) }
        }

        screenCapture.onError = { [weak self] msg in
            guard let self else { return }
            NSLog("Siada ScreenCaptureKit warning (%@)", msg)
            if self.screenCapture.permissionDenied {
                self.notifyMain { $0.sessionDidReceiveError(code: "screen", message: msg) }
            }
        }
    }

    public func retryScreenCaptureIfNeeded() async {
        guard !isStopped, !screenCapture.isCapturing, !voiceOnlyMode || wantLive else { return }
        updateScreenCapture(enabled: true)
        await captureTransition?.value
    }

    // MARK: - Protocol Encoding & Decoding

    private func sendBinary(_ data: Data, completion: (() -> Void)? = nil) {
        webSocket?.send(.data(data)) { _ in completion?() }
    }

    private func sendMicPacket(_ data: Data) {
        guard let ws = webSocket else { return }
        guard let startNs = listeningSpan.withLock({ $0.takePendingStart() }) else {
            ws.send(.data(data)) { _ in }
            return
        }
        let submittedNs = VoiceTiming.now()
        ws.send(.data(data)) { error in
            let completedNs = VoiceTiming.now()
            VoiceTiming.log.info("event=mic.first_send mono_ns=\(completedNs) listen_to_submit_ns=\(submittedNs - startNs) listen_to_complete_ns=\(completedNs - startNs) sent=\(error == nil)")
        }
    }

    private func sendJSON(type: String, data: [String: Any], completion: ((Bool) -> Void)? = nil) {
        guard let ws = webSocket else {
            completion?(false)
            return
        }
        let envelope: [String: Any] = [
            "type": type,
            "id": "cli_\(UUID().uuidString.prefix(12))",
            "session": sessionId,
            "ts": max(0, CFAbsoluteTimeGetCurrent() - sessionStartTime),
            "data": data,
        ]
        guard let encoded = try? JSONSerialization.data(withJSONObject: envelope),
              let text = String(data: encoded, encoding: .utf8) else {
            completion?(false)
            return
        }
        ws.send(.string(text)) { error in completion?(error == nil) }
    }

    public static func parseInkInstruction(from data: [String: Any]) -> InkDrawInstruction? {
        guard let shape = data["shape"] as? String else { return nil }
        let params = data["params"] as? [String: Any] ?? [:]

        func parsePoints(_ raw: Any?) -> [[Double]] {
            guard let arr = raw as? [[Any]] else { return [] }
            return arr.compactMap { pair -> [Double]? in
                guard pair.count >= 2,
                      let x = toDouble(pair[0]),
                      let y = toDouble(pair[1]) else { return nil }
                return [x, y]
            }
        }

        return InkDrawInstruction(
            shape: shape.lowercased(),
            color: data["color"] as? String,
            ttlMs: (data["ttl_ms"] as? NSNumber)?.intValue,
            text: params["text"] as? String,
            points: parsePoints(params["points"]),
            normPoints: parsePoints(params["norm_points"]),
            frameWidth: toDouble(params["frame_w"]) ?? 0,
            frameHeight: toDouble(params["frame_h"]) ?? 0,
            width: toDouble(params["width"]),
            x: toDouble(params["x"]),
            y: toDouble(params["y"]),
            nx: toDouble(params["nx"]),
            ny: toDouble(params["ny"]),
            bg: (params["bg"] as? Bool) ?? true
        )
    }

    private static func toDouble(_ value: Any?) -> Double? {
        if let d = value as? Double { return d }
        if let i = value as? Int { return Double(i) }
        if let n = value as? NSNumber { return n.doubleValue }
        return nil
    }

    private func handleIncomingJSON(_ rawText: String, receivedNs: UInt64, on task: URLSessionWebSocketTask) {
        guard task === webSocket else { return }
        guard let data = rawText.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let type = obj["type"] as? String else {
            return
        }
        let d = obj["data"] as? [String: Any] ?? [:]

        switch type {
        case "session.created":
            let supported = (d["capabilities"] as? [String])?.contains("speaker_filter_v1") == true
            publishSpeaker(speaker.withLock { filter in
                filter.connect(supported: supported)
                return filter
            })
            sessionId = (d["session"] as? String) ?? ""
            notifyMain { $0.sessionDidChangeConnection(.connected, detail: d["provider"] as? String) }
            updateScreenCapture(enabled: !voiceOnlyMode || wantLive)
            if wantLive {
                DispatchQueue.main.async { [weak self] in
                    guard let self, !self.isStopped, self.wantLive else { return }
                    self.micCapture.isMuted = false
                    self.micCapture.start()
                    self.sendJSON(type: "live.start", data: [:])
                }
            }

        case "speaker.state":
            let snapshot = speaker.withLock { filter -> SpeakerFilter? in
                filter.receive(d) ? filter : nil
            }
            if let snapshot { publishSpeaker(snapshot) }

        case "computer.label.updated":
            let label = (d["label"] as? String) ?? "Idle"
            let detail = d["detail"] as? String
            let phase: AgentPhase = {
                switch label.lowercased() {
                case "listening": return .listening
                case "working", "thinking", "acting": return .working
                case "paused": return .paused
                case "error": return .error
                default: return .idle
                }
            }()
            notifyMain { $0.sessionDidUpdatePhase(phase, label: label, detail: detail) }

        case "live.state":
            let on = (d["on"] as? Bool) ?? false
            updateListeningTiming(enabled: on && !isStopped)
            wantLive = on
            micCapture.isMuted = !on
            if on {
                if voiceOnlyMode { updateScreenCapture(enabled: true) }
                micCapture.start()
            } else if voiceOnlyMode {
                micCapture.stop()
                updateScreenCapture(enabled: false)
            }
            notifyMain { $0.sessionDidChangeLiveState(on, provider: d["provider"] as? String) }

        case "live.activity":
            let speaking = (d["active"] as? Bool) ?? false
            notifyMain { $0.sessionDidUpdateVoiceActivity(speaking: speaking) }

        case "live.transcript":
            let text = (d["text"] as? String) ?? ""
            let isFinal = (d["final"] as? Bool) ?? true
            let timing = VoiceTiming.IncomingEvent(envelope: obj, receivedNs: receivedNs, peerURL: task.currentRequest?.url)
            VoiceTiming.log.info("event=live.transcript.received trace_id=\(timing.traceField, privacy: .public) mono_ns=\(receivedNs) transport_ns=\(timing.transportField, privacy: .public) final=\(isFinal)")
            if !text.isEmpty {
                notifyMain { $0.sessionDidReceiveTranscript(text, final: isFinal) }
            }

        case "say":
            let text = (d["text"] as? String) ?? ""
            if !text.isEmpty {
                notifyMain { $0.sessionDidReceiveReply(text) }
            }

        case "ink.draw":
            if let instruction = Self.parseInkInstruction(from: d) {
                notifyMain { $0.sessionDidReceiveInk(instruction) }
            }

        case "task.updated":
            guard let tid = d["task_id"] as? String else { return }
            let record = TaskRecord(
                id: tid,
                title: (d["title"] as? String) ?? "Task",
                state: (d["state"] as? String) ?? "active",
                notes: (d["notes"] as? [String]) ?? []
            )
            notifyMain { $0.sessionDidUpdateTask(record) }

        case "media.frame.request":
            let requestId = (d["request_id"] as? String) ?? ""
            Task { [weak self] in
                guard let self else { return }
                guard !self.voiceOnlyMode || self.wantLive,
                      let (data, meta) = await self.screenCapture.captureFreshFrame(),
                      !self.voiceOnlyMode || self.wantLive else {
                    self.sendJSON(type: "media.frame.result", data: ["request_id": requestId, "ok": false])
                    return
                }
                let ts = max(0, CFAbsoluteTimeGetCurrent() - self.sessionStartTime)
                let packet = MediaPacketCodec.encode(
                    channel: .jpegFrame,
                    timestamp: ts,
                    sequence: meta.sequence,
                    payload: data
                )
                self.sendBinary(packet) { [weak self] in
                    self?.sendJSON(type: "media.frame.result", data: [
                        "request_id": requestId,
                        "ok": true,
                        "seq": Int(meta.sequence),
                    ])
                }
            }

        case "computer.commands":
            let timing = VoiceTiming.IncomingEvent(envelope: obj, receivedNs: receivedNs, peerURL: task.currentRequest?.url)
            let cmdsRaw = d["cmds"] as? [[String: Any]] ?? []
            let cmds: [IncomingCommand] = cmdsRaw.compactMap { item in
                guard let cmdId = item["cmd_id"] as? String,
                      let line = item["line"] as? String else { return nil }
                let seq = UInt32((item["frame_seq"] as? NSNumber)?.intValue ?? 0)
                let mode = (item["mode"] as? String) ?? (driveMode ? "drive" : "dry-run")
                let target = item["target"] as? [String: Any]
                let disp = (target?["display"] as? NSNumber)?.intValue
                return IncomingCommand(cmdId: cmdId, line: line, frameSeq: seq, mode: mode, displayId: disp)
            }
            VoiceTiming.log.info("event=computer.commands.received trace_id=\(timing.traceField, privacy: .public) mono_ns=\(receivedNs) transport_ns=\(timing.transportField, privacy: .public) command_count=\(cmds.count)")
            guard !cmds.isEmpty else { return }
            Task { [weak self] in
                guard let self else { return }
                var results: [[String: Any]] = []
                for (index, cmd) in cmds.enumerated() {
                    if self.voiceOnlyMode && !self.wantLive {
                        results.append(["cmd_id": cmd.cmdId, "ok": false, "error": "Siada 语音助手已暂停"])
                        continue
                    }
                    let frameSz = self.screenCapture.latestFrameSize
                    let dispId = self.screenCapture.activeDisplayId
                    if let parsed = QuartzActionExecutor.parse(line: cmd.line) {
                        let clickPt: CGPoint? = {
                            let bounds = CGDisplayBounds(cmd.displayId.map { CGDirectDisplayID($0) } ?? dispId)
                            switch parsed {
                            case .click(let x, let y, _, _):
                                return QuartzActionExecutor.mapToDisplayPoint(x: x, y: y, frameSize: frameSz, displayBounds: bounds)
                            case .drag(let x1, let y1, _, _):
                                return QuartzActionExecutor.mapToDisplayPoint(x: x1, y: y1, frameSize: frameSz, displayBounds: bounds)
                            default:
                                return nil
                            }
                        }()
                        if let clickPt {
                            self.notifyMain { $0.sessionDidExecuteClick(atDisplayPoint: clickPt) }
                        }
                    }
                    let executeNs = VoiceTiming.now()
                    let outcome = await self.executor.execute(
                        command: cmd,
                        frameSize: frameSz,
                        displayId: dispId
                    )
                    let completedNs = VoiceTiming.now()
                    VoiceTiming.log.info("event=computer.command.executed trace_id=\(timing.traceField, privacy: .public) mono_ns=\(completedNs) received_mono_ns=\(receivedNs) command_index=\(index) receive_to_execute_ns=\(executeNs - receivedNs) execute_ns=\(completedNs - executeNs) ok=\(outcome.ok)")
                    var entry: [String: Any] = [
                        "cmd_id": outcome.cmdId, "ok": outcome.ok,
                        "exec_ms": Double(completedNs - executeNs) / 1_000_000,
                    ]
                    if let err = outcome.error { entry["error"] = err }
                    results.append(entry)
                }
                self.sendJSON(type: "computer.command.results", data: ["results": results]) { sent in
                    let completedNs = VoiceTiming.now()
                    VoiceTiming.log.info("event=computer.command.results.ack trace_id=\(timing.traceField, privacy: .public) mono_ns=\(completedNs) received_mono_ns=\(receivedNs) receive_to_ack_ns=\(completedNs - receivedNs) sent=\(sent)")
                }
            }

        case "error":
            let code = (d["code"] as? String) ?? "runtime"
            let message = (d["message"] as? String) ?? "Unknown error"
            notifyMain { $0.sessionDidReceiveError(code: code, message: message) }

        default:
            break
        }
    }

    private func notifyMain(_ block: @escaping (SkydiveSessionDelegate) -> Void) {
        DispatchQueue.main.async { [weak self] in
            guard let delegate = self?.delegate else { return }
            block(delegate)
        }
    }
}
