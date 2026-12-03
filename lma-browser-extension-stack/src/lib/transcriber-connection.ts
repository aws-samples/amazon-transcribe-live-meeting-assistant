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
 * its transcriber. A transcriber that predates this form refuses such a
 * connection before it opens; the next connection then carries the tokens in
 * the query string, which every transcriber accepts, and the one after that
 * offers the subprotocols again. The audio connection and the consent settings
 * request retry at once; the screen video connection retries on its own
 * schedule.
 *
 * Nothing here logs a URL or a subprotocol: both can carry a token.
 */

export type TranscriberTokens = { access_token?: string, id_token?: string, refresh_token?: string };

/** The subprotocol a transcriber that accepts tokens as subprotocols answers with. */
export const TOKEN_PROTOCOL = 'lma-transcriber';

// A subprotocol value must be an HTTP token. Cognito's tokens are base64url
// segments joined by dots, which are.
const PROTOCOL_SAFE = /^[A-Za-z0-9._~-]+$/;

/** The transcriber's upgrade URL with the tokens in the query string, the way every transcriber accepts them. */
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

/** One connection's way of passing the tokens, and whether it opened. */
export type TranscriberConnection = {
  url: string,
  protocols: string[] | undefined,
  viaProtocol: boolean,
  opened: boolean,
};

// Shared by every connection the panel opens to the transcriber: set when a
// connection that offered the tokens as subprotocols closed without opening.
const transport = { useQuery: false };

/** How to open the next connection: with the tokens as subprotocols unless the last such connection failed. */
export const transcriberConnection = (endpoint: string, tokens: TranscriberTokens): TranscriberConnection => {
  const protocols = transport.useQuery ? null : transcriberProtocols(tokens);
  if (protocols) return { url: endpoint, protocols, viaProtocol: true, opened: false };
  return { url: transcriberUrl(endpoint, tokens), protocols: undefined, viaProtocol: false, opened: false };
};

/** Record that a connection from transcriberConnection opened. */
export const transcriberConnectionOpened = (connection: TranscriberConnection | null | undefined): void => {
  if (!connection) return;
  // eslint-disable-next-line no-param-reassign
  connection.opened = true;
  if (!connection.viaProtocol) transport.useQuery = false;
};

/**
 * Record that a connection from transcriberConnection closed. True when it
 * offered the subprotocols and never opened, so that the caller retries, and
 * the retry carries the tokens in the query string.
 */
export const transcriberConnectionClosed = (connection: TranscriberConnection | null | undefined): boolean => {
  if (!connection || connection.opened) return false;
  transport.useQuery = connection.viaProtocol;
  return connection.viaProtocol;
};

/** Whether a connection that has not closed yet would be retried if it closed now. */
export const transcriberConnectionWouldRetry = (connection: TranscriberConnection | null | undefined): boolean =>
  Boolean(connection && connection.viaProtocol && !connection.opened);

/** For tests: start again from the subprotocols. */
export const resetTranscriberTransport = (): void => {
  transport.useQuery = false;
};

/**
 * A WebSocket to the transcriber, opened as transcriberConnection says, whose
 * open and close are recorded. The caller retries a refused connection.
 */
export const openTranscriberSocket = (
  endpoint: string,
  tokens: TranscriberTokens,
  WebSocketClass: typeof WebSocket = WebSocket,
): WebSocket => {
  const connection = transcriberConnection(endpoint, tokens);
  let socket: WebSocket;
  try {
    socket = connection.protocols
      ? new WebSocketClass(connection.url, connection.protocols)
      : new WebSocketClass(connection.url);
  } catch {
    // The browser's message quotes the URL or subprotocol it refused.
    throw new Error('The transcriber connection could not be created.');
  }
  socket.addEventListener('open', () => transcriberConnectionOpened(connection));
  socket.addEventListener('close', () => { transcriberConnectionClosed(connection); });
  return socket;
};
