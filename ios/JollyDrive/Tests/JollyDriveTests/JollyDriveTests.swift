import Foundation
import XCTest
@testable import JollyDrive

final class JollyDriveTests: XCTestCase {

    // MARK: - Parser & Barge-In Echo Immunity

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
    }

    func testParserTextBriefCommandsAndBargeInEchoFilter() {
        XCTAssertEqual(DriveCommandParser.parse("skip", availableLabels: [], isBlindComparison: false, isTextBrief: true), .skip)
        XCTAssertEqual(DriveCommandParser.parse("next", availableLabels: [], isBlindComparison: false, isTextBrief: true), .skip)
        XCTAssertEqual(DriveCommandParser.parse("dismiss", availableLabels: [], isBlindComparison: false, isTextBrief: true), .dismiss)
        XCTAssertEqual(DriveCommandParser.parse("archive it", availableLabels: [], isBlindComparison: false, isTextBrief: true), .dismiss)
        XCTAssertEqual(DriveCommandParser.parse("repeat", availableLabels: [], isBlindComparison: false, isTextBrief: true), .replayAll)
        XCTAssertEqual(DriveCommandParser.parse("exit driving mode", availableLabels: [], isBlindComparison: false, isTextBrief: true), .stopDrivingMode)
        XCTAssertEqual(
            DriveCommandParser.parse("send the invoice to Harry today", availableLabels: [], isBlindComparison: false, isTextBrief: true),
            .feedback("send the invoice to Harry today")
        )

        let tts = "From Laurens invoice. Your invoice for the Hooge Zwaluwe concert is ready to review in Gmail drafts."
        // Acoustic echo of TTS must be ignored.
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "invoice for the Hooge Zwaluwe concert", spokenText: tts, isTextBrief: true),
            .ignore
        )
        // Explicit barge-in controls must fire immediately.
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "skip", spokenText: tts, isTextBrief: true),
            .instantControl(.skip)
        )
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "dismiss", spokenText: tts, isTextBrief: true),
            .instantControl(.dismiss)
        )
        // Genuine user reply must cut TTS immediately and keep listening.
        XCTAssertEqual(
            DriveCommandParser.evaluateBargeIn(partial: "send it right away", spokenText: tts, isTextBrief: true),
            .userSpeech
        )
    }

    func testJollyAttentionItemDecodingAndSpeechCleaning() throws {
        let json = """
        {
          "uid": "att-e6da4c880339",
          "kind": "question",
          "subject_key": "thread:7200:w-laurens-invoice-7412",
          "status": "open",
          "owner": "w-laurens-invoice-7412",
          "source_system": "jolly",
          "source_ref": "post:7423",
          "priority": "normal",
          "title": "2026-12-29 Snaren op Swaluw.pdf",
          "summary": "Check **invoice** at https://example.com/inv.pdf and `drafts`.",
          "created_at": "2026-12-29T17:26:57Z",
          "updated_at": "2026-12-29T17:26:57Z",
          "payload": {
            "post_id": 7423,
            "thread_id": 7200,
            "channel": "continuo-mix",
            "has_audio": false
          }
        }
        """
        let decoded = try JSONDecoder().decode(JollyAttentionItem.self, from: Data(json.utf8))
        XCTAssertEqual(decoded.boardPostId, 7423)
        let driveItem = decoded.asDriveItem()
        XCTAssertEqual(driveItem.id, "jolly:att-e6da4c880339")
        XCTAssertEqual(driveItem.title, "2026-12-29 Snaren op Swaluw")
        if case .textBrief(let sender, let channel, let body, _) = driveItem.kind {
            XCTAssertEqual(sender, "Laurens invoice")
            XCTAssertEqual(channel, "continuo-mix")
            XCTAssertFalse(body.contains("https://"))
            XCTAssertFalse(body.contains("**"))
            XCTAssertFalse(body.contains("`"))
        } else {
            XCTFail("Expected textBrief")
        }
    }

    // MARK: - Audio Quality Invariant (Hi-Fi A2DP for Music, Full-Duplex VoiceChat for Speech)

    @MainActor
    func testMusicClipsAlwaysPlayInHighFidelityPlaybackModeNeverHFP() async throws {
        let mixItem = makeBlindABItem(id: "review:67", title: "Dover Beach")
        let audio = MockAudioSession()
        let speech = MockSpeech()
        // First ask to replay A, then pick B with commentary.
        let recognizer = MockRecognizer(transcripts: ["play A", "B sounds better, less reverb"])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[mixItem], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .mixesOnly)

        await waitUntil { provider.resolutions.count == 1 && audio.events.last == .deactivateNotifyOthers }

        // Every single music clip (A, B, and replayed A) MUST have played in high-fidelity `.playback` mode!
        XCTAssertEqual(playback.playedRecords.map(\.label), ["A", "B", "A"])
        XCTAssertTrue(
            playback.playedRecords.allSatisfy { $0.audioMode == .highFidelityMusic },
            "Music clips must NEVER play in HFP voiceChat mode! Saw: \(playback.playedRecords)"
        )

        // Voice listening happened in full-duplex voice mode.
        XCTAssertTrue(audio.events.contains(.activateFullDuplexVoice))
        // Session cleanly deactivated at the end so podcasts resume.
        XCTAssertEqual(audio.events.last, .deactivateNotifyOthers)

        // Choice mapped back to real track title ("Mix after").
        if case .submit(let sub) = provider.resolutions.first?.resolution {
            XCTAssertEqual(sub.choice, "Mix after")
            XCTAssertTrue(sub.body.contains("B sounds better, less reverb"))
        } else {
            XCTFail("Expected submit resolution")
        }

        controller.stop()
    }

    // MARK: - Full-Duplex Barge-In on Jolly Text Items

    @MainActor
    func testJollyTextBriefSupportsMidTTSBargeInSkipAndDismissAndReply() async throws {
        let item1 = makeTextItem(id: "jolly:att-1", sender: "Laurens invoice", body: "Your invoice is ready in drafts.")
        let item2 = makeTextItem(id: "jolly:att-2", sender: "Travel", body: "Should I confirm the train ticket?")
        let item3 = makeTextItem(id: "jolly:att-3", sender: "Press", body: "Draft pitch is ready to review.")

        let audio = MockAudioSession()
        let speech = MockSpeech(holdSpeakUntilStoppedOrTicks: true)
        let recognizer = MockRecognizer(bargeInTranscripts: [
            "skip",
            "yes confirm the train ticket",
            "dismiss",
        ])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[item1, item2, item3], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .fullJolly)

        await waitUntil { provider.resolutions.count == 2 && audio.events.last == .deactivateNotifyOthers }

        // TTS was interrupted via barge-in (stopSpeaking called!).
        XCTAssertGreaterThanOrEqual(speech.stopCount, 3)

        // Item 1 was skipped (no resolution); Item 2 got Ben's verbatim reply; Item 3 was dismissed.
        XCTAssertEqual(provider.resolutions.map(\.itemId), ["jolly:att-2", "jolly:att-3"])
        if case .submit(let sub) = provider.resolutions[0].resolution {
            XCTAssertEqual(sub.body, "yes confirm the train ticket")
        } else {
            XCTFail("Expected submit for item 2")
        }
        if case .dismiss = provider.resolutions[1].resolution {
            // OK
        } else {
            XCTFail("Expected dismiss for item 3")
        }

        // Audio released cleanly back to podcasts after all three items finished.
        XCTAssertEqual(audio.events.last, .deactivateNotifyOthers)
        controller.stop()
    }

    @MainActor
    func testFullJollyProcessesBothJollyTextAndHighFidelityMixInOneSession() async throws {
        let mixItem = makeBlindABItem(id: "review:88", title: "Stirbt Mix", priorityRank: 0)
        let textItem = makeTextItem(id: "jolly:att-9", sender: "Bookkeeping", body: "Ready to file quarterly estimate?", priorityRank: 1)

        let audio = MockAudioSession()
        let speech = MockSpeech()
        let recognizer = MockRecognizer(transcripts: ["A", "yes file it"])
        let playback = MockPlayer(audioSession: audio)
        let provider = MockProvider(batches: [[textItem, mixItem], []])

        let controller = makeController(audio: audio, speech: speech, recognizer: recognizer, playback: playback, provider: provider)
        controller.start(scope: .fullJolly)

        await waitUntil { provider.resolutions.count == 2 && audio.events.last == .deactivateNotifyOthers }

        // Priority 0 mix played first in hi-fi playback, then priority 1 Jolly text read in full-duplex voice!
        XCTAssertEqual(provider.resolutions.map(\.itemId), ["review:88", "jolly:att-9"])
        XCTAssertTrue(playback.playedRecords.allSatisfy { $0.audioMode == .highFidelityMusic })
        XCTAssertEqual(audio.events.last, .deactivateNotifyOthers)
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
        cfg.managesIdleTimer = false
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

    private func makeTextItem(id: String, sender: String, body: String, priorityRank: Int = 1) -> DriveItem {
        DriveItem(
            id: id,
            revisionSignature: "v1",
            source: "jolly",
            title: sender,
            kind: .textBrief(sender: sender, channel: "agent-ops", body: body, choices: []),
            createdAt: "2026-12-29T10:01:00Z",
            priorityRank: priorityRank
        )
    }
}

@MainActor
private final class MockAudioSession: DriveAudioSessionControlling {
    enum Mode { case inactive, highFidelityMusic, fullDuplexVoice, keepalive }
    enum Event: Equatable {
        case activateHighFidelityMusic
        case activateFullDuplexVoice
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

    func activateForFullDuplexVoice() throws {
        currentMode = .fullDuplexVoice
        events.append(.activateFullDuplexVoice)
    }

    func deactivateAndNotifyOthers() {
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
}

@MainActor
private final class MockSpeech: DriveSpeechSynthesizing {
    var spoken: [String] = []
    var stopCount = 0
    private let holdLong: Bool
    private var cont: CheckedContinuation<Void, Never>?

    init(holdSpeakUntilStoppedOrTicks: Bool = false) {
        self.holdLong = holdSpeakUntilStoppedOrTicks
    }

    func speak(_ text: String) async {
        spoken.append(text)
        if holdLong && text.count > 25 {
            await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
                self.cont = c
                Task { @MainActor [weak self] in
                    try? await Task.sleep(nanoseconds: 250_000_000)
                    guard let self, let pending = self.cont else { return }
                    self.cont = nil
                    pending.resume()
                }
            }
        }
    }

    func stopSpeaking() {
        stopCount += 1
        let pending = cont
        cont = nil
        pending?.resume()
    }
}

@MainActor
private final class MockRecognizer: DriveSpeechRecognizing {
    var permission: DrivePermissionStatus = .granted
    private var transcripts: [String]
    private var bargeInTranscripts: [String]

    init(transcripts: [String] = [], bargeInTranscripts: [String] = []) {
        self.transcripts = transcripts
        self.bargeInTranscripts = bargeInTranscripts
    }

    func requestPermissions() async -> DrivePermissionStatus { permission }

    func listen(contextualStrings: [String], onPartial: @escaping @MainActor (String) -> Void) async -> String? {
        guard !transcripts.isEmpty else { return nil }
        let next = transcripts.removeFirst()
        onPartial(next)
        return next
    }

    func listenWithBargeIn(spokenText: String,
                           isTextBrief: Bool,
                           contextualStrings: [String],
                           onPartial: @escaping @MainActor (String) -> Void,
                           onBargeIn: @escaping @MainActor () -> Void) async -> String? {
        if !bargeInTranscripts.isEmpty {
            let next = bargeInTranscripts.removeFirst()
            try? await Task.sleep(nanoseconds: 20_000_000)
            onBargeIn()
            onPartial(next)
            return next
        }
        guard !transcripts.isEmpty else { return nil }
        let next = transcripts.removeFirst()
        onPartial(next)
        return next
    }

    func markSpeechFinished() {}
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
}
