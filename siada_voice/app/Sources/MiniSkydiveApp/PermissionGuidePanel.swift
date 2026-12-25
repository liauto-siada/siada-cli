// Helper-owned floating drag guide that accompanies macOS System Settings
// so users can drag the embedded Siada Voice.app directly into Privacy lists
// without navigating inside Siada.app/Contents/Helpers/.
import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

enum SiadaPermissionKind {
    case screenRecording
    case accessibility

    var displayName: String {
        switch self {
        case .screenRecording: return "录屏与系统录音"
        case .accessibility: return "辅助功能"
        }
    }

    var settingsAnchor: String {
        switch self {
        case .screenRecording: return "Privacy_ScreenCapture"
        case .accessibility: return "Privacy_Accessibility"
        }
    }

    func isGranted() -> Bool {
        switch self {
        case .screenRecording: return CGPreflightScreenCaptureAccess()
        case .accessibility: return AXIsProcessTrusted()
        }
    }
}

private struct GuideWindowInfo {
    let id: CGWindowID
    let frame: CGRect
}

private enum GuidePlacement {
    static func target(in windows: [GuideWindowInfo], pinned: CGWindowID?) -> GuideWindowInfo? {
        if let pinned { return windows.first { $0.id == pinned } }
        return windows.max { $0.frame.width * $0.frame.height < $1.frame.width * $1.frame.height }
    }

    static func needsOrdering(guide: CGWindowID, above target: CGWindowID, frontToBack: [CGWindowID]) -> Bool {
        guard let targetIndex = frontToBack.firstIndex(of: target) else { return false }
        guard let guideIndex = frontToBack.firstIndex(of: guide) else { return true }
        return guideIndex + 1 != targetIndex
    }

    static func frame(settings: CGRect?, visible: CGRect, size: CGSize) -> CGRect {
        let available = visible.insetBy(dx: 12, dy: 12)
        let width = min(size.width, available.width)
        let height = min(size.height, available.height)
        let x = min(max((settings?.midX ?? visible.midX) - width / 2, available.minX), available.maxX - width)
        guard let settings else {
            return CGRect(x: x, y: available.minY, width: width, height: height)
        }
        let gap: CGFloat = 6
        let y = min(max(settings.midY - height / 2, available.minY), available.maxY - height)
        let origins = [
            CGPoint(x: x, y: settings.minY - gap - height),
            CGPoint(x: x, y: settings.maxY + gap),
            CGPoint(x: settings.maxX + gap, y: y),
            CGPoint(x: settings.minX - gap - width, y: y),
        ]
        let panelSize = CGSize(width: width, height: height)
        for origin in origins {
            let candidate = CGRect(origin: origin, size: panelSize)
            if available.contains(candidate) { return candidate }
        }
        return CGRect(
            x: x,
            y: min(max(settings.maxY + gap, available.minY), available.maxY - height),
            width: width,
            height: height
        )
    }
}

@MainActor
private final class SettingsWindowFollower: NSObject {
    let windowID: CGWindowID
    private(set) var isDragging = false
    private let align: () -> Void
    private var link: CADisplayLink?
    private var monitor: Any?

    init(windowID: CGWindowID, panel: NSPanel, align: @escaping () -> Void) {
        self.windowID = windowID
        self.align = align
        super.init()
        let link = panel.displayLink(target: self, selector: #selector(displayFrame))
        link.isPaused = true
        link.add(to: .main, forMode: .common)
        self.link = link
        monitor = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDragged, .leftMouseUp]) { [weak self] event in
            self?.receive(event.type, windowNumber: event.windowNumber)
        }
    }

    func receive(_ type: NSEvent.EventType, windowNumber: Int) {
        guard let link else { return }
        if type == .leftMouseDragged && windowNumber == Int(windowID) {
            isDragging = true
            link.isPaused = false
        } else if type == .leftMouseUp {
            finishDrag()
        }
    }

    func finishDrag() {
        guard isDragging else { return }
        isDragging = false
        link?.isPaused = true
        align()
    }

    @objc func displayFrame() {
        guard let link, !link.isPaused else { return }
        link.isPaused = true
        align()
    }

    func invalidate() {
        if let monitor { NSEvent.removeMonitor(monitor) }
        monitor = nil
        link?.invalidate()
        link = nil
        isDragging = false
    }
}

@MainActor
final class PermissionGuideController: NSObject, NSWindowDelegate {
    private var panel: GuidePanel?
    private var timer: Timer?
    private var follower: SettingsWindowFollower?
    private var returnApplication: NSRunningApplication?
    private var activeKind: SiadaPermissionKind?
    private var onGranted: (() -> Void)?
    private var onRelaunch: (() -> Void)?
    private var instructionLabel: NSTextField?
    private var hintLabel: NSTextField?
    private var relaunchButton: NSButton?
    private var dragging = false
    private var hasSeenSettingsWindow = false
    private var openSettingsFailed = false

    func present(
        kind: SiadaPermissionKind,
        onGranted: @escaping () -> Void,
        onRelaunch: @escaping () -> Void
    ) {
        let previousApplication = NSWorkspace.shared.frontmostApplication
        dismiss(activatePrevious: false)

        if kind.isGranted() {
            onGranted()
            return
        }

        let targetApp = Self.resolveTargetApplication(for: kind)
        let appURL = targetApp.url
        let appName = appURL.lastPathComponent

        // Do NOT call `tccutil reset ScreenCapture`, `CGRequestScreenCaptureAccess()`, or
        // `AXIsProcessTrustedWithOptions(prompt: true)` here:
        // - macOS Screen Recording grants often require a process relaunch before
        //   `CGPreflightScreenCaptureAccess()` flips to true, so resetting TCC whenever
        //   preflight is false would wipe out a freshly granted entry if the guide reopens
        //   before relaunch.
        // - Stale ad-hoc TCC entries are reset only on actual binary CDHash upgrades during
        //   install/materialization.
        // - Avoiding prompt APIs matches DSH PermissionGuide so no system modal blocks Settings.
        self.activeKind = kind
        self.onGranted = onGranted
        self.onRelaunch = onRelaunch
        self.returnApplication = previousApplication?.bundleIdentifier == "com.apple.systempreferences" ? nil : previousApplication
        self.dragging = false
        self.hasSeenSettingsWindow = false
        self.openSettingsFailed = false

        let panel = GuidePanel(
            contentRect: NSRect(x: 0, y: 0, width: 620, height: 146),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.delegate = self
        panel.title = appName
        panel.isReleasedWhenClosed = false
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.level = .normal
        panel.isFloatingPanel = false
        panel.hidesOnDeactivate = false
        panel.becomesKeyOnlyIfNeeded = true
        panel.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
        panel.onDismiss = { [weak self] in self?.dismiss(activatePrevious: true) }

        let surface = NSVisualEffectView()
        surface.material = .popover
        surface.blendingMode = .behindWindow
        surface.state = .active
        surface.wantsLayer = true
        surface.layer?.cornerRadius = 18
        surface.layer?.borderWidth = 0.5
        surface.layer?.borderColor = NSColor.separatorColor.cgColor
        surface.layer?.masksToBounds = true
        surface.maskImage = GuideAppearance.materialMask()

        let backdrop = GuideBackdropView()
        panel.contentView = backdrop
        let inset = GuideBackdropView.inset
        surface.translatesAutoresizingMaskIntoConstraints = false
        backdrop.addSubview(surface)
        NSLayoutConstraint.activate([
            surface.leadingAnchor.constraint(equalTo: backdrop.leadingAnchor, constant: inset),
            surface.trailingAnchor.constraint(equalTo: backdrop.trailingAnchor, constant: -inset),
            surface.topAnchor.constraint(equalTo: backdrop.topAnchor, constant: inset),
            surface.bottomAnchor.constraint(equalTo: backdrop.bottomAnchor, constant: -inset),
        ])

        let gesture = NSImageView()
        gesture.image = NSImage(systemSymbolName: "hand.draw", accessibilityDescription: nil)?
            .withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: 25, weight: .semibold))
        gesture.contentTintColor = .systemBlue
        gesture.translatesAutoresizingMaskIntoConstraints = false

        let instruction = NSTextField(wrappingLabelWithString:
            "将 \(appName) 拖入系统设置中的列表以允许「\(kind.displayName)」"
        )
        instruction.font = .systemFont(ofSize: 14, weight: .medium)
        instruction.textColor = .labelColor
        instruction.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)

        let headingInset = NSView()
        headingInset.translatesAutoresizingMaskIntoConstraints = false
        let heading = NSStackView(views: [headingInset, gesture, instruction])
        heading.orientation = .horizontal
        heading.alignment = .centerY
        heading.spacing = 10

        let backButton = NSButton(
            image: NSImage(systemSymbolName: "chevron.left", accessibilityDescription: "返回") ?? NSImage(),
            target: self,
            action: #selector(handleBack)
        )
        backButton.bezelStyle = .circular
        backButton.toolTip = "关闭引导并返回"
        backButton.translatesAutoresizingMaskIntoConstraints = false

        let dragCard = DraggableAppCard(
            appURL: appURL,
            dragBegan: { [weak self, weak panel] in
                guard let self, let panel, self.panel === panel else { return }
                self.dragging = true
                panel.orderOut(nil)
            },
            dragEnded: { [weak self, weak panel] operation in
                guard let self, let panel, self.panel === panel else { return }
                self.dragging = false
                if kind == .screenRecording && !operation.isEmpty && !kind.isGranted() {
                    // Screen Recording often requires restarting the app after toggling or dropping.
                    self.hintLabel?.stringValue = "已拖入列表：若系统提示“退出并重新打开”请点击确认，或直接点右侧“重启生效”。"
                    self.relaunchButton?.isHidden = false
                }
                self.pollAndAlign()
            }
        )
        panel.initialFirstResponder = dragCard

        let relaunch = NSButton(title: "重启生效", target: self, action: #selector(handleRelaunch))
        relaunch.bezelStyle = .rounded
        relaunch.controlSize = .regular
        relaunch.isHidden = (kind != .screenRecording)
        relaunch.translatesAutoresizingMaskIntoConstraints = false
        self.relaunchButton = relaunch

        let row = NSStackView(views: [backButton, dragCard, relaunch])
        row.orientation = .horizontal
        row.alignment = .centerY
        row.spacing = 10

        let hint = NSTextField(wrappingLabelWithString:
            kind == .screenRecording
                ? "拖入后若系统弹出“退出并重新打开”请点击确认，或直接点右侧“重启生效”。"
                : "拖入后打开右侧开关即可生效，授权成功后此浮条将自动关闭。"
        )
        hint.font = .systemFont(ofSize: 11.5)
        hint.textColor = .secondaryLabelColor
        hint.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)

        let content = NSStackView(views: [heading, row, hint])
        content.orientation = .vertical
        content.alignment = .leading
        content.spacing = 8
        content.translatesAutoresizingMaskIntoConstraints = false
        surface.addSubview(content)

        NSLayoutConstraint.activate([
            content.leadingAnchor.constraint(equalTo: surface.leadingAnchor, constant: 16),
            content.trailingAnchor.constraint(equalTo: surface.trailingAnchor, constant: -16),
            content.topAnchor.constraint(equalTo: surface.topAnchor, constant: 14),
            content.bottomAnchor.constraint(lessThanOrEqualTo: surface.bottomAnchor, constant: -14),
            heading.widthAnchor.constraint(equalTo: content.widthAnchor),
            row.widthAnchor.constraint(equalTo: content.widthAnchor),
            hint.widthAnchor.constraint(equalTo: content.widthAnchor),
            headingInset.widthAnchor.constraint(equalToConstant: 36),
            gesture.widthAnchor.constraint(equalToConstant: 26),
            gesture.heightAnchor.constraint(equalToConstant: 28),
            backButton.widthAnchor.constraint(equalToConstant: 28),
            backButton.heightAnchor.constraint(equalToConstant: 28),
            dragCard.heightAnchor.constraint(equalToConstant: 44),
        ])

        self.panel = panel
        self.instructionLabel = instruction
        self.hintLabel = hint

        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(kind.settingsAnchor)") {
            if !NSWorkspace.shared.open(url) {
                openSettingsFailed = true
                hint.stringValue = "请手动打开：系统设置 → 隐私与安全性 → \(kind.displayName)，然后将 \(appName) 拖入列表。"
            }
        } else {
            openSettingsFailed = true
        }

        pollAndAlign()
        guard self.panel === panel else { return }

        let timer = Timer(timeInterval: 0.4, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.pollAndAlign() }
        }
        self.timer = timer
        RunLoop.main.add(timer, forMode: .common)
    }

    func dismiss(activatePrevious: Bool = false) {
        timer?.invalidate()
        timer = nil
        follower?.invalidate()
        follower = nil
        let previous = returnApplication
        returnApplication = nil
        let window = panel
        panel = nil
        activeKind = nil
        onGranted = nil
        onRelaunch = nil
        instructionLabel = nil
        hintLabel = nil
        relaunchButton = nil
        dragging = false
        hasSeenSettingsWindow = false
        openSettingsFailed = false
        window?.close()
        if activatePrevious, let previous, !previous.isTerminated {
            _ = previous.activate(options: [])
        }
    }

    func windowWillClose(_ notification: Notification) {
        guard let window = notification.object as? NSWindow, window === panel else { return }
        dismiss(activatePrevious: false)
    }

    @objc private func handleBack() {
        dismiss(activatePrevious: true)
    }

    @objc private func handleRelaunch() {
        let relaunch = onRelaunch
        dismiss(activatePrevious: false)
        relaunch?()
    }

    private func pollAndAlign() {
        guard let panel, let kind = activeKind, !dragging else { return }
        if kind.isGranted() {
            let callback = onGranted
            dismiss(activatePrevious: false)
            callback?()
            return
        }
        updatePosition(panel)
    }

    private func updatePosition(_ panel: NSPanel) {
        guard !dragging, let primary = NSScreen.screens.first else { return }
        let snapshot = Self.settingsWindows(primaryHeight: primary.frame.height)
        let target = GuidePlacement.target(in: snapshot.targets, pinned: follower?.windowID)
        if let target {
            hasSeenSettingsWindow = true
            if follower == nil {
                let id = target.id
                follower = SettingsWindowFollower(windowID: id, panel: panel) { [weak self] in
                    self?.alignToWindow(id)
                }
            }
        } else if hasSeenSettingsWindow {
            // User closed System Settings.
            dismiss(activatePrevious: false)
            return
        } else if !openSettingsFailed {
            // Waiting briefly for System Settings window to appear; show at bottom edge as fallback.
            position(panel, settings: nil, primary: primary)
            if !panel.isVisible { panel.orderFrontRegardless() }
            return
        }

        if let follower, follower.isDragging {
            if NSEvent.pressedMouseButtons & 1 == 0 {
                follower.finishDrag()
            }
        } else {
            position(panel, settings: target?.frame, primary: primary)
        }

        if let target {
            if GuidePlacement.needsOrdering(
                guide: CGWindowID(panel.windowNumber),
                above: target.id,
                frontToBack: snapshot.order
            ) {
                panel.order(.above, relativeTo: Int(target.id))
            }
        } else if !panel.isVisible {
            panel.orderFrontRegardless()
        }
    }

    private func alignToWindow(_ id: CGWindowID) {
        guard !dragging, let panel, let primary = NSScreen.screens.first,
              let rows = CGWindowListCopyWindowInfo(.optionIncludingWindow, id) as? [[String: Any]],
              let row = rows.first,
              let frame = Self.settingsFrame(row, primaryHeight: primary.frame.height) else { return }
        position(panel, settings: frame, primary: primary)
    }

    private func position(_ panel: NSPanel, settings: CGRect?, primary: NSScreen) {
        let screen = NSScreen.screens.max { left, right in
            let target = settings ?? primary.frame
            let a = left.frame.intersection(target)
            let b = right.frame.intersection(target)
            return (a.isNull ? 0 : a.width * a.height) < (b.isNull ? 0 : b.width * b.height)
        } ?? primary
        let padding = 2 * GuideBackdropView.inset
        let width = min(620, max(400, (settings?.width ?? screen.visibleFrame.width) - 40), screen.visibleFrame.width - 24 - padding)
        instructionLabel?.preferredMaxLayoutWidth = width - 110
        hintLabel?.preferredMaxLayoutWidth = width - 32
        let headingHeight = max(28, instructionLabel?.fittingSize.height ?? 28)
        let hintHeight = max(16, hintLabel?.fittingSize.height ?? 16)
        let height = max(142, ceil(headingHeight + 8 + 44 + 8 + hintHeight + 28))
        let frame = GuidePlacement.frame(
            settings: settings,
            visible: screen.visibleFrame,
            size: CGSize(width: width + padding, height: height + padding)
        )
        if panel.frame.size != frame.size {
            panel.setFrame(frame, display: true)
        } else if panel.frame.origin != frame.origin {
            panel.setFrameOrigin(frame.origin)
        }
    }

    private static func settingsWindows(primaryHeight: CGFloat) -> (targets: [GuideWindowInfo], order: [CGWindowID]) {
        guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.systempreferences").first,
              let windows = CGWindowListCopyWindowInfo(.optionOnScreenOnly, kCGNullWindowID) as? [[String: Any]] else {
            return ([], [])
        }
        let order = windows.compactMap { window -> CGWindowID? in
            guard (window[kCGWindowLayer as String] as? NSNumber)?.intValue == 0 else { return nil }
            return (window[kCGWindowNumber as String] as? NSNumber)?.uint32Value
        }
        let targets = windows.compactMap { window -> GuideWindowInfo? in
            guard (window[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == app.processIdentifier,
                  (window[kCGWindowLayer as String] as? NSNumber)?.intValue == 0,
                  let id = window[kCGWindowNumber as String] as? NSNumber,
                  let frame = settingsFrame(window, primaryHeight: primaryHeight),
                  frame.width > 200, frame.height > 200 else { return nil }
            return GuideWindowInfo(id: id.uint32Value, frame: frame)
        }
        return (targets, order)
    }

    /// Nested applications inside another `.app` share their enclosing app's Screen Recording
    /// TCC identity on macOS. If somehow launched from inside `Siada.app/Contents/Helpers/`,
    /// guide the user to authorize the enclosing `.app`; normally we run standalone from
    /// `~/Library/Application Support/Siada/Siada Voice.app` with no `.app` ancestor.
    private static func resolveTargetApplication(for kind: SiadaPermissionKind) -> (url: URL, bundleId: String?) {
        let ownURL = Bundle.main.bundleURL.resolvingSymlinksInPath()
        let ownId = Bundle.main.bundleIdentifier
        guard kind == .screenRecording else { return (ownURL, ownId) }
        var outermostApp: URL?
        var cursor = ownURL.deletingLastPathComponent()
        while cursor.path != "/" {
            if cursor.pathExtension.lowercased() == "app" {
                outermostApp = cursor
            }
            cursor.deleteLastPathComponent()
        }
        if let enclosing = outermostApp {
            let enclosingId = Bundle(url: enclosing)?.bundleIdentifier
            return (enclosing, enclosingId ?? ownId)
        }
        return (ownURL, ownId)
    }

    private static func settingsFrame(_ window: [String: Any], primaryHeight: CGFloat) -> CGRect? {
        guard let bounds = window[kCGWindowBounds as String] as? [String: Any],
              let frame = CGRect(dictionaryRepresentation: bounds as CFDictionary) else { return nil }
        return CGRect(x: frame.minX, y: primaryHeight - frame.maxY, width: frame.width, height: frame.height)
    }
}

@MainActor
private enum GuideAppearance {
    static func materialMask() -> NSImage {
        let radius: CGFloat = 18
        let size = NSSize(width: radius * 2 + 1, height: radius * 2 + 1)
        let image = NSImage(size: size, flipped: false) { rect in
            NSColor.black.setFill()
            NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius).fill()
            return true
        }
        image.capInsets = NSEdgeInsets(top: radius, left: radius, bottom: radius, right: radius)
        image.resizingMode = .stretch
        return image
    }
}

@MainActor
private final class GuideBackdropView: NSView {
    static let inset: CGFloat = 12

    override func draw(_ dirtyRect: NSRect) {
        let face = NSBezierPath(roundedRect: bounds.insetBy(dx: Self.inset, dy: Self.inset), xRadius: 18, yRadius: 18)
        let outside = NSBezierPath(rect: bounds)
        outside.append(face)
        outside.windingRule = .evenOdd
        NSGraphicsContext.saveGraphicsState()
        defer { NSGraphicsContext.restoreGraphicsState() }
        outside.addClip()
        let shadow = NSShadow()
        shadow.shadowColor = NSColor.systemBlue.withAlphaComponent(0.75)
        shadow.shadowOffset = .zero
        shadow.shadowBlurRadius = 7
        shadow.set()
        NSColor.black.setFill()
        face.fill()
    }
}

@MainActor
private final class GuidePanel: NSPanel {
    var onDismiss: (() -> Void)?
    override var canBecomeKey: Bool { true }
    override func cancelOperation(_ sender: Any?) { onDismiss?() }
}

@MainActor
private final class DraggableAppCard: NSView, NSDraggingSource {
    private let appURL: URL
    private let dragBegan: () -> Void
    private let dragEnded: (NSDragOperation) -> Void
    private let icon: NSImage
    private var isHovered = false

    init(appURL: URL, dragBegan: @escaping () -> Void, dragEnded: @escaping (NSDragOperation) -> Void) {
        self.appURL = appURL
        self.dragBegan = dragBegan
        self.dragEnded = dragEnded
        self.icon = NSWorkspace.shared.icon(forFile: appURL.path)
        super.init(frame: .zero)
        translatesAutoresizingMaskIntoConstraints = false
        wantsLayer = true
        layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
        layer?.cornerRadius = 8
        layer?.borderWidth = 0.5
        layer?.borderColor = NSColor.separatorColor.cgColor

        let image = NSImageView(image: icon)
        let label = NSTextField(labelWithString: appURL.lastPathComponent)
        label.font = .systemFont(ofSize: 14, weight: .medium)
        let badge = NSTextField(labelWithString: "按住拖动")
        badge.font = .systemFont(ofSize: 11)
        badge.textColor = .secondaryLabelColor
        image.translatesAutoresizingMaskIntoConstraints = false
        label.translatesAutoresizingMaskIntoConstraints = false
        badge.translatesAutoresizingMaskIntoConstraints = false
        addSubview(image)
        addSubview(label)
        addSubview(badge)
        NSLayoutConstraint.activate([
            image.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 10),
            image.centerYAnchor.constraint(equalTo: centerYAnchor),
            image.widthAnchor.constraint(equalToConstant: 28),
            image.heightAnchor.constraint(equalToConstant: 28),
            label.leadingAnchor.constraint(equalTo: image.trailingAnchor, constant: 10),
            label.centerYAnchor.constraint(equalTo: centerYAnchor),
            badge.leadingAnchor.constraint(greaterThanOrEqualTo: label.trailingAnchor, constant: 8),
            badge.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -12),
            badge.centerYAnchor.constraint(equalTo: centerYAnchor),
        ])
        addTrackingArea(NSTrackingArea(
            rect: .zero,
            options: [.activeAlways, .inVisibleRect, .mouseEnteredAndExited],
            owner: self,
            userInfo: nil
        ))
        setAccessibilityElement(true)
        setAccessibilityRole(.button)
        setAccessibilityLabel(appURL.lastPathComponent)
        setAccessibilityHelp("拖动到系统设置权限列表，或右键在 Finder 中显示")

        let menu = NSMenu()
        let reveal = NSMenuItem(title: "在 Finder 中显示", action: #selector(showInFinder), keyEquivalent: "")
        reveal.target = self
        menu.addItem(reveal)
        self.menu = menu
    }

    required init?(coder: NSCoder) { return nil }
    override var acceptsFirstResponder: Bool { true }
    override var needsPanelToBecomeKey: Bool { true }
    override func hitTest(_ point: NSPoint) -> NSView? { super.hitTest(point) == nil ? nil : self }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func mouseEntered(with event: NSEvent) {
        isHovered = true
        updateColors()
        NSCursor.openHand.set()
    }

    override func mouseExited(with event: NSEvent) {
        isHovered = false
        updateColors()
        NSCursor.arrow.set()
    }

    override func resetCursorRects() { addCursorRect(bounds, cursor: .openHand) }
    override func viewDidMoveToWindow() { super.viewDidMoveToWindow(); updateColors() }
    override func viewDidChangeEffectiveAppearance() { super.viewDidChangeEffectiveAppearance(); updateColors() }

    private func updateColors() {
        effectiveAppearance.performAsCurrentDrawingAppearance {
            layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
            layer?.borderColor = (isHovered ? NSColor.systemBlue : NSColor.separatorColor).cgColor
            layer?.borderWidth = isHovered ? 2 : 0.5
        }
    }

    override func mouseDown(with event: NSEvent) {
        window?.makeFirstResponder(self)
    }

    override func mouseDragged(with event: NSEvent) {
        let item = NSDraggingItem(pasteboardWriter: appURL as NSURL)
        item.setDraggingFrame(NSRect(x: 10, y: 8, width: 28, height: 28), contents: icon)
        beginDraggingSession(with: [item], event: event, source: self)
    }

    override func accessibilityPerformPress() -> Bool {
        showInFinder()
        return true
    }

    override func keyDown(with event: NSEvent) {
        if event.keyCode == 36 || event.keyCode == 49 {
            showInFinder()
        } else {
            super.keyDown(with: event)
        }
    }

    func draggingSession(_ session: NSDraggingSession, willBeginAt screenPoint: NSPoint) {
        isHovered = false
        updateColors()
        dragBegan()
    }

    func draggingSession(_ session: NSDraggingSession, endedAt screenPoint: NSPoint, operation: NSDragOperation) {
        dragEnded(operation)
    }

    func draggingSession(_ session: NSDraggingSession, sourceOperationMaskFor context: NSDraggingContext) -> NSDragOperation {
        .copy
    }

    func ignoreModifierKeys(for session: NSDraggingSession) -> Bool { true }

    @objc private func showInFinder() {
        NSWorkspace.shared.activateFileViewerSelecting([appURL])
    }
}
