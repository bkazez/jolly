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
        // Single filler token stays unrecognized, while natural spoken notes pass through as feedback.
        XCTAssertEqual(
            DriveCommandParser.parse("uh", availableLabels: ab, isBlindComparison: true),
            .unrecognized
        )
        XCTAssertEqual(
            DriveCommandParser.parse("well it sounds a bit bright", availableLabels: ab, isBlindComparison: true),
            .feedback("well it sounds a bit bright")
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

    // MARK: - Order #298: Interrupting Mid-TTS (Tap, Remote/CarPlay, Voice Barge-In, Rapid Double-Interrupt)

    @MainActor
    func testTapInterruptMidTTSCancelsImmediatelyAndJumpsStraightToListeningAcrossAllItemTypes() async throws {
        let brief = makeTextItem(id: "jolly:att-int-1", sender: "Overlord", body: "Long message that Ben interrupts immediately.")
        let audio = MockAudioSession()
        let speech = MockSpeech()
        speech.holdSpeakUntilStopped = true
        let recognizer = MockRecognizer(results: [.transcript("actually stop and check Dover Beach")])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[brief], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .fullJolly)

        await waitUntil { controller.isSpeaking && speech.activeSpeakCount == 1 }
        // Interrupt mid-TTS via screen tap / Interrupt button!
        controller.tapInterrupt()

        await waitUntil { provider.resolutions.count == 1 && audio.events.last == .deactivateNotifyOthers }

        XCTAssertGreaterThanOrEqual(speech.stopCount, 1)
        XCTAssertFalse(controller.isSpeaking)
        if case .submit(let sub) = provider.resolutions.first?.resolution {
            XCTAssertEqual(sub.body, "actually stop and check Dover Beach")
        } else {
            XCTFail("Expected interrupted brief to transition straight to Whisper reply submission")
        }
        XCTAssertTrue(provider.markedReadIds.contains("jolly:att-int-1"), "Resolved Jolly item must sync read state (#302)")
        controller.stop()
    }

    @MainActor
    func testRemoteCommandInterruptMidComparisonAndRapidDoubleInterruptNeverWedge() async throws {
        let mix = makeBlindABItem(id: "review:298", title: "Vlieland Trio")
        let audio = MockAudioSession()
        let speech = MockSpeech()
        speech.holdSpeakUntilStopped = true
        let recognizer = MockRecognizer(results: [.transcript("B sounds warmer")])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[mix], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .mixesOnly)

        await waitUntil { controller.isSpeaking }
        // Simulate rapid double press on steering-wheel / CarPlay Play-Pause button!
        controller.handleRemoteInterrupt()
        controller.handleRemoteInterrupt()

        await waitUntil { provider.resolutions.count == 1 && audio.events.last == .deactivateNotifyOthers }

        // Must have jumped straight to listening WITHOUT playing any clips or dropping the item!
        XCTAssertTrue(playback.playedRecords.isEmpty, "Interrupting intro must jump straight to listening without playing clips")
        if case .submit(let sub) = provider.resolutions.first?.resolution {
            XCTAssertEqual(sub.choice, "Mix after")
        } else {
            XCTFail("Expected blind B pick after remote interrupt")
        }
        XCTAssertEqual(audio.events.last, .deactivateNotifyOthers, "Background podcast handoff must remain intact")
        controller.stop()
    }

    @MainActor
    func testForegroundVoiceBargeInPassesSeedSamplesToWhisperWithoutClipping() async throws {
        let brief = makeTextItem(id: "jolly:att-barge", sender: "Overlord", body: "Here is a long status report.")
        let audio = MockAudioSession()
        let speech = MockSpeech()
        let fakePreRoll: [Int16] = [1111, 2222, 3333, 4444]
        speech.nextBargeInSeedSamples = fakePreRoll
        let recognizer = MockRecognizer(results: [.transcript("hold on let's pause that")])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[brief], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .fullJolly)

        await waitUntil { provider.resolutions.count == 1 && audio.events.last == .deactivateNotifyOthers }

        XCTAssertEqual(speech.lastEnableBargeIn, true, "Foreground TTS must enable hardware-AEC voice barge-in")
        XCTAssertEqual(recognizer.receivedSeedSamples.first, fakePreRoll, "Barge-in pre-roll samples must seed Whisper capture")
        XCTAssertTrue(audio.events.contains(.activateForegroundSpeechBargeIn))
        controller.stop()
    }

    func testBargeInDetectorIgnoresStartupAndNoiseTriggersOnSustainedSpeechWithPreRoll() {
        let detector = BargeInDetector(startupBlankingSeconds: 0.20, sustainedSpeechSeconds: 0.24, loudSpeechSeconds: 0.14, preRollSeconds: 0.50)
        let chunkLen = 1600 // 0.1s at 16 kHz
        func sineChunk(freqHz: Double, amp: Double) -> [Int16] {
            (0..<chunkLen).map { i in
                Int16((sin(2.0 * Double.pi * freqHz * Double(i) / 16000.0) * amp * 32767.0).rounded())
            }
        }
        let quiet = [Int16](repeating: 40, count: chunkLen)      // ~-58 dBFS cabin floor
        let loud = sineChunk(freqHz: 750.0, amp: 0.45)           // ~-10 dBFS human speech
        let rumble = sineChunk(freqHz: 80.0, amp: 0.25)          // loud sub-300 Hz road/engine rumble

        // Startup blanking ignores even loud transient during first 0.20s
        XCTAssertNil(detector.process(samples: loud))
        // Quiet cabin floor and loud 80 Hz car rumble must NEVER trigger voice barge-in
        for _ in 0..<4 {
            XCTAssertNil(detector.process(samples: quiet))
            XCTAssertNil(detector.process(samples: rumble))
        }
        // Single short 0.1s click/cough must NOT trigger
        XCTAssertNil(detector.process(samples: sineChunk(freqHz: 900.0, amp: 0.10)))
        XCTAssertNil(detector.process(samples: quiet))

        // Sustained conversational speech in 300-3400 Hz speech band triggers cleanly and returns pre-roll!
        let speechChunk = sineChunk(freqHz: 750.0, amp: 0.08)    // ~-25 dBFS RMS in speech band
        XCTAssertNil(detector.process(samples: speechChunk))
        XCTAssertNil(detector.process(samples: speechChunk))
        let seed = detector.process(samples: speechChunk)
        XCTAssertNotNil(seed, "Sustained human voice past blanking must trigger barge-in")
        let peak = seed?.map { abs(Int($0)) }.max() ?? 0
        XCTAssertGreaterThan(peak, 1500, "Returned pre-roll must preserve opening speech words")
    }

    // MARK: - Order #303: Bimodal Escalating Silence Countdown Chimes & VAD Self-Trigger Guard

    func testSilenceCountdownChimesEscalateAfterGraceAndNeverTriggerVADOrPolluteBuffer() {
        var finalOutcome: VADCaptureOutcome?
        var emittedChimes: [(step: Int, gainDb: Double)] = []
        var cancelCount = 0
        let chimeCfg = SilenceCountdownChimeConfig(
            graceSeconds: 1.3,
            intervalSeconds: 0.85,
            gainDbSteps: [-30.0, -24.0, -18.0],
            gateDurationSeconds: 0.22
        )
        let state = VADCaptureState(
            initialTimeoutSeconds: 10.0,
            trailingSilenceSeconds: 3.8,
            maxDurationSeconds: 20.0,
            countdownChimeConfig: chimeCfg,
            onStatus: { _ in },
            onCountdownChime: { step, gainDb in emittedChimes.append((step, gainDb)) },
            onCancelCountdownChime: { cancelCount += 1 },
            onFinish: { outcome in finalOutcome = outcome }
        )

        let chunkLen = 1600 // 0.1s at 16 kHz
        let quiet = [Int16](repeating: 40, count: chunkLen)
        let speech = [Int16](repeating: 8000, count: chunkLen)
        // Simulated acoustic bleed from our own chime playback during the gate window!
        let chimeAcousticBleed = [Int16](repeating: 14000, count: chunkLen)

        // 0.3s calibration + 0.5s speech
        for _ in 0..<3 { state.process(samples: quiet) }
        for _ in 0..<5 { state.process(samples: speech) }

        // Negative control 1: brief 1.0s mid-sentence pause (< 1.3s grace) emits 0 chimes!
        for _ in 0..<10 { state.process(samples: quiet) }
        XCTAssertTrue(emittedChimes.isEmpty, "Brief mid-sentence pause under grace window must emit 0 chimes")

        // Resume speech + pause past first chime (1.5s), then resume speaking -> must cancel & reset!
        for _ in 0..<3 { state.process(samples: speech) }
        for _ in 0..<15 { state.process(samples: quiet) }
        XCTAssertEqual(emittedChimes.count, 1, "Pause past grace must emit first tiny ding")
        XCTAssertEqual(emittedChimes[0].step, 0)

        // Negative control 2: resuming speech after first ding cancels chime & resets escalation to step 0!
        for _ in 0..<4 { state.process(samples: speech) }
        XCTAssertEqual(cancelCount, 1, "Resuming speech must cancel active countdown chime")
        emittedChimes.removeAll()

        // Now go silent until commit (3.8s), injecting loud chime bleed right after each chime fires!
        var lastCount = 0
        for _ in 0..<40 {
            if finalOutcome != nil { break }
            let justFired = emittedChimes.count > lastCount
            lastCount = emittedChimes.count
            // Feed loud acoustic bleed immediately after chime trigger -> gate MUST mute & ignore it!
            state.process(samples: justFired ? chimeAcousticBleed : quiet)
        }

        guard case .captured(let pcm) = finalOutcome else {
            return XCTFail("Chime playback must NEVER reset silence timer; expected .captured, got \(String(describing: finalOutcome))")
        }
        XCTAssertEqual(emittedChimes.map(\.step), [0, 1, 2], "Must emit all 3 escalating countdown steps")
        XCTAssertEqual(emittedChimes.map(\.gainDb), [-30.0, -24.0, -18.0], "Gain steps must strictly increase")
        // Verify chime acoustic bleed (14000) NEVER entered the Whisper PCM buffer!
        XCTAssertFalse(pcm.contains(14000), "Chime bleed must NEVER pollute the captured Whisper PCM buffer")

        // Verify synthesized countdown WAVs have strictly increasing peak amplitude across steps!
        func wavPeak(_ wav: Data) -> Int {
            guard wav.count > 44 else { return 0 }
            var best = 0
            wav.dropFirst(44).withUnsafeBytes { raw in
                let buf = raw.bindMemory(to: Int16.self)
                for s in buf {
                    let a = abs(Int(s))
                    if a > best { best = a }
                }
            }
            return best
        }
        let peaks = chimeCfg.gainDbSteps.map { wavPeak(DriveChimeSynthesizer.countdownDingWav(gainDb: $0)) }
        XCTAssertGreaterThan(peaks[0], 0)
        XCTAssertGreaterThan(peaks[1], peaks[0], "Step 1 chime must be louder than step 0")
        XCTAssertGreaterThan(peaks[2], peaks[1], "Step 2 chime must be louder than step 1")
    }

    // MARK: - Order #303 (#8132): Start-Listening Ding, Road-Noise-Aware Speech-Band VAD, & Fast On-Device Commands

    func testStartListeningDingIsDistinctFromCountdownAndGatedOutOfWhisperAndVAD() {
        let startWav = DriveChimeSynthesizer.wav(for: .listenStart)
        let countdownWav = DriveChimeSynthesizer.countdownDingWav(gainDb: -24.0)
        XCTAssertGreaterThan(startWav.count, 44)
        XCTAssertNotEqual(startWav, countdownWav, "Start-listening ding must have distinct pitch/character from countdown ding (#8132)")

        var finalOutcome: VADCaptureOutcome?
        let state = VADCaptureState(
            initialTimeoutSeconds: 1.0,
            trailingSilenceSeconds: 3.8,
            maxDurationSeconds: 10.0,
            initialGateSeconds: 0.22,
            onStatus: { _ in },
            onFinish: { finalOutcome = $0 }
        )

        let chunkLen = 1600 // 0.1s at 16 kHz
        let dingBleed = [Int16](repeating: 15000, count: chunkLen)
        let quiet = [Int16](repeating: 40, count: chunkLen)

        // Loud start-listening ding during the first 0.22s gate MUST NOT trip speech-started VAD!
        state.process(samples: dingBleed)
        state.process(samples: dingBleed)
        for _ in 0..<10 {
            if finalOutcome != nil { break }
            state.process(samples: quiet)
        }
        XCTAssertEqual(finalOutcome, .noSpeech, "Start-listening ding inside initial gate must never falsely trigger VAD (#8132)")
    }

    func testRoadNoiseAwareSpeechBandVADIgnoresLowFreqRumbleAndHoldsOnSoftVocalization() {
        var finalOutcome: VADCaptureOutcome?
        var emittedChimes: [Int] = []
        var cancelCount = 0
        let chimeCfg = SilenceCountdownChimeConfig(
            graceSeconds: 1.2,
            intervalSeconds: 0.8,
            gainDbSteps: [-30.0, -24.0, -18.0],
            gateDurationSeconds: 0.20,
            postFinalChimeCommitSeconds: 0.65
        )
        let state = VADCaptureState(
            initialTimeoutSeconds: 10.0,
            trailingSilenceSeconds: 3.8,
            maxDurationSeconds: 20.0,
            countdownChimeConfig: chimeCfg,
            onStatus: { _ in },
            onCountdownChime: { step, _ in emittedChimes.append(step) },
            onCancelCountdownChime: { cancelCount += 1 },
            onFinish: { finalOutcome = $0 }
        )

        func makeSine(freqHz: Double, amp: Double, count: Int, phaseStart: Int) -> [Int16] {
            var out = [Int16](repeating: 0, count: count)
            for i in 0..<count {
                let t = Double(phaseStart + i) / 16000.0
                out[i] = Int16((sin(2.0 * Double.pi * freqHz * t) * amp * 32767.0).rounded())
            }
            return out
        }

        let chunkLen = 1600 // 0.1s at 16 kHz
        var sampleIdx = 0
        func feed(freqHz: Double, amp: Double, chunks: Int) {
            for _ in 0..<chunks {
                if finalOutcome != nil { return }
                let buf = makeSine(freqHz: freqHz, amp: amp, count: chunkLen, phaseStart: sampleIdx)
                sampleIdx += chunkLen
                state.process(samples: buf)
            }
        }

        // 1. Calibration + steady loud 85 Hz car/road rumble (-14 dBFS wideband) -> MUST NOT trigger speech!
        feed(freqHz: 85.0, amp: 0.20, chunks: 6)
        XCTAssertNil(finalOutcome)

        // 2. Normal 900 Hz human voice (-16 dBFS in speech band) starts speech cleanly.
        feed(freqHz: 900.0, amp: 0.16, chunks: 5)
        XCTAssertNil(finalOutcome)

        // 3. Pause in loud 85 Hz road rumble past first countdown chime (1.4s):
        //    road rumble MUST NOT keep the mic open — countdown chime 0 MUST fire!
        feed(freqHz: 85.0, amp: 0.20, chunks: 14)
        XCTAssertEqual(emittedChimes, [0], "Low-frequency road rumble must not block countdown chime (#8132)")

        // 4. Soft human vocalization ("um", 600 Hz at -38 dBFS, well above road-band floor) MUST cancel chime & reset!
        feed(freqHz: 600.0, amp: 0.015, chunks: 3)
        XCTAssertEqual(cancelCount, 1, "Soft human vocalization ('um') must reset countdown and keep waiting (#8132)")
        emittedChimes.removeAll()

        // 5. Return to steady 85 Hz road rumble -> all 3 chimes escalate and commit promptly after final ding!
        feed(freqHz: 85.0, amp: 0.20, chunks: 40)
        guard case .captured = finalOutcome else {
            return XCTFail("Steady road noise must NEVER keep mic open forever; expected .captured, got \(String(describing: finalOutcome))")
        }
        XCTAssertEqual(emittedChimes, [0, 1, 2], "Should emit escalating chimes and commit promptly after final ding")
    }

    func testFastCommandMatcherMatchesUnambiguousShortCommandsAndRejectsFullSentences() {
        let ab = ["A", "B"]
        // Positive controls: short unambiguous commands match immediately (<400ms fast-path)
        XCTAssertEqual(FastCommandMatcher.matchUnambiguousCommand("skip", availableLabels: ab, isBlindComparison: true), "skip")
        XCTAssertEqual(FastCommandMatcher.matchUnambiguousCommand("Next.", availableLabels: ab, isBlindComparison: false, isTextBrief: true), "next")
        XCTAssertEqual(FastCommandMatcher.matchUnambiguousCommand("repeat", availableLabels: ab, isBlindComparison: false, isTextBrief: true), "repeat")
        XCTAssertEqual(FastCommandMatcher.matchUnambiguousCommand("replay", availableLabels: ab, isBlindComparison: true), "replay")
        XCTAssertEqual(FastCommandMatcher.matchUnambiguousCommand("stop", availableLabels: ab, isBlindComparison: false, isTextBrief: true), "stop")
        XCTAssertEqual(FastCommandMatcher.matchUnambiguousCommand("pause", availableLabels: ab, isBlindComparison: false, isTextBrief: true), "pause")
        XCTAssertEqual(FastCommandMatcher.matchUnambiguousCommand("cancel", availableLabels: ab, isBlindComparison: false, isTextBrief: true), "cancel")
        XCTAssertEqual(FastCommandMatcher.matchUnambiguousCommand("prefer A", availableLabels: ab, isBlindComparison: true), "prefer A")
        XCTAssertEqual(FastCommandMatcher.matchUnambiguousCommand("prefer B", availableLabels: ab, isBlindComparison: true), "prefer B")
        XCTAssertEqual(FastCommandMatcher.matchUnambiguousCommand("A", availableLabels: ab, isBlindComparison: true), "A")
        XCTAssertEqual(FastCommandMatcher.matchUnambiguousCommand("B", availableLabels: ab, isBlindComparison: true), "B")

        // Negative controls: mid-sentence replies MUST return nil so full Whisper transcribes them!
        XCTAssertNil(FastCommandMatcher.matchUnambiguousCommand("skip the intro and make it warmer", availableLabels: ab, isBlindComparison: true))
        XCTAssertNil(FastCommandMatcher.matchUnambiguousCommand("prefer A because the room sounds natural", availableLabels: ab, isBlindComparison: true))
        XCTAssertNil(FastCommandMatcher.matchUnambiguousCommand("a little too bright on the voice", availableLabels: ab, isBlindComparison: true))
        XCTAssertNil(FastCommandMatcher.matchUnambiguousCommand("A", availableLabels: [], isBlindComparison: false, isTextBrief: true))
        XCTAssertNil(FastCommandMatcher.matchUnambiguousCommand("next time use less reverb", availableLabels: ab, isBlindComparison: false, isTextBrief: true))

        // Verify VADCaptureState fast-command completion immediately yields .fastCommand
        var outcome: VADCaptureOutcome?
        let state = VADCaptureState(initialTimeoutSeconds: 10, trailingSilenceSeconds: 3.8, maxDurationSeconds: 20, onStatus: { _ in }, onFinish: { outcome = $0 })
        state.completeWithFastCommand("skip")
        XCTAssertEqual(outcome, .fastCommand("skip"))
    }

    // MARK: - Order #326 (#8428): Whisper-Tolerant VAD, Gain Normalization, Parser & No-Scold

    func testWhisperSpeechTriggersVADCapturesAndNormalizesWhileSilenceAndRumbleStayRejected() {
        // 1. Positive control: whispered fricative/high-band voice at -54 dBFS (4200 Hz, above old 3400 Hz cutoff!)
        var whisperOutcome: VADCaptureOutcome?
        let whisperVAD = VADCaptureState(
            initialTimeoutSeconds: 5.0,
            trailingSilenceSeconds: 1.0,
            maxDurationSeconds: 10.0,
            onStatus: { _ in },
            onFinish: { whisperOutcome = $0 }
        )

        func makeSine(freqHz: Double, amp: Double, count: Int, phaseStart: Int) -> [Int16] {
            var out = [Int16](repeating: 0, count: count)
            for i in 0..<count {
                let t = Double(phaseStart + i) / 16000.0
                out[i] = Int16((sin(2.0 * Double.pi * freqHz * t) * amp * 32767.0).rounded())
            }
            return out
        }

        // Quiet room calibration (-72 dBFS noise floor) for 0.3s
        var idx = 0
        for _ in 0..<3 {
            whisperVAD.process(samples: makeSine(freqHz: 1000.0, amp: 0.00025, count: 1600, phaseStart: idx))
            idx += 1600
        }
        // Whisper at -54 dBFS peak (~0.002 amp) at 4200 Hz for 0.5s
        for _ in 0..<5 {
            whisperVAD.process(samples: makeSine(freqHz: 4200.0, amp: 0.0022, count: 1600, phaseStart: idx))
            idx += 1600
        }
        // Trailing quiet room for 1.2s -> commits
        for _ in 0..<12 {
            if whisperOutcome != nil { break }
            whisperVAD.process(samples: makeSine(freqHz: 1000.0, amp: 0.00025, count: 1600, phaseStart: idx))
            idx += 1600
        }
        guard case .captured(let rawWhisper) = whisperOutcome else {
            return XCTFail("Whisper at -54 dBFS (4200 Hz) must trigger VAD and capture, got \(String(describing: whisperOutcome))")
        }
        XCTAssertFalse(rawWhisper.isEmpty)

        // Normalize for Whisper: -54 dBFS whisper must be boosted cleanly to ~-12 to -6 dBFS without clipping!
        let boosted = DriveWAVEncoder.normalizeForWhisper(rawWhisper)
        let rawPeak = rawWhisper.map { abs(Int32($0)) }.max() ?? 0
        let boostedPeak = boosted.map { abs(Int32($0)) }.max() ?? 0
        let boostedPeakDb = 20.0 * log10(Double(max(1, boostedPeak)) / 32768.0)
        XCTAssertGreaterThan(boostedPeak, rawPeak * 10, "Whisper clip must be amplified strongly for Whisper")
        XCTAssertGreaterThan(boostedPeakDb, -15.0, "Normalized whisper should arrive clearly audible at Whisper")
        XCTAssertLessThanOrEqual(boostedPeak, 32767)

        // 2. Faint whisper fallback (-64 dBFS below onset) still captured on initial timeout instead of .noSpeech
        var faintOutcome: VADCaptureOutcome?
        let faintVAD = VADCaptureState(
            initialTimeoutSeconds: 1.0,
            trailingSilenceSeconds: 1.0,
            maxDurationSeconds: 10.0,
            onStatus: { _ in },
            onFinish: { faintOutcome = $0 }
        )
        faintVAD.process(samples: [Int16](repeating: 0, count: 3200)) // 0.2s digital silence calibrates floor to -74 dBFS
        for i in 0..<9 {
            if faintOutcome != nil { break }
            faintVAD.process(samples: makeSine(freqHz: 2800.0, amp: 0.0009, count: 1600, phaseStart: i * 1600))
        }
        guard case .captured(let faintSamples) = faintOutcome else {
            return XCTFail("Faint -64 dBFS whisper must fall back to .captured on timeout, got \(String(describing: faintOutcome))")
        }
        XCTAssertFalse(faintSamples.isEmpty)

        // 3. Negative control: pure -78 dBFS digital silence still returns .noSpeech
        var silenceOutcome: VADCaptureOutcome?
        let silenceVAD = VADCaptureState(
            initialTimeoutSeconds: 1.0,
            trailingSilenceSeconds: 1.0,
            maxDurationSeconds: 10.0,
            onStatus: { _ in },
            onFinish: { silenceOutcome = $0 }
        )
        for _ in 0..<12 {
            if silenceOutcome != nil { break }
            silenceVAD.process(samples: [Int16](repeating: 0, count: 1600))
        }
        XCTAssertEqual(silenceOutcome, .noSpeech, "True silence must still return .noSpeech")
    }

    func testParserFeedbackOnlyModeAndNeverRejectsNaturalWhisperedFeedback() {
        // feedbackOnly = true routes literally any non-empty utterance verbatim as .feedback
        XCTAssertEqual(
            DriveCommandParser.parse("skip the intro fade", availableLabels: ["A", "B"], isBlindComparison: true, feedbackOnly: true),
            .feedback("skip the intro fade")
        )
        XCTAssertEqual(
            DriveCommandParser.parse("skip", availableLabels: ["A", "B"], isBlindComparison: true, feedbackOnly: true),
            .feedback("skip")
        )
        XCTAssertEqual(
            DriveCommandParser.parse("um", availableLabels: [], isBlindComparison: false, feedbackOnly: true),
            .feedback("um")
        )
        XCTAssertEqual(
            DriveCommandParser.parse("   ", availableLabels: [], isBlindComparison: false, feedbackOnly: true),
            .unrecognized
        )
        // Normal mode: multi-word soft phrases with fillers are preserved as feedback
        XCTAssertEqual(
            DriveCommandParser.parse("well like the voice is a bit bright", availableLabels: [], isBlindComparison: false),
            .feedback("well like the voice is a bit bright")
        )
    }

    @MainActor
    func testNoScoldingPromptsOnNoSpeechOrUnrecognized() async throws {
        let item = makeSingleAudioItem(id: "rv-noscold", title: "Brahms Lieder")
        let audio = MockAudioSession()
        let speech = MockSpeech()
        let player = MockPlayer(audioSession: audio)
        let recognizer = MockRecognizer(results: [.noSpeech, .transcript("um"), .transcript("voice sits nicely")])
        let provider = MockProvider(batches: [[item], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: player, provider: provider)
        controller.start(scope: .mixesOnly)
        await waitUntil { provider.resolutions.count == 1 }
        controller.stop()

        let joined = speech.spoken.joined(separator: " | ").lowercased()
        XCTAssertFalse(joined.contains("didn't catch"), "Must never scold with 'I didn't catch that': \(joined)")
        XCTAssertFalse(joined.contains("say approved"), "Must never scold with 'Say approved...': \(joined)")
        XCTAssertFalse(joined.contains("give feedback"), "Must never say 'give feedback': \(joined)")
    }

    // MARK: - Order #298 (#8142): Turn-by-Turn Navigation Interruption Pauses & Resumes TTS Cleanly

    @MainActor
    func testNavigationInterruptionMidTTSPausesWithoutDroppingAndResumesToCompletion() async throws {
        let brief = makeTextItem(id: "jolly:att-nav-8142", sender: "Overlord", body: "First sentence of update. Second sentence after turn.")
        let audio = MockAudioSession()
        let speech = MockSpeech()
        speech.holdSpeakUntilStopped = true
        let recognizer = MockRecognizer(results: [.transcript("sounds good")])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[brief], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .fullJolly)

        await waitUntil { controller.isSpeaking && speech.activeSpeakCount == 1 }

        // Turn-by-turn navigation voice begins mid-TTS -> MUST pause WITHOUT cancelling, advancing, or dropping item!
        controller.handleAudioInterruptionBegan()
        try? await Task.sleep(nanoseconds: 60_000_000)

        XCTAssertEqual(speech.interruptionBeganCount, 1)
        XCTAssertTrue(controller.isSpeaking, "Nav interruption must pause TTS without cancelling or advancing queue (#8142)")
        XCTAssertEqual(provider.resolutions.count, 0)
        XCTAssertEqual(controller.state.activeItemTitle, "Overlord")

        // Turn-by-turn navigation voice ends (even with shouldResume: false, as Maps/Waze often omits it!) -> resumes to completion!
        controller.handleAudioInterruptionEnded(shouldResume: false)

        await waitUntil { provider.resolutions.count == 1 && audio.events.last == .deactivateNotifyOthers }

        XCTAssertEqual(speech.interruptionEndedCount, 1)
        if case .submit(let sub) = provider.resolutions.first?.resolution {
            XCTAssertEqual(sub.body, "sounds good")
        } else {
            XCTFail("Expected item to complete speech and accept reply after navigation interruption ended (#8142)")
        }
        controller.stop()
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
    enum Mode { case inactive, highFidelityMusic, foregroundSpeechBargeIn, voiceCapture, keepalive }
    enum Event: Equatable {
        case activateHighFidelityMusic
        case activateForegroundSpeechBargeIn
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

    func activateForForegroundSpeechWithBargeIn() throws {
        currentMode = .foregroundSpeechBargeIn
        events.append(.activateForegroundSpeechBargeIn)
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
    var holdSpeakUntilStopped = false
    var activeSpeakCount = 0
    var lastEnableBargeIn: Bool? = nil
    var nextBargeInSeedSamples: [Int16]? = nil
    var interruptionBeganCount = 0
    var interruptionEndedCount = 0
    var isPausedForInterruption = false
    private var heldCont: CheckedContinuation<DriveSpeechOutcome, Never>?

    @discardableResult
    func speak(_ text: String) async -> Bool {
        let outcome = await speakWithBargeIn(text, enableBargeIn: false)
        return outcome == .completed
    }

    @discardableResult
    func speakWithBargeIn(_ text: String, enableBargeIn: Bool) async -> DriveSpeechOutcome {
        spoken.append(text)
        lastEnableBargeIn = enableBargeIn
        if failNextSpeakCount > 0 {
            failNextSpeakCount -= 1
            return .blocked
        }
        if enableBargeIn, let seed = nextBargeInSeedSamples {
            nextBargeInSeedSamples = nil
            return .interrupted(seedSamples: seed)
        }
        if holdSpeakUntilStopped {
            activeSpeakCount += 1
            return await withCheckedContinuation { cont in
                self.heldCont = cont
            }
        }
        return .completed
    }

    func playSoftChime(_ kind: DriveChimeKind) async {
        chimes.append(kind)
    }

    func stopSpeaking() {
        stopCount += 1
        isPausedForInterruption = false
        if let cont = heldCont {
            heldCont = nil
            activeSpeakCount = max(0, activeSpeakCount - 1)
            cont.resume(returning: .cancelled)
        }
    }

    func handleAudioInterruptionBegan() {
        interruptionBeganCount += 1
        isPausedForInterruption = true
    }

    func handleAudioInterruptionEnded(shouldResume: Bool) {
        interruptionEndedCount += 1
        guard isPausedForInterruption else { return }
        isPausedForInterruption = false
        if let cont = heldCont {
            heldCont = nil
            activeSpeakCount = max(0, activeSpeakCount - 1)
            cont.resume(returning: .completed)
        }
    }
}

@MainActor
private final class MockRecognizer: DriveSpeechRecognizing {
    var permission: DrivePermissionStatus = .granted
    private var results: [DriveListenResult]
    var receivedSeedSamples: [[Int16]] = []

    init(results: [DriveListenResult] = []) {
        self.results = results
    }

    func requestPermissions() async -> DrivePermissionStatus { permission }

    func listen(initialTimeoutSeconds: Double,
                trailingSilenceSeconds: Double,
                maxDurationSeconds: Double,
                onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult {
        await listen(
            initialTimeoutSeconds: initialTimeoutSeconds,
            trailingSilenceSeconds: trailingSilenceSeconds,
            maxDurationSeconds: maxDurationSeconds,
            seedSamples: [],
            onStatus: onStatus
        )
    }

    func listen(initialTimeoutSeconds: Double,
                trailingSilenceSeconds: Double,
                maxDurationSeconds: Double,
                seedSamples: [Int16],
                onStatus: @escaping @MainActor (String) -> Void) async -> DriveListenResult {
        receivedSeedSamples.append(seedSamples)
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
    var markedReadIds: [String] = []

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

    func markRead(item: DriveItem) async {
        markedReadIds.append(item.id)
    }
}
