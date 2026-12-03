import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// How a connection to the transcriber carries the Cognito tokens.
enum TokenTransport: String {
    /// As WebSocket subprotocol values; the upgrade URL carries no token.
    case subprotocols = "Subprotocols"
    /// As the `authorization` / `id_token` query parameters, which every transcriber accepts.
    case queryString = "QueryString"

    /// For a log line (never the tokens).
    var logDescription: String { self == .subprotocols ? "as subprotocols" : "in the query string" }
}

/// Whether the transcriber reads tokens from subprotocols, from its
/// capabilities document (`TranscriberAuth.tokenProtocolSupport`).
enum TokenProtocolSupport: String {
    /// It answered 200 naming `lma-transcriber`.
    case supported = "Supported"
    /// It answered 401: a transcriber that predates the capabilities route
    /// authenticates every path, that one included.
    case unsupported = "Unsupported"
    /// No answer: a network error, a timeout, a rate limit, a server or
    /// CloudFront error. A transcriber that reads subprotocols can give any of these.
    case unknown = "Unknown"
}

/// How every socket this client opens to the transcriber (audio, video, the
/// consent-settings request) presents its tokens.
///
/// The transcriber sits behind a CloudFront distribution whose origin request
/// policy forwards only a fixed list of headers, so an `authorization` header
/// does not reach it. It reads the tokens from WebSocket subprotocols
/// (docs/websocket-streaming-api.md, section 4): the client offers
///
///   lma-transcriber
///   lma-transcriber.access-token.<access token>
///   lma-transcriber.id-token.<id token>        (when there is one)
///
/// in the `Sec-WebSocket-Protocol` header, and the server answers with
/// `lma-transcriber`. The upgrade URL then carries no token, so the request
/// line that access logs record carries none either.
///
/// The app is installed separately from the stack and can be newer than its
/// transcriber, so before each connect it asks the transcriber what it
/// supports, with an unauthenticated GET of `/api/v1/capabilities` beside the
/// WebSocket path (`tokenProtocolSupport`). Only a 401 from that path, which is
/// what a transcriber without the route answers, puts the tokens in the query
/// string. Any other outcome leaves them in the subprotocols, and a connection
/// that fails is retried the same way: an expired token, a rate limit, a dropped
/// network or a CloudFront 502 fails a connection to any transcriber, so it is
/// never a reason to put a token in the URL.
///
/// The server's answer needs no check of its own: `lma-transcriber` is one of
/// the values offered, and a connection that opens has authenticated, whatever
/// it answered.
///
/// A port of the Windows client's TranscriberAuth.cs.
enum TranscriberAuth {
    /// The subprotocol the transcriber answers with when the tokens are offered as subprotocols.
    static let tokenProtocol = "lma-transcriber"

    // A subprotocol value must be an HTTP token. Cognito's tokens are base64url
    // segments joined by dots, which are.
    private static let protocolSafe = CharacterSet(
        charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~-")

    private static func isProtocolSafe(_ value: String) -> Bool {
        !value.isEmpty && value.unicodeScalars.allSatisfy { protocolSafe.contains($0) }
    }

    /// The subprotocols that carry `access` and, when present, `idToken`, in the
    /// order they are offered; nil when a token cannot be carried that way
    /// (empty, or a character that is not allowed in a subprotocol value).
    static func tokenProtocols(accessToken access: String, idToken: String) -> [String]? {
        guard isProtocolSafe(access), idToken.isEmpty || isProtocolSafe(idToken) else { return nil }
        var protocols = [tokenProtocol, "\(tokenProtocol).access-token.\(access)"]
        if !idToken.isEmpty { protocols.append("\(tokenProtocol).id-token.\(idToken)") }
        return protocols
    }

    /// The connections one connect attempt may make, in order: the query string
    /// only for a transcriber that answered that it does not read subprotocols,
    /// otherwise the subprotocols. One connection either way: a connection that
    /// fails is not followed by one in the other form.
    static func connectPlan(support: TokenProtocolSupport) -> [TokenTransport] {
        support == .unsupported ? [.queryString] : [.subprotocols]
    }

    /// After the connection at `failedAt` in `plan` failed: the index of the one
    /// to make next, or nil to give up on this attempt. A connection that opened
    /// and later dropped is not retried here (`opened`): that is a reconnect,
    /// which starts a new plan.
    static func nextAttempt(_ plan: [TokenTransport], failedAt: Int, opened: Bool) -> Int? {
        !opened && failedAt + 1 < plan.count ? failedAt + 1 : nil
    }

    /// The upgrade request for `endpoint` in the given form. nil for an
    /// endpoint that is not a URL.
    ///
    /// Subprotocol form: the endpoint as it is, with the subprotocols in the
    /// `Sec-WebSocket-Protocol` header, which is how URLSession offers them on a
    /// request it is given. Query string form: the tokens added to the query.
    /// Either way the auth headers are set too: CloudFront does not forward
    /// them, but they let the same client authenticate when pointed straight at
    /// the origin. `extraQuery` and `extraHeaders` are added as they are (the
    /// video socket's empty `refresh_token`). The refresh token itself is never
    /// sent: the server only copies it onto its events, and has no consumer for it.
    static func upgradeRequest(endpoint: String, transport: TokenTransport,
                               accessToken access: String, idToken: String,
                               extraQuery: [URLQueryItem] = [],
                               extraHeaders: [String: String] = [:]) -> URLRequest? {
        guard var comps = URLComponents(string: endpoint) else { return nil }
        var protocols: [String]?
        switch transport {
        case .subprotocols:
            // Without a token that can be a subprotocol, only lma-transcriber is
            // offered, and the transcriber refuses the connection: the token is
            // not moved to the URL.
            protocols = tokenProtocols(accessToken: access, idToken: idToken) ?? [tokenProtocol]
        case .queryString:
            var items = comps.queryItems ?? []
            items.append(URLQueryItem(name: "authorization", value: "Bearer \(access)"))
            if !idToken.isEmpty {
                items.append(URLQueryItem(name: "id_token", value: idToken))
            }
            items.append(contentsOf: extraQuery)
            comps.queryItems = items
        }
        guard let url = comps.url else { return nil }
        var req = URLRequest(url: url)
        if let protocols = protocols {
            req.setValue(protocols.joined(separator: ", "), forHTTPHeaderField: "Sec-WebSocket-Protocol")
        }
        req.setValue("Bearer \(access)", forHTTPHeaderField: "authorization")
        if !idToken.isEmpty {
            req.setValue(idToken, forHTTPHeaderField: "id_token")
        }
        for (name, value) in extraHeaders { req.setValue(value, forHTTPHeaderField: name) }
        return req
    }

    // MARK: Capability check

    /// How long an answer from the capabilities document is kept, so that a
    /// stack update or rollback is seen within minutes.
    static let supportCacheSeconds: TimeInterval = 300

    /// The capabilities document beside a WebSocket endpoint:
    /// `wss://host/api/v1/ws` -> `https://host/api/v1/capabilities`. nil for
    /// an endpoint that is not a ws:// or wss:// URL.
    static func capabilitiesURL(endpoint: String) -> URL? {
        guard var comps = URLComponents(string: endpoint), let host = comps.host, !host.isEmpty else { return nil }
        switch comps.scheme?.lowercased() {
        case "wss": comps.scheme = "https"
        case "ws": comps.scheme = "http"
        default: return nil
        }
        let path = comps.path
        let parent = path.range(of: "/", options: .backwards).map { String(path[..<$0.lowerBound]) } ?? ""
        comps.path = parent + "/capabilities"
        comps.query = nil
        comps.fragment = nil
        return comps.url
    }

    /// What a response from the capabilities path says: 200 naming
    /// `lma-transcriber` is support, 401 is its absence, anything else
    /// (including no response, `status` nil) is no answer.
    static func support(status: Int?, body: Data?) -> TokenProtocolSupport {
        if status == 401 { return .unsupported }
        guard status == 200, let body = body,
              let json = try? JSONSerialization.jsonObject(with: body) as? [String: Any],
              json["tokenProtocol"] as? String == tokenProtocol else { return .unknown }
        return .supported
    }

    private static let cacheLock = NSLock()
    private static var supportCache: [String: (support: TokenProtocolSupport, at: Date)] = [:]

    /// The answer kept for `endpoint`, if it is recent enough.
    static func cachedSupport(endpoint: String, now: Date = Date()) -> TokenProtocolSupport? {
        cacheLock.lock(); defer { cacheLock.unlock() }
        guard let entry = supportCache[endpoint], now.timeIntervalSince(entry.at) < supportCacheSeconds else {
            return nil
        }
        return entry.support
    }

    /// Keep an answer; `unknown` is not one, and is asked again next time.
    static func rememberSupport(_ support: TokenProtocolSupport, endpoint: String, now: Date = Date()) {
        guard support != .unknown else { return }
        cacheLock.lock(); defer { cacheLock.unlock() }
        supportCache[endpoint] = (support, now)
    }

    /// For `--selftest`: forget every answer.
    static func resetSupportCache() {
        cacheLock.lock(); defer { cacheLock.unlock() }
        supportCache = [:]
    }

    /// Whether the transcriber at `endpoint` reads tokens from subprotocols,
    /// from an unauthenticated GET of its capabilities document: no token is
    /// sent. An answer is kept for `supportCacheSeconds`.
    static func tokenProtocolSupport(endpoint: String, timeout: TimeInterval = 5) async -> TokenProtocolSupport {
        if let cached = cachedSupport(endpoint: endpoint) { return cached }
        guard let url = capabilitiesURL(endpoint: endpoint) else { return .unknown }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: timeout)
        req.httpMethod = "GET"
        let session = URLSession(configuration: .ephemeral)
        defer { session.finishTasksAndInvalidate() }
        // A data task rather than `data(for:)`, which swift-corelibs-foundation
        // lacks, as in MeetingReopen.swift.
        let (status, body): (Int?, Data?) = await withCheckedContinuation { done in
            session.dataTask(with: req) { data, response, error in
                if error != nil {
                    done.resume(returning: (nil, nil))
                } else {
                    done.resume(returning: ((response as? HTTPURLResponse)?.statusCode, data))
                }
            }.resume()
        }
        let answer = support(status: status, body: body)
        rememberSupport(answer, endpoint: endpoint)
        return answer
    }

    /// Strip tokens out of text destined for a log: subprotocol values that
    /// carry one, and anything JWT-shaped.
    ///
    /// URLSession's error descriptions embed the failing URL
    /// (`NSErrorFailingURLStringKey`), which carries the tokens in the query
    /// string form, so text from one is passed through this before it is
    /// printed. Redacting only the token keeps the rest of the diagnostic (host,
    /// path, error code) intact, and catches the percent-encoded `Bearer%20eyJ…`
    /// form too. Cognito access and id tokens are JWTs, hence matching on that shape.
    static func redactingTokens(_ text: String) -> String {
        var result = text
        let rules: [(String, String)] = [
            ("lma-transcriber\\.(access|id|refresh)-token\\.[A-Za-z0-9._~%-]+", "lma-transcriber.$1-token.<redacted>"),
            // header.payload.signature — base64url segments, header always "eyJ…".
            ("eyJ[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+", "<redacted-jwt>"),
        ]
        for (pattern, template) in rules {
            guard let re = try? NSRegularExpression(pattern: pattern) else { continue }
            result = re.stringByReplacingMatches(
                in: result, range: NSRange(result.startIndex..., in: result), withTemplate: template)
        }
        return result
    }
}
