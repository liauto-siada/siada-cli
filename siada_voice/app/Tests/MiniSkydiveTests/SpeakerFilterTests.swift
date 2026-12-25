import Testing
@testable import MiniSkydiveKit

struct SpeakerFilterTests {
    @Test func acknowledgements() {
        var filter = SpeakerFilter()
        filter.connect(supported: true)
        #expect(!filter.allowsAudio)
        let active: [String: Any] = ["request_id": 0, "generation": 3, "enabled": true, "state": "active"]
        let accepted = filter.receive(active)
        #expect(accepted)
        #expect(filter.enabled && filter.allowsAudio)
        let stale = filter.receive(["request_id": 0, "generation": 2, "enabled": true, "state": "empty"])
        #expect(!stale)
        filter.change(false)
        let duplicate = filter.receive(active)
        #expect(!duplicate)
        #expect(!filter.allowsAudio)
        let disabled = filter.receive(["request_id": 1, "generation": 4, "enabled": false, "state": "off"])
        #expect(disabled)
        #expect(filter.allowsAudio)
        filter.change(true)
        filter.timeout()
        #expect(!filter.allowsAudio)
        filter.connect(supported: false)
        #expect(!filter.allowsAudio)
        filter.change(false)
        #expect(filter.allowsAudio)
    }
}