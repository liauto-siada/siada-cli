import AppKit
import Combine
import NotchNotesCore
import SwiftUI

@MainActor
final class SiadaNoteDictation: ObservableObject {
    static let shared = SiadaNoteDictation()

    @Published private(set) var activeTabID: UUID?
    private weak var editor: NSTextView?
    private var session: UUID?
    private var range = NSRange()
    private var selection = NSRange()
    private var original = NSAttributedString(string: "")
    private var previous = ""
    private var wroteText = false

    func handle(id: UUID, phase: String, text: String?, tab: UUID) -> Bool {
        let panel = NSApp.windows.first { $0 is NotchPanel && $0.isVisible && $0.isKeyWindow }
        let focused = panel?.firstResponder as? NSTextView
        if phase == "begin" {
            guard let focused, focused.isEditable, !focused.isFieldEditor, !focused.hasMarkedText(),
                  let storage = focused.textStorage else { return false }
            selection = focused.selectedRange()
            guard NSMaxRange(selection) <= storage.length else { return false }
            range = selection
            original = storage.attributedSubstring(from: range)
            previous = original.string
            wroteText = false
            editor = focused
            activeTabID = tab
            session = id
            return true
        }
        guard session == id else { return false }
        defer {
            if phase == "finish" || phase == "cancel" || session == nil {
                session = nil
                activeTabID = nil
                editor = nil
                original = NSAttributedString(string: "")
                previous = ""
            }
        }
        guard let editor, focused === editor, tab == activeTabID, !editor.hasMarkedText(),
              editor.isEditable, editor.selectedRange() == selection,
              let storage = editor.textStorage, NSMaxRange(range) <= storage.length,
              (storage.string as NSString).substring(with: range) == previous else {
            session = nil
            return false
        }
        switch phase {
        case "update":
            guard let text else { return false }
            editor.insertText(text, replacementRange: range)
            range.length = (text as NSString).length
            selection = NSRange(location: NSMaxRange(range), length: 0)
            previous = text
            wroteText = true
            guard selection == editor.selectedRange(), NSMaxRange(range) <= storage.length,
                  (storage.string as NSString).substring(with: range) == text else {
                session = nil
                return false
            }
        case "cancel":
            if wroteText { editor.insertText(original, replacementRange: range) }
        case "finish": break
        default: return false
        }
        return true
    }
}

@MainActor
enum SiadaNotchHost {
    private static let ownerPID = ProcessInfo.processInfo.environment["SIADA_NOTCH_OWNER_PID"]
        .flatMap { pid_t($0) }
        .flatMap { $0 > 1 ? $0 : nil }

    static func observeExit() -> DispatchSourceProcess? {
        guard let pid = ownerPID, kill(pid, 0) == 0 else { return nil }
        let source = DispatchSource.makeProcessSource(identifier: pid, eventMask: .exit, queue: .main)
        source.setEventHandler {
            MainActor.assumeIsolated { NSApp.terminate(nil) }
        }
        source.activate()
        guard kill(pid, 0) == 0 else {
            source.cancel()
            return nil
        }
        return source
    }
}

enum SiadaNotchSaveShortcut {
    static func matches(keyCode: UInt16, modifiers: NSEvent.ModifierFlags, isComposing: Bool) -> Bool {
        let relevant = modifiers.intersection([.command, .control, .shift, .option])
        return !isComposing && (keyCode == 36 || keyCode == 76) &&
            (relevant == .command || relevant == .control)
    }
}

extension SiadaDockEdge {
    var cardAlignment: Alignment {
        switch self {
        case .left: .topLeading
        case .right: .topTrailing
        case .bottom: .bottom
        }
    }

    func drawerFrame(size: CGSize, in workArea: CGRect) -> CGRect {
        let margin: CGFloat = 6
        switch self {
        case .left:
            return CGRect(origin: CGPoint(x: workArea.minX + margin, y: workArea.maxY - size.height - margin),
                          size: size)
        case .right:
            return CGRect(origin: CGPoint(x: workArea.maxX - size.width - margin,
                                          y: workArea.maxY - size.height - margin), size: size)
        case .bottom:
            return CGRect(origin: CGPoint(x: workArea.midX - size.width / 2, y: workArea.minY + margin),
                          size: size)
        }
    }

    func entranceOffset(progress: CGFloat) -> CGSize {
        let distance = 18 * (1 - min(max(progress, 0), 1))
        switch self {
        case .left: return CGSize(width: -distance, height: 0)
        case .right: return CGSize(width: distance, height: 0)
        case .bottom: return CGSize(width: 0, height: distance)
        }
    }
}

@MainActor
enum SiadaDockFlash {
    static let handoffDelay: TimeInterval = 0.12
    private static let duration: TimeInterval = 0.17

    static func show(from origin: SiadaDockNoteOrigin, on screen: NSScreen) {
        let display = screen.frame
        let x = min(max(display.minX + origin.x, display.minX + 4), display.maxX - 4)
        let startY = min(max(display.maxY - origin.y, display.minY), display.maxY)
        let endY = origin.edge == .bottom ? min(startY + 40, screen.visibleFrame.maxY - 8)
            : screen.visibleFrame.maxY - 14
        let rect = CGRect(x: x - 12, y: min(startY, endY) - 20,
                          width: 24, height: abs(endY - startY) + 40)
        let panel = NSPanel(contentRect: rect, styleMask: [.borderless, .nonactivatingPanel],
                            backing: .buffered, defer: false)
        panel.isReleasedWhenClosed = false
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.ignoresMouseEvents = true
        panel.level = .init(rawValue: NSWindow.Level.statusBar.rawValue + 1)
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]

        let surface = NSView(frame: CGRect(origin: .zero, size: rect.size))
        surface.wantsLayer = true
        panel.contentView = surface
        let gleam = CAGradientLayer()
        gleam.bounds = CGRect(x: 0, y: 0, width: 5, height: 36)
        gleam.position = CGPoint(x: 12, y: endY - rect.minY)
        gleam.opacity = 0
        gleam.cornerRadius = 2.5
        gleam.colors = [NSColor.clear.cgColor, NSColor.white.cgColor, NSColor.clear.cgColor]
        gleam.locations = [0, 0.68, 1]
        gleam.shadowColor = NSColor.white.cgColor
        gleam.shadowOffset = .zero
        gleam.shadowRadius = 5
        gleam.shadowOpacity = 0.9
        surface.layer?.addSublayer(gleam)

        let travel = CABasicAnimation(keyPath: "position.y")
        travel.fromValue = startY - rect.minY
        travel.toValue = endY - rect.minY
        travel.duration = duration
        travel.timingFunction = CAMediaTimingFunction(name: .easeOut)
        let pulse = CAKeyframeAnimation(keyPath: "opacity")
        pulse.values = [0.3, 1, 0.85, 0]
        pulse.keyTimes = [0, 0.16, 0.72, 1]
        pulse.duration = duration
        panel.orderFrontRegardless()
        gleam.add(travel, forKey: "travel")
        gleam.add(pulse, forKey: "pulse")
        DispatchQueue.main.asyncAfter(deadline: .now() + duration) { panel.close() }
    }
}

struct SiadaQuickNoteCard: View {
    private struct DesktopBlur: NSViewRepresentable {
        func makeNSView(context: Context) -> NSVisualEffectView {
            let view = NSVisualEffectView()
            view.blendingMode = .behindWindow
            view.material = .sidebar
            view.state = .active
            return view
        }

        func updateNSView(_ view: NSVisualEffectView, context: Context) {}
    }

    // Use the sidebar palette with slightly more tint behind editable text.
    private var glass: some View {
        let tint = scheme == .dark ? Color(red: 32/255, green: 49/255, blue: 46/255)
            : Color(red: 245/255, green: 249/255, blue: 248/255)
        return ZStack {
            if !reduceTransparency { DesktopBlur() }
            tint.opacity(reduceTransparency ? 1 : 0.3)
        }
        .allowsHitTesting(false)
    }
    @ObservedObject var store: NoteStore
    @ObservedObject var drawerState: DrawerState
    @ObservedObject var slashSession: SlashCommandSession
    let imageStore: LocalImageStore
    @ObservedObject var editorInteractionState: EditorInteractionState
    let language: AppLanguage
    let width: CGFloat
    let maximumHeight: CGFloat

    @Environment(\.colorScheme) private var scheme
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency
    @ObservedObject private var dictation = SiadaNoteDictation.shared
    @State private var saving = false
    @State private var showError = false
    @State private var editorHasInput = false

    // IME composition is visible in NSTextView before it reaches the saved draft.
    private func refreshPlaceholder() {
        let snapshot = editorInteractionState.currentEditorSnapshot()
        let hasInput = snapshot?.hasMarkedText == true || snapshot?.text.isEmpty == false
        if editorHasInput != hasInput { editorHasInput = hasInput }
    }
    @State private var requestingDictation = false
    @State private var showDictationError = false
    @State private var openingSiada = false
    @State private var showOpenSiadaError = false
    @State private var pending: (tabID: UUID, text: String, id: UUID)?

    private let shape = RoundedRectangle(cornerRadius: 20, style: .continuous)
    private let headerHeight: CGFloat = 38
    private let footerHeight: CGFloat = 48

    private var failed: Bool {
        showError && pending?.tabID == store.activeTabID && pending?.text == store.text
    }

    private var muted: Color { Color(white: scheme == .dark ? 0.8 : 0.4) }

    private var isEmpty: Bool {
        store.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private var accent: Color {
        scheme == .dark ? Color(red: 119/255, green: 214/255, blue: 202/255)
            : Color(red: 0, green: 114/255, blue: 109/255)
    }

    private var editorHeight: CGFloat {
        let available = maximumHeight - headerHeight - footerHeight - (failed ? 32 : 0)
        return min(store.text.isEmpty ? 64 : max(64, editorInteractionState.laidOutContentHeight),
                   max(32, available))
    }

    private var isDictating: Bool {
        dictation.activeTabID == store.activeTabID
    }

    var body: some View {
        VStack(spacing: 0) {
            header.zIndex(1)
            MarkdownNoteEditor(
                store: store, imageStore: imageStore, editorInteractionState: editorInteractionState,
                slashSession: slashSession, language: language,
                editorSize: CGSize(width: width - 8, height: editorHeight)
            )
            .frame(width: width - 8, height: editorHeight)
            .overlay(alignment: .topLeading) {
                if store.text.isEmpty && !editorHasInput && !isDictating {
                    Text("记录此刻的想法…").font(.system(size: 15))
                        .foregroundStyle(muted).padding(.leading, 14).padding(.top, 9)
                        .allowsHitTesting(false).accessibilityHidden(true)
                }
            }
            if failed {
                Label(store.text.unicodeScalars.count > 10_000 ? "正文超过 10000 字，请精简后保存。" : "保存失败，内容已保留，请重试。",
                      systemImage: "exclamationmark.circle")
                    .font(.system(size: 12))
                    .foregroundStyle(scheme == .dark ? Color(red: 1, green: 0.72, blue: 0.7) : Color(red: 0.65, green: 0.12, blue: 0.1))
                    .padding(.horizontal, 10)
                    .frame(maxWidth: .infinity, alignment: .leading).frame(height: 32)
                    .background(Color.red.opacity(0.09), in: RoundedRectangle(cornerRadius: 8))
                    .padding(.horizontal, 16)
            }
            footer
        }
        .frame(width: width)
        .background { glass }
        .clipShape(shape)
        .overlay {
            shape.strokeBorder(Color(red: 227/255, green: 235/255, blue: 250/255)
                .opacity(drawerState.isKey ? 0.42 : 0.24), lineWidth: 1)
                .allowsHitTesting(false)
        }
        .shadow(color: .black.opacity(0.14), radius: 4, y: 2)
        .onReceive(NotificationCenter.default.publisher(for: NSTextView.didChangeSelectionNotification)
            .merge(with: NotificationCenter.default.publisher(for: NSText.didChangeNotification))
            .receive(on: RunLoop.main)) { _ in
                refreshPlaceholder()
            }
        .task(id: store.activeTabID) {
            await Task.yield()
            refreshPlaceholder()
        }
        .onReceive(drawerState.saveRequests) { saveCurrentNote() }
        .alert("语音转录不可用", isPresented: $showDictationError) {
            Button("好", role: .cancel) {}
        } message: {
            Text("请结束正在进行的录音后重试。")
        }
        .alert("无法打开 Siada", isPresented: $showOpenSiadaError) {
            Button("好", role: .cancel) {}
        }
    }

    private var header: some View {
        HStack {
            Button(action: openSiada) {
                Text("Siada·随手记").font(.system(size: 13, weight: .medium))
                    .frame(height: headerHeight)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(openingSiada)
            .accessibilityLabel("打开 Siada")
            .contextMenu { noteOptions }
            .help("打开 Siada，右键查看便签选项")
            Spacer(minLength: 0)
            if let date = store.tabs.first(where: { $0.id == store.activeTabID })?.createdAt {
                Text(date, format: .dateTime.month().day().hour().minute())
                    .font(.system(size: 11)).monospacedDigit().foregroundStyle(muted)
            }
            closeButton
        }
        .padding(.leading, 16).padding(.trailing, 10)
    }

    private var closeButton: some View {
        Button {
            drawerState.onClose?(true)
        } label: {
            Image(systemName: "xmark")
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(.secondary)
                .frame(width: 28, height: headerHeight)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("关闭便签")
        .modifier(SiadaNoteShortcutTip(text: "Esc 关闭", edge: .bottom))
    }

    private func formatIcon(_ command: MarkdownCommand) -> String {
        switch command {
        case .bold: "bold"
        case .italic: "italic"
        case .strikethrough: "strikethrough"
        case .inlineCode: "chevron.left.forwardslash.chevron.right"
        case .link: "link"
        case .quote: "quote.opening"
        case .unorderedList: "list.bullet"
        case .orderedList: "list.number"
        case .todoList: "checklist"
        }
    }

    @ViewBuilder
    private var primaryAction: some View {
        if saving {
            ProgressView().controlSize(.small).frame(width: 32, height: 32)
                .accessibilityLabel("正在保存")
        } else if isEmpty || isDictating || requestingDictation {
            let title = isDictating ? "结束语音转录" : "开始语音转录"
            Button(action: toggleDictation) {
                Image(systemName: isDictating ? "stop.fill" : "mic")
                    .font(.system(size: 15, weight: .medium))
                    .foregroundStyle(isDictating ? Color.red : accent)
                    .frame(width: 32, height: 32)
                    .background(accent.opacity(0.1), in: Circle())
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(requestingDictation)
            .accessibilityLabel(title)
            .help(title)
        } else {
            Text("⌘ ↵").font(.system(size: 12)).foregroundStyle(muted)
                .padding(.trailing, 6).accessibilityHidden(true)
            SiadaQuickNoteSaveButton(action: saveCurrentNote)
        }
    }

    @ViewBuilder
    private var noteOptions: some View {
        Button("新建便签") { store.addTab() }
            .disabled(isEmpty || isDictating)
        if store.tabs.count > 1 {
            Menu("切换本地便签") {
                ForEach(store.tabs.reversed()) { tab in
                    Button(store.title(for: tab.id, language: language)) { store.selectTab(tab.id) }
                        .disabled(tab.id == store.activeTabID || isDictating)
                }
            }
        }
        ShareLink(item: store.text) { Label("分享便签", systemImage: "square.and.arrow.up") }
            .disabled(isEmpty)
        Menu("格式") {
            ForEach(MarkdownCommand.allCases) { command in
                Button {
                    editorInteractionState.applyMarkdownCommand(command)
                } label: {
                    Label(command.help(for: language), systemImage: formatIcon(command))
                }
            }
        }
    }

    private func formatButton(_ title: String, symbol: String, action: @escaping () -> Void) -> some View {
        Button {
            guard !editorInteractionState.hasMarkedText() else { return }
            action()
        } label: {
            Group {
                if symbol == "H" {
                    Text("H").fontWeight(.semibold)
                } else {
                    Image(systemName: symbol)
                }
            }
                .font(.system(size: 14, weight: .medium))
                .frame(width: 30, height: 30)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(Text(title))
        .help(title)
    }

    private var footer: some View {
        HStack(spacing: 4) {
            formatButton("标题", symbol: "H") { editorInteractionState.toggleHeading(level: 2) }
            formatButton("粗体", symbol: "bold") { editorInteractionState.applyMarkdownCommand(.bold) }
            formatButton("斜体", symbol: "italic") { editorInteractionState.applyMarkdownCommand(.italic) }
            formatButton("无序列表", symbol: "list.bullet") { editorInteractionState.applyMarkdownCommand(.unorderedList) }
            formatButton("有序列表", symbol: "list.number") { editorInteractionState.applyMarkdownCommand(.orderedList) }

            Spacer(minLength: 4)
            primaryAction
        }
        .foregroundStyle(muted)
        .tint(muted)
        .padding(.leading, 10)
        .padding(.trailing, 16)
        .frame(height: footerHeight)
    }

    private func toggleDictation() {
        guard !requestingDictation else { return }
        editorInteractionState.focusCurrentEditor()
        guard isDictating || editorInteractionState.hasKeyboardFocus(requireActiveKeyWindow: true) else { return }
        requestingDictation = true
        Task {
            let accepted = await Task.detached(priority: .userInitiated) {
                Self.sendToSiada(["--request", "POST"], path: "/dictation") == "accepted"
            }.value
            requestingDictation = false
            showDictationError = !accepted
        }
    }

    private func openSiada() {
        guard !openingSiada else { return }
        openingSiada = true
        Task {
            let opened = await Task.detached(priority: .userInitiated) {
                Self.sendToSiada(["--request", "POST"], path: "/open-app") == "accepted"
            }.value
            openingSiada = false
            if opened {
                drawerState.onClose?(false)
            } else {
                showOpenSiadaError = true
            }
        }
    }

    private func saveCurrentNote() {
        guard !saving, !isEmpty, !isDictating, !requestingDictation else { return }
        let note = store.text
        let tabID = store.activeTabID
        let id = pending.flatMap { $0.tabID == tabID && $0.text == note ? $0.id : nil } ?? UUID()
        pending = (tabID, note, id)
        showError = false
        saving = true
        Task {
            let saved = await Task.detached(priority: .userInitiated) {
                Self.save(note, id: id)
            }.value
            if saved {
                pending = nil
                if store.activeTabID == tabID, store.text == note {
                    store.addTab()
                }
            }
            saving = false
            showError = !saved
        }
    }

    private nonisolated static func save(_ text: String, id: UUID) -> Bool {
        guard text.unicodeScalars.count <= 10_000 else { return false }
        return sendToSiada([
            "--header", "Content-Type: text/plain; charset=utf-8",
            "--header", "X-Siada-Request-Id: \(id.uuidString)",
            "--data-binary", "@-"
        ], path: "/note", body: text) == "saved"
    }

    private nonisolated static func sendToSiada(_ arguments: [String], path: String, body: String = "") -> String? {
        guard let socket = ProcessInfo.processInfo.environment["SIADA_NOTCH_SAVE_SOCKET"],
              !socket.isEmpty else { return nil }

        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/curl")
        process.arguments = [
            "--disable", "--silent", "--fail", "--max-time", "40", "--noproxy", "*",
            "--unix-socket", socket
        ] + arguments + [
            "http://localhost\(path)"
        ]
        let input = Pipe()
        let output = Pipe()
        process.standardInput = input
        process.standardOutput = output
        do {
            try process.run()
            defer { if process.isRunning { process.terminate() } }
            try input.fileHandleForWriting.write(contentsOf: Data(body.utf8))
            try input.fileHandleForWriting.close()
            let reply = output.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            guard process.terminationStatus == 0 else { return nil }
            return String(data: reply, encoding: .utf8)
        } catch {
            return nil
        }
    }
}

private struct SiadaQuickNoteSaveButton: View {
    let action: () -> Void
    @State private var hovered = false

    var body: some View {
        Button(action: action) {
            Image(systemName: "arrow.up")
                .font(.system(size: 15, weight: .semibold))
                .foregroundStyle(.white)
                .frame(width: 32, height: 32)
                .background(hovered ? Color(red: 0, green: 45/255, blue: 40/255)
                            : Color(red: 0, green: 114/255, blue: 109/255), in: Circle())
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("保存到随手记")
        .onHover { hovered = $0 }
        .accessibilityHint("⌘ + Enter 保存")
    }
}

private struct SiadaNoteShortcutTip: ViewModifier {
    let text: String
    let edge: VerticalEdge

    @State private var isHovered = false
    @State private var showsShortcut = false

    func body(content: Content) -> some View {
        content
            .accessibilityHint(text)
            .onHover { hovering in
                isHovered = hovering
                if !hovering { showsShortcut = false }
            }
            .task(id: isHovered) {
                guard isHovered else { return }
                do {
                    try await Task.sleep(for: .milliseconds(350))
                    showsShortcut = true
                } catch {
                    // A pointer exit cancels the delay.
                }
            }
            .overlay(alignment: .topTrailing) {
                if showsShortcut {
                    Text(text)
                        .font(.system(size: 11))
                        .foregroundStyle(.primary)
                        .padding(.horizontal, 8)
                        .frame(height: 24)
                        .fixedSize()
                        .background(Color(nsColor: .windowBackgroundColor), in: RoundedRectangle(cornerRadius: 6))
                        .overlay { RoundedRectangle(cornerRadius: 6).strokeBorder(.primary.opacity(0.15)) }
                        .shadow(color: .black.opacity(0.12), radius: 2, y: 1)
                        .offset(y: edge == .top ? -29 : 29)
                        .allowsHitTesting(false)
                        .accessibilityHidden(true)
                }
            }
    }
}