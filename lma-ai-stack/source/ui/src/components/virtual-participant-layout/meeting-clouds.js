/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

// The cloud a pasted Zoom or Teams link is on, as the Virtual Participant
// reads it (lma-virtual-participant-stack/backend/src/meeting-clouds.ts):
// Zoom on zoom.us; ZoomGov on zoomgov.com or zoomgov.mil; Teams on
// teams.microsoft.com, teams.cloud.microsoft or teams.live.com (GCC uses these
// too); Teams GCC High on teams.microsoft.us and gov.teams.microsoft.us; and
// Teams DoD on dod.teams.microsoft.us. Subdomains of each count as the same
// cloud; a host that only contains one of these names does not.

const CLOUDS = [
  { platform: 'ZOOM', cloud: 'Zoom', suffixes: ['zoom.us'] },
  { platform: 'ZOOM', cloud: 'ZoomGov', suffixes: ['zoomgov.com', 'zoomgov.mil'] },
  // DoD before GCC High: dod.teams.microsoft.us is under teams.microsoft.us too.
  { platform: 'TEAMS', cloud: 'Teams DoD', suffixes: ['dod.teams.microsoft.us'] },
  { platform: 'TEAMS', cloud: 'Teams GCC High', suffixes: ['teams.microsoft.us'] },
  { platform: 'TEAMS', cloud: 'Teams', suffixes: ['teams.microsoft.com', 'teams.cloud.microsoft', 'teams.live.com'] },
];

const PLATFORM_NAMES = { ZOOM: 'Zoom', TEAMS: 'Microsoft Teams' };

const hostOf = (value) => {
  const text = String(value || '').trim();
  if (!/^https?:\/\//i.test(text)) return '';
  try {
    return new URL(text).hostname.toLowerCase();
  } catch {
    return '';
  }
};

/** The platform and cloud of a Zoom or Teams link, e.g. { platform: 'ZOOM', cloud: 'ZoomGov' }; null otherwise. */
export const meetingLinkCloud = (value) => {
  const host = hostOf(value);
  if (!host) return null;
  const match = CLOUDS.find(({ suffixes }) => suffixes.some((s) => host === s || host.endsWith(`.${s}`)));
  return match ? { platform: match.platform, cloud: match.cloud } : null;
};

/** Whether a link is on a government cloud (ZoomGov, Teams GCC High or DoD). */
export const isGovMeetingLink = (value) => {
  const found = meetingLinkCloud(value);
  return !!found && found.cloud !== 'Zoom' && found.cloud !== 'Teams';
};

/**
 * The form's error for a Zoom or Teams link entered under another platform,
 * or '' when there is nothing to say.
 */
export const meetingLinkPlatformError = (platform, meetingId) => {
  const found = meetingLinkCloud(meetingId);
  if (!found || found.platform === platform) return '';
  return `This is a ${found.cloud} link. Choose ${PLATFORM_NAMES[found.platform]} as the platform.`;
};

/** What the Virtual Participant does with a government-cloud link, or null for any other value. */
export const govMeetingLinkHint = (platform, meetingId) => {
  const found = meetingLinkCloud(meetingId);
  if (!found || found.platform !== platform || !isGovMeetingLink(meetingId)) return null;
  if (found.platform === 'ZOOM') {
    return (
      'ZoomGov link: the virtual participant joins on ZoomGov as a guest with the web client. A stored ' +
      'Zoom account and the Zoom Meeting SDK are zoom.us only and are not used.'
    );
  }
  return (
    `${found.cloud} link: the virtual participant joins as a guest with the ${found.cloud} web client, ` +
    'not through Azure Communication Services.'
  );
};
