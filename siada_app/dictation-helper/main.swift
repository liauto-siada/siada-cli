import AppKit
import ApplicationServices
import CoreGraphics
import Dispatch
import Foundation

private let otherModifiers: CGEventFlags = [
    .maskCommand,
    .maskControl,
    .maskAlternate,
    .maskShift,
    .maskNumericPad,
]

private func emitLine(_ line: String) {
    print(line)
    fflush(stdout)
}

struct FnShortcut {
    enum Action {
        case pass, consume, down, up, wrongKey
    }

    private enum Press {
        case idle, passthrough, consumed
    }

    private var press = Press.idle

    mutating func handle(keyCode: Int64, flags: CGEventFlags) -> Action {
        guard keyCode == 63 || keyCode == 179 else {
            // Another modifier pressed while Fn is held turns this into a chord (e.g. Fn+Shift).
            if press == .consumed && !flags.intersection(otherModifiers).isEmpty {
                press = .passthrough
                return .wrongKey
            }
            return .pass
        }
        if flags.contains(.maskSecondaryFn) {
            if press == .consumed {
                if !flags.intersection(otherModifiers).isEmpty {
                    press = .passthrough
                    return .wrongKey
                }
                return .consume
            }
            guard press == .idle else { return .pass }
            if flags.intersection(otherModifiers).isEmpty {
                press = .consumed
                return .down
            }
            press = .passthrough
            return .pass
        }
        // The release follows the down event's decision even if modifiers changed.
        return reset() ? .up : .pass
    }

    mutating func handleKeyEvent(type: CGEventType, keyCode: Int64, flags: CGEventFlags) -> Action {
        guard keyCode == 63 || keyCode == 179 else {
            // Any non-Fn keyDown while Fn is held cancels the standalone Fn press (Typeless WRONG_KEY.DOWN).
            if type == .keyDown && press == .consumed {
                press = .passthrough
                return .wrongKey
            }
            return .pass
        }
        if type == .keyDown {
            if press == .consumed { return .consume }
            guard press == .idle else { return .pass }
            if flags.intersection(otherModifiers).isEmpty {
                press = .consumed
                return .down
            }
            press = .passthrough
            return .pass
        }
        if type == .keyUp {
            guard press == .consumed else { return .pass }
            // If secondaryFn is still active, swallow keyUp and wait for flagsChanged release.
            if flags.contains(.maskSecondaryFn) { return .consume }
            return reset() ? .up : .pass
        }
        return .pass
    }

    mutating func reset(alreadyHeld: Bool = false) -> Bool {
        let wasConsumed = press == .consumed
        press = alreadyHeld ? .passthrough : .idle
        return wasConsumed
    }
}

private func watchOwnerExit(_ ownerPid: pid_t) -> DispatchSourceProcess? {
    guard ownerPid > 1 else { return nil }
    let source = DispatchSource.makeProcessSource(
        identifier: ownerPid,
        eventMask: .exit,
        queue: DispatchQueue.global(qos: .utility)
    )
    source.setEventHandler {
        exit(EXIT_SUCCESS)
    }
    source.resume()
    if kill(ownerPid, 0) != 0 && errno == ESRCH {
        exit(EXIT_SUCCESS)
    }
    return source
}

private func resolveDockPids() -> Set<pid_t> {
    Set(
        NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.dock")
            .map { $0.processIdentifier }
    )
}

private func visibleDockRectsJSON(dockPids: Set<pid_t>) -> String {
    guard !dockPids.isEmpty,
          let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] else {
        return "[]"
    }
    let dockLayer = Int(CGWindowLevelForKey(.dockWindow))
    var rects: [[String: Int]] = []
    for window in list {
        guard let pid = window[kCGWindowOwnerPID as String] as? pid_t,
              dockPids.contains(pid),
              let layer = window[kCGWindowLayer as String] as? Int,
              layer == dockLayer,
              let boundsDict = window[kCGWindowBounds as String] as? [String: Any],
              let x = (boundsDict["X"] as? NSNumber)?.doubleValue,
              let y = (boundsDict["Y"] as? NSNumber)?.doubleValue,
              let width = (boundsDict["Width"] as? NSNumber)?.doubleValue,
              let height = (boundsDict["Height"] as? NSNumber)?.doubleValue,
              width > 20, height > 20 else {
            continue
        }
        rects.append([
            "x": Int(round(x)),
            "y": Int(round(y)),
            "width": Int(round(width)),
            "height": Int(round(height)),
        ])
    }
    guard let data = try? JSONSerialization.data(withJSONObject: rects),
          let json = String(data: data, encoding: .utf8) else {
        return "[]"
    }
    return json
}

final class FnEventTap {
    private static let eventMask: CGEventMask = (CGEventMask(1) << CGEventType.keyDown.rawValue)
        | (CGEventMask(1) << CGEventType.keyUp.rawValue)
        | (CGEventMask(1) << CGEventType.flagsChanged.rawValue)

    private var shortcut = FnShortcut()
    private let notify: (String) -> Void
    private var hidPort: CFMachPort?
    private var sessionPort: CFMachPort?

    init(notify: @escaping (String) -> Void) {
        self.notify = notify
    }

    private func createTap(at location: CGEventTapLocation) -> CFMachPort? {
        guard let tap = CGEvent.tapCreate(
            tap: location,
            place: .headInsertEventTap,
            options: .defaultTap,
            eventsOfInterest: Self.eventMask,
            callback: { _, type, event, context in
                guard let context else { return Unmanaged.passUnretained(event) }
                let monitor = Unmanaged<FnEventTap>.fromOpaque(context).takeUnretainedValue()
                return monitor.handle(type: type, event: event)
            },
            userInfo: Unmanaged.passUnretained(self).toOpaque()
        ), let source = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, tap, 0) else {
            return nil
        }
        CFRunLoopAddSource(CFRunLoopGetCurrent(), source, .commonModes)
        CGEvent.tapEnable(tap: tap, enable: true)
        return tap
    }

    func install() -> Bool {
        // Preflight without prompting so startup does not trigger a macOS TCC dialog before first invocation.
        guard CGPreflightPostEventAccess() else {
            if let hidPort {
                CFMachPortInvalidate(hidPort)
                self.hidPort = nil
            }
            if let sessionPort {
                CFMachPortInvalidate(sessionPort)
                self.sessionPort = nil
            }
            if shortcut.reset() { notify("up") }
            return false
        }
        if let hidPort {
            if CFMachPortIsValid(hidPort), CGEvent.tapIsEnabled(tap: hidPort) {
                if sessionPort == nil || !CFMachPortIsValid(sessionPort!) || !CGEvent.tapIsEnabled(tap: sessionPort!) {
                    if let old = sessionPort { CFMachPortInvalidate(old) }
                    sessionPort = createTap(at: .cgSessionEventTap)
                }
                return true
            }
            CFMachPortInvalidate(hidPort)
            self.hidPort = nil
        }
        if let sessionPort {
            CFMachPortInvalidate(sessionPort)
            self.sessionPort = nil
        }
        if shortcut.reset() { notify("up") }
        guard let tap = createTap(at: .cghidEventTap) else {
            return false
        }
        hidPort = tap
        // Also tap the session layer (matching Typeless's dual-tap setup) to catch
        // software-remapped or session-synthesized Fn/Globe events.
        sessionPort = createTap(at: .cgSessionEventTap)
        // Ignore the release of a key that was already held when the tap was installed.
        _ = shortcut.reset(alreadyHeld: CGEventSource.keyState(.hidSystemState, key: 63)
            || CGEventSource.keyState(.hidSystemState, key: 179))
        return true
    }

    deinit {
        if let hidPort { CFMachPortInvalidate(hidPort) }
        if let sessionPort { CFMachPortInvalidate(sessionPort) }
    }

    func handle(type: CGEventType, event: CGEvent) -> Unmanaged<CGEvent>? {
        switch type {
        case .flagsChanged:
            switch shortcut.handle(keyCode: event.getIntegerValueField(.keyboardEventKeycode), flags: event.flags) {
            case .pass: break
            case .consume: return nil
            case .down:
                notify("down")
                return nil
            case .up:
                notify("up")
                return nil
            case .wrongKey:
                notify("wrong-key")
                break
            }
        case .keyDown, .keyUp:
            switch shortcut.handleKeyEvent(type: type, keyCode: event.getIntegerValueField(.keyboardEventKeycode), flags: event.flags) {
            case .pass: break
            case .consume: return nil
            case .down:
                notify("down")
                return nil
            case .up:
                notify("up")
                return nil
            case .wrongKey:
                notify("wrong-key")
                break
            }
        case .tapDisabledByTimeout:
            if !CGEventSource.flagsState(.hidSystemState).contains(.maskSecondaryFn), shortcut.reset() {
                notify("up")
            }
            if let hidPort { CGEvent.tapEnable(tap: hidPort, enable: true) }
            if let sessionPort { CGEvent.tapEnable(tap: sessionPort, enable: true) }
        case .tapDisabledByUserInput:
            if shortcut.reset() { notify("up") }
        default:
            break
        }
        return Unmanaged.passUnretained(event)
    }
}

private func watchDock(parent: pid_t, notify: (String) -> Void) {
    var dockPids = resolveDockPids()
    var lastDockJSON = visibleDockRectsJSON(dockPids: dockPids)
    notify("dock-rects \(lastDockJSON)")
    var pidRefreshTicks = 0
    while getppid() == parent {
        Thread.sleep(forTimeInterval: 0.05)
        pidRefreshTicks += 1
        if dockPids.isEmpty || pidRefreshTicks >= 100 {
            pidRefreshTicks = 0
            dockPids = resolveDockPids()
        }
        let nextDockJSON = visibleDockRectsJSON(dockPids: dockPids)
        if nextDockJSON != lastDockJSON {
            lastDockJSON = nextDockJSON
            notify("dock-rects \(nextDockJSON)")
        }
    }
}

private func runWatchFn(ownerPid: pid_t) {
    let parent = getppid()
    let ownerWatcher = watchOwnerExit(ownerPid)
    defer { ownerWatcher?.cancel() }

    let output = DispatchQueue(label: "ai.siada.dictation.helper.output")
    let notify: @Sendable (String) -> Void = { line in
        output.async { emitLine(line) }
    }
    Thread.detachNewThread { watchDock(parent: parent, notify: notify) }

    let monitor = FnEventTap(notify: notify)
    var tapActive: Bool?
    while getppid() == parent {
        if monitor.install() {
            if tapActive != true {
                notify("fn-tap-ready")
                tapActive = true
            }
            CFRunLoopRunInMode(.defaultMode, 1, false)
        } else {
            if tapActive != false {
                notify("fn-tap-unavailable")
                tapActive = false
            }
            // Retry the tap after a grant without observing keys while it is unavailable.
            Thread.sleep(forTimeInterval: 0.5)
        }
    }
}

private func runCheckAccessibility(request: Bool) {
    let ready = request
        ? (CGPreflightPostEventAccess() || CGRequestPostEventAccess())
        : CGPreflightPostEventAccess()
    emitLine(ready ? "ready" : "permission")
}

private enum FocusTarget {
    case element(AXUIElement, pid: pid_t?, frontPid: pid_t?)
    case appFallback(pid_t?)
    case nonEditable
}

private func axElementPid(_ element: AXUIElement) -> pid_t? {
    var pid: pid_t = 0
    return AXUIElementGetPid(element, &pid) == .success ? pid : nil
}

func hasReportedInsertionPoint(line: CFTypeRef?, selection: CFTypeRef?) -> Bool {
    guard let line = line as? NSNumber, line.intValue >= 0,
          let selection, CFGetTypeID(selection) == AXValueGetTypeID() else { return false }
    var range = CFRange()
    return AXValueGetValue(selection as! AXValue, .cfRange, &range) && range.location >= 0
}

func keyboardInputSurface(_ focused: AXUIElement, role: String, frontBundleID: String?,
                          editableAncestor: AXUIElement?) -> AXUIElement? {
    // Chromium may report either the contenteditable root or one of its text leaves.
    if let editableAncestor { return editableAncestor }
    // A terminal's AX value represents its screen buffer and can be read-only even while it accepts keys.
    let terminals = ["com.googlecode.iterm2", "com.apple.Terminal", "com.mitchellh.ghostty",
                     "com.github.wez.wezterm", "dev.warp.Warp-Stable"]
    guard let frontBundleID, terminals.contains(frontBundleID), role == "AXTextArea" || role == "AXTerminal" else {
        return nil
    }
    return focused
}

private func elementAttribute(_ element: AXUIElement, _ name: String) -> AXUIElement? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success,
          let value, CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
    return (value as! AXUIElement)
}

private func currentFocusTarget() -> FocusTarget {
    let frontApp = NSWorkspace.shared.frontmostApplication
    let frontPid = frontApp?.processIdentifier
    let systemWide = AXUIElementCreateSystemWide()
    var focusedObj: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(systemWide, kAXFocusedUIElementAttribute as CFString, &focusedObj)
    let element: AXUIElement
    if err == .success, let focusedObj, CFGetTypeID(focusedObj) == AXUIElementGetTypeID() {
        element = focusedObj as! AXUIElement
    } else if let frontPid, let focused = elementAttribute(AXUIElementCreateApplication(frontPid), "AXFocusedUIElement") {
        element = focused
    } else {
        return err == .cannotComplete ? .appFallback(frontPid) : .nonEditable
    }
    let elementPid = axElementPid(element)

    var enabled: CFTypeRef?
    if AXUIElementCopyAttributeValue(element, kAXEnabledAttribute as CFString, &enabled) == .success,
       enabled as? Bool == false {
        return .nonEditable
    }

    var roleObj: CFTypeRef?
    let role = (AXUIElementCopyAttributeValue(element, kAXRoleAttribute as CFString, &roleObj) == .success)
        ? (roleObj as? String ?? "")
        : ""

    if let surface = keyboardInputSurface(element, role: role,
                                          frontBundleID: elementPid == frontPid ? frontApp?.bundleIdentifier : nil,
                                          editableAncestor: elementAttribute(element, "AXEditableAncestor")) {
        return .element(surface, pid: elementPid, frontPid: frontPid)
    }
    var editable: CFTypeRef?
    if AXUIElementCopyAttributeValue(element, "AXEditable" as CFString, &editable) == .success,
       let editable = editable as? Bool {
        return editable ? .element(element, pid: elementPid, frontPid: frontPid) : .nonEditable
    }
    let editableRoles: Set<String> = [
        kAXTextFieldRole as String,
        kAXTextAreaRole as String,
        kAXComboBoxRole as String,
        "AXSearchField",
    ]
    if editableRoles.contains(role) {
        return .element(element, pid: elementPid, frontPid: frontPid)
    }

    var isSettable = DarwinBoolean(false)
    if AXUIElementIsAttributeSettable(element, kAXSelectedTextAttribute as CFString, &isSettable) == .success,
       isSettable.boolValue {
        return .element(element, pid: elementPid, frontPid: frontPid)
    }
    var selectedRange: CFTypeRef?
    if AXUIElementCopyAttributeValue(element, kAXSelectedTextRangeAttribute as CFString, &selectedRange) == .success {
        if AXUIElementIsAttributeSettable(element, kAXValueAttribute as CFString, &isSettable) == .success,
           isSettable.boolValue {
            return .element(element, pid: elementPid, frontPid: frontPid)
        }
        // Some rich-text editors expose their insertion point but do not allow AX value replacement.
        var line: CFTypeRef?
        if AXUIElementCopyAttributeValue(element, kAXInsertionPointLineNumberAttribute as CFString, &line) == .success,
           hasReportedInsertionPoint(line: line, selection: selectedRange) {
            return .element(element, pid: elementPid, frontPid: frontPid)
        }
    }

    return .nonEditable
}

private func isSameFocusTarget(_ initial: FocusTarget, _ current: FocusTarget) -> Bool {
    switch (initial, current) {
    case (.nonEditable, _), (_, .nonEditable):
        return false
    case let (.element(lhs, lhsPid, _), .element(rhs, rhsPid, _)):
        if CFEqual(lhs, rhs) { return true }
        // Rich-text / WebView editors (e.g. NotchNotes, ProseMirror) can recreate AX nodes while typing;
        // keep streaming as long as the focused editable element remains in the same process.
        if let lhsPid, let rhsPid {
            return lhsPid == rhsPid
        }
        return false
    case let (.element(_, lhsPid, lhsFrontPid), .appFallback(rhsFrontPid)):
        // Tolerate transient AX lookup failures during live typing if the owning or frontmost app has not changed.
        guard let rhsFrontPid else { return false }
        return rhsFrontPid == lhsPid || rhsFrontPid == lhsFrontPid
    case (.appFallback, _):
        return false
    }
}

private func runPaste() {
    guard CGPreflightPostEventAccess() else {
        emitLine("permission")
        return
    }

    let data = FileHandle.standardInput.readDataToEndOfFile()
    guard let text = String(data: data, encoding: .utf8), !text.isEmpty,
          let down = CGEvent(keyboardEventSource: nil, virtualKey: 9, keyDown: true),
          let up = CGEvent(keyboardEventSource: nil, virtualKey: 9, keyDown: false) else {
        emitLine("unavailable")
        return
    }

    let target = currentFocusTarget()
    guard case .element = target else {
        emitLine("no-cursor")
        return
    }

    let board = NSPasteboard.general
    let originalChangeCount = board.changeCount
    let originalItems = (board.pasteboardItems ?? []).map { item in
        item.types.compactMap { type in item.data(forType: type).map { (type, $0) } }
    }
    guard isSameFocusTarget(target, currentFocusTarget()) else {
        emitLine("no-cursor")
        return
    }
    guard board.changeCount == originalChangeCount else {
        emitLine("unavailable")
        return
    }

    let payload = NSPasteboardItem()
    payload.setString(text, forType: .string)
    payload.setData(Data(), forType: NSPasteboard.PasteboardType("org.nspasteboard.TransientType"))
    emitLine("committing")

    board.clearContents()
    let written = board.writeObjects([payload])
    let temporaryChangeCount = board.changeCount

    if written {
        // Post via HID tap so non-activating accessory panels (e.g. NotchNotes, Spotlight)
        // that hold keyboard focus without being frontmostApplication still receive Cmd+V.
        down.flags = .maskCommand
        up.flags = .maskCommand
        down.post(tap: .cghidEventTap)
        up.post(tap: .cghidEventTap)
        Thread.sleep(forTimeInterval: 0.35)
    }

    // Keep any clipboard change made by another application during the paste window.
    if board.changeCount == temporaryChangeCount {
        let restored = originalItems.compactMap { values -> NSPasteboardItem? in
            guard !values.isEmpty else { return nil }
            let item = NSPasteboardItem()
            for (type, value) in values {
                item.setData(value, forType: type)
            }
            return item
        }
        board.clearContents()
        if !restored.isEmpty {
            board.writeObjects(restored)
        }
    }
    emitLine(written ? "sent" : "unavailable")
}

private func postUnicodeText(_ text: String) {
    let parts = text.replacingOccurrences(of: "\r\n", with: "\n").split(separator: "\n", omittingEmptySubsequences: false)
    for (idx, part) in parts.enumerated() {
        let utf16 = Array(part.utf16)
        var offset = 0
        while offset < utf16.count {
            let end = min(offset + 16, utf16.count)
            var slice = Array(utf16[offset..<end])
            if let down = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: true),
               let up = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: false) {
                down.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: &slice)
                up.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: &slice)
                down.post(tap: .cghidEventTap)
                up.post(tap: .cghidEventTap)
                Thread.sleep(forTimeInterval: 0.003)
            }
            offset = end
        }
        if idx + 1 < parts.count,
           let down = CGEvent(keyboardEventSource: nil, virtualKey: 36, keyDown: true),
           let up = CGEvent(keyboardEventSource: nil, virtualKey: 36, keyDown: false) {
            down.post(tap: .cghidEventTap)
            up.post(tap: .cghidEventTap)
            Thread.sleep(forTimeInterval: 0.004)
        }
    }
}

private func postBackspaces(_ count: Int) {
    guard count > 0 else { return }
    for _ in 0..<count {
        if let down = CGEvent(keyboardEventSource: nil, virtualKey: 51, keyDown: true),
           let up = CGEvent(keyboardEventSource: nil, virtualKey: 51, keyDown: false) {
            down.post(tap: .cghidEventTap)
            up.post(tap: .cghidEventTap)
            Thread.sleep(forTimeInterval: 0.002)
        }
    }
}

private struct TypeStreamOp: Decodable {
    let delete: Int?
    let insert: String?
}

private func initialTypingTarget() -> FocusTarget {
    let initialPid = NSWorkspace.shared.frontmostApplication?.processIdentifier
    let initial = currentFocusTarget()
    if case .element = initial { return initial }
    guard let initialPid else { return initial }
    // Chromium-based editors may publish only a window until accessibility is requested.
    let app = AXUIElementCreateApplication(initialPid)
    let enhanced = AXUIElementSetAttributeValue(app, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
    let manual = AXUIElementSetAttributeValue(app, "AXManualAccessibility" as CFString, kCFBooleanTrue)
    guard manual == .success || enhanced == .success else {
        return initial
    }
    for _ in 0..<5 {
        Thread.sleep(forTimeInterval: 0.04)
        guard NSWorkspace.shared.frontmostApplication?.processIdentifier == initialPid else { break }
        let target = currentFocusTarget()
        if case .element = target { return target }
    }
    return .nonEditable
}

private func runTypeStream() {
    guard CGPreflightPostEventAccess() else {
        emitLine("permission")
        return
    }
    let target = initialTypingTarget()
    guard case .element = target else {
        emitLine("no-cursor")
        return
    }
    emitLine("ready")
    let decoder = JSONDecoder()
    while let line = readLine(strippingNewline: true) {
        guard let data = line.data(using: .utf8) else {
            continue
        }
        guard isSameFocusTarget(target, currentFocusTarget()) else {
            emitLine("no-cursor")
            return
        }
        if let chunk = try? decoder.decode(String.self, from: data) {
            if !chunk.isEmpty {
                postUnicodeText(chunk)
            }
            continue
        }
        if let op = try? decoder.decode(TypeStreamOp.self, from: data) {
            if let deleteCount = op.delete, deleteCount > 0 {
                postBackspaces(deleteCount)
            }
            if let insertText = op.insert, !insertText.isEmpty {
                postUnicodeText(insertText)
            }
        }
    }
    emitLine("done")
}

@MainActor
private final class PermissionGuidePanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

@MainActor
private final class DraggableAppCardView: NSView, NSDraggingSource {
    private let appURL: URL
    private let iconImage: NSImage
    private let onDropCompleted: () -> Void
    private var dragOrigin: NSPoint?
    private var dragging = false

    init(appURL: URL, displayName: String, onDropCompleted: @escaping () -> Void) {
        self.appURL = appURL
        self.iconImage = NSWorkspace.shared.icon(forFile: appURL.path)
        self.onDropCompleted = onDropCompleted
        super.init(frame: .zero)

        wantsLayer = true
        layer?.cornerRadius = 10
        layer?.backgroundColor = NSColor.controlBackgroundColor.withAlphaComponent(0.95).cgColor
        layer?.borderColor = NSColor.separatorColor.withAlphaComponent(0.35).cgColor
        layer?.borderWidth = 1

        let iconView = NSImageView()
        iconView.translatesAutoresizingMaskIntoConstraints = false
        iconView.image = iconImage
        iconView.imageScaling = .scaleProportionallyUpOrDown

        let nameLabel = NSTextField(labelWithString: displayName)
        nameLabel.translatesAutoresizingMaskIntoConstraints = false
        nameLabel.font = NSFont.systemFont(ofSize: 14, weight: .medium)
        nameLabel.textColor = .labelColor
        nameLabel.lineBreakMode = .byTruncatingTail

        addSubview(iconView)
        addSubview(nameLabel)
        NSLayoutConstraint.activate([
            iconView.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 12),
            iconView.centerYAnchor.constraint(equalTo: centerYAnchor),
            iconView.widthAnchor.constraint(equalToConstant: 24),
            iconView.heightAnchor.constraint(equalToConstant: 24),
            nameLabel.leadingAnchor.constraint(equalTo: iconView.trailingAnchor, constant: 10),
            nameLabel.trailingAnchor.constraint(lessThanOrEqualTo: trailingAnchor, constant: -12),
            nameLabel.centerYAnchor.constraint(equalTo: centerYAnchor),
        ])
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool {
        true
    }

    override func resetCursorRects() {
        addCursorRect(bounds, cursor: dragging ? .closedHand : .openHand)
    }

    override func mouseDown(with event: NSEvent) {
        dragOrigin = convert(event.locationInWindow, from: nil)
        dragging = false
        if event.clickCount == 2 {
            NSWorkspace.shared.activateFileViewerSelecting([appURL])
        }
    }

    override func mouseDragged(with event: NSEvent) {
        guard !dragging, let origin = dragOrigin else { return }
        let current = convert(event.locationInWindow, from: nil)
        let dx = current.x - origin.x
        let dy = current.y - origin.y
        guard hypot(dx, dy) >= 3 else { return }

        dragging = true
        window?.invalidateCursorRects(for: self)

        let item = NSDraggingItem(pasteboardWriter: appURL as NSURL)
        let previewSize: CGFloat = 44
        let dragImage = iconImage.copy() as? NSImage ?? iconImage
        dragImage.size = NSSize(width: previewSize, height: previewSize)
        let previewOrigin = NSPoint(x: current.x - previewSize / 2, y: current.y - previewSize / 2)
        item.setDraggingFrame(NSRect(origin: previewOrigin, size: dragImage.size), contents: dragImage)
        beginDraggingSession(with: [item], event: event, source: self)
    }

    override func mouseUp(with event: NSEvent) {
        dragOrigin = nil
        dragging = false
    }

    func draggingSession(_ session: NSDraggingSession, sourceOperationMaskFor context: NSDraggingContext) -> NSDragOperation {
        context == .outsideApplication ? .copy : []
    }

    func draggingSession(_ session: NSDraggingSession, endedAt screenPoint: NSPoint, operation: NSDragOperation) {
        dragging = false
        dragOrigin = nil
        window?.invalidateCursorRects(for: self)
        if operation != [] {
            onDropCompleted()
        }
    }
}

@MainActor
private final class PermissionGuideController: NSObject {
    private let appURL: URL
    private let appFileName: String
    private let appDisplayName: String
    private let returnApplication: NSRunningApplication?
    private var panel: PermissionGuidePanel?
    private var timer: Timer?
    private var sawSettingsWindow = false
    private var finished = false

    init(appURL: URL) {
        self.appURL = appURL
        self.appFileName = appURL.lastPathComponent
        self.appDisplayName = appURL.deletingPathExtension().lastPathComponent
        let front = NSWorkspace.shared.frontmostApplication
        self.returnApplication = front?.bundleIdentifier == "com.apple.systempreferences" ? nil : front
        super.init()
    }

    func start() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") {
            NSWorkspace.shared.open(url)
        }
        buildPanel()
        updatePosition()
        panel?.orderFrontRegardless()

        timer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.tick()
            }
        }
    }

    private func buildPanel() {
        let width: CGFloat = 520
        let height: CGFloat = 104
        let panel = PermissionGuidePanel(
            contentRect: NSRect(x: 0, y: 0, width: width, height: height),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.level = .floating
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.hidesOnDeactivate = false
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]

        let effectView = NSVisualEffectView(frame: NSRect(x: 0, y: 0, width: width, height: height))
        effectView.material = .popover
        effectView.blendingMode = .behindWindow
        effectView.state = .active
        effectView.wantsLayer = true
        effectView.layer?.cornerRadius = 16
        effectView.layer?.masksToBounds = true
        effectView.layer?.borderWidth = 1
        effectView.layer?.borderColor = NSColor.separatorColor.withAlphaComponent(0.35).cgColor

        let arrowView = NSImageView()
        arrowView.translatesAutoresizingMaskIntoConstraints = false
        if let symbol = NSImage(systemSymbolName: "arrow.up", accessibilityDescription: nil) {
            let config = NSImage.SymbolConfiguration(pointSize: 16, weight: .semibold)
            arrowView.image = symbol.withSymbolConfiguration(config)
        }
        arrowView.contentTintColor = .systemBlue

        let instruction = NSTextField(labelWithString: "将 \(appFileName) 拖入上方列表以允许辅助功能")
        instruction.translatesAutoresizingMaskIntoConstraints = false
        instruction.font = NSFont.systemFont(ofSize: 13.5, weight: .medium)
        instruction.textColor = .labelColor
        instruction.lineBreakMode = .byTruncatingMiddle

        let backButton = NSButton()
        backButton.translatesAutoresizingMaskIntoConstraints = false
        backButton.isBordered = false
        backButton.wantsLayer = true
        backButton.layer?.cornerRadius = 14
        backButton.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.08).cgColor
        if let chevron = NSImage(systemSymbolName: "chevron.left", accessibilityDescription: "返回") {
            let config = NSImage.SymbolConfiguration(pointSize: 12, weight: .semibold)
            backButton.image = chevron.withSymbolConfiguration(config)
        }
        backButton.contentTintColor = .secondaryLabelColor
        backButton.toolTip = "返回"
        backButton.target = self
        backButton.action = #selector(handleBack)

        let dragCard = DraggableAppCardView(appURL: appURL, displayName: appFileName) { [weak self] in
            self?.handleDropCompleted()
        }
        dragCard.translatesAutoresizingMaskIntoConstraints = false

        effectView.addSubview(arrowView)
        effectView.addSubview(instruction)
        effectView.addSubview(backButton)
        effectView.addSubview(dragCard)

        NSLayoutConstraint.activate([
            arrowView.leadingAnchor.constraint(equalTo: effectView.leadingAnchor, constant: 60),
            arrowView.topAnchor.constraint(equalTo: effectView.topAnchor, constant: 15),
            arrowView.widthAnchor.constraint(equalToConstant: 20),
            arrowView.heightAnchor.constraint(equalToConstant: 20),

            instruction.leadingAnchor.constraint(equalTo: arrowView.trailingAnchor, constant: 8),
            instruction.trailingAnchor.constraint(lessThanOrEqualTo: effectView.trailingAnchor, constant: -16),
            instruction.centerYAnchor.constraint(equalTo: arrowView.centerYAnchor),

            backButton.leadingAnchor.constraint(equalTo: effectView.leadingAnchor, constant: 16),
            backButton.bottomAnchor.constraint(equalTo: effectView.bottomAnchor, constant: -18),
            backButton.widthAnchor.constraint(equalToConstant: 28),
            backButton.heightAnchor.constraint(equalToConstant: 28),

            dragCard.leadingAnchor.constraint(equalTo: backButton.trailingAnchor, constant: 14),
            dragCard.trailingAnchor.constraint(equalTo: effectView.trailingAnchor, constant: -16),
            dragCard.centerYAnchor.constraint(equalTo: backButton.centerYAnchor),
            dragCard.heightAnchor.constraint(equalToConstant: 42),
        ])

        panel.contentView = effectView
        self.panel = panel
    }

    private func settingsWindowFrame() -> NSRect? {
        let pids = Set(
            NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.systempreferences")
                .map { $0.processIdentifier }
        )
        guard !pids.isEmpty,
              let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]],
              let primaryHeight = NSScreen.screens.first?.frame.height else {
            return nil
        }
        for window in list {
            guard let pid = window[kCGWindowOwnerPID as String] as? pid_t,
                  pids.contains(pid),
                  let layer = window[kCGWindowLayer as String] as? Int,
                  layer == 0,
                  let bounds = window[kCGWindowBounds as String] as? [String: Any],
                  let x = (bounds["X"] as? NSNumber)?.doubleValue,
                  let y = (bounds["Y"] as? NSNumber)?.doubleValue,
                  let width = (bounds["Width"] as? NSNumber)?.doubleValue,
                  let height = (bounds["Height"] as? NSNumber)?.doubleValue,
                  width >= 300, height >= 200 else {
                continue
            }
            let appKitY = primaryHeight - CGFloat(y) - CGFloat(height)
            return NSRect(x: CGFloat(x), y: appKitY, width: CGFloat(width), height: CGFloat(height))
        }
        return nil
    }

    private func updatePosition() {
        guard let panel else { return }
        let panelSize = panel.frame.size
        if let settingsFrame = settingsWindowFrame() {
            sawSettingsWindow = true
            let targetScreen = NSScreen.screens.first { $0.frame.intersects(settingsFrame) } ?? NSScreen.main
            let visible = targetScreen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
            var originX = settingsFrame.midX - panelSize.width / 2
            var originY = settingsFrame.minY + 18
            originX = max(visible.minX + 12, min(originX, visible.maxX - panelSize.width - 12))
            originY = max(visible.minY + 12, min(originY, visible.maxY - panelSize.height - 12))
            panel.setFrameOrigin(NSPoint(x: round(originX), y: round(originY)))
            return
        }
        if sawSettingsWindow {
            finish(status: "cancelled", activatePrevious: true)
            return
        }
        if let visible = NSScreen.main?.visibleFrame {
            let originX = visible.midX - panelSize.width / 2
            let originY = visible.minY + 120
            panel.setFrameOrigin(NSPoint(x: round(originX), y: round(originY)))
        }
    }

    private func tick() {
        guard !finished else { return }
        if AXIsProcessTrusted() || CGPreflightPostEventAccess() {
            finish(status: "granted", activatePrevious: true)
            return
        }
        updatePosition()
    }

    private func handleDropCompleted() {
        // Accessibility changes take effect without restarting once the user confirms
        // the macOS Touch ID / password sheet, so keep polling instead of popping a
        // relaunch alert before authorization finishes.
        if !finished && (AXIsProcessTrusted() || CGPreflightPostEventAccess()) {
            finish(status: "granted", activatePrevious: true)
        }
    }

    @objc private func handleBack() {
        finish(status: "cancelled", activatePrevious: true)
    }

    private func finish(status: String, activatePrevious: Bool) {
        guard !finished else { return }
        finished = true
        timer?.invalidate()
        timer = nil
        panel?.orderOut(nil)
        panel?.close()
        panel = nil
        if activatePrevious {
            returnApplication?.activate(options: [])
        }
        emitLine(status)
        NSApp.terminate(nil)
    }
}

@MainActor
private func runPermissionGuide(appPath: String, ownerPid: pid_t) {
    if AXIsProcessTrusted() || CGPreflightPostEventAccess() {
        emitLine("granted")
        return
    }
    let ownerWatcher = watchOwnerExit(ownerPid)
    defer { ownerWatcher?.cancel() }

    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let controller = PermissionGuideController(appURL: URL(fileURLWithPath: appPath))
    controller.start()
    app.run()
}

#if DICTATION_HELPER_TEST
testFnShortcut()
#else
let args = Array(CommandLine.arguments.dropFirst())
switch args.first {
case "watch-dock":
    watchDock(parent: getppid(), notify: emitLine)
case "watch-fn":
    var ownerPid: pid_t = getppid()
    if let flagIndex = args.firstIndex(of: "--owner-pid"), flagIndex + 1 < args.count,
       let parsed = pid_t(args[flagIndex + 1]) {
        ownerPid = parsed
    }
    runWatchFn(ownerPid: ownerPid)
case "paste":
    runPaste()
case "type-stream":
    runTypeStream()
case "check-accessibility":
    runCheckAccessibility(request: args.contains("--request"))
case "permission-guide":
    var ownerPid: pid_t = getppid()
    if let flagIndex = args.firstIndex(of: "--owner-pid"), flagIndex + 1 < args.count,
       let parsed = pid_t(args[flagIndex + 1]) {
        ownerPid = parsed
    }
    guard let pathIndex = args.firstIndex(of: "--app-path"), pathIndex + 1 < args.count else {
        fputs("Missing --app-path for permission-guide\n", stderr)
        exit(EXIT_FAILURE)
    }
    MainActor.assumeIsolated {
        runPermissionGuide(appPath: args[pathIndex + 1], ownerPid: ownerPid)
    }
default:
    fputs("Usage: siada-dictation-helper <watch-fn [--owner-pid PID] | paste | type-stream | check-accessibility [--request] | permission-guide --app-path PATH [--owner-pid PID]>\n", stderr)
    exit(EXIT_FAILURE)
}
#endif
