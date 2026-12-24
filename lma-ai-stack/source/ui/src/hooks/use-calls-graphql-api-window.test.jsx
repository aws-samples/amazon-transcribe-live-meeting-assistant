/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting list's window decides which subscription messages reach the
 * page's meetings. A "Last N hours" window ends now, so a meeting started after
 * the page loaded is listed and its updates (a transcription pause among them)
 * reach its page; a custom window keeps its fixed end.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';

const api = vi.hoisted(() => ({ handlers: {}, getCall: null, listed: [] }));

vi.mock('../api/client-shim', () => ({
  generateClient: () => ({
    graphql: ({ query, variables }) => {
      if (/listCallsDateRange\(/.test(query)) api.listed.push(variables);
      const subscription = query.match(/subscription\s+\w*\s*\{\s*(\w+)/);
      if (subscription) {
        return {
          subscribe: (handler) => {
            api.handlers[subscription[1]] = handler;
            return { unsubscribe: () => {} };
          },
        };
      }
      if (/getCall\(/.test(query)) return Promise.resolve({ data: { getCall: api.getCall } });
      return Promise.resolve({ data: {} });
    },
  }),
}));

vi.mock('../contexts/app', () => ({ default: () => ({ setErrorMessage: vi.fn() }) }));

const {
  default: useCallsGraphQlApi,
  queryEndIso,
  withinDateRange,
  listCallsErrorMessage,
} = await import('./use-calls-graphql-api');

const HOUR = 3600 * 1000;
const iso = (ms) => new Date(ms).toISOString();

// A "Last 24 hours" window chosen a minute ago.
const relativeWindow = () => {
  const loadedAt = Date.now() - 60 * 1000;
  return { startDateIso: iso(loadedAt - 24 * HOUR), endDateIso: iso(loadedAt), hours: 24 };
};

beforeEach(() => {
  api.handlers = {};
  api.getCall = null;
  api.listed = [];
});

describe('queryEndIso', () => {
  it('reads a "Last N hours" window to now, and a custom window to its own end', () => {
    const now = new Date('2026-11-30T12:00:00.000Z');
    expect(queryEndIso(relativeWindow(), now)).toBe('2026-11-30T12:00:00.000Z');
    expect(queryEndIso({ startDateIso: 'a', endDateIso: '2026-11-29T00:00:00.000Z' }, now)).toBe(
      '2026-11-29T00:00:00.000Z',
    );
  });
});

describe('reloading the meeting list', () => {
  it('reads a "Last N hours" window to the time of the reload', async () => {
    const range = relativeWindow();
    const { result } = renderHook(() => useCallsGraphQlApi({ initialDateRange: range }));
    await waitFor(() => expect(api.listed.length).toBeGreaterThan(0));
    // Refresh, as the meeting list's Refresh button does.
    act(() => result.current.setIsCallsListLoading(true));
    await waitFor(() => expect(api.listed.length).toBeGreaterThan(1));
    api.listed.forEach((variables) => {
      expect(variables.endDateTime > range.endDateIso).toBe(true);
    });
  });
});

describe('withinDateRange', () => {
  const custom = { startDateIso: '2026-11-29T00:00:00.000Z', endDateIso: '2026-11-30T00:00:00.000Z' };

  it('holds a "Last N hours" window open at its end', () => {
    const range = relativeWindow();
    expect(withinDateRange(iso(Date.now()), range)).toBe(true);
    expect(withinDateRange(iso(new Date(range.startDateIso).getTime() - 1000), range)).toBe(false);
  });

  it('keeps both ends of a custom window', () => {
    expect(withinDateRange('2026-11-29T12:00:00.000Z', custom)).toBe(true);
    expect(withinDateRange('2026-11-30T00:00:01.000Z', custom)).toBe(false);
    expect(withinDateRange('2026-11-28T23:59:59.000Z', custom)).toBe(false);
  });

  it('admits a meeting with no CreatedAt, and any meeting when there is no window', () => {
    expect(withinDateRange(undefined, custom)).toBe(true);
    expect(withinDateRange('2026-12-01T00:00:00.000Z', undefined)).toBe(true);
  });
});

describe('meetings started after the page loaded', () => {
  it('lists a meeting created after a "Last N hours" window was loaded', async () => {
    const { result } = renderHook(() => useCallsGraphQlApi({ initialDateRange: relativeWindow() }));
    await waitFor(() => expect(api.handlers.onCreateCall).toBeTruthy());
    api.getCall = { CallId: 'new-1', CreatedAt: iso(Date.now()), Status: 'STARTED' };
    await act(async () => {
      await api.handlers.onCreateCall.next({ data: { onCreateCall: { CallId: 'new-1' } } });
    });
    expect(result.current.calls.map((c) => c.CallId)).toContain('new-1');
  });

  it("applies that meeting's updates, its transcription pause included", async () => {
    const { result } = renderHook(() => useCallsGraphQlApi({ initialDateRange: relativeWindow() }));
    await waitFor(() => expect(api.handlers.onUpdateCall).toBeTruthy());
    const pause = JSON.stringify({ Paused: true, At: iso(Date.now()), By: 'Ana' });
    await act(async () => {
      await api.handlers.onUpdateCall.next({
        data: { onUpdateCall: { CallId: 'new-2', CreatedAt: iso(Date.now()), TranscriptionPause: pause } },
      });
    });
    expect(result.current.calls.find((c) => c.CallId === 'new-2')?.TranscriptionPause).toBe(pause);
  });

  it('leaves out of a custom window a meeting created after its end', async () => {
    const end = Date.now() - HOUR;
    const initialDateRange = { startDateIso: iso(end - 24 * HOUR), endDateIso: iso(end) };
    const { result } = renderHook(() => useCallsGraphQlApi({ initialDateRange }));
    await waitFor(() => expect(api.handlers.onUpdateCall).toBeTruthy());
    await act(async () => {
      await api.handlers.onUpdateCall.next({ data: { onUpdateCall: { CallId: 'late', CreatedAt: iso(Date.now()) } } });
    });
    expect(result.current.calls.map((c) => c.CallId)).not.toContain('late');
  });
});

describe('listCallsErrorMessage', () => {
  it('shows the resolver message that asks for a shorter date range', () => {
    const message = 'The meeting list for this date range could not be read in time. Choose a shorter date range.';
    expect(listCallsErrorMessage({ errors: [{ message }] })).toBe(message);
  });

  it('shows the generic retry message for any other failure', () => {
    expect(listCallsErrorMessage({ errors: [{ message: 'invalid pagination token' }] })).toBe(
      'failed to list calls - please try again later',
    );
    expect(listCallsErrorMessage(new Error('network'))).toBe('failed to list calls - please try again later');
  });
});
