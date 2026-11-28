/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * How the meeting page's Live panel is laid out, remembered in this browser:
 * its width beside the tabs (30% of the page until its edge is dragged), the
 * share of its height the guidance feed may take above the assistant chat, and
 * whether the feed is folded. Each is remembered for every meeting; the panel
 * being open is remembered separately (use-assistant-panel.js).
 */
import { useCallback, useState } from 'react';

export const WIDTH_KEY = 'lma-live-panel-width';
export const FEED_SHARE_KEY = 'lma-live-panel-feed-share';
export const FEED_FOLDED_KEY = 'lma-live-panel-feed-folded';

/** The panel's width until the viewer drags its edge: 30% of the page, between these. */
export const DEFAULT_WIDTH_CSS = 'clamp(340px, 30%, 440px)';
export const MIN_WIDTH = 320;
export const MAX_WIDTH = 760;
/** The least room the tabs keep beside the panel; the panel is narrowed to leave it. */
export const MIN_TABS_WIDTH = 600;

export const DEFAULT_FEED_SHARE = 0.5;
export const MIN_FEED_SHARE = 0.15;
export const MAX_FEED_SHARE = 0.8;

const clamp = (value, low, high) => Math.min(high, Math.max(low, value));

/** The widest the panel may be on a page `bodyWidth` wide, leaving the tabs their room. */
export const maxWidthFor = (bodyWidth) =>
  bodyWidth > 0 ? clamp(bodyWidth - MIN_TABS_WIDTH, MIN_WIDTH, MAX_WIDTH) : MAX_WIDTH;

export const clampWidth = (width, bodyWidth = 0) => clamp(Math.round(width), MIN_WIDTH, maxWidthFor(bodyWidth));

export const clampFeedShare = (share) => clamp(share, MIN_FEED_SHARE, MAX_FEED_SHARE);

const readNumber = (storage, key) => {
  try {
    const value = Number(storage?.getItem(key));
    return Number.isFinite(value) && value > 0 ? value : null;
  } catch {
    return null;
  }
};

const write = (storage, key, value) => {
  try {
    storage?.setItem(key, String(value));
  } catch {
    // Storage full or unavailable: the choice lasts for this page only.
  }
};

const useLivePanelLayout = ({ storage = window.localStorage } = {}) => {
  // null until the viewer has dragged the panel's edge: the panel then takes DEFAULT_WIDTH_CSS.
  const [width, setWidthState] = useState(() => {
    const stored = readNumber(storage, WIDTH_KEY);
    return stored ? clampWidth(stored) : null;
  });
  const [feedShare, setFeedShareState] = useState(() => {
    const stored = readNumber(storage, FEED_SHARE_KEY);
    return stored ? clampFeedShare(stored) : DEFAULT_FEED_SHARE;
  });
  const [feedFolded, setFeedFoldedState] = useState(() => {
    try {
      return storage?.getItem(FEED_FOLDED_KEY) === 'true';
    } catch {
      return false;
    }
  });

  // `remember` is false while a drag is under way, so only where it ends is stored.
  const setWidth = useCallback(
    (next, { remember = true } = {}) => {
      const value = clampWidth(next);
      setWidthState(value);
      if (remember) write(storage, WIDTH_KEY, value);
    },
    [storage],
  );
  const setFeedShare = useCallback(
    (next, { remember = true } = {}) => {
      const value = clampFeedShare(next);
      setFeedShareState(value);
      if (remember) write(storage, FEED_SHARE_KEY, value.toFixed(3));
    },
    [storage],
  );
  const setFeedFolded = useCallback(
    (folded) => {
      setFeedFoldedState(folded);
      write(storage, FEED_FOLDED_KEY, folded ? 'true' : 'false');
    },
    [storage],
  );

  // The grid column's width, leaving the tabs their room (MIN_TABS_WIDTH) whatever was dragged.
  const widthCss =
    width === null ? DEFAULT_WIDTH_CSS : `max(${MIN_WIDTH}px, min(${width}px, calc(100% - ${MIN_TABS_WIDTH}px)))`;

  return { width, widthCss, setWidth, feedShare, setFeedShare, feedFolded, setFeedFolded };
};

export default useLivePanelLayout;
