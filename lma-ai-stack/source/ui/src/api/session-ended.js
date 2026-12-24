/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Ending the page's session when the LMA API no longer accepts the user.
 *
 * The REST and realtime clients call `endSession()` when the API refuses the
 * user's token even after a refreshed one was fetched, or when no refreshed
 * token can be had (the account was deleted or disabled). The page then signs
 * out as the Sign out control does (the assistant chat's stored conversations
 * are cleared, Amplify signs out) and reloads into the sign-in page, rather
 * than going on without updates. It runs once per page.
 */

import { signOut } from 'aws-amplify/auth';
import { ConsoleLogger } from 'aws-amplify/utils';
import { clearChatConversations } from '../components/common/chat-conversation';

const logger = new ConsoleLogger('session-ended');

/** The errorType of a request refused because the session was ended. */
export const SESSION_ENDED = 'SessionEnded';

const signOutAndReload = () => {
  clearChatConversations();
  return Promise.resolve()
    .then(() => signOut())
    .catch((error) => logger.error('signOut error', error))
    .finally(() => window.location.reload());
};

let handler = signOutAndReload;
let ended = false;

export const endSession = (reason = 'the API refused the session') => {
  if (ended) return;
  ended = true;
  logger.warn(`signing out: ${reason}`);
  handler(reason);
};

export const sessionEnded = () => ended;

/** For tests: replace what ending the session does, and forget an earlier end. */
export const setSessionEndedHandler = (fn) => {
  handler = fn || signOutAndReload;
  ended = false;
};
