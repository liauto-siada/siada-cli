import AppKit
import Combine
import MiniSkydiveKit
import SwiftUI

/// Borderless, draggable, non-activating floating NSPanel hosting the MiniSkydive Companion Bar.
final class FloatingBarPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    init(contentRect: NSRect) {
        super.init(
            contentRect: contentRect,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        level = .floating
        sharingType = .readOnly
        isOpaque = false
        backgroundColor = .clear
        hasShadow = false
        isMovableByWindowBackground = true
        hidesOnDeactivate = false
        isReleasedWhenClosed = false
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
    }
}

@MainActor
final class MiniSkydiveAppDelegate: NSObject, NSApplicationDelegate {
    private let vm = MiniSkydiveViewModel()
    private var statusItem: NSStatusItem?
    private var statusMenu: NSMenu?
    private var floatingPanel: FloatingBarPanel?
    private var settingsWindow: NSWindow?
    private var settingsRefreshTimer: Timer?
    private var historyWindow: NSWindow?
    private var editKeyMonitor: Any?
    private var cancellables = Set<AnyCancellable>()
    private var dockCommandID = ""
    private var dockConfigurationRequired = false
    private var finishedLaunching = false
    private var pendingDockURLs: [URL] = []
    private var siadaDockActive = UserDefaults.standard.object(forKey: "ms.siadaDockActive") == nil || UserDefaults.standard.bool(forKey: "ms.siadaDockActive")
    private let dockStateURL = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/Skydive-Agent/siada-dock.json")

    private func publishDockState() {
        let state: [String: Any] = [
            "version": 1,
            "pid": ProcessInfo.processInfo.processIdentifier,
            "integrated": siadaDockActive,
            "commandId": dockCommandID,
            "configurationRequired": dockConfigurationRequired,
            "listening": siadaDockActive && vm.liveEnabled,
            "phase": vm.phase.rawValue,
            "connection": vm.connection.rawValue,
            "detail": vm.phaseDetail ?? "",
            "micPermission": vm.hasMicPermission,
            "screenCapturing": vm.session.screenCapture.isCapturing,
            "micCapturing": vm.session.micCapture.isRunning
        ]
        do {
            try FileManager.default.createDirectory(at: dockStateURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            try JSONSerialization.data(withJSONObject: state).write(to: dockStateURL, options: .atomic)
        } catch {
            NSLog("Unable to publish Siada dock state: \(error.localizedDescription)")
        }
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        guard finishedLaunching else {
            pendingDockURLs.append(contentsOf: urls)
            return
        }
        for url in urls where url.scheme == "siada-voice" && url.host == "dock" {
            let id = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems?
                .first(where: { $0.name == "id" })?.value ?? ""
            if url.path == "/settings-request", let requestID = UUID(uuidString: id) {
                Task { await DesktopVoiceSettings.handle(id: requestID, viewModel: vm) }
                continue
            }
            guard ["/listen", "/pause", "/settings", "/quit"].contains(url.path) else { continue }
            dockCommandID = id
            siadaDockActive = true
            UserDefaults.standard.set(true, forKey: "ms.siadaDockActive")
            vm.siadaDockActive = true
            vm.session.voiceOnlyMode = true
            floatingPanel?.orderOut(nil)
            dockConfigurationRequired = false
            switch url.path {
            case "/settings":
                vm.dismissPermissionGuide()
                vm.setLive(false)
                openSettingsWindow()
            case "/quit":
                vm.dismissPermissionGuide()
                vm.setLive(false)
                NSApp.terminate(nil)
                return
            case "/listen":
                let model = vm.llmModel.trimmingCharacters(in: .whitespacesAndNewlines)
                if vm.llmSource == "custom" && (model.isEmpty || model == "your-vision-model" || vm.llmBaseURL.isEmpty) {
                    dockConfigurationRequired = true
                    vm.setLive(false)
                    // The requesting desktop window handles this acknowledgement.
                } else {
                    vm.setLive(true)
                    vm.ensurePermissionsForDockListen()
                }
            default:
                vm.dismissPermissionGuide()
                vm.setLive(false)
            }
            publishDockState()
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        setupMainMenu()
        installEditShortcutMonitor()
        setupMenuBar()
        setupFloatingPanel()

        vm.overlay.floatingBarWindow = floatingPanel
        vm.onToggleBarRequested = { [weak self] in
            self?.toggleFloatingPanel(focus: true)
        }

        // Keep the Floating Bar clickable above the full-screen Metal ink canvas during Draw mode (⌥D)
        vm.overlay.model.$drawModeActive
            .receive(on: DispatchQueue.main)
            .sink { [weak self] drawing in
                self?.floatingPanel?.level = drawing
                    ? NSWindow.Level(rawValue: NSWindow.Level.screenSaver.rawValue + 1)
                    : .floating
            }
            .store(in: &cancellables)

        // Reflect active/idle state on menu bar accessibility label
        vm.$phase
            .receive(on: DispatchQueue.main)
            .sink { [weak self] phase in
                self?.statusItem?.button?.setAccessibilityLabel(
                    phase == .idle ? "Siada" : "Siada, \(phase.displayTitle)"
                )
            }
            .store(in: &cancellables)

        vm.siadaDockActive = siadaDockActive
        vm.session.voiceOnlyMode = siadaDockActive
        if siadaDockActive {
            floatingPanel?.orderOut(nil)
            vm.setLive(false)
        }
        Publishers.MergeMany([
            vm.$liveEnabled.map { _ in () }.eraseToAnyPublisher(),
            vm.$phase.map { _ in () }.eraseToAnyPublisher(),
            vm.$connection.map { _ in () }.eraseToAnyPublisher(),
            vm.$phaseDetail.map { _ in () }.eraseToAnyPublisher(),
            vm.$hasMicPermission.map { _ in () }.eraseToAnyPublisher()
        ])
        .receive(on: DispatchQueue.main)
        .sink { [weak self] in self?.publishDockState() }
        .store(in: &cancellables)
        publishDockState()
        vm.startApp()
        finishedLaunching = true
        let urls = pendingDockURLs
        pendingDockURLs.removeAll()
        application(NSApp, open: urls)
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !siadaDockActive { showFloatingPanel(focus: true) }
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let monitor = editKeyMonitor {
            NSEvent.removeMonitor(monitor)
            editKeyMonitor = nil
        }
        settingsRefreshTimer?.invalidate()
        vm.shutdown()
        try? FileManager.default.removeItem(at: dockStateURL)
    }

    /// Standard application & Edit menu so Cmd+C / Cmd+V / Cmd+X / Cmd+A / Cmd+Z work in all windows.
    private func setupMainMenu() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Settings…", action: #selector(menuOpenSettings), keyEquivalent: ",")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit Siada", action: #selector(menuQuit), keyEquivalent: "q")
        appMenuItem.submenu = appMenu

        let editMenuItem = NSMenuItem()
        mainMenu.addItem(editMenuItem)
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = NSMenuItem(title: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(redo)
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu

        NSApp.mainMenu = mainMenu
    }

    /// Route Cmd+V/C/X/A/Z directly to the focused text field even inside a `.nonactivatingPanel`
    /// (where `NSApp.isActive` is false and menu-bar key equivalents would otherwise be ignored).
    private func installEditShortcutMonitor() {
        editKeyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            let flags = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
            guard flags.contains(.command), !flags.contains(.control), !flags.contains(.option) else {
                return event
            }
            guard let key = event.charactersIgnoringModifiers?.lowercased() else {
                return event
            }
            if flags == [.command, .shift], key == "z" {
                if NSApp.sendAction(Selector(("redo:")), to: nil, from: nil) { return nil }
                return event
            }
            guard flags == [.command] else { return event }
            let action: Selector?
            switch key {
            case "v": action = #selector(NSText.paste(_:))
            case "c": action = #selector(NSText.copy(_:))
            case "x": action = #selector(NSText.cut(_:))
            case "a": action = #selector(NSText.selectAll(_:))
            case "z": action = Selector(("undo:"))
            default: action = nil
            }
            if let action, NSApp.sendAction(action, to: nil, from: nil) {
                return nil
            }
            return event
        }
    }

    private func setupMenuBar() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let btn = item.button {
            if let img = loadBrandMenuIcon() {
                btn.image = img
            } else {
                btn.image = NSImage(systemSymbolName: "waveform.circle.fill", accessibilityDescription: "Siada")
            }
            btn.target = self
            btn.action = #selector(statusItemClicked(_:))
            btn.sendAction(on: [.leftMouseUp, .rightMouseUp])
            btn.setAccessibilityLabel("Siada")
        }

        let menu = NSMenu()
        let toggleBar = NSMenuItem(title: "Show / Hide Floating Bar (⌥Space)", action: #selector(menuToggleBar), keyEquivalent: "")
        toggleBar.target = self
        menu.addItem(toggleBar)

        let toggleLive = NSMenuItem(title: "Toggle Live Voice (⌃Space)", action: #selector(menuToggleLive), keyEquivalent: "")
        toggleLive.target = self
        menu.addItem(toggleLive)

        let toggleDraw = NSMenuItem(title: "Draw on Screen (⌥D)", action: #selector(menuToggleDraw), keyEquivalent: "")
        toggleDraw.target = self
        menu.addItem(toggleDraw)

        menu.addItem(.separator())

        let settingsItem = NSMenuItem(title: "Settings & API…", action: #selector(menuOpenSettings), keyEquivalent: ",")
        settingsItem.target = self
        menu.addItem(settingsItem)

        let historyItem = NSMenuItem(title: "Task History…", action: #selector(menuOpenHistory), keyEquivalent: "")
        historyItem.target = self
        menu.addItem(historyItem)

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: "Quit Siada", action: #selector(menuQuit), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)

        self.statusMenu = menu
        self.statusItem = item
    }

    @objc private func statusItemClicked(_ sender: NSStatusBarButton) {
        let event = NSApp.currentEvent
        let isRightClick = (event?.type == .rightMouseUp) || (event?.modifierFlags.contains(.control) == true)
        if isRightClick, let menu = statusMenu, let item = statusItem {
            item.menu = menu
            item.button?.performClick(nil)
            item.menu = nil
        } else if siadaDockActive {
            openSettingsWindow()
        } else {
            toggleFloatingPanel(focus: true)
        }
    }

    private func loadBrandMenuIcon() -> NSImage? {
        if let url = Bundle.main.url(forResource: "BrandMark", withExtension: "png"),
           let img = NSImage(contentsOf: url) {
            img.size = NSSize(width: 18, height: 18)
            return img
        }
        return nil
    }

    private func setupFloatingPanel() {
        let screen = NSScreen.main ?? NSScreen.screens.first
        let visible = screen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let width: CGFloat = 596
        let height: CGFloat = 86
        let origin = NSPoint(
            x: visible.midX - width / 2,
            y: visible.minY + 18
        )
        let rect = NSRect(origin: origin, size: NSSize(width: width, height: height))
        let panel = FloatingBarPanel(contentRect: rect)

        let contentView = FloatingCompanionView(
            vm: vm,
            openSettings: { [weak self] in self?.openSettingsWindow() },
            openHistory: { [weak self] in self?.openHistoryWindow() },
            onHeightChange: { [weak self] newHeight in
                self?.resizeFloatingPanel(toHeight: newHeight)
            }
        )
        let hostView = NSHostingView(rootView: contentView)
        hostView.frame = NSRect(origin: .zero, size: rect.size)
        hostView.autoresizingMask = [.width, .height]
        hostView.wantsLayer = true
        hostView.layer?.backgroundColor = NSColor.clear.cgColor
        panel.contentView = hostView
        panel.setFrame(rect, display: true)
        panel.orderFrontRegardless()
        self.floatingPanel = panel
    }

    private func resizeFloatingPanel(toHeight targetHeight: CGFloat) {
        guard let panel = floatingPanel else { return }
        let clamped = max(82, min(680, ceil(targetHeight)))
        var frame = panel.frame
        let widthChanged = abs(frame.size.width - 596) > 1
        guard widthChanged || abs(frame.size.height - clamped) > 1 else { return }
        // Keep bottom edge anchored so drawers & reply cards grow upward
        frame.size.width = 596
        frame.size.height = clamped
        panel.setFrame(frame, display: true, animate: false)
    }

    func showFloatingPanel(focus: Bool = false) {
        guard !siadaDockActive else { return }
        guard let panel = floatingPanel else { return }
        panel.orderFrontRegardless()
        if focus {
            panel.makeKey()
        }
    }

    func toggleFloatingPanel(focus: Bool = false) {
        guard let panel = floatingPanel else { return }
        if panel.isVisible {
            panel.orderOut(nil)
        } else {
            showFloatingPanel(focus: focus)
        }
    }

    func openSettingsWindow() {
        let workspace = NSWorkspace.shared
        let desktopIDs = ["ai.siada.desktop", "ai.siada.desktop.dev"]
        func acceptsSettingsURL(_ url: URL) -> Bool {
            let types = Bundle(url: url)?.object(forInfoDictionaryKey: "CFBundleURLTypes") as? [[String: Any]] ?? []
            return types.contains { ($0["CFBundleURLSchemes"] as? [String])?.contains("siada-desktop-settings") == true }
        }
        let running = workspace.runningApplications.filter { desktopIDs.contains($0.bundleIdentifier ?? "") }
        let configured = ProcessInfo.processInfo.environment["SIADA_VOICE_DESKTOP_APP"].map { URL(fileURLWithPath: $0) }
        let candidates = [configured, running.first(where: \.isActive)?.bundleURL].compactMap { $0 } +
            running.compactMap(\.bundleURL) + desktopIDs.compactMap { workspace.urlForApplication(withBundleIdentifier: $0) }
        if let desktop = candidates.first(where: acceptsSettingsURL),
           let url = URL(string: "siada-desktop-settings://voice") {
            settingsWindow?.orderOut(nil)
            workspace.open([url], withApplicationAt: desktop, configuration: NSWorkspace.OpenConfiguration()) { _, error in
                if let error { NSLog("Unable to open Siada settings: \(error.localizedDescription)") }
            }
            return
        }
        // The separately distributed Voice app can still be used without Siada installed.
        if let win = settingsWindow {
            win.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            Task { await vm.refreshSiadaModelStatus() }
            return
        }
        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 680, height: 500),
            styleMask: [.titled, .closable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        win.title = "Siada Settings"
        win.isReleasedWhenClosed = false
        win.center()
        win.contentView = NSHostingView(rootView: SettingsWindowView(vm: vm))
        win.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        self.settingsWindow = win
        settingsRefreshTimer = Timer.scheduledTimer(withTimeInterval: 3.0, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self, self.settingsWindow?.isVisible == true else { return }
                await self.vm.refreshSiadaModelStatus()
            }
        }
    }

    func openHistoryWindow() {
        if let win = historyWindow {
            win.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            return
        }
        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 540, height: 480),
            styleMask: [.titled, .closable, .resizable],
            backing: .buffered,
            defer: false
        )
        win.title = "Siada Task History"
        win.isReleasedWhenClosed = false
        win.center()
        win.contentView = NSHostingView(rootView: HistoryWindowView(vm: vm))
        win.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        self.historyWindow = win
    }

    @objc private func menuToggleBar() { toggleFloatingPanel(focus: true) }
    @objc private func menuToggleLive() { vm.toggleLive() }
    @objc private func menuToggleDraw() { vm.overlay.toggleDrawMode() }
    @objc private func menuOpenSettings() { openSettingsWindow() }
    @objc private func menuOpenHistory() { openHistoryWindow() }
    @objc private func menuQuit() { NSApp.terminate(nil) }
}

@main
struct MiniSkydiveEntrypoint {
    static func main() {
        let app = NSApplication.shared
        let delegate = MiniSkydiveAppDelegate()
        app.delegate = delegate
        app.run()
    }
}
