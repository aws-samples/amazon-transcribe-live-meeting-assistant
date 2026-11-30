/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The requests to be added to a meeting's participant list, read from the
 * meeting's notifications, for the Participants section (MeetingParticipants'
 * `requests`).
 *
 * A request made on a meeting that exists, and one kept on a Virtual
 * Participant and published to the meeting it created, is the meeting's
 * `participant_list_request` notification (lma_consent.advance
 * participant_list_request_notification), one per address. Its copy action
 * holds the person as `Name <address>`, or the address alone; the name never
 * holds `<` or `>` (the resolver removes them). See
 * docs/meeting-consent.md#consent-given-in-advance.
 */

export const PARTICIPANT_LIST_REQUEST_TYPE = 'participant_list_request';

const payloadOf = (payload) => {
  if (payload && typeof payload === 'object') return payload;
  try {
    const parsed = JSON.parse(payload || '');
    return parsed && typeof parsed === 'object' ? parsed : null;
  } catch (e) {
    return null;
  }
};

/** `Name <address>` or `address` as { name, email }; null for anything else. */
export const personOf = (text) => {
  if (typeof text !== 'string') return null;
  const trimmed = text.trim();
  const match = /^(.*)<([^<>\s]+@[^<>\s]+)>$/.exec(trimmed);
  if (match) return { name: match[1].trim(), email: match[2].toLowerCase() };
  if (/^[^<>\s]+@[^<>\s]+$/.test(trimmed)) return { name: '', email: trimmed.toLowerCase() };
  return null;
};

/**
 * The people who asked to be added, once per address (the newest request
 * kept), from `notifications` (items as listMeetingNotifications answers
 * them). Expired notifications are left out; a notification the user
 * dismissed is not, since dismissing changes only the drawer.
 */
export const participantListRequests = (notifications, now = Date.now()) => {
  const byEmail = new Map();
  (notifications || [])
    .filter((n) => n?.Type === PARTICIPANT_LIST_REQUEST_TYPE)
    .filter((n) => !n.ExpiresAt || Date.parse(n.ExpiresAt) > now)
    .sort((a, b) => (a.UpdatedAt || a.CreatedAt || '').localeCompare(b.UpdatedAt || b.CreatedAt || ''))
    .forEach((n) => {
      const copy = (n.Actions || []).find((a) => `${a?.Kind || ''}`.toUpperCase() === 'COPY');
      const person = personOf(payloadOf(copy?.Payload)?.text);
      if (person) byEmail.set(person.email, person);
    });
  return [...byEmail.values()];
};
