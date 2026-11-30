/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { browserLocalStorage } from './use-assistant-panel';

export const NOTIFICATIONS_DRAWER_ID = 'meeting-notifications';
export const SIZE_STORAGE_KEY = 'lma-meeting-notifications-size';
export const DEFAULT_SIZE = 360;

const readSize = (storage) => {
  try {
    const size = Number(storage?.getItem(SIZE_STORAGE_KEY));
    return Number.isFinite(size) && size >= 200 ? size : DEFAULT_SIZE;
  } catch {
    return DEFAULT_SIZE;
  }
};

/**
 * Whether the meeting page's Notifications drawer is open, its width, and
 * whether its trigger shows a badge.
 *
 * The drawer holds the meeting's notifications other than guidance, which is
 * in the page's Live panel (notification-views.js). It never opens by itself:
 * a notification that arrives while the page is open and the drawer is closed
 * puts a badge on its trigger, until the drawer is opened, so news about the
 * meeting does not push the page aside while someone is running it. Its width
 * is remembered in this browser. `liveArrivals` is the drawer's count of
 * notifications that arrived while the page was open.
 */
const useNotificationsDrawer = ({ callId, liveArrivals, storage = browserLocalStorage() }) => {
  const [open, setOpen] = useState(false);
  const [badge, setBadge] = useState(false);
  const [size, setSize] = useState(() => readSize(storage));
  const seenArrivals = useRef(0);

  useEffect(() => {
    setOpen(false);
    setBadge(false);
    seenArrivals.current = 0;
  }, [callId]);

  useEffect(() => {
    if (!callId || liveArrivals <= seenArrivals.current) {
      seenArrivals.current = liveArrivals;
      return;
    }
    seenArrivals.current = liveArrivals;
    if (!open) setBadge(true);
  }, [callId, liveArrivals, open]);

  const change = useCallback((next) => {
    setOpen(next);
    if (next) setBadge(false);
  }, []);

  // Put away for another drawer (Help), which is not the user closing it.
  const hide = useCallback(() => setOpen(false), []);

  const resize = useCallback(
    (next) => {
      setSize(next);
      try {
        storage?.setItem(SIZE_STORAGE_KEY, String(Math.round(next)));
      } catch {
        // Storage unavailable: the width lasts for this page only.
      }
    },
    [storage],
  );

  return { open, setOpen: change, hide, badge, size, resize };
};

export default useNotificationsDrawer;
