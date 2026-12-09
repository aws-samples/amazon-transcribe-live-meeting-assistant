using System.Net;
using System.Net.Http;
using System.Net.WebSockets;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace LMA;

/// <summary>How a connection to the transcriber carries the Cognito tokens.</summary>
public enum TokenTransport
{
    /// <summary>As WebSocket subprotocol values; the upgrade URL carries no token.</summary>
    Subprotocols,
    /// <summary>As the `authorization` / `id_token` query parameters, which every transcriber accepts.</summary>
    QueryString,
}

/// <summary>
/// Whether the transcriber reads tokens from subprotocols, from its capabilities
/// document (TranscriberAuth.TokenProtocolSupportAsync).
/// </summary>
public enum TokenProtocolSupport
{
    /// <summary>It answered 200 naming `lma-transcriber`.</summary>
    Supported,
    /// <summary>It answered 401: a transcriber that predates the capabilities route authenticates every path, that one included.</summary>
    Unsupported,
    /// <summary>No answer: a network error, a timeout, a rate limit, a server or CloudFront error. A transcriber that reads subprotocols can give any of these.</summary>
    Unknown,
}

/// <summary>
/// How every socket this client opens to the transcriber (audio, video, the
/// consent-settings request) presents its tokens.
///
/// The transcriber sits behind a CloudFront distribution whose origin request
/// policy forwards only a fixed list of headers, so an `authorization` header
/// does not reach it. It reads the tokens from WebSocket subprotocols
/// (docs/websocket-streaming-api.md, section 4): the client offers
///
///   lma-transcriber
///   lma-transcriber.access-token.&lt;access token&gt;
///   lma-transcriber.id-token.&lt;id token&gt;        (when there is one)
///
/// in the `Sec-WebSocket-Protocol` header, and the server answers with
/// `lma-transcriber`. The upgrade URL then carries no token, so the request
/// line that access logs record carries none either.
///
/// The app is installed separately from the stack and can be newer than its
/// transcriber, so before each connect it asks the transcriber what it
/// supports, with an unauthenticated GET of `/api/v1/capabilities` beside the
/// WebSocket path (TokenProtocolSupportAsync). Only a 401 from that path, which
/// is what a transcriber without the route answers, puts the tokens in the
/// query string. Any other outcome leaves them in the subprotocols, and a
/// connection that fails is retried the same way: an expired token, a rate
/// limit, a dropped network or a CloudFront 502 fails a connection to any
/// transcriber, so it is never a reason to put a token in the URL.
///
/// The server's answer needs no check of its own: ClientWebSocket fails the
/// handshake when a server answers with a subprotocol that was not offered, and
/// `lma-transcriber` is offered. A connection that opens has authenticated,
/// whatever it answered.
///
/// Ported to macOS as TranscriberAuth.swift.
/// </summary>
public static class TranscriberAuth
{
    /// <summary>The subprotocol the transcriber answers with when the tokens are offered as subprotocols.</summary>
    public const string TokenProtocol = "lma-transcriber";

    // A subprotocol value must be an HTTP token. Cognito's tokens are base64url
    // segments joined by dots, which are.
    private static readonly Regex ProtocolSafe = new("^[A-Za-z0-9._~-]+$", RegexOptions.CultureInvariant);

    /// <summary>
    /// The subprotocols that carry `access` and, when present, `idToken`, in the
    /// order they are offered; null when a token cannot be carried that way
    /// (empty, or a character that is not allowed in a subprotocol value).
    /// </summary>
    public static IReadOnlyList<string>? TokenProtocols(string access, string idToken)
    {
        if (string.IsNullOrEmpty(access) || !ProtocolSafe.IsMatch(access)) return null;
        if (!string.IsNullOrEmpty(idToken) && !ProtocolSafe.IsMatch(idToken)) return null;
        var protocols = new List<string> { TokenProtocol, $"{TokenProtocol}.access-token.{access}" };
        if (!string.IsNullOrEmpty(idToken)) protocols.Add($"{TokenProtocol}.id-token.{idToken}");
        return protocols;
    }

    /// <summary>
    /// The connections one connect attempt may make, in order: the query string
    /// only for a transcriber that answered that it does not read subprotocols,
    /// otherwise the subprotocols. One connection either way: a connection that
    /// fails is not followed by one in the other form.
    /// </summary>
    public static IReadOnlyList<TokenTransport> ConnectPlan(TokenProtocolSupport support) =>
        support == TokenProtocolSupport.Unsupported
            ? new[] { TokenTransport.QueryString }
            : new[] { TokenTransport.Subprotocols };

    /// <summary>
    /// After the connection at `failedAt` in `plan` failed: the index of the one
    /// to make next, or null to give up on this attempt. A connection that
    /// opened and later dropped is not retried here (`opened`): that is a
    /// reconnect, which starts a new plan.
    /// </summary>
    public static int? NextAttempt(IReadOnlyList<TokenTransport> plan, int failedAt, bool opened) =>
        !opened && failedAt + 1 < plan.Count ? failedAt + 1 : null;

    /// <summary>
    /// The upgrade URI for `endpoint`: as it is for the subprotocol form, with
    /// the tokens added to its query for the query string form. The refresh
    /// token is never sent: the server only copies it onto its events, and has
    /// no consumer for it.
    /// </summary>
    public static Uri UpgradeUri(string endpoint, TokenTransport transport, string access, string idToken)
    {
        if (transport == TokenTransport.Subprotocols) return new Uri(endpoint);
        var builder = new UriBuilder(endpoint);
        var query = new StringBuilder(builder.Query.TrimStart('?'));
        void AddParam(string k, string v)
        {
            if (query.Length > 0) query.Append('&');
            query.Append(Uri.EscapeDataString(k)).Append('=').Append(Uri.EscapeDataString(v));
        }
        AddParam("authorization", $"Bearer {access}");
        if (!string.IsNullOrEmpty(idToken)) AddParam("id_token", idToken);
        builder.Query = query.ToString();
        return builder.Uri;
    }

    /// <summary>
    /// Offer the subprotocols (subprotocol form), and set the auth headers in
    /// either form: CloudFront does not forward them, but they let the same
    /// client authenticate when pointed straight at the origin.
    /// </summary>
    public static void Apply(ClientWebSocket ws, TokenTransport transport, string access, string idToken)
    {
        if (transport == TokenTransport.Subprotocols)
        {
            // Without a token that can be a subprotocol, only lma-transcriber is
            // offered, and the transcriber refuses the connection: the token is
            // not moved to the URL.
            foreach (var protocol in TokenProtocols(access, idToken) ?? new[] { TokenProtocol })
            {
                ws.Options.AddSubProtocol(protocol);
            }
        }
        try
        {
            ws.Options.SetRequestHeader("authorization", $"Bearer {access}");
            if (!string.IsNullOrEmpty(idToken)) ws.Options.SetRequestHeader("id_token", idToken);
        }
        catch { /* some headers are restricted; the subprotocols or the query carry the auth anyway */ }
    }

    /// <summary>
    /// Run `attempt` for each connection of `plan` until one succeeds, moving to
    /// the next only as NextAttempt allows and never after `ct` is cancelled.
    /// The last failure is rethrown. Separate from the socket so `--selftest`
    /// can drive the fallback without a network.
    /// </summary>
    public static async Task<(T Result, TokenTransport Transport)> RunPlanAsync<T>(
        IReadOnlyList<TokenTransport> plan, Func<TokenTransport, Task<T>> attempt, CancellationToken ct)
    {
        for (int i = 0; ; i++)
        {
            try
            {
                return (await attempt(plan[i]).ConfigureAwait(false), plan[i]);
            }
            catch when (!ct.IsCancellationRequested && NextAttempt(plan, i, opened: false) != null)
            {
                // Fall through to the next connection of the plan.
            }
        }
    }

    /// <summary>
    /// How long an answer from the capabilities document is kept, so that a
    /// stack update or rollback is seen within minutes.
    /// </summary>
    public static readonly TimeSpan SupportCacheDuration = TimeSpan.FromMinutes(5);

    /// <summary>
    /// The capabilities document beside a WebSocket endpoint:
    /// `wss://host/api/v1/ws` -> `https://host/api/v1/capabilities`. null for an
    /// endpoint that is not a ws:// or wss:// URL.
    /// </summary>
    public static Uri? CapabilitiesUri(string endpoint)
    {
        if (!Uri.TryCreate(endpoint, UriKind.Absolute, out var uri)) return null;
        string scheme;
        if (uri.Scheme == "wss") scheme = "https";
        else if (uri.Scheme == "ws") scheme = "http";
        else return null;
        var path = uri.AbsolutePath;
        var slash = path.LastIndexOf('/');
        var builder = new UriBuilder(uri)
        {
            Scheme = scheme,
            Port = uri.IsDefaultPort ? -1 : uri.Port,
            Path = (slash >= 0 ? path[..slash] : "") + "/capabilities",
            Query = "",
            Fragment = "",
        };
        return builder.Uri;
    }

    /// <summary>
    /// What a response from the capabilities path says: 200 naming
    /// `lma-transcriber` is support, 401 is its absence, anything else
    /// (including no response, `status` null) is no answer.
    /// </summary>
    public static TokenProtocolSupport SupportFrom(int? status, string? body)
    {
        if (status == 401) return TokenProtocolSupport.Unsupported;
        if (status != 200 || string.IsNullOrEmpty(body)) return TokenProtocolSupport.Unknown;
        try
        {
            using var doc = JsonDocument.Parse(body);
            return doc.RootElement.ValueKind == JsonValueKind.Object
                && doc.RootElement.TryGetProperty("tokenProtocol", out var value)
                && value.ValueKind == JsonValueKind.String
                && value.GetString() == TokenProtocol
                ? TokenProtocolSupport.Supported
                : TokenProtocolSupport.Unknown;
        }
        catch (JsonException)
        {
            return TokenProtocolSupport.Unknown;
        }
    }

    private static readonly object CacheLock = new();
    private static readonly Dictionary<string, (TokenProtocolSupport Support, DateTimeOffset At)> SupportCache = new();

    /// <summary>The answer kept for `endpoint`, if it is recent enough.</summary>
    public static TokenProtocolSupport? CachedSupport(string endpoint, DateTimeOffset now)
    {
        lock (CacheLock)
        {
            return SupportCache.TryGetValue(endpoint, out var entry) && now - entry.At < SupportCacheDuration
                ? entry.Support
                : null;
        }
    }

    /// <summary>Keep an answer; Unknown is not one, and is asked again next time.</summary>
    public static void RememberSupport(TokenProtocolSupport support, string endpoint, DateTimeOffset now)
    {
        if (support == TokenProtocolSupport.Unknown) return;
        lock (CacheLock) { SupportCache[endpoint] = (support, now); }
    }

    /// <summary>For `--selftest`: forget every answer.</summary>
    public static void ResetSupportCache()
    {
        lock (CacheLock) { SupportCache.Clear(); }
    }

    // One client for every capability check; each request has its own timeout.
    private static readonly HttpClient CapabilitiesClient = new(new HttpClientHandler { UseCookies = false })
    {
        Timeout = Timeout.InfiniteTimeSpan,
    };

    /// <summary>
    /// Whether the transcriber at `endpoint` reads tokens from subprotocols,
    /// from an unauthenticated GET of its capabilities document: no token is
    /// sent. An answer is kept for SupportCacheDuration.
    /// </summary>
    public static async Task<TokenProtocolSupport> TokenProtocolSupportAsync(
        string endpoint, CancellationToken ct, TimeSpan? timeout = null)
    {
        var cached = CachedSupport(endpoint, DateTimeOffset.UtcNow);
        if (cached != null) return cached.Value;
        var uri = CapabilitiesUri(endpoint);
        if (uri == null) return TokenProtocolSupport.Unknown;
        var answer = TokenProtocolSupport.Unknown;
        try
        {
            using var timed = CancellationTokenSource.CreateLinkedTokenSource(ct);
            timed.CancelAfter(timeout ?? TimeSpan.FromSeconds(3));
            using var request = new HttpRequestMessage(HttpMethod.Get, uri);
            request.Headers.CacheControl = new System.Net.Http.Headers.CacheControlHeaderValue { NoCache = true };
            using var response = await CapabilitiesClient.SendAsync(request, timed.Token).ConfigureAwait(false);
            var status = (int)response.StatusCode;
            var body = status == (int)HttpStatusCode.OK
                ? await response.Content.ReadAsStringAsync(timed.Token).ConfigureAwait(false)
                : null;
            answer = SupportFrom(status, body);
        }
        catch (Exception) when (!ct.IsCancellationRequested)
        {
            answer = TokenProtocolSupport.Unknown;   // a network error or a timeout
        }
        RememberSupport(answer, endpoint, DateTimeOffset.UtcNow);
        return answer;
    }

    /// <summary>
    /// Open a socket to the transcriber as ConnectPlan says, from what
    /// TokenProtocolSupportAsync answered. `configure` runs on
    /// each new ClientWebSocket before it connects. A failure is a
    /// TranscriberConnectException carrying the HTTP status of the last
    /// connection, when it got one.
    /// </summary>
    public static async Task<(ClientWebSocket Socket, TokenTransport Transport)> ConnectAsync(
        string endpoint, string access, string idToken, CancellationToken ct,
        Action<ClientWebSocket>? configure = null)
    {
        var support = await TokenProtocolSupportAsync(endpoint, ct).ConfigureAwait(false);
        var plan = ConnectPlan(support);
        return await RunPlanAsync(plan, async transport =>
        {
            var ws = new ClientWebSocket();
            configure?.Invoke(ws);
            Apply(ws, transport, access, idToken);
            try
            {
                await ws.ConnectAsync(UpgradeUri(endpoint, transport, access, idToken), ct).ConfigureAwait(false);
                return ws;
            }
            catch (Exception err)
            {
                int? status = null;
                try
                {
                    var code = (int)ws.HttpStatusCode;
                    if (code != 0) status = code;   // 0 = never reached an HTTP response
                }
                catch { /* not collected */ }
                ws.Dispose();
                if (err is OperationCanceledException) throw;
                throw new TranscriberConnectException(status, err);
            }
        }, ct).ConfigureAwait(false);
    }

    /// <summary>
    /// Strip tokens out of text destined for a log: subprotocol values that
    /// carry one, and anything JWT-shaped.
    ///
    /// A handshake error can embed the request URL, which carries the tokens in
    /// the query string form, so text from one is passed through this before it
    /// is printed. Redacting only the token keeps the rest of the diagnostic
    /// (host, path, error code) intact, and catches the percent-encoded
    /// `Bearer%20eyJ…` form too (base64url characters and '.' survive
    /// percent-encoding unchanged). Cognito access and id tokens are JWTs,
    /// hence matching on that shape.
    /// </summary>
    public static string RedactTokens(string text)
    {
        var withoutProtocols = Regex.Replace(text, @"lma-transcriber\.(access|id|refresh)-token\.[A-Za-z0-9._~%-]+",
                                             "lma-transcriber.$1-token.<redacted>");
        // header.payload.signature — base64url segments, header always "eyJ…".
        return Regex.Replace(withoutProtocols, "eyJ[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+",
                             "<redacted-jwt>");
    }
}

/// <summary>
/// A failed connection to the transcriber: the inner exception's message, and
/// the HTTP status of the upgrade response when there was one (a 401 is read
/// from it rather than from the message).
/// </summary>
public sealed class TranscriberConnectException : Exception
{
    public int? HttpStatus { get; }

    public TranscriberConnectException(int? httpStatus, Exception inner) : base(inner.Message, inner)
    {
        HttpStatus = httpStatus;
    }
}
