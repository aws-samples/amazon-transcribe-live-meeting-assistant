/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { describe, it, expect, beforeEach } from 'vitest';

import { chatConversationKey, clearChatConversations } from './chat-conversation';

describe('the conversation kept for the browser session', () => {
  beforeEach(() => window.sessionStorage.clear());

  it('is kept under one key per signed-in user and meeting', () => {
    expect(chatConversationKey('alice', 'Weekly sync')).toBe('lma-chat-conversation:alice:Weekly sync');
    expect(chatConversationKey('bob', 'Weekly sync')).not.toBe(chatConversationKey('alice', 'Weekly sync'));
    expect(chatConversationKey('', 'Weekly sync')).toBeNull();
    expect(chatConversationKey('alice', '')).toBeNull();
  });

  it('is removed on sign-out, for every user and meeting, leaving the rest of the session alone', () => {
    window.sessionStorage.setItem(chatConversationKey('alice', 'm1'), '{}');
    window.sessionStorage.setItem(chatConversationKey('bob', 'm2'), '{}');
    window.sessionStorage.setItem('something-else', 'kept');
    clearChatConversations();
    expect(window.sessionStorage.length).toBe(1);
    expect(window.sessionStorage.getItem('something-else')).toBe('kept');
  });
});
