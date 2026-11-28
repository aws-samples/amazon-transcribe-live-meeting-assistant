/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The Live panel's guidance feed, as data: the order its cards are shown in,
 * the words each kind of card is labelled with, and how long ago a card
 * arrived. Kept apart from GuidanceFeed.jsx so it can be tested without a page.
 * See docs/live-guidance.md#on-the-meeting-page.
 */

/** How a card's kind is named on it: short words, as the card's first line. */
export const KIND_LABELS = {
  ask_question: 'Question to ask',
  uncovered_topic: 'Not yet covered',
  clarify: 'To clarify',
  risk_probe: 'Risk',
  action_missing_owner: 'No owner',
  action_missing_due_date: 'No due date',
  time_check: 'Time check',
  meeting_digest: 'Digest',
  fact_check: 'Fact check',
  lookup: 'Lookup',
};

/** The words for a kind the panel does not name, from its type: "budget_note" reads "Budget note". */
const fromType = (type) => {
  const words = String(type || '')
    .replace(/[_-]+/g, ' ')
    .trim();
  return words ? words[0].toUpperCase() + words.slice(1) : 'Guidance';
};

/**
 * The label on a card: its kind for live guidance, and "Note" for one an AI
 * assistant pushed over MCP, whose type the panel does not know.
 */
export const kindLabel = (notification) => {
  if (KIND_LABELS[notification?.Type]) return KIND_LABELS[notification.Type];
  if (notification?.Source === 'mcp') return 'Note';
  return fromType(notification?.Type);
};

/** Severities that ask for attention now. */
export const ATTENTION_SEVERITIES = ['URGENT', 'WARNING'];

/** How long an urgent or warning card stays at the top of the feed. */
export const ATTENTION_WINDOW_MS = 10 * 60 * 1000;

/** When a card last changed: an update through its dedup key counts as news. */
export const cardTime = (notification) => Date.parse(notification?.UpdatedAt || notification?.CreatedAt || '') || 0;

/** Whether a card is shown at the top: urgent or warning, and changed in the last ten minutes. */
export const needsAttention = (notification, now) =>
  ATTENTION_SEVERITIES.includes(notification?.Severity) && now - cardTime(notification) < ATTENTION_WINDOW_MS;

/**
 * The feed's order: urgent and warning cards from the last ten minutes first,
 * then every other card, each group newest first (by when it last changed).
 * The id breaks a tie, so two cards at the same moment keep one order.
 */
export const orderFeed = (items, now) =>
  [...(items || [])].sort((a, b) => {
    const attention = Number(needsAttention(b, now)) - Number(needsAttention(a, now));
    if (attention) return attention;
    return cardTime(b) - cardTime(a) || String(b.NotificationId).localeCompare(String(a.NotificationId));
  });

/** How long ago a card changed, in a few words: "just now", "4 min ago", "2 h ago", or its time of day. */
export const ago = (iso, now) => {
  const at = Date.parse(iso || '');
  if (!at) return '';
  const seconds = Math.max(0, Math.round((now - at) / 1000));
  if (seconds < 45) return 'just now';
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 6) return `${hours} h ago`;
  return new Date(at).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
};

/** A body longer than this is shown cut to a few lines, with "Show more". */
export const LONG_BODY_CHARS = 180;

export const isLongBody = (body) => String(body || '').length > LONG_BODY_CHARS;

/** The CSS modifier for a card's severity: the colour of its edge. */
export const severityClass = (severity) =>
  ({ URGENT: 'urgent', WARNING: 'warning', SUGGESTION: 'suggestion' }[severity] || 'info');
