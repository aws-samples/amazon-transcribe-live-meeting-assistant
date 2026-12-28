/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

import { describe, expect, it } from 'vitest';
import { govMeetingLinkHint, isGovMeetingLink, meetingLinkCloud, meetingLinkPlatformError } from './meeting-clouds';
import { meetingIdError } from './vp-form';
import { zoomMeetingLinkHint } from './launch-settings';

describe('meetingLinkCloud', () => {
  it('names the cloud of Zoom and ZoomGov links', () => {
    expect(meetingLinkCloud('https://us05web.zoom.us/j/81234567890?pwd=x')).toEqual({
      platform: 'ZOOM',
      cloud: 'Zoom',
    });
    expect(meetingLinkCloud('https://agency.zoomgov.com/j/1601234567?pwd=x')).toEqual({
      platform: 'ZOOM',
      cloud: 'ZoomGov',
    });
    expect(meetingLinkCloud('https://www.zoomgov.mil/j/1621234567')).toEqual({ platform: 'ZOOM', cloud: 'ZoomGov' });
  });

  it('names the cloud of Teams links: commercial (and GCC), GCC High and DoD', () => {
    expect(meetingLinkCloud('https://teams.microsoft.com/meet/1?p=a').cloud).toBe('Teams');
    expect(meetingLinkCloud('https://teams.live.com/meet/1').cloud).toBe('Teams');
    expect(meetingLinkCloud('https://teams.microsoft.us/l/meetup-join/x').cloud).toBe('Teams GCC High');
    expect(meetingLinkCloud('https://gov.teams.microsoft.us/meet/1?p=a').cloud).toBe('Teams GCC High');
    expect(meetingLinkCloud('https://dod.teams.microsoft.us/l/meetup-join/x').cloud).toBe('Teams DoD');
  });

  it('does not match look-alike hosts, other platforms or bare IDs', () => {
    expect(meetingLinkCloud('https://zoomgov.com.example.com/j/1')).toBeNull();
    expect(meetingLinkCloud('https://notzoomgov.com/j/1')).toBeNull();
    expect(meetingLinkCloud('https://teams.microsoft.us.example.com/meet/1')).toBeNull();
    expect(meetingLinkCloud('https://acme.webex.com/meet/pr1')).toBeNull();
    expect(meetingLinkCloud('1601234567')).toBeNull();
    expect(meetingLinkCloud('')).toBeNull();
  });

  it('marks only the government clouds as government links', () => {
    expect(isGovMeetingLink('https://agency.zoomgov.com/j/1')).toBe(true);
    expect(isGovMeetingLink('https://gov.teams.microsoft.us/meet/1')).toBe(true);
    expect(isGovMeetingLink('https://dod.teams.microsoft.us/meet/1')).toBe(true);
    expect(isGovMeetingLink('https://zoom.us/j/1')).toBe(false);
    expect(isGovMeetingLink('https://teams.microsoft.com/meet/1')).toBe(false);
  });
});

describe('meetingLinkPlatformError', () => {
  it('asks for the right platform when a link is entered under another', () => {
    expect(meetingLinkPlatformError('TEAMS', 'https://agency.zoomgov.com/j/1601234567')).toBe(
      'This is a ZoomGov link. Choose Zoom as the platform.',
    );
    expect(meetingLinkPlatformError('ZOOM', 'https://gov.teams.microsoft.us/meet/1?p=a')).toBe(
      'This is a Teams GCC High link. Choose Microsoft Teams as the platform.',
    );
    expect(
      meetingIdError({ meetingPlatform: 'WEBEX', meetingId: 'https://dod.teams.microsoft.us/l/meetup-join/x' }),
    ).toBe('This is a Teams DoD link. Choose Microsoft Teams as the platform.');
  });

  it('says nothing for a matching platform, a bare ID or an unknown host', () => {
    expect(meetingLinkPlatformError('ZOOM', 'https://agency.zoomgov.com/j/1601234567')).toBe('');
    expect(meetingLinkPlatformError('TEAMS', 'https://dod.teams.microsoft.us/meet/1')).toBe('');
    expect(meetingLinkPlatformError('ZOOM', '1601234567')).toBe('');
    expect(meetingLinkPlatformError('WEBEX', 'https://acme.webex.com/meet/pr1')).toBe('');
    expect(meetingIdError({ meetingPlatform: 'ZOOM', meetingId: 'https://zoom.us/j/1' })).toBe('');
  });
});

describe('govMeetingLinkHint', () => {
  it('explains how a government-cloud meeting is joined', () => {
    expect(govMeetingLinkHint('ZOOM', 'https://agency.zoomgov.com/j/1601234567')).toMatch(/^ZoomGov link: /);
    expect(govMeetingLinkHint('TEAMS', 'https://gov.teams.microsoft.us/meet/1?p=a')).toMatch(/^Teams GCC High link: /);
    expect(govMeetingLinkHint('TEAMS', 'https://dod.teams.microsoft.us/meet/1?p=a')).toMatch(/^Teams DoD link: /);
  });

  it('is null for commercial links, bare IDs and a platform mismatch', () => {
    expect(govMeetingLinkHint('ZOOM', 'https://zoom.us/j/1')).toBeNull();
    expect(govMeetingLinkHint('TEAMS', 'https://teams.microsoft.com/meet/1')).toBeNull();
    expect(govMeetingLinkHint('ZOOM', '1601234567')).toBeNull();
    expect(govMeetingLinkHint('ZOOM', 'https://gov.teams.microsoft.us/meet/1')).toBeNull();
  });

  it('the Zoom link hint names zoomgov.com', () => {
    expect(zoomMeetingLinkHint('ZOOM', 'https://agency.zoomgov.com/j/1')).toMatch(/zoomgov\.com/);
  });
});
