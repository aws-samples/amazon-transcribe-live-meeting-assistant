using System.Net.WebSockets;
using System.Text;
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
/// A transcriber deployed before it read subprotocols refuses such a request
/// with 401. So a connect attempt is a plan of up to two connections: the
/// subprotocol form, then, only if that one fails before the socket opens, the
/// query string form, at once. The next connect starts from the subprotocols
/// again, so a client updated before its stack moves over when the stack does.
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
    // segments joined by dots, which are; anything else goes on the query string.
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

    /// <summary>The connections one connect attempt may make, in order.</summary>
    public static IReadOnlyList<TokenTransport> ConnectPlan(string access, string idToken) =>
        TokenProtocols(access, idToken) != null
            ? new[] { TokenTransport.Subprotocols, TokenTransport.QueryString }
            : new[] { TokenTransport.QueryString };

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
            foreach (var protocol in TokenProtocols(access, idToken) ?? Array.Empty<string>())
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
    /// Open a socket to the transcriber as ConnectPlan says. `configure` runs on
    /// each new ClientWebSocket before it connects. A failure is a
    /// TranscriberConnectException carrying the HTTP status of the last
    /// connection, when it got one.
    /// </summary>
    public static async Task<(ClientWebSocket Socket, TokenTransport Transport)> ConnectAsync(
        string endpoint, string access, string idToken, CancellationToken ct,
        Action<ClientWebSocket>? configure = null)
    {
        var plan = ConnectPlan(access, idToken);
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
