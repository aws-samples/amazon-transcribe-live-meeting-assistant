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
  next_best_question: 'Next question',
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

/**
 * The feed's order while the page is open: a card keeps the place it was
 * shown in, so nothing moves under the reader's eyes (an urgent card ageing
 * out of its ten minutes, a card updated through its dedup key); a card that
 * was not shown yet goes above them all, in orderFeed's order among
 * themselves. `placed` is the ids in the order last shown, or null for the
 * first showing, which is orderFeed's order. Answers the cards in order.
 */
export const stableOrder = (items, placed, now) => {
  if (!placed) return orderFeed(items, now);
  const seen = new Set(placed);
  const byId = new Map((items || []).map((item) => [item.NotificationId, item]));
  const added = orderFeed(
    (items || []).filter((item) => !seen.has(item.NotificationId)),
    now,
  );
  const kept = placed.filter((id) => byId.has(id)).map((id) => byId.get(id));
  return [...added, ...kept];
};

/**
 * The ref live guidance's final pass, at the meeting's end, puts on its cards
 * (live_guidance_analyzer pure.AFTER_MEETING_REF), and the heading the feed
 * shows them under.
 */
export const AFTER_MEETING_REF = 'phase:after-meeting';
export const AFTER_MEETING_LABEL = 'After the meeting';
export const DURING_MEETING_LABEL = 'During the meeting';

/** Whether a card was raised after the meeting ended, by the final pass. */
export const isAfterMeeting = (notification) =>
  Array.isArray(notification?.Refs) && notification.Refs.includes(AFTER_MEETING_REF);

/**
 * The feed's cards in two groups, each in the order given: those raised after
 * the meeting, then the others. A group is empty when no card is in it.
 */
export const byPhase = (items) => {
  const after = [];
  const during = [];
  (items || []).forEach((item) => (isAfterMeeting(item) ? after : during).push(item));
  return { after, during };
};

/** A fact check's verdict words in its title ("Possibly inaccurate: …"), and the correction its sources give. */
const SOURCES_SAY = /\*\*What the sources say:\*\*\s*([^\n]+)/;
/** The verdicts a fact check's title starts with (live_guidance_analyzer checks.TITLE_PREFIX). */
export const FACT_CHECK_VERDICTS = ['Possibly inaccurate', 'Worth checking', 'Consistent with sources'];
/** The longest headline a card shows; the rest of the correction is in its details. */
export const MAX_HEADLINE_CHARS = 140;

/** Markdown escapes (`\.`) and emphasis taken out, for a line shown as plain text. */
const plainText = (text) =>
  String(text || '')
    // Emphasis and code marks first, then the escapes, so an escaped mark stays as text.
    .replace(/(?<!\\)(\*\*|__|`)/g, '')
    .replace(/(?<![\\\w])[*_](?=\S)|(?<=\S)(?<!\\)[*_](?!\w)/g, '')
    .replace(/\\([\\`*_{}[\]()#+\-.!|<>~])/g, '$1')
    .trim();

/**
 * How a fact check is headed: by what the sources say (the correction, its
 * first sentence) rather than by the claim's subject, with the verdict
 * ("Possibly inaccurate", "Worth checking") beside the card's kind. Null for
 * any other card, or a fact check whose body has no such line.
 */
export const factCheckHeadline = (notification) => {
  if (notification?.Type !== 'fact_check') return null;
  const match = SOURCES_SAY.exec(notification.Body || '');
  if (!match) return null;
  const said = plainText(match[1]);
  // A sentence ends at . ! or ? before a capital, a digit or the end: not at "e.g. us-east-1".
  const sentence = (said.match(/^.*?[.!?](?=\s+[A-Z0-9"“(]|\s*$)/) || [said])[0];
  const headline =
    sentence.length > MAX_HEADLINE_CHARS ? `${sentence.slice(0, MAX_HEADLINE_CHARS - 1).trimEnd()}…` : sentence;
  const titleVerdict = String(notification.Title || '')
    .split(':')[0]
    .trim();
  const verdict = FACT_CHECK_VERDICTS.includes(titleVerdict) ? titleVerdict : '';
  return headline ? { headline, verdict } : null;
};
