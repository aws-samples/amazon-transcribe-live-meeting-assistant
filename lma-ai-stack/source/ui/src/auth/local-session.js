/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The local user's session in a local deployment (docs/local-deployment.md).
 *
 * The local server (`/local/sign-in`) answers a correct username and password
 * with an ID token, an access token and a refresh token. They are kept in
 * localStorage, as Amplify keeps Cognito's, and handed out in the shape
 * Amplify's fetchAuthSession() uses, so the API client, the realtime client and
 * the transcriber socket read them unchanged. A token within five minutes of
 * expiring is replaced through `/local/refresh` first.
 */
import { getEnv } from '../runtime-env';

export const STORAGE_KEY = 'lma.local.session';
const REFRESH_MARGIN_SECONDS = 300;

const listeners = new Set();

/** The claims of a JWT, or {} when it cannot be read. */
export const decodePayload = (jwt) => {
  try {
    const part = String(jwt).split('.')[1];
    const binary = atob(part.replace(/-/g, '+').replace(/_/g, '/'));
    const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0));
    return JSON.parse(new TextDecoder().decode(bytes));
  } catch {
    return {};
  }
};

const load = () => {
  try {
    const stored = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || 'null');
    return stored && stored.idToken && stored.accessToken ? stored : null;
  } catch {
    return null;
  }
};

let current = typeof window === 'undefined' ? null : load();

const notify = () => listeners.forEach((listener) => listener());

const save = (session) => {
  current = session;
  if (session) {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(session));
  } else {
    window.localStorage.removeItem(STORAGE_KEY);
  }
  notify();
};

const base = () => getEnv('VITE_LMA_LOCAL_SIGNIN_URL') || `${window.location.origin}/local`;

export class LocalSignInError extends Error {
  constructor(message, status) {
    super(message);
    this.name = 'LocalSignInError';
    this.status = status;
  }
}

const post = async (path, body, fetchImpl = globalThis.fetch) => {
  const response = await fetchImpl(`${base()}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    credentials: 'same-origin',
  });
  let answer = {};
  try {
    answer = await response.json();
  } catch {
    answer = {};
  }
  if (!response.ok) {
    throw new LocalSignInError(answer?.message || `HTTP ${response.status}`, response.status);
  }
  return answer;
};

const sessionOf = (answer, refreshToken) => ({
  idToken: answer.idToken,
  accessToken: answer.accessToken,
  refreshToken: answer.refreshToken || refreshToken,
  username: answer.username,
});

export const localSignIn = async (username, password, fetchImpl) => {
  const answer = await post('/sign-in', { username, password }, fetchImpl);
  save(sessionOf(answer));
};

export const localSignOut = async (fetchImpl) => {
  const refreshToken = current?.refreshToken;
  save(null);
  if (refreshToken) {
    try {
      await post('/sign-out', { refreshToken }, fetchImpl);
    } catch {
      // Signed out here either way; the server forgets the token on restart.
    }
  }
};

let refreshing = null;

const refresh = (fetchImpl) => {
  if (!refreshing) {
    const refreshToken = current?.refreshToken;
    refreshing = post('/refresh', { refreshToken }, fetchImpl)
      .then((answer) => save(sessionOf(answer, refreshToken)))
      .catch((error) => {
        if (error instanceof LocalSignInError && error.status === 401) {
          save(null);
        }
        throw error;
      })
      .finally(() => {
        refreshing = null;
      });
  }
  return refreshing;
};

const tokenObject = (jwt) => ({ toString: () => jwt, payload: decodePayload(jwt) });

const NO_CREDENTIALS = 'A local deployment gives the browser no AWS credentials';
const refuse = () => {
  throw new Error(NO_CREDENTIALS);
};

/**
 * Credentials that refuse to be used: a local deployment gives the browser no
 * AWS credentials, so anything that would sign a request to AWS from the page
 * fails when it reads the key, before it sends anything. An object, not a
 * provider function, so that keeping it in React state stores it as it is.
 */
export const LOCAL_CREDENTIALS = Object.freeze({
  local: true,
  get accessKeyId() {
    return refuse();
  },
  get secretAccessKey() {
    return refuse();
  },
});

/** Amplify's fetchAuthSession() for the local user. */
export const localFetchAuthSession = async ({ forceRefresh = false } = {}, fetchImpl = undefined) => {
  if (!current) return { tokens: undefined, credentials: undefined };
  const exp = decodePayload(current.idToken)?.exp || 0;
  if (forceRefresh || exp - Date.now() / 1000 < REFRESH_MARGIN_SECONDS) {
    try {
      await refresh(fetchImpl);
    } catch {
      if (!current) return { tokens: undefined, credentials: undefined };
    }
  }
  if (!current) return { tokens: undefined, credentials: undefined };
  return {
    tokens: { idToken: tokenObject(current.idToken), accessToken: tokenObject(current.accessToken) },
    credentials: LOCAL_CREDENTIALS,
    userSub: decodePayload(current.idToken)?.sub,
  };
};

/** Amplify's fetchUserAttributes() for the local user. */
export const localFetchUserAttributes = async () => {
  const claims = current ? decodePayload(current.idToken) : {};
  return { sub: claims.sub, email: claims.email, email_verified: 'true' };
};

export const localAuthStatus = () => (current ? 'authenticated' : 'unauthenticated');

export const localUser = () => {
  if (!current) return undefined;
  const claims = decodePayload(current.idToken);
  const username = current.username || claims['cognito:username'];
  return { username, userId: claims.sub, signInDetails: { loginId: username } };
};

export const subscribe = (listener) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};

/** For tests: read the stored session again. */
export const reloadLocalSessionForTests = () => {
  current = load();
  refreshing = null;
};
