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
 * `subscribe({ next, error, complete })` returning `{ unsubscribe }`, served by
 * the shared realtime client (`realtime-client.js`); each message is
 * `{ data: { [field]: item } }`, the item reduced to the selection set.
 */

import { getApiBaseUrl, getRealtimeMode, getRealtimeUrl } from '../aws-exports';
import { getIdToken } from './auth-session';
import { parseRootField, select } from './graphql-document';
import { createRealtimeClient } from './realtime-client';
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
 * Posts one field to the REST API and returns its value (not reduced). Throws
 * the Amplify-shaped failure. `fetchImpl` and `tokenSource` are for tests.
 */
export const callField = async (field, args = {}, { fetchImpl = globalThis.fetch, tokenSource = getIdToken } = {}) => {
  const base = getApiBaseUrl();
  if (!base) {
    throw apiFailure(field, [
      { message: 'The LMA API URL is not configured (VITE_LMA_API_URL)', errorType: 'ConfigurationError' },
    ]);
  }
  let token;
  try {
    ({ token } = await tokenSource());
  } catch (error) {
    throw apiFailure(field, [{ message: error?.message || 'Not signed in', errorType: 'UnauthorizedException' }]);
  }
  let response;
  try {
    response = await fetchImpl(`${base}/op/${encodeURIComponent(field)}`, {
      method: 'POST',
      headers: { Authorization: token, 'Content-Type': 'application/json' },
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
  if (!response.ok) {
    const errors = parsed ? asErrors(body) : null;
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
    return { unsubscribe };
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
