/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { describe, expect, it, vi } from 'vitest';
import { stubRefetch } from './stub-refetch';

describe('stubRefetch', () => {
  it('reads a meeting, a whiteboard and a consent state with their queries', async () => {
    const callField = vi.fn(async (field) => ({ Read: field }));
    expect(await stubRefetch(callField, 'onUpdateCall', { CallId: 'c' })).toEqual({ CallId: 'c', Read: 'getCall' });
    expect(await stubRefetch(callField, 'onMeetingWhiteboard', { CallId: 'c', WhiteboardId: 'w' })).toEqual({
      CallId: 'c',
      WhiteboardId: 'w',
      Read: 'getMeetingWhiteboard',
    });
    await stubRefetch(callField, 'onUpdateMeetingConsent', { CallId: 'c' });
    expect(callField.mock.calls).toEqual([
      ['getCall', { CallId: 'c' }],
      ['getMeetingWhiteboard', { CallId: 'c', WhiteboardId: 'w' }],
      ['getMeetingConsent', { CallId: 'c' }],
    ]);
  });

  it('delivers the reference itself for a field without a query, or one missing its keys', async () => {
    const callField = vi.fn();
    expect(await stubRefetch(callField, 'onCreateCall', { CallId: 'c' })).toEqual({ CallId: 'c' });
    expect(await stubRefetch(callField, 'onMeetingWhiteboard', { CallId: 'c' })).toEqual({ CallId: 'c' });
    expect(callField).not.toHaveBeenCalled();
  });
});
