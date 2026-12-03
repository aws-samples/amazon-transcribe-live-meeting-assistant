/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Tokens carried as WebSocket subprotocols.
 *
 * A browser's WebSocket API cannot set request headers, but it can offer
 * subprotocols, which reach the server in the `Sec-WebSocket-Protocol` request
 * header. A client may therefore send its tokens as subprotocol values instead
 * of the `authorization` / `id_token` / `refresh_token` query parameters, so that
 * the upgrade URL carries no token. It offers:
 *
 *   lma-transcriber                              (always, and first)
 *   lma-transcriber.access-token.<access token>
 *   lma-transcriber.id-token.<id token>          (optional)
 *   lma-transcriber.refresh-token.<refresh token> (optional)
 *
 * The server answers with `lma-transcriber` and never with a value that carries
 * a token. The query parameters and headers are still accepted, and are read
 * first, so existing clients are unchanged. See
 * docs/websocket-streaming-api.md, section 4.
 *
 * A client that may meet a transcriber deployed before this form (the browser
 * extension and the Desktop Capture Apps, which are installed separately from
 * the stack) asks first, with an unauthenticated GET of CAPABILITIES_PATH. This
 * server answers 200 with CAPABILITIES; an older one has no such route and
 * answers 401, as it does every request without a token. A client puts its
 * tokens in the query string only after a 401 from that path, never after a
 * connection that failed.
 */

/** The subprotocol the server selects when a client offers its tokens this way. */
export const TOKEN_PROTOCOL = 'lma-transcriber';

const PREFIXES = {
    access: `${TOKEN_PROTOCOL}.access-token.`,
    id: `${TOKEN_PROTOCOL}.id-token.`,
    refresh: `${TOKEN_PROTOCOL}.refresh-token.`,
} as const;

export type ProtocolTokens = {
    access?: string;
    id?: string;
    refresh?: string;
};

/** The subprotocols a request offers, in order, from its `Sec-WebSocket-Protocol` header(s). */
export const offeredProtocols = (header: string | string[] | undefined): string[] =>
    (Array.isArray(header) ? header : [header ?? ''])
        .flatMap((value) => value.split(','))
        .map((value) => value.trim())
        .filter((value) => value.length > 0);

/** The tokens a request offers as subprotocols; the first value of each kind is used. */
export const tokensFromProtocols = (header: string | string[] | undefined): ProtocolTokens => {
    const tokens: ProtocolTokens = {};
    for (const value of offeredProtocols(header)) {
        for (const [kind, prefix] of Object.entries(PREFIXES) as Array<[keyof ProtocolTokens, string]>) {
            if (tokens[kind] === undefined && value.startsWith(prefix) && value.length > prefix.length) {
                tokens[kind] = value.slice(prefix.length);
            }
        }
    }
    return tokens;
};

/** Whether a subprotocol value carries a token. */
const carriesToken = (value: string): boolean => value.startsWith(`${TOKEN_PROTOCOL}.`);

/**
 * The subprotocol the server answers with (ws's `handleProtocols`):
 * `lma-transcriber` when offered; otherwise, as ws does by default, the first
 * one offered -- but never a value that carries a token. `false` answers with
 * none.
 */
export const selectProtocol = (protocols: Set<string>): string | false => {
    if (protocols.has(TOKEN_PROTOCOL)) {
        return TOKEN_PROTOCOL;
    }
    for (const value of protocols) {
        if (!carriesToken(value)) {
            return value;
        }
    }
    return false;
};

/**
 * The path a client reads CAPABILITIES from, beside the WebSocket route
 * (/api/v1/ws), so that it reaches the server through the CloudFront
 * distribution and the load balancer's /api/v1/* rule. It is answered without
 * a token (request-auth.ts) and is still rate limited.
 */
export const CAPABILITIES_PATH = '/api/v1/capabilities';

/** What the server says it supports: the subprotocol it answers with when the tokens are offered as subprotocols. */
export const CAPABILITIES = { tokenProtocol: TOKEN_PROTOCOL } as const;

/** The minimal reply surface the capabilities route needs, so tests can drive it without a server. */
type CapabilitiesReply = {
    header(name: string, value: string): CapabilitiesReply;
    send(payload: unknown): unknown;
};

/**
 * Answer a GET of CAPABILITIES_PATH. The document is the same for every caller
 * and names no user, so any origin may read it (the browser extension reads it
 * from its own origin), and it is never cached, so a client sees a stack
 * update or a rollback at once.
 */
export const sendCapabilities = (reply: CapabilitiesReply): unknown =>
    reply
        .header('Cache-Control', 'no-store')
        .header('Access-Control-Allow-Origin', '*')
        .send(CAPABILITIES);

/** The @fastify/websocket plugin options the server registers with. */
export const WEBSOCKET_PLUGIN_OPTIONS = { options: { handleProtocols: selectProtocol } };
