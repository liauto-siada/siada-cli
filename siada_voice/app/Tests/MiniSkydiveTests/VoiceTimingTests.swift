import Foundation
import Testing
@testable import MiniSkydiveKit

struct VoiceTimingTests {
    private let local = URL(string: "ws://127.0.0.1:8790/v1/session")
    private let trace = "0123456789abcdef0123456789abcdef"

    @Test func readsTimingOnlyFromEnvelopeTopLevel() throws {
        let data = Data("""
            {"type":"live.transcript","trace_id":"\(trace)","sent_mono_ns":9007199254740993,
             "data":{"trace_id":"not-a-trace","sent_mono_ns":1}}
            """.utf8)
        let envelope = try #require(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        let timing = VoiceTiming.IncomingEvent(envelope: envelope, receivedNs: 9_007_199_254_741_000, peerURL: local)
        #expect(timing.traceID == trace)
        #expect(timing.transportNs == 7)

        let legacy = VoiceTiming.IncomingEvent(envelope: ["data": envelope], receivedNs: 100, peerURL: local)
        #expect(legacy.traceID == nil)
        #expect(legacy.transportNs == nil)
    }

    @Test(arguments: [
        "", "not-a-trace", "0123456789ABCDEF0123456789ABCDEF",
        "0123456789abcdef0123456789abcde", "0123456789abcdef0123456789abcdef\n",
        "0123456789abcdef0123456789abcdéf",
    ])
    func rejectsInvalidTraceIDs(_ id: String) {
        let timing = VoiceTiming.IncomingEvent(envelope: ["trace_id": id], receivedNs: 100, peerURL: local)
        #expect(timing.traceID == nil)
        #expect(timing.traceField == "-")
    }

    @Test func rejectsNonLocalAndInvalidSendTimes() {
        let envelope: [String: Any] = ["trace_id": trace, "sent_mono_ns": 90]
        for peer in [nil, URL(string: "wss://brain.example/v1/session")] {
            let timing = VoiceTiming.IncomingEvent(envelope: envelope, receivedNs: 100, peerURL: peer)
            #expect(timing.traceID == trace)
            #expect(timing.transportNs == nil)
        }
        for invalid: Any in [true, "90", 0, -1, 1.5, 101, NSNull()] {
            let timing = VoiceTiming.IncomingEvent(envelope: ["sent_mono_ns": invalid], receivedNs: 100, peerURL: local)
            #expect(timing.transportNs == nil)
            #expect(timing.transportField == "-")
        }
    }

    @Test func takesOnlyOneMicStartPerListeningActivation() {
        var span = VoiceTiming.ListeningSpan()
        #expect(span.takePendingStart() == nil)
        #expect(span.setEnabled(true, now: { 10 }) == 10)
        #expect(span.setEnabled(true, now: { 20 }) == nil)
        #expect(span.takePendingStart() == 10)
        #expect(span.takePendingStart() == nil)
        #expect(span.setEnabled(true, now: { 30 }) == nil)
        #expect(span.setEnabled(false) == nil)
        #expect(span.setEnabled(true, now: { 40 }) == 40)
        #expect(span.setEnabled(false) == nil)
        #expect(span.takePendingStart() == nil)
        #expect(span.setEnabled(true, now: { 50 }) == 50)
        #expect(span.takePendingStart() == 50)
    }
}