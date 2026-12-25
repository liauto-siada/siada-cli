import Foundation

public struct SpeakerFilter: Sendable {
    public private(set) var preference: Bool?
    public private(set) var enabled = false
    public private(set) var state = "offline"
    public private(set) var reason = ""
    private(set) var supported = false
    private(set) var request = 0
    private var generation = -1

    public init(preference: Bool? = nil) {
        self.preference = preference
        enabled = preference == true
    }

    var allowsAudio: Bool {
        if state == "unsupported" { return !enabled }
        return enabled ? ["empty", "provisional", "active"].contains(state) : state == "off"
    }

    mutating func connect(supported: Bool) {
        self = Self(preference: preference)
        self.supported = supported
        state = supported ? "applying" : "unsupported"
    }

    mutating func change(_ value: Bool?) {
        if let value {
            preference = value
            enabled = value
        }
        request += 1
        state = supported ? "applying" : "unsupported"
        reason = ""
    }

    mutating func timeout() {
        if state == "applying" {
            state = "unavailable"
            reason = "ack_timeout"
        }
    }

    mutating func receive(_ data: [String: Any]) -> Bool {
        guard supported, data["request_id"] as? Int == request,
              let next = data["generation"] as? Int, next >= generation,
              let value = data["enabled"] as? Bool, preference == nil || value == preference,
              let status = data["state"] as? String,
              value ? ["empty", "provisional", "active", "unavailable"].contains(status) : status == "off"
        else { return false }
        generation = next
        state = status
        enabled = value
        reason = data["reason"] as? String ?? ""
        return true
    }
}