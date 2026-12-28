/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Zoom and Teams clouds a meeting host belongs to, and the web-client
 * URL each cloud's meetings are joined on: ZoomGov, Teams GCC High and DoD
 * beside the commercial clouds (GCC uses the commercial Teams domains).
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import {
    isZoomGovOrigin,
    isZoomHost,
    parseTeamsMeetingLink,
    teamsBrowserJoinUrl,
    teamsCloudOfHost,
    teamsCloudOfMeeting,
    zoomCloudOfHost,
    zoomWebOriginForHost,
} from './meeting-clouds.js';
import { MEETING_HOST_PATTERNS, arrivedAtExpectedHost } from './meeting-navigation.js';
import { zoomWebJoinUrl } from './meeting-password.js';
import { MEETING_MEDIA_ORIGINS } from './meeting-permissions.js';

test('Zoom hosts are classed by cloud: zoom.us is Zoom, zoomgov.com and zoomgov.mil are ZoomGov', () => {
    for (const host of ['zoom.us', 'us05web.zoom.us', 'app.zoom.us', 'acme.zoom.us']) {
        assert.equal(zoomCloudOfHost(host), 'zoom', host);
    }
    for (const host of ['zoomgov.com', 'www.zoomgov.com', 'agency.zoomgov.com', 'zoomgov.mil', 'www.zoomgov.mil', 'WWW.ZOOMGOV.COM']) {
        assert.equal(zoomCloudOfHost(host), 'zoomgov', host);
        assert.equal(isZoomHost(host), true, host);
    }
    for (const host of ['zoomgov.com.example.com', 'notzoomgov.com', 'zoom.us.example.com', 'zoom.com', '', 'teams.microsoft.us']) {
        assert.equal(zoomCloudOfHost(host), null, host);
    }
});

test('a Zoom host gives the web origin of its cloud', () => {
    assert.equal(zoomWebOriginForHost('us05web.zoom.us'), 'https://zoom.us');
    assert.equal(zoomWebOriginForHost('agency.zoomgov.com'), 'https://zoomgov.com');
    assert.equal(zoomWebOriginForHost('www.zoomgov.com'), 'https://zoomgov.com');
    assert.equal(zoomWebOriginForHost('www.zoomgov.mil'), 'https://zoomgov.mil');
    assert.equal(zoomWebOriginForHost('example.com'), null);
    assert.equal(isZoomGovOrigin('https://zoomgov.com'), true);
    assert.equal(isZoomGovOrigin('https://zoom.us'), false);
    assert.equal(isZoomGovOrigin(undefined), false);
});

test('the Zoom web-client URL is opened on the meeting cloud origin', () => {
    assert.equal(zoomWebJoinUrl('1601234567', '123456', 'https://zoomgov.com'), 'https://zoomgov.com/wc/1601234567/join');
    assert.equal(
        zoomWebJoinUrl('1601234567', 'Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0.1', 'https://zoomgov.com'),
        'https://zoomgov.com/wc/1601234567/join?pwd=Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0.1',
    );
    assert.equal(zoomWebJoinUrl('81234567890', ''), 'https://zoom.us/wc/81234567890/join');
    assert.equal(zoomWebJoinUrl('81234567890', '', undefined), 'https://zoom.us/wc/81234567890/join');
});

test('Teams hosts are classed by cloud: commercial (also GCC), GCC High and DoD', () => {
    for (const host of ['teams.microsoft.com', 'teams.live.com', 'teams.cloud.microsoft']) {
        assert.equal(teamsCloudOfHost(host), 'commercial', host);
    }
    for (const host of ['teams.microsoft.us', 'gov.teams.microsoft.us', 'GOV.TEAMS.MICROSOFT.US']) {
        assert.equal(teamsCloudOfHost(host), 'gcch', host);
    }
    for (const host of ['dod.teams.microsoft.us', 'x.dod.teams.microsoft.us']) {
        assert.equal(teamsCloudOfHost(host), 'dod', host);
    }
    for (const host of ['teams.microsoft.us.example.com', 'microsoft.us', 'evilteams.microsoft.us.example', '']) {
        assert.equal(teamsCloudOfHost(host), null, host);
    }
});

test('a Teams /meet/ link gives its cloud, meeting ID and passcode', () => {
    assert.deepEqual(parseTeamsMeetingLink('https://gov.teams.microsoft.us/meet/243574196567966?p=ixpjsDWNj8cLxyHlQD'), {
        cloud: 'gcch',
        meetingId: '243574196567966',
        passcode: 'ixpjsDWNj8cLxyHlQD',
        url: 'https://gov.teams.microsoft.us/meet/243574196567966?p=ixpjsDWNj8cLxyHlQD',
    });
    assert.equal(parseTeamsMeetingLink('https://dod.teams.microsoft.us/meet/123456789012?p=abc')?.cloud, 'dod');
    assert.equal(parseTeamsMeetingLink('https://teams.microsoft.com/meet/123456789012?p=abc')?.cloud, 'commercial');
    assert.equal(parseTeamsMeetingLink('123456789012'), null);
    assert.equal(parseTeamsMeetingLink('https://example.com/meet/1?p=a'), null);
});

test('a GCC High link on teams.microsoft.us is opened on gov.teams.microsoft.us', () => {
    const link = parseTeamsMeetingLink('http://teams.microsoft.us/l/meetup-join/19%3ameeting_X%40thread.v2/0?context=%7b%7d');
    assert.equal(link?.cloud, 'gcch');
    assert.equal(link?.meetingId, undefined);
    assert.equal(link?.url, 'https://gov.teams.microsoft.us/l/meetup-join/19%3ameeting_X%40thread.v2/0?context=%7b%7d');
});

test('the Teams browser join opens the meeting-join route on the meeting cloud', () => {
    // A bare ID is a commercial (or GCC) meeting, as before.
    assert.equal(
        teamsBrowserJoinUrl('243574196567966', 'pw1'),
        'https://teams.microsoft.com/v2/?meetingjoin=true#/meet/243574196567966?p=pw1&anon=true',
    );
    assert.equal(
        teamsBrowserJoinUrl('https://gov.teams.microsoft.us/meet/243574196567966?p=fromlink', undefined),
        'https://gov.teams.microsoft.us/v2/?meetingjoin=true#/meet/243574196567966?p=fromlink&anon=true',
    );
    // A separately given passcode wins over the link's.
    assert.equal(
        teamsBrowserJoinUrl('https://dod.teams.microsoft.us/meet/243574196567966?p=fromlink', 'given'),
        'https://dod.teams.microsoft.us/v2/?meetingjoin=true#/meet/243574196567966?p=given&anon=true',
    );
    const meetup = '/l/meetup-join/19%3ameeting_X%40thread.v2/0?context=%7b%22Tid%22%3a%22t%22%7d';
    assert.equal(
        teamsBrowserJoinUrl(`https://teams.microsoft.us${meetup}`, undefined),
        `https://gov.teams.microsoft.us/v2/?meetingjoin=true#${meetup}&anon=true`,
    );
    assert.equal(
        teamsBrowserJoinUrl(`https://teams.microsoft.com${meetup}`, undefined),
        `https://teams.microsoft.com/v2/?meetingjoin=true#${meetup}&anon=true`,
    );
    assert.equal(
        teamsBrowserJoinUrl('https://dod.teams.microsoft.us/l/meetup-join/19%3ameeting_X%40thread.v2/0', undefined),
        'https://dod.teams.microsoft.us/v2/?meetingjoin=true#/l/meetup-join/19%3ameeting_X%40thread.v2/0?anon=true',
    );
});

test('the Teams cloud of a meeting ID is its link cloud, else commercial', () => {
    assert.equal(teamsCloudOfMeeting('https://gov.teams.microsoft.us/meet/1?p=a'), 'gcch');
    assert.equal(teamsCloudOfMeeting('https://dod.teams.microsoft.us/l/meetup-join/x'), 'dod');
    assert.equal(teamsCloudOfMeeting('243574196567966'), 'commercial');
    assert.equal(teamsCloudOfMeeting(''), 'commercial');
});

test('the navigation host patterns accept the government web clients and their redirects', () => {
    for (const url of ['https://zoomgov.com/wc/1601234567/join', 'https://www.zoomgov.com/wc/1601234567/join', 'https://www.zoomgov.mil/wc/1621234567/join']) {
        assert.equal(arrivedAtExpectedHost(url, MEETING_HOST_PATTERNS.zoom), true, url);
    }
    for (const url of ['https://gov.teams.microsoft.us/v2/', 'https://dod.teams.microsoft.us/v2/', 'https://teams.cloud.microsoft/v2/']) {
        assert.equal(arrivedAtExpectedHost(url, MEETING_HOST_PATTERNS.teams), true, url);
    }
    assert.equal(arrivedAtExpectedHost('https://zoomgov.com.example.com/wc/1/join', MEETING_HOST_PATTERNS.zoom), false);
    assert.equal(arrivedAtExpectedHost('https://teams.microsoft.us.example.com/', MEETING_HOST_PATTERNS.teams), false);
    assert.equal(arrivedAtExpectedHost('https://gov.teams.microsoft.us/v2/', MEETING_HOST_PATTERNS.zoom), false);
});

test('camera and microphone are granted on the government web-client origins', () => {
    for (const origin of ['https://zoomgov.com', 'https://www.zoomgov.com', 'https://gov.teams.microsoft.us', 'https://dod.teams.microsoft.us']) {
        assert.ok(MEETING_MEDIA_ORIGINS.includes(origin), origin);
    }
});
