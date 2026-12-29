import Foundation
import SwiftUI
#if os(iOS)
import UIKit
#endif

/// Reusable hands-free Driving Mode state machine for both **Full Jolly Mode**
/// (all `for-ben` board items with full-duplex barge-in + blind gain-matched
/// audio mixes) and **Mixes-Only Car Mode**.
///
/// Audio quality & podcast coexistence guarantees:
/// 1. **Idle (`.waiting`)**: `AVAudioSession` is deactivated with
///    `.notifyOthersOnDeactivation` so Apple Podcasts / Overcast / Spotify play
///    at full volume untouched (and backgrounded idle uses `.mixWithOthers`
///    silent keepalive without claiming Now Playing).
/// 2. **Music clips (Option A / B / single mix)**: Always activates exclusive
///    `.playback` / `.default` (full-fidelity stereo A2DP / CarPlay — NEVER
///    16 kHz mono Bluetooth HFP SCO!).
/// 3. **Jolly text items & spoken feedback**: Switches to `.playAndRecord` /
///    `.voiceChat` (hardware AEC) for true full-duplex barge-in while reading
///    text updates and capturing voice verdicts/replies.
@MainActor
public final class DriveController: ObservableObject {

    public struct Configuration: Sendable {
        public var pollIntervalSeconds: Double = 12.0
        public var playFullThresholdSeconds: Double = 45.0
        public var maxClipSeconds: Double = 35.0
        public var backgroundKeepaliveDelaySeconds: Double = 1.2
        public var playbackPollIntervalSeconds: Double = 0.1
        public var managesIdleTimer: Bool = true
        public var defaultScope: DriveModeScope = .fullJolly

        public init() {}
    }

    private enum ManualAction {
        case pick(String)
        case approve
        case dismiss
        case replay
        case skip
        case stop
    }

    @Published public private(set) var state: DriveModeState = .inactive
    @Published public private(set) var isActive: Bool = false
    @Published public var scope: DriveModeScope
    @Published public private(set) var activeLabels: [String] = []
    @Published public private(set) var isSingleTrackReview: Bool = false
    @Published public private(set) var isTextBriefReview: Bool = false
    @Published public private(set) var activeHighlightLabel: String? = nil
    @Published public private(set) var tapOnlyMode: Bool = false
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
    private var immediatePollSignal: CheckedContinuation<Void, Never>?
    private var manualActionWaiter: CheckedContinuation<ManualAction, Never>?
    private var pendingManualAction: ManualAction?
    private var isInBackground = false

    /// Maps `item.id` -> `revisionSignature` so answered, dismissed, or skipped
    /// items never re-interrupt while fresh revisions do.
    private var handledSignatures: [String: String] = [:]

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

    public func stop() {
        guard isActive || state != .inactive else { return }
        isActive = false
        runTask?.cancel()
        runTask = nil
        pollSleepTask?.cancel()
        pollSleepTask = nil

        let pollWaiter = immediatePollSignal
        immediatePollSignal = nil
        pollWaiter?.resume()

        let actionWaiter = manualActionWaiter
        manualActionWaiter = nil
        actionWaiter?.resume(returning: .stop)
        pendingManualAction = nil

        speech.stopSpeaking()
        recognizer.stopListening()
        playback?.stopPlayback()
        audioSession.deactivateAndNotifyOthers()
        onActivateChange?(false)

        #if os(iOS)
        if config.managesIdleTimer {
            UIApplication.shared.isIdleTimerDisabled = false
        }
        #endif

        activeLabels = []
        isSingleTrackReview = false
        isTextBriefReview = false
        activeHighlightLabel = nil
        pendingQueueCount = 0
        state = .inactive
    }

    public func handleScenePhase(_ phase: ScenePhase) {
        isInBackground = (phase == .background)
        guard isActive else { return }
        switch phase {
        case .background:
            if state == .waiting || isSentState(state) {
                audioSession.startBackgroundKeepalive()
            }
        case .active:
            if state == .waiting || isSentState(state) {
                audioSession.deactivateAndNotifyOthers()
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

    public func tapReplay() {
        guard isActive, state.isReviewingItem else { return }
        deliverManualAction(.replay)
    }

    public func tapSkip() {
        guard isActive, state.isReviewingItem else { return }
        deliverManualAction(.skip)
    }

    private func deliverManualAction(_ action: ManualAction) {
        pendingManualAction = action
        speech.stopSpeaking()
        recognizer.stopListening()
        playback?.stopPlayback()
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
                audioSession.deactivateAndNotifyOthers()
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
                    ? "Jolly driving mode on. I'll interrupt when something needs you."
                    : "Driving mode on. I'll interrupt when a new mix is ready."
                await speech.speak(intro)
            }
            await releaseAudioForIdle()
        } else {
            await processBatch(initialItems, announceWaitingCount: true)
        }

        while isActive && !Task.isCancelled {
            await sleepUntilNextPoll()
            guard isActive && !Task.isCancelled else { break }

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

        while isActive && !Task.isCancelled && !queue.isEmpty {
            let first = queue[0]
            if announceWaitingCount && !announcedIntro {
                announcedIntro = true
                let count = queue.count
                let noun: String
                if scope == .mixesOnly {
                    noun = count == 1 ? "mix" : "mixes"
                } else {
                    noun = count == 1 ? "item" : "items"
                }
                let phrase = "\(count) \(noun) waiting."
                try? audioSession.activateForHighFidelityMusic()
                state = .announcing(itemTitle: first.title, detail: phrase, isAudio: first.isAudioItem)
                await speech.speak(phrase)
                guard isActive && !Task.isCancelled else { break }
            }

            let item = queue.removeFirst()
            pendingQueueCount = queue.count + 1
            let shouldContinue = await reviewItem(item)
            guard shouldContinue && isActive && !Task.isCancelled else { break }

            if queue.isEmpty {
                queue = await fetchUnhandledItems()
            }
        }

        pendingQueueCount = 0
        activeLabels = []
        isSingleTrackReview = false
        isTextBriefReview = false
        activeHighlightLabel = nil

        if isActive && !Task.isCancelled {
            await releaseAudioForIdle()
        }
    }

    private func releaseAudioForIdle() async {
        speech.stopSpeaking()
        recognizer.stopListening()
        playback?.stopPlayback()
        audioSession.deactivateAndNotifyOthers()
        if !isSentState(state) {
            state = .waiting
        } else {
            Task { @MainActor [weak self] in
                try? await Task.sleep(nanoseconds: 3_500_000_000)
                guard let self, self.isActive, self.isSentState(self.state) else { return }
                self.state = .waiting
            }
        }
        if isInBackground && isActive {
            let ns = UInt64(max(0, config.backgroundKeepaliveDelaySeconds) * 1_000_000_000)
            if ns > 0 { try? await Task.sleep(nanoseconds: ns) }
            if isInBackground && isActive && (state == .waiting || isSentState(state)) {
                audioSession.startBackgroundKeepalive()
            }
        }
    }

    // MARK: - Dispatch by Item Kind

    private func reviewItem(_ item: DriveItem) async -> Bool {
        switch item.kind {
        case .blindComparison(let groups, let cueSeconds):
            guard !groups.isEmpty else {
                handledSignatures[item.id] = item.revisionSignature
                return true
            }
            return await reviewComparisonItem(item, groups: groups, cueSeconds: cueSeconds)

        case .singleAudio(let track, _, let cueSeconds):
            return await reviewSingleAudioItem(item, track: track, cueSeconds: cueSeconds)

        case .textBrief(let sender, let channel, let body, _):
            return await reviewTextBriefItem(item, sender: sender, channel: channel, body: body)
        }
    }

    // MARK: - Full-Duplex Barge-In for Jolly Text Items

    private func reviewTextBriefItem(_ item: DriveItem,
                                     sender: String?,
                                     channel: String?,
                                     body: String) async -> Bool {
        activeLabels = []
        isSingleTrackReview = false
        isTextBriefReview = true
        activeHighlightLabel = nil
        pendingManualAction = nil

        let readoutPrefix: String
        if let sender, !sender.isEmpty {
            readoutPrefix = "From \(sender). "
        } else if let channel, !channel.isEmpty {
            readoutPrefix = "In \(channel). "
        } else {
            readoutPrefix = ""
        }
        let fullReadout = "\(readoutPrefix)\(body)"
        let contextual = [
            "Skip", "Next", "Dismiss", "Archive", "Done", "Repeat", "Read again",
            "Yes", "No", "Approved", "Sounds good", "Send it", "Go ahead",
            "Exit driving mode", "Stop driving mode"
        ]

        var retries = 0
        while isActive && !Task.isCancelled {
            state = .readingBrief(itemTitle: item.title, sender: sender, bodyPreview: body, liveTranscript: "")

            if tapOnlyMode {
                try? audioSession.activateForHighFidelityMusic()
                await speech.speak(fullReadout)
                if let action = consumePendingManualAction() {
                    switch await handleTextManualAction(action, item: item) {
                    case .done: return true
                    case .replay: continue
                    case .stopAll: return false
                    }
                }
                state = .listening(itemTitle: item.title, labels: [], isAudio: false, liveTranscript: "")
                let action = await waitForManualAction()
                switch await handleTextManualAction(action, item: item) {
                case .done: return true
                case .replay: continue
                case .stopAll: return false
                }
            }

            // Full-duplex `.playAndRecord` + `.voiceChat` (hardware AEC) so Ben can
            // interrupt TTS mid-sentence with "skip", "next", "dismiss", or his reply!
            do {
                try audioSession.activateForFullDuplexVoice()
            } catch {
                // Fallback to playback-only readout if mic is temporarily unavailable.
                try? audioSession.activateForHighFidelityMusic()
                await speech.speak(fullReadout)
                lastError = "Voice input unavailable — tap Skip or Dismiss."
                handledSignatures[item.id] = item.revisionSignature
                return true
            }

            let listenTask = Task<String?, Never> { [weak self] in
                guard let self else { return nil }
                return await self.recognizer.listenWithBargeIn(
                    spokenText: fullReadout,
                    isTextBrief: true,
                    contextualStrings: contextual,
                    onPartial: { [weak self] partial in
                        guard let self, self.isActive else { return }
                        if case .readingBrief(let t, let s, let p, _) = self.state {
                            self.state = .readingBrief(itemTitle: t, sender: s, bodyPreview: p, liveTranscript: partial)
                        } else {
                            self.state = .listening(itemTitle: item.title, labels: [], isAudio: false, liveTranscript: partial)
                        }
                    },
                    onBargeIn: { [weak self] in
                        self?.speech.stopSpeaking()
                    }
                )
            }

            await speech.speak(fullReadout)
            // If Ben didn't barge in during TTS, switch visual cue to listening and
            // start the post-speech response timeout.
            if isActive && !Task.isCancelled && pendingManualAction == nil {
                if case .readingBrief = state {
                    state = .listening(itemTitle: item.title, labels: [], isAudio: false, liveTranscript: "")
                }
                recognizer.markSpeechFinished()
            }

            let rawTranscript = await listenTask.value
            guard isActive && !Task.isCancelled else { return false }

            if let action = consumePendingManualAction() {
                switch await handleTextManualAction(action, item: item) {
                case .done: return true
                case .replay: continue
                case .stopAll: return false
                }
            }

            let text = rawTranscript ?? ""
            let cmd = DriveCommandParser.parse(text, availableLabels: [], isBlindComparison: false, isTextBrief: true)
            switch cmd {
            case .stopDrivingMode:
                await speech.speak("Ending driving mode.")
                stop()
                return false

            case .skip:
                handledSignatures[item.id] = item.revisionSignature
                await speech.speak("Skipped.")
                return true

            case .dismiss:
                await performResolution(item: item, resolution: .dismiss(reason: "dismissed in driving mode"), confirmationSpeech: "Dismissed.")
                return true

            case .replayAll, .replayOption:
                retries = 0
                continue

            case .unrecognized:
                retries += 1
                if retries >= 2 {
                    handledSignatures[item.id] = item.revisionSignature
                    await speech.speak("Skipping for now.")
                    return true
                }
                await speech.speak("Say your reply, skip, or dismiss.")
                let retryText = await recognizer.listen(contextualStrings: contextual) { [weak self] partial in
                    guard let self, self.isActive else { return }
                    self.state = .listening(itemTitle: item.title, labels: [], isAudio: false, liveTranscript: partial)
                }
                guard isActive && !Task.isCancelled else { return false }
                if let action = consumePendingManualAction() {
                    switch await handleTextManualAction(action, item: item) {
                    case .done: return true
                    case .replay: continue
                    case .stopAll: return false
                    }
                }
                let retryCmd = DriveCommandParser.parse(retryText ?? "", availableLabels: [], isBlindComparison: false, isTextBrief: true)
                switch retryCmd {
                case .stopDrivingMode:
                    await speech.speak("Ending driving mode.")
                    stop()
                    return false
                case .skip, .unrecognized:
                    handledSignatures[item.id] = item.revisionSignature
                    await speech.speak("Skipped.")
                    return true
                case .dismiss:
                    await performResolution(item: item, resolution: .dismiss(reason: "dismissed in driving mode"), confirmationSpeech: "Dismissed.")
                    return true
                case .replayAll, .replayOption:
                    continue
                case .feedback, .approve, .pick, .noPreference:
                    if let sub = DriveCommandParser.buildSubmission(item: item, group: nil, command: retryCmd, rawTranscript: retryText ?? "") {
                        await performResolution(item: item, resolution: .submit(sub), confirmationSpeech: sub.confirmationSpeech)
                    }
                    return true
                }

            case .feedback, .approve, .pick, .noPreference:
                if let sub = DriveCommandParser.buildSubmission(item: item, group: nil, command: cmd, rawTranscript: text) {
                    await performResolution(item: item, resolution: .submit(sub), confirmationSpeech: sub.confirmationSpeech)
                }
                return true
            }
        }
        return false
    }

    // MARK: - High-Fidelity Stereo A2DP Blind Comparison Mixes

    private func reviewComparisonItem(_ item: DriveItem,
                                      groups: [DriveComparisonGroup],
                                      cueSeconds: Double?) async -> Bool {
        var collectedMulti: [(group: DriveComparisonGroup, label: String?, feedback: String?)] = []
        let multi = groups.count > 1

        for (groupOffset, group) in groups.enumerated() {
            guard isActive && !Task.isCancelled else { return false }
            activeLabels = group.labels
            isSingleTrackReview = false
            isTextBriefReview = false
            pendingManualAction = nil

            var replayOnlyLabel: String? = nil
            var hasAnnounced = false
            var retries = 0

            groupLoop: while isActive && !Task.isCancelled {
                // CRITICAL AUDIO QUALITY RULE: Always switch to `.playback` (exclusive, full-fidelity
                // stereo A2DP / CarPlay) before playing Option A / Option B — NEVER HFP `.playAndRecord`!
                try? audioSession.activateForHighFidelityMusic()

                let optionsToPlay: [DriveComparisonOption]
                if let singleLabel = replayOnlyLabel, let opt = group.option(forLabel: singleLabel) {
                    optionsToPlay = [opt]
                } else {
                    optionsToPlay = group.options
                    let intro: String
                    if hasAnnounced {
                        intro = "Replaying."
                    } else if multi {
                        let part = group.title.isEmpty ? "Excerpt \(groupOffset + 1)" : group.title
                        intro = groupOffset == 0 ? "New mix ready: \(item.title). \(part)." : "Next excerpt: \(part)."
                    } else {
                        intro = "New mix ready: \(item.title)."
                    }
                    hasAnnounced = true
                    state = .announcing(itemTitle: item.title, detail: intro, isAudio: true)
                    await speech.speak(intro)
                    if let action = consumePendingManualAction() {
                        switch await handleComparisonManualAction(action, item: item, group: group,
                                                                  multi: multi, collectedMulti: &collectedMulti) {
                        case .doneGroup: break groupLoop
                        case .replay: replayOnlyLabel = nil; continue groupLoop
                        case .stopAll: return false
                        case .skipItem: return true
                        }
                    }
                }
                replayOnlyLabel = nil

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
                    await speech.speak("Option \(option.label).")
                    if let action = consumePendingManualAction() {
                        switch await handleComparisonManualAction(action, item: item, group: group,
                                                                  multi: multi, collectedMulti: &collectedMulti) {
                        case .doneGroup: break groupLoop
                        case .replay: continue groupLoop
                        case .stopAll: return false
                        case .skipItem: return true
                        }
                    }

                    let startAt = preferredStartSeconds(cueSeconds: cueSeconds, duration: option.track.duration)
                    playback?.playComparisonOption(
                        itemId: item.id,
                        groupId: group.id,
                        label: option.label,
                        startSeconds: startAt
                    )
                    await waitForPlaybackToFinish(duration: option.track.duration, startAt: startAt)
                    playback?.stopPlayback()

                    if let action = consumePendingManualAction() {
                        switch await handleComparisonManualAction(action, item: item, group: group,
                                                                  multi: multi, collectedMulti: &collectedMulti) {
                        case .doneGroup: break groupLoop
                        case .replay: continue groupLoop
                        case .stopAll: return false
                        case .skipItem: return true
                        }
                    }
                }

                activeHighlightLabel = nil
                guard isActive && !Task.isCancelled else { return false }

                let labelList = group.labels.joined(separator: ", ")
                let question = "Which sounds better? Say \(labelList), replay, or your feedback."
                state = .listening(itemTitle: item.title, labels: group.labels, isAudio: true, liveTranscript: "")
                await speech.speak(question)

                if let action = consumePendingManualAction() {
                    switch await handleComparisonManualAction(action, item: item, group: group,
                                                              multi: multi, collectedMulti: &collectedMulti) {
                    case .doneGroup: break groupLoop
                    case .replay: continue groupLoop
                    case .stopAll: return false
                    case .skipItem: return true
                    }
                }

                // Music playback is completely stopped — NOW switch to `.playAndRecord` + `.voiceChat`
                // to listen for Ben's spoken pick/feedback.
                let spoken = await captureAudioVerdict(itemTitle: item.title, labels: group.labels)
                guard isActive && !Task.isCancelled else { return false }

                switch spoken {
                case .manual(let action):
                    switch await handleComparisonManualAction(action, item: item, group: group,
                                                              multi: multi, collectedMulti: &collectedMulti) {
                    case .doneGroup: break groupLoop
                    case .replay: continue groupLoop
                    case .stopAll: return false
                    case .skipItem: return true
                    }

                case .transcript(let text):
                    let command = DriveCommandParser.parse(text, availableLabels: group.labels, isBlindComparison: true)
                    switch command {
                    case .stopDrivingMode:
                        await speech.speak("Ending driving mode.")
                        stop()
                        return false

                    case .skip, .dismiss:
                        handledSignatures[item.id] = item.revisionSignature
                        await speech.speak("Skipped.")
                        return true

                    case .replayAll:
                        replayOnlyLabel = nil
                        continue groupLoop

                    case .replayOption(let target):
                        replayOnlyLabel = target
                        continue groupLoop

                    case .unrecognized:
                        retries += 1
                        if retries >= 2 {
                            handledSignatures[item.id] = item.revisionSignature
                            await speech.speak("Skipping for now.")
                            return true
                        }
                        await speech.speak("I didn't catch that. Say \(labelList), replay, or skip.")
                        let retrySpoken = await captureAudioVerdict(itemTitle: item.title, labels: group.labels)
                        guard isActive && !Task.isCancelled else { return false }
                        switch retrySpoken {
                        case .manual(let action):
                            switch await handleComparisonManualAction(action, item: item, group: group,
                                                                      multi: multi, collectedMulti: &collectedMulti) {
                            case .doneGroup: break groupLoop
                            case .replay: continue groupLoop
                            case .stopAll: return false
                            case .skipItem: return true
                            }
                        case .transcript(let retryText):
                            let retryCmd = DriveCommandParser.parse(retryText, availableLabels: group.labels, isBlindComparison: true)
                            switch retryCmd {
                            case .stopDrivingMode:
                                await speech.speak("Ending driving mode.")
                                stop()
                                return false
                            case .skip, .dismiss, .unrecognized:
                                handledSignatures[item.id] = item.revisionSignature
                                await speech.speak("Skipped.")
                                return true
                            case .replayAll:
                                continue groupLoop
                            case .replayOption(let target):
                                replayOnlyLabel = target
                                continue groupLoop
                            case .pick, .noPreference, .approve, .feedback:
                                if multi {
                                    recordMultiPick(command: retryCmd, group: group, raw: retryText, into: &collectedMulti)
                                    break groupLoop
                                } else {
                                    await submitAudioCommand(item: item, group: group, command: retryCmd, raw: retryText)
                                    break groupLoop
                                }
                            }
                        }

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

        if multi && !collectedMulti.isEmpty && isActive && !Task.isCancelled {
            let isGainMatched = groups.allSatisfy(\.isGainMatched)
            if let sub = DriveCommandParser.buildMultiGroupSubmission(isGainMatched: isGainMatched, picks: collectedMulti) {
                await performResolution(item: item, resolution: .submit(sub), confirmationSpeech: sub.confirmationSpeech)
            }
        }
        return true
    }

    // MARK: - Single-Track High-Fidelity Stereo Audio Mix

    private func reviewSingleAudioItem(_ item: DriveItem,
                                       track: DriveAudioTrack,
                                       cueSeconds: Double?) async -> Bool {
        activeLabels = []
        isSingleTrackReview = true
        isTextBriefReview = false
        activeHighlightLabel = nil
        pendingManualAction = nil
        var retries = 0

        while isActive && !Task.isCancelled {
            try? audioSession.activateForHighFidelityMusic()
            let intro = retries == 0 ? "New mix ready: \(item.title)." : "Replaying \(item.title)."
            state = .announcing(itemTitle: item.title, detail: intro, isAudio: true)
            await speech.speak(intro)

            if let action = consumePendingManualAction() {
                switch await handleSingleAudioManualAction(action, item: item) {
                case .done: return true
                case .replay: continue
                case .stopAll: return false
                }
            }

            state = .playingOption(itemTitle: item.title, label: "", optionIndex: 0, optionCount: 1, groupTitle: nil)
            let startAt = preferredStartSeconds(cueSeconds: cueSeconds, duration: track.duration)
            playback?.playStandaloneTrack(itemId: item.id, trackId: track.id, startSeconds: startAt)
            await waitForPlaybackToFinish(duration: track.duration, startAt: startAt)
            playback?.stopPlayback()

            if let action = consumePendingManualAction() {
                switch await handleSingleAudioManualAction(action, item: item) {
                case .done: return true
                case .replay: continue
                case .stopAll: return false
                }
            }

            state = .listening(itemTitle: item.title, labels: [], isAudio: true, liveTranscript: "")
            await speech.speak("How does it sound? Say approved, replay, or give feedback.")

            if let action = consumePendingManualAction() {
                switch await handleSingleAudioManualAction(action, item: item) {
                case .done: return true
                case .replay: continue
                case .stopAll: return false
                }
            }

            let spoken = await captureAudioVerdict(itemTitle: item.title, labels: [])
            guard isActive && !Task.isCancelled else { return false }

            switch spoken {
            case .manual(let action):
                switch await handleSingleAudioManualAction(action, item: item) {
                case .done: return true
                case .replay: continue
                case .stopAll: return false
                }
            case .transcript(let text):
                let cmd = DriveCommandParser.parse(text, availableLabels: [], isBlindComparison: false)
                switch cmd {
                case .stopDrivingMode:
                    await speech.speak("Ending driving mode.")
                    stop()
                    return false
                case .skip, .dismiss:
                    handledSignatures[item.id] = item.revisionSignature
                    await speech.speak("Skipped.")
                    return true
                case .replayAll, .replayOption:
                    retries += 1
                    continue
                case .unrecognized:
                    retries += 1
                    if retries >= 2 {
                        handledSignatures[item.id] = item.revisionSignature
                        await speech.speak("Skipping for now.")
                        return true
                    }
                    await speech.speak("I didn't catch that. Say approved, replay, or skip.")
                    continue
                case .approve, .feedback, .pick, .noPreference:
                    await submitAudioCommand(item: item, group: nil, command: cmd, raw: text)
                    return true
                }
            }
        }
        return false
    }

    // MARK: - Listening, Playback & Resolution Helpers

    private enum CapturedInput {
        case manual(ManualAction)
        case transcript(String)
    }

    private func captureAudioVerdict(itemTitle: String, labels: [String]) async -> CapturedInput {
        if let action = consumePendingManualAction() { return .manual(action) }
        if tapOnlyMode { return .manual(await waitForManualAction()) }

        do {
            try audioSession.activateForFullDuplexVoice()
        } catch {
            lastError = "Voice input unavailable while locked — tap to answer."
            return .transcript("")
        }

        let contextual = labels.flatMap { [$0, "Option \($0)", "Play \($0)", "Prefer \($0)"] }
            + ["Replay", "Skip", "Approved", "Sounds good", "No preference", "Exit driving mode",
               "reverb", "voice", "too loud", "too quiet", "bright", "warm", "dry", "wet"]

        let raw = await recognizer.listen(contextualStrings: contextual) { [weak self] partial in
            guard let self, self.isActive else { return }
            self.state = .listening(itemTitle: itemTitle, labels: labels, isAudio: true, liveTranscript: partial)
        }

        if let action = consumePendingManualAction() { return .manual(action) }
        return .transcript(raw ?? "")
    }

    private func waitForManualAction() async -> ManualAction {
        if let existing = consumePendingManualAction() { return existing }
        return await withCheckedContinuation { cont in
            self.manualActionWaiter = cont
        }
    }

    private enum ComparisonManualOutcome { case doneGroup, replay, skipItem, stopAll }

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
            handledSignatures[item.id] = item.revisionSignature
            try? audioSession.activateForHighFidelityMusic()
            await speech.speak("Skipped.")
            return .skipItem
        case .replay:
            return .replay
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

    private enum SimpleManualOutcome { case done, replay, stopAll }

    private func handleSingleAudioManualAction(_ action: ManualAction, item: DriveItem) async -> SimpleManualOutcome {
        switch action {
        case .stop:
            stop()
            return .stopAll
        case .skip, .dismiss:
            handledSignatures[item.id] = item.revisionSignature
            try? audioSession.activateForHighFidelityMusic()
            await speech.speak("Skipped.")
            return .done
        case .replay:
            return .replay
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
            handledSignatures[item.id] = item.revisionSignature
            await speech.speak("Skipped.")
            return .done
        case .dismiss:
            await performResolution(item: item, resolution: .dismiss(reason: "dismissed in driving mode"), confirmationSpeech: "Dismissed.")
            return .done
        case .replay:
            return .replay
        case .approve, .pick:
            let sub = DriveSubmission(body: "Approved", choice: "Approved", markDone: true, confirmationSpeech: "Sent.")
            await performResolution(item: item, resolution: .submit(sub), confirmationSpeech: "Sent.")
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
        await performResolution(item: item, resolution: .submit(submission), confirmationSpeech: submission.confirmationSpeech)
    }

    private func performResolution(item: DriveItem,
                                   resolution: DriveItemResolution,
                                   confirmationSpeech: String) async {
        guard let provider else { return }
        state = .submitting(itemTitle: item.title, summary: "Sending…")
        handledSignatures[item.id] = item.revisionSignature

        do {
            try await provider.resolve(item: item, resolution: resolution)
            state = .sent(itemTitle: item.title, summary: confirmationSpeech)
            await speech.speak(confirmationSpeech)
        } catch {
            lastError = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
            await speech.speak("Could not send that. I'll try again later.")
            handledSignatures.removeValue(forKey: item.id)
        }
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
