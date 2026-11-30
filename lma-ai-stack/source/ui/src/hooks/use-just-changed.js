/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { useEffect, useRef, useState } from 'react';

/** How long a change is marked. */
export const JUST_CHANGED_MS = 8000;

/**
 * Whether `value` changed in the last few seconds while the page was open. The
 * first value seen, and the first after `resetKey` changes (another meeting),
 * is not a change.
 */
const useJustChanged = (value, resetKey, { forMs = JUST_CHANGED_MS } = {}) => {
  const [changed, setChanged] = useState(false);
  const previous = useRef({ key: resetKey, value });
  useEffect(() => {
    const last = previous.current;
    previous.current = { key: resetKey, value };
    if (last.key !== resetKey || !value || last.value === value || !last.value) {
      if (last.key !== resetKey) setChanged(false);
      return undefined;
    }
    setChanged(true);
    const timer = setTimeout(() => setChanged(false), forMs);
    return () => clearTimeout(timer);
  }, [value, resetKey, forMs]);
  return changed;
};

export default useJustChanged;
