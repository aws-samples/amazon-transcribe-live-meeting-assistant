/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * How the extension passes the user's tokens to the WebSocket transcriber
 * (docs/websocket-streaming-api.md, section 4).
 *
 * A browser WebSocket cannot set request headers, but it can offer
 * subprotocols, so the tokens are offered as subprotocol values and the upgrade
 * URL carries none. The transcriber answers with `lma-transcriber`, which is
 * always offered first, so the browser accepts the answer.
 *
 * The extension is installed separately from the stack and can be newer than
 * its transcriber, so before it connects it asks the transcriber what it
 * supports, with an unauthenticated GET of `/api/v1/capabilities` beside the
 * WebSocket path (tokenProtocolSupport). A transcriber that reads subprotocols
 * answers 200 naming `lma-transcriber`; one that predates them has no such
 * route and answers 401, as it does any request without a token. Only that 401
 * puts the tokens in the query string, which every transcriber accepts. Every
 * other outcome (a network error, a timeout, a rate limit, a 5xx from the
 * transcriber or CloudFront) leaves the tokens in the subprotocols. A
 * connection that fails is never what moves them to the URL: an expired token,
 * a rate limit or a dropped network fails a connection to any transcriber.
 *
 * Nothing here logs a URL or a subprotocol: both can carry a token.
 */

export type TranscriberTokens = { access_token?: string, id_token?: string, refresh_token?: string };

/** The subprotocol a transcriber that accepts tokens as subprotocols answers with. */
export const TOKEN_PROTOCOL = 'lma-transcriber';

// A subprotocol value must be an HTTP token. Cognito's tokens are base64url
// segments joined by dots, which are.
const PROTOCOL_SAFE = /^[A-Za-z0-9._~-]+$/;

/**
 * The transcriber's upgrade URL with the tokens in the query string, the way
 * every transcriber accepts them. Used only for a transcriber that answered that
 * it does not read them from subprotocols.
 */
export const transcriberUrl = (endpoint: string, tokens: TranscriberTokens): string => {
  const query = `authorization=${encodeURIComponent(`Bearer ${tokens.access_token ?? ''}`)}`
    + `&id_token=${encodeURIComponent(tokens.id_token ?? '')}&refresh_token=${encodeURIComponent(tokens.refresh_token ?? '')}`;
  return `${endpoint}${endpoint.includes('?') ? '&' : '?'}${query}`;
};

/** The subprotocols that carry the tokens, or null when one of them cannot be carried that way. */
export const transcriberProtocols = (tokens: TranscriberTokens): string[] | null => {
  const { access_token: access, id_token: id, refresh_token: refresh } = tokens;
  if (!access || !PROTOCOL_SAFE.test(access)) return null;
  if ((id && !PROTOCOL_SAFE.test(id)) || (refresh && !PROTOCOL_SAFE.test(refresh))) return null;
  const protocols = [TOKEN_PROTOCOL, `${TOKEN_PROTOCOL}.access-token.${access}`];
  if (id) protocols.push(`${TOKEN_PROTOCOL}.id-token.${id}`);
  if (refresh) protocols.push(`${TOKEN_PROTOCOL}.refresh-token.${refresh}`);
  return protocols;
};

/**
 * Whether the transcriber reads tokens from subprotocols: `supported` and
 * `unsupported` are its answers, `unknown` means no answer was had (a network
 * error, a timeout, a rate limit, a server or CloudFront error).
 */
export type TokenProtocolSupport = 'supported' | 'unsupported' | 'unknown';

/**
 * The capabilities document beside a WebSocket endpoint:
 * `wss://host/api/v1/ws` -> `https://host/api/v1/capabilities`. null for an
 * endpoint that is not a ws:// or wss:// URL.
 */
export const capabilitiesUrl = (endpoint: string): string | null => {
  let url: URL;
  try {
    url = new URL(endpoint);
  } catch {
    return null;
  }
  if (url.protocol !== 'wss:' && url.protocol !== 'ws:') return null;
  url.protocol = url.protocol === 'wss:' ? 'https:' : 'http:';
  url.pathname = `${url.pathname.replace(/\/[^/]*$/, '')}/capabilities`;
  url.search = '';
  url.hash = '';
  return url.toString();
};

/**
 * What a response from the capabilities path says. 401 is the answer of a
 * transcriber without the route (it authenticates every path it does not
 * exempt); a transcriber with it answers 200 and never 401. Anything else is
 * not an answer.
 */
export const supportFromResponse = (status: number, body: unknown): TokenProtocolSupport => {
  if (status === 401) return 'unsupported';
  if (status === 200 && (body as { tokenProtocol?: unknown } | null)?.tokenProtocol === TOKEN_PROTOCOL) {
    return 'supported';
  }
  return 'unknown';
};

/** How long an answer is kept, so that a stack update or a rollback is seen within minutes. */
export const SUPPORT_CACHE_MS = 5 * 60 * 1000;

// Answers per endpoint, shared by every connection the panel opens. `unknown` is never kept.
const supportCache = new Map<string, { support: TokenProtocolSupport, at: number }>();

/** For tests: forget every answer. */
export const resetTokenProtocolSupport = (): void => {
  supportCache.clear();
};

export type SupportCheckOptions = {
  fetchImpl?: typeof fetch,
  timeoutMs?: number,
  now?: () => number,
};

/**
 * Whether the transcriber at `endpoint` reads tokens from subprotocols, from
 * an unauthenticated GET of its capabilities document (no token is sent). An
 * answer is kept for SUPPORT_CACHE_MS; no answer is asked again next time.
 */
export const tokenProtocolSupport = async (
  endpoint: string,
  { fetchImpl = globalThis.fetch, timeoutMs = 5000, now = Date.now }: SupportCheckOptions = {},
): Promise<TokenProtocolSupport> => {
  const cached = supportCache.get(endpoint);
  if (cached && now() - cached.at < SUPPORT_CACHE_MS) return cached.support;
  const url = capabilitiesUrl(endpoint);
  if (!url || typeof fetchImpl !== 'function') return 'unknown';
  const controller = typeof AbortController === 'function' ? new AbortController() : undefined;
  const timer = setTimeout(() => controller?.abort(), timeoutMs);
  let support: TokenProtocolSupport = 'unknown';
  try {
    const response = await fetchImpl(url, {
      method: 'GET', cache: 'no-store', credentials: 'omit', signal: controller?.signal,
    });
    let body: unknown = null;
    if (response.status === 200) {
      try {
        body = await response.json();
      } catch {
        body = null;
      }
    }
    support = supportFromResponse(response.status, body);
  } catch {
    support = 'unknown';
  } finally {
    clearTimeout(timer);
  }
  if (support !== 'unknown') supportCache.set(endpoint, { support, at: now() });
  return support;
};

/** One connection's URL and subprotocols, for `new WebSocket`. */
export type TranscriberConnection = {
  url: string,
  protocols: string[] | undefined,
};

/**
 * How to open a connection to a transcriber whose support is `support`: the
 * tokens in the query string only when it answered that it does not read them
 * from subprotocols; otherwise as subprotocols, with the URL as it is. Without
 * a token that can be a subprotocol, only `lma-transcriber` is offered, and the
 * transcriber refuses the connection.
 */
export const transcriberConnection = (
  endpoint: string,
  tokens: TranscriberTokens,
  support: TokenProtocolSupport,
): TranscriberConnection => {
  if (support === 'unsupported') return { url: transcriberUrl(endpoint, tokens), protocols: undefined };
  return { url: endpoint, protocols: transcriberProtocols(tokens) ?? [TOKEN_PROTOCOL] };
};

/** Ask the transcriber what it supports (tokenProtocolSupport), then say how to connect to it. */
export const prepareTranscriberConnection = async (
  endpoint: string,
  tokens: TranscriberTokens,
  checkSupport: (endpoint: string) => Promise<TokenProtocolSupport> = tokenProtocolSupport,
): Promise<TranscriberConnection> => transcriberConnection(endpoint, tokens, await checkSupport(endpoint));

/** Create a WebSocket for a connection, without quoting its URL or subprotocols in an error. */
export const createTranscriberSocket = (
  connection: TranscriberConnection,
  WebSocketClass: typeof WebSocket = WebSocket,
): WebSocket => {
  try {
    return connection.protocols
      ? new WebSocketClass(connection.url, connection.protocols)
      : new WebSocketClass(connection.url);
  } catch {
    // The browser's message quotes the URL or subprotocol it refused.
    throw new Error('The transcriber connection could not be created.');
  }
};

/** A WebSocket to the transcriber, opened as prepareTranscriberConnection says. */
export const openTranscriberSocket = async (
  endpoint: string,
  tokens: TranscriberTokens,
  WebSocketClass: typeof WebSocket = WebSocket,
  checkSupport: (endpoint: string) => Promise<TokenProtocolSupport> = tokenProtocolSupport,
): Promise<WebSocket> => createTranscriberSocket(
  await prepareTranscriberConnection(endpoint, tokens, checkSupport),
  WebSocketClass,
);
