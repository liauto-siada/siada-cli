import CoreGraphics
import ApplicationServices
import Foundation

func testFnShortcut() {
    let leaf = AXUIElementCreateSystemWide()
    let root = AXUIElementCreateApplication(getpid())
    precondition(keyboardInputSurface(leaf, role: "AXStaticText", frontBundleID: nil, editableAncestor: root) === root)
    precondition(keyboardInputSurface(root, role: "AXGroup", frontBundleID: nil, editableAncestor: root) === root)
    precondition(keyboardInputSurface(leaf, role: "AXWebArea", frontBundleID: nil, editableAncestor: nil) == nil)
    for terminal in ["com.googlecode.iterm2", "com.apple.Terminal"] {
        precondition(keyboardInputSurface(leaf, role: "AXTextArea", frontBundleID: terminal, editableAncestor: nil) === leaf)
        precondition(keyboardInputSurface(leaf, role: "AXButton", frontBundleID: terminal, editableAncestor: nil) == nil)
    }
    var range = CFRange(location: 0, length: 0)
    let caret = AXValueCreate(.cfRange, &range)
    precondition(hasReportedInsertionPoint(line: NSNumber(value: 0), selection: caret))
    precondition(!hasReportedInsertionPoint(line: nil, selection: caret))
    precondition(!hasReportedInsertionPoint(line: NSNumber(value: -1), selection: caret))
    precondition(!hasReportedInsertionPoint(line: NSNumber(value: 0), selection: nil))
    for keyCode: Int64 in [63, 179] {
        var shortcut = FnShortcut()
        precondition(shortcut.handle(keyCode: keyCode, flags: []) == .pass)
        precondition(shortcut.handle(keyCode: 123, flags: .maskSecondaryFn) == .pass)
        precondition(shortcut.handle(keyCode: keyCode, flags: .maskSecondaryFn) == .down)
        precondition(shortcut.handle(keyCode: keyCode, flags: .maskSecondaryFn) == .consume)
        // Pressing another modifier while Fn is held cancels the standalone Fn press.
        precondition(shortcut.handle(keyCode: 56, flags: [.maskSecondaryFn, .maskShift]) == .wrongKey)
        precondition(shortcut.handle(keyCode: keyCode, flags: .maskShift) == .pass)
        precondition(shortcut.handle(keyCode: keyCode, flags: []) == .pass)

        // Pressing a regular key while Fn is held (e.g. Fn+Arrow / Fn+Delete) emits wrongKey.
        precondition(shortcut.handle(keyCode: keyCode, flags: .maskSecondaryFn) == .down)
        precondition(shortcut.handleKeyEvent(type: .keyDown, keyCode: 123, flags: .maskSecondaryFn) == .wrongKey)
        precondition(shortcut.handle(keyCode: keyCode, flags: []) == .pass)

        precondition(shortcut.handle(keyCode: keyCode, flags: [.maskSecondaryFn, .maskCommand]) == .pass)
        precondition(shortcut.handle(keyCode: keyCode, flags: .maskSecondaryFn) == .pass)
        precondition(shortcut.handle(keyCode: keyCode, flags: []) == .pass)

        precondition(!shortcut.reset(alreadyHeld: true))
        precondition(shortcut.handle(keyCode: keyCode, flags: .maskSecondaryFn) == .pass)
        precondition(shortcut.handle(keyCode: keyCode, flags: []) == .pass)
        precondition(shortcut.handle(keyCode: keyCode, flags: .maskSecondaryFn) == .down)
        precondition(shortcut.reset())
        precondition(!shortcut.reset())
        precondition(shortcut.handle(keyCode: keyCode, flags: .maskSecondaryFn) == .down)
        precondition(shortcut.handle(keyCode: keyCode, flags: []) == .up)
    }

    var notifications: [String] = []
    let tap = FnEventTap { notifications.append($0) }
    let event = CGEvent(source: nil)!
    event.type = .flagsChanged
    for keyCode: Int64 in [63, 179] {
        notifications.removeAll()
        event.setIntegerValueField(.keyboardEventKeycode, value: keyCode)
        event.flags = .maskSecondaryFn
        precondition(tap.handle(type: .flagsChanged, event: event) == nil)
        precondition(tap.handle(type: .keyDown, event: event) == nil)
        precondition(tap.handle(type: .keyUp, event: event) == nil)
        event.flags = []
        precondition(tap.handle(type: .flagsChanged, event: event) == nil)
        precondition(notifications == ["down", "up"])
    }
    event.setIntegerValueField(.keyboardEventKeycode, value: 179)
    event.flags = []
    notifications.removeAll()
    precondition(tap.handle(type: .keyDown, event: event) == nil)
    precondition(tap.handle(type: .keyUp, event: event) == nil)
    precondition(notifications == ["down", "up"])
    // Pressing another key while Fn is held notifies wrong-key and passes the chord event through.
    notifications.removeAll()
    event.setIntegerValueField(.keyboardEventKeycode, value: 63)
    event.flags = .maskSecondaryFn
    precondition(tap.handle(type: .flagsChanged, event: event) == nil)
    event.setIntegerValueField(.keyboardEventKeycode, value: 123)
    precondition(tap.handle(type: .keyDown, event: event)?.takeUnretainedValue() === event)
    event.setIntegerValueField(.keyboardEventKeycode, value: 63)
    event.flags = []
    precondition(tap.handle(type: .flagsChanged, event: event)?.takeUnretainedValue() === event)
    precondition(notifications == ["down", "wrong-key"])

    event.setIntegerValueField(.keyboardEventKeycode, value: 56)
    event.flags = .maskShift
    precondition(tap.handle(type: .flagsChanged, event: event)?.takeUnretainedValue() === event)
    print("Fn shortcut, polling, and event filter tests passed")
}