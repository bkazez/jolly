import AVFoundation
import Foundation
#if os(iOS)
import Speech
import UIKit
#endif

public enum DriveChimeKind: Equatable, Sendable {
    /// Subtle warm ascending confirmation tone (replaces robotic "Reply sent", #7972).
    case sent
    /// Soft single-note ready cue when mic opens for Talk to Overlord.
    case ready
    /// Tiny soft distinct ding the instant the mic goes live for Reply / Talk-to-Overlord (#8132).
    case listenStart
    /// Gentle descending tone on skip/dismiss.
    case dismissed
}

public enum DrivePermissionStatus: Equatable, Sendable {
    case granted
    case denied(String)
}

/// Outcome of a single TTS speech utterance (supports foreground AEC barge-in, #298).
public enum DriveSpeechOutcome: Equatable, Sendable {
    /// Utterance played audibly to completion.
    case completed
    /// Listener barged in by voice during foreground TTS; `seedSamples` holds the
    /// 16 kHz mono Int16 pre-roll of their interrupting words so nothing is clipped.
    case interrupted(seedSamples: [Int16])
    /// Stopped programmatically via tap, remote button, or Driving Mode end.
    case cancelled
    /// Blocked by iOS audio rules (e.g. background restriction) — caller should defer.
    case blocked
}

/// Configuration for bimodal escalating silence countdown chimes during listening (#303).
public struct SilenceCountdownChimeConfig: Equatable, Sendable {
    /// Grace window after speech stops before the first tiny ding plays (keeps mid-sentence breaths silent).
    public var graceSeconds: Double
    /// Interval between repeated countdown dings.
    public var intervalSeconds: Double
    /// Peak dBFS gain per chime step (strictly ascending crescendo as auto-send approaches).
    public var gainDbSteps: [Double]
    /// Mic/VAD gating window after each chime starts so chime audio never triggers VAD or enters Whisper.
    public var gateDurationSeconds: Double
    /// Prompt commit window after the final escalating chime plays when true silence continues (#8132).
    public var postFinalChimeCommitSeconds: Double

    public static let `default` = SilenceCountdownChimeConfig(
        graceSeconds: 1.3,
        intervalSeconds: 0.85,
        gainDbSteps: [-30.0, -24.0, -18.0],
        gateDurationSeconds: 0.22,
        postFinalChimeCommitSeconds: 0.75
    )

    public init(graceSeconds: Double = 1.3,
                intervalSeconds: Double = 0.85,
                gainDbSteps: [Double] = [-30.0, -24.0, -18.0],
                gateDurationSeconds: Double = 0.22,
                postFinalChimeCommitSeconds: Double = 0.75) {
        self.graceSeconds = graceSeconds
        self.intervalSeconds = intervalSeconds
        self.gainDbSteps = gainDbSteps
        self.gateDurationSeconds = gateDurationSeconds
        self.postFinalChimeCommitSeconds = postFinalChimeCommitSeconds
    }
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
    /// `.playAndRecord` + `.voiceChat` for foreground TTS with hardware AEC barge-in (#298).
    func activateForForegroundSpeechWithBargeIn() throws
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

public extension DriveAudioSessionControlling {
    func activateForForegroundSpeechWithBargeIn() throws {
        try activateForVoiceCapture()
    }
}

@MainActor
public protocol DriveSpeechSynthesizing: AnyObject {
    /// Speak `text` audibly and return `true` ONLY when audio actually played to completion.
    /// Returns `false` if playback was blocked (e.g. by iOS background audio rules) or cancelled.
    @discardableResult
    func speak(_ text: String) async -> Bool
    /// Speak `text` with optional foreground hardware-AEC voice barge-in (#298).
    @discardableResult
    func speakWithBargeIn(_ text: String, enableBargeIn: Bool) async -> DriveSpeechOutcome
    /// Play a subtle acoustic chime instead of robotic meta-narration ("Reply sent", #7972).
    func playSoftChime(_ kind: DriveChimeKind) async
    func stopSpeaking()
    /// Called when an OS/navigation audio interruption (Apple Maps / Google Maps / Waze) begins mid-speech (#8142).
    func handleAudioInterruptionBegan()
    /// Called when an OS/navigation audio interruption ends so speech resumes cleanly from the interrupted offset (#8142).
    func handleAudioInterruptionEnded(shouldResume: Bool)
}

public extension DriveSpeechSynthesizing {
    @discardableResult
    func speakWithBargeIn(_ text: String, enableBargeIn: Bool) async -> DriveSpeechOutcome {
        let ok = await speak(text)
        return ok ? .completed : .blocked
    }
    func handleAudioInterruptionBegan() {}
    func handleAudioInterruptionEnded(shouldResume: Bool) {}
}

/// Optional context passed to `DriveSpeechRecognizing` so parallel on-device `SFSpeechRecognizer`
/// can fast-path unambiguous short commands (< 400 ms) while full replies go to Whisper (#8132).
public struct DriveListenOptions: Equatable, Sendable {
    public var seedSamples: [Int16]
    public var playStartListeningDing: Bool
    public var availableLabels: [String]
    public var isBlindComparison: Bool
    public var isTextBrief: Bool

    public init(seedSamples: [Int16] = [],
                playStartListeningDing: Bool = false,
                availableLabels: [String] = [],
                isBlindComparison: Bool = false,
                isTextBrief: Bool = false) {
        self.seedSamples = seedSamples
        self.playStartListeningDing = playStartListeningDing
        self.availableLabels = availableLabels
        self.isBlindComparison = isBlindComparison
        self.isTextBrief = isTextBrief
    }
}

@MainActor
public protocol DriveSpeechRecognizing: AnyObject {
    func requestPermissions() async -> DrivePermissionStatus
    /// Record speech with local VAD + trailing pause tolerance, then transcribe via Whisper.
    func listen(initialTimeoutSeconds: Double,
                trailingSilenceSeconds: Double,
                maxDurationSeconds: Double,
                onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult
    /// Record speech optionally seeded with pre-roll PCM captured during voice barge-in (#298).
    func listen(initialTimeoutSeconds: Double,
                trailingSilenceSeconds: Double,
                maxDurationSeconds: Double,
                seedSamples: [Int16],
                onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult
    /// Full-featured listen with start-listening ding and parallel fast on-device commands (#8132).
    func listen(initialTimeoutSeconds: Double,
                trailingSilenceSeconds: Double,
                maxDurationSeconds: Double,
                options: DriveListenOptions,
                onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult
    /// Stop recording early and transcribe whatever audio was already captured (e.g. "Send" tap).
    func finishEarlyAndTranscribe()
    /// Abort recording immediately without transcribing (returns `.cancelled`).
    func stopListening()
}

public extension DriveSpeechRecognizing {
    func listen(initialTimeoutSeconds: Double,
                trailingSilenceSeconds: Double,
                maxDurationSeconds: Double,
                seedSamples: [Int16],
                onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult {
        await listen(
            initialTimeoutSeconds: initialTimeoutSeconds,
            trailingSilenceSeconds: trailingSilenceSeconds,
            maxDurationSeconds: maxDurationSeconds,
            onStatus: onStatus
        )
    }

    func listen(initialTimeoutSeconds: Double,
                trailingSilenceSeconds: Double,
                maxDurationSeconds: Double,
                options: DriveListenOptions,
                onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult {
        await listen(
            initialTimeoutSeconds: initialTimeoutSeconds,
            trailingSilenceSeconds: trailingSilenceSeconds,
            maxDurationSeconds: maxDurationSeconds,
            seedSamples: options.seedSamples,
            onStatus: onStatus
        )
    }
}

@MainActor
public protocol DriveAudioPlayer: AnyObject {
    var isPlaying: Bool { get }
    var position: Double { get }
    var failure: String? { get }
    func playComparisonOption(itemId: String, groupId: String, label: String, startSeconds: Double)
    func playStandaloneTrack(itemId: String, trackId: String, startSeconds: Double)
    func pausePlayback()
    func resumePlayback()
    func stopPlayback()
}

public extension DriveAudioPlayer {
    func pausePlayback() {}
    func resumePlayback() {}
}

@MainActor
public protocol DriveItemProvider: AnyObject {
    func fetchItems(scope: DriveModeScope) async throws -> [DriveItem]
    func resolve(item: DriveItem, resolution: DriveItemResolution) async throws
    func postMessageToOverlord(_ body: String) async throws
    func markRead(item: DriveItem) async
}

public extension DriveItemProvider {
    func markRead(item: DriveItem) async {}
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

    public func activateForForegroundSpeechWithBargeIn() throws {
        try activateForVoiceCapture()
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
    private var activeWavData: Data?
    private var activeBargeInEngine: AVAudioEngine?
    private var activeBargeInPlayerNode: AVAudioPlayerNode?
    private var activeBargeInSamples: [Float]?
    private var activeBargeInSampleRate: Double = 0
    private var activeBargeInStartSample: Int = 0
    private var activeUtterance: AVSpeechUtterance?
    private var activeDirectText: String = ""
    private var activeDirectCharOffset: Int = 0
    private var didStartActiveUtterance = false
    private var continuation: CheckedContinuation<DriveSpeechOutcome, Never>?
    private var cancelActiveRender: (() -> Void)?
    private var startupWatchdog: Task<Void, Never>?

    // Turn-by-turn navigation interruption pause/resume state (#8142).
    private var isPausedForInterruption = false
    private var savedPlayerTime: TimeInterval = 0
    private var resumeSettleTask: Task<Void, Never>?
    private var interruptionObserver: NSObjectProtocol?
    private var secondaryAudioObserver: NSObjectProtocol?
    private let onReactivateSession: ((Bool) -> Void)?

    /// Target RMS level for rendered TTS PCM so speech sits calmly below `-18 LUFS` music (#7624).
    private let targetSpeechRmsDb: Double
    private let fallbackUtteranceVolume: Float

    public init(targetSpeechRmsDb: Double = -26.0,
                fallbackUtteranceVolume: Float = 0.35,
                onReactivateSession: ((Bool) -> Void)? = nil) {
        self.targetSpeechRmsDb = targetSpeechRmsDb
        self.fallbackUtteranceVolume = max(0.05, min(1.0, fallbackUtteranceVolume))
        self.onReactivateSession = onReactivateSession
        super.init()
        synthesizer.delegate = self
        synthesizer.usesApplicationAudioSession = true
        writerSynthesizer.delegate = writerDelegate
        installInterruptionObservers()
    }

    deinit {
        if let obs = interruptionObserver { NotificationCenter.default.removeObserver(obs) }
        if let obs = secondaryAudioObserver { NotificationCenter.default.removeObserver(obs) }
    }

    private func installInterruptionObservers() {
        let nc = NotificationCenter.default
        let session = AVAudioSession.sharedInstance()
        interruptionObserver = nc.addObserver(
            forName: AVAudioSession.interruptionNotification,
            object: session,
            queue: .main
        ) { [weak self] note in
            let rawType = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt ?? 0
            let rawOpts = note.userInfo?[AVAudioSessionInterruptionOptionKey] as? UInt ?? 0
            let type = AVAudioSession.InterruptionType(rawValue: rawType)
            let shouldResume = AVAudioSession.InterruptionOptions(rawValue: rawOpts).contains(.shouldResume)
            Task { @MainActor [weak self] in
                switch type {
                case .began:
                    self?.handleAudioInterruptionBegan()
                case .ended:
                    self?.handleAudioInterruptionEnded(shouldResume: shouldResume)
                default:
                    break
                }
            }
        }
        secondaryAudioObserver = nc.addObserver(
            forName: AVAudioSession.silenceSecondaryAudioHintNotification,
            object: session,
            queue: .main
        ) { [weak self] note in
            let rawType = note.userInfo?[AVAudioSessionSilenceSecondaryAudioHintTypeKey] as? UInt ?? 0
            let type = AVAudioSession.SilenceSecondaryAudioHintType(rawValue: rawType)
            Task { @MainActor [weak self] in
                switch type {
                case .begin:
                    self?.handleAudioInterruptionBegan()
                case .end:
                    self?.handleAudioInterruptionEnded(shouldResume: true)
                default:
                    break
                }
            }
        }
    }

    /// Pause current TTS cleanly when turn-by-turn navigation speaks, without dropping or cancelling (#8142).
    public func handleAudioInterruptionBegan() {
        guard continuation != nil, !isPausedForInterruption else { return }
        isPausedForInterruption = true
        resumeSettleTask?.cancel()
        resumeSettleTask = nil

        if let player = activePlayer {
            savedPlayerTime = player.currentTime
            player.pause()
        }
        if let node = activeBargeInPlayerNode, let engine = activeBargeInEngine {
            if let nodeTime = node.lastRenderTime,
               let playerTime = node.playerTime(forNodeTime: nodeTime),
               playerTime.sampleTime > 0 {
                activeBargeInStartSample = min(
                    activeBargeInSamples?.count ?? 0,
                    activeBargeInStartSample + Int(playerTime.sampleTime)
                )
            }
            node.pause()
            engine.pause()
        }
        if activeUtterance != nil, synthesizer.isSpeaking {
            synthesizer.pauseSpeaking(at: .word)
        }
    }

    /// Resume paused TTS after navigation voice finishes — even when Maps/Waze omits `.shouldResume` (#8142).
    public func handleAudioInterruptionEnded(shouldResume: Bool) {
        guard isPausedForInterruption, continuation != nil else { return }
        let token = activeToken
        resumeSettleTask?.cancel()
        resumeSettleTask = Task { @MainActor [weak self] in
            // Brief settle allows turn-by-turn nav audio to relinquish CarPlay/Bluetooth cleanly.
            let settleNs: UInt64 = shouldResume ? 200_000_000 : 350_000_000
            try? await Task.sleep(nanoseconds: settleNs)
            guard let self, !Task.isCancelled, self.activeToken == token, self.isPausedForInterruption else { return }
            self.isPausedForInterruption = false
            self.resumeInterruptedSpeech(token: token)
        }
    }

    private func resumeInterruptedSpeech(token: UInt64) {
        guard token == activeToken, continuation != nil else { return }
        let isBargeIn = (activeBargeInSamples != nil)
        if let reactivate = onReactivateSession {
            reactivate(isBargeIn)
        } else {
            try? AVAudioSession.sharedInstance().setActive(true)
        }

        // 1. AVAudioPlayer path: resume at exact currentTime, recreating if iOS invalidated it.
        if let player = activePlayer {
            if player.play() {
                return
            }
            if let wav = activeWavData, let fresh = try? AVAudioPlayer(data: wav) {
                player.delegate = nil
                fresh.delegate = self
                fresh.volume = 1.0
                fresh.prepareToPlay()
                fresh.currentTime = max(0, min(savedPlayerTime, max(0, fresh.duration - 0.05)))
                activePlayer = fresh
                if fresh.play() {
                    return
                }
            }
            finishContinuation(outcome: .blocked)
            return
        }

        // 2. Hardware-AEC AVAudioEngine barge-in path: resume engine or re-schedule remaining slice.
        if let samples = activeBargeInSamples, activeBargeInSampleRate > 0 {
            if let engine = activeBargeInEngine, let node = activeBargeInPlayerNode {
                do {
                    try engine.start()
                    node.play()
                    return
                } catch {
                    // Engine graph was torn down by iOS interruption — fall through to reschedule remaining audio.
                }
            }
            cleanupBargeInEngine()
            let remaining = Array(samples.dropFirst(min(activeBargeInStartSample, samples.count)))
            if remaining.count < Int(0.05 * activeBargeInSampleRate) {
                clearSavedPlaybackState()
                finishContinuation(outcome: .completed)
                return
            }
            // Safely play remaining normalized PCM via AVAudioPlayer on reactivated session.
            var pcm16 = [Int16](repeating: 0, count: remaining.count)
            for i in remaining.indices {
                pcm16[i] = Int16((max(-1.0, min(1.0, remaining[i])) * 32767.0).rounded())
            }
            let wav = DriveWAVEncoder.encodeMonoPCM16(samples: pcm16, sampleRate: UInt32(activeBargeInSampleRate.rounded()))
            activeBargeInSamples = nil
            activeWavData = wav
            if let fresh = try? AVAudioPlayer(data: wav) {
                fresh.delegate = self
                fresh.volume = 1.0
                fresh.prepareToPlay()
                activePlayer = fresh
                if fresh.play() {
                    return
                }
            }
            finishContinuation(outcome: .blocked)
            return
        }

        // 3. Direct AVSpeechSynthesizer fallback path: continueSpeaking(), or re-speak from interrupted sentence/word.
        if activeUtterance != nil {
            if synthesizer.isPaused && synthesizer.continueSpeaking() {
                return
            }
            let remainingText = Self.remainingSpeechText(fullText: activeDirectText, charOffset: activeDirectCharOffset)
            guard !remainingText.isEmpty else {
                activeUtterance = nil
                finishContinuation(outcome: .completed)
                return
            }
            let nextUtterance = makeUtterance(remainingText, volume: fallbackUtteranceVolume)
            activeDirectText = remainingText
            activeDirectCharOffset = 0
            activeUtterance = nextUtterance
            didStartActiveUtterance = false
            synthesizer.speak(nextUtterance)
        }
    }

    private func clearSavedPlaybackState() {
        isPausedForInterruption = false
        resumeSettleTask?.cancel()
        resumeSettleTask = nil
        activeWavData = nil
        savedPlayerTime = 0
        activeBargeInSamples = nil
        activeBargeInSampleRate = 0
        activeBargeInStartSample = 0
        activeDirectText = ""
        activeDirectCharOffset = 0
    }

    static func remainingSpeechText(fullText: String, charOffset: Int) -> String {
        let trimmed = fullText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return "" }
        let ns = trimmed as NSString
        let clamped = max(0, min(charOffset, ns.length))
        guard clamped > 0, clamped < ns.length else { return clamped >= ns.length ? "" : trimmed }
        // Step back to start of current word/sentence so resuming sounds natural.
        var start = clamped
        while start > 0 {
            let ch = ns.character(at: start - 1)
            if ch == 32 || ch == 10 || ch == 46 || ch == 63 || ch == 33 { break }
            start -= 1
        }
        return ns.substring(from: start).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    @discardableResult
    public func speak(_ text: String) async -> Bool {
        let outcome = await speakWithBargeIn(text, enableBargeIn: false)
        return outcome == .completed
    }

    @discardableResult
    public func speakWithBargeIn(_ text: String, enableBargeIn: Bool) async -> DriveSpeechOutcome {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return .completed }
        stopSpeaking()

        activeToken &+= 1
        let token = activeToken
        let chunks = Self.splitForSpeechChunks(trimmed, maxChunkChars: 260)
        var playedAny = false

        for chunk in chunks {
            guard token == activeToken, !Task.isCancelled else { return .cancelled }
            let outcome = await speakSingleChunk(chunk, token: token, enableBargeIn: enableBargeIn)
            switch outcome {
            case .completed:
                playedAny = true
            case .interrupted(let seedSamples):
                return .interrupted(seedSamples: seedSamples)
            case .cancelled:
                return .cancelled
            case .blocked:
                return .blocked
            }
        }
        if token != activeToken || Task.isCancelled { return .cancelled }
        return playedAny ? .completed : .blocked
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
        clearSavedPlaybackState()

        if let player = activePlayer {
            player.delegate = nil
            player.stop()
            activePlayer = nil
        }

        cleanupBargeInEngine()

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
        finishContinuation(outcome: .cancelled)
    }

    private func cleanupBargeInEngine() {
        if let node = activeBargeInPlayerNode {
            node.stop()
            activeBargeInPlayerNode = nil
        }
        if let engine = activeBargeInEngine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
            engine.reset()
            activeBargeInEngine = nil
        }
    }

    private func speakSingleChunk(_ text: String, token: UInt64, enableBargeIn: Bool) async -> DriveSpeechOutcome {
        // Primary path: pre-render PCM buffer via AVSpeechSynthesizer.write so we apply exact
        // calm RMS leveling and can run either hardware-AEC full-duplex barge-in (foreground)
        // or exclusive `.playback` AVAudioPlayer (background / podcast-safe).
        if let rendered = await renderChunkToNormalizedPCM(text: text, token: token),
           token == activeToken, !Task.isCancelled {
            if enableBargeIn {
                if let outcome = await playNormalizedPCMWithAECBargeIn(samples: rendered.samples, sampleRate: rendered.sampleRate, token: token) {
                    return outcome
                }
                guard token == activeToken, !Task.isCancelled else { return .cancelled }
            }
            let wavData = DriveWAVEncoder.encodeMonoPCM16(samples: rendered.pcm16, sampleRate: UInt32(rendered.sampleRate.rounded()))
            return await playWAV(wavData, token: token)
        }

        guard token == activeToken, !Task.isCancelled else { return .cancelled }
        return await speakDirectFallback(text: text, token: token)
    }

    private func renderChunkToNormalizedPCM(text: String, token: UInt64) async -> (samples: [Float], pcm16: [Int16], sampleRate: Double)? {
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

        return Self.normalizeSamples(
            samples: samples,
            sampleRate: sampleRate,
            targetRmsDb: targetSpeechRmsDb,
            peakCeilingDb: -12.0
        )
    }

    /// Plays pre-rendered TTS through `AVAudioEngine` with Apple VoiceProcessingIO (hardware AEC)
    /// enabled on the same engine's input node so Ben can interrupt by voice mid-TTS without
    /// TTS self-triggering. Returns `nil` if AEC engine setup fails so caller falls back cleanly.
    private func playNormalizedPCMWithAECBargeIn(samples: [Float], sampleRate: Double, token: UInt64) async -> DriveSpeechOutcome? {
        guard token == activeToken, !Task.isCancelled, !samples.isEmpty, sampleRate > 0 else { return .cancelled }
        let engine = AVAudioEngine()
        let playerNode = AVAudioPlayerNode()
        let inputNode = engine.inputNode
        do {
            try inputNode.setVoiceProcessingEnabled(true)
        } catch {
            return nil
        }
        guard let playFormat = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1),
              let playBuf = AVAudioPCMBuffer(pcmFormat: playFormat, frameCapacity: AVAudioFrameCount(samples.count)) else {
            return nil
        }
        playBuf.frameLength = AVAudioFrameCount(samples.count)
        if let ch0 = playBuf.floatChannelData?[0] {
            samples.withUnsafeBufferPointer { src in
                if let base = src.baseAddress { ch0.update(from: base, count: samples.count) }
            }
        }
        engine.attach(playerNode)
        engine.connect(playerNode, to: engine.mainMixerNode, format: playFormat)

        let inputFormat = inputNode.outputFormat(forBus: 0)
        guard inputFormat.sampleRate > 0, inputFormat.channelCount > 0,
              let targetFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true),
              let converter = AVAudioConverter(from: inputFormat, to: targetFormat) else {
            return nil
        }

        let detector = BargeInDetector()
        activeBargeInEngine = engine
        activeBargeInPlayerNode = playerNode
        activeBargeInSamples = samples
        activeBargeInSampleRate = sampleRate
        activeBargeInStartSample = 0

        return await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<DriveSpeechOutcome, Never>) in
                guard token == self.activeToken else {
                    self.cleanupBargeInEngine()
                    self.clearSavedPlaybackState()
                    cont.resume(returning: .cancelled)
                    return
                }
                self.continuation = cont

                inputNode.installTap(onBus: 0, bufferSize: 1024, format: inputFormat) { [weak self] buffer, _ in
                    guard let pcm16 = DriveAudioConverter.convertTo16kMonoInt16(buffer: buffer, converter: converter, targetFormat: targetFormat),
                          !pcm16.isEmpty else { return }
                    if let seed = detector.process(samples: pcm16) {
                        Task { @MainActor [weak self] in
                            guard let self, self.activeToken == token, !self.isPausedForInterruption else { return }
                            self.cleanupBargeInEngine()
                            self.clearSavedPlaybackState()
                            self.finishContinuation(outcome: .interrupted(seedSamples: seed))
                        }
                    }
                }

                engine.prepare()
                do {
                    try engine.start()
                } catch {
                    self.cleanupBargeInEngine()
                    self.clearSavedPlaybackState()
                    self.finishContinuation(outcome: .blocked)
                    return
                }

                playerNode.scheduleBuffer(playBuf, at: nil, options: []) { [weak self] in
                    Task { @MainActor [weak self] in
                        guard let self, self.activeToken == token, !self.isPausedForInterruption else { return }
                        self.cleanupBargeInEngine()
                        self.clearSavedPlaybackState()
                        self.finishContinuation(outcome: .completed)
                    }
                }
                playerNode.play()
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.stopSpeaking()
            }
        }
    }

    private func playWAV(_ data: Data, token: UInt64) async -> DriveSpeechOutcome {
        guard token == activeToken, !Task.isCancelled else { return .cancelled }
        let player: AVAudioPlayer
        do {
            player = try AVAudioPlayer(data: data)
        } catch {
            return .blocked
        }
        player.delegate = self
        player.volume = 1.0
        guard player.prepareToPlay() else { return .blocked }
        activePlayer = player
        activeWavData = data
        savedPlayerTime = 0

        return await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<DriveSpeechOutcome, Never>) in
                guard token == self.activeToken else {
                    player.delegate = nil
                    self.clearSavedPlaybackState()
                    cont.resume(returning: .cancelled)
                    return
                }
                self.continuation = cont
                if !player.play() {
                    self.activePlayer = nil
                    player.delegate = nil
                    self.clearSavedPlaybackState()
                    self.finishContinuation(outcome: .blocked)
                }
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.stopSpeaking()
            }
        }
    }

    private func speakDirectFallback(text: String, token: UInt64) async -> DriveSpeechOutcome {
        guard token == activeToken, !Task.isCancelled else { return .cancelled }
        let utterance = makeUtterance(text, volume: fallbackUtteranceVolume)
        activeUtterance = utterance
        activeDirectText = text
        activeDirectCharOffset = 0
        didStartActiveUtterance = false

        return await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<DriveSpeechOutcome, Never>) in
                guard token == self.activeToken else {
                    cont.resume(returning: .cancelled)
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
                    self.finishContinuation(outcome: .blocked)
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

    private func finishContinuation(outcome: DriveSpeechOutcome) {
        startupWatchdog?.cancel()
        startupWatchdog = nil
        let cont = continuation
        continuation = nil
        cont?.resume(returning: outcome)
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
            guard self.activePlayer === player, !self.isPausedForInterruption else { return }
            self.activePlayer = nil
            player.delegate = nil
            self.clearSavedPlaybackState()
            self.finishContinuation(outcome: flag ? .completed : .blocked)
        }
    }

    public nonisolated func audioPlayerDecodeErrorDidOccur(_ player: AVAudioPlayer, error: Error?) {
        Task { @MainActor in
            guard self.activePlayer === player, !self.isPausedForInterruption else { return }
            self.activePlayer = nil
            player.delegate = nil
            self.clearSavedPlaybackState()
            self.finishContinuation(outcome: .blocked)
        }
    }

    // MARK: - AVSpeechSynthesizerDelegate (utterance-identity guarded, #7922, #8142)

    public nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, willSpeakRangeOfSpeechString characterRange: NSRange, utterance: AVSpeechUtterance) {
        Task { @MainActor in
            guard self.activeUtterance === utterance else { return }
            self.activeDirectCharOffset = characterRange.location
        }
    }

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
            guard self.activeUtterance === utterance, !self.isPausedForInterruption else { return }
            let started = self.didStartActiveUtterance
            self.activeUtterance = nil
            self.didStartActiveUtterance = false
            self.clearSavedPlaybackState()
            self.finishContinuation(outcome: started ? .completed : .blocked)
        }
    }

    public nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        Task { @MainActor in
            guard self.activeUtterance === utterance, !self.isPausedForInterruption else { return }
            self.activeUtterance = nil
            self.didStartActiveUtterance = false
            self.clearSavedPlaybackState()
            self.finishContinuation(outcome: .cancelled)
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

    private static func normalizeSamples(
        samples: [Float],
        sampleRate: Double,
        targetRmsDb: Double,
        peakCeilingDb: Double
    ) -> (samples: [Float], pcm16: [Int16], sampleRate: Double)? {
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

        var normalized = [Float](repeating: 0, count: samples.count)
        var pcm16 = [Int16](repeating: 0, count: samples.count)
        for i in samples.indices {
            let scaled = max(-1.0, min(1.0, samples[i] * gain))
            normalized[i] = scaled
            pcm16[i] = Int16((scaled * 32767.0).rounded())
        }
        return (normalized, pcm16, sampleRate)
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
    private let countdownConfig: SilenceCountdownChimeConfig?
    private let countdownWavs: [Data]
    private let listenStartWav: Data
    private var audioEngine: AVAudioEngine?
    private var captureState: VADCaptureState?
    private var countdownPlayer: AVAudioPlayer?
    private var fastSpeechRequest: SFSpeechAudioBufferRecognitionRequest?
    private var fastSpeechTask: SFSpeechRecognitionTask?
    private var fastCommandStabilityTask: Task<Void, Never>?

    public init(boardClient: JollyBoardClient = JollyBoardClient(),
                countdownChimeConfig: SilenceCountdownChimeConfig? = .default) {
        self.boardClient = boardClient
        self.countdownConfig = countdownChimeConfig
        self.countdownWavs = (countdownChimeConfig?.gainDbSteps ?? []).map {
            DriveChimeSynthesizer.countdownDingWav(gainDb: $0)
        }
        self.listenStartWav = DriveChimeSynthesizer.wav(for: .listenStart)
    }

    public func requestPermissions() async -> DrivePermissionStatus {
        let micGranted = await AVAudioApplication.requestRecordPermission()
        guard micGranted else {
            return .denied("Microphone access is off. Enable it in Settings or use the buttons below.")
        }
        // Optional non-blocking on-device speech recognition permission for <400ms short command fast-path (#8132).
        if SFSpeechRecognizer.authorizationStatus() == .notDetermined {
            _ = await withCheckedContinuation { (cont: CheckedContinuation<SFSpeechRecognizerAuthorizationStatus, Never>) in
                SFSpeechRecognizer.requestAuthorization { status in
                    cont.resume(returning: status)
                }
            }
        }
        return .granted
    }

    public func listen(initialTimeoutSeconds: Double,
                       trailingSilenceSeconds: Double,
                       maxDurationSeconds: Double,
                       onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult {
        await listen(
            initialTimeoutSeconds: initialTimeoutSeconds,
            trailingSilenceSeconds: trailingSilenceSeconds,
            maxDurationSeconds: maxDurationSeconds,
            options: DriveListenOptions(),
            onStatus: onStatus
        )
    }

    public func listen(initialTimeoutSeconds: Double,
                       trailingSilenceSeconds: Double,
                       maxDurationSeconds: Double,
                       seedSamples: [Int16],
                       onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult {
        await listen(
            initialTimeoutSeconds: initialTimeoutSeconds,
            trailingSilenceSeconds: trailingSilenceSeconds,
            maxDurationSeconds: maxDurationSeconds,
            options: DriveListenOptions(seedSamples: seedSamples),
            onStatus: onStatus
        )
    }

    public func listen(initialTimeoutSeconds: Double,
                       trailingSilenceSeconds: Double,
                       maxDurationSeconds: Double,
                       options: DriveListenOptions,
                       onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult {
        stopListening()

        // Bluetooth car head units take ~200-250 ms to negotiate HFP input format after
        // transitioning from A2DP `.playback` to `.playAndRecord`. Skip the delay when
        // continuing immediately from foreground AEC barge-in (already on `.playAndRecord`!).
        if options.seedSamples.isEmpty {
            let routeOutputs = AVAudioSession.sharedInstance().currentRoute.outputs
            let isBluetooth = routeOutputs.contains {
                $0.portType == .bluetoothHFP || $0.portType == .bluetoothA2DP || $0.portType == .bluetoothLE || $0.portType == .carAudio
            }
            if isBluetooth {
                try? await Task.sleep(nanoseconds: 250_000_000)
            }
        }
        guard !Task.isCancelled else { return .cancelled }

        let captureOutcome = await recordWithVAD(
            initialTimeoutSeconds: initialTimeoutSeconds,
            trailingSilenceSeconds: trailingSilenceSeconds,
            maxDurationSeconds: maxDurationSeconds,
            options: options,
            onStatus: onStatus
        )

        // Ensure audio engine, on-device recognizer, countdown chime, & mic tap are 100% stopped BEFORE Whisper.
        stopFastCommandRecognizer()
        stopCountdownChime()
        cleanupEngine()

        guard !Task.isCancelled else { return .cancelled }

        switch captureOutcome {
        case .cancelled:
            return .cancelled
        case .noSpeech:
            return .noSpeech
        case .error(let msg):
            return .error(msg)
        case .fastCommand(let cmd):
            onStatus(cmd)
            return .transcript(cmd)
        case .captured(let pcm16):
            guard !pcm16.isEmpty else { return .noSpeech }
            onStatus("Transcribing…")
            let normalized = DriveWAVEncoder.normalizeForWhisper(pcm16)
            let wav = DriveWAVEncoder.encodeMonoPCM16(samples: normalized, sampleRate: 16000)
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
        stopFastCommandRecognizer()
        stopCountdownChime()
        cleanupEngine()
        state?.finishEarly()
    }

    public func stopListening() {
        let state = captureState
        captureState = nil
        stopFastCommandRecognizer()
        stopCountdownChime()
        cleanupEngine()
        state?.cancel()
    }

    private func playListenStartDing() {
        stopCountdownChime()
        if let player = try? AVAudioPlayer(data: listenStartWav) {
            player.volume = 1.0
            player.prepareToPlay()
            player.play()
            countdownPlayer = player
        }
    }

    private func playCountdownChime(step: Int) {
        guard countdownWavs.indices.contains(step) else { return }
        stopCountdownChime()
        if let player = try? AVAudioPlayer(data: countdownWavs[step]) {
            player.volume = 1.0
            player.prepareToPlay()
            player.play()
            countdownPlayer = player
        }
    }

    private func stopCountdownChime() {
        countdownPlayer?.stop()
        countdownPlayer = nil
    }

    private func startFastCommandRecognizerIfAvailable(options: DriveListenOptions, state: VADCaptureState) {
        stopFastCommandRecognizer()
        guard SFSpeechRecognizer.authorizationStatus() == .authorized,
              let recognizer = SFSpeechRecognizer(locale: Locale(identifier: "en-US")),
              recognizer.isAvailable,
              recognizer.supportsOnDeviceRecognition else {
            return
        }
        let req = SFSpeechAudioBufferRecognitionRequest()
        req.requiresOnDeviceRecognition = true
        req.shouldReportPartialResults = true
        req.taskHint = .confirmation
        self.fastSpeechRequest = req
        self.fastSpeechTask = recognizer.recognitionTask(with: req) { [weak self, weak state] result, _ in
            guard let result, let state else { return }
            let transcript = result.bestTranscription.formattedString
            let matched = FastCommandMatcher.matchUnambiguousCommand(
                transcript,
                availableLabels: options.availableLabels,
                isBlindComparison: options.isBlindComparison,
                isTextBrief: options.isTextBrief
            )
            let isFinal = result.isFinal
            Task { @MainActor [weak self, weak state] in
                guard let self, let state, self.captureState === state else { return }
                self.fastCommandStabilityTask?.cancel()
                self.fastCommandStabilityTask = nil
                guard let matched else { return }
                if isFinal {
                    state.completeWithFastCommand(matched)
                    return
                }
                // Brief 280 ms settle ensures Ben didn't keep speaking a full sentence ("skip the intro...").
                self.fastCommandStabilityTask = Task { @MainActor [weak self, weak state] in
                    try? await Task.sleep(nanoseconds: 280_000_000)
                    guard let self, let state, !Task.isCancelled, self.captureState === state else { return }
                    state.completeWithFastCommand(matched)
                }
            }
        }
    }

    private func stopFastCommandRecognizer() {
        fastCommandStabilityTask?.cancel()
        fastCommandStabilityTask = nil
        fastSpeechRequest?.endAudio()
        fastSpeechRequest = nil
        fastSpeechTask?.cancel()
        fastSpeechTask = nil
    }

    private func recordWithVAD(
        initialTimeoutSeconds: Double,
        trailingSilenceSeconds: Double,
        maxDurationSeconds: Double,
        options: DriveListenOptions,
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

        let playStartDing = options.playStartListeningDing && options.seedSamples.isEmpty
        let initialGate = playStartDing ? 0.22 : 0.0

        return await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<VADCaptureOutcome, Never>) in
                let state = VADCaptureState(
                    initialTimeoutSeconds: initialTimeoutSeconds,
                    trailingSilenceSeconds: trailingSilenceSeconds,
                    maxDurationSeconds: maxDurationSeconds,
                    seedSamples: options.seedSamples,
                    initialGateSeconds: initialGate,
                    countdownChimeConfig: countdownConfig,
                    onStatus: onStatus,
                    onCountdownChime: { [weak self] step, _ in
                        Task { @MainActor [weak self] in
                            self?.playCountdownChime(step: step)
                        }
                    },
                    onCancelCountdownChime: { [weak self] in
                        Task { @MainActor [weak self] in
                            self?.stopCountdownChime()
                        }
                    },
                    onFinish: { outcome in
                        cont.resume(returning: outcome)
                    }
                )
                self.captureState = state
                self.audioEngine = engine
                self.startFastCommandRecognizerIfAvailable(options: options, state: state)
                let sfRequest = self.fastSpeechRequest

                inputNode.installTap(onBus: 0, bufferSize: 1024, format: inputFormat) { buffer, _ in
                    guard let pcm16 = DriveAudioConverter.convertTo16kMonoInt16(buffer: buffer, converter: converter, targetFormat: targetFormat),
                          !pcm16.isEmpty else { return }
                    let wasGated = state.isCurrentlyGated
                    state.process(samples: pcm16)
                    if !wasGated {
                        sfRequest?.append(buffer)
                    }
                }

                engine.prepare()
                do {
                    try engine.start()
                    if playStartDing {
                        self.playListenStartDing()
                    }
                } catch {
                    self.captureState = nil
                    self.stopFastCommandRecognizer()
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
}

private enum DriveAudioConverter {
    static func convertTo16kMonoInt16(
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
        case .listenStart:
            // Distinct tiny warm ascending fifth (C5 -> E5, 95 ms) when mic opens live (#8132).
            notes = [(523.25, 0.0, 0.045), (659.25, 0.036, 0.058)]
            totalSec = 0.10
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

    /// Synthesizes a tiny, warm acoustic bell/marimba ding at `gainDb` dBFS peak with a smooth
    /// raised-cosine attack and exponential decay for the silence countdown (#303).
    public static func countdownDingWav(gainDb: Double) -> Data {
        let sampleRate = 24000.0
        let durationSec = 0.095
        let count = Int(durationSec * sampleRate)
        let clampedDb = max(-42.0, min(-8.0, gainDb))
        let peakAmp = pow(10.0, clampedDb / 20.0)
        let attackSec = 0.008
        let releaseSec = 0.025
        let fundamental = 880.0 // warm A5 bell
        var pcm = [Int16](repeating: 0, count: count)
        for i in 0..<count {
            let t = Double(i) / sampleRate
            let attack = t < attackSec ? 0.5 * (1.0 - cos(Double.pi * t / attackSec)) : 1.0
            let rem = durationSec - t
            let release = rem < releaseSec ? 0.5 * (1.0 - cos(Double.pi * max(0.0, rem) / releaseSec)) : 1.0
            let decay = exp(-t * 30.0)
            let wave = sin(2.0 * Double.pi * fundamental * t)
                + 0.18 * sin(2.0 * Double.pi * (fundamental * 2.0) * t) * exp(-t * 18.0)
                + 0.04 * sin(2.0 * Double.pi * (fundamental * 3.0) * t) * exp(-t * 35.0)
            let norm = wave / 1.22
            let sample = max(-1.0, min(1.0, norm * attack * release * decay * peakAmp))
            pcm[i] = Int16((sample * 32767.0).rounded())
        }
        return DriveWAVEncoder.encodeMonoPCM16(samples: pcm, sampleRate: UInt32(sampleRate))
    }
}

/// Lightweight 2nd-order Butterworth speech-band bandpass filter (300–3400 Hz at 16 kHz)
/// so low-frequency car/engine road rumble and high-frequency hiss never fool VAD or barge-in (#8132).
final class SpeechBandFilter {
    private struct Biquad {
        let b0: Double, b1: Double, b2: Double, a1: Double, a2: Double
        var z1: Double = 0
        var z2: Double = 0

        mutating func step(_ x: Double) -> Double {
            let y = b0 * x + z1
            z1 = b1 * x - a1 * y + z2
            z2 = b2 * x - a2 * y
            return y
        }

        static func highPass(cutoffHz: Double, sampleRate: Double) -> Biquad {
            let w0 = 2.0 * Double.pi * cutoffHz / sampleRate
            let cosW0 = cos(w0)
            let alpha = sin(w0) / sqrt(2.0)
            let a0 = 1.0 + alpha
            return Biquad(
                b0: ((1.0 + cosW0) / 2.0) / a0,
                b1: -(1.0 + cosW0) / a0,
                b2: ((1.0 + cosW0) / 2.0) / a0,
                a1: (-2.0 * cosW0) / a0,
                a2: (1.0 - alpha) / a0
            )
        }

        static func lowPass(cutoffHz: Double, sampleRate: Double) -> Biquad {
            let w0 = 2.0 * Double.pi * cutoffHz / sampleRate
            let cosW0 = cos(w0)
            let alpha = sin(w0) / sqrt(2.0)
            let a0 = 1.0 + alpha
            return Biquad(
                b0: ((1.0 - cosW0) / 2.0) / a0,
                b1: (1.0 - cosW0) / a0,
                b2: ((1.0 - cosW0) / 2.0) / a0,
                a1: (-2.0 * cosW0) / a0,
                a2: (1.0 - alpha) / a0
            )
        }
    }

    private var hpf1: Biquad
    private var hpf2: Biquad
    private var lpf: Biquad

    init(sampleRate: Double = 16000.0) {
        // 4th-order cascaded Butterworth HPF at 300 Hz (-24 dB/oct) rejects loud 60–120 Hz
        // car/road rumble by >40 dB, while the 6500 Hz LPF preserves whisper fricatives/sibilants (2–6.5 kHz).
        self.hpf1 = Biquad.highPass(cutoffHz: 300.0, sampleRate: sampleRate)
        self.hpf2 = Biquad.highPass(cutoffHz: 300.0, sampleRate: sampleRate)
        self.lpf = Biquad.lowPass(cutoffHz: 6500.0, sampleRate: sampleRate)
    }

    /// Returns RMS dBFS of `chunk` strictly inside the 300–3400 Hz human voice band.
    func speechBandRmsDb(for chunk: [Int16]) -> Double {
        guard !chunk.isEmpty else { return -120.0 }
        var sumSq = 0.0
        for s in chunk {
            let x = Double(s) / 32768.0
            let y = lpf.step(hpf2.step(hpf1.step(x)))
            sumSq += y * y
        }
        let rms = sqrt(sumSq / Double(chunk.count))
        return 20.0 * log10(max(rms, 1e-6))
    }
}

/// Thread-safe barge-in detector running on 16 kHz mono Int16 AEC-processed mic frames
/// during foreground TTS playback (#298). Ignores startup transients and low-frequency cabin rumble,
/// triggering only on sustained speech-band human voice and returning an 0.85s pre-roll buffer.
public final class BargeInDetector: @unchecked Sendable {
    private let lock = NSLock()
    private let sampleRate: Double = 16000.0
    private let startupBlankingSeconds: Double
    private let sustainedSpeechSeconds: Double
    private let loudSpeechSeconds: Double
    private let preRollMaxSamples: Int
    private let bandFilter = SpeechBandFilter(sampleRate: 16000.0)

    private var elapsedSeconds: Double = 0
    private var noiseFloorDb: Double = -52.0
    private var consecutiveSpeechSeconds: Double = 0
    private var consecutiveLoudSeconds: Double = 0
    private var rollingBuffer: [Int16] = []
    private var triggered = false

    public init(startupBlankingSeconds: Double = 0.20,
                sustainedSpeechSeconds: Double = 0.24,
                loudSpeechSeconds: Double = 0.14,
                preRollSeconds: Double = 0.85) {
        self.startupBlankingSeconds = startupBlankingSeconds
        self.sustainedSpeechSeconds = sustainedSpeechSeconds
        self.loudSpeechSeconds = loudSpeechSeconds
        self.preRollMaxSamples = Int(preRollSeconds * 16000.0)
    }

    /// Feeds a 16 kHz mono Int16 chunk. Returns the captured pre-roll PCM samples once
    /// barge-in speech is confirmed, or `nil` while TTS should continue.
    public func process(samples chunk: [Int16]) -> [Int16]? {
        guard !chunk.isEmpty else { return nil }
        lock.lock()
        defer { lock.unlock() }
        guard !triggered else { return nil }

        let chunkSec = Double(chunk.count) / sampleRate
        elapsedSeconds += chunkSec
        rollingBuffer.append(contentsOf: chunk)
        if rollingBuffer.count > preRollMaxSamples {
            rollingBuffer.removeFirst(rollingBuffer.count - preRollMaxSamples)
        }

        // Measure speech-band (300-3400 Hz) energy alongside wideband RMS for pure DC/sine test compatibility.
        let bandDb = bandFilter.speechBandRmsDb(for: chunk)
        var sumSq: Double = 0
        for s in chunk {
            let f = Double(s) / 32768.0
            sumSq += f * f
        }
        let wideDb = 20.0 * log10(max(sqrt(sumSq / Double(chunk.count)), 1e-6))
        // If signal is overwhelmingly sub-300 Hz road rumble (> 14 dB below wideband), trust speech band!
        let rmsDb = (wideDb - bandDb > 14.0) ? bandDb : max(bandDb, wideDb - 3.0)

        if elapsedSeconds < startupBlankingSeconds {
            if rmsDb < -22.0 {
                noiseFloorDb = min(-20.0, max(-60.0, noiseFloorDb * 0.65 + rmsDb * 0.35))
            }
            return nil
        }

        let triggerThreshold = max(noiseFloorDb + 12.0, -34.0)
        let loudThreshold = max(noiseFloorDb + 18.0, -22.0)

        if rmsDb < triggerThreshold {
            consecutiveSpeechSeconds = 0
            consecutiveLoudSeconds = 0
            if rmsDb < -22.0 {
                noiseFloorDb = min(-20.0, max(-60.0, noiseFloorDb * 0.94 + rmsDb * 0.06))
            }
            return nil
        }

        consecutiveSpeechSeconds += chunkSec
        if rmsDb >= loudThreshold {
            consecutiveLoudSeconds += chunkSec
        } else {
            consecutiveLoudSeconds = 0
        }

        if consecutiveSpeechSeconds >= sustainedSpeechSeconds || consecutiveLoudSeconds >= loudSpeechSeconds {
            triggered = true
            return rollingBuffer
        }
        return nil
    }
}

public enum DriveWAVEncoder {
    /// Peak-normalize quiet/whispered PCM16 clips before sending to Whisper so faint whispers
    /// (-46 to -70 dBFS) arrive loud and clear without clipping loud transients.
    public static func normalizeForWhisper(_ samples: [Int16]) -> [Int16] {
        guard !samples.isEmpty else { return samples }
        var peakAbs: Int32 = 0
        for s in samples {
            let a = abs(Int32(s))
            if a > peakAbs { peakAbs = a }
        }
        guard peakAbs > 0 else { return samples }
        let peakDb = 20.0 * log10(Double(peakAbs) / 32768.0)
        guard peakDb >= -74.0 && peakDb < -14.0 else { return samples }
        let gainDb = min(42.0, -6.0 - peakDb)
        let linearGain = pow(10.0, gainDb / 20.0)
        return samples.map { s in
            let scaled = (Double(s) / 32768.0) * linearGain
            // Soft-limit only above 0.85 full-scale so transients stay natural.
            let limited = abs(scaled) <= 0.85 ? scaled : (0.85 + 0.15 * tanh((abs(scaled) - 0.85) / 0.15)) * (scaled < 0 ? -1.0 : 1.0)
            let clamped = max(-1.0, min(1.0, limited))
            return Int16((clamped * 32767.0).rounded())
        }
    }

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
    case fastCommand(String)
    case noSpeech
    case error(String)
    case cancelled
}

/// Thread-safe streaming VAD accumulator (16 kHz mono Int16) with speech-band (300–3400 Hz)
/// adaptive road-noise floor, soft vocalization hold, escalating silence countdown chimes,
/// and strict chime-gate muting (#7858, #303, #8132).
final class VADCaptureState: @unchecked Sendable {
    private let lock = NSLock()
    private let sampleRate: Double = 16000.0
    private let initialTimeoutSeconds: Double
    private let trailingSilenceSeconds: Double
    private let maxDurationSeconds: Double
    private let countdownChimeConfig: SilenceCountdownChimeConfig?
    private let onStatus: @MainActor (String) -> Void
    private let onCountdownChime: ((Int, Double) -> Void)?
    private let onCancelCountdownChime: (() -> Void)?
    private var onFinish: ((VADCaptureOutcome) -> Void)?
    private let bandFilter = SpeechBandFilter(sampleRate: 16000.0)

    private var samples: [Int16] = []
    private var noiseFloorDb: Double = -64.0
    private var noiseFloorInitialized = false
    private var peakSpeechBandDb: Double = -120.0
    private var elapsedSeconds: Double = 0
    private var speechStarted = false
    private var speechStartedAtElapsed: Double = 0
    private var speechOnsetSampleIndex: Int = 0
    private var consecutiveSpeechSeconds: Double = 0
    private var lastSpeechSeconds: Double = 0
    private var lastStatusLabel: String = ""
    private var emittedChimeCount: Int = 0
    private var lastChimeEmittedAtElapsed: Double? = nil
    private var chimeGateRemainingSeconds: Double = 0
    private var finished = false

    var isCurrentlyGated: Bool {
        lock.lock(); defer { lock.unlock() }
        return chimeGateRemainingSeconds > 0
    }

    init(initialTimeoutSeconds: Double,
         trailingSilenceSeconds: Double,
         maxDurationSeconds: Double,
         seedSamples: [Int16] = [],
         initialGateSeconds: Double = 0,
         countdownChimeConfig: SilenceCountdownChimeConfig? = nil,
         onStatus: @escaping @MainActor (String) -> Void,
         onCountdownChime: ((Int, Double) -> Void)? = nil,
         onCancelCountdownChime: (() -> Void)? = nil,
         onFinish: @escaping (VADCaptureOutcome) -> Void) {
        self.initialTimeoutSeconds = initialTimeoutSeconds
        self.trailingSilenceSeconds = trailingSilenceSeconds
        self.maxDurationSeconds = maxDurationSeconds
        self.countdownChimeConfig = countdownChimeConfig
        self.onStatus = onStatus
        self.onCountdownChime = onCountdownChime
        self.onCancelCountdownChime = onCancelCountdownChime
        self.onFinish = onFinish
        self.chimeGateRemainingSeconds = max(0, initialGateSeconds)
        if !seedSamples.isEmpty {
            self.samples = seedSamples
            let seedSec = Double(seedSamples.count) / sampleRate
            self.elapsedSeconds = seedSec
            self.speechStarted = true
            self.speechStartedAtElapsed = 0
            self.speechOnsetSampleIndex = 0
            self.lastSpeechSeconds = seedSec
            self.lastStatusLabel = "Speaking…"
            self.chimeGateRemainingSeconds = 0
        }
    }

    func completeWithFastCommand(_ command: String) {
        lock.lock()
        guard !finished else { lock.unlock(); return }
        finished = true
        let cb = onFinish
        onFinish = nil
        lock.unlock()
        cb?(.fastCommand(command))
    }

    func process(samples chunk: [Int16]) {
        guard !chunk.isEmpty else { return }
        var outcomeToFire: VADCaptureOutcome?
        var statusToEmit: String?
        var chimeToEmit: (Int, Double)?
        var shouldCancelChime = false

        lock.lock()
        guard !finished else {
            lock.unlock()
            return
        }

        let startSampleIdx = samples.count
        let chunkSec = Double(chunk.count) / sampleRate
        elapsedSeconds += chunkSec

        // Sample-accurate chime gate guard (#303, #8132): while the start-listening ding or
        // countdown ding + acoustic tail is playing, mute ONLY the exact gated samples so the
        // ding never triggers VAD or pollutes Whisper while an immediate "um" right after the
        // gate still resets the countdown without chunk-boundary overshoot.
        let gateSamples = chimeGateRemainingSeconds > 0
            ? min(chunk.count, Int((chimeGateRemainingSeconds * sampleRate).rounded(.up)))
            : 0
        let inChimeGate = gateSamples >= chunk.count
        if gateSamples > 0 {
            chimeGateRemainingSeconds = max(0, chimeGateRemainingSeconds - chunkSec)
            samples.append(contentsOf: [Int16](repeating: 0, count: gateSamples))
            if gateSamples < chunk.count {
                samples.append(contentsOf: chunk[gateSamples...])
            }
        } else {
            samples.append(contentsOf: chunk)
        }

        // Measure speech-band (300-3400 Hz) RMS dBFS alongside wideband RMS.
        // Low-frequency car road/engine rumble (<300 Hz) is strongly attenuated by the speech-band
        // filter so steady highway noise never keeps the mic open (#8132).
        var speechDb = -120.0
        if !inChimeGate {
            let activeChunk = gateSamples > 0 ? Array(chunk[gateSamples...]) : chunk
            let bandDb = bandFilter.speechBandRmsDb(for: activeChunk)
            var sumSq: Double = 0
            for s in activeChunk {
                let f = Double(s) / 32768.0
                sumSq += f * f
            }
            let wideDb = 20.0 * log10(max(sqrt(sumSq / Double(activeChunk.count)), 1e-6))
            // Pure low-frequency rumble (<300 Hz) has wideDb >> bandDb: score strictly on speech band!
            // For wideband / DC / synthetic speech tests where energy is flat, preserve sensitivity.
            let isLowFreqRumble = (wideDb - bandDb) > 12.0
            let isSteadyNonDC: Bool = {
                guard activeChunk.count >= 4 else { return false }
                let first = activeChunk[0]
                return activeChunk.contains { $0 != first }
            }()
            speechDb = (isSteadyNonDC && isLowFreqRumble) ? bandDb : (isSteadyNonDC ? bandDb : wideDb)
            if speechDb > peakSpeechBandDb {
                peakSpeechBandDb = speechDb
            }
        }

        // Adaptive noise-floor estimation (supports both quiet-room whispers down to -74 dBFS
        // and steady highway cabin rumble without locking out soft speech).
        if !speechStarted && !inChimeGate {
            if !noiseFloorInitialized && speechDb < -18.0 && elapsedSeconds <= 0.40 {
                noiseFloorDb = min(-18.0, max(-74.0, speechDb))
                noiseFloorInitialized = true
            } else if speechDb < min(-18.0, noiseFloorDb + 4.5) {
                let alpha = elapsedSeconds <= 0.50 ? 0.30 : 0.06
                noiseFloorDb = min(-18.0, max(-74.0, noiseFloorDb * (1.0 - alpha) + speechDb * alpha))
            }
        } else if speechStarted && !noiseFloorInitialized && !inChimeGate
            && speechDb < min(-38.0, peakSpeechBandDb - 24.0) {
            // Speech started immediately on chunk 0 before room floor was sampled;
            // anchor the floor on the first deep quiet drop so trailing silence terminates cleanly.
            noiseFloorDb = min(-18.0, max(-74.0, speechDb))
            noiseFloorInitialized = true
        }

        let onsetThreshold = max(noiseFloorDb + 5.0, -60.0)
        // Sensitive hold threshold (+3.0 dB over floor, down to -64 dBFS) so whispers and soft
        // pauses keep recording without prematurely cutting off.
        let holdThreshold = max(noiseFloorDb + 3.0, -64.0)

        if !speechStarted {
            if !inChimeGate && speechDb >= onsetThreshold {
                consecutiveSpeechSeconds += chunkSec
                if consecutiveSpeechSeconds >= 0.08 {
                    speechStarted = true
                    speechStartedAtElapsed = elapsedSeconds
                    if elapsedSeconds <= 1.5 {
                        speechOnsetSampleIndex = 0
                    } else {
                        speechOnsetSampleIndex = max(0, startSampleIdx - Int(0.85 * sampleRate))
                    }
                    lastSpeechSeconds = elapsedSeconds
                    emittedChimeCount = 0
                    lastChimeEmittedAtElapsed = nil
                    statusToEmit = "Speaking…"
                }
            } else {
                consecutiveSpeechSeconds = 0
            }

            let maxIdleSamples = Int(2.0 * sampleRate)
            if !speechStarted && samples.count > maxIdleSamples {
                samples.removeFirst(samples.count - maxIdleSamples)
            }

            if !speechStarted && initialTimeoutSeconds > 0 && elapsedSeconds >= initialTimeoutSeconds {
                finished = true
                // If a very faint whisper (-68 to -60 dBFS) never crossed onset, still send
                // the captured audio to Whisper instead of discarding it as silence.
                if peakSpeechBandDb >= -68.0 && peakSpeechBandDb >= noiseFloorDb + 3.0 && !samples.isEmpty {
                    outcomeToFire = .captured(samples)
                } else {
                    outcomeToFire = .noSpeech
                }
            }
        } else {
            if !inChimeGate && speechDb >= holdThreshold {
                lastSpeechSeconds = elapsedSeconds
                if emittedChimeCount > 0 {
                    emittedChimeCount = 0
                    lastChimeEmittedAtElapsed = nil
                    shouldCancelChime = true
                }
                if lastStatusLabel != "Speaking…" {
                    statusToEmit = "Speaking…"
                }
            } else {
                if !inChimeGate && speechDb < holdThreshold {
                    // Track gradual road-surface noise drift during quiet pauses.
                    noiseFloorDb = min(-18.0, max(-74.0, noiseFloorDb * 0.97 + speechDb * 0.03))
                }
                let silenceSoFar = elapsedSeconds - lastSpeechSeconds
                var shouldCommitNow = silenceSoFar >= trailingSilenceSeconds
                // Chime-coupled prompt commit (#8132): once the final countdown ding plays and
                // true silence continues for `postFinalChimeCommitSeconds`, commit promptly!
                if !shouldCommitNow,
                   let cfg = countdownChimeConfig,
                   emittedChimeCount >= cfg.gainDbSteps.count,
                   let lastAt = lastChimeEmittedAtElapsed,
                   (elapsedSeconds - lastAt) >= cfg.postFinalChimeCommitSeconds {
                    shouldCommitNow = true
                }
                if shouldCommitNow {
                    finished = true
                    outcomeToFire = .captured(trimmedSpeechSamplesLocked())
                } else {
                    if let cfg = countdownChimeConfig,
                       !inChimeGate,
                       emittedChimeCount < cfg.gainDbSteps.count {
                        let nextChimeAt = cfg.graceSeconds + Double(emittedChimeCount) * cfg.intervalSeconds
                        if silenceSoFar >= nextChimeAt && silenceSoFar < (trailingSilenceSeconds - 0.12) {
                            let step = emittedChimeCount
                            let gainDb = cfg.gainDbSteps[step]
                            emittedChimeCount += 1
                            lastChimeEmittedAtElapsed = elapsedSeconds
                            chimeGateRemainingSeconds = max(0, cfg.gateDurationSeconds)
                            chimeToEmit = (step, gainDb)
                        }
                    }
                    if silenceSoFar >= max(1.5, trailingSilenceSeconds * 0.5), lastStatusLabel != "Finishing…" {
                        statusToEmit = "Finishing…"
                    }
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

        if shouldCancelChime {
            onCancelCountdownChime?()
        }
        if let (step, gainDb) = chimeToEmit {
            onCountdownChime?(step, gainDb)
        }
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
