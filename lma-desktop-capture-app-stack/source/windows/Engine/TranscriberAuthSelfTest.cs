namespace LMA;

/// <summary>
/// `--selftest` cases for <see cref="TranscriberAuth"/>, as (name, got, want):
/// the subprotocols offered, when the query string is used instead, the
/// fallback from one to the other, and log redaction of both forms. No network:
/// the fallback is driven through RunPlanAsync with fake connections. macOS
/// TranscriberAuthSelfTest.swift checks the same behaviour.
/// </summary>
public static class TranscriberAuthSelfTest
{
    private const string Access = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig1";
    private const string Id = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ5In0.sig2";

    private static string Join(IEnumerable<string>? values) => values == null ? "null" : string.Join(" | ", values);
    private static string Plan(string access, string id) =>
        string.Join(",", TranscriberAuth.ConnectPlan(access, id));

    /// <summary>Run a plan whose connections fail as `fails` says; the transports tried, and the outcome.</summary>
    private static string Drive(IReadOnlyList<TokenTransport> plan, Func<TokenTransport, bool> fails,
                                bool cancelled = false)
    {
        var tried = new List<string>();
        using var cts = new CancellationTokenSource();
        if (cancelled) cts.Cancel();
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

        yield return ("plan: subprotocols, then the query string",
            Plan(Access, Id), "Subprotocols,QueryString");
        yield return ("plan: the query string only when a token cannot be a subprotocol",
            Plan("a b", Id), "QueryString");

        yield return ("subprotocol URI carries no token",
            TranscriberAuth.UpgradeUri("wss://x.cloudfront.net/api/v1/ws", TokenTransport.Subprotocols, Access, Id)
                .AbsoluteUri, "wss://x.cloudfront.net/api/v1/ws");
        yield return ("query string URI carries the tokens",
            TranscriberAuth.UpgradeUri("wss://x.cloudfront.net/api/v1/ws", TokenTransport.QueryString, Access, Id)
                .AbsoluteUri,
            $"wss://x.cloudfront.net/api/v1/ws?authorization=Bearer%20{Access}&id_token={Id}");

        var full = TranscriberAuth.ConnectPlan(Access, Id);
        yield return ("subprotocols accepted → no second connection",
            Drive(full, _ => false), "Subprotocols -> open via Subprotocols");
        yield return ("subprotocols refused before open → query string at once",
            Drive(full, t => t == TokenTransport.Subprotocols), "Subprotocols,QueryString -> open via QueryString");
        yield return ("both refused → the query string's failure is reported",
            Drive(full, _ => true), "Subprotocols,QueryString -> failed: QueryString refused");
        yield return ("query-only plan refused → no further connection",
            Drive(TranscriberAuth.ConnectPlan("a b", Id), _ => true), "QueryString -> failed: QueryString refused");
        yield return ("cancelled → no fallback connection",
            Drive(full, _ => true, cancelled: true), "Subprotocols -> failed: Subprotocols refused");
        yield return ("a connection that opened is not retried by the plan",
            (TranscriberAuth.NextAttempt(full, 0, opened: true) is null).ToString(), "True");
        yield return ("the next connect starts from the subprotocols again",
            Plan(Access, Id).Split(',')[0], "Subprotocols");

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
