import AppKit
import Combine
import Foundation
import QuartzCore

/// Full-screen borderless overlay panel that refuses AppKit's menu-bar frame clamping.
private final class UnconstrainedOverlayPanel: NSPanel {
    override func constrainFrameRect(_ frameRect: NSRect, to screen: NSScreen?) -> NSRect { frameRect }
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

/// Observable state for on-screen Metal ink, draw toolbar, and bottom captions.
public final class OverlayModel: ObservableObject {
    @Published public var drawModeActive: Bool = false
    @Published public var inkTool: InkToolKind = .pen
    @Published public var inkColor: String = "coral"
    @Published public var routeRepliesToCaptions: Bool = false
    @Published public var hasActiveInk: Bool = false

    public init() {}
}

/// Clean-room full-screen borderless overlay coordinator hosting:
/// - `MetalInkCanvas` (60 FPS Metal GPU pen/marker renderer)
/// - `SkydiveScreenLabelLayer` (screen-space callout labels)
/// - `SkydiveSubtitlePlatter` (Liquid-Glass / HUD bottom captions)
/// - `SkydiveInkToolbar` & `DoodleInput` (interactive draw mode)
public final class OverlayController {
    public let model: OverlayModel
    public weak var floatingBarWindow: NSWindow?
    public var onClearRequested: (() -> Void)?

    private var canvasPanel: NSPanel?
    private var rootView: NSView?
    private var inkCanvas: MetalInkCanvas?
    private var labelLayer: SkydiveScreenLabelLayer?
    private var doodleView: DoodleInput?
    private var subtitlePlatter: SkydiveSubtitlePlatter?
    private var toolbar: SkydiveInkToolbar?
    private var shortcuts: InkShortcuts?
    private var expiryTimer: Timer?
    private var screenObserver: NSObjectProtocol?
    private var screen: NSScreen?

    public init(model: OverlayModel = OverlayModel()) {
        self.model = model
    }

    deinit {
        expiryTimer?.invalidate()
        if let obs = screenObserver {
            NotificationCenter.default.removeObserver(obs)
        }
    }

    /// True when Esc should clear on-screen ink / exit draw mode.
    public var handlesEscape: Bool {
        model.drawModeActive || hasVisibleOverlay
    }

    public var hasVisibleOverlay: Bool {
        (inkCanvas?.hasInk ?? false) || (labelLayer?.hasLabels ?? false) || (subtitlePlatter?.hasCaption ?? false)
    }

    public func install(on targetScreen: NSScreen? = NSScreen.main) {
        guard canvasPanel == nil, let scr = targetScreen ?? NSScreen.screens.first else { return }
        self.screen = scr

        let frame = scr.frame
        let panel = UnconstrainedOverlayPanel(
            contentRect: frame,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.level = .screenSaver
        panel.sharingType = .readOnly
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.ignoresMouseEvents = true
        panel.isReleasedWhenClosed = false
        panel.hidesOnDeactivate = false
        panel.animationBehavior = .none
        panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
        panel.setFrame(frame, display: false)

        let root = NSView(frame: NSRect(origin: .zero, size: frame.size))
        root.wantsLayer = true
        panel.contentView = root
        self.rootView = root

        do {
            let canvas = try MetalInkCanvas(size: frame.size, scale: scr.backingScaleFactor)
            canvas.frame = root.bounds
            canvas.autoresizingMask = [.width, .height]
            root.addSubview(canvas)
            self.inkCanvas = canvas
        } catch {
            NSLog("Siada Metal canvas unavailable: %@", error.localizedDescription)
        }

        let labels = SkydiveScreenLabelLayer(frame: root.bounds)
        labels.autoresizingMask = [.width, .height]
        root.addSubview(labels)
        self.labelLayer = labels

        let doodle = DoodleInput(frame: root.bounds)
        doodle.autoresizingMask = [.width, .height]
        doodle.canvas = inkCanvas
        doodle.controller = self
        doodle.isHidden = true
        root.addSubview(doodle)
        self.doodleView = doodle

        let platter = SkydiveSubtitlePlatter(screen: scr)
        self.subtitlePlatter = platter

        let bar = SkydiveInkToolbar(screen: scr)
        bar.controller = self
        self.toolbar = bar

        self.shortcuts = InkShortcuts(controller: self)
        self.canvasPanel = panel
        panel.orderFrontRegardless()

        expiryTimer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            self?.tickExpiry()
        }

        screenObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.syncScreenGeometry()
        }
    }

    private func syncScreenGeometry() {
        guard let panel = canvasPanel, let scr = NSScreen.main ?? NSScreen.screens.first else { return }
        self.screen = scr
        if panel.frame != scr.frame {
            panel.setFrame(scr.frame, display: true)
        }
    }

    /// Animate a crisp expanding cyan ring at a global Quartz display point (top-left origin) on GUI click.
    public func showClickRipple(atDisplayPoint globalTopLeft: CGPoint) {
        guard let root = rootView, let rootLayer = root.layer, let scr = screen else { return }
        let localX = globalTopLeft.x - scr.frame.minX
        // Convert top-left Quartz Y into AppKit view bottom-left Y
        let localY = scr.frame.height - (globalTopLeft.y - scr.frame.minY)
        guard localX >= -20, localY >= -20, localX <= scr.frame.width + 20, localY <= scr.frame.height + 20 else { return }

        let radius: CGFloat = 16
        let ring = CAShapeLayer()
        ring.bounds = CGRect(x: 0, y: 0, width: radius * 2, height: radius * 2)
        ring.position = CGPoint(x: localX, y: localY)
        ring.path = CGPath(ellipseIn: ring.bounds, transform: nil)
        ring.fillColor = nil
        ring.strokeColor = NSColor(hex: 0x22D3EE).cgColor
        ring.lineWidth = 2.2
        rootLayer.addSublayer(ring)

        let scale = CABasicAnimation(keyPath: "transform.scale")
        scale.fromValue = 0.35
        scale.toValue = 1.65
        let fade = CABasicAnimation(keyPath: "opacity")
        fade.fromValue = 0.9
        fade.toValue = 0.0
        let group = CAAnimationGroup()
        group.animations = [scale, fade]
        group.duration = 0.48
        group.timingFunction = CAMediaTimingFunction(name: .easeOut)
        group.isRemovedOnCompletion = false
        group.fillMode = .forwards

        CATransaction.begin()
        CATransaction.setCompletionBlock { ring.removeFromSuperlayer() }
        ring.add(group, forKey: "ripple")
        CATransaction.commit()
    }

    /// System recordings include our overlay windows; ScreenCaptureKit excludes our own process via its content filter.
    public func setVisibleToCapture(_ visible: Bool) {
        let mode: NSWindow.SharingType = .readOnly
        canvasPanel?.sharingType = mode
        subtitlePlatter?.sharingType = mode
        toolbar?.sharingType = mode
    }

    public func toggleDrawMode() {
        setDrawMode(!model.drawModeActive)
    }

    public func setDrawMode(_ active: Bool, tool: InkToolKind? = nil, color: String? = nil) {
        if canvasPanel == nil { install() }
        if let tool { model.inkTool = tool }
        if let color { model.inkColor = color }
        model.drawModeActive = active

        canvasPanel?.ignoresMouseEvents = !active
        doodleView?.isHidden = !active
        if active {
            canvasPanel?.orderFrontRegardless()
        }
        syncToolbarVisibility()
    }

    public func clearInk(notifySession: Bool = false) {
        inkCanvas?.clear()
        labelLayer?.clear()
        subtitlePlatter?.dismiss(animated: true)
        if model.drawModeActive {
            model.drawModeActive = false
            canvasPanel?.ignoresMouseEvents = true
            doodleView?.isHidden = true
        }
        model.hasActiveInk = false
        syncToolbarVisibility()
        if notifySession {
            onClearRequested?()
        }
    }

    public func showCaption(_ text: String, ttlMs: Int? = nil, isTranscript: Bool = false) {
        if canvasPanel == nil { install() }
        guard let platter = subtitlePlatter, let scr = screen else { return }
        let avoidFrame = (floatingBarWindow?.isVisible == true) ? floatingBarWindow?.frame : nil
        platter.position(in: scr.visibleFrame, avoiding: avoidFrame)
        if isTranscript {
            platter.transcript(text)
        } else {
            platter.show(text: text, interval: 0.025, done: true, append: false, ttlMs: ttlMs)
        }
        syncToolbarVisibility()
    }

    /// Project points from an `InkDrawInstruction` into display-local top-left AppKit coordinates.
    public static func projectPoints(
        instruction: InkDrawInstruction,
        displaySize: CGSize
    ) -> [CGPoint] {
        guard displaySize.width > 0, displaySize.height > 0 else { return [] }
        if !instruction.normPoints.isEmpty {
            return instruction.normPoints.compactMap { pair -> CGPoint? in
                guard pair.count >= 2 else { return nil }
                return CGPoint(
                    x: min(max(0, pair[0]), 1.0) * Double(displaySize.width),
                    y: min(max(0, pair[1]), 1.0) * Double(displaySize.height)
                )
            }
        }
        let fw = instruction.frameWidth > 0 ? instruction.frameWidth : Double(displaySize.width)
        let fh = instruction.frameHeight > 0 ? instruction.frameHeight : Double(displaySize.height)
        return instruction.points.compactMap { pair -> CGPoint? in
            guard pair.count >= 2 else { return nil }
            let nx = min(max(0, pair[0] / fw), 1.0)
            let ny = min(max(0, pair[1] / fh), 1.0)
            return CGPoint(x: nx * Double(displaySize.width), y: ny * Double(displaySize.height))
        }
    }

    public static func projectLabelPoint(
        instruction: InkDrawInstruction,
        displaySize: CGSize
    ) -> CGPoint? {
        guard displaySize.width > 0, displaySize.height > 0 else { return nil }
        if let nx = instruction.nx, let ny = instruction.ny {
            return CGPoint(
                x: min(max(0, nx), 1.0) * Double(displaySize.width),
                y: min(max(0, ny), 1.0) * Double(displaySize.height)
            )
        }
        if let x = instruction.x, let y = instruction.y {
            let fw = instruction.frameWidth > 0 ? instruction.frameWidth : Double(displaySize.width)
            let fh = instruction.frameHeight > 0 ? instruction.frameHeight : Double(displaySize.height)
            return CGPoint(
                x: min(max(0, x / fw), 1.0) * Double(displaySize.width),
                y: min(max(0, y / fh), 1.0) * Double(displaySize.height)
            )
        }
        return nil
    }

    public func applyInk(_ instruction: InkDrawInstruction) {
        if canvasPanel == nil { install() }
        let shape = instruction.shape.lowercased()

        if shape == "clear" {
            clearInk(notifySession: false)
            return
        }

        if shape == "caption" {
            if let text = instruction.text, !text.isEmpty {
                showCaption(text, ttlMs: instruction.ttlMs)
            }
            return
        }

        guard let scr = screen else { return }
        let displaySize = scr.frame.size

        // Auto-fade drawn marks smoothly on their own (default 10s, capped at 20s so ink never sticks forever)
        let rawTTL = instruction.ttlMs ?? 10_000
        let effectiveTTL = rawTTL > 0 ? min(rawTTL, 20_000) : 10_000
        if shape == "label" {
            if let text = instruction.text, !text.isEmpty,
               let pt = Self.projectLabelPoint(instruction: instruction, displaySize: displaySize) {
                let fontSize = min(28.0, max(17.0, displaySize.width / 83.0))
                labelLayer?.add(
                    text: text,
                    at: pt,
                    background: instruction.bg,
                    target: nil,
                    color: InkPalette.color(instruction.color),
                    fontSize: fontSize,
                    ttlMs: effectiveTTL > 0 ? effectiveTTL : nil
                )
                model.hasActiveInk = true
                syncToolbarVisibility()
            }
            return
        }

        // pen | marker | path — restore 5 PM arc-length pacing & calibrated default palette
        let pts = Self.projectPoints(instruction: instruction, displaySize: displaySize)
        guard pts.count >= 2 else { return }
        let isMarker = (shape == "marker")
        let strokeWidth = CGFloat(instruction.width ?? (isMarker ? 36.0 : 5.0))
        let color = InkPalette.color(instruction.color ?? (isMarker ? "amber" : "coral"))
        let arcLength = zip(pts, pts.dropFirst()).reduce(CGFloat.zero) { total, pair in
            total + hypot(pair.1.x - pair.0.x, pair.1.y - pair.0.y)
        }
        let duration = min(0.66, max(0.12, Double(arcLength) / 1150.0))
        let stroke = InkStroke(
            points: pts,
            color: color,
            width: strokeWidth,
            marker: isMarker,
            duration: duration,
            ttlMs: effectiveTTL > 0 ? effectiveTTL : nil
        )
        canvasPanel?.orderFrontRegardless()
        inkCanvas?.enqueue(stroke, flight: 0.08)
        model.hasActiveInk = true
        syncToolbarVisibility()
    }

    private func tickExpiry() {
        let now = CACurrentMediaTime()
        inkCanvas?.expire(at: now)
        labelLayer?.expire(at: now)
        let active = hasVisibleOverlay
        if model.hasActiveInk != active {
            model.hasActiveInk = active
            syncToolbarVisibility()
        }
    }

    private func syncToolbarVisibility() {
        let showBar = model.drawModeActive || (inkCanvas?.hasInk ?? false) || (labelLayer?.hasLabels ?? false)
        toolbar?.update(
            drawing: model.drawModeActive,
            marker: model.inkTool == .marker,
            color: model.inkColor,
            visible: showBar
        )
    }
}
