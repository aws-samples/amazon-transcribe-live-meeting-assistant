import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// `--selftest` cases for `TranscriberAuth`, as (name, got, want): the
/// subprotocols offered, how the transcriber's capabilities document is read,
/// that only its 401 brings the query string, that a refused connection is not
/// followed by one with the tokens in the URL, and log redaction of both forms.
/// No network: plans are driven through `nextAttempt`, as the sockets drive
/// them, with fake connections. Foundation only, like ConsentSelfTest.swift.
/// The Windows client's TranscriberAuthSelfTest.cs checks the same behaviour.
enum TranscriberAuthSelfTest {
    private static let access = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig1"
    private static let id = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ5In0.sig2"
    private static let endpoint = "wss://x.cloudfront.net/api/v1/ws"

    private static func join(_ values: [String]?) -> String {
        values.map { $0.joined(separator: " | ") } ?? "null"
    }

    private static func plan(_ support: TokenProtocolSupport) -> String {
        TranscriberAuth.connectPlan(support: support).map(\.rawValue).joined(separator: ",")
    }

    private static func support(_ status: Int?, _ body: String?) -> String {
        TranscriberAuth.support(status: status, body: body.map { Data($0.utf8) }).rawValue
    }

    /// Run a plan whose connections fail as `fails` says, moving on as the
    /// sockets do; the transports tried, and the outcome.
    private static func drive(_ plan: [TokenTransport], fails: (TokenTransport) -> Bool) -> String {
        var tried: [String] = []
        var index = 0
        var outcome = ""
        while true {
            let transport = plan[index]
            tried.append(transport.rawValue)
            if !fails(transport) { outcome = "open via \(transport.rawValue)"; break }
            guard let next = TranscriberAuth.nextAttempt(plan, failedAt: index, opened: false) else {
                outcome = "failed: \(transport.rawValue) refused"
                break
            }
            index = next
        }
        return "\(tried.joined(separator: ",")) -> \(outcome)"
    }

    static func cases() -> [(String, String, String)] {
        var out: [(String, String, String)] = []

        out.append(("offers lma-transcriber first, then the access and id tokens",
                    join(TranscriberAuth.tokenProtocols(accessToken: access, idToken: id)),
                    "lma-transcriber | lma-transcriber.access-token.\(access) | lma-transcriber.id-token.\(id)"))
        out.append(("no id token → no id-token subprotocol",
                    join(TranscriberAuth.tokenProtocols(accessToken: access, idToken: "")),
                    "lma-transcriber | lma-transcriber.access-token.\(access)"))
        out.append(("no subprotocol carries a refresh token",
                    "\(join(TranscriberAuth.tokenProtocols(accessToken: access, idToken: id)).contains("refresh-token"))",
                    "false"))
        out.append(("an access token that is not an HTTP token → no subprotocols",
                    join(TranscriberAuth.tokenProtocols(accessToken: "a b", idToken: id)), "null"))
        out.append(("an id token that is not an HTTP token → no subprotocols",
                    join(TranscriberAuth.tokenProtocols(accessToken: access, idToken: "x,y")), "null"))
        out.append(("no access token → no subprotocols",
                    join(TranscriberAuth.tokenProtocols(accessToken: "", idToken: id)), "null"))

        out.append(("plan: subprotocols only, for a transcriber that reads them",
                    plan(.supported), "Subprotocols"))
        out.append(("plan: subprotocols only, when the capability check got no answer",
                    plan(.unknown), "Subprotocols"))
        out.append(("plan: the query string only for a transcriber that answered 401",
                    plan(.unsupported), "QueryString"))

        let document = "{\"tokenProtocol\":\"lma-transcriber\"}"
        out.append(("capabilities 200 naming lma-transcriber → supported", support(200, document), "Supported"))
        out.append(("capabilities 401 → unsupported", support(401, nil), "Unsupported"))
        for status in [403, 404, 429, 500, 502, 503, 504] {
            out.append(("capabilities \(status) → no answer", support(status, nil), "Unknown"))
        }
        out.append(("capabilities: no response (network error, timeout) → no answer", support(nil, nil), "Unknown"))
        out.append(("capabilities 200 that is not the document → no answer", support(200, "<html>"), "Unknown"))
        out.append(("capabilities 200 naming another protocol → no answer",
                    support(200, "{\"tokenProtocol\":\"other\"}"), "Unknown"))
        out.append(("capabilities URL is beside the WebSocket path, over HTTPS",
                    TranscriberAuth.capabilitiesURL(endpoint: endpoint + "?x=1")?.absoluteString ?? "nil",
                    "https://x.cloudfront.net/api/v1/capabilities"))
        out.append(("capabilities URL over HTTP for ws://",
                    TranscriberAuth.capabilitiesURL(endpoint: "ws://localhost:8080/api/v1/ws")?.absoluteString ?? "nil",
                    "http://localhost:8080/api/v1/capabilities"))
        out.append(("no capabilities URL for an endpoint that is not ws:// or wss://",
                    TranscriberAuth.capabilitiesURL(endpoint: "https://x/api/v1/ws")?.absoluteString ?? "nil", "nil"))

        TranscriberAuth.resetSupportCache()
        let start = Date()
        TranscriberAuth.rememberSupport(.unknown, endpoint: endpoint, now: start)
        out.append(("no answer is not kept",
                    TranscriberAuth.cachedSupport(endpoint: endpoint, now: start)?.rawValue ?? "nil", "nil"))
        TranscriberAuth.rememberSupport(.unsupported, endpoint: endpoint, now: start)
        out.append(("an answer is kept for a while",
                    TranscriberAuth.cachedSupport(endpoint: endpoint,
                                                  now: start.addingTimeInterval(299))?.rawValue ?? "nil",
                    "Unsupported"))
        out.append(("then asked again",
                    TranscriberAuth.cachedSupport(endpoint: endpoint,
                                                  now: start.addingTimeInterval(300))?.rawValue ?? "nil",
                    "nil"))
        TranscriberAuth.resetSupportCache()

        let viaProtocols = TranscriberAuth.upgradeRequest(
            endpoint: endpoint, transport: .subprotocols, accessToken: access, idToken: id)
        out.append(("subprotocol request URL carries no token",
                    viaProtocols?.url?.absoluteString ?? "nil", endpoint))
        out.append(("subprotocol request offers the subprotocols",
                    viaProtocols?.value(forHTTPHeaderField: "Sec-WebSocket-Protocol") ?? "nil",
                    "lma-transcriber, lma-transcriber.access-token.\(access), lma-transcriber.id-token.\(id)"))
        let viaQuery = TranscriberAuth.upgradeRequest(
            endpoint: endpoint, transport: .queryString, accessToken: access, idToken: id)
        out.append(("query string request URL carries the tokens",
                    viaQuery?.url?.absoluteString ?? "nil",
                    "\(endpoint)?authorization=Bearer%20\(access)&id_token=\(id)"))
        out.append(("query string request offers no subprotocols",
                    viaQuery?.value(forHTTPHeaderField: "Sec-WebSocket-Protocol") ?? "nil", "nil"))

        let supported = TranscriberAuth.connectPlan(support: .supported)
        let unknown = TranscriberAuth.connectPlan(support: .unknown)
        out.append(("subprotocols accepted → no second connection",
                    drive(supported, fails: { _ in false }), "Subprotocols -> open via Subprotocols"))
        // A connection to a transcriber that reads subprotocols can fail before
        // it opens too (an expired token, a rate limit, a dropped network, a
        // CloudFront 502): the tokens are not then put in the URL.
        out.append(("subprotocols refused before open → no query string connection",
                    drive(supported, fails: { _ in true }), "Subprotocols -> failed: Subprotocols refused"))
        out.append(("no capability answer, subprotocols refused → no query string connection",
                    drive(unknown, fails: { _ in true }), "Subprotocols -> failed: Subprotocols refused"))
        out.append(("query-only plan refused → no further connection",
                    drive(TranscriberAuth.connectPlan(support: .unsupported), fails: { _ in true }),
                    "QueryString -> failed: QueryString refused"))
        out.append(("a connection that opened is not retried by the plan",
                    "\(TranscriberAuth.nextAttempt(supported, failedAt: 0, opened: true) == nil)", "true"))
        let unsafe = TranscriberAuth.upgradeRequest(
            endpoint: endpoint, transport: .subprotocols, accessToken: "a b", idToken: id)
        out.append(("a token that cannot be a subprotocol is not put in the URL",
                    unsafe?.url?.absoluteString ?? "nil", endpoint))
        out.append(("a token that cannot be a subprotocol: only lma-transcriber is offered",
                    unsafe?.value(forHTTPHeaderField: "Sec-WebSocket-Protocol") ?? "nil", "lma-transcriber"))

        let withTokens = "URLError: offered lma-transcriber.access-token.\(access), lma-transcriber.id-token.\(id), "
            + "lma-transcriber.refresh-token.opaque.value_1 failed"
        let scrubbed = TranscriberAuth.redactingTokens(withTokens)
        out.append(("redaction removes subprotocol tokens",
                    "\(scrubbed.contains("eyJ") || scrubbed.contains("opaque"))", "false"))
        out.append(("redaction keeps which subprotocol it was", scrubbed,
                    "URLError: offered lma-transcriber.access-token.<redacted>, "
                        + "lma-transcriber.id-token.<redacted>, lma-transcriber.refresh-token.<redacted> failed"))
        out.append(("redaction leaves lma-transcriber itself",
                    TranscriberAuth.redactingTokens("answered lma-transcriber"), "answered lma-transcriber"))
        return out
    }
}
