import Foundation
import XCTest
@testable import JollyDrive

final class JollyDriveTests: XCTestCase {

    // MARK: - Parser, Full Text (No Truncation), & Wake Hallucination Filter

    func testParserBlindChoicesOrdinalsHomophonesAndAntiFalsePositives() {
        let ab = ["A", "B"]
        XCTAssertEqual(DriveCommandParser.parse("A", availableLabels: ab, isBlindComparison: true), .pick(label: "A", feedback: nil))
        XCTAssertEqual(DriveCommandParser.parse("Option B.", availableLabels: ab, isBlindComparison: true), .pick(label: "B", feedback: nil))
        XCTAssertEqual(DriveCommandParser.parse("the first one", availableLabels: ab, isBlindComparison: true), .pick(label: "A", feedback: nil))
        XCTAssertEqual(DriveCommandParser.parse("second one", availableLabels: ab, isBlindComparison: true), .pick(label: "B", feedback: nil))
        XCTAssertEqual(
            DriveCommandParser.parse("B sounds better, a little less reverb", availableLabels: ab, isBlindComparison: true),
            .pick(label: "B", feedback: "B sounds better, a little less reverb")
        )
        XCTAssertEqual(DriveCommandParser.parse("be", availableLabels: ab, isBlindComparison: true), .pick(label: "B", feedback: nil))
        XCTAssertEqual(DriveCommandParser.parse("option be", availableLabels: ab, isBlindComparison: true), .pick(label: "B", feedback: nil))
        XCTAssertEqual(
            DriveCommandParser.parse("needs to be warmer in the chorus", availableLabels: ab, isBlindComparison: true),
            .feedback("needs to be warmer in the chorus")
        )
        XCTAssertEqual(
            DriveCommandParser.parse("a little too loud on the strings", availableLabels: ab, isBlindComparison: true),
            .feedback("a little too loud on the strings")
        )
        // Guard against literal "give feedback" prompt echo (#7624).
        XCTAssertEqual(
            DriveCommandParser.parse("give feedback", availableLabels: ab, isBlindComparison: true),
            .unrecognized
        )
        XCTAssertTrue(DriveCommandParser.isLikelyWakeHallucination("Thank you."))
        XCTAssertFalse(DriveCommandParser.isLikelyWakeHallucination("Check on the Laurens mix."))
    }

    func testConversationalBargeInDistinguishesBackchannelsAndEarlyDeliveryFromCommandsAndSustainedSpeech() {
        let tts = "The bug fix for Laurens CD went through and rendered cleanly on homebase."

        // 1. Backchannels ("oh god", "yeah", "okay") and short <0.6s bursts MUST NOT cut off TTS (#8000).
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "oh god", spokenText: tts, isTextBrief: true, deliveredRatio: 0.5, spokenDurationSeconds: 2.0, utteranceDurationSeconds: 0.5, isLoudSpeech: false),
            .ignore
        )
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "yeah", spokenText: tts, isTextBrief: true, deliveredRatio: 0.5, spokenDurationSeconds: 2.0, utteranceDurationSeconds: 0.4, isLoudSpeech: false),
            .ignore
        )
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "wait a second", spokenText: tts, isTextBrief: true, deliveredRatio: 0.5, spokenDurationSeconds: 2.0, utteranceDurationSeconds: 0.4, isLoudSpeech: false),
            .ignore
        )

        // 2. Barely-started TTS (<15% delivered, <1.2s) ignores non-command incidental speech unless loud/sustained.
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "hold on what", spokenText: tts, isTextBrief: true, deliveredRatio: 0.05, spokenDurationSeconds: 0.4, utteranceDurationSeconds: 0.7, isLoudSpeech: false),
            .ignore
        )

        // 3. Explicit commands ("skip", "stop", "repeat") immediately yield.
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "skip", spokenText: tts, isTextBrief: true, deliveredRatio: 0.4, spokenDurationSeconds: 1.5, utteranceDurationSeconds: 0.3, isLoudSpeech: false),
            .instantControl(.skip)
        )
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "stop driving mode", spokenText: tts, isTextBrief: true, deliveredRatio: 0.05, spokenDurationSeconds: 0.2, utteranceDurationSeconds: 0.5, isLoudSpeech: false),
            .instantControl(.stopDrivingMode)
        )

        // 4. Loud or sustained (>0.8s) turn-taking yields the floor immediately.
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "actually check the reverb on verse two", spokenText: tts, isTextBrief: true, deliveredRatio: 0.5, spokenDurationSeconds: 2.0, utteranceDurationSeconds: 1.1, isLoudSpeech: false),
            .userSpeech
        )
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "hey wait a minute", spokenText: tts, isTextBrief: true, deliveredRatio: 0.05, spokenDurationSeconds: 0.3, utteranceDurationSeconds: 0.65, isLoudSpeech: true),
            .userSpeech
        )
    }

    func testJollyAttentionItemPreservesFullBodyWithout360CharTruncationAndDecodesFYI() throws {
        let longBody = String(repeating: "All five Palo Alto timestamps are outside her texting windows. ", count: 14)
        XCTAssertGreaterThan(longBody.count, 800)

        let json = """
        {
          "uid": "fyi-post-7798",
          "kind": "question",
          "subject_key": "fyi:post:7798",
          "status": "open",
          "owner": "overlord",
          "source_system": "jolly",
          "source_ref": "post:7798",
          "priority": "normal",
          "title": "Palo Alto timestamps",
          "summary": "\(longBody) Final sentence at the very end.",
          "created_at": "2026-12-29T17:26:57Z",
          "updated_at": "2026-12-29T17:26:57Z",
          "payload": {
            "post_id": 7798,
            "thread_id": 7798,
            "channel": "agent-ops",
            "has_audio": false,
            "fyi": true
          }
        }
        """
        let decoded = try JSONDecoder().decode(JollyAttentionItem.self, from: Data(json.utf8))
        let driveItem = decoded.asDriveItem()
        guard case .textBrief(let sender, let channel, let body, _, let isFYI) = driveItem.kind else {
            return XCTFail("Expected textBrief")
        }
        XCTAssertEqual(sender, "overlord")
        XCTAssertEqual(channel, "agent-ops")
        XCTAssertTrue(isFYI)
        XCTAssertTrue(body.contains("Final sentence at the very end."), "Full text must NEVER be truncated at 360 chars (#7798)")
        XCTAssertGreaterThan(body.count, 800)
    }

    // MARK: - VAD 3.5-4.0s Pause Tolerance & Long Idle Ring Buffer

    func testVADCaptureToleratesThreeSecondPauseAndFinalizesAfterTrailingSilence() {
        var finalOutcome: VADCaptureOutcome?
        let state = VADCaptureState(
            initialTimeoutSeconds: 10.0,
            trailingSilenceSeconds: 3.8,
            maxDurationSeconds: 20.0,
            onStatus: { _ in },
            onFinish: { outcome in finalOutcome = outcome }
        )

        let chunkLen = 1600 // 0.1s at 16 kHz
        let quiet = [Int16](repeating: 40, count: chunkLen)      // ~-58 dBFS
        let loud = [Int16](repeating: 8000, count: chunkLen)     // ~-12 dBFS

        // 0.4s calibration silence
        for _ in 0..<4 { state.process(samples: quiet) }
        // 0.5s speech
        for _ in 0..<5 { state.process(samples: loud) }
        // 3.0s mid-thought pause — MUST NOT end recording!
        for _ in 0..<30 { state.process(samples: quiet) }
        XCTAssertNil(finalOutcome, "Must tolerate 3.0s mid-thought pause without cutting Ben off (#7858, #7860)")

        // Continue speaking 0.4s
        for _ in 0..<4 { state.process(samples: loud) }
        // 3.9s trailing silence — NOW finalize cleanly!
        for _ in 0..<39 { state.process(samples: quiet) }
        guard case .captured(let pcm) = finalOutcome else {
            return XCTFail("Expected .captured after 3.8s trailing silence, got \(String(describing: finalOutcome))")
        }
        XCTAssertGreaterThan(pcm.count, 16000 * 3)
    }

    func testVADCaptureHandlesLongIdleBeforeSpeechWithoutTrippingMaxDuration() {
        var finalOutcome: VADCaptureOutcome?
        let state = VADCaptureState(
            initialTimeoutSeconds: 0, // unbounded wake mode
            trailingSilenceSeconds: 3.8,
            maxDurationSeconds: 10.0,
            onStatus: { _ in },
            onFinish: { outcome in finalOutcome = outcome }
        )

        let chunkLen = 1600 // 0.1s at 16 kHz
        let quiet = [Int16](repeating: 40, count: chunkLen)
        let loud = [Int16](repeating: 8000, count: chunkLen)

        // 25 seconds of idle silence (> maxDurationSeconds) before Ben starts speaking.
        for _ in 0..<250 { state.process(samples: quiet) }
        XCTAssertNil(finalOutcome)

        // 0.5s speech must NOT immediately cut off due to prior idle time!
        for _ in 0..<5 { state.process(samples: loud) }
        XCTAssertNil(finalOutcome, "Prior idle silence must not consume speech maxDurationSeconds")

        // Finish cleanly after 3.9s trailing silence.
        for _ in 0..<39 { state.process(samples: quiet) }
        if case .captured(let pcm) = finalOutcome {
            XCTAssertGreaterThan(pcm.count, 8000)
        } else {
            XCTFail("Expected .captured, got \(String(describing: finalOutcome))")
        }
    }

    func testVADCaptureNeverClipsImmediateOpeningWords() {
        var finalOutcome: VADCaptureOutcome?
        let state = VADCaptureState(
            initialTimeoutSeconds: 10.0,
            trailingSilenceSeconds: 3.8,
            maxDurationSeconds: 15.0,
            onStatus: { _ in },
            onFinish: { outcome in finalOutcome = outcome }
        )

        let chunkLen = 1600 // 0.1s at 16 kHz
        let quiet = [Int16](repeating: 40, count: chunkLen)
        // Distinctive opening syllable right at t = 0.0s (sample 0)!
        let openingMarker = [Int16](repeating: 12345, count: chunkLen)
        let speech = [Int16](repeating: 8000, count: chunkLen)

        state.process(samples: openingMarker)
        for _ in 0..<4 { state.process(samples: speech) }
        for _ in 0..<39 { state.process(samples: quiet) }

        guard case .captured(let pcm) = finalOutcome else {
            return XCTFail("Expected .captured for immediate speech, got \(String(describing: finalOutcome))")
        }
        XCTAssertEqual(pcm.first, 12345, "Opening words spoken immediately after mic open must NEVER be clipped (#7950)")
    }

    // MARK: - Strict TTS-Before-Mic, Hi-Fi A2DP, Series Wording, & No "give feedback"

    @MainActor
    func testMusicClipsPlayInExclusivePlaybackAndSeriesUsesNextMixWithoutGiveFeedback() async throws {
        let mix1 = makeBlindABItem(id: "review:67", title: "Dover Beach")
        let mix2 = makeSingleAudioItem(id: "review:68", title: "Laurens Emma")
        let audio = MockAudioSession()
        let speech = MockSpeech()
        let recognizer = MockRecognizer(results: [
            .transcript("play A"),
            .transcript("B sounds better, less reverb"),
            .transcript("approved"),
        ])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[mix1, mix2], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .mixesOnly)

        await waitUntil { provider.resolutions.count == 2 && audio.events.last == .deactivateNotifyOthers }

        // Every music clip played in exclusive high-fidelity `.playback` mode.
        XCTAssertEqual(playback.playedRecords.map(\.label), ["A", "B", "A", "single-1"])
        XCTAssertTrue(playback.playedRecords.allSatisfy { $0.audioMode == .highFidelityMusic })

        // Wording checks (#7624, #7654):
        // 1. First mix says "New, A B comparison...", second mix in series says "Next mix: Laurens Emma."
        XCTAssertTrue(speech.spoken.contains { $0.contains("A B comparison") && $0.contains("Dover Beach") })
        XCTAssertTrue(speech.spoken.contains { $0.hasPrefix("Next mix:") && $0.contains("Laurens Emma") })
        // 2. Never prompts "give feedback".
        XCTAssertFalse(speech.spoken.contains { $0.lowercased().contains("give feedback") })

        // Confirmed deactivation with notifyOthersOnDeactivation ran at the end.
        XCTAssertEqual(audio.events.last, .deactivateNotifyOthers)
        controller.stop()
    }

    // MARK: - Background Interruption, No Background Mic, & Auto-Play Unread on Foreground (#7902)

    @MainActor
    func testBackgroundNeverActivatesMicAndDeferredUnreadAutoPlaysOnForeground() async throws {
        let brief = makeTextItem(id: "jolly:att-bg", sender: "Overlord", body: "Ready to ship?")
        let audio = MockAudioSession()
        let speech = MockSpeech()
        speech.failNextSpeakCount = 1 // Simulate iOS blocking audio on first background attempt.
        let recognizer = MockRecognizer(results: [.transcript("yes ship it")])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[brief]])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.handleScenePhase(.background)
        controller.start(scope: .fullJolly)

        // Wait for background attempt to finish & idle cleanly.
        await waitUntil { speech.spoken.contains(where: { $0.contains("Ready to ship?") }) && controller.state == .waiting }

        // Mic MUST NEVER have been activated in background, and item MUST NOT have been skipped/resolved!
        XCTAssertFalse(audio.events.contains(.activateVoiceCapture), "Must NEVER open mic in background (#7902)")
        XCTAssertEqual(provider.resolutions.count, 0)

        // The instant Ben switches into the app, the unread deferred item MUST auto-play without pressing Repeat!
        controller.handleScenePhase(.active)

        await waitUntil { provider.resolutions.count == 1 && audio.events.last == .deactivateNotifyOthers }

        XCTAssertEqual(speech.spoken.filter { $0.contains("Ready to ship?") }.count, 2)
        XCTAssertEqual(provider.resolutions.first?.itemId, "jolly:att-bg")
        controller.stop()
    }

    // MARK: - Never Auto-Skip on Empty or Errored Whisper STT (#7796)

    @MainActor
    func testEmptyAndErroredSTTNeverAutoSkipsItem() async throws {
        let brief = makeTextItem(id: "jolly:att-noskip", sender: "Overlord", body: "Confirm the flight?")
        let audio = MockAudioSession()
        let speech = MockSpeech()
        let recognizer = MockRecognizer(results: [.error("Whisper offline"), .transcript("yes book it")])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[brief], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .fullJolly)

        // Wait until error has been reported and controller is waiting on the SAME item (not skipped!).
        await waitUntil { controller.lastError == "Whisper offline" && controller.state.isReviewingItem }
        try? await Task.sleep(nanoseconds: 80_000_000)

        XCTAssertEqual(controller.state.activeItemTitle, "Overlord", "Item must stay open, NEVER auto-skipped on STT error (#7796)")
        XCTAssertFalse(speech.spoken.contains("Skipped."))
        XCTAssertEqual(provider.resolutions.count, 0)

        // Tapping Reply retries Whisper and submits cleanly!
        controller.tapReply()
        await waitUntil { provider.resolutions.count == 1 }
        if case .submit(let sub) = provider.resolutions.first?.resolution {
            XCTAssertEqual(sub.body, "yes book it")
        } else {
            XCTFail("Expected submit resolution after retry")
        }
        controller.stop()
    }

    // MARK: - Full Jolly FYI Replies Auto-Advance (#7788)

    @MainActor
    func testFullJollyFYIReadoutAutoMarksHeardOnNoSpeech() async throws {
        let fyi = makeTextItem(id: "jolly:fyi-post-7788", sender: "Overlord", body: "Corolla mic is above the mirror.", isFYI: true)
        let audio = MockAudioSession()
        let speech = MockSpeech()
        let recognizer = MockRecognizer(results: [.noSpeech])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[fyi], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .fullJolly)

        await waitUntil { provider.resolutions.count == 1 && audio.events.last == .deactivateNotifyOthers }

        XCTAssertTrue(speech.spoken.contains { $0.contains("Corolla mic is above the mirror.") })
        if case .dismiss(let reason) = provider.resolutions.first?.resolution {
            XCTAssertTrue(reason.contains("heard"))
        } else {
            XCTFail("Expected FYI item to auto-dismiss as heard")
        }
        controller.stop()
    }

    // MARK: - Initiate Message to Overlord (Push-to-Talk & Always-Listen, #7920)

    @MainActor
    func testTalkToOverlordPushToTalkPostsMessageAndResumesPodcast() async throws {
        let audio = MockAudioSession()
        let speech = MockSpeech()
        let recognizer = MockRecognizer(results: [.transcript("Check why the cello sounds thin on bar twelve")])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[]])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .fullJolly)

        await waitUntil { controller.state == .waiting }

        controller.startTalkToOverlord()

        await waitUntil { provider.overlordMessages.count == 1 && audio.events.last == .deactivateNotifyOthers }

        XCTAssertEqual(provider.overlordMessages, ["Check why the cello sounds thin on bar twelve"])
        // Natural conversation (#7972): uses soft chimes instead of robotic "Go ahead." / "Sent to Overlord." narration.
        XCTAssertTrue(speech.chimes.contains(.ready))
        XCTAssertTrue(speech.chimes.contains(.sent))
        XCTAssertFalse(speech.spoken.contains("Sent to Overlord."))
        XCTAssertFalse(speech.spoken.contains("Go ahead."))
        XCTAssertEqual(audio.events.last, .deactivateNotifyOthers)
        controller.stop()
    }

    @MainActor
    func testOverlordReplySpeaksDirectlyWithoutRoboticPrefixOrSentNarration() async throws {
        let brief = makeTextItem(id: "jolly:att-natural", sender: "Overlord", body: "That was B with the shorter predelay.")
        let audio = MockAudioSession()
        let speech = MockSpeech()
        let recognizer = MockRecognizer(results: [.transcript("Sounds great, queue it up")])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[brief], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .fullJolly)

        await waitUntil { provider.resolutions.count == 1 && audio.events.last == .deactivateNotifyOthers }

        XCTAssertTrue(speech.spoken.contains("That was B with the shorter predelay."))
        XCTAssertFalse(speech.spoken.contains { $0.lowercased().contains("from overlord") || $0.lowercased().contains("reply sent") || $0.lowercased().contains("sent your reply") })
        XCTAssertTrue(speech.chimes.contains(.sent))
        controller.stop()
    }

    @MainActor
    func testSkippedAndHeardItemsPersistDurablyAcrossRestartsAndMarkServerHeard() async throws {
        let testKey = "jolly-drive-test-persist-\(UUID().uuidString)"
        defer { UserDefaults.standard.removeObject(forKey: testKey) }

        let brief = makeTextItem(id: "jolly:att-old-8014", sender: "Overlord", body: "Already heard message.")
        let audio1 = MockAudioSession()
        let speech1 = MockSpeech()
        let rec1 = MockRecognizer(results: [.transcript("skip")])
        let play1 = MockPlayer(audioSession: audio1)
        let prov1 = MockProvider(batches: [[brief], [brief]])

        var cfg = DriveController.Configuration()
        cfg.pollIntervalSeconds = 0.08
        cfg.playbackPollIntervalSeconds = 0.01
        cfg.backgroundKeepaliveDelaySeconds = 0
        cfg.calmBeatSeconds = 0
        cfg.optionBeatSeconds = 0
        cfg.managesIdleTimer = false
        cfg.persistenceKey = testKey

        let c1 = DriveController(audioSession: audio1, speech: speech1, recognizer: rec1, playback: play1, provider: prov1, configuration: cfg)
        c1.start(scope: .fullJolly)
        await waitUntil { prov1.resolutions.count == 1 && audio1.events.last == .deactivateNotifyOthers }
        XCTAssertEqual(prov1.resolutions.first?.itemId, "jolly:att-old-8014")
        c1.stop()

        // Restart a brand-new DriveController instance with the same persistence key:
        // even if the server still returns that same revision, it MUST NEVER be re-read (#8014, #8016)!
        let audio2 = MockAudioSession()
        let speech2 = MockSpeech()
        let rec2 = MockRecognizer(results: [])
        let play2 = MockPlayer(audioSession: audio2)
        let prov2 = MockProvider(batches: [[brief]])

        let c2 = DriveController(audioSession: audio2, speech: speech2, recognizer: rec2, playback: play2, provider: prov2, configuration: cfg)
        c2.start(scope: .fullJolly)
        await waitUntil { c2.state == .waiting }
        try? await Task.sleep(nanoseconds: 80_000_000)

        XCTAssertFalse(speech2.spoken.contains("Already heard message."), "Previously heard/skipped item must NEVER be re-read across restarts (#8014, #8016)")
        c2.stop()
    }

    @MainActor
    func testDefaultBackgroundKeepaliveDelayIsAtLeast3Point5Seconds() {
        let cfg = DriveController.Configuration()
        XCTAssertGreaterThanOrEqual(cfg.backgroundKeepaliveDelaySeconds, 3.5)
        XCTAssertGreaterThanOrEqual(cfg.trailingSilenceSeconds, 3.5)
        XCTAssertLessThanOrEqual(cfg.trailingSilenceSeconds, 4.0)
        XCTAssertGreaterThan(cfg.calmBeatSeconds, 0.5)
    }

    // MARK: - Helpers & Mocks

    @MainActor
    private func makeController(audio: MockAudioSession,
                                speech: MockSpeech,
                                recognizer: MockRecognizer,
                                playback: MockPlayer,
                                provider: MockProvider) -> DriveController {
        var cfg = DriveController.Configuration()
        cfg.pollIntervalSeconds = 0.08
        cfg.playbackPollIntervalSeconds = 0.01
        cfg.backgroundKeepaliveDelaySeconds = 0
        cfg.calmBeatSeconds = 0
        cfg.optionBeatSeconds = 0
        cfg.managesIdleTimer = false
        cfg.persistenceKey = nil
        return DriveController(
            audioSession: audio,
            speech: speech,
            recognizer: recognizer,
            playback: playback,
            provider: provider,
            configuration: cfg
        )
    }

    @MainActor
    private func waitUntil(timeout: TimeInterval = 3.0, _ predicate: () -> Bool) async {
        let deadline = ContinuousClock.now + .seconds(timeout)
        while !predicate() && ContinuousClock.now < deadline {
            try? await Task.sleep(nanoseconds: 15_000_000)
        }
    }

    private func makeBlindABItem(id: String, title: String, priorityRank: Int = 0) -> DriveItem {
        let group = DriveComparisonGroup(
            id: "\(id)-g0",
            index: 0,
            title: "",
            options: [
                DriveComparisonOption(label: "A", track: DriveAudioTrack(id: "t1", title: "Mix before", duration: 20, gainDb: -3.0)),
                DriveComparisonOption(label: "B", track: DriveAudioTrack(id: "t2", title: "Mix after", duration: 20, gainDb: 0.0)),
            ],
            isGainMatched: true
        )
        return DriveItem(
            id: id,
            revisionSignature: "v1",
            source: "continuo",
            title: title,
            kind: .blindComparison(groups: [group], cueSeconds: nil),
            createdAt: "2026-12-29T10:00:00Z",
            priorityRank: priorityRank
        )
    }

    private func makeSingleAudioItem(id: String, title: String, priorityRank: Int = 0) -> DriveItem {
        DriveItem(
            id: id,
            revisionSignature: "v1",
            source: "continuo",
            title: title,
            kind: .singleAudio(
                track: DriveAudioTrack(id: "single-1", title: title, duration: 20, gainDb: 6.0),
                choices: ["Sounds good"],
                cueSeconds: nil
            ),
            createdAt: "2026-12-29T10:01:00Z",
            priorityRank: priorityRank
        )
    }

    private func makeTextItem(id: String, sender: String, body: String, priorityRank: Int = 1, isFYI: Bool = false) -> DriveItem {
        DriveItem(
            id: id,
            revisionSignature: "v1",
            source: "jolly",
            title: sender,
            kind: .textBrief(sender: sender, channel: "agent-ops", body: body, choices: [], isFYI: isFYI),
            createdAt: "2026-12-29T10:01:00Z",
            priorityRank: priorityRank
        )
    }
}

@MainActor
private final class MockAudioSession: DriveAudioSessionControlling {
    enum Mode { case inactive, highFidelityMusic, voiceCapture, keepalive }
    enum Event: Equatable {
        case activateHighFidelityMusic
        case activateVoiceCapture
        case deactivateNotifyOthers
        case startKeepalive
        case stopKeepalive
    }

    var currentMode: Mode = .inactive
    var events: [Event] = []

    func activateForHighFidelityMusic() throws {
        currentMode = .highFidelityMusic
        events.append(.activateHighFidelityMusic)
    }

    func activateForVoiceCapture() throws {
        currentMode = .voiceCapture
        events.append(.activateVoiceCapture)
    }

    @discardableResult
    func deactivateAndNotifyOthers() async -> Bool {
        currentMode = .inactive
        events.append(.deactivateNotifyOthers)
        return true
    }

    func deactivateAndNotifyOthersSync() {
        currentMode = .inactive
        events.append(.deactivateNotifyOthers)
    }

    func startBackgroundKeepalive() {
        currentMode = .keepalive
        events.append(.startKeepalive)
    }

    func stopBackgroundKeepalive() {
        events.append(.stopKeepalive)
    }

    func beginBackgroundTransitionAssertion() {}
    func endBackgroundTransitionAssertion() {}
}

@MainActor
private final class MockSpeech: DriveSpeechSynthesizing {
    var spoken: [String] = []
    var chimes: [DriveChimeKind] = []
    var stopCount = 0
    var failNextSpeakCount = 0

    @discardableResult
    func speak(_ text: String) async -> Bool {
        spoken.append(text)
        if failNextSpeakCount > 0 {
            failNextSpeakCount -= 1
            return false
        }
        return true
    }

    func playSoftChime(_ kind: DriveChimeKind) async {
        chimes.append(kind)
    }

    func stopSpeaking() {
        stopCount += 1
    }
}

@MainActor
private final class MockRecognizer: DriveSpeechRecognizing {
    var permission: DrivePermissionStatus = .granted
    private var results: [DriveListenResult]

    init(results: [DriveListenResult] = []) {
        self.results = results
    }

    func requestPermissions() async -> DrivePermissionStatus { permission }

    func listen(initialTimeoutSeconds: Double,
                trailingSilenceSeconds: Double,
                maxDurationSeconds: Double,
                onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult {
        guard !results.isEmpty else { return .noSpeech }
        let next = results.removeFirst()
        if case .transcript(let t) = next { onStatus(t) }
        return next
    }

    func finishEarlyAndTranscribe() {}
    func stopListening() {}
}

@MainActor
private final class MockPlayer: DriveAudioPlayer {
    struct PlayRecord: Equatable {
        let label: String
        let audioMode: MockAudioSession.Mode
    }

    private let audioSession: MockAudioSession
    var isPlaying = false
    var position: Double = 0
    var failure: String? = nil
    var playedRecords: [PlayRecord] = []

    init(audioSession: MockAudioSession) {
        self.audioSession = audioSession
    }

    func playComparisonOption(itemId: String, groupId: String, label: String, startSeconds: Double) {
        playedRecords.append(PlayRecord(label: label, audioMode: audioSession.currentMode))
        isPlaying = true
        Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 15_000_000)
            self?.isPlaying = false
        }
    }

    func playStandaloneTrack(itemId: String, trackId: String, startSeconds: Double) {
        playedRecords.append(PlayRecord(label: trackId, audioMode: audioSession.currentMode))
        isPlaying = true
        Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 15_000_000)
            self?.isPlaying = false
        }
    }

    func stopPlayback() {
        isPlaying = false
    }
}

@MainActor
private final class MockProvider: DriveItemProvider {
    struct ResolutionRecord {
        let itemId: String
        let resolution: DriveItemResolution
    }

    private var batches: [[DriveItem]]
    var resolutions: [ResolutionRecord] = []
    var overlordMessages: [String] = []

    init(batches: [[DriveItem]]) {
        self.batches = batches
    }

    func fetchItems(scope: DriveModeScope) async throws -> [DriveItem] {
        if batches.count > 1 { return batches.removeFirst() }
        return batches.first ?? []
    }

    func resolve(item: DriveItem, resolution: DriveItemResolution) async throws {
        resolutions.append(ResolutionRecord(itemId: item.id, resolution: resolution))
    }

    func postMessageToOverlord(_ body: String) async throws {
        overlordMessages.append(body)
    }
}
