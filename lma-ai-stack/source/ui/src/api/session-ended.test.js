/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';

const signOut = vi.fn(async () => {});
vi.mock('aws-amplify/auth', () => ({ signOut: (...args) => signOut(...args) }));
const clearChatConversations = vi.fn();
vi.mock('../components/common/chat-conversation', () => ({
  clearChatConversations: (...args) => clearChatConversations(...args),
}));

const { endSession, sessionEnded, setSessionEndedHandler } = await import('./session-ended');

describe('endSession', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('signs out as the Sign out control does, once, and reloads into the sign-in page', async () => {
    const reload = vi.fn();
    vi.stubGlobal('location', { reload });
    setSessionEndedHandler(null);
    endSession('test');
    endSession('again');
    await vi.waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
    expect(signOut).toHaveBeenCalledTimes(1);
    expect(clearChatConversations).toHaveBeenCalledTimes(1);
    expect(sessionEnded()).toBe(true);
  });
});
