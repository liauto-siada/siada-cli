import AppKit
import Foundation
import SwiftUI

/// Core identifiers and defaults shared across MiniSkydiveKit and MiniSkydiveApp.
public enum MiniSkydiveConstants {
    public static let appName = "Siada"
    public static let clientName = "Siada.app/1.0"
    public static let defaultBrainWSURL = "ws://127.0.0.1:8790/v1/session"
    public static let defaultBrainHTTPURL = "http://127.0.0.1:8790"
    /// Tag attached to `kCGEventSourceUserData` on every synthetic input event so our global
    /// keyboard monitor distinguishes agent actions from physical user input.
    public static let syntheticEventTag: Int64 = 0x05C7_D1FE
    public static let escapeKeyCode: UInt16 = 53
}

/// Kept as concise alias for Metal ink shortcut monitor.
enum Keys {
    static let escapeKeyCode: UInt16 = MiniSkydiveConstants.escapeKeyCode
}

/// Kept as concise alias for Metal ink shortcut monitor.
enum MiniSkydive {
    static let eventTag: Int64 = MiniSkydiveConstants.syntheticEventTag
}

// MARK: - Connection & Agent Phase

public enum ConnectionStatus: String, Equatable, Sendable {
    case offline
    case connecting
    case connected
    case unreachable
}

public enum AgentPhase: String, Equatable, Sendable {
    case idle
    case listening
    case working
    case paused
    case error

    public var displayTitle: String {
        switch self {
        case .idle: return "Idle"
        case .listening: return "Listening"
        case .working: return "Working"
        case .paused: return "Paused"
        case .error: return "Error"
        }
    }
}

public struct DisplayDescriptor: Codable, Equatable, Sendable {
    public let id: Int
    public let width: Int
    public let height: Int
    public let scale: Double

    public init(id: Int, width: Int, height: Int, scale: Double) {
        self.id = id
        self.width = width
        self.height = height
        self.scale = scale
    }
}

public struct TaskRecord: Identifiable, Equatable, Sendable {
    public let id: String
    public var title: String
    public var state: String // "active" | "done" | "stopped"
    public var notes: [String]
    public var updatedAt: Date

    public init(id: String, title: String, state: String, notes: [String] = [], updatedAt: Date = Date()) {
        self.id = id
        self.title = title
        self.state = state
        self.notes = notes
        self.updatedAt = updatedAt
    }

    public var isActive: Bool { state == "active" }
}

public struct LiveBubble: Equatable, Sendable {
    public let id: UUID
    public let text: String
    public let isTranscript: Bool
    public let isFinal: Bool
    public let usesScreenCaption: Bool

    public init(
        id: UUID = UUID(),
        text: String,
        isTranscript: Bool = false,
        isFinal: Bool = true,
        usesScreenCaption: Bool = false
    ) {
        self.id = id
        self.text = text
        self.isTranscript = isTranscript
        self.isFinal = isFinal
        self.usesScreenCaption = usesScreenCaption
    }
}

// MARK: - Ink Palette & Overlay Tool Types

public enum InkToolKind: String, CaseIterable, Equatable, Sendable {
    case pen
    case marker
}

public enum InkPalette {
    public static let names: [String] = [
        "coral", "amber", "sky", "mint", "violet", "white", "ink",
    ]

    public static func color(_ rawName: String?) -> NSColor {
        let name = (rawName ?? "coral").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if name.first == "#", name.count == 7, let hex = UInt32(name.dropFirst(), radix: 16) {
            return NSColor(hex: hex)
        }
        switch name {
        case "coral": return NSColor(hex: 0xFF685C)
        case "amber", "yellow", "gold": return NSColor(hex: 0xFFD451)
        case "sky", "blue", "cyan", "teal": return NSColor(hex: 0x45B8FF)
        case "mint", "green", "emerald", "lime": return NSColor(hex: 0x43DCA4)
        case "violet", "purple", "indigo": return NSColor(hex: 0xAC8BFF)
        case "white", "cream": return .white
        case "ink", "black", "navy": return NSColor(hex: 0x162235)
        case "gray", "grey", "silver": return NSColor(hex: 0x94A3B8)
        case "red", "crimson", "maroon": return NSColor(hex: 0xFF4149)
        case "pink", "rose", "magenta": return NSColor(hex: 0xFF78AE)
        case "orange", "peach": return NSColor(hex: 0xFF923F)
        case "brown", "chocolate", "tan", "beige": return NSColor(hex: 0xA16207)
        default: return NSColor(hex: 0xFF685C)
        }
    }

    public static func swiftUIColor(_ rawName: String?) -> Color {
        Color(nsColor: color(rawName))
    }
}

public extension NSColor {
    convenience init(hex: UInt32, alpha: CGFloat = 1.0) {
        let r = CGFloat((hex >> 16) & 0xFF) / 255.0
        let g = CGFloat((hex >> 8) & 0xFF) / 255.0
        let b = CGFloat(hex & 0xFF) / 255.0
        self.init(srgbRed: r, green: g, blue: b, alpha: alpha)
    }
}

// MARK: - Wire Payloads

public struct IncomingCommand: Equatable, Sendable {
    public let cmdId: String
    public let line: String
    public let frameSeq: UInt32
    public let mode: String
    public let displayId: Int?

    public init(cmdId: String, line: String, frameSeq: UInt32, mode: String, displayId: Int?) {
        self.cmdId = cmdId
        self.line = line
        self.frameSeq = frameSeq
        self.mode = mode
        self.displayId = displayId
    }
}

public struct CommandOutcome: Equatable, Sendable {
    public let cmdId: String
    public let ok: Bool
    public let error: String?

    public init(cmdId: String, ok: Bool, error: String? = nil) {
        self.cmdId = cmdId
        self.ok = ok
        self.error = error
    }
}

public struct InkDrawInstruction: Equatable, Sendable {
    public let shape: String
    public let color: String?
    public let ttlMs: Int?
    public let text: String?
    public let points: [[Double]]
    public let normPoints: [[Double]]
    public let frameWidth: Double
    public let frameHeight: Double
    public let width: Double?
    public let x: Double?
    public let y: Double?
    public let nx: Double?
    public let ny: Double?
    public let bg: Bool

    public init(
        shape: String,
        color: String? = nil,
        ttlMs: Int? = nil,
        text: String? = nil,
        points: [[Double]] = [],
        normPoints: [[Double]] = [],
        frameWidth: Double = 0,
        frameHeight: Double = 0,
        width: Double? = nil,
        x: Double? = nil,
        y: Double? = nil,
        nx: Double? = nil,
        ny: Double? = nil,
        bg: Bool = true
    ) {
        self.shape = shape
        self.color = color
        self.ttlMs = ttlMs
        self.text = text
        self.points = points
        self.normPoints = normPoints
        self.frameWidth = frameWidth
        self.frameHeight = frameHeight
        self.width = width
        self.x = x
        self.y = y
        self.nx = nx
        self.ny = ny
        self.bg = bg
    }
}

public struct BackendRuntimeConfig: Equatable, Sendable {
    public var llmSource: String
    public var siadaModel: String
    public var siadaModelOverride: String
    public var siadaProvider: String
    public var siadaError: String
    public var llmBaseURL: String
    public var llmModel: String
    public var llmHasToken: Bool
    public var asrMode: String
    public var siadaASRProvider: String
    public var siadaASRError: String
    public var asrEndpoint: String
    public var asrModel: String
    public var asrHasToken: Bool

    public init(
        llmSource: String = "custom",
        siadaModel: String = "",
        siadaModelOverride: String = "",
        siadaProvider: String = "",
        siadaError: String = "",
        llmBaseURL: String = "",
        llmModel: String = "",
        llmHasToken: Bool = false,
        asrMode: String = "local",
        siadaASRProvider: String = "",
        siadaASRError: String = "",
        asrEndpoint: String = "https://api.siliconflow.cn/v1/audio/transcriptions",
        asrModel: String = "FunAudioLLM/SenseVoiceSmall",
        asrHasToken: Bool = false
    ) {
        self.llmSource = llmSource
        self.siadaModel = siadaModel
        self.siadaModelOverride = siadaModelOverride
        self.siadaProvider = siadaProvider
        self.siadaError = siadaError
        self.llmBaseURL = llmBaseURL
        self.llmModel = llmModel
        self.llmHasToken = llmHasToken
        self.asrMode = asrMode
        self.siadaASRProvider = siadaASRProvider
        self.siadaASRError = siadaASRError
        self.asrEndpoint = asrEndpoint
        self.asrModel = asrModel
        self.asrHasToken = asrHasToken
    }
}

// MARK: - Media Binary Framing (>BdI)

public enum MediaChannel: UInt8, Sendable {
    case jpegFrame = 1
    case pcm24kMono = 2
}

public enum MediaPacketCodec {
    public static let headerByteCount = 13

    /// Encode big-endian `>BdI` (1 byte channel + 8 byte IEEE754 double timestamp + 4 byte uint32 seq) + payload.
    public static func encode(channel: MediaChannel, timestamp: Double, sequence: UInt32, payload: Data) -> Data {
        var out = Data(capacity: headerByteCount + payload.count)
        out.append(channel.rawValue)
        var tsBits = timestamp.bitPattern.bigEndian
        withUnsafeBytes(of: &tsBits) { out.append(contentsOf: $0) }
        var seqBE = sequence.bigEndian
        withUnsafeBytes(of: &seqBE) { out.append(contentsOf: $0) }
        out.append(payload)
        return out
    }

    public static func decodeHeader(_ data: Data) -> (channel: UInt8, timestamp: Double, sequence: UInt32)? {
        guard data.count >= headerByteCount else { return nil }
        let ch = data[data.startIndex]
        var tsBits: UInt64 = 0
        for i in 0..<8 {
            tsBits = (tsBits << 8) | UInt64(data[data.startIndex + 1 + i])
        }
        var seq: UInt32 = 0
        for i in 0..<4 {
            seq = (seq << 8) | UInt32(data[data.startIndex + 9 + i])
        }
        return (ch, Double(bitPattern: tsBits), seq)
    }
}
