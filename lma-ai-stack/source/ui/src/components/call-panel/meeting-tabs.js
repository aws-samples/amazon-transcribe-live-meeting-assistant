/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting page's tabs, and which one is shown. Kept free of React so the
 * rules can be tested directly; use-meeting-tab.js keeps the choice in the URL.
 */

export const TAB_SUMMARY = 'summary';
export const TAB_TRANSCRIPT = 'transcript';
/** Running the meeting: its playbook, live guidance and whiteboards. */
export const TAB_LIVE = 'live';
export const TAB_SCREEN_SHARE = 'screen-share';
export const TAB_DETAILS = 'details';

/** The Live tab's label. */
export const LIVE_TAB_LABEL = 'Live';

/** The query parameter that holds the tab: `#/calls/<Meeting ID>?tab=summary`. */
export const TAB_PARAM = 'tab';

/**
 * The tab a meeting opens on when the link names none, or names one it does
 * not have: the transcript while the meeting is running, which is what a live
 * meeting is followed on, and the summary once it has ended, which is what a
 * visit after the meeting is mostly for. useMeetingTab decides it once, as the
 * page opens on a meeting, so a meeting that ends while it is watched stays on
 * the tab shown.
 */
export const defaultTab = ({ isLive = false } = {}) => (isLive ? TAB_TRANSCRIPT : TAB_SUMMARY);

/**
 * The tabs a meeting has, in order. Live for everyone but a Participant (a
 * whiteboard can be made by hand on any meeting, and the playbook and live
 * guidance are shown after it ends); Screen share only for one with key frames.
 */
export const availableTabs = ({ hasKeyframes = false, hasLive = true } = {}) => [
  TAB_SUMMARY,
  TAB_TRANSCRIPT,
  ...(hasLive ? [TAB_LIVE] : []),
  ...(hasKeyframes ? [TAB_SCREEN_SHARE] : []),
  TAB_DETAILS,
];

// Tabs by the names they had before, so a link saved then opens the same tab.
const RENAMED_TABS = { overview: TAB_SUMMARY, whiteboards: TAB_LIVE };

/** The tab to show for a requested one: it, when the meeting has it, and otherwise the default. */
export const resolveTab = (requested, { isLive = false, hasKeyframes = false, hasLive = true } = {}) => {
  const tab = RENAMED_TABS[requested] || requested;
  return availableTabs({ hasKeyframes, hasLive }).includes(tab) ? tab : defaultTab({ isLive });
};
