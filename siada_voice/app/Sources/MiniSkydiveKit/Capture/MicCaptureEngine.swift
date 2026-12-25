import AVFoundation
import Foundation

/// Clean-room AVAudioEngine microphone streamer outputting 24 kHz mono PCM16 chunks
/// with macOS hardware Acoustic Echo Cancellation (AEC), automatic raw-mic fallback
/// when virtual audio devices silence VoiceProcessingIO, and route-change auto-recovery.
public final class MicCaptureEngine {
    public var onPCMChunk: ((Data, Float) -> Void)?
    public var onError: ((String) -> Void)?
    public var onRouteChange: (() -> Void)?

    public private(set) var isRunning: Bool = false
    public var isMuted: Bool = false
    public var echoCancellation: Bool = true
    public private(set) var voiceProcessingActive: Bool = false
    public private(set) var isDeliveringZeroSilence: Bool = false

    private var engine = AVAudioEngine()
    private let targetFormat: AVAudioFormat
    private var converter: AVAudioConverter?
    private var monoSourceFormat: AVAudioFormat?
    private var activeInputFormat: AVAudioFormat?
    private var isRequestingPermission: Bool = false
    private var consecutiveZeroBuffers: Int = 0
    private var aecDisabledByFallback: Bool = false
    private var configChangeObserver: NSObjectProtocol?
    private let lock = NSLock()

    public init() {
        self.targetFormat = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: 24_000,
            channels: 1,
            interleaved: true
        )!
    }

    deinit {
        if let obs = configChangeObserver {
            NotificationCenter.default.removeObserver(obs)
        }
    }

    public func start() {
        lock.lock()
        if isRunning {
            lock.unlock()
            return
        }

        let status = AVCaptureDevice.authorizationStatus(for: .audio)
        switch status {
        case .denied, .restricted:
            lock.unlock()
            onError?("Microphone permission denied — enable Siada in System Settings → Privacy & Security → Microphone")
            return
        case .notDetermined:
            if isRequestingPermission {
                lock.unlock()
                return
            }
            isRequestingPermission = true
            lock.unlock()
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                guard let self else { return }
                self.lock.lock()
                self.isRequestingPermission = false
                self.lock.unlock()
                if granted {
                    DispatchQueue.main.async { self.start() }
                } else {
                    self.onError?("Microphone permission denied — enable Siada in System Settings → Privacy & Security → Microphone")
                }
            }
            return
        case .authorized:
            break
        @unknown default:
            break
        }

        let started = startEngineLocked(useAEC: echoCancellation && !aecDisabledByFallback)
        if !started && echoCancellation && !aecDisabledByFallback {
            NSLog("Siada: Retrying microphone capture without VoiceProcessingIO")
            aecDisabledByFallback = true
            _ = startEngineLocked(useAEC: false)
        }
        let ok = isRunning
        lock.unlock()
        if !ok {
            onError?("Microphone engine failed to start — check System Settings → Sound → Input")
        }
    }

    private func startEngineLocked(useAEC: Bool) -> Bool {
        if let obs = configChangeObserver {
            NotificationCenter.default.removeObserver(obs)
            configChangeObserver = nil
        }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()

        // Always allocate a fresh AVAudioEngine so stale/broken CoreAudio graphs never persist
        let freshEngine = AVAudioEngine()
        self.engine = freshEngine
        self.converter = nil
        self.monoSourceFormat = nil
        self.activeInputFormat = nil
        self.voiceProcessingActive = false
        self.consecutiveZeroBuffers = 0
        self.isDeliveringZeroSilence = false

        let inputNode = freshEngine.inputNode
        if useAEC {
            do {
                try inputNode.setVoiceProcessingEnabled(true)
                inputNode.isVoiceProcessingBypassed = false
                inputNode.isVoiceProcessingAGCEnabled = true
                inputNode.voiceProcessingOtherAudioDuckingConfiguration = AVAudioVoiceProcessingOtherAudioDuckingConfiguration(
                    enableAdvancedDucking: false,
                    duckingLevel: .min
                )
                voiceProcessingActive = true
            } catch {
                voiceProcessingActive = false
                NSLog("Siada: VoiceProcessing AEC unavailable (%@); using raw mic", error.localizedDescription)
            }
        }

        let hwFormat = inputNode.outputFormat(forBus: 0)
        let tapFormat: AVAudioFormat? = (hwFormat.sampleRate > 0 && hwFormat.channelCount > 0) ? hwFormat : nil
        if let tf = tapFormat {
            configureConverter(for: tf)
        }

        let tapBufferFrames = AVAudioFrameCount(max(512, Int((tapFormat?.sampleRate ?? 48_000) * 0.04)))
        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: tapBufferFrames, format: tapFormat) { [weak self] buffer, _ in
            self?.processInputBuffer(buffer)
        }

        do {
            freshEngine.prepare()
            try freshEngine.start()
            isRunning = true
            configChangeObserver = NotificationCenter.default.addObserver(
                forName: .AVAudioEngineConfigurationChange,
                object: freshEngine,
                queue: .main
            ) { [weak self] _ in
                self?.handleAudioRouteChange()
            }
            return true
        } catch {
            inputNode.removeTap(onBus: 0)
            freshEngine.stop()
            isRunning = false
            return false
        }
    }

    private func handleAudioRouteChange() {
        lock.lock()
        let wasRunning = isRunning
        lock.unlock()
        guard wasRunning else { return }
        onRouteChange?()
        NSLog("Siada: Audio hardware configuration changed; restarting microphone stream")
        stop()
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { [weak self] in
            self?.start()
        }
    }

    private func fallbackToRawMic() {
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.lock.lock()
            guard self.isRunning, self.voiceProcessingActive, !self.aecDisabledByFallback else {
                self.lock.unlock()
                return
            }
            NSLog("Siada: VoiceProcessingIO delivered silent zeros; switching automatically to raw microphone")
            self.aecDisabledByFallback = true
            self.isRunning = false
            _ = self.startEngineLocked(useAEC: false)
            self.lock.unlock()
        }
    }

    public func stop() {
        lock.lock()
        defer { lock.unlock() }
        if let obs = configChangeObserver {
            NotificationCenter.default.removeObserver(obs)
            configChangeObserver = nil
        }
        guard isRunning else { return }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        isRunning = false
    }

    private func configureConverter(for input: AVAudioFormat) {
        // Apple Silicon VoiceProcessingIO and multi-channel audio interfaces expose >1 deinterleaved
        // Float32 channels without a channel layout; extract the active mono channel first.
        if input.channelCount > 1,
           input.commonFormat == .pcmFormatFloat32,
           !input.isInterleaved,
           let mono = AVAudioFormat(standardFormatWithSampleRate: input.sampleRate, channels: 1),
           let conv = AVAudioConverter(from: mono, to: targetFormat) {
            activeInputFormat = input
            monoSourceFormat = mono
            converter = conv
            return
        }
        if let conv = AVAudioConverter(from: input, to: targetFormat) {
            if input.channelCount > 1 {
                conv.channelMap = [0]
            }
            activeInputFormat = input
            monoSourceFormat = nil
            converter = conv
        }
    }

    private func processInputBuffer(_ inputBuffer: AVAudioPCMBuffer) {
        guard !isMuted else {
            onPCMChunk?(Data(), 0)
            return
        }
        if converter == nil || activeInputFormat != inputBuffer.format {
            configureConverter(for: inputBuffer.format)
        }
        guard let converter else { return }

        var source = inputBuffer
        if let monoFmt = monoSourceFormat,
           let src = inputBuffer.floatChannelData,
           inputBuffer.frameLength > 0,
           let monoBuf = AVAudioPCMBuffer(pcmFormat: monoFmt, frameCapacity: inputBuffer.frameLength),
           let dst = monoBuf.floatChannelData {
            monoBuf.frameLength = inputBuffer.frameLength
            let chCount = Int(inputBuffer.format.channelCount)
            let frameLen = Int(inputBuffer.frameLength)
            // Pick channel 0 when active, or automatically select the loudest non-zero channel
            var bestCh = 0
            var bestPeak: Float = 0
            let probeCount = min(frameLen, 128)
            for c in 0..<max(1, chCount) {
                var peak: Float = 0
                for i in 0..<probeCount {
                    let v = abs(src[c][i])
                    if v > peak { peak = v }
                }
                if peak > bestPeak {
                    bestPeak = peak
                    bestCh = c
                    if c == 0 && peak > 1e-5 { break }
                }
            }
            memcpy(dst[0], src[bestCh], frameLen * MemoryLayout<Float>.size)
            source = monoBuf
        }

        let ratio = targetFormat.sampleRate / max(1.0, source.format.sampleRate)
        let capacity = AVAudioFrameCount(max(256, Int(ceil(Double(source.frameLength) * ratio)) + 64))
        guard let outBuffer = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: capacity) else { return }

        var supplied = false
        var convError: NSError?
        let status = converter.convert(to: outBuffer, error: &convError) { _, outStatus in
            if supplied {
                outStatus.pointee = .noDataNow
                return nil
            }
            supplied = true
            outStatus.pointee = .haveData
            return source
        }

        guard status != .error, convError == nil, outBuffer.frameLength > 0,
              let channelPtr = outBuffer.int16ChannelData?[0] else {
            return
        }

        let sampleCount = Int(outBuffer.frameLength)
        let byteCount = sampleCount * MemoryLayout<Int16>.size
        let pcmData = Data(bytes: channelPtr, count: byteCount)

        var sumSq: Double = 0
        for i in 0..<sampleCount {
            let s = Double(channelPtr[i]) / 32768.0
            sumSq += s * s
        }
        if sumSq == 0 {
            consecutiveZeroBuffers += 1
            if voiceProcessingActive && !aecDisabledByFallback && consecutiveZeroBuffers == 35 {
                // Virtual audio drivers (ToDesk/Sunlogin/Tencent Meeting/HDMI) can zero out VoiceProcessingIO;
                // automatically switch to raw mic capture instead of staying silent!
                fallbackToRawMic()
                return
            }
            if consecutiveZeroBuffers == 75 {
                isDeliveringZeroSilence = true
                NSLog("Siada: Microphone input delivered 75 consecutive silent buffers (check System Settings -> Sound -> Input)")
            }
        } else {
            consecutiveZeroBuffers = 0
            if isDeliveringZeroSilence {
                isDeliveringZeroSilence = false
            }
        }
        let rms = sqrt(sumSq / Double(max(1, sampleCount)))
        // Boost gently into visual 0...1 range
        let visualLevel = Float(min(1.0, rms * 6.5))

        onPCMChunk?(pcmData, visualLevel)
    }
}
