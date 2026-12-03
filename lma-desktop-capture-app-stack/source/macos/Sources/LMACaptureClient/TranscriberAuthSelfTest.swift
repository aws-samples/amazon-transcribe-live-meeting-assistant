import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// `--selftest` cases for `TranscriberAuth`, as (name, got, want): the
/// subprotocols offered, when the query string is used instead, the fallback
/// from one to the other, and log redaction of both forms. No network: the
/// fallback is driven through `nextAttempt`, as the sockets drive it, with fake
/// connections. Foundation only, like ConsentSelfTest.swift. The Windows
/// client's TranscriberAuthSelfTest.cs checks the same behaviour.
enum TranscriberAuthSelfTest {
    private static let access = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig1"
    private static let id = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ5In0.sig2"
    private static let endpoint = "wss://x.cloudfront.net/api/v1/ws"

    private static func join(_ values: [String]?) -> String {
        values.map { $0.joined(separator: " | ") } ?? "null"
    }

    private static func plan(_ access: String, _ id: String) -> String {
        TranscriberAuth.connectPlan(accessToken: access, idToken: id).map(\.rawValue).joined(separator: ",")
    }

    /// Run a plan whose connections fail as `fails` says, moving on as the
    /// sockets do; the transports tried, and the outcome.
    private static func drive(_ plan: [TokenTransport], fails: (TokenTransport) -> Bool,
                              cancelled: Bool = false) -> String {
        var tried: [String] = []
        var index = 0
        var outcome = ""
        while true {
            let transport = plan[index]
            tried.append(transport.rawValue)
            if !fails(transport) { outcome = "open via \(transport.rawValue)"; break }
            guard !cancelled, let next = TranscriberAuth.nextAttempt(plan, failedAt: index, opened: false) else {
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

        out.append(("plan: subprotocols, then the query string", plan(access, id), "Subprotocols,QueryString"))
        out.append(("plan: the query string only when a token cannot be a subprotocol",
                    plan("a b", id), "QueryString"))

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

        let full = TranscriberAuth.connectPlan(accessToken: access, idToken: id)
        out.append(("subprotocols accepted → no second connection",
                    drive(full, fails: { _ in false }), "Subprotocols -> open via Subprotocols"))
        out.append(("subprotocols refused before open → query string at once",
                    drive(full, fails: { $0 == .subprotocols }), "Subprotocols,QueryString -> open via QueryString"))
        out.append(("both refused → the query string's failure is reported",
                    drive(full, fails: { _ in true }), "Subprotocols,QueryString -> failed: QueryString refused"))
        out.append(("query-only plan refused → no further connection",
                    drive(TranscriberAuth.connectPlan(accessToken: "a b", idToken: id), fails: { _ in true }),
                    "QueryString -> failed: QueryString refused"))
        out.append(("cancelled → no fallback connection",
                    drive(full, fails: { _ in true }, cancelled: true), "Subprotocols -> failed: Subprotocols refused"))
        out.append(("a connection that opened is not retried by the plan",
                    "\(TranscriberAuth.nextAttempt(full, failedAt: 0, opened: true) == nil)", "true"))
        out.append(("the next connect starts from the subprotocols again",
                    plan(access, id).components(separatedBy: ",")[0], "Subprotocols"))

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
