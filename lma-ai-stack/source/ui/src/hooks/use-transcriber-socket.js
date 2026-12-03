/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { useCallback, useEffect, useRef } from 'react';
import * as ReactUseWebSocket from 'react-use-websocket';
import { fetchAuthSession } from 'aws-amplify/auth';
import { ConsoleLogger } from 'aws-amplify/utils';

import { createTranscriberStream } from '../components/stream-audio/transcriber-stream';

// react-use-websocket ships a CJS bundle. Vite 8 / rolldown exports the CJS
// module.exports OBJECT as the ESM default (a "double-wrapped default"), so the
// hook is not the default itself but one level in. Unwrap to whichever level is
// actually the function, so this works whichever interop the bundler applies.
// Getting it wrong leaves useWebSocket undefined, and calling it throws during
// render, which blanks the page. This hook is the only place the library is
// imported.
const useWebSocket =
  typeof ReactUseWebSocket.default === 'function' ? ReactUseWebSocket.default : ReactUseWebSocket.default.default;

const logger = new ConsoleLogger('useTranscriberSocket');

/**
 * The transcriber's upgrade URL with the tokens in the query string, the way
 * every transcriber accepts them. The refresh token is not available from
 * Amplify v6 and the transcriber does not need it.
 */
export const transcriberUrl = (endpoint, accessToken, idToken) => {
  const query =
    `authorization=${encodeURIComponent(`Bearer ${accessToken}`)}` +
    `&id_token=${encodeURIComponent(idToken)}&refresh_token=`;
  return `${endpoint}${endpoint.includes('?') ? '&' : '?'}${query}`;
};

/**
 * The subprotocol a transcriber that accepts tokens as subprotocols answers
 * with (docs/websocket-streaming-api.md, section 4). A browser WebSocket cannot
 * set headers, but it can offer subprotocols, so the tokens are offered as
 * subprotocol values and the upgrade URL carries none.
 */
export const TOKEN_PROTOCOL = 'lma-transcriber';

// A subprotocol value must be an HTTP token; Cognito's JWTs are base64url
// segments joined by dots, which are.
const PROTOCOL_SAFE = /^[A-Za-z0-9._~-]+$/;

/** The subprotocols that carry the tokens, or null when one cannot be carried that way. */
export const transcriberProtocols = (accessToken, idToken) => {
  if (!accessToken || !PROTOCOL_SAFE.test(accessToken) || (idToken && !PROTOCOL_SAFE.test(idToken))) {
    return null;
  }
  const protocols = [TOKEN_PROTOCOL, `${TOKEN_PROTOCOL}.access-token.${accessToken}`];
  if (idToken) protocols.push(`${TOKEN_PROTOCOL}.id-token.${idToken}`);
  return protocols;
};

// Shared by every connection the page opens to the transcriber. Set when a
// connection that offered the tokens as subprotocols closed without opening,
// as it does against a transcriber not yet updated to accept them (during a
// stack update, or after one rolled back): the next connection then uses the
// query string, and the one after that tries the subprotocols again.
const transport = { useQuery: false };

/**
 * How to open the next connection: `{ url, protocols }` for `new WebSocket`,
 * with the tokens as subprotocols unless the last such connection failed.
 */
export const transcriberConnection = (endpoint, accessToken, idToken) => {
  const protocols = transport.useQuery ? null : transcriberProtocols(accessToken, idToken);
  if (protocols) return { url: endpoint, protocols, viaProtocol: true, opened: false };
  return {
    url: transcriberUrl(endpoint, accessToken, idToken),
    protocols: undefined,
    viaProtocol: false,
    opened: false,
  };
};

/** Record that a connection from transcriberConnection opened. */
export const transcriberConnectionOpened = (connection) => {
  if (!connection) return;
  // eslint-disable-next-line no-param-reassign
  connection.opened = true;
  if (!connection.viaProtocol) transport.useQuery = false;
};

/** Record that a connection from transcriberConnection closed. */
export const transcriberConnectionClosed = (connection) => {
  if (!connection || connection.opened) return;
  // Closed before it opened: switch to the other way of passing the tokens.
  transport.useQuery = connection.viaProtocol;
};

/** For tests: start again from the subprotocols. */
export const resetTranscriberTransport = () => {
  transport.useQuery = false;
};

/** A WebSocket to the transcriber, opened as transcriberConnection says and recorded. */
export const openTranscriberSocket = (endpoint, accessToken, idToken, WebSocketClass = window.WebSocket) => {
  const connection = transcriberConnection(endpoint, accessToken, idToken);
  const socket = connection.protocols
    ? new WebSocketClass(connection.url, connection.protocols)
    : new WebSocketClass(connection.url);
  socket.addEventListener('open', () => transcriberConnectionOpened(connection));
  socket.addEventListener('close', () => transcriberConnectionClosed(connection));
  return socket;
};

/** 1 s, 2 s, 4 s, then every 5 s: soon enough that little audio is lost to a short drop. */
export const reconnectInterval = (attempt) => Math.min(1000 * 2 ** attempt, 5000);

/**
 * The page's connection to the WebSocket transcriber, and the meeting streamed
 * over it (see transcriber-stream.js). Reconnects on any close, with tokens
 * fetched for each connection, so a reconnect after the tokens held by the app
 * have expired still authenticates. Tokens are not passed as the hook's query
 * parameters: a change in those makes react-use-websocket close and reopen the
 * socket, which the app's periodic session refresh would then do mid-meeting.
 *
 * `session` (the app context's session) is used only if fetching one fails.
 * `onOpen` runs after the stream has sent what it needs on the new connection.
 */
const useTranscriberSocket = ({ endpoint, session, onOpen, onMessage, onResumeExpired }) => {
  const sessionRef = useRef(session);
  sessionRef.current = session;
  const callbacks = useRef({});
  callbacks.current = { onOpen, onMessage, onResumeExpired };
  // The connection getSocketUrl last chose (transcriberConnection).
  const connectionRef = useRef(null);

  const streamRef = useRef(null);
  if (streamRef.current === null) {
    streamRef.current = createTranscriberStream({
      onResumeExpired: () => callbacks.current.onResumeExpired?.(),
      log: (message) => logger.info(message),
    });
  }
  const stream = streamRef.current;
  // Clears the resume timer when the page goes away.
  useEffect(() => () => stream.abandon(), [stream]);

  const getSocketUrl = useCallback(async () => {
    let tokens;
    try {
      // Amplify refreshes expired tokens here.
      tokens = (await fetchAuthSession()).tokens;
    } catch (error) {
      logger.warn('Could not fetch a session for the transcriber connection; using the last one', error);
    }
    tokens = tokens || sessionRef.current?.tokens;
    const connection = transcriberConnection(
      endpoint,
      tokens?.accessToken?.toString() ?? '',
      tokens?.idToken?.toString() ?? '',
    );
    connectionRef.current = connection;
    return connection.url;
  }, [endpoint]);

  useWebSocket(endpoint ? getSocketUrl : null, {
    // Read by react-use-websocket when it creates each socket, right after
    // getSocketUrl resolves, so each connection offers its own tokens without a
    // change of options reopening the socket.
    get protocols() {
      return connectionRef.current?.protocols;
    },
    onOpen: (event) => {
      logger.debug('Transcriber connection open');
      transcriberConnectionOpened(connectionRef.current);
      stream.opened(event.target);
      callbacks.current.onOpen?.(event);
    },
    onMessage: (event) => callbacks.current.onMessage?.(event),
    onClose: (event) => {
      logger.debug(`Transcriber connection closed (${event?.code})`);
      transcriberConnectionClosed(connectionRef.current);
      stream.closed(event.target);
    },
    onError: (event) => logger.debug('Transcriber connection error', event),
    shouldReconnect: () => true,
    reconnectInterval,
  });

  return stream;
};

export default useTranscriberSocket;
