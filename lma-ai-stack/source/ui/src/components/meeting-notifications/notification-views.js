/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * Where the meeting page shows each category of a meeting's notifications.
 *
 * - The **Live panel** (live-panel/) shows category `guidance`: everything live
 *   guidance publishes (its guidance, fact checks, lookups and digests) and the
 *   notes an AI assistant pushes over MCP (`push_meeting_guidance`).
 * - The **Notifications drawer**, and the folded section above the tabs on a
 *   page without the drawer, shows every other category: LMA's own news about
 *   the meeting (`meeting`: the summary is ready, someone asked to be added to
 *   the participant list) and any category another feature or an MCP client
 *   publishes.
 *
 * So no notification is shown in both places. The meetings layout gives the
 * drawer this view on every meeting page; a Participant's page, the one page
 * without the Live panel's feed, receives no notifications at all.
 *
 * `notificationsView` gives each place the same shape useMeetingNotifications
 * returns, with its items, its visible items and its count of live arrivals
 * narrowed to the categories it shows. Dismissing, restoring and muting go to
 * the shared hook, so a change made in one place is the user's one view.
 */

export const GUIDANCE_CATEGORY = 'guidance';

/** Whether a category is shown in the Live panel rather than the Notifications drawer. */
export const isLivePanelCategory = (category) => category === GUIDANCE_CATEGORY;

/**
 * The part of `notifications` (what useMeetingNotifications returns) whose
 * categories `includes` accepts.
 */
export const notificationsView = (notifications, includes) => {
  if (!notifications) return notifications;
  const keep = (item) => includes(item.Category);
  const arrivals = Object.entries(notifications.arrivalsByCategory || {})
    .filter(([category]) => includes(category))
    .reduce((sum, [, count]) => sum + count, 0);
  return {
    ...notifications,
    items: (notifications.items || []).filter(keep),
    visible: (notifications.visible || []).filter(keep),
    mutedHere: (notifications.mutedHere || []).filter(includes),
    mutedEverywhere: (notifications.mutedEverywhere || []).filter(includes),
    liveArrivals: arrivals,
  };
};

/** The Live panel's notifications. */
export const livePanelView = (notifications) => notificationsView(notifications, isLivePanelCategory);

/** The Notifications drawer's: every category the Live panel does not show. */
export const drawerView = (notifications) =>
  notificationsView(notifications, (category) => !isLivePanelCategory(category));
