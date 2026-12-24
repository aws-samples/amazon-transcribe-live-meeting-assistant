/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Playable links to a meeting's recordings, which the server signs for a short
 * time after checking that the reader can open the meeting: the
 * getMeetingRecordingLinks query for an Admin or a User, and
 * getParticipantMeetingRecordings for a Participant
 * (participant-meetings/participant-meeting.js). Both are answered by
 * participant_meeting_resolver.
 *
 * `recordingLinks(fetchLinks, { matches })` gives `load()`, which reads the
 * links, and `sign(name)`, which gives the link of one recording: the meeting
 * player and the file links call it each time they need one, and again with
 * `{ fresh: true }` when a link they were given has stopped working, so a
 * playback longer than a link lasts carries on. A read is reused for
 * LINKS_REUSE_MS, so a page that reads the links once serves the player's
 * first request and the requests for each recording in turn.
 */
import { generateClient } from '../../api/client-shim';

import getMeetingRecordingLinks from '../../graphql/queries/getMeetingRecordingLinks';

/** How long a read of the recording links is reused. Far shorter than a link lasts. */
export const LINKS_REUSE_MS = 30000;

/**
 * @param {Function} fetchLinks reads the meeting's links: [{ Kind, SessionNumber, Url, ExpiresInSeconds, ... }]
 * @param {object} options
 * @param {Function} options.matches whether a link is the recording a name stands for: (link, name) => boolean
 * @returns {{ load: Function, sign: Function }}
 */
export const recordingLinks = (fetchLinks, { matches, now = () => Date.now(), reuseMs = LINKS_REUSE_MS } = {}) => {
  let last = null;
  const load = async ({ fresh = false } = {}) => {
    if (fresh || !last || now() - last.at > reuseMs) last = { at: now(), links: fetchLinks() };
    const { links } = last;
    try {
      return (await links) || [];
    } catch (error) {
      if (last?.links === links) last = null;
      throw error;
    }
  };
  const sign = async (name, { fresh = false } = {}) => {
    const link = (await load({ fresh })).find((candidate) => candidate?.Url && matches(candidate, name));
    if (!link) throw new Error('The recording is no longer available.');
    return link.Url;
  };
  return { load, sign };
};

/** An Admin's or a User's link names the stored link it plays, as the meeting record (getCall) holds it. */
export const storedLinkMatches = (link, url) => Boolean(url) && link.RecordingUrl === url;

/** A meeting's recording links, through getMeetingRecordingLinks. */
export const fetchMeetingRecordingLinks = async (callId) => {
  const result = await generateClient().graphql({ query: getMeetingRecordingLinks, variables: { CallId: callId } });
  return result?.data?.getMeetingRecordingLinks || [];
};

/**
 * The links of one meeting for an Admin or a User; `sign(storedUrl)` gives the
 * playable link for the recording a stored link (item.recordingUrl and the
 * like) names.
 */
export const meetingRecordingLinks = (callId, { fetchLinks = fetchMeetingRecordingLinks, ...options } = {}) =>
  recordingLinks(() => fetchLinks(callId), { matches: storedLinkMatches, ...options });
