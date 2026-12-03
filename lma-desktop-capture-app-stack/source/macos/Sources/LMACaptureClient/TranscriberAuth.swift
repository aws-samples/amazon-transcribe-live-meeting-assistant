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
/// A transcriber deployed before it read subprotocols refuses such a request
/// with 401. So a connect attempt is a plan of up to two connections: the
/// subprotocol form, then, only if that one fails before the socket opens, the
/// query string form, at once. The next connect starts from the subprotocols
/// again, so a client updated before its stack moves over when the stack does.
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
    // segments joined by dots, which are; anything else goes on the query string.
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

    /// The connections one connect attempt may make, in order.
    static func connectPlan(accessToken access: String, idToken: String) -> [TokenTransport] {
        tokenProtocols(accessToken: access, idToken: idToken) != nil ? [.subprotocols, .queryString] : [.queryString]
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
            guard let offered = tokenProtocols(accessToken: access, idToken: idToken) else { return nil }
            protocols = offered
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
