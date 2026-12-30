import Foundation

/// Which items Driving Mode pulls into the hands-free queue.
public enum DriveModeScope: String, CaseIterable, Identifiable, Sendable {
    /// Full Jolly Mode: reads all Jolly board items and replies AND plays blind,
    /// LUFS-normalized Mix CI / Continuo audio mixes.
    case fullJolly
    /// Mixes-only Car Mode: evaluates Continuo audio mixes only.
    case mixesOnly

    public var id: String { rawValue }

    public var label: String {
        switch self {
        case .fullJolly: return "Full Jolly"
        case .mixesOnly: return "Mixes Only"
        }
    }
}

public struct DriveAudioTrack: Equatable, Identifiable, Sendable {
    public let id: String
    public let title: String
    public let duration: Double?
    public let gainDb: Double

    public init(id: String, title: String, duration: Double? = nil, gainDb: Double = 0) {
        self.id = id
        self.title = title
        self.duration = duration
        self.gainDb = gainDb
    }
}

public struct DriveComparisonOption: Equatable, Identifiable, Sendable {
    public let label: String
    public let track: DriveAudioTrack

    public var id: String { "\(label)-\(track.id)" }

    public init(label: String, track: DriveAudioTrack) {
        self.label = label
        self.track = track
    }
}

public struct DriveComparisonGroup: Equatable, Identifiable, Sendable {
    public let id: String
    public let index: Int
    public let title: String
    public let options: [DriveComparisonOption]
    public let isGainMatched: Bool

    public var labels: [String] { options.map(\.label) }

    public init(id: String, index: Int, title: String, options: [DriveComparisonOption], isGainMatched: Bool) {
        self.id = id
        self.index = index
        self.title = title
        self.options = options
        self.isGainMatched = isGainMatched
    }

    public func option(forLabel label: String) -> DriveComparisonOption? {
        options.first { $0.label.caseInsensitiveCompare(label) == .orderedSame }
    }
}

public enum DriveItemKind: Equatable, Sendable {
    /// Blind gain-matched A/B (or A/B/C) audio comparison played in high-fidelity stereo `.playback`.
    case blindComparison(groups: [DriveComparisonGroup], cueSeconds: Double?)
    /// Single audio mix clip played in high-fidelity stereo `.playback`.
    case singleAudio(track: DriveAudioTrack, choices: [String], cueSeconds: Double?)
    /// Jolly text/decision/approval or FYI reply item read aloud via `.playback` TTS before opening Whisper STT.
    case textBrief(sender: String?, channel: String?, body: String, choices: [String], isFYI: Bool = false)
}

public struct DriveItem: Equatable, Identifiable, Sendable {
    public let id: String
    /// Changes whenever the underlying item gets new tracks or a new `updated_at`
    /// so answered/skipped items never re-interrupt while fresh revisions do.
    public let revisionSignature: String
    /// Logical source tag (e.g. `"continuo"`, `"jolly"`).
    public let source: String
    public let title: String
    public let kind: DriveItemKind
    public let createdAt: String
    /// Lower sorts earlier (e.g. `0` for urgent/mixes, `1` for normal items).
    public let priorityRank: Int

    public init(id: String,
                revisionSignature: String,
                source: String,
                title: String,
                kind: DriveItemKind,
                createdAt: String,
                priorityRank: Int = 1) {
        self.id = id
        self.revisionSignature = revisionSignature
        self.source = source
        self.title = title
        self.kind = kind
        self.createdAt = createdAt
        self.priorityRank = priorityRank
    }

    public var isAudioItem: Bool {
        switch kind {
        case .blindComparison, .singleAudio: return true
        case .textBrief: return false
        }
    }
}

public struct DriveSubmission: Equatable, Sendable {
    public let body: String
    public let choice: String?
    public let markDone: Bool
    public let confirmationSpeech: String

    public init(body: String, choice: String?, markDone: Bool, confirmationSpeech: String) {
        self.body = body
        self.choice = choice
        self.markDone = markDone
        self.confirmationSpeech = confirmationSpeech
    }
}

public enum DriveItemResolution: Equatable, Sendable {
    case submit(DriveSubmission)
    case dismiss(reason: String)
}

/// Visible state of Driving Mode, rendered in large glanceable type.
public enum DriveModeState: Equatable, Sendable {
    case inactive
    case requestingPermissions
    case permissionDenied(String)
    case waiting
    case announcing(itemTitle: String, detail: String, isAudio: Bool)
    case playingOption(itemTitle: String, label: String, optionIndex: Int, optionCount: Int, groupTitle: String?)
    case readingBrief(itemTitle: String, sender: String?, bodyPreview: String, liveTranscript: String)
    case listening(itemTitle: String, labels: [String], isAudio: Bool, liveTranscript: String)
    case composingToOverlord(liveTranscript: String)
    case submitting(itemTitle: String, summary: String)
    case sent(itemTitle: String, summary: String)

    public var headline: String {
        switch self {
        case .inactive:
            return "Off"
        case .requestingPermissions:
            return "Starting"
        case .permissionDenied:
            return "Mic needed"
        case .waiting:
            return "Ready"
        case .announcing(_, let detail, _):
            return detail
        case .playingOption(_, let label, _, let count, _):
            return count > 1 ? "Option \(label)" : "Playing"
        case .readingBrief(_, let sender, _, _):
            if let sender, !sender.isEmpty {
                return sender
            }
            return "Reading"
        case .listening:
            return "Listening"
        case .composingToOverlord:
            return "Talk to Overlord"
        case .submitting(_, let summary):
            return summary
        case .sent:
            return "Sent"
        }
    }

    public var activeItemTitle: String? {
        switch self {
        case .announcing(let title, _, _),
             .playingOption(let title, _, _, _, _),
             .readingBrief(let title, _, _, _),
             .listening(let title, _, _, _),
             .submitting(let title, _),
             .sent(let title, _):
            return title
        default:
            return nil
        }
    }

    public var isReviewingItem: Bool {
        switch self {
        case .announcing, .playingOption, .readingBrief, .listening, .submitting:
            return true
        default:
            return false
        }
    }

    public var isComposingToOverlord: Bool {
        if case .composingToOverlord = self { return true }
        return false
    }

    public var isTextBriefActive: Bool {
        switch self {
        case .readingBrief:
            return true
        case .listening(_, _, let isAudio, _), .announcing(_, _, let isAudio):
            return !isAudio
        default:
            return false
        }
    }
}

/// Cleans filenames, markdown, URLs, and code fences into natural spoken text.
public enum JollyTextCleaner {
    public static func cleanTitle(_ raw: String) -> String {
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        for ext in [".flac", ".wav", ".aiff", ".aif", ".m4a", ".mp3", ".pdf"] {
            if s.lowercased().hasSuffix(ext) {
                s = String(s.dropLast(ext.count))
            }
        }
        s = s.replacingOccurrences(of: "_", with: " ")
        s = stripMarkdownAndURLs(s)
        s = s.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        if s.count > 120 {
            s = String(s.prefix(120)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return s.isEmpty ? "update" : s
    }

    /// Clean post text for speech WITHOUT truncating by default (#7798).
    /// Pass `maxChars` only when a caller explicitly wants a short preview.
    public static func cleanForSpeech(_ raw: String, maxChars: Int? = nil) -> String {
        var s = stripMarkdownAndURLs(raw)
        s = s.replacingOccurrences(of: "\r\n", with: "\n")
        s = s.replacingOccurrences(of: "\n", with: ". ")
        s = s.replacingOccurrences(of: "•", with: ", ")
        s = s.replacingOccurrences(of: "·", with: ", ")
        s = s.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        while s.contains("..") { s = s.replacingOccurrences(of: "..", with: ".") }
        s = s.replacingOccurrences(of: ". .", with: ".")
        s = s.replacingOccurrences(of: ",.", with: ".")
        s = s.trimmingCharacters(in: .whitespacesAndNewlines)
        if let maxChars, s.count > maxChars {
            let prefix = String(s.prefix(maxChars))
            if let lastStop = prefix.lastIndex(where: { $0 == "." || $0 == "?" || $0 == "!" }),
               prefix.distance(from: prefix.startIndex, to: lastStop) > maxChars / 2 {
                s = String(prefix[...lastStop])
            } else if let lastSpace = prefix.lastIndex(of: " ") {
                s = String(prefix[..<lastSpace]) + "."
            } else {
                s = prefix + "."
            }
        }
        return s
    }

    public static func cleanSender(_ raw: String?) -> String? {
        guard var s = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty else { return nil }
        // Turn worker handles like `w-laurens-invoice-7412` into readable `Laurens invoice`.
        if s.hasPrefix("w-") {
            s = String(s.dropFirst(2))
            if let regex = try? NSRegularExpression(pattern: #"-\d{3,}$"#) {
                let ns = s as NSString
                s = regex.stringByReplacingMatches(in: s, range: NSRange(location: 0, length: ns.length), withTemplate: "")
            }
            s = s.replacingOccurrences(of: "-", with: " ")
            s = s.replacingOccurrences(of: "_", with: " ")
            if let first = s.first {
                s = first.uppercased() + s.dropFirst()
            }
        }
        return s.isEmpty ? nil : s
    }

    private static func stripMarkdownAndURLs(_ text: String) -> String {
        var s = text
        let patterns: [(String, String)] = [
            // Unwrap fenced code blocks cleanly instead of dropping content into blank gaps.
            (#"```[A-Za-z0-9_-]*\n?([\s\S]*?)```"#, " $1 "),
            (#"\[([^\]]+)\]\([^\)]+\)"#, "$1"),
            (#"https?://\S+"#, ""),
            (#"`([^`]+)`"#, "$1"),
            (#"[#*_~>]+"#, " "),
            (#"\s+-\s+"#, ", "),
            // Remove empty parentheses left behind after stripping a URL or code link.
            (#"\(\s*[,;:/\s-]*\)"#, ""),
        ]
        for (pattern, replacement) in patterns {
            guard let regex = try? NSRegularExpression(pattern: pattern) else { continue }
            let ns = s as NSString
            s = regex.stringByReplacingMatches(in: s, range: NSRange(location: 0, length: ns.length), withTemplate: replacement)
        }
        return s
    }
}
