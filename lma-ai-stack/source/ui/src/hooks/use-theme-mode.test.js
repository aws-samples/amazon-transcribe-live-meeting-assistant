/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The application's light or dark mode: the browser's preference until the
 * user chooses, their choice remembered for them, and System following the
 * browser as it changes.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook } from '@testing-library/react';

import useThemeMode, { isDarkChoice, THEME_DARK, THEME_KEY, THEME_LIGHT, THEME_SYSTEM } from './use-theme-mode';

const dark = () => document.body.classList.contains('awsui-dark-mode');

// A browser preference that can change while the page is open.
const preferDark = (initial) => {
  const listeners = new Set();
  const media = {
    matches: initial,
    addEventListener: (_, listener) => listeners.add(listener),
    removeEventListener: (_, listener) => listeners.delete(listener),
  };
  window.matchMedia = vi.fn(() => media);
  return {
    set(value) {
      media.matches = value;
      listeners.forEach((listener) => listener());
    },
    listeners,
  };
};

describe('the theme', () => {
  let original;
  beforeEach(() => {
    original = window.matchMedia;
    window.localStorage.clear();
    document.body.classList.remove('awsui-dark-mode');
  });
  afterEach(() => {
    window.matchMedia = original;
  });

  it('is dark for Dark, light for Light, and the browser preference for System', () => {
    expect(isDarkChoice(THEME_DARK, false)).toBe(true);
    expect(isDarkChoice(THEME_LIGHT, true)).toBe(false);
    expect(isDarkChoice(THEME_SYSTEM, true)).toBe(true);
    expect(isDarkChoice(THEME_SYSTEM, false)).toBe(false);
  });

  it("follows the browser's preference until the user chooses, as it changes", () => {
    const browser = preferDark(true);
    const { result } = renderHook(() => useThemeMode('alice'));
    expect(result.current[0]).toBe(THEME_SYSTEM);
    expect(dark()).toBe(true);
    act(() => browser.set(false));
    expect(dark()).toBe(false);
  });

  it('applies and remembers the choice for the user, and stops following the browser', () => {
    const browser = preferDark(false);
    const { result } = renderHook(() => useThemeMode('alice'));
    act(() => result.current[1](THEME_DARK));
    expect(dark()).toBe(true);
    expect(window.localStorage.getItem(`${THEME_KEY}:alice`)).toBe('"dark"');
    expect(browser.listeners.size).toBe(0);
    const again = renderHook(() => useThemeMode('alice'));
    expect(again.result.current[0]).toBe(THEME_DARK);
    const other = renderHook(() => useThemeMode('bob'));
    expect(other.result.current[0]).toBe(THEME_SYSTEM);
  });

  it('works where the browser offers no preference', () => {
    window.matchMedia = undefined;
    const { result } = renderHook(() => useThemeMode('alice'));
    expect(result.current[0]).toBe(THEME_SYSTEM);
    expect(dark()).toBe(false);
  });
});
