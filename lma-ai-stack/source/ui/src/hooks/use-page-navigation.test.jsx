/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The side navigation: closed by default on a meeting's page, where the
 * user's own choice is remembered for them, and the application's one state
 * everywhere else.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, renderHook } from '@testing-library/react';

import { AppContext } from '../contexts/app';
import usePageNavigation, { isMeetingPage, MEETING_NAV_OPEN_KEY } from './use-page-navigation';

const wrapperFor = (context) => {
  // eslint-disable-next-line react/prop-types
  const Wrapper = ({ children }) => <AppContext.Provider value={context}>{children}</AppContext.Provider>;
  return Wrapper;
};

describe('a meeting page', () => {
  it('is a meeting of the meeting list, or one shared with a Participant', () => {
    expect(isMeetingPage('/calls/Weekly%20sync')).toBe(true);
    expect(isMeetingPage('/shared-meetings/Weekly%20sync')).toBe(true);
    expect(isMeetingPage('/calls')).toBe(false);
    expect(isMeetingPage('/calls/query')).toBe(false);
    expect(isMeetingPage('/shared-meetings')).toBe(false);
    expect(isMeetingPage('/shared-meetings/')).toBe(false);
    expect(isMeetingPage('/configuration')).toBe(false);
  });
});

describe('usePageNavigation', () => {
  let context;
  beforeEach(() => {
    window.localStorage.clear();
    context = { navigationOpen: true, setNavigationOpen: vi.fn(), user: { username: 'alice' } };
  });

  it("starts closed on a meeting's page, whatever the other pages show", () => {
    const { result } = renderHook(() => usePageNavigation('/calls/m1'), { wrapper: wrapperFor(context) });
    expect(result.current.navigationOpen).toBe(false);
  });

  it("remembers the user's own choice on meeting pages, and leaves the other pages' state alone", () => {
    const { result } = renderHook(() => usePageNavigation('/calls/m1'), { wrapper: wrapperFor(context) });
    act(() => result.current.onNavigationChange({ detail: { open: true } }));
    expect(result.current.navigationOpen).toBe(true);
    expect(window.localStorage.getItem(`${MEETING_NAV_OPEN_KEY}:alice`)).toBe('true');
    expect(context.setNavigationOpen).not.toHaveBeenCalled();
    const again = renderHook(() => usePageNavigation('/shared-meetings/m2'), { wrapper: wrapperFor(context) });
    expect(again.result.current.navigationOpen).toBe(true);
    const other = renderHook(() => usePageNavigation('/calls/m1'), {
      wrapper: wrapperFor({ ...context, user: { username: 'bob' } }),
    });
    expect(other.result.current.navigationOpen).toBe(false);
  });

  it("follows the application's state on every other page", () => {
    const { result } = renderHook(() => usePageNavigation('/calls'), { wrapper: wrapperFor(context) });
    expect(result.current.navigationOpen).toBe(true);
    act(() => result.current.onNavigationChange({ detail: { open: false } }));
    expect(context.setNavigationOpen).toHaveBeenCalledWith(false);
  });
});
