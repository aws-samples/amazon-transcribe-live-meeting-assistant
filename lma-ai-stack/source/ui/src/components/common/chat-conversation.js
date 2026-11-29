/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Where the meeting assistant chat keeps its conversation for the browser
 * session: sessionStorage, under one key per signed-in user and meeting, which
 * the meeting page gives the chat frame (public/js/strands-chat.js saves and
 * restores it), so a reload of the page shows the conversation again. It goes
 * when the browser tab is closed, and every key is removed when the user signs
 * out (`clearChatConversations`).
 */

export const CHAT_CONVERSATION_PREFIX = 'lma-chat-conversation';

/** The key of one user's conversation about one meeting; null without either. */
export const chatConversationKey = (username, callId) =>
  username && callId ? `${CHAT_CONVERSATION_PREFIX}:${username}:${callId}` : null;

const sessionStore = () => {
  try {
    return typeof window === 'undefined' ? null : window.sessionStorage;
  } catch {
    return null;
  }
};

/** Removes every conversation kept in this tab, whoever's. */
export const clearChatConversations = (storage = sessionStore()) => {
  if (!storage) return;
  try {
    const keys = [];
    for (let index = 0; index < storage.length; index += 1) {
      const key = storage.key(index);
      if (key && key.startsWith(`${CHAT_CONVERSATION_PREFIX}:`)) keys.push(key);
    }
    keys.forEach((key) => storage.removeItem(key));
  } catch {
    // Storage unavailable: nothing was kept.
  }
};
