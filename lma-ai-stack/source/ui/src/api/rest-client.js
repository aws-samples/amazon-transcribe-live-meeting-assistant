/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The web UI's client for the LMA API, with the Amplify GraphQL client's call
 * shape, so no call site changes:
 *
 *   const client = generateClient();
 *   const { data } = await client.graphql({ query: getCall, variables: { callId } });
 *   client.graphql({ query: onUpdateCall }).subscribe({ next: ({ data }) => ... });
 *
 * Queries and mutations: the document's one root field and its arguments are
 * read from the document (`graphql-document.js`, with the variables and their
 * defaults put in) and posted to `POST <apiBaseUrl>/op/<field>` as
 * `{"arguments": {...}}`, with the user's Cognito ID token in the
 * Authorization header. The answer is the field's value, which is reduced to
 * the document's selection set (as AppSync answered) and returned as
 * `{ data: { [field]: value } }`.
 *
 * A refusal or failure is thrown, as Amplify threw it, as
 * `{ data: { [field]: null }, errors: [{ message, errorType, ... }] }`: the
 * API's own `errors` body when it sent one, `NetworkError` when the request did
 * not complete, and `HttpError` (with the status) when API Gateway refused it
 * without one.
 *
 * Subscriptions: `graphql()` returns, synchronously, an object with
 * `subscribe({ next, error, complete })` returning `{ unsubscribe, catchUp }`, served by
 * the shared realtime client (`realtime-client.js`); each message is
 * `{ data: { [field]: item } }`, the item reduced to the selection set.
 */

import { getApiBaseUrl, getRealtimeMode, getRealtimeUrl } from '../aws-exports';
import { getIdToken, NO_SIGNED_IN_USER } from './auth-session';
import { parseRootField, select } from './graphql-document';
import { createRealtimeClient } from './realtime-client';
import { endSession, SESSION_ENDED, sessionEnded } from './session-ended';
import { stubRefetch } from './stub-refetch';

/** The error object the client throws, in Amplify's shape. */
export const apiFailure = (field, errors) => ({ data: field ? { [field]: null } : null, errors });

const asErrors = (body) => {
  if (body && typeof body === 'object' && Array.isArray(body.errors) && body.errors.length) {
    return body.errors.map((error) => (error && typeof error === 'object' ? error : { message: String(error) }));
  }
  return null;
};

/**
 * Whether API Gateway refused the request for its token (its own 401/403,
 * whose body names UnauthorizedException, or one with no errors body), as
 * opposed to a field the dispatcher refused for this user (errorType
 * Unauthorized), which a new token would not change.
 */
export const isSessionRefusal = (status, errors) =>
  (status === 401 || status === 403) && (!errors || errors.every((e) => e?.errorType === 'UnauthorizedException'));

const sessionEndedFailure = (field, message) =>
  apiFailure(field, [{ message: `Signed out: ${message}`, errorType: SESSION_ENDED }]);

/**
 * Posts one field to the REST API and returns its value (not reduced). Throws
 * the Amplify-shaped failure. `fetchImpl` and `tokenSource` are for tests.
 *
 * A request API Gateway refuses for its token is sent once more with a
 * refreshed token (a role change or a revocation makes the old one useless
 * before it expires). When no refreshed token can be had because there is no
 * signed-in user any more, or the API refuses the refreshed one too, the
 * session is ended (`session-ended.js`: sign out, back to the sign-in page)
 * and the request fails with errorType SessionEnded.
 */
export const callField = async (field, args = {}, { fetchImpl = globalThis.fetch, tokenSource = getIdToken } = {}) => {
  const base = getApiBaseUrl();
  if (!base) {
    throw apiFailure(field, [
      { message: 'The LMA API URL is not configured (VITE_LMA_API_URL)', errorType: 'ConfigurationError' },
    ]);
  }
  if (sessionEnded()) throw sessionEndedFailure(field, 'the session has ended');
  let token;
  try {
    ({ token } = await tokenSource());
  } catch (error) {
    throw apiFailure(field, [{ message: error?.message || 'Not signed in', errorType: 'UnauthorizedException' }]);
  }

  const send = async (bearer) => {
    let response;
    try {
      response = await fetchImpl(`${base}/op/${encodeURIComponent(field)}`, {
        method: 'POST',
        headers: { Authorization: bearer, 'Content-Type': 'application/json' },
        body: JSON.stringify({ arguments: args }),
      });
    } catch (error) {
      throw apiFailure(field, [{ message: error?.message || 'Network error', errorType: 'NetworkError' }]);
    }
    const text = await response.text();
    let body = null;
    let parsed = false;
    if (text) {
      try {
        body = JSON.parse(text);
        parsed = true;
      } catch {
        body = text;
      }
    }
    return { response, body, parsed, errors: parsed ? asErrors(body) : null };
  };

  let answer = await send(token);
  if (!answer.response.ok && isSessionRefusal(answer.response.status, answer.errors)) {
    let refreshed;
    try {
      ({ token: refreshed } = await tokenSource({ forceRefresh: true }));
    } catch (error) {
      if (error?.name === NO_SIGNED_IN_USER) {
        endSession('no refreshed token could be had');
        throw sessionEndedFailure(field, error.message);
      }
      throw apiFailure(field, [{ message: error?.message || 'Network error', errorType: 'NetworkError' }]);
    }
    answer = await send(refreshed);
    if (!answer.response.ok && isSessionRefusal(answer.response.status, answer.errors)) {
      endSession('the API refused a refreshed token');
      throw sessionEndedFailure(field, 'the API refused the session');
    }
  }

  const { response, body, parsed, errors } = answer;
  if (!response.ok) {
    if (errors) throw apiFailure(field, errors);
    const message =
      parsed && body && typeof body === 'object' && typeof body.message === 'string'
        ? body.message
        : `Request failed (${response.status})`;
    throw apiFailure(field, [{ message, errorType: 'HttpError', status: response.status }]);
  }
  return parsed ? body : null;
};

let sharedRealtime = null;

/** The one realtime client of the page (created on first subscription). */
export const realtimeClient = () => {
  if (!sharedRealtime) {
    sharedRealtime = createRealtimeClient({
      url: getRealtimeUrl(),
      mode: getRealtimeMode(),
      getToken: getIdToken,
      fetchChanges: (args) => callField('changesSince', args),
      refetch: (field, ref) => stubRefetch(callField, field, ref),
      endSession,
    });
  }
  return sharedRealtime;
};

/** For tests: drop the shared realtime client. */
export const resetRealtimeClient = () => {
  if (sharedRealtime) sharedRealtime.close();
  sharedRealtime = null;
};

const subscription = (root) => ({
  subscribe: (observer = {}) => {
    const target = typeof observer === 'function' ? { next: observer } : observer;
    const unsubscribe = realtimeClient().subscribe(root.name, root.arguments, {
      next: (item) => target.next?.({ data: { [root.name]: select(item, root.selections) } }),
      error: (error) => target.error?.(error),
      complete: () => target.complete?.(),
    });
    // catchUp(): read the journal for what this subscription may have missed
    // (see realtime-client.js).
    return { unsubscribe, catchUp: () => unsubscribe.catchUp?.() };
  },
});

const request = async (root, options) => {
  const value = await callField(root.name, root.arguments, options);
  return { data: { [root.name]: select(value, root.selections) } };
};

/**
 * `graphql({ query, variables })`: a Promise for a query or mutation, and an
 * object with `subscribe()` (returned synchronously, as Amplify does) for a
 * subscription. `authMode` is accepted and ignored: every request carries the
 * user's ID token.
 */
export const graphql = ({ query, variables } = {}, options = {}) => {
  let root;
  try {
    root = parseRootField(query, variables);
  } catch (error) {
    const failure = apiFailure(null, [{ message: error.message, errorType: 'DocumentError' }]);
    if (typeof query === 'string' && /^\s*subscription\b/.test(query)) {
      return {
        subscribe: (observer = {}) => {
          observer.error?.(failure);
          return { unsubscribe: () => {} };
        },
      };
    }
    return Promise.reject(failure);
  }
  if (root.operation === 'subscription') return subscription(root);
  return request(root, options);
};

export const generateClient = () => ({ graphql: (args) => graphql(args) });

export default generateClient;
