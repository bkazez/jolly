import AVFoundation
import Foundation
#if os(iOS)
import UIKit
#endif

public enum DriveChimeKind: Equatable, Sendable {
    /// Subtle warm ascending confirmation tone (replaces robotic "Reply sent", #7972).
    case sent
    /// Soft single-note ready cue when mic opens for Talk to Overlord.
    case ready
    /// Gentle descending tone on skip/dismiss.
    case dismissed
}

public enum DrivePermissionStatus: Equatable, Sendable {
    case granted
    case denied(String)
}

/// Outcome of a single Whisper voice-capture turn.
public enum DriveListenResult: Equatable, Sendable {
    case transcript(String)
    /// User stayed quiet past initial timeout or Whisper returned no words.
    case noSpeech
    /// Network or transcription error (never treated as skip).
    case error(String)
    /// Stopped programmatically (e.g. button tap, incoming item, or Driving Mode ended).
    case cancelled
}

@MainActor
public protocol DriveAudioSessionControlling: AnyObject {
    /// Exclusive `.playback` (no `.mixWithOthers`) — pauses Apple Podcasts / Overcast / Spotify
    /// AND guarantees full-fidelity stereo A2DP / CarPlay audio for both music clips and
    /// background-safe TTS playback (never 16 kHz mono HFP!).
    func activateForHighFidelityMusic() throws
    /// `.playAndRecord` + `.voiceChat` — ONLY activated in foreground AFTER TTS/music
    /// has completely finished, to capture voice audio for Whisper STT.
    func activateForVoiceCapture() throws
    /// Deactivate with `.notifyOthersOnDeactivation` using bounded retry/backoff on
    /// `AVAudioSession.ErrorCode.isBusy` so podcasts auto-resume reliably.
    @discardableResult
    func deactivateAndNotifyOthers() async -> Bool
    /// Fire-and-forget deactivation for synchronous teardown (`stop()`).
    func deactivateAndNotifyOthersSync()
    /// Background keepalive via silent `.playback` + `.mixWithOthers` ONLY while backgrounded
    /// & idle (after confirmed deactivation + CarPlay/Bluetooth resume delay).
    func startBackgroundKeepalive()
    func stopBackgroundKeepalive()
    /// Holds a short OS background task assertion across the 3.5-4.0s deactivation-to-keepalive
    /// gap so screen lock / display sleep cannot suspend the app before keepalive starts (#7992).
    func beginBackgroundTransitionAssertion()
    func endBackgroundTransitionAssertion()
}

@MainActor
public protocol DriveSpeechSynthesizing: AnyObject {
    /// Speak `text` audibly and return `true` ONLY when audio actually played to completion.
    /// Returns `false` if playback was blocked (e.g. by iOS background audio rules) or cancelled.
    @discardableResult
    func speak(_ text: String) async -> Bool
    /// Play a subtle acoustic chime instead of robotic meta-narration ("Reply sent", #7972).
    func playSoftChime(_ kind: DriveChimeKind) async
    func stopSpeaking()
}

@MainActor
public protocol DriveSpeechRecognizing: AnyObject {
    func requestPermissions() async -> DrivePermissionStatus
    /// Record speech with local VAD + trailing pause tolerance, then transcribe via Whisper.
    func listen(initialTimeoutSeconds: Double,
                trailingSilenceSeconds: Double,
                maxDurationSeconds: Double,
                onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult
    /// Stop recording early and transcribe whatever audio was already captured (e.g. "Send" tap).
    func finishEarlyAndTranscribe()
    /// Abort recording immediately without transcribing (returns `.cancelled`).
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
    func postMessageToOverlord(_ body: String) async throws
}

// MARK: - Production iOS Implementations

#if os(iOS)

/// Manages `AVAudioSession` transitions cleanly between:
/// - **Idle:** deactivated with `.notifyOthersOnDeactivation` (retried until confirmed so podcasts auto-resume).
/// - **Music & TTS playback:** exclusive `.playback` / `.default` (pauses podcasts even from background, full-fidelity stereo A2DP).
/// - **Voice capture (foreground only, strictly after TTS finishes):** `.playAndRecord` / `.voiceChat`.
/// - **Background idle:** silent WAV loop on `.playback` + `.mixWithOthers` started only >= 3.5s after confirmed deactivation.
@MainActor
public final class SystemDriveAudioSession: DriveAudioSessionControlling {
    private let onClearNowPlaying: () -> Void
    private var keepalivePlayer: AVAudioPlayer?
    private var keepaliveIntended = false
    private var interruptionObserver: NSObjectProtocol?
    private var bgTaskId: UIBackgroundTaskIdentifier = .invalid
    private var deactivationTask: Task<Void, Never>?
    private let playbackIOBufferDuration: TimeInterval

    public init(playbackIOBufferDuration: TimeInterval = 2048.0 / 48000.0,
                onClearNowPlaying: @escaping () -> Void = {}) {
        self.playbackIOBufferDuration = playbackIOBufferDuration
        self.onClearNowPlaying = onClearNowPlaying
        self.interruptionObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.interruptionNotification,
            object: AVAudioSession.sharedInstance(),
            queue: .main
        ) { [weak self] note in
            let rawType = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt ?? 0
            Task { @MainActor [weak self] in
                guard let self, self.keepaliveIntended else { return }
                if AVAudioSession.InterruptionType(rawValue: rawType) == .ended,
                   self.keepalivePlayer?.isPlaying != true {
                    self.startBackgroundKeepalive()
                }
            }
        }
    }

    deinit {
        if let obs = interruptionObserver {
            NotificationCenter.default.removeObserver(obs)
        }
    }

    public func beginBackgroundTransitionAssertion() {
        guard bgTaskId == .invalid else { return }
        bgTaskId = UIApplication.shared.beginBackgroundTask(withName: "JollyDriveKeepaliveBridge") { [weak self] in
            Task { @MainActor [weak self] in
                self?.endBackgroundTransitionAssertion()
            }
        }
    }

    public func endBackgroundTransitionAssertion() {
        guard bgTaskId != .invalid else { return }
        let id = bgTaskId
        bgTaskId = .invalid
        UIApplication.shared.endBackgroundTask(id)
    }

    public func activateForHighFidelityMusic() throws {
        deactivationTask?.cancel()
        deactivationTask = nil
        endBackgroundTransitionAssertion()
        stopBackgroundKeepalive()
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.playback, mode: .default, options: [])
        try? session.setPreferredIOBufferDuration(playbackIOBufferDuration)
        try session.setActive(true)
    }

    public func activateForVoiceCapture() throws {
        deactivationTask?.cancel()
        deactivationTask = nil
        endBackgroundTransitionAssertion()
        stopBackgroundKeepalive()
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(
            .playAndRecord,
            mode: .voiceChat,
            options: [.allowBluetoothHFP, .defaultToSpeaker]
        )
        try session.setActive(true)
    }

    @discardableResult
    public func deactivateAndNotifyOthers() async -> Bool {
        deactivationTask?.cancel()
        deactivationTask = nil
        stopBackgroundKeepalive()
        onClearNowPlaying()

        // CoreAudio/AVAudioEngine teardown takes a brief moment after engine.stop()/reset().
        // Retry boundedly on `AVAudioSession.ErrorCode.isBusy` until iOS confirms deactivation
        // so `.notifyOthersOnDeactivation` actually reaches Apple Podcasts / Overcast (#7876).
        let backoffMs: [UInt64] = [0, 60, 100, 150, 200, 250, 300, 350]
        let session = AVAudioSession.sharedInstance()
        for delayMs in backoffMs {
            if Task.isCancelled { return false }
            if delayMs > 0 {
                try? await Task.sleep(nanoseconds: delayMs * 1_000_000)
                if Task.isCancelled { return false }
            }
            do {
                try session.setActive(false, options: [.notifyOthersOnDeactivation])
                return true
            } catch {
                // Retry on busy or transient deactivation errors.
                continue
            }
        }
        return false
    }

    public func deactivateAndNotifyOthersSync() {
        deactivationTask?.cancel()
        endBackgroundTransitionAssertion()
        stopBackgroundKeepalive()
        onClearNowPlaying()
        deactivationTask = Task { @MainActor [weak self] in
            _ = await self?.deactivateAndNotifyOthers()
        }
    }

    public func startBackgroundKeepalive() {
        deactivationTask?.cancel()
        deactivationTask = nil
        keepaliveIntended = true
        if keepalivePlayer?.isPlaying == true {
            endBackgroundTransitionAssertion()
            return
        }
        let session = AVAudioSession.sharedInstance()
        do {
            try session.setCategory(.playback, mode: .default, options: [.mixWithOthers])
            try session.setActive(true)
            let player = try AVAudioPlayer(data: Self.silentWavData)
            player.numberOfLoops = -1
            // MUST stay at volume 1.0 (digital-silence PCM): iOS suspends background audio
            // sessions whose AVAudioPlayer volume is 0.0 on screen lock (#7992)!
            player.volume = 1.0
            player.prepareToPlay()
            if player.play() {
                keepalivePlayer = player
            } else {
                keepalivePlayer = nil
            }
        } catch {
            keepalivePlayer = nil
        }
        endBackgroundTransitionAssertion()
    }

    public func stopBackgroundKeepalive() {
        keepaliveIntended = false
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

/// Pre-renders TTS via `AVSpeechSynthesizer.write` and plays it through `AVAudioPlayer`
/// at a calm, ear-friendly level (`-26 dBFS` RMS, well below `-18 LUFS` music) so:
/// 1. Background `.playback` reliably interrupts Apple Podcasts / Overcast (#7902).
/// 2. Utterance-identity + monotonic tokens eliminate the Repeat cancel-race (#7922).
/// 3. `speak()` returns `true` ONLY if audio genuinely played audibly.
@MainActor
public final class SystemDriveSpeechSynthesizer: NSObject, DriveSpeechSynthesizing, AVSpeechSynthesizerDelegate, AVAudioPlayerDelegate {
    private let synthesizer = AVSpeechSynthesizer()
    private let writerSynthesizer = AVSpeechSynthesizer()
    private let writerDelegate = SpeechWriterDelegate()
    private var activeToken: UInt64 = 0
    private var activePlayer: AVAudioPlayer?
    private var activeUtterance: AVSpeechUtterance?
    private var didStartActiveUtterance = false
    private var continuation: CheckedContinuation<Bool, Never>?
    private var cancelActiveRender: (() -> Void)?
    private var startupWatchdog: Task<Void, Never>?

    /// Target RMS level for rendered TTS PCM so speech sits calmly below `-18 LUFS` music (#7624).
    private let targetSpeechRmsDb: Double
    private let fallbackUtteranceVolume: Float

    public init(targetSpeechRmsDb: Double = -26.0, fallbackUtteranceVolume: Float = 0.35) {
        self.targetSpeechRmsDb = targetSpeechRmsDb
        self.fallbackUtteranceVolume = max(0.05, min(1.0, fallbackUtteranceVolume))
        super.init()
        synthesizer.delegate = self
        synthesizer.usesApplicationAudioSession = true
        writerSynthesizer.delegate = writerDelegate
    }

    @discardableResult
    public func speak(_ text: String) async -> Bool {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return true }
        stopSpeaking()

        activeToken &+= 1
        let token = activeToken
        let chunks = Self.splitForSpeechChunks(trimmed, maxChunkChars: 260)
        var playedAny = false

        for chunk in chunks {
            guard token == activeToken, !Task.isCancelled else { return false }
            let ok = await speakSingleChunk(chunk, token: token)
            if !ok {
                return false
            }
            playedAny = true
        }
        return playedAny && token == activeToken && !Task.isCancelled
    }

    public func playSoftChime(_ kind: DriveChimeKind) async {
        stopSpeaking()
        activeToken &+= 1
        let token = activeToken
        let wav = DriveChimeSynthesizer.wav(for: kind)
        _ = await playWAV(wav, token: token)
    }

    public func stopSpeaking() {
        activeToken &+= 1
        startupWatchdog?.cancel()
        startupWatchdog = nil

        if let player = activePlayer {
            player.delegate = nil
            player.stop()
            activePlayer = nil
        }

        // Clear activeUtterance BEFORE calling stopSpeaking so any asynchronous
        // `didCancel` callback from the old utterance is guaranteed to be ignored (#7922).
        activeUtterance = nil
        didStartActiveUtterance = false
        let cancelRender = cancelActiveRender
        cancelActiveRender = nil
        cancelRender?()
        if synthesizer.isSpeaking || synthesizer.isPaused {
            synthesizer.stopSpeaking(at: .immediate)
        }
        if writerSynthesizer.isSpeaking || writerSynthesizer.isPaused {
            writerSynthesizer.stopSpeaking(at: .immediate)
        }
        finishContinuation(played: false)
    }

    private func speakSingleChunk(_ text: String, token: UInt64) async -> Bool {
        // Primary path: pre-render PCM buffer via AVSpeechSynthesizer.write and play via AVAudioPlayer
        // on the exclusive `.playback` session so iOS reliably pauses background podcasts AND applies
        // exact calm RMS leveling.
        if let wavData = await renderChunkToWAV(text: text, token: token),
           token == activeToken, !Task.isCancelled {
            return await playWAV(wavData, token: token)
        }

        guard token == activeToken, !Task.isCancelled else { return false }
        return await speakDirectFallback(text: text, token: token)
    }

    private func renderChunkToWAV(text: String, token: UInt64) async -> Data? {
        let utterance = makeUtterance(text, volume: 1.0)
        let collector = SpeechBufferCollector()

        let rawSamples: (samples: [Float], sampleRate: Double)? = await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<([Float], Double)?, Never>) in
                let timeout = Task { @MainActor [weak self] in
                    try? await Task.sleep(nanoseconds: 3_500_000_000)
                    guard !Task.isCancelled else { return }
                    self?.writerDelegate.clear(utterance: utterance)
                    if collector.claimFinish() {
                        if collector.hasSamples {
                            cont.resume(returning: collector.snapshot())
                        } else {
                            self?.writerSynthesizer.stopSpeaking(at: .immediate)
                            cont.resume(returning: nil)
                        }
                    }
                }
                let finishOnce: (([Float], Double)?) -> Void = { [weak self] result in
                    timeout.cancel()
                    self?.writerDelegate.clear(utterance: utterance)
                    if collector.claimFinish() {
                        cont.resume(returning: result)
                    }
                }
                self.cancelActiveRender = {
                    finishOnce(nil)
                }
                self.writerDelegate.register(utterance: utterance) { cancelled in
                    finishOnce(cancelled ? nil : collector.snapshot())
                }
                self.writerSynthesizer.write(utterance) { buffer in
                    guard let pcm = buffer as? AVAudioPCMBuffer else { return }
                    if pcm.frameLength == 0 {
                        // Some iOS builds emit a 0-frame priming buffer before audio begins;
                        // only treat 0-frame as EOF once samples have arrived (didFinish also fires).
                        if collector.hasSamples {
                            finishOnce(collector.snapshot())
                        }
                        return
                    }
                    collector.append(pcm)
                }
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.cancelActiveRender?()
                self?.cancelActiveRender = nil
                self?.writerSynthesizer.stopSpeaking(at: .immediate)
            }
        }
        self.cancelActiveRender = nil

        guard token == activeToken, !Task.isCancelled,
              let (samples, sampleRate) = rawSamples,
              !samples.isEmpty, sampleRate > 0 else {
            return nil
        }

        return Self.encodeNormalizedWAV(
            samples: samples,
            sampleRate: sampleRate,
            targetRmsDb: targetSpeechRmsDb,
            peakCeilingDb: -12.0
        )
    }

    private func playWAV(_ data: Data, token: UInt64) async -> Bool {
        guard token == activeToken, !Task.isCancelled else { return false }
        let player: AVAudioPlayer
        do {
            player = try AVAudioPlayer(data: data)
        } catch {
            return false
        }
        player.delegate = self
        player.volume = 1.0
        guard player.prepareToPlay() else { return false }
        activePlayer = player

        return await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<Bool, Never>) in
                guard token == self.activeToken else {
                    player.delegate = nil
                    cont.resume(returning: false)
                    return
                }
                self.continuation = cont
                if !player.play() {
                    self.activePlayer = nil
                    player.delegate = nil
                    self.finishContinuation(played: false)
                }
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.stopSpeaking()
            }
        }
    }

    private func speakDirectFallback(text: String, token: UInt64) async -> Bool {
        guard token == activeToken, !Task.isCancelled else { return false }
        let utterance = makeUtterance(text, volume: fallbackUtteranceVolume)
        activeUtterance = utterance
        didStartActiveUtterance = false

        return await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<Bool, Never>) in
                guard token == self.activeToken else {
                    cont.resume(returning: false)
                    return
                }
                self.continuation = cont
                self.startupWatchdog?.cancel()
                self.startupWatchdog = Task { @MainActor [weak self] in
                    try? await Task.sleep(nanoseconds: 2_000_000_000)
                    guard let self, !Task.isCancelled,
                          self.activeToken == token,
                          self.activeUtterance === utterance,
                          !self.didStartActiveUtterance else { return }
                    self.activeUtterance = nil
                    self.synthesizer.stopSpeaking(at: .immediate)
                    self.finishContinuation(played: false)
                }
                self.synthesizer.speak(utterance)
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.stopSpeaking()
            }
        }
    }

    private func makeUtterance(_ text: String, volume: Float) -> AVSpeechUtterance {
        let utterance = AVSpeechUtterance(string: text)
        utterance.voice = Self.preferredVoice()
        utterance.rate = min(AVSpeechUtteranceMaximumSpeechRate, AVSpeechUtteranceDefaultSpeechRate * 0.98)
        utterance.volume = volume
        utterance.preUtteranceDelay = 0.03
        utterance.postUtteranceDelay = 0.08
        return utterance
    }

    private func finishContinuation(played: Bool) {
        startupWatchdog?.cancel()
        startupWatchdog = nil
        let cont = continuation
        continuation = nil
        cont?.resume(returning: played)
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

    // MARK: - AVAudioPlayerDelegate

    public nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        Task { @MainActor in
            guard self.activePlayer === player else { return }
            self.activePlayer = nil
            player.delegate = nil
            self.finishContinuation(played: flag)
        }
    }

    public nonisolated func audioPlayerDecodeErrorDidOccur(_ player: AVAudioPlayer, error: Error?) {
        Task { @MainActor in
            guard self.activePlayer === player else { return }
            self.activePlayer = nil
            player.delegate = nil
            self.finishContinuation(played: false)
        }
    }

    // MARK: - AVSpeechSynthesizerDelegate (utterance-identity guarded, #7922)

    public nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didStart utterance: AVSpeechUtterance) {
        Task { @MainActor in
            guard self.activeUtterance === utterance else { return }
            self.didStartActiveUtterance = true
            self.startupWatchdog?.cancel()
            self.startupWatchdog = nil
        }
    }

    public nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        Task { @MainActor in
            guard self.activeUtterance === utterance else { return }
            let started = self.didStartActiveUtterance
            self.activeUtterance = nil
            self.didStartActiveUtterance = false
            self.finishContinuation(played: started)
        }
    }

    public nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        Task { @MainActor in
            guard self.activeUtterance === utterance else { return }
            self.activeUtterance = nil
            self.didStartActiveUtterance = false
            self.finishContinuation(played: false)
        }
    }

    // MARK: - Helpers

    static func splitForSpeechChunks(_ text: String, maxChunkChars: Int) -> [String] {
        guard text.count > maxChunkChars else { return [text] }
        var chunks: [String] = []
        var current = ""
        let sentences = text.split(omittingEmptySubsequences: true) { ch in
            ch == "." || ch == "?" || ch == "!"
        }
        if sentences.count <= 1 {
            // Word-wrap long unpunctuated block.
            for word in text.split(whereSeparator: \.isWhitespace) {
                if !current.isEmpty && current.count + word.count + 1 > maxChunkChars {
                    chunks.append(current)
                    current = String(word)
                } else {
                    current = current.isEmpty ? String(word) : "\(current) \(word)"
                }
            }
            if !current.isEmpty { chunks.append(current) }
            return chunks
        }

        // Preserve original punctuation by scanning sentence boundaries.
        var start = text.startIndex
        var idx = text.startIndex
        while idx < text.endIndex {
            let ch = text[idx]
            let next = text.index(after: idx)
            let isBoundary = (ch == "." || ch == "?" || ch == "!") && (next == text.endIndex || text[next].isWhitespace)
            if isBoundary {
                let piece = String(text[start...idx]).trimmingCharacters(in: .whitespacesAndNewlines)
                if !piece.isEmpty {
                    if !current.isEmpty && current.count + piece.count + 1 > maxChunkChars {
                        chunks.append(current)
                        current = piece
                    } else {
                        current = current.isEmpty ? piece : "\(current) \(piece)"
                    }
                }
                start = next
            }
            idx = next
        }
        let tail = String(text[start...]).trimmingCharacters(in: .whitespacesAndNewlines)
        if !tail.isEmpty {
            if !current.isEmpty && current.count + tail.count + 1 > maxChunkChars {
                chunks.append(current)
                chunks.append(tail)
            } else {
                chunks.append(current.isEmpty ? tail : "\(current) \(tail)")
            }
        } else if !current.isEmpty {
            chunks.append(current)
        }
        return chunks.isEmpty ? [text] : chunks
    }

    private static func encodeNormalizedWAV(
        samples: [Float],
        sampleRate: Double,
        targetRmsDb: Double,
        peakCeilingDb: Double
    ) -> Data? {
        guard !samples.isEmpty else { return nil }
        var sumSq: Double = 0
        var activeCount = 0
        var peak: Float = 0
        for s in samples {
            let a = abs(s)
            if a > peak { peak = a }
            if a > 0.002 {
                sumSq += Double(s) * Double(s)
                activeCount += 1
            }
        }
        guard peak > 1e-5 else { return nil }
        let rms = sqrt(sumSq / Double(max(1, activeCount)))
        let currentRmsDb = 20.0 * log10(max(rms, 1e-6))
        let desiredGainDb = max(-24.0, min(6.0, targetRmsDb - currentRmsDb))
        let peakDb = 20.0 * log10(Double(peak))
        let safeGainDb = min(desiredGainDb, peakCeilingDb - peakDb)
        let gain = Float(pow(10.0, safeGainDb / 20.0))

        var pcm16 = [Int16](repeating: 0, count: samples.count)
        for i in samples.indices {
            let scaled = max(-1.0, min(1.0, samples[i] * gain))
            pcm16[i] = Int16((scaled * 32767.0).rounded())
        }
        return DriveWAVEncoder.encodeMonoPCM16(samples: pcm16, sampleRate: UInt32(sampleRate.rounded()))
    }
}

private final class SpeechWriterDelegate: NSObject, AVSpeechSynthesizerDelegate, @unchecked Sendable {
    private let lock = NSLock()
    private var activeUtterance: AVSpeechUtterance?
    private var onComplete: ((Bool) -> Void)?

    func register(utterance: AVSpeechUtterance, onComplete: @escaping (Bool) -> Void) {
        lock.lock()
        self.activeUtterance = utterance
        self.onComplete = onComplete
        lock.unlock()
    }

    func clear(utterance: AVSpeechUtterance) {
        lock.lock()
        if self.activeUtterance === utterance {
            self.activeUtterance = nil
            self.onComplete = nil
        }
        lock.unlock()
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        fireIfMatching(utterance, cancelled: false)
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        fireIfMatching(utterance, cancelled: true)
    }

    private func fireIfMatching(_ utterance: AVSpeechUtterance, cancelled: Bool) {
        lock.lock()
        guard self.activeUtterance === utterance else {
            lock.unlock()
            return
        }
        let cb = self.onComplete
        self.activeUtterance = nil
        self.onComplete = nil
        lock.unlock()
        cb?(cancelled)
    }
}

private final class SpeechBufferCollector: @unchecked Sendable {
    private let lock = NSLock()
    private var samples: [Float] = []
    private var sampleRate: Double = 0
    private var finished = false

    var hasSamples: Bool {
        lock.lock(); defer { lock.unlock() }
        return !samples.isEmpty
    }

    func claimFinish() -> Bool {
        lock.lock(); defer { lock.unlock() }
        if finished { return false }
        finished = true
        return true
    }

    func append(_ buffer: AVAudioPCMBuffer) {
        let frames = Int(buffer.frameLength)
        guard frames > 0 else { return }
        let rate = buffer.format.sampleRate
        var chunk = [Float](repeating: 0, count: frames)
        if let f32 = buffer.floatChannelData {
            let ch0 = f32[0]
            for i in 0..<frames { chunk[i] = ch0[i] }
        } else if let i16 = buffer.int16ChannelData {
            let ch0 = i16[0]
            let inv: Float = 1.0 / 32768.0
            for i in 0..<frames { chunk[i] = Float(ch0[i]) * inv }
        } else if let i32 = buffer.int32ChannelData {
            let ch0 = i32[0]
            let inv: Float = 1.0 / 2147483648.0
            for i in 0..<frames { chunk[i] = Float(ch0[i]) * inv }
        } else {
            return
        }
        lock.lock()
        if sampleRate <= 0 { sampleRate = rate }
        samples.append(contentsOf: chunk)
        lock.unlock()
    }

    func snapshot() -> ([Float], Double)? {
        lock.lock(); defer { lock.unlock() }
        guard !samples.isEmpty, sampleRate > 0 else { return nil }
        return (samples, sampleRate)
    }
}

/// Captures microphone audio via `AVAudioEngine` with adaptive local VAD and generous
/// trailing pause tolerance (`3.5–4.0s`), then transcribes via homebase Whisper (`/api/transcribe`).
/// Never uses Apple's `SFSpeechRecognizer`.
@MainActor
public final class WhisperDriveSpeechRecognizer: DriveSpeechRecognizing {
    private let boardClient: JollyBoardClient
    private var audioEngine: AVAudioEngine?
    private var captureState: VADCaptureState?

    public init(boardClient: JollyBoardClient = JollyBoardClient()) {
        self.boardClient = boardClient
    }

    public func requestPermissions() async -> DrivePermissionStatus {
        let micGranted = await AVAudioApplication.requestRecordPermission()
        guard micGranted else {
            return .denied("Microphone access is off. Enable it in Settings or use the buttons below.")
        }
        return .granted
    }

    public func listen(initialTimeoutSeconds: Double,
                       trailingSilenceSeconds: Double,
                       maxDurationSeconds: Double,
                       onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult {
        stopListening()

        // Bluetooth car head units take ~200-250 ms to negotiate HFP input format after
        // transitioning from A2DP `.playback` to `.playAndRecord`.
        let routeOutputs = AVAudioSession.sharedInstance().currentRoute.outputs
        let isBluetooth = routeOutputs.contains {
            $0.portType == .bluetoothHFP || $0.portType == .bluetoothA2DP || $0.portType == .bluetoothLE || $0.portType == .carAudio
        }
        if isBluetooth {
            try? await Task.sleep(nanoseconds: 250_000_000)
        }
        guard !Task.isCancelled else { return .cancelled }

        let captureOutcome = await recordWithVAD(
            initialTimeoutSeconds: initialTimeoutSeconds,
            trailingSilenceSeconds: trailingSilenceSeconds,
            maxDurationSeconds: maxDurationSeconds,
            onStatus: onStatus
        )

        // Ensure the audio engine & mic tap are 100% stopped and reset BEFORE uploading to Whisper.
        cleanupEngine()

        guard !Task.isCancelled else { return .cancelled }

        switch captureOutcome {
        case .cancelled:
            return .cancelled
        case .noSpeech:
            return .noSpeech
        case .error(let msg):
            return .error(msg)
        case .captured(let pcm16):
            guard !pcm16.isEmpty else { return .noSpeech }
            onStatus("Transcribing…")
            let wav = DriveWAVEncoder.encodeMonoPCM16(samples: pcm16, sampleRate: 16000)
            do {
                let result = try await boardClient.transcribe(wavData: wav)
                if Task.isCancelled { return .cancelled }
                if result.text.isEmpty || result.status == "empty" || result.status == "silent-mic" || result.status == "too-short" {
                    return .noSpeech
                }
                return .transcript(result.text)
            } catch {
                if Task.isCancelled { return .cancelled }
                let msg = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
                return .error(msg)
            }
        }
    }

    public func finishEarlyAndTranscribe() {
        let state = captureState
        captureState = nil
        cleanupEngine()
        state?.finishEarly()
    }

    public func stopListening() {
        let state = captureState
        captureState = nil
        cleanupEngine()
        state?.cancel()
    }

    private func recordWithVAD(
        initialTimeoutSeconds: Double,
        trailingSilenceSeconds: Double,
        maxDurationSeconds: Double,
        onStatus: @escaping @MainActor (String) -> Void
    ) async -> VADCaptureOutcome {
        let engine = AVAudioEngine()
        let inputNode = engine.inputNode
        let inputFormat = inputNode.outputFormat(forBus: 0)
        guard inputFormat.sampleRate > 0, inputFormat.channelCount > 0 else {
            return .error("Microphone input unavailable.")
        }
        guard let targetFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true),
              let converter = AVAudioConverter(from: inputFormat, to: targetFormat) else {
            return .error("Audio format converter unavailable.")
        }

        return await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<VADCaptureOutcome, Never>) in
                let state = VADCaptureState(
                    initialTimeoutSeconds: initialTimeoutSeconds,
                    trailingSilenceSeconds: trailingSilenceSeconds,
                    maxDurationSeconds: maxDurationSeconds,
                    onStatus: onStatus,
                    onFinish: { outcome in
                        cont.resume(returning: outcome)
                    }
                )
                self.captureState = state
                self.audioEngine = engine

                inputNode.installTap(onBus: 0, bufferSize: 1024, format: inputFormat) { buffer, _ in
                    guard let pcm16 = Self.convertTo16kMonoInt16(buffer: buffer, converter: converter, targetFormat: targetFormat),
                          !pcm16.isEmpty else { return }
                    state.process(samples: pcm16)
                }

                engine.prepare()
                do {
                    try engine.start()
                } catch {
                    self.captureState = nil
                    self.cleanupEngine()
                    state.fail(error.localizedDescription)
                }
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.stopListening()
            }
        }
    }

    private func cleanupEngine() {
        if let engine = audioEngine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
            engine.reset()
        }
        audioEngine = nil
    }

    private static func convertTo16kMonoInt16(
        buffer: AVAudioPCMBuffer,
        converter: AVAudioConverter,
        targetFormat: AVAudioFormat
    ) -> [Int16]? {
        let ratio = targetFormat.sampleRate / max(1.0, buffer.format.sampleRate)
        let outCap = AVAudioFrameCount(max(64, Int(ceil(Double(buffer.frameLength) * ratio)) + 32))
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outCap) else {
            return nil
        }
        var consumed = false
        var err: NSError?
        let status = converter.convert(to: outBuf, error: &err) { _, outStatus in
            if consumed {
                outStatus.pointee = .noDataNow
                return nil
            }
            consumed = true
            outStatus.pointee = .haveData
            return buffer
        }
        guard err == nil, status != .error, outBuf.frameLength > 0, let ptr = outBuf.int16ChannelData else {
            return nil
        }
        let count = Int(outBuf.frameLength)
        return Array(UnsafeBufferPointer(start: ptr[0], count: count))
    }
}

#endif

// MARK: - Platform-Independent WAV Encoder & VAD Logic (unit-tested on macOS + iOS)

/// Synthesizes gentle, warm, low-level acoustic chimes (`-26 dBFS`) so Driving Mode
/// confirms sent replies without robotic "Reply sent" narration (#7972).
public enum DriveChimeSynthesizer {
    public static func wav(for kind: DriveChimeKind) -> Data {
        let sampleRate = 24000.0
        let notes: [(freq: Double, start: Double, dur: Double)]
        let totalSec: Double
        switch kind {
        case .sent:
            // Soft warm major third (E5 -> G#5), 180 ms total.
            notes = [(659.25, 0.0, 0.085), (830.61, 0.070, 0.110)]
            totalSec = 0.19
        case .ready:
            // Gentle single soft tone (A4), 75 ms.
            notes = [(440.0, 0.0, 0.075)]
            totalSec = 0.085
        case .dismissed:
            // Soft descending minor interval (E5 -> C#5), 130 ms.
            notes = [(659.25, 0.0, 0.060), (554.37, 0.055, 0.075)]
            totalSec = 0.14
        }
        let count = Int(totalSec * sampleRate)
        let amp: Double = 0.055 // ~ -25 dBFS peak, calm and ear-friendly
        var pcm = [Int16](repeating: 0, count: count)
        for i in 0..<count {
            let t = Double(i) / sampleRate
            var val = 0.0
            for n in notes {
                let dt = t - n.start
                guard dt >= 0 && dt <= n.dur else { continue }
                let attack = min(1.0, dt / 0.010)
                let release = min(1.0, (n.dur - dt) / 0.035)
                let env = attack * release * exp(-dt * 12.0)
                val += sin(2.0 * Double.pi * n.freq * dt) * env
            }
            let clamped = max(-1.0, min(1.0, val * amp))
            pcm[i] = Int16((clamped * 32767.0).rounded())
        }
        return DriveWAVEncoder.encodeMonoPCM16(samples: pcm, sampleRate: UInt32(sampleRate))
    }
}

public enum DriveWAVEncoder {
    public static func encodeMonoPCM16(samples: [Int16], sampleRate: UInt32 = 16000) -> Data {
        let channels: UInt16 = 1
        let bitsPerSample: UInt16 = 16
        let dataSize = UInt32(samples.count * MemoryLayout<Int16>.size)
        let chunkSize = 36 + dataSize
        let byteRate = sampleRate * UInt32(channels) * UInt32(bitsPerSample / 8)
        let blockAlign = channels * (bitsPerSample / 8)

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
        samples.withUnsafeBytes { raw in
            data.append(contentsOf: raw)
        }
        return data
    }
}

enum VADCaptureOutcome: Equatable, Sendable {
    case captured([Int16])
    case noSpeech
    case error(String)
    case cancelled
}

/// Thread-safe streaming VAD accumulator (16 kHz mono Int16) with adaptive cabin noise floor
/// and configurable trailing pause tolerance (`3.5–4.0s` default).
final class VADCaptureState: @unchecked Sendable {
    private let lock = NSLock()
    private let sampleRate: Double = 16000.0
    private let initialTimeoutSeconds: Double
    private let trailingSilenceSeconds: Double
    private let maxDurationSeconds: Double
    private let onStatus: @MainActor (String) -> Void
    private var onFinish: ((VADCaptureOutcome) -> Void)?

    private var samples: [Int16] = []
    private var noiseFloorDb: Double = -52.0
    private var elapsedSeconds: Double = 0
    private var speechStarted = false
    private var speechStartedAtElapsed: Double = 0
    private var speechOnsetSampleIndex: Int = 0
    private var consecutiveSpeechSeconds: Double = 0
    private var lastSpeechSeconds: Double = 0
    private var lastStatusLabel: String = ""
    private var finished = false

    init(initialTimeoutSeconds: Double,
         trailingSilenceSeconds: Double,
         maxDurationSeconds: Double,
         onStatus: @escaping @MainActor (String) -> Void,
         onFinish: @escaping (VADCaptureOutcome) -> Void) {
        self.initialTimeoutSeconds = initialTimeoutSeconds
        self.trailingSilenceSeconds = trailingSilenceSeconds
        self.maxDurationSeconds = maxDurationSeconds
        self.onStatus = onStatus
        self.onFinish = onFinish
    }

    func process(samples chunk: [Int16]) {
        guard !chunk.isEmpty else { return }
        var outcomeToFire: VADCaptureOutcome?
        var statusToEmit: String?

        lock.lock()
        guard !finished else {
            lock.unlock()
            return
        }

        let startSampleIdx = samples.count
        samples.append(contentsOf: chunk)
        let chunkSec = Double(chunk.count) / sampleRate
        elapsedSeconds += chunkSec

        // Compute chunk RMS dBFS.
        var sumSq: Double = 0
        for s in chunk {
            let f = Double(s) / 32768.0
            sumSq += f * f
        }
        let rms = sqrt(sumSq / Double(chunk.count))
        let rmsDb = 20.0 * log10(max(rms, 1e-6))

        // Only adapt noise floor from genuinely quiet frames (< -32 dBFS) so speaking
        // immediately after the mic opens NEVER raises the noise floor or clips opening words (#7950).
        if !speechStarted && rmsDb < -32.0 {
            let alpha = elapsedSeconds <= 0.35 ? 0.35 : 0.05
            noiseFloorDb = min(-26.0, max(-60.0, noiseFloorDb * (1.0 - alpha) + rmsDb * alpha))
        }

        let onsetThreshold = max(noiseFloorDb + 9.0, -45.0)
        let holdThreshold = max(noiseFloorDb + 6.0, -48.0)

        if !speechStarted {
            if rmsDb < onsetThreshold {
                consecutiveSpeechSeconds = 0
            } else {
                consecutiveSpeechSeconds += chunkSec
                if consecutiveSpeechSeconds >= 0.12 {
                    speechStarted = true
                    speechStartedAtElapsed = elapsedSeconds
                    // Keep full audio from sample 0 if Ben spoke within 1.5s of mic open,
                    // otherwise retain 0.85s pre-roll so quiet initial words ("A is...") never clip (#7950).
                    if elapsedSeconds <= 1.5 {
                        speechOnsetSampleIndex = 0
                    } else {
                        speechOnsetSampleIndex = max(0, startSampleIdx - Int(0.85 * sampleRate))
                    }
                    lastSpeechSeconds = elapsedSeconds
                    statusToEmit = "Speaking…"
                }
            }

            // Cap idle pre-speech rolling ring buffer to 2s so long always-listening sessions
            // never grow unbounded in memory!
            let maxIdleSamples = Int(2.0 * sampleRate)
            if !speechStarted && samples.count > maxIdleSamples {
                samples.removeFirst(samples.count - maxIdleSamples)
            }

            if !speechStarted && initialTimeoutSeconds > 0 && elapsedSeconds >= initialTimeoutSeconds {
                finished = true
                outcomeToFire = .noSpeech
            }
        } else {
            if rmsDb >= holdThreshold {
                lastSpeechSeconds = elapsedSeconds
                if lastStatusLabel != "Speaking…" {
                    statusToEmit = "Speaking…"
                }
            } else {
                let silenceSoFar = elapsedSeconds - lastSpeechSeconds
                if silenceSoFar >= trailingSilenceSeconds {
                    finished = true
                    outcomeToFire = .captured(trimmedSpeechSamplesLocked())
                } else if silenceSoFar >= max(1.5, trailingSilenceSeconds * 0.5), lastStatusLabel != "Finishing…" {
                    statusToEmit = "Finishing…"
                }
            }

            if !finished && (elapsedSeconds - speechStartedAtElapsed) >= maxDurationSeconds {
                finished = true
                outcomeToFire = .captured(trimmedSpeechSamplesLocked())
            }
        }

        if let s = statusToEmit { lastStatusLabel = s }
        let finishCb = (outcomeToFire != nil) ? onFinish : nil
        if outcomeToFire != nil { onFinish = nil }
        lock.unlock()

        if let status = statusToEmit {
            let cb = onStatus
            Task { @MainActor in cb(status) }
        }
        if let outcome = outcomeToFire {
            finishCb?(outcome)
        }
    }

    func finishEarly() {
        lock.lock()
        guard !finished else { lock.unlock(); return }
        finished = true
        let cb = onFinish
        onFinish = nil
        let outcome: VADCaptureOutcome
        if speechStarted {
            outcome = .captured(trimmedSpeechSamplesLocked())
        } else if samples.count >= Int(0.35 * sampleRate) {
            outcome = .captured(samples)
        } else {
            outcome = .noSpeech
        }
        lock.unlock()
        cb?(outcome)
    }

    func cancel() {
        lock.lock()
        guard !finished else { lock.unlock(); return }
        finished = true
        let cb = onFinish
        onFinish = nil
        lock.unlock()
        cb?(.cancelled)
    }

    func fail(_ message: String) {
        lock.lock()
        guard !finished else { lock.unlock(); return }
        finished = true
        let cb = onFinish
        onFinish = nil
        lock.unlock()
        cb?(.error(message))
    }

    private func trimmedSpeechSamplesLocked() -> [Int16] {
        guard !samples.isEmpty else { return [] }
        let start = max(0, min(speechOnsetSampleIndex, samples.count))
        let silenceAfterSpeech = max(0, elapsedSeconds - lastSpeechSeconds)
        let trimTailSamples = max(0, Int((silenceAfterSpeech - 0.5) * sampleRate))
        let end = max(start, samples.count - trimTailSamples)
        return Array(samples[start..<end])
    }
}
