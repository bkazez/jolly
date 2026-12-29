import AVFoundation
import Foundation
#if os(iOS)
import Speech
#endif

public enum DrivePermissionStatus: Equatable, Sendable {
    case granted
    case denied(String)
}

@MainActor
public protocol DriveAudioSessionControlling: AnyObject {
    /// Exclusive `.playback` (no `.mixWithOthers`) — pauses Apple Podcasts / Overcast / Spotify
    /// AND guarantees **full-fidelity stereo A2DP / CarPlay audio** for music clip evaluation
    /// (never 16 kHz mono HFP SCO!).
    func activateForHighFidelityMusic() throws
    /// `.playAndRecord` + `.voiceChat` (hardware AEC) — pauses podcasts and enables
    /// **full-duplex TTS + mic barge-in** for reading Jolly `for-ben` items and listening
    /// for spoken verdicts/replies.
    func activateForFullDuplexVoice() throws
    /// Deactivate with `.notifyOthersOnDeactivation` so Apple Podcasts / Overcast / Spotify
    /// automatically resume at full volume.
    func deactivateAndNotifyOthers()
    /// Background keepalive via silent `.playback` + `.mixWithOthers` ONLY while backgrounded
    /// & idle so polling stays alive without interrupting podcasts or claiming Now Playing.
    func startBackgroundKeepalive()
    func stopBackgroundKeepalive()
}

@MainActor
public protocol DriveSpeechSynthesizing: AnyObject {
    func speak(_ text: String) async
    func stopSpeaking()
}

@MainActor
public protocol DriveSpeechRecognizing: AnyObject {
    func requestPermissions() async -> DrivePermissionStatus
    /// Listen after speech has finished (standard post-prompt listening).
    func listen(contextualStrings: [String], onPartial: @escaping @MainActor (String) -> Void) async -> String?
    /// Listen concurrently with TTS in `.voiceChat` full-duplex mode.
    /// Calls `onBargeIn()` the moment genuine non-echo user speech or a control command is heard!
    func listenWithBargeIn(spokenText: String,
                           isTextBrief: Bool,
                           contextualStrings: [String],
                           onPartial: @escaping @MainActor (String) -> Void,
                           onBargeIn: @escaping @MainActor () -> Void) async -> String?
    /// Signals that concurrent TTS finished normally, starting the post-speech response timeout.
    func markSpeechFinished()
    func stopListening()
}

@MainActor
public protocol DriveAudioPlayer: AnyObject {
    var isPlaying: Bool { get }
    var position: Double { get }
    var failure: String? { get }
    func playComparisonOption(itemId: String, groupId: String, label: String, startSeconds: Double)
    func playStandaloneTrack(itemId: String, trackId: String, startSeconds: Double)
    func stopPlayback()
}

@MainActor
public protocol DriveItemProvider: AnyObject {
    func fetchItems(scope: DriveModeScope) async throws -> [DriveItem]
    func resolve(item: DriveItem, resolution: DriveItemResolution) async throws
}

// MARK: - Production iOS Implementations

#if os(iOS)

/// Manages `AVAudioSession` transitions cleanly between:
/// - **Idle:** deactivated with `.notifyOthersOnDeactivation` (podcasts play untouched).
/// - **Music playback (Option A / B):** exclusive `.playback` / `.default` (full-fidelity stereo A2DP!).
/// - **Jolly text reading & voice replies:** `.playAndRecord` / `.voiceChat` (hardware AEC full-duplex barge-in!).
/// - **Background idle:** silent WAV loop on `.playback` + `.mixWithOthers` (keeps polling alive without pausing podcasts).
@MainActor
public final class SystemDriveAudioSession: DriveAudioSessionControlling {
    private let onClearNowPlaying: () -> Void
    private var keepalivePlayer: AVAudioPlayer?
    private let playbackIOBufferDuration: TimeInterval

    public init(playbackIOBufferDuration: TimeInterval = 2048.0 / 48000.0,
                onClearNowPlaying: @escaping () -> Void = {}) {
        self.playbackIOBufferDuration = playbackIOBufferDuration
        self.onClearNowPlaying = onClearNowPlaying
    }

    public func activateForHighFidelityMusic() throws {
        stopBackgroundKeepalive()
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.playback, mode: .default, options: [])
        try? session.setPreferredIOBufferDuration(playbackIOBufferDuration)
        try session.setActive(true)
    }

    public func activateForFullDuplexVoice() throws {
        stopBackgroundKeepalive()
        let session = AVAudioSession.sharedInstance()
        // `.voiceChat` enables Apple's hardware Acoustic Echo Cancellation (AEC)
        // so `AVSpeechSynthesizer` output is cancelled from `AVAudioEngine.inputNode`,
        // allowing true full-duplex barge-in while reading Jolly items!
        try session.setCategory(
            .playAndRecord,
            mode: .voiceChat,
            options: [.allowBluetoothHFP, .defaultToSpeaker]
        )
        try session.setActive(true)
    }

    public func deactivateAndNotifyOthers() {
        stopBackgroundKeepalive()
        onClearNowPlaying()
        try? AVAudioSession.sharedInstance().setActive(false, options: [.notifyOthersOnDeactivation])
    }

    public func startBackgroundKeepalive() {
        guard keepalivePlayer?.isPlaying != true else { return }
        let session = AVAudioSession.sharedInstance()
        do {
            try session.setCategory(.playback, mode: .default, options: [.mixWithOthers])
            try session.setActive(true)
            let player = try AVAudioPlayer(data: Self.silentWavData)
            player.numberOfLoops = -1
            player.volume = 1.0
            player.prepareToPlay()
            player.play()
            keepalivePlayer = player
        } catch {
            keepalivePlayer = nil
        }
    }

    public func stopBackgroundKeepalive() {
        keepalivePlayer?.stop()
        keepalivePlayer = nil
    }

    private static let silentWavData: Data = {
        let sampleRate: UInt32 = 8000
        let channels: UInt16 = 1
        let bitsPerSample: UInt16 = 16
        let numSamples: UInt32 = sampleRate
        let dataSize: UInt32 = numSamples * UInt32(channels) * UInt32(bitsPerSample / 8)
        let chunkSize: UInt32 = 36 + dataSize
        let byteRate: UInt32 = sampleRate * UInt32(channels) * UInt32(bitsPerSample / 8)
        let blockAlign: UInt16 = channels * (bitsPerSample / 8)

        var data = Data()
        data.reserveCapacity(Int(44 + dataSize))
        func appendLE<T: FixedWidthInteger>(_ value: T) {
            var le = value.littleEndian
            withUnsafeBytes(of: &le) { data.append(contentsOf: $0) }
        }
        data.append(contentsOf: "RIFF".utf8)
        appendLE(chunkSize)
        data.append(contentsOf: "WAVE".utf8)
        data.append(contentsOf: "fmt ".utf8)
        appendLE(UInt32(16))
        appendLE(UInt16(1))
        appendLE(channels)
        appendLE(sampleRate)
        appendLE(byteRate)
        appendLE(blockAlign)
        appendLE(bitsPerSample)
        data.append(contentsOf: "data".utf8)
        appendLE(dataSize)
        data.append(Data(count: Int(dataSize)))
        return data
    }()
}

@MainActor
public final class SystemDriveSpeechSynthesizer: NSObject, DriveSpeechSynthesizing, AVSpeechSynthesizerDelegate {
    private let synthesizer = AVSpeechSynthesizer()
    private var continuation: CheckedContinuation<Void, Never>?

    public override init() {
        super.init()
        synthesizer.delegate = self
        // Share the app's active `.voiceChat` / `.playback` audio session so hardware AEC
        // cancels TTS from the mic during full-duplex barge-in.
        synthesizer.usesApplicationAudioSession = true
    }

    public func speak(_ text: String) async {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        stopSpeaking()

        let utterance = AVSpeechUtterance(string: trimmed)
        utterance.voice = Self.preferredVoice()
        utterance.rate = min(AVSpeechUtteranceMaximumSpeechRate, AVSpeechUtteranceDefaultSpeechRate * 1.05)
        utterance.preUtteranceDelay = 0.04
        utterance.postUtteranceDelay = 0.10

        await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
                self.continuation = cont
                self.synthesizer.speak(utterance)
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.stopSpeaking()
            }
        }
    }

    public func stopSpeaking() {
        if synthesizer.isSpeaking || synthesizer.isPaused {
            synthesizer.stopSpeaking(at: .immediate)
        }
        finishContinuation()
    }

    private func finishContinuation() {
        let cont = continuation
        continuation = nil
        cont?.resume()
    }

    private static func preferredVoice() -> AVSpeechSynthesisVoice? {
        let voices = AVSpeechSynthesisVoice.speechVoices().filter {
            $0.language.lowercased().hasPrefix("en-us")
        }
        if let best = voices.sorted(by: { $0.quality.rawValue > $1.quality.rawValue }).first {
            return best
        }
        return AVSpeechSynthesisVoice(language: "en-US")
    }

    public nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        Task { @MainActor in self.finishContinuation() }
    }

    public nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        Task { @MainActor in self.finishContinuation() }
    }
}

@MainActor
public final class SystemDriveSpeechRecognizer: DriveSpeechRecognizing {
    private var audioEngine: AVAudioEngine?
    private var recognitionRequest: SFSpeechAudioBufferRecognitionRequest?
    private var recognitionTask: SFSpeechRecognitionTask?
    private var silenceTimer: Task<Void, Never>?
    private var maxTimer: Task<Void, Never>?
    private var activeFinish: ((String?) -> Void)?
    private var speechFinishedHandler: (() -> Void)?

    private let trailingSilenceSeconds: Double = 2.0
    private let quickCommandSilenceSeconds: Double = 0.75
    private let maxListenSeconds: Double = 14.0

    public init() {}

    public func requestPermissions() async -> DrivePermissionStatus {
        let micGranted = await AVAudioApplication.requestRecordPermission()
        guard micGranted else {
            return .denied("Microphone access is off. Enable it in Settings or use the tap buttons below.")
        }

        let speechStatus: SFSpeechRecognizerAuthorizationStatus = await withCheckedContinuation { cont in
            SFSpeechRecognizer.requestAuthorization { status in
                cont.resume(returning: status)
            }
        }
        switch speechStatus {
        case .authorized:
            return .granted
        case .denied, .restricted:
            return .denied("Speech recognition is off. Enable it in Settings or use the tap buttons below.")
        case .notDetermined:
            return .denied("Speech recognition permission was not granted.")
        @unknown default:
            return .denied("Speech recognition is unavailable.")
        }
    }

    public func listen(contextualStrings: [String], onPartial: @escaping @MainActor (String) -> Void) async -> String? {
        await runRecognition(
            spokenTextForEchoFilter: nil,
            isTextBrief: false,
            contextualStrings: contextualStrings,
            onPartial: onPartial,
            onBargeIn: nil
        )
    }

    public func listenWithBargeIn(spokenText: String,
                                  isTextBrief: Bool,
                                  contextualStrings: [String],
                                  onPartial: @escaping @MainActor (String) -> Void,
                                  onBargeIn: @escaping @MainActor () -> Void) async -> String? {
        await runRecognition(
            spokenTextForEchoFilter: spokenText,
            isTextBrief: isTextBrief,
            contextualStrings: contextualStrings,
            onPartial: onPartial,
            onBargeIn: onBargeIn
        )
    }

    public func markSpeechFinished() {
        let handler = speechFinishedHandler
        speechFinishedHandler = nil
        handler?()
    }

    public func stopListening() {
        let finish = activeFinish
        activeFinish = nil
        speechFinishedHandler = nil
        cleanupEngine()
        finish?(nil)
    }

    private func runRecognition(spokenTextForEchoFilter: String?,
                                isTextBrief: Bool,
                                contextualStrings: [String],
                                onPartial: @escaping @MainActor (String) -> Void,
                                onBargeIn: (@MainActor () -> Void)?) async -> String? {
        stopListening()

        guard let recognizer = SFSpeechRecognizer(locale: Locale(identifier: "en-US")),
              recognizer.isAvailable else {
            return nil
        }

        // Bluetooth car head units can take ~150-250 ms to negotiate HFP input format
        // right after switching from A2DP `.playback` to `.playAndRecord`.
        let routeOutputs = AVAudioSession.sharedInstance().currentRoute.outputs
        let isBluetooth = routeOutputs.contains {
            $0.portType == .bluetoothHFP || $0.portType == .bluetoothA2DP || $0.portType == .bluetoothLE || $0.portType == .carAudio
        }
        if isBluetooth {
            try? await Task.sleep(nanoseconds: 200_000_000)
        }
        guard !Task.isCancelled else { return nil }

        return await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<String?, Never>) in
                var resolved = false
                var latestTranscript = ""
                var ttsStillSpeaking = (spokenTextForEchoFilter != nil)
                var didBargeIn = false

                let finish: (String?) -> Void = { [weak self] result in
                    guard !resolved else { return }
                    resolved = true
                    self?.cleanupEngine()
                    self?.activeFinish = nil
                    self?.speechFinishedHandler = nil
                    let clean = result?.trimmingCharacters(in: .whitespacesAndNewlines)
                    cont.resume(returning: (clean?.isEmpty == false) ? clean : nil)
                }
                self.activeFinish = finish

                let armMaxTimeout: () -> Void = { [weak self] in
                    guard let self, !resolved else { return }
                    self.maxTimer?.cancel()
                    self.maxTimer = Task { [weak self] in
                        let secs = self?.maxListenSeconds ?? 14.0
                        try? await Task.sleep(nanoseconds: UInt64(secs * 1_000_000_000))
                        guard !Task.isCancelled else { return }
                        finish(latestTranscript)
                    }
                }

                if ttsStillSpeaking {
                    self.speechFinishedHandler = {
                        ttsStillSpeaking = false
                        armMaxTimeout()
                    }
                } else {
                    armMaxTimeout()
                }

                let engine = AVAudioEngine()
                let inputNode = engine.inputNode
                let format = inputNode.outputFormat(forBus: 0)
                guard format.sampleRate > 0, format.channelCount > 0 else {
                    finish(nil)
                    return
                }

                let request = SFSpeechAudioBufferRecognitionRequest()
                request.shouldReportPartialResults = true
                request.contextualStrings = contextualStrings
                request.taskHint = .dictation
                if #available(iOS 16.0, *) {
                    request.addsPunctuation = false
                }

                self.audioEngine = engine
                self.recognitionRequest = request

                inputNode.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in
                    request.append(buffer)
                }

                engine.prepare()
                do {
                    try engine.start()
                } catch {
                    finish(nil)
                    return
                }

                self.recognitionTask = recognizer.recognitionTask(with: request) { [weak self] result, error in
                    Task { @MainActor in
                        guard let self, !resolved else { return }
                        if let result {
                            let text = result.bestTranscription.formattedString
                            if !text.isEmpty {
                                if ttsStillSpeaking, let spoken = spokenTextForEchoFilter {
                                    switch DriveCommandParser.evaluateBargeIn(partial: text, spokenText: spoken, isTextBrief: isTextBrief) {
                                    case .ignore:
                                        return
                                    case .instantControl:
                                        didBargeIn = true
                                        ttsStillSpeaking = false
                                        onBargeIn?()
                                        latestTranscript = text
                                        onPartial(text)
                                        finish(text)
                                        return
                                    case .userSpeech:
                                        if !didBargeIn {
                                            didBargeIn = true
                                            ttsStillSpeaking = false
                                            onBargeIn?()
                                            armMaxTimeout()
                                        }
                                        latestTranscript = text
                                        onPartial(text)
                                        self.armSilenceTimer(for: text, isTextBrief: isTextBrief) { finish(latestTranscript) }
                                    }
                                } else {
                                    latestTranscript = text
                                    onPartial(text)
                                    self.armSilenceTimer(for: text, isTextBrief: isTextBrief) { finish(latestTranscript) }
                                }
                            }
                            if result.isFinal && !ttsStillSpeaking {
                                finish(latestTranscript)
                                return
                            }
                        }
                        if error != nil && !ttsStillSpeaking {
                            finish(latestTranscript)
                        }
                    }
                }
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.stopListening()
            }
        }
    }

    private func armSilenceTimer(for partial: String, isTextBrief: Bool, onSilence: @escaping @MainActor () -> Void) {
        silenceTimer?.cancel()
        let parsed = DriveCommandParser.parse(partial, availableLabels: ["A", "B", "C"], isBlindComparison: !isTextBrief, isTextBrief: isTextBrief)
        let delay: Double
        switch parsed {
        case .stopDrivingMode, .skip, .dismiss, .replayAll, .replayOption:
            delay = quickCommandSilenceSeconds
        default:
            delay = trailingSilenceSeconds
        }
        silenceTimer = Task {
            try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
            guard !Task.isCancelled else { return }
            onSilence()
        }
    }

    private func cleanupEngine() {
        silenceTimer?.cancel()
        silenceTimer = nil
        maxTimer?.cancel()
        maxTimer = nil

        if let engine = audioEngine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
        }
        audioEngine = nil

        recognitionRequest?.endAudio()
        recognitionRequest = nil

        recognitionTask?.cancel()
        recognitionTask = nil
    }
}

#endif
