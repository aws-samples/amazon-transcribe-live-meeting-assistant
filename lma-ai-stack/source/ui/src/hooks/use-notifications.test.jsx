/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/** The welcome message is shown on the first visit only, and its dismissal is kept. */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, waitFor, act } from '@testing-library/react';

vi.mock('../contexts/app', () => ({
  default: () => ({ errorMessage: '', setErrorMessage: vi.fn() }),
}));

// eslint-disable-next-line import/first
import useNotifications from './use-notifications';
// eslint-disable-next-line import/first
import { isMeetingPagePath } from '../components/meeting-notifications/meeting-route';

const welcome = (notifications) => notifications.find((n) => n.id === 'welcome-1');

describe('useNotifications', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('shows the welcome on the first visit and not on the next', async () => {
    const first = renderHook(() => useNotifications());
    await waitFor(() => expect(welcome(first.result.current)).toBeTruthy());
    first.unmount();

    const next = renderHook(() => useNotifications());
    // Give the effect its turn before asserting that nothing was added.
    await act(async () => {});
    expect(welcome(next.result.current)).toBeUndefined();
  });

  it('can still be dismissed during the first visit', async () => {
    const { result } = renderHook(() => useNotifications());
    await waitFor(() => expect(welcome(result.current)).toBeTruthy());
    act(() => welcome(result.current).onDismiss());
    await waitFor(() => expect(welcome(result.current)).toBeUndefined());
    expect(JSON.parse(localStorage.getItem('dismissedInitialNotifications'))).toEqual(['welcome-1']);
  });

  it("is left out of a meeting's page, and not counted as seen there", async () => {
    const meeting = renderHook(() => useNotifications({ welcome: false }));
    await act(async () => {});
    expect(welcome(meeting.result.current)).toBeUndefined();
    expect(localStorage.getItem('dismissedInitialNotifications')).toBeNull();
    meeting.unmount();

    const list = renderHook(() => useNotifications());
    await waitFor(() => expect(welcome(list.result.current)).toBeTruthy());
  });

  it("is hidden on a meeting's page opened after the page that showed it, and back on leaving it", async () => {
    const { result, rerender } = renderHook(({ shown }) => useNotifications({ welcome: shown }), {
      initialProps: { shown: true },
    });
    await waitFor(() => expect(welcome(result.current)).toBeTruthy());
    rerender({ shown: false });
    expect(welcome(result.current)).toBeUndefined();
    rerender({ shown: true });
    expect(welcome(result.current)).toBeTruthy();
  });

  it('is shown when the browser storage cannot be written, and can still be dismissed', async () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('blocked');
    });
    try {
      const { result } = renderHook(() => useNotifications());
      await waitFor(() => expect(welcome(result.current)).toBeTruthy());
      act(() => welcome(result.current).onDismiss());
      await waitFor(() => expect(welcome(result.current)).toBeUndefined());
    } finally {
      setItem.mockRestore();
    }
  });
});

describe('isMeetingPagePath', () => {
  it.each([
    ['/calls/Weekly%20sync', true],
    ['/shared-meetings/Weekly%20sync', true],
    ['/calls', false],
    ['/calls/query', false],
    ['/shared-meetings', false],
    ['/my-consents', false],
    ['', false],
  ])('%s: %s', (pathname, expected) => {
    expect(isMeetingPagePath(pathname)).toBe(expected);
  });
});
