/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The item a realtime "stub" names, read again.
 *
 * A message too large for one WebSocket frame (a meeting with a long summary
 * or agenda, a large whiteboard) arrives as a stub naming the item
 * (`{CallId, WhiteboardId, ...}`). The realtime client reads the item with the
 * query below and delivers it as an ordinary message. A field with no query
 * here delivers the stub's reference itself, which carries the item's keys.
 */

/** subscription field -> [query field, (ref) -> its arguments] */
export const STUB_QUERIES = {
  onUpdateCall: ['getCall', (ref) => ({ CallId: ref.CallId })],
  onMeetingWhiteboard: ['getMeetingWhiteboard', (ref) => ({ CallId: ref.CallId, WhiteboardId: ref.WhiteboardId })],
  onUpdateMeetingConsent: ['getMeetingConsent', (ref) => ({ CallId: ref.CallId })],
};

/**
 * The item for `ref`, read with `callField(field, args)` (rest-client's), or
 * `ref` itself when the field has no query or the reference lacks its keys.
 */
export const stubRefetch = async (callField, field, ref) => {
  const entry = STUB_QUERIES[field];
  if (!entry || !ref) return ref || null;
  const [query, argsOf] = entry;
  const args = argsOf(ref);
  if (Object.values(args).some((value) => value === undefined || value === null)) return ref;
  const value = await callField(query, args);
  return value && typeof value === 'object' ? { ...ref, ...value } : ref;
};
