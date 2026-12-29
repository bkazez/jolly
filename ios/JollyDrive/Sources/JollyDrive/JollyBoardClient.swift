import Foundation

/// One open attention item from Jolly's `/api/attention` endpoint.
public struct JollyAttentionItem: Codable, Equatable, Identifiable, Sendable {
    public struct Payload: Codable, Equatable, Sendable {
        public let post_id: Int?
        public let thread_id: Int?
        public let channel: String?
        public let tags: [String]?
        public let has_audio: Bool?
        public let review_item_id: Int?
        public let question: String?
        public let choices: [String]?

        public init(post_id: Int? = nil, thread_id: Int? = nil, channel: String? = nil,
                    tags: [String]? = nil, has_audio: Bool? = nil, review_item_id: Int? = nil,
                    question: String? = nil, choices: [String]? = nil) {
            self.post_id = post_id
            self.thread_id = thread_id
            self.channel = channel
            self.tags = tags
            self.has_audio = has_audio
            self.review_item_id = review_item_id
            self.question = question
            self.choices = choices
        }
    }

    public let uid: String
    public let kind: String
    public let subject_key: String?
    public let status: String
    public let owner: String?
    public let source_system: String
    public let source_ref: String?
    public let priority: String?
    public let title: String
    public let summary: String?
    public let created_at: String
    public let updated_at: String?
    public let payload: Payload?

    public var id: String { uid }

    /// Extract the numeric board `post_id` if this attention item originated from a board post.
    public var boardPostId: Int? {
        if let pid = payload?.post_id { return pid }
        if let ref = source_ref, ref.hasPrefix("post:"), let n = Int(ref.dropFirst("post:".count)) {
            return n
        }
        return nil
    }

    public var priorityRank: Int {
        switch (priority ?? "normal").lowercased() {
        case "urgent", "p0", "high": return 0
        case "low": return 2
        default: return 1
        }
    }

    public func asDriveItem() -> DriveItem {
        let cleanTitle = JollyTextCleaner.cleanTitle(title)
        let rawBody = (payload?.question?.isEmpty == false ? payload?.question : nil) ?? summary ?? ""
        let cleanBody = JollyTextCleaner.cleanForSpeech(rawBody)
        // Avoid repeating the exact same text twice when title is a truncated prefix of summary.
        let bodyToSpeak: String
        if !cleanBody.isEmpty && cleanBody.lowercased().hasPrefix(cleanTitle.lowercased().prefix(min(40, cleanTitle.count))) {
            bodyToSpeak = cleanBody
        } else if !cleanBody.isEmpty {
            bodyToSpeak = "\(cleanTitle). \(cleanBody)"
        } else {
            bodyToSpeak = cleanTitle
        }
        let sender = JollyTextCleaner.cleanSender(owner)
        let sig = "\(updated_at ?? created_at)|\(title)|\(summary ?? "")"
        return DriveItem(
            id: "jolly:\(uid)",
            revisionSignature: sig,
            source: "jolly",
            title: cleanTitle,
            kind: .textBrief(
                sender: sender,
                channel: payload?.channel,
                body: bodyToSpeak,
                choices: payload?.choices ?? []
            ),
            createdAt: created_at,
            priorityRank: priorityRank
        )
    }
}

public struct JollyAttentionResponse: Codable, Sendable {
    public let items: [JollyAttentionItem]
    public let count: Int?
}

/// HTTP client for Jolly's live attention queue (`homebase` Tailnet HTTPS primary,
/// with automatic `board.impulsearc.com` cookie fallback when away from Tailscale).
public final class JollyBoardClient: @unchecked Sendable {
    public static let defaultTailnetBaseURL = URL(string: "https://homebase.tail14ee8d.ts.net")!
    public static let defaultPublicFrontURL = URL(string: "https://board.impulsearc.com")!

    private let primaryBaseURL: URL
    private let fallbackBaseURL: URL?
    private let session: URLSession
    private let cookieDefaultsKey = "jolly-drive-front-cookie"
    private let lock = NSLock()
    private var didAttemptCookieBootstrap = false

    public init(primaryBaseURL: URL = JollyBoardClient.defaultTailnetBaseURL,
                fallbackBaseURL: URL? = JollyBoardClient.defaultPublicFrontURL,
                session: URLSession? = nil) {
        self.primaryBaseURL = primaryBaseURL
        self.fallbackBaseURL = fallbackBaseURL
        if let session {
            self.session = session
        } else {
            let cfg = URLSessionConfiguration.default
            cfg.timeoutIntervalForRequest = 10
            cfg.timeoutIntervalForResource = 20
            cfg.httpCookieAcceptPolicy = .always
            self.session = URLSession(configuration: cfg)
        }
    }

    /// Fetch open Jolly attention items (defaulting to `source=jolly` when the host
    /// app handles `continuo.fm` audio reviews natively for full LUFS gain-matching).
    public func fetchOpenItems(source: String? = "jolly") async throws -> [JollyAttentionItem] {
        var query = "status=open"
        if let source, !source.isEmpty {
            query += "&source=\(source)"
        }
        let data = try await sendWithFallback(method: "GET", pathAndQuery: "/api/attention?\(query)", jsonBody: nil)
        let decoded = try JSONDecoder().decode(JollyAttentionResponse.self, from: data)
        return decoded.items.filter { $0.status == "open" }
    }

    /// Resolve a Jolly attention item AND post Ben's spoken reply directly into
    /// its board thread (`post_reply: true` by default in `bin/board`).
    public func resolveItem(uid: String, answer: String, choice: String? = nil) async throws {
        var payload: [String: Any] = [
            "answer": answer,
            "post_reply": true,
        ]
        if let choice, !choice.isEmpty {
            payload["choice"] = choice
        }
        let body = try JSONSerialization.data(withJSONObject: payload)
        let encodedUID = uid.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? uid
        _ = try await sendWithFallback(method: "POST", pathAndQuery: "/api/attention/\(encodedUID)/resolve", jsonBody: body)
    }

    /// Dismiss a Jolly attention item from Ben's plate without posting a reply.
    public func dismissItem(uid: String, reason: String = "dismissed in driving mode") async throws {
        let body = try JSONSerialization.data(withJSONObject: ["reason": reason])
        let encodedUID = uid.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? uid
        _ = try await sendWithFallback(method: "POST", pathAndQuery: "/api/attention/\(encodedUID)/dismiss", jsonBody: body)
    }

    /// Opportunistically follow `https://homebase.tail14ee8d.ts.net/` -> `board.impulsearc.com/enter?k=...`
    /// while on Tailscale so the 400-day `__Host-board` cookie is already saved if
    /// Tailscale drops later during a drive.
    public func warmPublicFrontCookieIfNeeded() {
        guard fallbackBaseURL != nil else { return }
        lock.lock()
        let already = didAttemptCookieBootstrap
        didAttemptCookieBootstrap = true
        lock.unlock()
        guard !already else { return }
        guard savedFrontCookie() == nil else { return }

        Task.detached(priority: .utility) { [weak self] in
            guard let self else { return }
            var req = URLRequest(url: self.primaryBaseURL)
            req.timeoutInterval = 8
            guard let (_, resp) = try? await self.session.data(for: req),
                  let http = resp as? HTTPURLResponse,
                  let url = http.url,
                  let cookies = self.session.configuration.httpCookieStorage?.cookies(for: url),
                  let boardCookie = cookies.first(where: { $0.name == "__Host-board" }) else {
                return
            }
            UserDefaults.standard.set(boardCookie.value, forKey: self.cookieDefaultsKey)
        }
    }

    // MARK: - Transport

    private func sendWithFallback(method: String, pathAndQuery: String, jsonBody: Data?) async throws -> Data {
        do {
            let data = try await send(baseURL: primaryBaseURL, isPublicFront: false, method: method, pathAndQuery: pathAndQuery, jsonBody: jsonBody)
            warmPublicFrontCookieIfNeeded()
            return data
        } catch let primaryError {
            guard let fallbackBaseURL else { throw primaryError }
            return try await send(baseURL: fallbackBaseURL, isPublicFront: true, method: method, pathAndQuery: pathAndQuery, jsonBody: jsonBody)
        }
    }

    private func send(baseURL: URL, isPublicFront: Bool, method: String, pathAndQuery: String, jsonBody: Data?) async throws -> Data {
        guard let url = URL(string: pathAndQuery, relativeTo: baseURL)?.absoluteURL else {
            throw URLError(.badURL)
        }
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        if let jsonBody {
            req.httpBody = jsonBody
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        if isPublicFront {
            if let host = baseURL.host, let scheme = baseURL.scheme {
                req.setValue("\(scheme)://\(host)", forHTTPHeaderField: "Origin")
                req.setValue("same-origin", forHTTPHeaderField: "Sec-Fetch-Site")
            }
            if let cookie = savedFrontCookie() {
                req.setValue("__Host-board=\(cookie)", forHTTPHeaderField: "Cookie")
            }
        }
        let (data, response) = try await session.data(for: req)
        guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            throw NSError(domain: "JollyBoardClient", code: code, userInfo: [
                NSLocalizedDescriptionKey: "Jolly board returned HTTP \(code)"
            ])
        }
        return data
    }

    private func savedFrontCookie() -> String? {
        if let stored = UserDefaults.standard.string(forKey: cookieDefaultsKey), !stored.isEmpty {
            return stored
        }
        if let fallbackBaseURL,
           let cookies = session.configuration.httpCookieStorage?.cookies(for: fallbackBaseURL),
           let boardCookie = cookies.first(where: { $0.name == "__Host-board" }),
           !boardCookie.value.isEmpty {
            return boardCookie.value
        }
        return nil
    }
}
