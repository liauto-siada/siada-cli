import AppKit
import MiniSkydiveKit
import SwiftUI

struct SettingsWindowView: View {
    @ObservedObject var vm: MiniSkydiveViewModel

    enum SectionTab: String, CaseIterable, Identifiable {
        case api = "模型与 API"
        case general = "通用"
        case permissions = "权限"
        case shortcuts = "快捷键"

        var id: String { rawValue }
        var icon: (String, Color) {
            switch self {
            case .api: return ("key.horizontal.fill", MSDesign.sky)
            case .general: return ("gearshape.fill", .gray)
            case .permissions: return ("lock.fill", MSDesign.emerald)
            case .shortcuts: return ("command", .gray)
            }
        }
    }

    @State private var selectedTab: SectionTab? = .api

    var body: some View {
        NavigationSplitView {
            List(SectionTab.allCases, selection: $selectedTab) { tab in
                Label {
                    Text(tab.rawValue).font(.system(size: 13))
                } icon: {
                    Image(systemName: tab.icon.0)
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(.white)
                        .frame(width: 20, height: 20)
                        .background(RoundedRectangle(cornerRadius: 5).fill(tab.icon.1.opacity(0.85)))
                }
                .tag(tab)
            }
            .navigationSplitViewColumnWidth(170)
        } detail: {
            Group {
                switch selectedTab ?? .api {
                case .api: apiTab
                case .general: generalTab
                case .permissions: permissionsTab
                case .shortcuts: shortcutsTab
                }
            }
            .formStyle(.grouped)
            .toggleStyle(IndigoSwitchStyle())
        }
        .tint(MSDesign.indigo)
        .frame(width: 680, height: 500)
        .onAppear {
            vm.refreshPermissions()
            Task { await vm.syncConfigFromBackend() }
        }
    }

    private var apiTab: some View {
        Form {
            Section("模型来源") {
                Picker("模型来源", selection: $vm.llmSource) {
                    Text("自定义 API").tag("custom")
                    Text("跟随 Siada CLI").tag("siada")
                }
                .pickerStyle(.segmented)
                if vm.llmSource == "siada" {
                    Text("复用 Siada CLI 的模型服务和登录状态。可为语音助手选择视觉模型，保存后在下次请求生效。")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                    LabeledContent("视觉模型") {
                        SiadaVoiceModelPicker(selection: $vm.siadaModelOverride, wsURL: vm.parsedWSURL)
                            .disabled(vm.isSavingConfig)
                    }
                    if !vm.siadaModel.isEmpty {
                        LabeledContent("当前使用", value: vm.siadaModel)
                        LabeledContent("Provider", value: vm.siadaProvider)
                    }
                    if !vm.siadaError.isEmpty {
                        Text(vm.siadaError).foregroundStyle(.secondary).font(.callout)
                    }
                    HStack {
                        Spacer()
                        Button {
                            Task { await vm.refreshSiadaModelStatus() }
                        } label: {
                            Label(vm.siadaStatusRefreshing ? "刷新中…" : "刷新模型", systemImage: "arrow.clockwise")
                        }
                        .disabled(vm.siadaStatusRefreshing || vm.isSavingConfig)
                    }
                }
            }

            if vm.llmSource == "custom" {
                Section("视觉模型（兼容 OpenAI API）") {
                    Text("使用自己的视觉模型服务，填写 API 地址、模型名称和服务商提供的 Key。保存后，点击停靠栏第三个图标开始监听。")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                    TextField("API 地址（如 https://…/v1）", text: $vm.llmBaseURL)
                        .font(.system(.body, design: .monospaced))
                    TextField("模型名称（需支持图片输入）", text: $vm.llmModel)
                        .font(.system(.body, design: .monospaced))
                    HStack {
                        SecureField(
                            vm.hasSavedLLMToken ? "已保存，输入可替换" : "API Key（选填，按服务商要求）",
                            text: $vm.llmTokenInput
                        )
                        .font(.system(.body, design: .monospaced))
                        if vm.hasSavedLLMToken {
                            Button("清除") { vm.applyConfig(clearLLMToken: true) }
                        }
                    }
                }

            }

            Section("语音识别") {
                Picker("Engine", selection: $vm.asrMode) {
                    Text("本地识别").tag("local")
                    Text("跟随 Siada CLI").tag("siada")
                    Text("自定义 API").tag("http")
                }
                .pickerStyle(.segmented)

                if vm.asrMode == "local" {
                    Text("本地语音识别无需 API Key。")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                } else if vm.asrMode == "siada" {
                    Text("复用 Siada CLI 的实时语音识别服务与登录状态，无需另外填写 API Key。")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                    if !vm.siadaASRProvider.isEmpty {
                        LabeledContent("ASR Provider", value: vm.siadaASRProvider)
                    }
                    if !vm.siadaASRError.isEmpty {
                        Text(vm.siadaASRError).foregroundStyle(.secondary).font(.callout)
                    }
                } else {
                    TextField("ASR Endpoint", text: $vm.asrEndpoint)
                        .font(.system(.body, design: .monospaced))
                    TextField("ASR Model", text: $vm.asrModel)
                        .font(.system(.body, design: .monospaced))
                    HStack {
                        SecureField(
                            vm.hasSavedASRToken ? "已保存，输入可替换" : "API Key",
                            text: $vm.asrTokenInput
                        )
                        .font(.system(.body, design: .monospaced))
                        if vm.hasSavedASRToken {
                            Button("清除") { vm.applyConfig(clearASRToken: true) }
                        }
                    }
                }
            }

            Section {
                HStack {
                    if let banner = vm.configBanner {
                        Text(banner)
                            .foregroundStyle(banner.hasPrefix("Saved") ? .green : .red)
                    }
                    Spacer()
                    Button(vm.isSavingConfig ? "保存中…" : "保存并应用") {
                        vm.applyConfig()
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(vm.isSavingConfig)
                }
            }
        }
    }

    private var generalTab: some View {
        Form {
            Section("Runtime Connection") {
                TextField("Backend WebSocket URL", text: $vm.brainWSURL)
                    .font(.system(.body, design: .monospaced))
                HStack {
                    Text("Status: \(vm.connection.rawValue.capitalized)")
                        .foregroundStyle(.secondary)
                    Spacer()
                    Button("Reconnect") { vm.bootAndConnect() }
                }
            }

            Section("Control Target (Desktop & Phone)") {
                Picker("Target Device", selection: Binding(
                    get: { vm.deviceTarget },
                    set: { vm.applyDeviceTarget(target: $0) }
                )) {
                    Text("macOS Desktop").tag("auto")
                    Text("Android Phone (ADB)").tag("android")
                }
                .pickerStyle(.segmented)

                if vm.deviceTarget == "android" {
                    HStack {
                        TextField("ADB Serial (blank = auto first USB/Wi-Fi phone)", text: $vm.adbSerial)
                            .font(.system(.body, design: .monospaced))
                            .onSubmit { vm.applyDeviceTarget() }
                        Button("Refresh ADB") {
                            Task { await vm.syncDeviceFromBackend(scanADB: true) }
                        }
                        Button("Open Live Phone Mirror") {
                            vm.openPhoneConsole()
                        }
                        .buttonStyle(.borderedProminent)
                    }
                    if !vm.adbDevices.isEmpty {
                        Text("Detected ADB devices: \(vm.adbDevices.joined(separator: ", "))")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    } else {
                        Text("Connect an Android phone with USB Debugging enabled (or `adb connect <ip>:5555`). Speak into your Mac mic to control the phone.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
            }

            Section("连续语音") {
                Toggle("优先听本次说话人", isOn: Binding(
                    get: { vm.speaker.enabled }, set: { vm.setSpeaker($0) }
                ))
                .disabled(vm.connection != .connected || vm.speaker.state == "applying" ||
                          (!vm.speaker.enabled && (vm.speaker.state != "off" ||
                            ["intent_required", "silero_required"].contains(vm.speaker.reason))))
                Text("用本次对话中第一条清晰指令建立临时声纹，减少旁人打断。无需预录，暂停监听后清除。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                HStack {
                    Text(vm.speakerStatus)
                    Spacer()
                    Button("重新识别") { vm.resetSpeaker() }
                        .disabled(vm.connection != .connected || !vm.speaker.enabled ||
                                  ["applying", "unsupported"].contains(vm.speaker.state))
                }
            }

            Section("Behavior") {
                Toggle("Allow desktop control (Drive mode)", isOn: $vm.driveMode)
                Toggle("Route short replies & transcripts to bottom captions", isOn: $vm.routeRepliesToCaptions)
                Toggle("Let model see Siada's own windows", isOn: $vm.letModelSeeOwnWindow)
            }
        }
    }

    private var permissionsTab: some View {
        Form {
            Section("macOS 隐私与安全性") {
                HStack(spacing: 12) {
                    Image(nsImage: NSWorkspace.shared.icon(forFile: Bundle.main.bundlePath))
                        .resizable()
                        .frame(width: 42, height: 42)
                        .onDrag { NSItemProvider(object: Bundle.main.bundleURL as NSURL) }
                        .help("拖到 macOS 系统设置的权限列表")
                    VStack(alignment: .leading, spacing: 4) {
                        Text("一键拖拽授权").fontWeight(.medium)
                        Text("点击下方“去授权”会自动打开系统设置并在窗口旁弹出拖拽浮条，将 Siada Voice.app 直接拖入列表即可。")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button("在 Finder 中显示") {
                        NSWorkspace.shared.activateFileViewerSelecting([Bundle.main.bundleURL])
                    }
                }

                permissionRow(
                    title: "录屏与系统录音",
                    detail: "用于查看当前屏幕。",
                    granted: vm.hasScreenPermission,
                    action: { vm.requestScreenPermission() }
                )
                permissionRow(
                    title: "辅助功能",
                    detail: "用于控制鼠标、键盘及快捷键。",
                    granted: vm.hasAccessibilityPermission,
                    action: { vm.requestAccessibilityPermission() }
                )
                permissionRow(
                    title: "麦克风",
                    detail: "用于实时语音识别。",
                    granted: vm.hasMicPermission,
                    action: { vm.requestMicPermission() }
                )
            }

            Section {
                HStack(spacing: 12) {
                    Button("刷新权限状态") {
                        vm.refreshPermissions()
                    }
                    Button("重启语音助手") {
                        vm.relaunchApp()
                    }
                }
                Text("提示：如果升级后系统设置里开关仍亮着但实际未生效，直接点击“去授权”把新版 Siada Voice.app 拖入列表覆盖，或点“−”删除旧项后再拖入。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private func permissionRow(title: String, detail: String, granted: Bool, action: @escaping () -> Void) -> some View {
        HStack {
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.headline)
                Text(detail).font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            if granted {
                Label("已授权", systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
            } else {
                Button("去授权…", action: action)
                    .buttonStyle(.borderedProminent)
            }
        }
    }

    private var shortcutsTab: some View {
        Form {
            Section("Global 快捷键") {
                shortcutRow("⌃Space", "Mute / resume 7×24 live voice listening")
                shortcutRow("⌥Space", "Show or hide the Floating Companion Bar")
                shortcutRow("⌥D", "Toggle interactive Metal screen drawing mode")
                shortcutRow("Esc", "Clear screen ink / stop the current task")
                shortcutRow("Esc × 2", "Pause 7×24 voice & screen watch immediately")
            }
        }
    }

    private func shortcutRow(_ keys: String, _ desc: String) -> some View {
        HStack {
            Text(keys)
                .font(.system(.body, design: .monospaced).weight(.semibold))
                .frame(width: 90, alignment: .leading)
            Text(desc)
                .foregroundStyle(.secondary)
        }
    }
}
