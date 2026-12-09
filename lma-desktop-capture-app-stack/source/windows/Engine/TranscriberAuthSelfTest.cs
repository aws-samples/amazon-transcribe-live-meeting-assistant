namespace LMA;

/// <summary>
/// `--selftest` cases for <see cref="TranscriberAuth"/>, as (name, got, want):
/// the subprotocols offered, how the transcriber's capabilities document is
/// read, that only its 401 brings the query string, that a refused connection
/// is not followed by one with the tokens in the URL, and log redaction of both
/// forms. No network: plans are driven through RunPlanAsync with fake
/// connections. macOS TranscriberAuthSelfTest.swift checks the same behaviour.
/// </summary>
public static class TranscriberAuthSelfTest
{
    private const string Access = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig1";
    private const string Id = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ5In0.sig2";

    private static string Join(IEnumerable<string>? values) => values == null ? "null" : string.Join(" | ", values);
    private static string Plan(TokenProtocolSupport support) =>
        string.Join(",", TranscriberAuth.ConnectPlan(support));

    private static string Support(int? status, string? body) => TranscriberAuth.SupportFrom(status, body).ToString();

    /// <summary>Run a plan whose connections fail as `fails` says; the transports tried, and the outcome.</summary>
    private static string Drive(IReadOnlyList<TokenTransport> plan, Func<TokenTransport, bool> fails)
    {
        var tried = new List<string>();
        using var cts = new CancellationTokenSource();
        string outcome;
        try
        {
            var (result, used) = TranscriberAuth.RunPlanAsync(plan, transport =>
            {
                tried.Add(transport.ToString());
                if (fails(transport)) throw new InvalidOperationException($"{transport} refused");
                return Task.FromResult("open");
            }, cts.Token).GetAwaiter().GetResult();
            outcome = $"{result} via {used}";
        }
        catch (InvalidOperationException e)
        {
            outcome = $"failed: {e.Message}";
        }
        return $"{string.Join(",", tried)} -> {outcome}";
    }

    public static IEnumerable<(string Name, string Got, string Want)> SelfTestCases()
    {
        yield return ("offers lma-transcriber first, then the access and id tokens",
            Join(TranscriberAuth.TokenProtocols(Access, Id)),
            $"lma-transcriber | lma-transcriber.access-token.{Access} | lma-transcriber.id-token.{Id}");
        yield return ("no id token → no id-token subprotocol",
            Join(TranscriberAuth.TokenProtocols(Access, "")),
            $"lma-transcriber | lma-transcriber.access-token.{Access}");
        yield return ("no subprotocol carries a refresh token",
            Join(TranscriberAuth.TokenProtocols(Access, Id)).Contains("refresh-token").ToString(), "False");
        yield return ("an access token that is not an HTTP token → no subprotocols",
            Join(TranscriberAuth.TokenProtocols("a b", Id)), "null");
        yield return ("an id token that is not an HTTP token → no subprotocols",
            Join(TranscriberAuth.TokenProtocols(Access, "x,y")), "null");
        yield return ("no access token → no subprotocols", Join(TranscriberAuth.TokenProtocols("", Id)), "null");

        yield return ("plan: subprotocols only, for a transcriber that reads them",
            Plan(TokenProtocolSupport.Supported), "Subprotocols");
        yield return ("plan: subprotocols only, when the capability check got no answer",
            Plan(TokenProtocolSupport.Unknown), "Subprotocols");
        yield return ("plan: the query string only for a transcriber that answered 401",
            Plan(TokenProtocolSupport.Unsupported), "QueryString");

        const string document = "{\"tokenProtocol\":\"lma-transcriber\"}";
        yield return ("capabilities 200 naming lma-transcriber → supported", Support(200, document), "Supported");
        yield return ("capabilities 401 → unsupported", Support(401, null), "Unsupported");
        foreach (var status in new[] { 403, 404, 429, 500, 502, 503, 504 })
        {
            yield return ($"capabilities {status} → no answer", Support(status, null), "Unknown");
        }
        yield return ("capabilities: no response (network error, timeout) → no answer", Support(null, null), "Unknown");
        yield return ("capabilities 200 that is not the document → no answer", Support(200, "<html>"), "Unknown");
        yield return ("capabilities 200 naming another protocol → no answer",
            Support(200, "{\"tokenProtocol\":\"other\"}"), "Unknown");
        yield return ("capabilities URL is beside the WebSocket path, over HTTPS",
            TranscriberAuth.CapabilitiesUri("wss://x.cloudfront.net/api/v1/ws?x=1")?.AbsoluteUri ?? "null",
            "https://x.cloudfront.net/api/v1/capabilities");
        yield return ("capabilities URL over HTTP for ws://",
            TranscriberAuth.CapabilitiesUri("ws://localhost:8080/api/v1/ws")?.AbsoluteUri ?? "null",
            "http://localhost:8080/api/v1/capabilities");
        yield return ("no capabilities URL for an endpoint that is not ws:// or wss://",
            TranscriberAuth.CapabilitiesUri("https://x/api/v1/ws")?.AbsoluteUri ?? "null", "null");

        const string endpoint = "wss://x.cloudfront.net/api/v1/ws";
        TranscriberAuth.ResetSupportCache();
        var start = DateTimeOffset.UtcNow;
        TranscriberAuth.RememberSupport(TokenProtocolSupport.Unknown, endpoint, start);
        yield return ("no answer is not kept",
            TranscriberAuth.CachedSupport(endpoint, start)?.ToString() ?? "null", "null");
        TranscriberAuth.RememberSupport(TokenProtocolSupport.Unsupported, endpoint, start);
        yield return ("an answer is kept for a while",
            TranscriberAuth.CachedSupport(endpoint, start.AddSeconds(299))?.ToString() ?? "null", "Unsupported");
        yield return ("then asked again",
            TranscriberAuth.CachedSupport(endpoint, start.AddSeconds(300))?.ToString() ?? "null", "null");
        TranscriberAuth.ResetSupportCache();

        yield return ("subprotocol URI carries no token",
            TranscriberAuth.UpgradeUri("wss://x.cloudfront.net/api/v1/ws", TokenTransport.Subprotocols, Access, Id)
                .AbsoluteUri, "wss://x.cloudfront.net/api/v1/ws");
        yield return ("query string URI carries the tokens",
            TranscriberAuth.UpgradeUri("wss://x.cloudfront.net/api/v1/ws", TokenTransport.QueryString, Access, Id)
                .AbsoluteUri,
            $"wss://x.cloudfront.net/api/v1/ws?authorization=Bearer%20{Access}&id_token={Id}");

        var supported = TranscriberAuth.ConnectPlan(TokenProtocolSupport.Supported);
        var unknown = TranscriberAuth.ConnectPlan(TokenProtocolSupport.Unknown);
        yield return ("subprotocols accepted → no second connection",
            Drive(supported, _ => false), "Subprotocols -> open via Subprotocols");
        // A connection to a transcriber that reads subprotocols can fail before
        // it opens too (an expired token, a rate limit, a dropped network, a
        // CloudFront 502): the tokens are not then put in the URL.
        yield return ("subprotocols refused before open → no query string connection",
            Drive(supported, _ => true), "Subprotocols -> failed: Subprotocols refused");
        yield return ("no capability answer, subprotocols refused → no query string connection",
            Drive(unknown, _ => true), "Subprotocols -> failed: Subprotocols refused");
        yield return ("query-only plan refused → no further connection",
            Drive(TranscriberAuth.ConnectPlan(TokenProtocolSupport.Unsupported), _ => true),
            "QueryString -> failed: QueryString refused");
        yield return ("a connection that opened is not retried by the plan",
            (TranscriberAuth.NextAttempt(supported, 0, opened: true) is null).ToString(), "True");

        var withTokens = "WebSocketException: offered lma-transcriber.access-token." + Access
            + ", lma-transcriber.id-token." + Id + ", lma-transcriber.refresh-token.opaque.value_1 failed";
        var scrubbed = TranscriberAuth.RedactTokens(withTokens);
        yield return ("redaction removes subprotocol tokens", (scrubbed.Contains("eyJ") || scrubbed.Contains("opaque"))
            .ToString(), "False");
        yield return ("redaction keeps which subprotocol it was",
            scrubbed,
            "WebSocketException: offered lma-transcriber.access-token.<redacted>, "
            + "lma-transcriber.id-token.<redacted>, lma-transcriber.refresh-token.<redacted> failed");
        yield return ("redaction leaves lma-transcriber itself",
            TranscriberAuth.RedactTokens("answered lma-transcriber"), "answered lma-transcriber");
    }
}
