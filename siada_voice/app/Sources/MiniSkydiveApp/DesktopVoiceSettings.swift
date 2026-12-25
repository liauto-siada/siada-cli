import Darwin
import Foundation
import MiniSkydiveKit
import Network

enum DesktopVoiceSettings {
    private struct Request: Decodable {
        enum Action: String, Decodable {
            case read, save, models, reconnect, saveDevice, scanDevices, phoneConsole
            case permissions, screen, accessibility, microphone, restart, resetSpeaker
        }

        struct Changes: Decodable {
            struct Token: Decodable {
                let value: String?
                let clear: Bool?
            }

            let llmSource: String?
            let siadaModelOverride: String?
            let llmBaseURL: String?
            let llmModel: String?
            let llmToken: Token?
            let asrMode: String?
            let asrEndpoint: String?
            let asrModel: String?
            let asrToken: Token?
            let brainWSURL: String?
            let driveMode: Bool?
            let routeRepliesToCaptions: Bool?
            let letModelSeeOwnWindow: Bool?
            let speaker: Bool?
            let deviceTarget: String?
            let adbSerial: String?

            var changesRuntime: Bool {
                llmSource != nil || siadaModelOverride != nil || llmBaseURL != nil || llmModel != nil ||
                    llmToken != nil || asrMode != nil || asrEndpoint != nil || asrModel != nil || asrToken != nil
            }
        }

        let action: Action
        let changes: Changes?
    }

    private static let maxMessage = 256 * 1024

    @MainActor
    static func handle(id: UUID, viewModel: MiniSkydiveViewModel) async {
        let directory = "/tmp/siada-voice-\(id.uuidString.lowercased())"
        var info = stat()
        guard lstat(directory, &info) == 0, info.st_uid == getuid(),
              info.st_mode & S_IFMT == S_IFDIR, info.st_mode & 0o777 == 0o700 else { return }
        let endpoint = NWEndpoint.unix(path: "\(directory)/settings.sock")
        let connection = NWConnection(to: endpoint, using: .tcp)
        connection.start(queue: .main)
        defer { connection.cancel() }
        var data = Data()
        while data.count < maxMessage {
            guard let chunk = await receive(connection) else { return }
            data.append(chunk)
            guard let end = data.firstIndex(of: 10) else { continue }
            guard end < maxMessage,
                  let request = try? JSONDecoder().decode(Request.self, from: data[..<end]) else { return }
            let response = await execute(request, viewModel)
            guard let encoded = try? JSONSerialization.data(withJSONObject: response) else { return }
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                connection.send(content: encoded, contentContext: .finalMessage, isComplete: true,
                                completion: .contentProcessed { _ in continuation.resume() })
            }
            if request.action == .restart { viewModel.relaunchApp() }
            return
        }
    }

    private static func receive(_ connection: NWConnection) async -> Data? {
        await withCheckedContinuation { continuation in
            connection.receive(minimumIncompleteLength: 1, maximumLength: 16_384) { data, _, _, _ in
                continuation.resume(returning: data)
            }
        }
    }

    @MainActor
    private static func execute(_ request: Request, _ vm: MiniSkydiveViewModel) async -> [String: Any] {
        switch request.action {
        case .models:
            do { return ["models": try await SkydiveSessionClient.fetchSiadaModels(wsURL: vm.parsedWSURL)] }
            catch { return ["error": error.localizedDescription] }
        case .read:
            let ready = await vm.syncConfigFromBackend()
            if ready { await vm.syncDeviceFromBackend() }
            return snapshot(vm, runtimeReady: ready)
        case .save:
            guard let changes = request.changes else { return ["error": "语音助手设置无效。"] }
            return await save(changes, vm)
        case .reconnect:
            guard let address = request.changes?.brainWSURL,
                  let url = URLComponents(string: address), ["ws", "wss"].contains(url.scheme ?? ""),
                  let host = url.host, !host.isEmpty, url.user == nil, url.password == nil else {
                return ["error": "请输入有效的 ws:// 或 wss:// 地址。"]
            }
            vm.brainWSURL = address
            vm.bootAndConnect()
        case .scanDevices:
            await vm.syncDeviceFromBackend(scanADB: true)
            return ["devices": vm.adbDevices]
        case .saveDevice:
            guard let target = request.changes?.deviceTarget, ["auto", "android"].contains(target) else {
                return ["error": "请选择有效的控制设备。"]
            }
            do {
                try await vm.saveDeviceTarget(target: target, serial: request.changes?.adbSerial ?? vm.adbSerial)
                return ["deviceTarget": vm.deviceTarget, "adbSerial": vm.adbSerial, "devices": vm.adbDevices]
            } catch {
                return ["error": "无法应用控制设备，请检查连接后重试。"]
            }
        case .phoneConsole: vm.openPhoneConsole()
        case .permissions: return ["permissions": permissions(vm)]
        case .screen: vm.requestScreenPermission()
        case .accessibility: vm.requestAccessibilityPermission()
        case .microphone: vm.requestMicPermission()
        case .resetSpeaker:
            guard canResetSpeaker(vm) else { return ["error": "当前无法重新识别说话人。"] }
            vm.resetSpeaker()
        case .restart: break
        }
        return [:]
    }

    @MainActor
    private static func save(_ changes: Request.Changes, _ vm: MiniSkydiveViewModel) async -> [String: Any] {
        guard ["custom", "siada"].contains(changes.llmSource ?? vm.llmSource),
              ["local", "siada", "http"].contains(changes.asrMode ?? vm.asrMode) else {
            return ["error": "请选择有效的模型来源或识别方式。"]
        }
        if changes.speaker != nil && !canChangeSpeaker(vm) {
            return ["error": "当前无法修改说话人识别，请刷新连接状态。"]
        }
        if changes.changesRuntime {
            guard await vm.syncConfigFromBackend() else { return ["error": "语音服务尚未连接，请重试。"] }
            let oldLLM = (vm.llmSource, vm.siadaModelOverride, vm.llmBaseURL, vm.llmModel)
            let oldASR = (vm.asrMode, vm.asrEndpoint, vm.asrModel)
            vm.llmSource = changes.llmSource ?? vm.llmSource
            vm.siadaModelOverride = changes.siadaModelOverride ?? vm.siadaModelOverride
            vm.llmBaseURL = changes.llmBaseURL ?? vm.llmBaseURL
            vm.llmModel = changes.llmModel ?? vm.llmModel
            vm.llmTokenInput = changes.llmToken?.value ?? ""
            vm.asrMode = changes.asrMode ?? vm.asrMode
            vm.asrEndpoint = changes.asrEndpoint ?? vm.asrEndpoint
            vm.asrModel = changes.asrModel ?? vm.asrModel
            vm.asrTokenInput = changes.asrToken?.value ?? ""
            let saved = await vm.saveRuntimeConfig(clearLLMToken: changes.llmToken?.clear == true,
                                                   clearASRToken: changes.asrToken?.clear == true)
            if !saved {
                (vm.llmSource, vm.siadaModelOverride, vm.llmBaseURL, vm.llmModel) = oldLLM
                (vm.asrMode, vm.asrEndpoint, vm.asrModel) = oldASR
                vm.llmTokenInput = ""
                vm.asrTokenInput = ""
                return ["error": "语音服务未确认模型和识别设置，请检查连接后重试。"]
            }
        }
        if let value = changes.driveMode { vm.driveMode = value }
        if let value = changes.routeRepliesToCaptions { vm.routeRepliesToCaptions = value }
        if let value = changes.letModelSeeOwnWindow { vm.letModelSeeOwnWindow = value }
        if let value = changes.speaker { vm.setSpeaker(value) }
        var result = snapshot(vm, runtimeReady: changes.changesRuntime)
        if !changes.changesRuntime { result.removeValue(forKey: "runtimeReady") }
        return result
    }

    @MainActor
    private static func snapshot(_ vm: MiniSkydiveViewModel, runtimeReady: Bool) -> [String: Any] {
        [
            "values": [
                "llmSource": vm.llmSource, "siadaModelOverride": vm.siadaModelOverride,
                "llmBaseURL": vm.llmBaseURL, "llmModel": vm.llmModel, "llmToken": vm.hasSavedLLMToken,
                "asrMode": vm.asrMode, "asrEndpoint": vm.asrEndpoint, "asrModel": vm.asrModel,
                "asrToken": vm.hasSavedASRToken, "brainWSURL": vm.brainWSURL, "driveMode": vm.driveMode,
                "routeRepliesToCaptions": vm.routeRepliesToCaptions, "letModelSeeOwnWindow": vm.letModelSeeOwnWindow,
                "speaker": vm.speakerPreference, "deviceTarget": vm.deviceTarget, "adbSerial": vm.adbSerial,
            ] as [String: Any],
            "runtimeReady": runtimeReady, "connection": vm.connection.rawValue,
            "model": vm.siadaModel, "provider": vm.siadaProvider, "modelError": vm.siadaError,
            "asrProvider": vm.siadaASRProvider, "asrError": vm.siadaASRError,
            "speakerStatus": vm.speakerStatus, "devices": vm.adbDevices,
            "canChangeSpeaker": canChangeSpeaker(vm), "canResetSpeaker": canResetSpeaker(vm),
            "permissions": permissions(vm),
        ]
    }

    @MainActor
    private static func permissions(_ vm: MiniSkydiveViewModel) -> [String: Bool] {
        vm.refreshPermissions()
        return ["screen": vm.hasScreenPermission, "accessibility": vm.hasAccessibilityPermission,
                "microphone": vm.hasMicPermission]
    }

    @MainActor
    private static func canChangeSpeaker(_ vm: MiniSkydiveViewModel) -> Bool {
        vm.connection == .connected && vm.speaker.state != "applying" &&
            (vm.speaker.enabled || (vm.speaker.state == "off" &&
                !["intent_required", "silero_required"].contains(vm.speaker.reason)))
    }

    @MainActor
    private static func canResetSpeaker(_ vm: MiniSkydiveViewModel) -> Bool {
        vm.connection == .connected && vm.speaker.enabled && !["applying", "unsupported"].contains(vm.speaker.state)
    }
}