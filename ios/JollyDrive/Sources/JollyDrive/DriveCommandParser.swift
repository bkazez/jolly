import Foundation

/// Spoken command parsed from a listener's utterance during Driving Mode.
public enum DriveCommand: Equatable, Sendable {
    case pick(label: String, feedback: String?)
    case noPreference(feedback: String?)
    case approve(feedback: String?)
    case feedback(String)
    case replayAll
    case replayOption(String)
    case skip
    case dismiss
    case stopDrivingMode
    case unrecognized
}

/// Deterministic spoken-intent parser, blind-choice mapper, and full-duplex
/// barge-in echo filter for `JollyDrive`.
public enum DriveCommandParser {

    public static func parse(_ rawTranscript: String,
                             availableLabels: [String],
                             isBlindComparison: Bool,
                             isTextBrief: Bool = false) -> DriveCommand {
        let trimmed = rawTranscript.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return .unrecognized }

        let normalized = normalize(trimmed)
        let tokens = normalized.split(separator: " ").map(String.init)
        guard !tokens.isEmpty else { return .unrecognized }

        let fillers: Set<String> = ["um", "uh", "uhh", "hmm", "hm", "er", "ah", "like", "well"]
        if tokens.allSatisfy({ fillers.contains($0) }) {
            return .unrecognized
        }
        // Guard against a literal "give feedback" echo from an old prompt.
        if normalized == "give feedback" {
            return .unrecognized
        }

        // 1. Exit Driving Mode (highest safety priority while driving).
        if matchesStop(normalized: normalized, tokens: tokens) {
            return .stopDrivingMode
        }

        // 2. Dismiss / archive (for Jolly text items — clears from plate without replying).
        if isTextBrief && matchesDismiss(normalized: normalized, tokens: tokens) {
            return .dismiss
        }

        // 3. Skip / next (defers item for this session without modifying server state).
        if matchesSkip(normalized: normalized, tokens: tokens) {
            return .skip
        }

        // 4. Replay specific option ("play A", "replay B") or replay/repeat all.
        let upperLabels = availableLabels.map { $0.uppercased() }
        if !isTextBrief, let replayTarget = matchesReplayOption(normalized: normalized, tokens: tokens, labels: upperLabels) {
            return .replayOption(replayTarget)
        }
        if matchesReplayAll(normalized: normalized, tokens: tokens) {
            return .replayAll
        }

        // 5. Blind comparison choices (A/B/C/D, ordinals, or no preference).
        if isBlindComparison && !upperLabels.isEmpty {
            if matchesNoPreference(normalized: normalized, tokens: tokens) {
                let extra = hasExtraCommentary(tokens: tokens, stripping: ["neither", "no", "preference", "same", "both", "sound", "the", "tie", "cant", "tell", "equal", "either", "one"])
                return .noPreference(feedback: extra ? trimmed : nil)
            }
            if let picked = extractLabelChoice(normalized: normalized, tokens: tokens, labels: upperLabels) {
                let extra = isCommentaryBeyondBarePick(tokens: tokens)
                return .pick(label: picked, feedback: extra ? trimmed : nil)
            }
            return .feedback(trimmed)
        }

        // 6. Single-track audio or text brief approval vs freeform reply.
        if !isTextBrief && matchesApprove(normalized: normalized, tokens: tokens) {
            let extra = hasExtraCommentary(tokens: tokens, stripping: [
                "approved", "approve", "sounds", "sound", "looks", "look", "good", "great",
                "nice", "fine", "yes", "yeah", "yep", "ok", "okay", "ship", "it", "love",
                "perfect", "done", "pass", "passes", "works", "that", "this", "is", "really", "very"
            ])
            return .approve(feedback: extra ? trimmed : nil)
        }

        // For Jolly text briefs, bare "done" / "dismiss" already matched dismiss;
        // anything else (including "yes, send it", "approved", "looks good", etc.)
        // goes straight back as Ben's spoken reply so nothing is lost!
        return .feedback(trimmed)
    }

    /// Decide whether a live partial transcript heard while TTS is still speaking
    /// represents a genuine user barge-in (not acoustic bleed from TTS).
    ///
    /// Returns:
    /// - `.instantControl(DriveCommand)` for immediate barge-in controls (`skip`, `next`, `dismiss`, `stop`, `repeat`)
    /// - `.userSpeech` when Ben is dictating a reply (cut TTS immediately and keep listening until silence!)
    /// - `.ignore` when the partial is empty, filler, or likely TTS echo.
    public enum BargeInDecision: Equatable, Sendable {
        case ignore
        case instantControl(DriveCommand)
        case userSpeech
    }

    public static func evaluateBargeIn(partial: String,
                                       spokenText: String,
                                       isTextBrief: Bool,
                                       deliveredRatio: Double = 1.0,
                                       spokenDurationSeconds: Double = 2.0,
                                       utteranceDurationSeconds: Double = 1.0,
                                       isLoudSpeech: Bool = false) -> BargeInDecision {
        let trimmed = partial.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return .ignore }

        let normPartial = normalize(trimmed)
        let partialTokens = normPartial.split(separator: " ").map(String.init)
        guard !partialTokens.isEmpty else { return .ignore }

        // 1. Explicit control commands ("stop", "skip", "dismiss", "repeat").
        if partialTokens.count <= 4 {
            let cmd = parse(trimmed, availableLabels: [], isBlindComparison: false, isTextBrief: isTextBrief)
            switch cmd {
            case .stopDrivingMode:
                return .instantControl(cmd)
            case .skip, .dismiss, .replayAll:
                return .instantControl(cmd)
            default:
                break
            }
        }

        // 2. Check if this partial is just acoustic bleed of the TTS readout.
        if isLikelyEcho(partial: normPartial, spokenText: spokenText) {
            return .ignore
        }

        // 3. Conversational backchannels & brief reactions ("oh god", "yeah", "okay", < 0.6s bursts)
        //    must NEVER cut off TTS — keep talking (#8000).
        if isBackchannel(normalized: normPartial, tokens: partialTokens) && !isLoudSpeech && utteranceDurationSeconds < 0.8 {
            return .ignore
        }
        if utteranceDurationSeconds < 0.6 && !isLoudSpeech {
            return .ignore
        }

        // 4. Information-delivery gate (#8000): if TTS has barely started (before the listener
        //    could know what the message is about), ignore incidental vocalizations unless
        //    the listener speaks loudly or sustains turn-taking (>= 0.8s).
        let barelyStarted = deliveredRatio < 0.15 && spokenDurationSeconds < 1.2
        if barelyStarted && !isLoudSpeech && utteranceDurationSeconds < 0.8 {
            return .ignore
        }

        // 5. Loud or sustained turn-taking (>= 0.8s) yields the floor immediately.
        if isLoudSpeech || utteranceDurationSeconds >= 0.8 {
            let fillers: Set<String> = ["um", "uh", "uhh", "hmm", "hm", "er", "ah", "a", "the"]
            let substantive = partialTokens.filter { !fillers.contains($0) }
            if substantive.count >= 2 || isLoudSpeech {
                return .userSpeech
            }
            if let only = substantive.first, ["yes", "no", "wait", "hold", "reply", "approve", "approved"].contains(only) {
                return .userSpeech
            }
        }

        return .ignore
    }

    private static func isBackchannel(normalized: String, tokens: [String]) -> Bool {
        let exact: Set<String> = [
            "oh", "oh god", "oh my god", "oh no", "oh man", "oh boy", "oh wow",
            "yeah", "yep", "yes", "yup", "uh huh", "mhm", "mm", "hmm", "hm",
            "ok", "okay", "right", "sure", "cool", "nice", "wow", "whoa",
            "really", "interesting", "ah", "aha", "jeez", "geez", "ugh",
            "got it", "i see", "fair enough", "makes sense", "true"
        ]
        if exact.contains(normalized) { return true }
        return tokens.count <= 2 && tokens.allSatisfy { exact.contains($0) }
    }

    /// True if the partial transcript's words substantially overlap the TTS readout
    /// currently being spoken (self-echo bleed).
    public static func isLikelyEcho(partial: String, spokenText: String) -> Bool {
        let pTokens = normalize(partial).split(separator: " ").map(String.init)
        guard !pTokens.isEmpty else { return true }
        let sNorm = normalize(spokenText)
        guard !sNorm.isEmpty else { return false }

        if pTokens.count >= 2 && sNorm.contains(pTokens.joined(separator: " ")) {
            return true
        }
        let sSet = Set(sNorm.split(separator: " ").map(String.init))
        let overlap = pTokens.filter { sSet.contains($0) }.count
        return Double(overlap) / Double(pTokens.count) >= 0.65
    }

    /// Map a parsed `DriveCommand` back to a ready-to-submit `DriveSubmission`
    /// (mapping blind labels `"A"`/`"B"` back to the REAL track title).
    public static func buildSubmission(item: DriveItem,
                                       group: DriveComparisonGroup?,
                                       command: DriveCommand,
                                       rawTranscript: String) -> DriveSubmission? {
        let cleanTranscript = rawTranscript.trimmingCharacters(in: .whitespacesAndNewlines)

        switch command {
        case .pick(let label, let feedback):
            guard let group, let option = group.option(forLabel: label) else {
                guard !cleanTranscript.isEmpty else { return nil }
                return DriveSubmission(body: cleanTranscript, choice: nil, markDone: true, confirmationSpeech: "Sent your feedback.")
            }
            let tag = group.isGainMatched ? " [gain-matched]" : ""
            let prefix = "Blind test\(tag): preferred \(option.label) (\(option.track.title))"
            let body = (feedback?.isEmpty == false) ? "\(prefix) — \(feedback!)" : prefix
            return DriveSubmission(
                body: body,
                choice: option.track.title,
                markDone: true,
                confirmationSpeech: "Got it, sent Option \(option.label)."
            )

        case .noPreference(let feedback):
            let body = (feedback?.isEmpty == false) ? feedback! : "No preference"
            return DriveSubmission(
                body: body,
                choice: "No preference",
                markDone: true,
                confirmationSpeech: "Got it, sent no preference."
            )

        case .approve(let feedback):
            let choices: [String]
            switch item.kind {
            case .singleAudio(_, let c, _), .textBrief(_, _, _, let c, _): choices = c
            case .blindComparison: choices = []
            }
            let matchedChoice = choices.first { c in
                let lower = c.lowercased()
                return lower.contains("good") || lower.contains("approve") || lower.contains("yes")
            } ?? "Approved"
            let body = (feedback?.isEmpty == false) ? feedback! : matchedChoice
            return DriveSubmission(
                body: body,
                choice: matchedChoice,
                markDone: true,
                confirmationSpeech: "Got it, marked approved."
            )

        case .feedback(let text):
            let body = text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !body.isEmpty else { return nil }
            let confirm = item.isAudioItem ? "Sent your feedback." : "Sent your reply."
            return DriveSubmission(body: body, choice: nil, markDone: true, confirmationSpeech: confirm)

        case .replayAll, .replayOption, .skip, .dismiss, .stopDrivingMode, .unrecognized:
            return nil
        }
    }

    public static func buildMultiGroupSubmission(
        isGainMatched: Bool,
        picks: [(group: DriveComparisonGroup, label: String?, feedback: String?)]
    ) -> DriveSubmission? {
        guard !picks.isEmpty else { return nil }
        var parts: [String] = []
        var pickedTitles: [String] = []
        for entry in picks {
            let prefix = entry.group.title.isEmpty ? "Comparison \(entry.group.index + 1)" : entry.group.title
            if let label = entry.label, let option = entry.group.option(forLabel: label) {
                var piece = "\(prefix): \(label) (\(option.track.title))"
                if let fb = entry.feedback, !fb.isEmpty { piece += " — \(fb)" }
                parts.append(piece)
                pickedTitles.append(option.track.title)
            } else if let fb = entry.feedback, !fb.isEmpty {
                parts.append("\(prefix): \(fb)")
            }
        }
        guard !parts.isEmpty else { return nil }
        let tag = isGainMatched ? " [gain-matched]" : ""
        let body = "Blind test\(tag): " + parts.joined(separator: "; ")
        let choice = pickedTitles.count == 1 ? pickedTitles[0] : nil
        return DriveSubmission(body: body, choice: choice, markDone: true, confirmationSpeech: "Got it, sent all picks.")
    }

    /// True when passive always-listening wake mode catches common Whisper silence/noise hallucinations.
    public static func isLikelyWakeHallucination(_ raw: String) -> Bool {
        let norm = normalize(raw)
        guard !norm.isEmpty else { return true }
        let tokens = norm.split(separator: " ").map(String.init)
        let fillers: Set<String> = ["um", "uh", "uhh", "hmm", "hm", "er", "ah", "oh", "mm", "mhm", "you", "bye", "okay", "ok"]
        if tokens.allSatisfy({ fillers.contains($0) }) {
            return true
        }
        let hallucinations: Set<String> = [
            "thank you", "thanks", "thanks for watching", "thank you for watching",
            "thanks for listening", "thank you for listening",
            "please subscribe", "like and subscribe", "see you next time",
            "bye bye", "goodbye", "mbc", "subtitles by", "blank audio",
        ]
        if hallucinations.contains(norm) { return true }
        return false
    }

    // MARK: - Normalization & Matchers

    private static func normalize(_ text: String) -> String {
        let lower = text.lowercased()
            .replacingOccurrences(of: "’", with: "")
            .replacingOccurrences(of: "'", with: "")
        let cleaned = lower.unicodeScalars.map { scalar -> Character in
            CharacterSet.alphanumerics.contains(scalar) ? Character(scalar) : " "
        }
        return String(cleaned).split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }

    private static func matchesStop(normalized: String, tokens: [String]) -> Bool {
        let exact: Set<String> = [
            "stop", "pause", "exit", "quit", "cancel",
            "stop driving", "stop driving mode",
            "exit driving", "exit driving mode",
            "end driving", "end driving mode",
            "cancel driving", "cancel driving mode",
            "turn off driving mode", "leave driving mode", "close driving mode",
            "stop jolly", "exit jolly", "end jolly"
        ]
        if exact.contains(normalized) { return true }
        return normalized.contains("exit driving") || normalized.contains("end driving")
            || normalized.contains("stop driving") || normalized.contains("turn off driving")
    }

    private static func matchesDismiss(normalized: String, tokens: [String]) -> Bool {
        let exact: Set<String> = [
            "dismiss", "dismiss it", "dismiss this", "dismiss that",
            "archive", "archive it", "clear", "clear it", "ignore", "ignore it",
            "mark done", "done", "got it", "acknowledged", "close it", "delete", "delete it"
        ]
        if exact.contains(normalized) { return true }
        if tokens.first == "dismiss" && tokens.count <= 4 { return true }
        return false
    }

    private static func matchesSkip(normalized: String, tokens: [String]) -> Bool {
        let exact: Set<String> = [
            "skip", "skip it", "skip this", "skip this one", "skip mix",
            "later", "not now", "pass", "next", "next one", "next mix", "move on", "save for later"
        ]
        if exact.contains(normalized) { return true }
        if (tokens.first == "skip" || tokens.first == "next") && tokens.count <= 4 { return true }
        return false
    }

    private static func matchesReplayAll(normalized: String, tokens: [String]) -> Bool {
        let exact: Set<String> = [
            "replay", "again", "play again", "repeat", "repeat that", "repeat both", "replay both",
            "play both", "play both again", "listen again", "one more time",
            "hear it again", "hear both again", "start over", "play that again", "read again", "read that again"
        ]
        if exact.contains(normalized) { return true }
        if tokens.count <= 4 && (tokens.first == "replay" || tokens.first == "repeat") { return true }
        return false
    }

    private static func matchesReplayOption(normalized: String, tokens: [String], labels: [String]) -> String? {
        guard !labels.isEmpty else { return nil }
        let triggers: Set<String> = ["play", "replay", "hear", "repeat", "listen"]
        let hasTrailingAgain = tokens.last == "again" && tokens.count <= 4

        if let first = tokens.first, triggers.contains(first), tokens.count <= 5 {
            if let label = matchExplicitLabel(in: Array(tokens.dropFirst()), labels: labels, allowHomophones: true) {
                return label
            }
        }
        if hasTrailingAgain {
            if let label = matchExplicitLabel(in: Array(tokens.dropLast()), labels: labels, allowHomophones: true) {
                return label
            }
        }
        return nil
    }

    private static func matchesNoPreference(normalized: String, tokens: [String]) -> Bool {
        let phrases = [
            "no preference", "neither", "cant tell", "cannot tell",
            "both sound the same", "sound the same", "sounds the same",
            "same to me", "tie", "its a tie", "either one", "no difference", "identical"
        ]
        return phrases.contains { normalized.contains($0) }
    }

    private static func matchesApprove(normalized: String, tokens: [String]) -> Bool {
        if normalized.contains("not approved") || normalized.contains("not good") || normalized.contains("doesnt sound good") {
            return false
        }
        let prefixes = [
            "approved", "approve", "sounds good", "sound good", "looks good",
            "good", "great", "perfect", "ship it", "love it", "nice", "yes", "yeah", "yep", "ok", "okay"
        ]
        for p in prefixes {
            if normalized == p || normalized.hasPrefix(p + " ") { return true }
        }
        return normalized.contains("approved") || normalized.contains("sounds good") || normalized.contains("ship it")
    }

    private static func extractLabelChoice(normalized: String, tokens: [String], labels: [String]) -> String? {
        if tokens.count <= 3 {
            if let direct = matchExplicitLabel(in: tokens, labels: labels, allowHomophones: true) {
                return direct
            }
        }

        let selectors: Set<String> = [
            "option", "choice", "letter", "prefer", "pick", "choose",
            "like", "love", "take", "vote", "want", "definitely", "clearly", "probably"
        ]
        for i in tokens.indices {
            let word = tokens[i]
            if selectors.contains(word), i + 1 < tokens.count {
                let next = tokens[i + 1]
                if let label = tokenToLabel(next, labels: labels, allowHomophones: true) { return label }
                if (next == "the" || next == "option" || next == "number"), i + 2 < tokens.count,
                   let label = tokenToLabel(tokens[i + 2], labels: labels, allowHomophones: true) {
                    return label
                }
            }
            if word == "go", i + 2 < tokens.count, tokens[i + 1] == "with" {
                if let label = tokenToLabel(tokens[i + 2], labels: labels, allowHomophones: true) { return label }
                if (tokens[i + 2] == "option" || tokens[i + 2] == "the"), i + 3 < tokens.count,
                   let label = tokenToLabel(tokens[i + 3], labels: labels, allowHomophones: true) {
                    return label
                }
            }
        }

        if let first = tokens.first {
            if first == "a" {
                let second = tokens.count > 1 ? tokens[1] : ""
                let articleFollowers: Set<String> = [
                    "bit", "little", "lot", "touch", "hair", "tiny", "few", "more", "less",
                    "smidge", "tad", "too", "very", "pretty", "quite", "shade"
                ]
                if !articleFollowers.contains(second), labels.contains("A") {
                    let choiceVerbs: Set<String> = [
                        "is", "sounds", "sound", "was", "feels", "felt", "wins", "won", "for",
                        "by", "definitely", "clearly", "better", "warmer", "cleaner", "clearer", "more", "less", "has", "had"
                    ]
                    if tokens.count == 1 || choiceVerbs.contains(second) || tokens.count <= 3 {
                        return "A"
                    }
                }
            } else if let label = tokenToLabel(first, labels: labels, allowHomophones: false) {
                return label
            } else if let homophone = tokenToLabel(first, labels: labels, allowHomophones: true) {
                let second = tokens.count > 1 ? tokens[1] : ""
                let evalWords: Set<String> = ["is", "sounds", "sound", "was", "feels", "wins", "better", "warmer", "cleaner", "clearer", "by"]
                if evalWords.contains(second) {
                    return homophone
                }
            }
        }

        for i in tokens.indices {
            if let ordinalLabel = ordinalToLabel(tokens[i], labels: labels) {
                let prev = i > 0 ? tokens[i - 1] : ""
                let next = i + 1 < tokens.count ? tokens[i + 1] : ""
                if next == "one" || next == "option" || next == "mix" || next == "version"
                    || next == "is" || next == "sounds" || next == "was"
                    || prev == "the" || tokens.count <= 3 {
                    return ordinalLabel
                }
            }
        }

        return nil
    }

    private static func matchExplicitLabel(in tokens: [String], labels: [String], allowHomophones: Bool) -> String? {
        let stripped = tokens.filter { !["the", "option", "letter", "choice", "number", "one", "mix", "version"].contains($0) }
        guard stripped.count == 1, let only = stripped.first else { return nil }
        return tokenToLabel(only, labels: labels, allowHomophones: allowHomophones)
    }

    private static func tokenToLabel(_ token: String, labels: [String], allowHomophones: Bool) -> String? {
        let upper = token.uppercased()
        if labels.contains(upper) { return upper }
        if let ord = ordinalToLabel(token, labels: labels) { return ord }
        if allowHomophones {
            switch token {
            case "ay", "eh", "aye": return labels.contains("A") ? "A" : nil
            case "be", "bee": return labels.contains("B") ? "B" : nil
            case "see", "sea": return labels.contains("C") ? "C" : nil
            case "dee": return labels.contains("D") ? "D" : nil
            default: break
            }
        }
        return nil
    }

    private static func ordinalToLabel(_ token: String, labels: [String]) -> String? {
        let index: Int?
        switch token {
        case "first", "1st", "one", "1": index = 0
        case "second", "2nd", "two", "2": index = 1
        case "third", "3rd", "three", "3": index = 2
        case "fourth", "4th", "four", "4": index = 3
        default: index = nil
        }
        guard let index, labels.indices.contains(index) else { return nil }
        return labels[index]
    }

    private static func isCommentaryBeyondBarePick(tokens: [String]) -> Bool {
        let boilerplate: Set<String> = [
            "option", "choice", "letter", "prefer", "pick", "choose", "go", "with",
            "i", "like", "love", "want", "take", "vote", "the", "one", "number",
            "first", "second", "third", "fourth", "1st", "2nd", "3rd", "4th",
            "1", "2", "3", "4", "two", "three", "four",
            "a", "b", "c", "d", "ay", "eh", "be", "bee", "see", "sea", "dee",
            "please", "definitely", "clearly", "probably", "is", "better", "sounds"
        ]
        return tokens.contains { !boilerplate.contains($0) }
    }

    private static func hasExtraCommentary(tokens: [String], stripping boilerplate: Set<String>) -> Bool {
        tokens.contains { !boilerplate.contains($0) }
    }
}

/// Low-latency strict allowlist matcher for parallel on-device `SFSpeechRecognizer` (#8132).
///
/// Matches ONLY when the ENTIRE utterance is an unambiguous short driving command
/// (`skip`, `next`, `repeat`, `replay`, `stop`, `pause`, `cancel`, `prefer A/B`, `option A/B`, `A`, `B`).
/// Never fires mid-sentence or on freeform replies, so real replies always go to Whisper for accuracy.
public enum FastCommandMatcher {
    private static let standaloneControls: Set<String> = [
        "skip", "next", "repeat", "replay", "stop", "pause", "cancel"
    ]

    public static func matchUnambiguousCommand(
        _ rawPartial: String,
        availableLabels: [String],
        isBlindComparison: Bool,
        isTextBrief: Bool = false
    ) -> String? {
        let lower = rawPartial.lowercased()
            .replacingOccurrences(of: "’", with: "")
            .replacingOccurrences(of: "'", with: "")
        let cleaned = lower.unicodeScalars.map { scalar -> Character in
            CharacterSet.alphanumerics.contains(scalar) ? Character(scalar) : " "
        }
        let tokens = String(cleaned).split(whereSeparator: \.isWhitespace).map(String.init)
        guard !tokens.isEmpty, tokens.count <= 2 else { return nil }
        let normalized = tokens.joined(separator: " ")

        if tokens.count == 1, standaloneControls.contains(normalized) {
            return normalized
        }

        guard isBlindComparison, !isTextBrief, !availableLabels.isEmpty else { return nil }
        let upperLabels = Set(availableLabels.map { $0.uppercased() })

        func resolveLabel(_ token: String, allowHomophones: Bool) -> String? {
            let up = token.uppercased()
            if upperLabels.contains(up) { return up }
            guard allowHomophones else { return nil }
            switch token {
            case "ay", "aye": return upperLabels.contains("A") ? "A" : nil
            case "be", "bee": return upperLabels.contains("B") ? "B" : nil
            case "see", "sea": return upperLabels.contains("C") ? "C" : nil
            case "dee": return upperLabels.contains("D") ? "D" : nil
            default: return nil
            }
        }

        if tokens.count == 1 {
            if let lbl = resolveLabel(tokens[0], allowHomophones: false) {
                return lbl
            }
            return nil
        }

        if tokens.count == 2 && (tokens[0] == "prefer" || tokens[0] == "option") {
            if let lbl = resolveLabel(tokens[1], allowHomophones: true) {
                return "prefer \(lbl)"
            }
        }
        return nil
    }
}
