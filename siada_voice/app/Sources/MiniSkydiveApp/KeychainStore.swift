import Foundation
import MiniSkydiveKit

/// Local user-private (`chmod 0600`) credential store for Vision LLM and ASR API keys.
///
/// Uses `~/Library/Application Support/Skydive-Agent/credentials.json` instead of the legacy
/// macOS Login Keychain ACL so ad-hoc / open-source builds never trigger repeated
/// "Siada wants to access your keychain" password dialogs across updates.
enum KeychainStore {
    private static let lock = NSLock()

    private static var storeURL: URL {
        BrainLauncher.supportDirectoryURL.appendingPathComponent("credentials.json")
    }

    static func save(account: String, secret: String) {
        let trimmed = secret.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            delete(account: account)
            return
        }
        lock.lock()
        defer { lock.unlock() }
        var dict = readMapLocked()
        dict[account] = trimmed
        writeMapLocked(dict)
    }

    static func load(account: String) -> String? {
        lock.lock()
        defer { lock.unlock() }
        guard let val = readMapLocked()[account]?.trimmingCharacters(in: .whitespacesAndNewlines),
              !val.isEmpty else {
            return nil
        }
        return val
    }

    static func delete(account: String) {
        lock.lock()
        defer { lock.unlock() }
        var dict = readMapLocked()
        guard dict.removeValue(forKey: account) != nil else { return }
        writeMapLocked(dict)
    }

    private static func readMapLocked() -> [String: String] {
        guard let data = try? Data(contentsOf: storeURL),
              let obj = try? JSONDecoder().decode([String: String].self, from: data) else {
            return [:]
        }
        return obj
    }

    private static func writeMapLocked(_ dict: [String: String]) {
        let fm = FileManager.default
        let dir = BrainLauncher.supportDirectoryURL
        do {
            try fm.createDirectory(at: dir, withIntermediateDirectories: true)
            try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dir.path)
            let data = try JSONEncoder().encode(dict)
            try data.write(to: storeURL, options: [.atomic])
            try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: storeURL.path)
        } catch {
            NSLog("Siada: Failed to persist credentials: %@", error.localizedDescription)
        }
    }
}
