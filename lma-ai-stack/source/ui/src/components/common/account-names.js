/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The names an LMA account goes by in meetings: a display name and up to five
 * short names, by which a meeting's attendees are matched to its participant
 * list for their consent given in advance.
 *
 * The limits are the server's (lma_consent/account_names.py in the
 * configuration layer), repeated here so a form can say what is wrong before it
 * is sent; the server checks them again. See
 * docs/meeting-consent.md#the-match-is-by-display-name.
 */

export const MAX_DISPLAY_NAME_CHARS = 100;
export const MAX_SHORT_NAMES = 5;
export const MAX_SHORT_NAME_CHARS = 50;

// Control characters, < and >, which the server refuses.
// eslint-disable-next-line no-control-regex
const REFUSED = /[<>\u0000-\u001f\u007f-\u009f]/;

const collapse = (text) => (text || '').split(/\s+/).filter(Boolean).join(' ');
const key = (text) => collapse(text).toLowerCase();

/** Short names typed as one line, separated by commas: trimmed, each kept once ignoring case. */
export const parseShortNames = (text) => {
  const seen = new Set();
  return (text || '')
    .split(',')
    .map(collapse)
    .filter((name) => {
      if (!name || seen.has(key(name))) return false;
      seen.add(key(name));
      return true;
    });
};

/** Short names as the form shows them. */
export const shortNamesText = (names) => (names || []).join(', ');

/** What is wrong with the display name, as the server would refuse it, or ''. */
export const displayNameProblem = (displayName) => {
  if (REFUSED.test(displayName || '')) return 'The display name cannot contain control characters, < or >.';
  if (collapse(displayName).length > MAX_DISPLAY_NAME_CHARS) {
    return `The display name must be at most ${MAX_DISPLAY_NAME_CHARS} characters.`;
  }
  return '';
};

/** What is wrong with the short names, as the server would refuse them, or ''. */
export const shortNamesProblem = (displayName, shortNames) => {
  const display = collapse(displayName);
  const shorts = (shortNames || []).filter((name) => key(name) !== key(display));
  if (shorts.some((name) => REFUSED.test(name))) return 'A short name cannot contain control characters, < or >.';
  if (shorts.some((name) => name.length > MAX_SHORT_NAME_CHARS)) {
    return `Each short name must be at most ${MAX_SHORT_NAME_CHARS} characters.`;
  }
  if (shorts.length > MAX_SHORT_NAMES) return `At most ${MAX_SHORT_NAMES} short names.`;
  return '';
};

/** What is wrong with the names, as the server would refuse them, or '' when nothing is. */
export const namesProblem = (displayName, shortNames) =>
  displayNameProblem(displayName) || shortNamesProblem(displayName, shortNames);

/** The names as a mutation sends them. */
export const namesInput = (displayName, shortNamesTyped) => ({
  displayName: collapse(displayName),
  shortNames: parseShortNames(shortNamesTyped),
});

/** How a user's names read in a list: "Display name (short, names)", or '-' with none. */
export const namesSummary = (displayName, shortNames, fallback = '') => {
  const display = displayName || fallback || '';
  const shorts = (shortNames || []).length ? ` (${shortNames.join(', ')})` : '';
  return `${display}${shorts}`.trim() || '-';
};

// ── phone numbers ──────────────────────────────────────────────────────────
// The numbers a person joins meetings from by phone, kept as their digits with
// the country code (E.164 without the +). The rules are the server's
// (lma_consent/phone_numbers.py); see docs/meeting-consent.md#attendees-who-join-by-phone.

export const MAX_PHONE_NUMBERS = 3;
const MIN_PHONE_DIGITS = 7;
const MAX_PHONE_DIGITS = 15;

/** Phone numbers typed as one line, separated by commas: trimmed, empty ones dropped. */
export const parsePhoneNumbers = (text) =>
  (text || '')
    .split(',')
    .map((n) => n.trim())
    .filter(Boolean);

/** A kept number (digits with the country code) as it is shown: +12025550123. */
export const phoneNumberText = (digits) => (digits ? `+${digits}` : '');

/** Kept numbers as the form shows them. */
export const phoneNumbersText = (numbers) => (numbers || []).map(phoneNumberText).join(', ');

/** What is wrong with one typed number, as the server would refuse it, or ''. */
export const phoneNumberProblem = (typed) => {
  const text = (typed || '').trim();
  let rest = null;
  if (text.startsWith('+')) rest = text.slice(1);
  else if (text.startsWith('00')) rest = text.slice(2);
  if (rest === null) return `Write ${text} with its country code, starting with +, for example +1 202 555 0123.`;
  if (!/^[0-9\s().-]*$/.test(rest)) return `${text} can hold only digits, spaces and the characters + - . ( ).`;
  const digits = rest.replace(/[^0-9]/g, '');
  if (digits.length < MIN_PHONE_DIGITS || digits.length > MAX_PHONE_DIGITS) {
    return `${text} must have ${MIN_PHONE_DIGITS} to ${MAX_PHONE_DIGITS} digits, country code included.`;
  }
  if (digits.startsWith('0')) return `In ${text}, a country code does not start with 0.`;
  return '';
};

/** The digits a typed number is kept as, or '' when it is malformed. */
const phoneDigits = (typed) => (phoneNumberProblem(typed) ? '' : typed.replace(/^\s*(\+|00)/, '').replace(/\D/g, ''));

/** What is wrong with the typed numbers, as the server would refuse them, or ''. */
export const phoneNumbersProblem = (typed) => {
  const numbers = typed || [];
  const problem = numbers.map(phoneNumberProblem).find(Boolean);
  if (problem) return problem;
  if (new Set(numbers.map(phoneDigits)).size > MAX_PHONE_NUMBERS) return `At most ${MAX_PHONE_NUMBERS} phone numbers.`;
  return '';
};

/** Whether the typed numbers are the ones kept, once each is read as the server keeps it. */
export const samePhoneNumbers = (kept, typed) =>
  JSON.stringify([...new Set((typed || []).map(phoneDigits))]) === JSON.stringify(kept || []);
