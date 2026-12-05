/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The sizes a question to the meeting assistant is sent within: the page holds
 * the same limits as sendChatMessage's Lambda (strands_chat_interface), fits the
 * conversation history it sends to them, and answers a question that is too
 * long itself, without sending it.
 */
import { readFileSync } from 'fs';
import { join } from 'path';
import { renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('../contexts/app', () => ({
  default: () => ({ user: { username: 'owner@example.com', attributes: { email: 'owner@example.com' } } }),
}));
vi.mock('./use-user-groups', () => ({
  default: () => ({ userGroups: ['User'], isAdmin: false, role: 'User' }),
}));

// eslint-disable-next-line import/first
import useStrandsChatBridge, {
  CHAT_LIMITS,
  SEND_CHAT_MESSAGE,
  chatMessageInput,
  fittedHistory,
  questionRefusal,
} from './use-strands-chat-bridge';

const HANDLER = readFileSync(
  join(import.meta.dirname, '../../../lambda_functions/strands_chat_interface/lambda_function.py'),
  'utf8',
);

const serverLimit = (name) => {
  const match = HANDLER.match(new RegExp(`^${name} = (\\d+)$`, 'm'));
  return match ? Number(match[1]) : undefined;
};

const entries = (count, chars) =>
  Array.from({ length: count }, (_, i) => ({
    role: i % 2 ? 'assistant' : 'user',
    content: String(i % 10).repeat(chars),
  }));

const total = (history) => history.reduce((sum, entry) => sum + entry.content.length, 0);

describe('the chat size limits', () => {
  it.each(Object.keys(CHAT_LIMITS))('%s is the same on the page and in the Lambda', (name) => {
    expect(CHAT_LIMITS[name]).toBe(serverLimit(name));
  });

  it('the chat frame refuses questions over the same length, in the same words', () => {
    const frame = readFileSync(join(import.meta.dirname, '../../public/js/strands-chat.js'), 'utf8');
    expect(Number(frame.match(/^const MAX_QUESTION_CHARS = (\d+);$/m)?.[1])).toBe(CHAT_LIMITS.MAX_MESSAGE_CHARS);
    expect(questionRefusal('q'.repeat(CHAT_LIMITS.MAX_MESSAGE_CHARS + 1))).toBe(
      `The question is longer than ${CHAT_LIMITS.MAX_MESSAGE_CHARS.toLocaleString('en-US')} characters; shorten it`,
    );
    expect(frame).toContain(
      // eslint-disable-next-line no-template-curly-in-string
      "`The question is longer than ${MAX_QUESTION_CHARS.toLocaleString('en-US')} characters; shorten it`",
    );
  });

  it('cuts a message without leaving half of a character', () => {
    const content = `${'a'.repeat(CHAT_LIMITS.MAX_HISTORY_ENTRY_CHARS - 1)}\u{1F600}tail`;
    const [kept] = fittedHistory([{ role: 'assistant', content }]);
    expect(kept.content).toBe('a'.repeat(CHAT_LIMITS.MAX_HISTORY_ENTRY_CHARS - 1));
  });

  it('sends a history within the limits unchanged', () => {
    const history = entries(10, 2000);
    expect(fittedHistory(history)).toEqual(history);
    expect(chatMessageInput({ callId: 'c', message: 'hi', conversationHistory: history }).ConversationHistory).toEqual(
      history,
    );
  });

  it('keeps the most recent messages when there are more than the limit', () => {
    const history = entries(CHAT_LIMITS.MAX_HISTORY_ENTRIES + 5, 10);
    expect(fittedHistory(history)).toEqual(history.slice(5));
  });

  it('cuts a message longer than the per-message limit', () => {
    const [kept] = fittedHistory([
      { role: 'assistant', content: 'a'.repeat(CHAT_LIMITS.MAX_HISTORY_ENTRY_CHARS + 50) },
    ]);
    expect(kept.content).toHaveLength(CHAT_LIMITS.MAX_HISTORY_ENTRY_CHARS);
    expect(kept.role).toBe('assistant');
  });

  it('drops the oldest messages until the history fits in the total', () => {
    const history = entries(10, CHAT_LIMITS.MAX_HISTORY_ENTRY_CHARS);
    const kept = fittedHistory(history);
    expect(total(kept)).toBeLessThanOrEqual(CHAT_LIMITS.MAX_HISTORY_CHARS);
    expect(kept).toEqual(history.slice(history.length - kept.length));
    expect(kept.length).toBe(Math.floor(CHAT_LIMITS.MAX_HISTORY_CHARS / CHAT_LIMITS.MAX_HISTORY_ENTRY_CHARS));
  });

  it('sends no history for one that is not a list', () => {
    expect(fittedHistory(undefined)).toEqual([]);
    expect(fittedHistory('text')).toEqual([]);
  });

  it('refuses only a question longer than the limit', () => {
    expect(questionRefusal('q'.repeat(CHAT_LIMITS.MAX_MESSAGE_CHARS))).toBeNull();
    expect(questionRefusal('q'.repeat(CHAT_LIMITS.MAX_MESSAGE_CHARS + 1))).toMatch(/longer than 16,000 characters/);
  });
});

describe('a question to the meeting assistant', () => {
  let hook;
  afterEach(() => hook?.unmount());

  const askWith = async (data) => {
    const client = { graphql: vi.fn(async () => ({ data: { sendChatMessage: { MessageId: 'm' } } })) };
    const source = { postMessage: vi.fn() };
    hook = renderHook(() => useStrandsChatBridge('Weekly sync', { client }));
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: window.location.origin,
        source,
        data: { type: 'STRANDS_CHAT_REQUEST', callId: 'Weekly sync', messageId: 'msg-1', ...data },
      }),
    );
    await waitFor(() => expect(source.postMessage).toHaveBeenCalled());
    return { client, answer: source.postMessage.mock.calls[0][0] };
  };

  it('longer than the limit is answered with a refusal and not sent', async () => {
    const { client, answer } = await askWith({ message: 'q'.repeat(CHAT_LIMITS.MAX_MESSAGE_CHARS + 1) });
    expect(client.graphql).not.toHaveBeenCalled();
    expect(answer).toMatchObject({ type: 'STRANDS_CHAT_RESPONSE', messageId: 'msg-1', success: false });
    expect(answer.error).toMatch(/shorten it/);
  });

  it('is sent with its history fitted to the limits', async () => {
    const history = entries(30, CHAT_LIMITS.MAX_HISTORY_ENTRY_CHARS + 1);
    const { client, answer } = await askWith({ message: 'what changed?', conversationHistory: history });
    expect(answer.success).toBe(true);
    const sent = client.graphql.mock.calls[0][0];
    expect(sent.query).toBe(SEND_CHAT_MESSAGE);
    const sentHistory = sent.variables.input.ConversationHistory;
    expect(sentHistory.length).toBeLessThanOrEqual(CHAT_LIMITS.MAX_HISTORY_ENTRIES);
    expect(sentHistory.every((e) => e.content.length <= CHAT_LIMITS.MAX_HISTORY_ENTRY_CHARS)).toBe(true);
    expect(total(sentHistory)).toBeLessThanOrEqual(CHAT_LIMITS.MAX_HISTORY_CHARS);
    expect(sentHistory.at(-1).content).toBe(history.at(-1).content.slice(0, CHAT_LIMITS.MAX_HISTORY_ENTRY_CHARS));
  });
});
