/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The application's light or dark mode: the signed-in user's choice from the
 * user menu (Light, Dark or System), remembered for them in this browser, and
 * the browser's own preference (prefers-color-scheme) until they choose, and
 * whenever they choose System, followed as it changes. Applied with
 * Cloudscape's applyMode, which puts the awsui-dark-mode class on the page's
 * body; the meeting assistant chat frame follows that class (use-dark-page.js).
 */
import { useEffect } from 'react';
import { applyMode, Mode } from '@cloudscape-design/global-styles';

import useRememberedChoice from './use-remembered-choice';

export const THEME_KEY = 'lma-theme';
export const THEME_SYSTEM = 'system';
export const THEME_LIGHT = 'light';
export const THEME_DARK = 'dark';
/** The choices, as the user menu offers them. */
export const THEME_CHOICES = [
  { id: THEME_SYSTEM, text: 'System' },
  { id: THEME_LIGHT, text: 'Light' },
  { id: THEME_DARK, text: 'Dark' },
];

const DARK_QUERY = '(prefers-color-scheme: dark)';

const darkPreference = () =>
  typeof window !== 'undefined' && typeof window.matchMedia === 'function' ? window.matchMedia(DARK_QUERY) : null;

/** Whether a choice shows the page dark, given the browser's preference. */
export const isDarkChoice = (choice, prefersDark) =>
  choice === THEME_DARK || (choice !== THEME_LIGHT && Boolean(prefersDark));

const useThemeMode = (username) => {
  const [stored, setChoice] = useRememberedChoice(THEME_KEY, username, THEME_SYSTEM);
  const choice = THEME_CHOICES.some(({ id }) => id === stored) ? stored : THEME_SYSTEM;
  useEffect(() => {
    const media = darkPreference();
    const apply = () => applyMode(isDarkChoice(choice, media?.matches) ? Mode.Dark : Mode.Light);
    apply();
    if (choice !== THEME_SYSTEM || !media) return undefined;
    media.addEventListener?.('change', apply);
    return () => media.removeEventListener?.('change', apply);
  }, [choice]);
  return [choice, setChoice];
};

export default useThemeMode;
