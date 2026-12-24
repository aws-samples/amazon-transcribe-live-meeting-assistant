/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The signed-in user's Cognito ID token, for the LMA REST and realtime APIs.
 *
 * Both APIs take the ID token of the web UI's app client (the REST API in the
 * Authorization header, the realtime API as a WebSocket subprotocol). It comes
 * from Amplify's `fetchAuthSession()`, which refreshes it when it has expired,
 * exactly as the Amplify GraphQL client read it for AppSync, so the embedded
 * components and the main app authenticate as they did.
 *
 * Every caller shares one in-flight `fetchAuthSession()` (one for a normal
 * read, one for a forced refresh): a page opens many requests at once, and
 * concurrent identical refreshes race at Cognito, where the loser is refused.
 */

import { fetchAuthSession } from 'aws-amplify/auth';

/** The name of the error getIdToken throws when there is no signed-in user. */
export const NO_SIGNED_IN_USER = 'NoSignedInUser';

// A forced refresh is never answered by a pending normal read: the caller asks
// for one because the token it has was refused.
const inFlight = { normal: null, forced: null };

export const fetchSharedAuthSession = (options = {}) => {
  const slot = options.forceRefresh ? 'forced' : 'normal';
  if (!inFlight[slot]) {
    inFlight[slot] = Promise.resolve()
      .then(() => fetchAuthSession(options))
      .finally(() => {
        inFlight[slot] = null;
      });
  }
  return inFlight[slot];
};

/** For tests: forget any shared request. */
export const resetSharedAuthSession = () => {
  inFlight.normal = null;
  inFlight.forced = null;
};

/** The `exp` claim (seconds) of a JWT, or null when it cannot be read. */
export const tokenExpiry = (token) => {
  try {
    const part = String(token).split('.')[1];
    const json = atob(part.replace(/-/g, '+').replace(/_/g, '/'));
    const exp = JSON.parse(json)?.exp;
    return typeof exp === 'number' ? exp : null;
  } catch {
    return null;
  }
};

/**
 * `{ token, exp }` for the current user. Throws when there is no signed-in
 * user. `forceRefresh` asks Cognito for a new token (after the realtime API
 * asked the connection to authenticate again).
 */
export const getIdToken = async ({ forceRefresh = false } = {}) => {
  const session = await fetchSharedAuthSession(forceRefresh ? { forceRefresh: true } : {});
  const idToken = session?.tokens?.idToken;
  const token = idToken ? idToken.toString() : '';
  if (!token) {
    const error = new Error('No signed-in user: the API needs a Cognito ID token');
    error.name = NO_SIGNED_IN_USER;
    throw error;
  }
  const exp = typeof idToken?.payload?.exp === 'number' ? idToken.payload.exp : tokenExpiry(token);
  return { token, exp };
};
