import AppKit
import MiniSkydiveKit
import SwiftUI

// MARK: - MiniSkydive Adaptive Design Tokens (Light/Dark macOS Material + Indigo/Cyan/Emerald Spectrum)

enum MSDesign {
    static func adaptive(_ lightHex: UInt32, _ darkHex: UInt32, lightAlpha: CGFloat = 1, darkAlpha: CGFloat = 1) -> Color {
        Color(nsColor: NSColor(name: nil) { app in
            let isDark = app.bestMatch(from: [.darkAqua, .vibrantDark, .accessibilityHighContrastDarkAqua]) != nil
            return isDark ? NSColor(hex: darkHex, alpha: darkAlpha) : NSColor(hex: lightHex, alpha: lightAlpha)
        })
    }

    static let indigo = adaptive(0x4F46E5, 0x6366F1)
    static let indigoHi = adaptive(0x6366F1, 0x818CF8)
    static let sky = adaptive(0x06B6D4, 0x22D3EE)
    static let emerald = adaptive(0x059669, 0x10B981)
    static let amber = adaptive(0xD97706, 0xF59E0B)
    static let rose = adaptive(0xE11D48, 0xFB7185)
    static let purple = adaptive(0x7C3AED, 0xA855F7)
}

struct IndigoSwitchStyle: ToggleStyle {
    func makeBody(configuration: Configuration) -> some View {
        HStack {
            configuration.label
            Spacer(minLength: 8)
            ZStack(alignment: configuration.isOn ? .trailing : .leading) {
                Capsule()
                    .fill(configuration.isOn ? MSDesign.indigo : Color.primary.opacity(0.16))
                    .frame(width: 34, height: 19)
                Circle()
                    .fill(.white)
                    .shadow(color: .black.opacity(0.18), radius: 1, y: 1)
                    .frame(width: 15, height: 15)
                    .padding(.horizontal, 2)
            }
            .animation(.spring(response: 0.22, dampingFraction: 0.82), value: configuration.isOn)
            .onTapGesture { configuration.isOn.toggle() }
        }
    }
}

struct MSPrimaryButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 12, weight: .semibold))
            .foregroundStyle(.white)
            .padding(.horizontal, 12)
            .padding(.vertical, 6)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(LinearGradient(colors: [MSDesign.indigo, MSDesign.sky], startPoint: .topLeading, endPoint: .bottomTrailing))
                    .opacity(configuration.isPressed ? 0.82 : 1.0)
            )
    }
}

struct MSSecondaryButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 12, weight: .medium))
            .foregroundStyle(.primary)
            .padding(.horizontal, 11)
            .padding(.vertical, 5.5)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(Color.primary.opacity(configuration.isPressed ? 0.14 : 0.08))
            )
            .overlay(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .stroke(Color.primary.opacity(0.14), lineWidth: 0.8)
            )
    }
}

// MARK: - MiniSkydive Floating Companion Bar (560pt Frosted Material Capsule + Indigo/Cyan Gradient Border)

struct FloatingCompanionView: View {
    @ObservedObject var vm: MiniSkydiveViewModel
    var openSettings: () -> Void
    var openHistory: () -> Void
    var onHeightChange: (CGFloat) -> Void

    @FocusState private var inputFocused: Bool
    @State private var drawer: DrawerKind = .none

    enum DrawerKind { case none, ink, api, activity }

    private let barWidth: CGFloat = 560

    var body: some View {
        VStack(alignment: .center, spacing: 10) {
            if let note = vm.connectionNote, vm.connection != .connected {
                connectionStrip(note)
            } else if vm.connection == .connected,
                      !vm.permissionBannerDismissed,
                      (vm.screenCaptureBlocked || vm.micCaptureBlocked || vm.micSilentWarning || vm.accessibilityBlocked) {
                permissionWarningStrip
            }

            if let b = vm.bubble, !b.usesScreenCaption {
                liveResponseCard(b)
                    .transition(.opacity.combined(with: .move(edge: .bottom)))
            }

            switch drawer {
            case .none:
                EmptyView()
            case .ink:
                inkDrawerCard
                    .transition(.opacity.combined(with: .move(edge: .bottom)))
            case .api:
                apiDrawerCard
                    .transition(.opacity.combined(with: .move(edge: .bottom)))
            case .activity:
                activityDrawerCard
                    .transition(.opacity.combined(with: .move(edge: .bottom)))
            }

            mainFloatingBar
        }
        .padding(.horizontal, 18)
        .padding(.top, 14)
        .padding(.bottom, 16)
        .frame(width: barWidth + 36)
        .fixedSize(horizontal: false, vertical: true)
        .background(
            GeometryReader { geo in
                Color.clear
                    .onAppear { onHeightChange(geo.size.height) }
                    .onChange(of: geo.size.height) { _, h in onHeightChange(h) }
            }
        )
        .animation(.spring(response: 0.24, dampingFraction: 0.86), value: drawer)
        .animation(.spring(response: 0.24, dampingFraction: 0.86), value: vm.bubble?.id)
    }

    // MARK: - Phase Badge Info

    private var phaseDisplay: (label: String, color: Color, busy: Bool) {
        switch vm.connection {
        case .offline: return ("OFFLINE", .secondary, false)
        case .connecting: return ("SYNC", MSDesign.amber, false)
        case .unreachable: return ("RETRY", MSDesign.rose, false)
        case .connected:
            if vm.isSpeaking {
                return ("HEARING", MSDesign.sky, false)
            }
            let busy = vm.activeTask != nil || vm.phase == .working
            let word = vm.phaseLabel.trimmingCharacters(in: .whitespacesAndNewlines)
            if !vm.liveEnabled && !busy {
                return ("PAUSED", MSDesign.amber, false)
            }
            let lower = word.lowercased()
            if lower.contains("plan") || lower.contains("think") {
                return (word.uppercased(), MSDesign.indigo, true)
            }
            if lower.contains("search") || lower.contains("recall") {
                return (word.uppercased(), MSDesign.sky, true)
            }
            if lower.contains("tool") || lower.contains("bash") {
                return (word.uppercased(), MSDesign.amber, true)
            }
            if lower.contains("action") || busy {
                return ((word.isEmpty ? "ACTION" : word.uppercased()), MSDesign.sky, true)
            }
            if !word.isEmpty && vm.phase == .listening {
                return ("LISTENING", MSDesign.emerald, false)
            }
            return vm.liveEnabled ? ("LIVE", MSDesign.emerald, false) : ("PAUSED", MSDesign.amber, false)
        }
    }

    // MARK: - Main Slim 52pt Floating Bar

    private var mainFloatingBar: some View {
        let info = phaseDisplay
        let hasText = !vm.draftText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty

        return HStack(spacing: 10) {
            // Left: Live Voice & Vision toggle pill with animated sine waveform
            Button {
                if vm.liveEnabled {
                    vm.stopCurrentTask()
                    vm.setLive(false)
                } else {
                    vm.setLive(true)
                }
            } label: {
                HStack(spacing: 7) {
                    ZStack {
                        Circle()
                            .fill(vm.liveEnabled ? info.color.opacity(0.18) : Color.primary.opacity(0.08))
                            .frame(width: 30, height: 30)
                        if vm.liveEnabled {
                            BarWaveform(speaking: vm.isSpeaking, level: Double(vm.micLevel), color: info.color)
                        } else {
                            Image(systemName: "mic.slash.fill")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundStyle(.secondary)
                        }
                    }
                    Text(info.label)
                        .font(.system(size: 10, weight: .bold, design: .monospaced))
                        .foregroundStyle(vm.liveEnabled ? info.color : .secondary)
                        .lineLimit(1)
                        .frame(maxWidth: 116, alignment: .leading)
                        .fixedSize(horizontal: true, vertical: false)
                        .padding(.trailing, 4)
                }
                .padding(.leading, 3)
                .padding(.trailing, 6)
                .frame(height: 36)
                .background(Capsule().fill(vm.liveEnabled ? info.color.opacity(0.15) : Color.primary.opacity(0.08)))
                .overlay(Capsule().strokeBorder(vm.liveEnabled ? info.color.opacity(0.72) : Color.primary.opacity(0.30), lineWidth: 1.2))
                .clipShape(Capsule())
            }
            .buttonStyle(.plain)
            .help(vm.liveEnabled ? "Click to pause 24/7 voice & vision (⌃Space)" : "Click to start 24/7 voice & vision (⌃Space)")

            // Center: Direct inline prompt input
            TextField(info.busy ? "Ask Siada…" : "Ask Siada, or just speak…", text: $vm.draftText)
                .textFieldStyle(.plain)
                .font(.system(size: 13.5, weight: .regular))
                .foregroundStyle(.primary)
                .focused($inputFocused)
                .onSubmit {
                    if hasText { vm.submitDraft() }
                }

            // Primary action: Stop (when running) OR Send (when text entered)
            if info.busy && !hasText {
                Button { vm.stopCurrentTask() } label: {
                    HStack(spacing: 4) {
                        RoundedRectangle(cornerRadius: 1.5).fill(.white).frame(width: 7, height: 7)
                        Text("Stop").font(.system(size: 11.5, weight: .semibold)).foregroundStyle(.white)
                    }
                    .padding(.horizontal, 10)
                    .frame(height: 30)
                    .background(Capsule().fill(MSDesign.rose))
                }
                .buttonStyle(.plain)
                .help("Stop current action (Esc)")
            } else if hasText {
                Button { vm.submitDraft() } label: {
                    Image(systemName: "arrow.up")
                        .font(.system(size: 12, weight: .bold))
                        .foregroundStyle(.white)
                        .frame(width: 30, height: 30)
                        .background(
                            Circle().fill(
                                LinearGradient(colors: [MSDesign.indigo, MSDesign.sky], startPoint: .topLeading, endPoint: .bottomTrailing)
                            )
                        )
                }
                .buttonStyle(.plain)
            }

            // Subtle divider
            Rectangle()
                .fill(Color.primary.opacity(0.12))
                .frame(width: 0.8, height: 20)

            // Right: Compact drawer toggles
            HStack(spacing: 4) {
                barIconButton(
                    "paintbrush.pointed",
                    active: drawer == .ink || vm.overlay.model.drawModeActive || vm.overlay.model.hasActiveInk,
                    help: "Screen ink and captions (⌥D to draw)"
                ) {
                    drawer = (drawer == .ink) ? .none : .ink
                }
                barIconButton("key.horizontal", active: drawer == .api, help: "API URL, Model & Token") {
                    drawer = (drawer == .api) ? .none : .api
                    if drawer == .api {
                        Task { await vm.syncConfigFromBackend() }
                    }
                }
                barIconButton("list.bullet.rectangle", active: drawer == .activity, help: "Active & Recent Runs") {
                    drawer = (drawer == .activity) ? .none : .activity
                }
                barIconButton("gearshape", active: false, help: "Settings", action: openSettings)
            }
        }
        .padding(.horizontal, 9)
        .frame(width: barWidth, height: 52)
        .background(
            Capsule()
                .fill(.regularMaterial)
                .shadow(color: Color.black.opacity(0.22), radius: 10, y: 4)
        )
        .overlay(
            Capsule()
                .stroke(
                    LinearGradient(
                        colors: [
                            (vm.isSpeaking || inputFocused ? MSDesign.sky : MSDesign.indigo).opacity(vm.isSpeaking || inputFocused ? 0.95 : 0.72),
                            (vm.isSpeaking || inputFocused ? MSDesign.indigo : MSDesign.sky).opacity(vm.isSpeaking || inputFocused ? 0.90 : 0.60),
                        ],
                        startPoint: .topLeading,
                        endPoint: .bottomTrailing
                    ),
                    lineWidth: vm.isSpeaking || inputFocused ? 1.8 : 1.5
                )
        )
    }

    private func barIconButton(_ icon: String, active: Bool, help: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: icon)
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(active ? MSDesign.indigo : .secondary)
                .frame(width: 28, height: 28)
                .background(Circle().fill(active ? MSDesign.indigo.opacity(0.14) : Color.clear))
        }
        .buttonStyle(.plain)
        .help(help)
    }

    // MARK: - Connection Alert

    private func connectionStrip(_ note: String) -> some View {
        HStack(spacing: 8) {
            Image(systemName: "wifi.exclamationmark")
                .foregroundStyle(MSDesign.amber)
            Text(note)
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(.primary)
                .lineLimit(2)
            Spacer()
            Button("Reconnect") {
                vm.bootAndConnect()
            }
            .buttonStyle(MSSecondaryButtonStyle())
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .frame(width: barWidth)
        .background(drawerSurface(stroke: MSDesign.amber.opacity(0.65)))
    }

    private var permissionWarningStrip: some View {
        let micNotDetermined = vm.micCaptureBlocked && vm.micAuthStatus == .notDetermined
        let needScreen = vm.screenCaptureBlocked
        let onlySilent = !needScreen && !vm.micCaptureBlocked && vm.micSilentWarning
        let onlyAccessibility = !needScreen && !vm.micCaptureBlocked && !vm.micSilentWarning && vm.accessibilityBlocked

        let msg: String = {
            if micNotDetermined && !needScreen {
                return "Microphone access required for live voice control."
            } else if needScreen {
                return "Screen Recording required — enable Siada in System Settings (after an update, remove with '-' & re-add), then Relaunch."
            } else if onlySilent {
                return "No audio detected from the active microphone — check Sound Input or click Retry."
            } else if onlyAccessibility {
                return "Accessibility required for desktop control — enable Siada in System Settings → Accessibility."
            } else {
                return "Microphone access denied — enable Siada in System Settings → Microphone, then Relaunch."
            }
        }()

        return HStack(spacing: 8) {
            Image(systemName: "exclamationmark.triangle.fill")
                .font(.system(size: 13))
                .foregroundStyle(MSDesign.amber)
            Text(msg)
                .font(.system(size: 11.5, weight: .medium))
                .foregroundStyle(.primary)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 4)
            if micNotDetermined && !needScreen {
                Button("Allow Mic") {
                    vm.requestMicPermission()
                }
                .buttonStyle(MSPrimaryButtonStyle())
            } else if onlyAccessibility {
                Button("Grant") {
                    vm.requestAccessibilityPermission()
                }
                .buttonStyle(MSPrimaryButtonStyle())
            } else if onlySilent {
                Button("Sound") {
                    vm.openSoundInputSettings()
                }
                .buttonStyle(MSSecondaryButtonStyle())
                Button("Retry") {
                    vm.retryMicCapture()
                }
                .buttonStyle(MSPrimaryButtonStyle())
            } else {
                Button("Settings") {
                    if needScreen {
                        vm.requestScreenPermission()
                    } else {
                        vm.requestMicPermission()
                    }
                }
                .buttonStyle(MSSecondaryButtonStyle())
                Button("Relaunch") {
                    vm.relaunchApp()
                }
                .buttonStyle(MSPrimaryButtonStyle())
            }
            Button {
                vm.dismissPermissionBanner()
            } label: {
                Image(systemName: "xmark")
                    .font(.system(size: 9.5, weight: .semibold))
                    .foregroundStyle(.secondary)
                    .frame(width: 18, height: 18)
                    .background(Circle().fill(Color.primary.opacity(0.06)))
            }
            .buttonStyle(.plain)
            .help("Dismiss")
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .frame(width: barWidth)
        .background(drawerSurface(stroke: MSDesign.amber.opacity(0.75)))
    }

    // MARK: - Live Transcript / Assistant Reply Card

    private func liveResponseCard(_ b: LiveBubble) -> some View {
        let accent = b.isTranscript ? MSDesign.sky : MSDesign.indigo

        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Circle().fill(accent).frame(width: 6, height: 6)
                Text(b.isTranscript ? "LIVE VOICE" : "SIADA")
                    .font(.system(size: 9.5, weight: .bold, design: .monospaced))
                    .foregroundStyle(accent)
                Spacer()
                Button { vm.dismissBubble() } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 9.5, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .frame(width: 18, height: 18)
                        .background(Circle().fill(Color.primary.opacity(0.06)))
                }
                .buttonStyle(.plain)
            }

            let content = Text(b.text)
                .font(.system(size: 13.5, weight: .regular))
                .foregroundStyle(b.isTranscript ? .secondary : .primary)
                .lineSpacing(3)
                .frame(maxWidth: .infinity, alignment: .leading)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)

            if b.text.count > 260 {
                ScrollView { content }
                    .frame(height: 200)
            } else {
                content
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .frame(width: barWidth)
        .fixedSize(horizontal: false, vertical: true)
        .background(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .fill(.regularMaterial)
                .shadow(color: Color.black.opacity(0.20), radius: 10, y: 4)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(accent.opacity(0.72), lineWidth: 1.4)
        )
    }

    // MARK: - Screen Ink & Captions Drawer

    private var inkDrawerCard: some View {
        VStack(spacing: 10) {
            HStack(spacing: 12) {
                Toggle("Draw on Screen (⌥D)", isOn: Binding(
                    get: { vm.overlay.model.drawModeActive },
                    set: { vm.overlay.setDrawMode($0) }
                ))
                .frame(width: 184)
                Spacer(minLength: 0)
                Picker("Tool", selection: Binding(
                    get: { vm.overlay.model.inkTool },
                    set: { vm.overlay.setDrawMode(vm.overlay.model.drawModeActive, tool: $0) }
                )) {
                    Text("Pen").tag(InkToolKind.pen)
                    Text("Marker").tag(InkToolKind.marker)
                }
                .labelsHidden()
                .pickerStyle(.segmented)
                .tint(MSDesign.indigo)
                .frame(width: 118)
                HStack(spacing: 4) {
                    ForEach(InkPalette.names, id: \.self) { name in
                        inkSwatch(name)
                    }
                }
            }
            Divider()
            HStack(spacing: 10) {
                Toggle("Captions for Replies", isOn: $vm.routeRepliesToCaptions)
                    .frame(width: 196)
                Spacer()
                Button { vm.overlay.clearInk() } label: {
                    Label("Clear Ink", systemImage: "eraser")
                }
                .buttonStyle(MSSecondaryButtonStyle())
                .help("Clear screen ink, labels and captions (Esc)")
            }
        }
        .font(.system(size: 12, weight: .medium))
        .toggleStyle(IndigoSwitchStyle())
        .padding(14)
        .frame(width: barWidth)
        .background(drawerSurface(stroke: MSDesign.indigo.opacity(0.58)))
    }

    private func inkSwatch(_ name: String) -> some View {
        let selected = vm.overlay.model.inkColor == name
        return Button {
            vm.overlay.setDrawMode(vm.overlay.model.drawModeActive, color: name)
        } label: {
            Circle()
                .fill(InkPalette.swiftUIColor(name))
                .overlay(Circle().stroke(.primary.opacity(0.2), lineWidth: 0.8))
                .frame(width: 17, height: 17)
                .frame(width: 24, height: 24)
                .overlay(Circle().stroke(selected ? MSDesign.indigo : .clear, lineWidth: 2))
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .help(name.capitalized)
    }

    // MARK: - API & Model Quick Drawer

    private var apiDrawerCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("OPEN API CONFIGURATION")
                    .font(.system(size: 10, weight: .bold, design: .monospaced))
                    .foregroundStyle(MSDesign.indigo)
                Spacer()
                if let banner = vm.configBanner {
                    Text(banner)
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(banner.hasPrefix("Saved") ? MSDesign.emerald : MSDesign.rose)
                }
                Button { drawer = .none } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .padding(.leading, 4)
            }

            Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 6) {
                GridRow {
                    Text("LLM URL").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                    TextField("https://api.example.com/v1", text: $vm.llmBaseURL)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11.5, design: .monospaced))
                }
                GridRow {
                    Text("Model").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                    TextField("your-vision-model", text: $vm.llmModel)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11.5, design: .monospaced))
                }
                GridRow {
                    Text("LLM Key").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                    HStack(spacing: 6) {
                        SecureField(vm.hasSavedLLMToken ? "Saved (enter to replace)" : "sk-...", text: $vm.llmTokenInput)
                            .textFieldStyle(.roundedBorder)
                            .font(.system(size: 11.5, design: .monospaced))
                        if vm.hasSavedLLMToken {
                            Image(systemName: "checkmark.circle.fill")
                                .font(.system(size: 11))
                                .foregroundStyle(MSDesign.emerald)
                            Button("Clear") { vm.applyConfig(clearLLMToken: true) }
                                .font(.system(size: 10.5))
                                .foregroundStyle(.secondary)
                                .buttonStyle(.plain)
                        }
                    }
                }
            }

            Divider().opacity(0.35)

            HStack {
                Text("SPEECH / ASR")
                    .font(.system(size: 9.5, weight: .bold, design: .monospaced))
                    .foregroundStyle(.secondary)
                Spacer()
                Picker("", selection: $vm.asrMode) {
                    Text("Built-in Local").tag("local")
                    Text("Siada CLI").tag("siada")
                    Text("Remote API").tag("http")
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .controlSize(.small)
                .frame(width: 248)
            }

            if vm.asrMode == "local" {
                HStack(spacing: 6) {
                    Image(systemName: "waveform.circle.fill")
                        .font(.system(size: 12))
                        .foregroundStyle(MSDesign.emerald)
                    Text("On-device speech recognition")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                }
            } else if vm.asrMode == "siada" {
                HStack(spacing: 6) {
                    Image(systemName: "waveform.badge.mic")
                        .font(.system(size: 12))
                        .foregroundStyle(MSDesign.emerald)
                    Text(vm.siadaASRError.isEmpty
                         ? (vm.siadaASRProvider.isEmpty ? "Follow Siada CLI ASR service" : "Siada CLI ASR (\(vm.siadaASRProvider))")
                         : vm.siadaASRError)
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                }
            } else {
                Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 6) {
                    GridRow {
                        Text("ASR URL").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                        TextField("https://api.siliconflow.cn/v1/audio/transcriptions", text: $vm.asrEndpoint)
                            .textFieldStyle(.roundedBorder)
                            .font(.system(size: 11.5, design: .monospaced))
                    }
                    GridRow {
                        Text("ASR Model").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                        TextField("FunAudioLLM/SenseVoiceSmall", text: $vm.asrModel)
                            .textFieldStyle(.roundedBorder)
                            .font(.system(size: 11.5, design: .monospaced))
                    }
                    GridRow {
                        Text("ASR Key").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                        HStack(spacing: 6) {
                            SecureField(vm.hasSavedASRToken ? "Saved (enter to replace)" : "sk-...", text: $vm.asrTokenInput)
                                .textFieldStyle(.roundedBorder)
                                .font(.system(size: 11.5, design: .monospaced))
                            if vm.hasSavedASRToken {
                                Image(systemName: "checkmark.circle.fill")
                                    .font(.system(size: 11))
                                    .foregroundStyle(MSDesign.emerald)
                                Button("Clear") { vm.applyConfig(clearASRToken: true) }
                                    .font(.system(size: 10.5))
                                    .foregroundStyle(.secondary)
                                    .buttonStyle(.plain)
                            }
                        }
                    }
                }
            }

            HStack {
                Button("All Settings...") { drawer = .none; openSettings() }
                    .font(.system(size: 11.5)).foregroundStyle(.secondary).buttonStyle(.plain)
                Spacer()
                Button(vm.isSavingConfig ? "Applying…" : "Save & Apply") {
                    vm.applyConfig()
                }
                .buttonStyle(MSPrimaryButtonStyle())
                .disabled(vm.isSavingConfig)
            }
        }
        .padding(14)
        .frame(width: barWidth)
        .background(drawerSurface(stroke: MSDesign.indigo.opacity(0.58)))
    }

    // MARK: - Activity & Recent Runs Drawer

    private var activityDrawerCard: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack {
                Text(vm.activeTask != nil ? "ACTIVE TASK" : "RECENT RUNS")
                    .font(.system(size: 10, weight: .bold, design: .monospaced))
                    .foregroundStyle(MSDesign.indigo)
                Spacer()
                Button("Full History") { drawer = .none; openHistory() }
                    .font(.system(size: 11, weight: .medium)).foregroundStyle(MSDesign.indigo).buttonStyle(.plain)
                Button { NSApp.terminate(nil) } label: {
                    Text("Quit").font(.system(size: 11, weight: .medium)).foregroundStyle(MSDesign.rose)
                }
                .buttonStyle(.plain)
                .padding(.leading, 8)
                Button { drawer = .none } label: {
                    Image(systemName: "xmark").font(.system(size: 10, weight: .semibold)).foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .padding(.leading, 4)
            }

            if let active = vm.activeTask {
                VStack(alignment: .leading, spacing: 5) {
                    HStack(spacing: 7) {
                        ProgressView().controlSize(.mini)
                        Text(active.title)
                            .font(.system(size: 12.5, weight: .semibold))
                            .lineLimit(1)
                        Spacer()
                        Button("Stop") { vm.stopCurrentTask() }
                            .font(.system(size: 10.5, weight: .semibold))
                            .foregroundStyle(MSDesign.rose)
                            .buttonStyle(.plain)
                    }
                    ForEach(Array(active.notes.suffix(4).enumerated()), id: \.offset) { _, note in
                        HStack(spacing: 6) {
                            Circle().fill(MSDesign.sky).frame(width: 5, height: 5)
                            Text(note)
                                .font(.system(size: 11.5))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }
                    }
                }
            } else if vm.tasks.isEmpty {
                Text("No runs yet — speak or type below to get started.")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
            } else {
                ForEach(vm.tasks.prefix(4)) { t in
                    HStack(spacing: 8) {
                        Circle()
                            .fill(t.isActive ? MSDesign.sky : (t.state == "done" ? MSDesign.emerald : MSDesign.rose))
                            .frame(width: 6, height: 6)
                        Text(t.title).font(.system(size: 12)).lineLimit(1).truncationMode(.middle)
                        Spacer()
                        Button {
                            vm.rerunTask(t)
                        } label: {
                            Image(systemName: "arrow.clockwise")
                                .font(.system(size: 10))
                                .foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain)
                        .help("Run again")
                        Text(relativeAge(t.updatedAt))
                            .font(.system(size: 10.5, design: .monospaced))
                            .foregroundStyle(.secondary)
                    }
                }
            }

            HStack(spacing: 12) {
                Text("⌃Space Voice · ⌥Space Show/Hide Bar · Esc×2 Pause")
                    .font(.system(size: 10, design: .monospaced))
                    .foregroundStyle(.secondary)
                Spacer()
            }
            .padding(.top, 2)
        }
        .padding(14)
        .frame(width: barWidth)
        .background(drawerSurface(stroke: MSDesign.indigo.opacity(0.58)))
    }

    private func drawerSurface(stroke: Color) -> some View {
        RoundedRectangle(cornerRadius: 16, style: .continuous)
            .fill(.regularMaterial)
            .shadow(color: Color.black.opacity(0.20), radius: 10, y: 4)
            .overlay(
                RoundedRectangle(cornerRadius: 16, style: .continuous)
                    .stroke(stroke, lineWidth: 1.4)
            )
    }

    private func relativeAge(_ date: Date) -> String {
        let s = Date().timeIntervalSince(date)
        if s < 60 { return "now" }
        if s < 3600 { return "\(max(1, Int(s / 60)))m" }
        if s < 86400 { return "\(Int(s / 3600))h" }
        let f = DateFormatter()
        f.dateFormat = "EEE"
        return f.string(from: date)
    }
}

/// Compact 4-bar animated sine-wave + mic-boosted waveform inside the MiniSkydive Floating Bar.
private struct BarWaveform: View {
    let speaking: Bool
    let level: Double
    let color: Color

    var body: some View {
        TimelineView(.animation(minimumInterval: 0.08)) { ctx in
            let t = ctx.date.timeIntervalSinceReferenceDate
            HStack(spacing: 2.2) {
                ForEach(0..<4, id: \.self) { i in
                    let w: [Double] = [0.55, 1.0, 0.82, 0.50]
                    let wave = 0.28 + 0.24 * abs(sin(t * (speaking ? 10.0 : 3.2) + Double(i) * 1.1))
                    let boost = min(1.0, level * 1.7 + (speaking ? 0.42 : 0.0))
                    let h = max(4, min(16, (wave + boost * 0.72) * w[i] * 16))
                    Capsule().fill(color).frame(width: 2.4, height: h)
                }
            }
        }
    }
}
