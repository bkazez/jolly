import Foundation
import SwiftUI
#if os(iOS)
import AVFoundation
import UIKit
#endif

/// Hands-free Driving Mode state machine for both **Full Jolly** (all board items +
/// replies + LUFS-normalized mixes + Talk to Overlord) and **Mixes Only**.
///
/// Audio & podcast coexistence guarantees:
/// 1. **TTS & Music clips**: ALWAYS use exclusive `.playback` / `.default` (pauses
///    podcasts reliably even from background, full-fidelity stereo A2DP for music,
///    calm quiet TTS volume, calm beat before audio or mic).
/// 2. **Voice capture (Whisper STT)**: ONLY activates `.playAndRecord` in the foreground
///    STRICTLY AFTER TTS/music finishes, with 3.8s trailing pause tolerance.
/// 3. **Idle (`.waiting`)**: stops all engines cleanly, retries `setActive(false, options:
///    [.notifyOthersOnDeactivation])` until confirmed, and waits `>= 3.5s` before any
///    background `.mixWithOthers` keepalive so podcasts auto-resume reliably.
@MainActor
public final class DriveController: ObservableObject {

    public struct Configuration: Sendable {
        public var pollIntervalSeconds: Double = 12.0
        public var playFullThresholdSeconds: Double = 45.0
        public var maxClipSeconds: Double = 35.0
        /// Must be >= 3.5s after confirmed deactivation so CarPlay/Bluetooth A2DP podcast
        /// auto-resume completes cleanly before `.mixWithOthers` keepalive starts (#7876).
        public var backgroundKeepaliveDelaySeconds: Double = 4.0
        /// Calm silence after intro TTS before playing music or opening the mic (#7654, #7802).
        public var calmBeatSeconds: Double = 0.85
        /// Shorter calm beat after "Option A." / "Option B." or between music end and question.
        public var optionBeatSeconds: Double = 0.45
        /// Trailing pause tolerance after speech before sending to Whisper (#7858, #7860).
        public var trailingSilenceSeconds: Double = 3.8
        public var initialListenTimeoutSeconds: Double = 10.0
        public var fyiListenTimeoutSeconds: Double = 4.5
        public var maxUtteranceSeconds: Double = 45.0
        public var playbackPollIntervalSeconds: Double = 0.1
        public var managesIdleTimer: Bool = true
        public var defaultScope: DriveModeScope = .fullJolly
        /// Durable UserDefaults key persisting heard/skipped item signatures across restarts (#8014, #8016).
        /// Set to `nil` in isolated unit tests.
        public var persistenceKey: String? = "jolly-drive-handled-signatures-v1"

        public init() {}
    }

    private enum ManualAction {
        case pick(String)
        case approve
        case dismiss
        case reply
        case interrupt
        case replay
        case skip
        case stop
    }

    @Published public private(set) var state: DriveModeState = .inactive
    @Published public private(set) var isActive: Bool = false
    @Published public var scope: DriveModeScope
    @Published public private(set) var alwaysListenWakeMode: Bool = false
    @Published public private(set) var activeLabels: [String] = []
    @Published public private(set) var isSingleTrackReview: Bool = false
    @Published public private(set) var isTextBriefReview: Bool = false
    @Published public private(set) var activeHighlightLabel: String? = nil
    @Published public private(set) var tapOnlyMode: Bool = false
    @Published public private(set) var isMicRecording: Bool = false
    @Published public private(set) var isSpeaking: Bool = false
    @Published public private(set) var isInterruptible: Bool = false
    @Published public private(set) var pendingQueueCount: Int = 0
    @Published public private(set) var lastError: String? = nil

    private let audioSession: DriveAudioSessionControlling
    private let speech: DriveSpeechSynthesizing
    private let recognizer: DriveSpeechRecognizing
    private var playback: DriveAudioPlayer?
    private var provider: DriveItemProvider?
    private let config: Configuration
    private let onActivateChange: ((Bool) -> Void)?

    private var runTask: Task<Void, Never>?
    private var pollSleepTask: Task<Void, Never>?
    private var keepaliveDelayTask: Task<Void, Never>?
    private var immediatePollSignal: CheckedContinuation<Void, Never>?
    private var manualActionWaiter: CheckedContinuation<ManualAction, Never>?
    private var pendingManualAction: ManualAction?
    private var pendingInterruptSeedSamples: [Int16] = []
    private var pendingTalkToOverlord = false
    private var cancelComposeRequested = false
    private var isInBackground = false
    private var isPlayingAudioClip = false
    private var isPausedForNavInterruption = false
    private var interruptionObserver: NSObjectProtocol?
    private var lastDeactivatedAt: ContinuousClock.Instant?

    /// Maps `item.id` -> `revisionSignature` for answered, dismissed, or explicitly skipped items.
    private var handledSignatures: [String: String] = [:]
    /// In-flight resolution keys (`item.id|revisionSignature`) preventing duplicate submissions (#7958).
    private var inFlightResolutionKeys: Set<String> = []
    /// Items whose TTS failed to play audibly (e.g. blocked in background) — auto-played on foreground (#7902).
    private var deferredUnreadSignatures: [String: String] = [:]
    /// Non-FYI items read aloud while backgrounded (mic could not open) — surfaced immediately on foreground.
    private var backgroundAnnouncedSignatures: [String: String] = [:]
    /// Items that were already read audibly in background (with revision signature + timestamp),
    /// so switching to foreground quickly opens listening directly without double-reading.
    private var alreadyReadInBackground: [String: (signature: String, at: ContinuousClock.Instant)] = [:]

    public init(audioSession: DriveAudioSessionControlling,
                speech: DriveSpeechSynthesizing,
                recognizer: DriveSpeechRecognizing,
                playback: DriveAudioPlayer? = nil,
                provider: DriveItemProvider? = nil,
                configuration: Configuration = Configuration(),
                onActivateChange: ((Bool) -> Void)? = nil) {
        self.audioSession = audioSession
        self.speech = speech
        self.recognizer = recognizer
        self.playback = playback
        self.provider = provider
        self.config = configuration
        self.scope = configuration.defaultScope
        self.onActivateChange = onActivateChange
        self.handledSignatures = Self.loadHandledSignatures(key: configuration.persistenceKey)
        #if os(iOS)
        self.interruptionObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.interruptionNotification,
            object: AVAudioSession.sharedInstance(),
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
        #endif
    }

    deinit {
        if let obs = interruptionObserver {
            NotificationCenter.default.removeObserver(obs)
        }
    }

    private static func loadHandledSignatures(key: String?) -> [String: String] {
        guard let key, !key.isEmpty,
              let stored = UserDefaults.standard.dictionary(forKey: key) as? [String: String] else {
            return [:]
        }
        return stored
    }

    private func markHandled(_ item: DriveItem) {
        handledSignatures[item.id] = item.revisionSignature
        persistHandledSignatures()
    }

    private func unmarkHandled(_ itemId: String) {
        handledSignatures.removeValue(forKey: itemId)
        persistHandledSignatures()
    }

    private func persistHandledSignatures() {
        guard let key = config.persistenceKey, !key.isEmpty else { return }
        if handledSignatures.count > 500 {
            let trimmed = Dictionary(uniqueKeysWithValues: Array(handledSignatures.suffix(400)))
            handledSignatures = trimmed
        }
        UserDefaults.standard.set(handledSignatures, forKey: key)
    }

    public func configure(playback: DriveAudioPlayer, provider: DriveItemProvider) {
        self.playback = playback
        self.provider = provider
    }

    // MARK: - Lifecycle

    public func start(scope: DriveModeScope? = nil, allowTapOnlyOnDenied: Bool = false) {
        guard !isActive else { return }
        if let scope { self.scope = scope }
        self.lastError = nil
        self.tapOnlyMode = false
        self.pendingManualAction = nil
        self.pendingInterruptSeedSamples = []
        self.pendingTalkToOverlord = false
        self.cancelComposeRequested = false
        self.deferredUnreadSignatures.removeAll()
        self.backgroundAnnouncedSignatures.removeAll()
        self.alreadyReadInBackground.removeAll()
        self.inFlightResolutionKeys.removeAll()
        self.isMicRecording = false
        self.isSpeaking = false
        self.isInterruptible = false
        self.isPlayingAudioClip = false
        self.isActive = true
        self.state = .requestingPermissions

        onActivateChange?(true)
        #if os(iOS)
        if config.managesIdleTimer {
            UIApplication.shared.isIdleTimerDisabled = true
        }
        #endif

        runTask?.cancel()
        runTask = Task { [weak self] in
            await self?.runSession(allowTapOnlyOnDenied: allowTapOnlyOnDenied)
        }
    }

    public func continueWithTapButtonsOnly() {
        guard isActive else { return }
        tapOnlyMode = true
        alwaysListenWakeMode = false
        lastError = nil
        runTask?.cancel()
        runTask = Task { [weak self] in
            await self?.runMainLoop()
        }
    }

    public func setScope(_ next: DriveModeScope) {
        guard scope != next else { return }
        scope = next
        triggerImmediatePollIfActive()
    }

    public func setAlwaysListenWakeMode(_ enabled: Bool) {
        let next = enabled && !tapOnlyMode
        guard alwaysListenWakeMode != next else { return }
        alwaysListenWakeMode = next
        if !alwaysListenWakeMode {
            recognizer.stopListening()
            if isActive && !state.isReviewingItem && !state.isComposingToOverlord {
                audioSession.deactivateAndNotifyOthersSync()
            }
        }
        triggerImmediatePollIfActive()
    }

    /// One-tap push-to-talk to initiate a new message to Overlord in `#agent-ops` (#7920).
    public func startTalkToOverlord() {
        guard isActive, !state.isReviewingItem, !state.isComposingToOverlord else { return }
        pendingTalkToOverlord = true
        cancelComposeRequested = false
        recognizer.stopListening()
        triggerImmediatePollIfActive()
    }

    /// Finish recording early and send captured speech to Whisper right away.
    public func tapSendNow() {
        guard isActive else { return }
        recognizer.finishEarlyAndTranscribe()
    }

    /// Abort composing a new message to Overlord and resume podcast.
    public func tapCancelCompose() {
        guard isActive, state.isComposingToOverlord else { return }
        cancelComposeRequested = true
        pendingTalkToOverlord = false
        recognizer.stopListening()
    }

    public func stop() {
        guard isActive || state != .inactive else { return }
        isActive = false
        runTask?.cancel()
        runTask = nil
        pollSleepTask?.cancel()
        pollSleepTask = nil
        keepaliveDelayTask?.cancel()
        keepaliveDelayTask = nil

        let pollWaiter = immediatePollSignal
        immediatePollSignal = nil
        pollWaiter?.resume()

        let actionWaiter = manualActionWaiter
        manualActionWaiter = nil
        actionWaiter?.resume(returning: .stop)
        pendingManualAction = nil
        pendingInterruptSeedSamples = []
        pendingTalkToOverlord = false
        cancelComposeRequested = false

        speech.stopSpeaking()
        recognizer.stopListening()
        playback?.stopPlayback()
        audioSession.deactivateAndNotifyOthersSync()
        onActivateChange?(false)

        #if os(iOS)
        if config.managesIdleTimer {
            UIApplication.shared.isIdleTimerDisabled = false
        }
        #endif

        activeLabels = []
        isSingleTrackReview = false
        isTextBriefReview = false
        isMicRecording = false
        isSpeaking = false
        isInterruptible = false
        isPlayingAudioClip = false
        activeHighlightLabel = nil
        pendingQueueCount = 0
        state = .inactive
    }

    public func handleScenePhase(_ phase: ScenePhase) {
        let wasBackground = isInBackground
        isInBackground = (phase == .background)
        guard isActive else { return }
        switch phase {
        case .background:
            // Never keep mic hot while moving into background.
            if alwaysListenWakeMode && (state == .waiting || isSentState(state)) {
                recognizer.stopListening()
            }
            if state == .waiting || isSentState(state) {
                scheduleBackgroundKeepaliveRespectingResumeDelay()
            }
        case .active:
            keepaliveDelayTask?.cancel()
            keepaliveDelayTask = nil
            audioSession.endBackgroundTransitionAssertion()
            #if os(iOS)
            if config.managesIdleTimer {
                UIApplication.shared.isIdleTimerDisabled = true
            }
            #endif
            // Auto-play any unread deferred items (or items awaiting foreground reply)
            // the instant Ben switches into the app instead of forcing Repeat (#7902).
            let hadDeferred = !deferredUnreadSignatures.isEmpty || !backgroundAnnouncedSignatures.isEmpty
            deferredUnreadSignatures.removeAll()
            backgroundAnnouncedSignatures.removeAll()
            if wasBackground && (state == .waiting || isSentState(state)) && !hadDeferred && !alwaysListenWakeMode {
                audioSession.deactivateAndNotifyOthersSync()
            }
            triggerImmediatePollIfActive()
        case .inactive:
            break
        @unknown default:
            break
        }
    }

    public func triggerImmediatePollIfActive() {
        guard isActive else { return }
        pollSleepTask?.cancel()
        pollSleepTask = nil
        let waiter = immediatePollSignal
        immediatePollSignal = nil
        waiter?.resume()
    }

    // MARK: - Fallback Tap Controls (always interrupt immediately)

    public func tapChoice(_ label: String) {
        guard isActive, state.isReviewingItem else { return }
        deliverManualAction(.pick(label))
    }

    public func tapApprove() {
        guard isActive, state.isReviewingItem else { return }
        deliverManualAction(.approve)
    }

    public func tapDismiss() {
        guard isActive, state.isReviewingItem else { return }
        deliverManualAction(.dismiss)
    }

    public func tapReply() {
        guard isActive, state.isReviewingItem else { return }
        deliverManualAction(.reply)
    }

    public func tapReplay() {
        guard isActive, state.isReviewingItem else { return }
        deliverManualAction(.replay)
    }

    public func tapSkip() {
        guard isActive, state.isReviewingItem else { return }
        deliverManualAction(.skip)
    }

    /// Immediately interrupt active TTS or audio playback and jump straight into Whisper listening (#298).
    /// Safe to invoke from screen tap, Interrupt button, or CarPlay / steering-wheel / headphone buttons.
    public func tapInterrupt() {
        guard isActive else { return }
        if isMicRecording {
            tapSendNow()
            return
        }
        if state.isReviewingItem {
            pendingInterruptSeedSamples = []
            deliverManualAction(.interrupt)
            return
        }
        if state == .waiting || isSentState(state) {
            startTalkToOverlord()
        }
    }

    /// Routes CarPlay / lock-screen / steering-wheel Play/Pause/Toggle button into Driving Mode (#298).
    public func handleRemoteInterrupt() {
        tapInterrupt()
    }

    /// Routes CarPlay / steering-wheel Next button into Driving Mode Skip.
    public func handleRemoteNext() {
        guard isActive else { return }
        if state.isReviewingItem {
            tapSkip()
        }
    }

    /// Routes CarPlay / steering-wheel Previous button into Driving Mode Replay.
    public func handleRemotePrevious() {
        guard isActive else { return }
        if state.isReviewingItem {
            tapReplay()
        }
    }

    /// Handles turn-by-turn navigation interruption `.began` without dropping TTS or advancing the queue (#8142).
    public func handleAudioInterruptionBegan() {
        guard isActive else { return }
        isPausedForNavInterruption = true
        if isSpeaking {
            speech.handleAudioInterruptionBegan()
        }
        if isPlayingAudioClip {
            playback?.pausePlayback()
        }
    }

    /// Handles turn-by-turn navigation interruption `.ended` and resumes TTS / clip cleanly (#8142).
    public func handleAudioInterruptionEnded(shouldResume: Bool) {
        guard isActive, isPausedForNavInterruption else { return }
        isPausedForNavInterruption = false
        if isSpeaking {
            speech.handleAudioInterruptionEnded(shouldResume: shouldResume)
        }
        if isPlayingAudioClip {
            _ = try? audioSession.activateForHighFidelityMusic()
            playback?.resumePlayback()
        }
    }

    private func deliverManualAction(_ action: ManualAction) {
        pendingManualAction = action
        speech.stopSpeaking()
        recognizer.stopListening()
        playback?.stopPlayback()
        isSpeaking = false
        isPlayingAudioClip = false
        isInterruptible = false
        if let waiter = manualActionWaiter {
            manualActionWaiter = nil
            pendingManualAction = nil
            waiter.resume(returning: action)
        }
    }

    private func consumePendingManualAction() -> ManualAction? {
        defer { pendingManualAction = nil }
        return pendingManualAction
    }

    private func consumeInterruptSeedSamples() -> [Int16] {
        defer { pendingInterruptSeedSamples = [] }
        return pendingInterruptSeedSamples
    }

    /// Speaks TTS using hardware-AEC voice barge-in when foregrounded (and mic permitted),
    /// or exclusive `.playback` when backgrounded / tap-only so background podcasts hand off cleanly (#298).
    private func speakForTurn(_ text: String, allowForegroundBargeIn: Bool) async -> DriveSpeechOutcome {
        isSpeaking = true
        isInterruptible = true
        defer {
            isSpeaking = false
            isInterruptible = isPlayingAudioClip
        }

        let useBargeIn = allowForegroundBargeIn && !isInBackground && !tapOnlyMode
        if useBargeIn {
            if (try? audioSession.activateForForegroundSpeechWithBargeIn()) != nil {
                let outcome = await speech.speakWithBargeIn(text, enableBargeIn: true)
                if case .interrupted(let seed) = outcome {
                    if pendingManualAction == nil {
                        pendingInterruptSeedSamples = seed
                        pendingManualAction = .interrupt
                    }
                }
                return outcome
            }
        }

        guard (try? audioSession.activateForHighFidelityMusic()) != nil else {
            return .blocked
        }
        return await speech.speakWithBargeIn(text, enableBargeIn: false)
    }

    // MARK: - Main Session & Polling Loop

    private func runSession(allowTapOnlyOnDenied: Bool) async {
        let perm = await recognizer.requestPermissions()
        guard isActive, !Task.isCancelled else { return }

        switch perm {
        case .granted:
            tapOnlyMode = false
            await runMainLoop()
        case .denied(let message):
            if allowTapOnlyOnDenied {
                tapOnlyMode = true
                await runMainLoop()
            } else {
                state = .permissionDenied(message)
                _ = await audioSession.deactivateAndNotifyOthers()
            }
        }
    }

    private func runMainLoop() async {
        guard isActive, !Task.isCancelled else { return }

        let initialItems = await fetchUnhandledItems()
        guard isActive, !Task.isCancelled else { return }

        if initialItems.isEmpty {
            state = .waiting
            if (try? audioSession.activateForHighFidelityMusic()) != nil {
                let intro = scope == .fullJolly
                    ? "Jolly driving mode on."
                    : "Driving mode on."
                _ = await speech.speak(intro)
            }
            await releaseAudioForIdle()
        } else {
            await processBatch(initialItems, announceWaitingCount: true)
        }

        while isActive && !Task.isCancelled {
            if pendingTalkToOverlord {
                pendingTalkToOverlord = false
                await runTalkToOverlord()
                continue
            }

            if alwaysListenWakeMode && !isInBackground && !tapOnlyMode {
                await runAlwaysListenStep()
                guard isActive && !Task.isCancelled else { break }
            } else {
                await sleepUntilNextPoll()
                guard isActive && !Task.isCancelled else { break }
            }

            if pendingTalkToOverlord {
                pendingTalkToOverlord = false
                await runTalkToOverlord()
                continue
            }

            let nextItems = await fetchUnhandledItems()
            guard isActive && !Task.isCancelled else { break }

            if !nextItems.isEmpty {
                await processBatch(nextItems, announceWaitingCount: false)
            }
        }
    }

    private func fetchUnhandledItems() async -> [DriveItem] {
        guard let provider else { return [] }
        do {
            let items = try await provider.fetchItems(scope: scope)
            lastError = nil
            let unhandled = items.filter { item in
                handledSignatures[item.id] != item.revisionSignature
                    && deferredUnreadSignatures[item.id] != item.revisionSignature
                    && backgroundAnnouncedSignatures[item.id] != item.revisionSignature
            }
            let ordered = unhandled.sorted { a, b in
                if a.priorityRank != b.priorityRank { return a.priorityRank < b.priorityRank }
                if a.createdAt != b.createdAt { return a.createdAt < b.createdAt }
                return a.id < b.id
            }
            pendingQueueCount = ordered.count
            return ordered
        } catch {
            lastError = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
            return []
        }
    }

    private func processBatch(_ initial: [DriveItem], announceWaitingCount: Bool) async {
        var queue = initial
        var announcedIntro = false
        var audioItemsReviewed = 0

        while isActive && !Task.isCancelled && !queue.isEmpty {
            let first = queue[0]
            if announceWaitingCount && !announcedIntro && (queue.count > 1 || first.isAudioItem) {
                announcedIntro = true
                let count = queue.count
                let noun: String
                if scope == .mixesOnly {
                    noun = count == 1 ? "mix" : "mixes"
                } else {
                    noun = count == 1 ? "item" : "items"
                }
                let phrase = "\(count) \(noun) waiting."
                state = .announcing(itemTitle: first.title, detail: phrase, isAudio: first.isAudioItem)
                let introOutcome = await speakForTurn(phrase, allowForegroundBargeIn: true)
                if let action = consumePendingManualAction() {
                    switch action {
                    case .stop:
                        stop()
                        return
                    case .interrupt, .reply:
                        // Jump straight into listening on the first item (or Talk to Overlord if voice barged in on intro).
                        pendingTalkToOverlord = false
                        // Re-arm interrupt so the first item's review enters listening immediately with seed samples!
                        pendingManualAction = .interrupt
                    case .skip, .dismiss:
                        let skipped = queue.removeFirst()
                        await markSkippedItem(skipped)
                        continue
                    default:
                        break
                    }
                } else if introOutcome == .completed {
                    await sleepCalmBeat(config.optionBeatSeconds)
                }
                guard isActive && !Task.isCancelled else { break }
            }

            let item = queue.removeFirst()
            pendingQueueCount = queue.count + 1
            let isAudioSeries = item.isAudioItem && audioItemsReviewed > 0
            let shouldContinue = await reviewItem(item, isAudioSeriesContinuation: isAudioSeries)
            if item.isAudioItem && deferredUnreadSignatures[item.id] == nil {
                audioItemsReviewed += 1
            }
            guard shouldContinue && isActive && !Task.isCancelled else { break }

            if queue.isEmpty {
                queue = await fetchUnhandledItems()
            }
        }

        pendingQueueCount = 0
        activeLabels = []
        isSingleTrackReview = false
        isTextBriefReview = false
        isMicRecording = false
        activeHighlightLabel = nil

        if isActive && !Task.isCancelled {
            await releaseAudioForIdle()
        }
    }

    private func releaseAudioForIdle() async {
        keepaliveDelayTask?.cancel()
        keepaliveDelayTask = nil
        speech.stopSpeaking()
        recognizer.stopListening()
        playback?.stopPlayback()
        _ = await audioSession.deactivateAndNotifyOthers()
        lastDeactivatedAt = ContinuousClock.now

        if !isSentState(state) {
            state = .waiting
        } else {
            Task { @MainActor [weak self] in
                try? await Task.sleep(nanoseconds: 3_000_000_000)
                guard let self, self.isActive, self.isSentState(self.state) else { return }
                self.state = .waiting
            }
        }

        if isInBackground && isActive {
            scheduleBackgroundKeepaliveRespectingResumeDelay()
        }
    }

    private func scheduleBackgroundKeepaliveRespectingResumeDelay() {
        keepaliveDelayTask?.cancel()
        let requiredDelay = max(0, config.backgroundKeepaliveDelaySeconds)
        let elapsedSinceDeact: Double
        if let lastDeactivatedAt {
            let dur = ContinuousClock.now - lastDeactivatedAt
            elapsedSinceDeact = Double(dur.components.seconds) + Double(dur.components.attoseconds) / 1e18
        } else {
            elapsedSinceDeact = requiredDelay
        }
        let remaining = max(0, requiredDelay - elapsedSinceDeact)
        if remaining <= 0 {
            if isInBackground && isActive && (state == .waiting || isSentState(state)) {
                audioSession.startBackgroundKeepalive()
            }
            return
        }
        // Hold an OS background task assertion across the 3.5-4.0s deactivation-to-keepalive gap
        // so display sleep / screen lock cannot suspend the process before keepalive starts (#7992)!
        audioSession.beginBackgroundTransitionAssertion()
        keepaliveDelayTask = Task { @MainActor [weak self] in
            let ns = UInt64(remaining * 1_000_000_000)
            try? await Task.sleep(nanoseconds: ns)
            guard let self, !Task.isCancelled else {
                self?.audioSession.endBackgroundTransitionAssertion()
                return
            }
            if self.isInBackground && self.isActive && (self.state == .waiting || self.isSentState(self.state)) {
                self.audioSession.startBackgroundKeepalive()
            } else {
                self.audioSession.endBackgroundTransitionAssertion()
            }
        }
    }

    // MARK: - Talk to Overlord & Always-Listening Wake Mode (#7920)

    private func runTalkToOverlord() async {
        guard isActive && !Task.isCancelled else { return }
        cancelComposeRequested = false
        activeLabels = []
        isSingleTrackReview = false
        isTextBriefReview = false
        isMicRecording = false
        activeHighlightLabel = nil
        lastError = nil

        if tapOnlyMode {
            lastError = "Microphone permission is required to talk to Overlord."
            return
        }

        // Pause podcast cleanly in `.playback` with a soft ready chime (no robotic "Go ahead.", #7972).
        if (try? audioSession.activateForHighFidelityMusic()) != nil {
            state = .composingToOverlord(liveTranscript: "")
            await speech.playSoftChime(.ready)
            guard isActive && !Task.isCancelled && !cancelComposeRequested else {
                await releaseAudioForIdle()
                return
            }
        }

        do {
            try audioSession.activateForVoiceCapture()
        } catch {
            lastError = "Microphone unavailable."
            await releaseAudioForIdle()
            return
        }

        state = .composingToOverlord(liveTranscript: "Listening…")
        isMicRecording = true
        let result = await recognizer.listen(
            initialTimeoutSeconds: config.initialListenTimeoutSeconds,
            trailingSilenceSeconds: config.trailingSilenceSeconds,
            maxDurationSeconds: config.maxUtteranceSeconds,
            options: DriveListenOptions(
                seedSamples: [],
                playStartListeningDing: true,
                availableLabels: [],
                isBlindComparison: false,
                isTextBrief: true
            ),
            onStatus: { [weak self] status in
                guard let self, self.isActive, case .composingToOverlord = self.state else { return }
                self.state = .composingToOverlord(liveTranscript: status)
            }
        )
        isMicRecording = false

        guard isActive && !Task.isCancelled else { return }
        if cancelComposeRequested {
            cancelComposeRequested = false
            await releaseAudioForIdle()
            return
        }

        switch result {
        case .transcript(let text):
            let clean = text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !clean.isEmpty else {
                await releaseAudioForIdle()
                return
            }
            let parsed = DriveCommandParser.parse(clean, availableLabels: [], isBlindComparison: false, isTextBrief: true)
            if case .stopDrivingMode = parsed {
                try? audioSession.activateForHighFidelityMusic()
                _ = await speech.speak("Ending driving mode.")
                stop()
                return
            }
            await submitMessageToOverlord(clean)

        case .noSpeech, .cancelled:
            break

        case .error(let msg):
            lastError = msg
            try? audioSession.activateForHighFidelityMusic()
            _ = await speech.speak("Couldn't reach Whisper.")
        }

        await releaseAudioForIdle()
    }

    private func runAlwaysListenStep() async {
        guard isActive && !Task.isCancelled && alwaysListenWakeMode && !isInBackground && !tapOnlyMode else { return }

        do {
            try audioSession.activateForVoiceCapture()
        } catch {
            // Fall back to regular poll sleep if mic cannot open right now.
            await sleepUntilNextPoll()
            return
        }

        state = .waiting
        isMicRecording = true
        let result = await recognizer.listen(
            initialTimeoutSeconds: config.pollIntervalSeconds,
            trailingSilenceSeconds: config.trailingSilenceSeconds,
            maxDurationSeconds: config.maxUtteranceSeconds,
            onStatus: { [weak self] status in
                guard let self, self.isActive, !self.state.isReviewingItem else { return }
                if status == "Speaking…" || status == "Finishing…" || status == "Transcribing…" {
                    self.state = .composingToOverlord(liveTranscript: status)
                }
            }
        )
        isMicRecording = false

        guard isActive && !Task.isCancelled else { return }
        if !alwaysListenWakeMode && !pendingTalkToOverlord {
            await releaseAudioForIdle()
            return
        }
        if pendingTalkToOverlord || cancelComposeRequested {
            cancelComposeRequested = false
            return
        }

        switch result {
        case .transcript(let text):
            let clean = text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !clean.isEmpty, !DriveCommandParser.isLikelyWakeHallucination(clean) else {
                state = .waiting
                return
            }
            let parsed = DriveCommandParser.parse(clean, availableLabels: [], isBlindComparison: false, isTextBrief: true)
            if case .stopDrivingMode = parsed {
                try? audioSession.activateForHighFidelityMusic()
                _ = await speech.speak("Ending driving mode.")
                stop()
                return
            }
            await submitMessageToOverlord(clean)
            if !alwaysListenWakeMode || isInBackground {
                await releaseAudioForIdle()
            } else {
                state = .waiting
            }

        case .noSpeech, .cancelled:
            if case .composingToOverlord = state {
                state = .waiting
            }

        case .error(let msg):
            lastError = msg
            state = .waiting
            await sleepUntilNextPoll()
        }
    }

    private func submitMessageToOverlord(_ body: String) async {
        guard let provider else { return }
        state = .submitting(itemTitle: "Overlord", summary: "Sending…")
        do {
            try await provider.postMessageToOverlord(body)
            state = .sent(itemTitle: "Overlord", summary: "Sent")
            try? audioSession.activateForHighFidelityMusic()
            await speech.playSoftChime(.sent)
        } catch {
            lastError = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
            try? audioSession.activateForHighFidelityMusic()
            _ = await speech.speak("Could not send that.")
        }
    }

    // MARK: - Dispatch by Item Kind

    private func reviewItem(_ item: DriveItem, isAudioSeriesContinuation: Bool) async -> Bool {
        switch item.kind {
        case .blindComparison(let groups, let cueSeconds):
            guard !groups.isEmpty else {
                handledSignatures[item.id] = item.revisionSignature
                return true
            }
            return await reviewComparisonItem(
                item,
                groups: groups,
                cueSeconds: cueSeconds,
                isSeriesContinuation: isAudioSeriesContinuation
            )

        case .singleAudio(let track, _, let cueSeconds):
            return await reviewSingleAudioItem(
                item,
                track: track,
                cueSeconds: cueSeconds,
                isSeriesContinuation: isAudioSeriesContinuation
            )

        case .textBrief(let sender, let channel, let body, _, let isFYI):
            return await reviewTextBriefItem(item, sender: sender, channel: channel, body: body, isFYI: isFYI)
        }
    }

    // MARK: - Jolly Text Briefs & Replies (Exclusive .playback TTS -> Beat -> Foreground Whisper STT)

    private func reviewTextBriefItem(_ item: DriveItem,
                                     sender: String?,
                                     channel: String?,
                                     body: String,
                                     isFYI: Bool) async -> Bool {
        activeLabels = []
        isSingleTrackReview = false
        isTextBriefReview = true
        activeHighlightLabel = nil

        // If Ben interrupted the batch intro announcement, jump straight into listening!
        var skipInitialRead = false
        if let pending = pendingManualAction {
            switch pending {
            case .interrupt, .reply:
                pendingManualAction = nil
                skipInitialRead = true
            default:
                pendingManualAction = nil
            }
        }

        // Speak directly like a real person talking — drop robotic "Message from Overlord" / "From Overlord" prefixes (#7972).
        let fullReadout = body
        if !skipInitialRead,
           let prev = alreadyReadInBackground.removeValue(forKey: item.id),
           prev.signature == item.revisionSignature {
            let age = ContinuousClock.now - prev.at
            if age < .seconds(45) {
                skipInitialRead = true
            }
        }

        while isActive && !Task.isCancelled {
            if !skipInitialRead {
                state = .readingBrief(itemTitle: item.title, sender: sender, bodyPreview: body, liveTranscript: "")

                // Foreground TTS uses hardware-AEC barge-in; background TTS strictly uses exclusive `.playback` (#298, #7902).
                let speakOutcome = await speakForTurn(fullReadout, allowForegroundBargeIn: true)

                if let action = consumePendingManualAction() {
                    switch await handleTextManualAction(action, item: item) {
                    case .done: return true
                    case .replay: skipInitialRead = false; continue
                    case .replyNow: skipInitialRead = true; continue
                    case .stopAll: return false
                    }
                }

                guard isActive && !Task.isCancelled else { return false }

                // If TTS was genuinely blocked (e.g. iOS blocked background audio), NEVER mark spoken
                // or sit silently in `.listening` — defer so foreground plays it automatically (#7902)!
                if speakOutcome == .blocked {
                    deferredUnreadSignatures[item.id] = item.revisionSignature
                    return true
                }

                await sleepCalmBeat(min(config.calmBeatSeconds, 0.25))
                guard isActive && !Task.isCancelled else { return false }
                if let action = consumePendingManualAction() {
                    switch await handleTextManualAction(action, item: item) {
                    case .done: return true
                    case .replay: skipInitialRead = false; continue
                    case .replyNow: skipInitialRead = true; continue
                    case .stopAll: return false
                    }
                }
            }
            skipInitialRead = false

            // Background rule (#7902): NEVER launch `.playAndRecord` / microphone capture in background!
            if isInBackground {
                if isFYI {
                    await markFYIHearSilently(item: item)
                    return true
                }
                _ = await speech.speak("Open Continuo to reply.")
                backgroundAnnouncedSignatures[item.id] = item.revisionSignature
                alreadyReadInBackground[item.id] = (item.revisionSignature, ContinuousClock.now)
                return true
            }

            if tapOnlyMode {
                state = .listening(itemTitle: item.title, labels: [], isAudio: false, liveTranscript: "")
                let action = await waitForManualAction()
                switch await handleTextManualAction(action, item: item) {
                case .done: return true
                case .replay: continue
                case .replyNow: skipInitialRead = true; continue
                case .stopAll: return false
                }
            }

            // TTS finished completely + calm beat passed -> NOW open Whisper STT in foreground.
            var noSpeechAttempts = 0
            listenLoop: while isActive && !Task.isCancelled {
                state = .listening(itemTitle: item.title, labels: [], isAudio: false, liveTranscript: "")
                let outcome = await captureWhisperInput(
                    itemTitle: item.title,
                    labels: [],
                    isAudio: false,
                    initialTimeout: isFYI ? config.fyiListenTimeoutSeconds : config.initialListenTimeoutSeconds
                )
                guard isActive && !Task.isCancelled else { return false }

                switch outcome {
                case .manual(let action):
                    switch await handleTextManualAction(action, item: item) {
                    case .done: return true
                    case .replay: break listenLoop
                    case .replyNow: continue listenLoop
                    case .stopAll: return false
                    }

                case .noSpeech:
                    if isFYI {
                        await markFYIHearSilently(item: item)
                        return true
                    }
                    // NEVER auto-skip on empty STT (#7796)!
                    noSpeechAttempts += 1
                    if noSpeechAttempts == 1 {
                        try? audioSession.activateForHighFidelityMusic()
                        _ = await speech.speak("Speak when ready, or tap below.")
                        await sleepCalmBeat(0.15)
                        if let action = consumePendingManualAction() {
                            switch await handleTextManualAction(action, item: item) {
                            case .done: return true
                            case .replay: break listenLoop
                            case .replyNow: continue listenLoop
                            case .stopAll: return false
                            }
                        }
                        continue listenLoop
                    }
                    // Release mic and wait patiently for manual tap (Reply / Repeat / Dismiss / Skip).
                    _ = await audioSession.deactivateAndNotifyOthers()
                    state = .listening(itemTitle: item.title, labels: [], isAudio: false, liveTranscript: "")
                    let action = await waitForManualAction()
                    switch await handleTextManualAction(action, item: item) {
                    case .done: return true
                    case .replay: break listenLoop
                    case .replyNow: noSpeechAttempts = 0; continue listenLoop
                    case .stopAll: return false
                    }

                case .error(let msg):
                    // NEVER auto-skip on errored STT (#7796)!
                    lastError = msg
                    try? audioSession.activateForHighFidelityMusic()
                    _ = await speech.speak("Couldn't reach Whisper. Tap below to retry or skip.")
                    state = .listening(itemTitle: item.title, labels: [], isAudio: false, liveTranscript: "")
                    let action = await waitForManualAction()
                    switch await handleTextManualAction(action, item: item) {
                    case .done: return true
                    case .replay: break listenLoop
                    case .replyNow: continue listenLoop
                    case .stopAll: return false
                    }

                case .transcript(let text):
                    let cmd = DriveCommandParser.parse(text, availableLabels: [], isBlindComparison: false, isTextBrief: true)
                    switch cmd {
                    case .stopDrivingMode:
                        try? audioSession.activateForHighFidelityMusic()
                        _ = await speech.speak("Ending driving mode.")
                        stop()
                        return false

                    case .skip:
                        await markSkippedItem(item)
                        try? audioSession.activateForHighFidelityMusic()
                        await speech.playSoftChime(.dismissed)
                        return true

                    case .dismiss:
                        await performResolution(item: item, resolution: .dismiss(reason: "dismissed in driving mode"), confirmationChime: .dismissed)
                        return true

                    case .replayAll, .replayOption:
                        break listenLoop

                    case .unrecognized:
                        try? audioSession.activateForHighFidelityMusic()
                        _ = await speech.speak("Say your reply, skip, or dismiss.")
                        await sleepCalmBeat(0.15)
                        continue listenLoop

                    case .feedback, .approve, .pick, .noPreference:
                        if let sub = DriveCommandParser.buildSubmission(item: item, group: nil, command: cmd, rawTranscript: text) {
                            await performResolution(item: item, resolution: .submit(sub), confirmationChime: .sent)
                        }
                        return true
                    }
                }
            }
        }
        return false
    }

    private func markFYIHearSilently(item: DriveItem) async {
        markHandled(item)
        if let provider {
            await provider.markRead(item: item)
            try? await provider.resolve(item: item, resolution: .dismiss(reason: "heard in driving mode"))
        }
    }

    /// Persist skipped item durably on-device AND mark Jolly text items heard/dismissed server-side
    /// so Driving Mode NEVER re-reads already-heard messages (#8014, #8016, #302).
    private func markSkippedItem(_ item: DriveItem) async {
        markHandled(item)
        if item.source == "jolly", let provider {
            await provider.markRead(item: item)
            try? await provider.resolve(item: item, resolution: .dismiss(reason: "heard/skipped in driving mode"))
        }
    }

    // MARK: - High-Fidelity Stereo A2DP Blind Comparison Mixes

    private func reviewComparisonItem(_ item: DriveItem,
                                      groups: [DriveComparisonGroup],
                                      cueSeconds: Double?,
                                      isSeriesContinuation: Bool) async -> Bool {
        var collectedMulti: [(group: DriveComparisonGroup, label: String?, feedback: String?)] = []
        let multi = groups.count > 1

        for (groupOffset, group) in groups.enumerated() {
            guard isActive && !Task.isCancelled else { return false }
            activeLabels = group.labels
            isSingleTrackReview = false
            isTextBriefReview = false
            var replayOnlyLabel: String? = nil
            var hasAnnounced = false
            var jumpStraightToListening = false
            if groupOffset == 0, let pending = pendingManualAction {
                switch pending {
                case .interrupt, .reply:
                    pendingManualAction = nil
                    jumpStraightToListening = true
                default:
                    pendingManualAction = nil
                }
            } else {
                pendingManualAction = nil
            }

            groupLoop: while isActive && !Task.isCancelled {
                if !jumpStraightToListening {
                    let optionsToPlay: [DriveComparisonOption]
                    if let singleLabel = replayOnlyLabel, let opt = group.option(forLabel: singleLabel) {
                        optionsToPlay = [opt]
                    } else {
                        optionsToPlay = group.options
                        let labelSpoken = group.labels.joined(separator: " ")
                        let leadIn = isSeriesContinuation ? "Next mix" : "New"
                        let intro: String
                        if hasAnnounced {
                            intro = "Replaying."
                        } else if multi {
                            let part = group.title.isEmpty ? "Excerpt \(groupOffset + 1)" : group.title
                            intro = groupOffset == 0
                                ? "\(leadIn), \(labelSpoken) comparison: \(item.title). \(part)."
                                : "Next excerpt: \(part)."
                        } else {
                            intro = "\(leadIn), \(labelSpoken) comparison: \(item.title)."
                        }
                        hasAnnounced = true
                        state = .announcing(itemTitle: item.title, detail: intro, isAudio: true)
                        let introOutcome = await speakForTurn(intro, allowForegroundBargeIn: true)

                        if let action = consumePendingManualAction() {
                            switch await handleComparisonManualAction(action, item: item, group: group,
                                                                      multi: multi, collectedMulti: &collectedMulti) {
                            case .doneGroup: break groupLoop
                            case .replay: replayOnlyLabel = nil; continue groupLoop
                            case .replyNow: jumpStraightToListening = true; continue groupLoop
                            case .stopAll: return false
                            case .skipItem: return true
                            }
                        }

                        if introOutcome == .blocked {
                            deferredUnreadSignatures[item.id] = item.revisionSignature
                            return true
                        }

                        // Calm beat after intro before playing audio (#7654, #7802).
                        await sleepCalmBeat(min(config.calmBeatSeconds, 0.25))
                        if let action = consumePendingManualAction() {
                            switch await handleComparisonManualAction(action, item: item, group: group,
                                                                      multi: multi, collectedMulti: &collectedMulti) {
                            case .doneGroup: break groupLoop
                            case .replay: replayOnlyLabel = nil; continue groupLoop
                            case .replyNow: jumpStraightToListening = true; continue groupLoop
                            case .stopAll: return false
                            case .skipItem: return true
                            }
                        }
                    }
                    replayOnlyLabel = nil

                    // Exclusive `.playback` (full-fidelity stereo A2DP / CarPlay — NEVER HFP for music!).
                    _ = try? audioSession.activateForHighFidelityMusic()

                    for (idx, option) in optionsToPlay.enumerated() {
                        guard isActive && !Task.isCancelled else { return false }
                        activeHighlightLabel = option.label
                        state = .playingOption(
                            itemTitle: item.title,
                            label: option.label,
                            optionIndex: idx,
                            optionCount: group.options.count,
                            groupTitle: group.title.isEmpty ? nil : group.title
                        )
                        isSpeaking = true
                        isInterruptible = true
                        _ = await speech.speak("Option \(option.label).")
                        isSpeaking = false
                        isInterruptible = false
                        if let action = consumePendingManualAction() {
                            switch await handleComparisonManualAction(action, item: item, group: group,
                                                                      multi: multi, collectedMulti: &collectedMulti) {
                            case .doneGroup: break groupLoop
                            case .replay: continue groupLoop
                            case .replyNow: jumpStraightToListening = true; continue groupLoop
                            case .stopAll: return false
                            case .skipItem: return true
                            }
                        }

                        // Strictly wait for TTS + calm beat BEFORE starting music clip (#7802).
                        await sleepCalmBeat(config.optionBeatSeconds)
                        guard isActive && !Task.isCancelled else { return false }
                        if let action = consumePendingManualAction() {
                            switch await handleComparisonManualAction(action, item: item, group: group,
                                                                      multi: multi, collectedMulti: &collectedMulti) {
                            case .doneGroup: break groupLoop
                            case .replay: continue groupLoop
                            case .replyNow: jumpStraightToListening = true; continue groupLoop
                            case .stopAll: return false
                            case .skipItem: return true
                            }
                        }

                        let startAt = preferredStartSeconds(cueSeconds: cueSeconds, duration: option.track.duration)
                        isPlayingAudioClip = true
                        isInterruptible = true
                        playback?.playComparisonOption(
                            itemId: item.id,
                            groupId: group.id,
                            label: option.label,
                            startSeconds: startAt
                        )
                        await waitForPlaybackToFinish(duration: option.track.duration, startAt: startAt)
                        playback?.stopPlayback()
                        isPlayingAudioClip = false
                        isInterruptible = false

                        if let action = consumePendingManualAction() {
                            switch await handleComparisonManualAction(action, item: item, group: group,
                                                                      multi: multi, collectedMulti: &collectedMulti) {
                            case .doneGroup: break groupLoop
                            case .replay: continue groupLoop
                            case .replyNow: jumpStraightToListening = true; continue groupLoop
                            case .stopAll: return false
                            case .skipItem: return true
                            }
                        }

                        await sleepCalmBeat(config.optionBeatSeconds)
                    }

                    activeHighlightLabel = nil
                    guard isActive && !Task.isCancelled else { return false }

                    let labelList = group.labels.joined(separator: ", ")
                    let question = "Which sounds better? Say \(labelList), replay, or just tell me what you think."
                    state = .listening(itemTitle: item.title, labels: group.labels, isAudio: true, liveTranscript: "")
                    _ = await speakForTurn(question, allowForegroundBargeIn: true)

                    if let action = consumePendingManualAction() {
                        switch await handleComparisonManualAction(action, item: item, group: group,
                                                                  multi: multi, collectedMulti: &collectedMulti) {
                        case .doneGroup: break groupLoop
                        case .replay: continue groupLoop
                        case .replyNow: jumpStraightToListening = true; continue groupLoop
                        case .stopAll: return false
                        case .skipItem: return true
                        }
                    }

                    // Background rule: never open `.playAndRecord` mic in background (#7902).
                    if isInBackground {
                        _ = await speech.speak("Open Continuo to answer.")
                        backgroundAnnouncedSignatures[item.id] = item.revisionSignature
                        return true
                    }

                    await sleepCalmBeat(0.15)
                }
                jumpStraightToListening = false
                activeHighlightLabel = nil
                let labelList = group.labels.joined(separator: ", ")
                state = .listening(itemTitle: item.title, labels: group.labels, isAudio: true, liveTranscript: "")

                var noSpeechAttempts = 0
                verdictLoop: while isActive && !Task.isCancelled {
                    let spoken = await captureWhisperInput(
                        itemTitle: item.title,
                        labels: group.labels,
                        isAudio: true,
                        initialTimeout: config.initialListenTimeoutSeconds
                    )
                    guard isActive && !Task.isCancelled else { return false }

                    switch spoken {
                    case .manual(let action):
                        switch await handleComparisonManualAction(action, item: item, group: group,
                                                                  multi: multi, collectedMulti: &collectedMulti) {
                        case .doneGroup: break groupLoop
                        case .replay: continue groupLoop
                        case .replyNow: continue verdictLoop
                        case .stopAll: return false
                        case .skipItem: return true
                        }

                    case .noSpeech:
                        // NEVER auto-skip on empty STT (#7796)!
                        noSpeechAttempts += 1
                        if noSpeechAttempts == 1 {
                            try? audioSession.activateForHighFidelityMusic()
                            _ = await speech.speak("Say \(labelList), replay, or tap below.")
                            await sleepCalmBeat(0.15)
                            continue verdictLoop
                        }
                        _ = await audioSession.deactivateAndNotifyOthers()
                        state = .listening(itemTitle: item.title, labels: group.labels, isAudio: true, liveTranscript: "")
                        let action = await waitForManualAction()
                        switch await handleComparisonManualAction(action, item: item, group: group,
                                                                  multi: multi, collectedMulti: &collectedMulti) {
                        case .doneGroup: break groupLoop
                        case .replay: continue groupLoop
                        case .replyNow: noSpeechAttempts = 0; continue verdictLoop
                        case .stopAll: return false
                        case .skipItem: return true
                        }

                    case .error(let msg):
                        // NEVER auto-skip on errored STT (#7796)!
                        lastError = msg
                        try? audioSession.activateForHighFidelityMusic()
                        _ = await speech.speak("Couldn't reach Whisper. Tap your choice below.")
                        state = .listening(itemTitle: item.title, labels: group.labels, isAudio: true, liveTranscript: "")
                        let action = await waitForManualAction()
                        switch await handleComparisonManualAction(action, item: item, group: group,
                                                                  multi: multi, collectedMulti: &collectedMulti) {
                        case .doneGroup: break groupLoop
                        case .replay: continue groupLoop
                        case .replyNow: continue verdictLoop
                        case .stopAll: return false
                        case .skipItem: return true
                        }

                    case .transcript(let text):
                        let command = DriveCommandParser.parse(text, availableLabels: group.labels, isBlindComparison: true)
                        switch command {
                        case .stopDrivingMode:
                            try? audioSession.activateForHighFidelityMusic()
                            _ = await speech.speak("Ending driving mode.")
                            stop()
                            return false

                        case .skip, .dismiss:
                            await markSkippedItem(item)
                            try? audioSession.activateForHighFidelityMusic()
                            await speech.playSoftChime(.dismissed)
                            return true

                        case .replayAll:
                            replayOnlyLabel = nil
                            continue groupLoop

                        case .replayOption(let target):
                            replayOnlyLabel = target
                            continue groupLoop

                        case .unrecognized:
                            try? audioSession.activateForHighFidelityMusic()
                            _ = await speech.speak("I didn't catch that. Say \(labelList), replay, or skip.")
                            await sleepCalmBeat(0.15)
                            continue verdictLoop

                        case .pick, .noPreference, .approve, .feedback:
                            if multi {
                                recordMultiPick(command: command, group: group, raw: text, into: &collectedMulti)
                                break groupLoop
                            } else {
                                await submitAudioCommand(item: item, group: group, command: command, raw: text)
                                break groupLoop
                            }
                        }
                    }
                }
            }
        }

        if multi && !collectedMulti.isEmpty && isActive && !Task.isCancelled {
            let isGainMatched = groups.allSatisfy(\.isGainMatched)
            if let sub = DriveCommandParser.buildMultiGroupSubmission(isGainMatched: isGainMatched, picks: collectedMulti) {
                await performResolution(item: item, resolution: .submit(sub), confirmationChime: .sent)
            }
        }
        return true
    }

    // MARK: - Single-Track High-Fidelity Stereo Audio Mix

    private func reviewSingleAudioItem(_ item: DriveItem,
                                       track: DriveAudioTrack,
                                       cueSeconds: Double?,
                                       isSeriesContinuation: Bool) async -> Bool {
        activeLabels = []
        isSingleTrackReview = true
        isTextBriefReview = false
        activeHighlightLabel = nil
        var isReplay = false
        var jumpStraightToListening = false
        if let pending = pendingManualAction {
            switch pending {
            case .interrupt, .reply:
                pendingManualAction = nil
                jumpStraightToListening = true
            default:
                pendingManualAction = nil
            }
        }

        while isActive && !Task.isCancelled {
            if !jumpStraightToListening {
                let intro: String
                if isReplay {
                    intro = "Replaying \(item.title)."
                } else if isSeriesContinuation {
                    intro = "Next mix: \(item.title)."
                } else {
                    intro = "New single mix: \(item.title)."
                }
                state = .announcing(itemTitle: item.title, detail: intro, isAudio: true)
                let introOutcome = await speakForTurn(intro, allowForegroundBargeIn: true)

                if let action = consumePendingManualAction() {
                    switch await handleSingleAudioManualAction(action, item: item) {
                    case .done: return true
                    case .replay: isReplay = true; continue
                    case .replyNow: jumpStraightToListening = true; continue
                    case .stopAll: return false
                    }
                }

                if introOutcome == .blocked {
                    deferredUnreadSignatures[item.id] = item.revisionSignature
                    return true
                }

                // Calm beat after intro before starting audio (#7654, #7802).
                await sleepCalmBeat(config.calmBeatSeconds)
                if let action = consumePendingManualAction() {
                    switch await handleSingleAudioManualAction(action, item: item) {
                    case .done: return true
                    case .replay: isReplay = true; continue
                    case .replyNow: jumpStraightToListening = true; continue
                    case .stopAll: return false
                    }
                }

                // Exclusive `.playback` (full-fidelity stereo A2DP / CarPlay for music!).
                _ = try? audioSession.activateForHighFidelityMusic()

                state = .playingOption(itemTitle: item.title, label: "", optionIndex: 0, optionCount: 1, groupTitle: nil)
                let startAt = preferredStartSeconds(cueSeconds: cueSeconds, duration: track.duration)
                isPlayingAudioClip = true
                isInterruptible = true
                playback?.playStandaloneTrack(itemId: item.id, trackId: track.id, startSeconds: startAt)
                await waitForPlaybackToFinish(duration: track.duration, startAt: startAt)
                playback?.stopPlayback()
                isPlayingAudioClip = false
                isInterruptible = false

                if let action = consumePendingManualAction() {
                    switch await handleSingleAudioManualAction(action, item: item) {
                    case .done: return true
                    case .replay: isReplay = true; continue
                    case .replyNow: jumpStraightToListening = true; continue
                    case .stopAll: return false
                    }
                }

                await sleepCalmBeat(config.optionBeatSeconds)

                state = .listening(itemTitle: item.title, labels: [], isAudio: true, liveTranscript: "")
                // Clear, natural wording — never "give feedback" (#7624).
                _ = await speakForTurn("How does it sound? Say approved, replay, or just tell me what you hear.", allowForegroundBargeIn: true)

                if let action = consumePendingManualAction() {
                    switch await handleSingleAudioManualAction(action, item: item) {
                    case .done: return true
                    case .replay: isReplay = true; continue
                    case .replyNow: jumpStraightToListening = true; continue
                    case .stopAll: return false
                    }
                }

                if isInBackground {
                    _ = await speech.speak("Open Continuo to answer.")
                    backgroundAnnouncedSignatures[item.id] = item.revisionSignature
                    return true
                }

                await sleepCalmBeat(0.35)
            }
            jumpStraightToListening = false
            state = .listening(itemTitle: item.title, labels: [], isAudio: true, liveTranscript: "")

            var noSpeechAttempts = 0
            verdictLoop: while isActive && !Task.isCancelled {
                let spoken = await captureWhisperInput(
                    itemTitle: item.title,
                    labels: [],
                    isAudio: true,
                    initialTimeout: config.initialListenTimeoutSeconds
                )
                guard isActive && !Task.isCancelled else { return false }

                switch spoken {
                case .manual(let action):
                    switch await handleSingleAudioManualAction(action, item: item) {
                    case .done: return true
                    case .replay: isReplay = true; break verdictLoop
                    case .replyNow: continue verdictLoop
                    case .stopAll: return false
                    }

                case .noSpeech:
                    // NEVER auto-skip on empty STT (#7796)!
                    noSpeechAttempts += 1
                    if noSpeechAttempts == 1 {
                        try? audioSession.activateForHighFidelityMusic()
                        _ = await speech.speak("Say approved, replay, or tap below.")
                        await sleepCalmBeat(0.15)
                        continue verdictLoop
                    }
                    _ = await audioSession.deactivateAndNotifyOthers()
                    state = .listening(itemTitle: item.title, labels: [], isAudio: true, liveTranscript: "")
                    let action = await waitForManualAction()
                    switch await handleSingleAudioManualAction(action, item: item) {
                    case .done: return true
                    case .replay: isReplay = true; break verdictLoop
                    case .replyNow: noSpeechAttempts = 0; continue verdictLoop
                    case .stopAll: return false
                    }

                case .error(let msg):
                    // NEVER auto-skip on errored STT (#7796)!
                    lastError = msg
                    try? audioSession.activateForHighFidelityMusic()
                    _ = await speech.speak("Couldn't reach Whisper. Tap below to approve, replay, or skip.")
                    state = .listening(itemTitle: item.title, labels: [], isAudio: true, liveTranscript: "")
                    let action = await waitForManualAction()
                    switch await handleSingleAudioManualAction(action, item: item) {
                    case .done: return true
                    case .replay: isReplay = true; break verdictLoop
                    case .replyNow: continue verdictLoop
                    case .stopAll: return false
                    }

                case .transcript(let text):
                    let cmd = DriveCommandParser.parse(text, availableLabels: [], isBlindComparison: false)
                    switch cmd {
                    case .stopDrivingMode:
                        try? audioSession.activateForHighFidelityMusic()
                        _ = await speech.speak("Ending driving mode.")
                        stop()
                        return false
                    case .skip, .dismiss:
                        await markSkippedItem(item)
                        try? audioSession.activateForHighFidelityMusic()
                        await speech.playSoftChime(.dismissed)
                        return true
                    case .replayAll, .replayOption:
                        isReplay = true
                        break verdictLoop
                    case .unrecognized:
                        try? audioSession.activateForHighFidelityMusic()
                        _ = await speech.speak("I didn't catch that. Say approved, replay, or skip.")
                        await sleepCalmBeat(0.15)
                        continue verdictLoop
                    case .approve, .feedback, .pick, .noPreference:
                        await submitAudioCommand(item: item, group: nil, command: cmd, raw: text)
                        return true
                    }
                }
            }
        }
        return false
    }

    // MARK: - Listening, Playback & Resolution Helpers

    private enum CapturedInput {
        case manual(ManualAction)
        case transcript(String)
        case noSpeech
        case error(String)
    }

    private func captureWhisperInput(itemTitle: String,
                                     labels: [String],
                                     isAudio: Bool,
                                     initialTimeout: Double) async -> CapturedInput {
        if let action = consumePendingManualAction() { return .manual(action) }
        if tapOnlyMode { return .manual(await waitForManualAction()) }

        do {
            try audioSession.activateForVoiceCapture()
        } catch {
            return .error("Voice input unavailable.")
        }

        isMicRecording = true
        let seedSamples = consumeInterruptSeedSamples()
        let listenOptions = DriveListenOptions(
            seedSamples: seedSamples,
            playStartListeningDing: seedSamples.isEmpty,
            availableLabels: labels,
            isBlindComparison: !labels.isEmpty,
            isTextBrief: !isAudio
        )
        let result = await recognizer.listen(
            initialTimeoutSeconds: initialTimeout,
            trailingSilenceSeconds: config.trailingSilenceSeconds,
            maxDurationSeconds: config.maxUtteranceSeconds,
            options: listenOptions,
            onStatus: { [weak self] status in
                guard let self, self.isActive else { return }
                self.state = .listening(itemTitle: itemTitle, labels: labels, isAudio: isAudio, liveTranscript: status)
            }
        )
        isMicRecording = false

        if let action = consumePendingManualAction() { return .manual(action) }
        switch result {
        case .transcript(let text): return .transcript(text)
        case .noSpeech: return .noSpeech
        case .error(let msg): return .error(msg)
        case .cancelled:
            if let action = consumePendingManualAction() { return .manual(action) }
            return .noSpeech
        }
    }

    private func waitForManualAction() async -> ManualAction {
        if let existing = consumePendingManualAction() { return existing }
        return await withCheckedContinuation { cont in
            self.manualActionWaiter = cont
        }
    }

    private enum ComparisonManualOutcome { case doneGroup, replay, replyNow, skipItem, stopAll }

    private func handleComparisonManualAction(
        _ action: ManualAction,
        item: DriveItem,
        group: DriveComparisonGroup,
        multi: Bool,
        collectedMulti: inout [(group: DriveComparisonGroup, label: String?, feedback: String?)]
    ) async -> ComparisonManualOutcome {
        switch action {
        case .stop:
            stop()
            return .stopAll
        case .skip, .dismiss:
            await markSkippedItem(item)
            try? audioSession.activateForHighFidelityMusic()
            await speech.playSoftChime(.dismissed)
            return .skipItem
        case .replay:
            return .replay
        case .reply, .interrupt:
            return .replyNow
        case .pick(let label):
            let cmd = DriveCommand.pick(label: label, feedback: nil)
            if multi {
                recordMultiPick(command: cmd, group: group, raw: label, into: &collectedMulti)
            } else {
                await submitAudioCommand(item: item, group: group, command: cmd, raw: label)
            }
            return .doneGroup
        case .approve:
            await submitAudioCommand(item: item, group: group, command: .approve(feedback: nil), raw: "Approved")
            return .doneGroup
        }
    }

    private enum SimpleManualOutcome { case done, replay, replyNow, stopAll }

    private func handleSingleAudioManualAction(_ action: ManualAction, item: DriveItem) async -> SimpleManualOutcome {
        switch action {
        case .stop:
            stop()
            return .stopAll
        case .skip, .dismiss:
            await markSkippedItem(item)
            try? audioSession.activateForHighFidelityMusic()
            await speech.playSoftChime(.dismissed)
            return .done
        case .replay:
            return .replay
        case .reply, .interrupt:
            return .replyNow
        case .approve, .pick:
            await submitAudioCommand(item: item, group: nil, command: .approve(feedback: nil), raw: "Approved")
            return .done
        }
    }

    private func handleTextManualAction(_ action: ManualAction, item: DriveItem) async -> SimpleManualOutcome {
        switch action {
        case .stop:
            stop()
            return .stopAll
        case .skip:
            await markSkippedItem(item)
            try? audioSession.activateForHighFidelityMusic()
            await speech.playSoftChime(.dismissed)
            return .done
        case .dismiss:
            await performResolution(item: item, resolution: .dismiss(reason: "dismissed in driving mode"), confirmationChime: .dismissed)
            return .done
        case .replay:
            return .replay
        case .reply, .interrupt:
            return .replyNow
        case .approve, .pick:
            let sub = DriveSubmission(body: "Approved", choice: "Approved", markDone: true, confirmationSpeech: "Sent.")
            await performResolution(item: item, resolution: .submit(sub), confirmationChime: .sent)
            return .done
        }
    }

    private func recordMultiPick(
        command: DriveCommand,
        group: DriveComparisonGroup,
        raw: String,
        into collected: inout [(group: DriveComparisonGroup, label: String?, feedback: String?)]
    ) {
        switch command {
        case .pick(let label, let fb): collected.append((group, label, fb))
        case .noPreference(let fb): collected.append((group, nil, fb ?? "No preference"))
        case .feedback(let text): collected.append((group, nil, text))
        case .approve(let fb): collected.append((group, nil, fb ?? raw))
        default: break
        }
    }

    private func submitAudioCommand(item: DriveItem,
                                    group: DriveComparisonGroup?,
                                    command: DriveCommand,
                                    raw: String) async {
        guard let submission = DriveCommandParser.buildSubmission(
            item: item, group: group, command: command, rawTranscript: raw
        ) else {
            handledSignatures[item.id] = item.revisionSignature
            return
        }
        await performResolution(item: item, resolution: .submit(submission), confirmationChime: .sent)
    }

    private func performResolution(item: DriveItem,
                                   resolution: DriveItemResolution,
                                   confirmationChime: DriveChimeKind) async {
        guard let provider else { return }
        let resKey = "\(item.id)|\(item.revisionSignature)"
        // Strict idempotency guard: never double-submit the same item revision (#7958).
        guard !inFlightResolutionKeys.contains(resKey),
              handledSignatures[item.id] != item.revisionSignature else { return }
        inFlightResolutionKeys.insert(resKey)
        defer { inFlightResolutionKeys.remove(resKey) }
        if item.source == "jolly" {
            await provider.markRead(item: item)
        }

        state = .submitting(itemTitle: item.title, summary: "Sending…")
        markHandled(item)

        do {
            try await provider.resolve(item: item, resolution: resolution)
            state = .sent(itemTitle: item.title, summary: "Sent")
            try? audioSession.activateForHighFidelityMusic()
            // Subtle soft chime instead of robotic "Reply sent" narration (#7972).
            await speech.playSoftChime(confirmationChime)
        } catch {
            lastError = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
            try? audioSession.activateForHighFidelityMusic()
            _ = await speech.speak("Could not send that. I'll try again later.")
            unmarkHandled(item.id)
        }
    }

    private func sleepCalmBeat(_ seconds: Double) async {
        guard seconds > 0, isActive, !Task.isCancelled, pendingManualAction == nil else { return }
        let ns = UInt64(seconds * 1_000_000_000)
        try? await Task.sleep(nanoseconds: ns)
    }

    private func preferredStartSeconds(cueSeconds: Double?, duration: Double?) -> Double {
        guard let duration, duration > config.playFullThresholdSeconds, let cueSeconds else {
            return 0
        }
        return max(0, min(cueSeconds - 1.5, duration - 10))
    }

    private func waitForPlaybackToFinish(duration: Double?, startAt: Double) async {
        guard let playback else { return }
        let cap: Double
        if let duration, duration > 0 {
            let remaining = max(1, duration - startAt)
            cap = duration <= config.playFullThresholdSeconds ? remaining + 2.0 : min(remaining, config.maxClipSeconds)
        } else {
            cap = config.maxClipSeconds
        }

        let startClock = ContinuousClock.now
        let maxWall = Duration.seconds(cap + 12.0)
        let pollNs = UInt64(max(0.01, config.playbackPollIntervalSeconds) * 1_000_000_000)

        var sawPlaying = playback.isPlaying
        while isActive && !Task.isCancelled && pendingManualAction == nil {
            if isPausedForNavInterruption {
                try? await Task.sleep(nanoseconds: pollNs)
                continue
            }
            if playback.failure != nil { break }
            if playback.isPlaying { sawPlaying = true }
            if sawPlaying && !playback.isPlaying { break }
            if let duration, duration > config.playFullThresholdSeconds,
               playback.position - startAt >= config.maxClipSeconds {
                break
            }
            if ContinuousClock.now - startClock >= maxWall { break }
            try? await Task.sleep(nanoseconds: pollNs)
        }
    }

    private func sleepUntilNextPoll() async {
        let intervalNs = UInt64(max(0.05, config.pollIntervalSeconds) * 1_000_000_000)
        await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
                self.immediatePollSignal = cont
                self.pollSleepTask?.cancel()
                self.pollSleepTask = Task { @MainActor [weak self] in
                    try? await Task.sleep(nanoseconds: intervalNs)
                    guard !Task.isCancelled, let self, let waiter = self.immediatePollSignal else { return }
                    self.immediatePollSignal = nil
                    self.pollSleepTask = nil
                    waiter.resume()
                }
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.pollSleepTask?.cancel()
                self?.pollSleepTask = nil
                let waiter = self?.immediatePollSignal
                self?.immediatePollSignal = nil
                waiter?.resume()
            }
        }
    }

    private func isSentState(_ state: DriveModeState) -> Bool {
        if case .sent = state { return true }
        return false
    }
}
