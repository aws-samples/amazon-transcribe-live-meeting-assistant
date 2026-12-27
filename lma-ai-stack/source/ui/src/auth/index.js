/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The sign-in functions the UI uses: Amplify's, against the stack's Amazon
 * Cognito user pool, or, in a local deployment (local-mode.js), the local
 * user's (local-session.js). Which one is decided once per page load, from
 * runtime-config.json.
 */
import { useSyncExternalStore } from 'react';
import {
  fetchAuthSession as amplifyFetchAuthSession,
  fetchUserAttributes as amplifyFetchUserAttributes,
  signOut as amplifySignOut,
} from 'aws-amplify/auth';
import { useAuthenticator as useAmplifyAuthenticator } from '@aws-amplify/ui-react';

import { isLocalMode } from './local-mode';
import {
  localAuthStatus,
  localFetchAuthSession,
  localFetchUserAttributes,
  localSignOut,
  localUser,
  subscribe,
} from './local-session';

export { isLocalMode } from './local-mode';

export const fetchAuthSession = (...args) =>
  isLocalMode() ? localFetchAuthSession(...args) : amplifyFetchAuthSession(...args);

export const fetchUserAttributes = () => (isLocalMode() ? localFetchUserAttributes() : amplifyFetchUserAttributes());

export const signOut = (...args) => (isLocalMode() ? localSignOut() : amplifySignOut(...args));

const snapshot = () => `${localAuthStatus()}|${localUser()?.username || ''}`;

/** useAuthenticator()'s authStatus, user and signOut for the local user. */
export const useLocalAuthenticator = () => {
  useSyncExternalStore(subscribe, snapshot, snapshot);
  return { authStatus: localAuthStatus(), user: localUser(), signOut: localSignOut, route: localAuthStatus() };
};

// Chosen on first use: the mode does not change while the page is open, so
// every render calls the same hook.
let chosenAuthenticator;

/** Amplify's useAuthenticator(), or the local user's in a local deployment. */
export const useAuthenticator = (selector) => {
  if (!chosenAuthenticator) {
    chosenAuthenticator = isLocalMode() ? useLocalAuthenticator : useAmplifyAuthenticator;
  }
  return chosenAuthenticator(selector);
};
