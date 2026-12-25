import AVFoundation
import Foundation
import Speech

@MainActor
final class ConversationDictation {
    private let engine = AVAudioEngine()
    private let request = SFSpeechAudioBufferRecognitionRequest()
    private var recognizer: SFSpeechRecognizer?
    private var recognition: SFSpeechRecognitionTask?
    private var transcript = ""
    private var recording = false

    func start() async {
        guard await AVCaptureDevice.requestAccess(for: .audio) else {
            finish(error: "请在 macOS 系统设置中允许 Siada 使用麦克风。")
        }
        let authorized = await withCheckedContinuation { continuation in
            SFSpeechRecognizer.requestAuthorization { @Sendable status in
                continuation.resume(returning: status == .authorized)
            }
        }
        guard authorized else {
            finish(error: "请在 macOS 系统设置中允许 Siada 使用语音识别。")
        }
        let locale = Locale(identifier: Locale.preferredLanguages.first ?? "zh-CN")
        guard let recognizer = SFSpeechRecognizer(locale: locale),
              recognizer.isAvailable, recognizer.supportsOnDeviceRecognition else {
            finish(error: "当前系统语言的本地语音识别不可用。")
        }
        self.recognizer = recognizer

        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else {
            finish(error: "没有可用的麦克风。")
        }
        request.requiresOnDeviceRecognition = true
        request.shouldReportPartialResults = true
        Self.installTap(on: input, format: format, request: request)
        recognition = recognizer.recognitionTask(with: request) { @Sendable [weak self] result, error in
            let text = result?.bestTranscription.formattedString
            let final = result?.isFinal == true
            let failed = error != nil
            Task { @MainActor in
                guard let self else { return }
                if let text { self.transcript = text }
                if final || failed {
                    let failedToRecord = failed && self.recording && self.transcript.isEmpty
                    self.finish(error: failedToRecord ? "语音识别失败，请重试。" : nil)
                }
            }
        }
        do {
            try engine.start()
            recording = true
        } catch {
            finish(error: "无法启动麦克风，请检查输入设备。")
        }

        FileHandle.standardInput.readabilityHandler = { [weak self] handle in
            _ = handle.availableData
            handle.readabilityHandler = nil
            Task { @MainActor in self?.stop() }
        }
        Task {
            try? await Task.sleep(for: .seconds(55))
            stop()
        }
    }

    private nonisolated static func installTap(
        on input: AVAudioInputNode, format: AVAudioFormat, request: SFSpeechAudioBufferRecognitionRequest
    ) {
        // AVAudioEngine invokes this callback on its audio thread.
        input.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in
            request.append(buffer)
        }
    }

    private func stop() {
        guard recording else { return }
        recording = false
        engine.stop()
        engine.inputNode.removeTap(onBus: 0)
        request.endAudio()
        Task {
            try? await Task.sleep(for: .seconds(3))
            finish()
        }
    }

    private func finish(error: String? = nil) -> Never {
        if recording { engine.stop() }
        recognition?.cancel()
        let result = error.map { ["error": $0] } ?? ["text": transcript]
        if let data = try? JSONEncoder().encode(result) {
            FileHandle.standardOutput.write(data)
        }
        exit(0)
    }
}

@main
struct ConversationDictationMain {
    static func main() async {
        let dictation = ConversationDictation()
        await dictation.start()
        // Recognition and stdin callbacks finish by exiting the helper.
        await withUnsafeContinuation { (_: UnsafeContinuation<Void, Never>) in }
        withExtendedLifetime(dictation) {}
    }
}