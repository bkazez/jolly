import Foundation

/// One open attention item (or unread FYI reply) from Jolly's `/api/attention` endpoint.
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
        public let fyi: Bool?

        public init(post_id: Int? = nil, thread_id: Int? = nil, channel: String? = nil,
                    tags: [String]? = nil, has_audio: Bool? = nil, review_item_id: Int? = nil,
                    question: String? = nil, choices: [String]? = nil, fyi: Bool? = nil) {
            self.post_id = post_id
            self.thread_id = thread_id
            self.channel = channel
            self.tags = tags
            self.has_audio = has_audio
            self.review_item_id = review_item_id
            self.question = question
            self.choices = choices
            self.fyi = fyi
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
                choices: payload?.choices ?? [],
                isFYI: payload?.fyi == true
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

public struct JollyTranscribeResult: Equatable, Sendable {
    public let text: String
    public let status: String

    public init(text: String, status: String) {
        self.text = text
        self.status = status
    }
}

/// HTTP client for Jolly's live attention queue, Whisper `/api/transcribe`, and `/api/posts`
/// (`homebase` Tailnet HTTPS primary, with automatic `board.impulsearc.com` cookie fallback
/// when away from Tailscale).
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
            cfg.timeoutIntervalForRequest = 15
            cfg.timeoutIntervalForResource = 50
            cfg.httpCookieAcceptPolicy = .always
            self.session = URLSession(configuration: cfg)
        }
    }

    /// Fetch open Jolly attention items (including unread FYI replies in Ben's threads when `includeFYI` is true).
    /// When `excludeRead` is true (default), items already read on `board.html` or heard in Driving Mode are filtered server-side (#302).
    public func fetchOpenItems(source: String? = "jolly", includeFYI: Bool = true, excludeRead: Bool = true) async throws -> [JollyAttentionItem] {
        var query = "status=open"
        if let source, !source.isEmpty {
            query += "&source=\(source)"
        }
        if includeFYI {
            query += "&include_fyi=1"
        }
        if excludeRead {
            query += "&exclude_read=1"
        }
        let (data, _) = try await sendWithFallback(
            method: "GET",
            pathAndQuery: "/api/attention?\(query)",
            body: nil,
            contentType: nil,
            accept: "application/json",
            timeout: 12
        )
        let decoded = try JSONDecoder().decode(JollyAttentionResponse.self, from: data)
        return decoded.items.filter { $0.status == "open" }
    }

    /// Persist Driving Mode read state back to `board.db` so `board.html` and future app launches stay in sync (#302).
    public func markRead(itemKeys: [String] = [], watermarks: [String: Int] = [:], source: String = "continuo") async throws {
        guard !itemKeys.isEmpty || !watermarks.isEmpty else { return }
        var payload: [String: Any] = ["source": source]
        if !itemKeys.isEmpty { payload["item_keys"] = itemKeys }
        if !watermarks.isEmpty { payload["watermarks"] = watermarks }
        let body = try JSONSerialization.data(withJSONObject: payload)
        _ = try await sendWithFallback(
            method: "POST",
            pathAndQuery: "/api/read",
            body: body,
            contentType: "application/json",
            accept: "application/json",
            timeout: 12
        )
    }

    /// Register this iOS device's APNs token with Jolly `board-web` for Evaluation Mode push alerts (#288).
    public func registerPushDevice(token: String, environment: String, bundleId: String = "com.impulsearc.Continuo") async throws {
        let payload: [String: Any] = [
            "token": token,
            "environment": environment,
            "bundle_id": bundleId,
        ]
        let body = try JSONSerialization.data(withJSONObject: payload)
        _ = try await sendWithFallback(
            method: "POST",
            pathAndQuery: "/api/push/register",
            body: body,
            contentType: "application/json",
            accept: "application/json",
            timeout: 12
        )
    }

    /// Unregister an APNs device token from Jolly `board-web`.
    public func unregisterPushDevice(token: String) async throws {
        let body = try JSONSerialization.data(withJSONObject: ["token": token])
        _ = try await sendWithFallback(
            method: "POST",
            pathAndQuery: "/api/push/unregister",
            body: body,
            contentType: "application/json",
            accept: "application/json",
            timeout: 12
        )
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
        _ = try await sendWithFallback(
            method: "POST",
            pathAndQuery: "/api/attention/\(encodedUID)/resolve",
            body: body,
            contentType: "application/json",
            accept: "application/json",
            timeout: 15
        )
    }

    /// Dismiss a Jolly attention item (or mark an FYI reply heard) without posting a reply.
    public func dismissItem(uid: String, reason: String = "dismissed in driving mode") async throws {
        let body = try JSONSerialization.data(withJSONObject: ["reason": reason])
        let encodedUID = uid.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? uid
        _ = try await sendWithFallback(
            method: "POST",
            pathAndQuery: "/api/attention/\(encodedUID)/dismiss",
            body: body,
            contentType: "application/json",
            accept: "application/json",
            timeout: 15
        )
    }

    /// Start a new thread in a Jolly board room (default `#agent-ops` to `overlord`).
    @discardableResult
    public func postNewMessage(board: String = "agent-ops", body: String, to: String? = "overlord") async throws -> Int {
        var payload: [String: Any] = [
            "board": board,
            "body": body,
            "author": "ben",
            "source": "continuo",
        ]
        if let to, !to.isEmpty {
            payload["to"] = to
        }
        let jsonBody = try JSONSerialization.data(withJSONObject: payload)
        let (data, _) = try await sendWithFallback(
            method: "POST",
            pathAndQuery: "/api/posts",
            body: jsonBody,
            contentType: "application/json",
            accept: "application/json",
            timeout: 20
        )
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let id = obj["id"] as? Int {
            return id
        }
        return 0
    }

    /// Transcribe 16 kHz mono WAV audio using homebase Whisper (`/api/transcribe`).
    public func transcribe(wavData: Data) async throws -> JollyTranscribeResult {
        let (data, http) = try await sendWithFallback(
            method: "POST",
            pathAndQuery: "/api/transcribe",
            body: wavData,
            contentType: "audio/wav",
            accept: "text/plain, application/json",
            timeout: 45
        )
        let text = (String(data: data, encoding: .utf8) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let status = (http.value(forHTTPHeaderField: "X-Dictation-Status") ?? (text.isEmpty ? "empty" : "ok"))
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        return JollyTranscribeResult(text: text, status: status)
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

    private func sendWithFallback(
        method: String,
        pathAndQuery: String,
        body: Data?,
        contentType: String?,
        accept: String,
        timeout: TimeInterval
    ) async throws -> (Data, HTTPURLResponse) {
        do {
            let result = try await send(
                baseURL: primaryBaseURL,
                isPublicFront: false,
                method: method,
                pathAndQuery: pathAndQuery,
                body: body,
                contentType: contentType,
                accept: accept,
                timeout: timeout
            )
            warmPublicFrontCookieIfNeeded()
            return result
        } catch let primaryError {
            guard let fallbackBaseURL else { throw primaryError }
            return try await send(
                baseURL: fallbackBaseURL,
                isPublicFront: true,
                method: method,
                pathAndQuery: pathAndQuery,
                body: body,
                contentType: contentType,
                accept: accept,
                timeout: timeout
            )
        }
    }

    private func send(
        baseURL: URL,
        isPublicFront: Bool,
        method: String,
        pathAndQuery: String,
        body: Data?,
        contentType: String?,
        accept: String,
        timeout: TimeInterval
    ) async throws -> (Data, HTTPURLResponse) {
        guard let url = URL(string: pathAndQuery, relativeTo: baseURL)?.absoluteURL else {
            throw URLError(.badURL)
        }
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.timeoutInterval = timeout
        req.setValue(accept, forHTTPHeaderField: "Accept")
        if let body {
            req.httpBody = body
            if let contentType {
                req.setValue(contentType, forHTTPHeaderField: "Content-Type")
            }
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
        return (data, http)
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
