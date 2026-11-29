/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * A choice remembered for the signed-in user in this browser's localStorage:
 * `[value, setValue]`, like useState, with the value read again when the user
 * changes. The key has the same form as the Live panel's own choices
 * (`<prefix>:<username>`, use-assistant-panel.js), so each user of a shared
 * browser has their own. Where storage is unavailable or full (a private
 * window, an embed with storage blocked) the choice lasts for the page only.
 */
import { useCallback, useEffect, useState } from 'react';
import { keyFor } from './use-assistant-panel';

export const readChoice = (storage, key, fallback) => {
  try {
    const raw = storage?.getItem(key);
    return raw === null || raw === undefined ? fallback : JSON.parse(raw);
  } catch {
    return fallback;
  }
};

export const writeChoice = (storage, key, value) => {
  try {
    storage?.setItem(key, JSON.stringify(value));
  } catch {
    // Storage full or unavailable: the choice lasts for this page only.
  }
};

const browserStorage = () => (typeof window === 'undefined' ? null : window.localStorage);

const useRememberedChoice = (prefix, username, fallback, storage = browserStorage()) => {
  const key = keyFor(prefix, username);
  const [value, setValueState] = useState(() => readChoice(storage, key, fallback));
  useEffect(() => {
    // The fallback is a constant of the caller's; the key is what changes.
    setValueState(readChoice(storage, key, fallback));
  }, [key]);
  const setValue = useCallback(
    (next) => {
      setValueState((previous) => {
        const resolved = typeof next === 'function' ? next(previous) : next;
        writeChoice(storage, key, resolved);
        return resolved;
      });
    },
    [key, storage],
  );
  return [value, setValue];
};

export default useRememberedChoice;
