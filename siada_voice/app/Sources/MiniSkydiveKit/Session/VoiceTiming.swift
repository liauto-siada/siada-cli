import CoreFoundation
import Darwin
import Foundation
import OSLog

enum VoiceTiming {
    static let log = Logger(subsystem: Bundle.main.bundleIdentifier ?? "MiniSkydive", category: "VoiceTiming")

    private static let timebase: mach_timebase_info_data_t = {
        var info = mach_timebase_info_data_t()
        mach_timebase_info(&info)
        return info
    }()

    static func now() -> UInt64 {
        // CPython's macOS monotonic_ns uses mach_absolute_time with the same timebase.
        // Widen the multiply before dividing, so conversion remains exact at long uptimes.
        let scaled = mach_absolute_time().multipliedFullWidth(by: UInt64(timebase.numer))
        return UInt64(timebase.denom).dividingFullWidth(scaled).quotient
    }

    struct IncomingEvent {
        let traceID: String?
        let transportNs: UInt64?

        init(envelope: [String: Any], receivedNs: UInt64, peerURL: URL?) {
            if let id = envelope["trace_id"] as? String,
               id.utf8.count == 32,
               id.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) {
                traceID = id
            } else {
                traceID = nil
            }

            // sent_mono_ns is only defined for a same-host brain. Never subtract
            // remote clock values, or assume an unknown peer is local.
            if let host = peerURL?.host?.lowercased(),
               ["127.0.0.1", "localhost", "::1", "[::1]"].contains(host),
               let number = envelope["sent_mono_ns"] as? NSNumber,
               CFGetTypeID(number) != CFBooleanGetTypeID(),
               let sentNs = UInt64(number.stringValue),
               sentNs > 0, sentNs <= receivedNs {
                transportNs = receivedNs - sentNs
            } else {
                transportNs = nil
            }
        }

        var traceField: String { traceID ?? "-" }
        var transportField: String { transportNs.map { String($0) } ?? "-" }
    }

    /// Accessed under the session's lock by the control path and microphone callback.
    struct ListeningSpan {
        private var enabled = false
        private var pendingStartNs: UInt64?

        mutating func setEnabled(_ enabled: Bool, now: () -> UInt64 = VoiceTiming.now) -> UInt64? {
            guard self.enabled != enabled else { return nil }
            self.enabled = enabled
            pendingStartNs = enabled ? now() : nil
            return pendingStartNs
        }

        mutating func takePendingStart() -> UInt64? {
            defer { pendingStartNs = nil }
            return pendingStartNs
        }
    }
}