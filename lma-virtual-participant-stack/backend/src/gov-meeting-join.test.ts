/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The join choices a ZoomGov or Teams GCC High / DoD meeting changes: the
 * ZoomGov origin of a bare meeting number, the web-client join in place of
 * the Zoom Meeting SDK and of Azure Communication Services, and nothing at
 * all for a commercial (or GCC) meeting.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { applyGovMeetingCloud, type GovJoinDetails } from './gov-meeting-join.js';
import { zoomGovOriginOfMeetingNumber, type ZoomRedirectRequest } from './zoom-join-link.js';

const details = (platform: string, meetingId: string, extra: Partial<GovJoinDetails> = {}): GovJoinDetails => ({
    invite: { meetingPlatform: platform, meetingId },
    zoomMethod: 'dom',
    teamsMethod: 'dom',
    ...extra,
});

/** zoom.us as measured on 2026-12-28: ZoomGov numbers redirect to www.zoomgov.com (some to www.zoomgov.mil). */
const zoomUs: ZoomRedirectRequest = async (url) => {
    const number = /\/wc\/(\d+)\/join$/.exec(url)?.[1] ?? '';
    if (number.startsWith('162')) return { status: 302, location: `https://www.zoomgov.mil/wc/${number}/join?_x_zm_rtaid=x` };
    if (number.startsWith('16')) return { status: 302, location: `https://www.zoomgov.com/wc/${number}/join?_x_zm_rtaid=x` };
    return { status: 200, location: null };
};

const failing: ZoomRedirectRequest = async () => {
    throw new Error('network down');
};

test('zoom.us redirecting a meeting number to ZoomGov gives its ZoomGov origin', async () => {
    assert.equal(await zoomGovOriginOfMeetingNumber('1601234567', zoomUs), 'https://zoomgov.com');
    assert.equal(await zoomGovOriginOfMeetingNumber('1621234567', zoomUs), 'https://zoomgov.mil');
    assert.equal(await zoomGovOriginOfMeetingNumber('81234567890', zoomUs), null);
    assert.equal(await zoomGovOriginOfMeetingNumber('not-a-number', zoomUs), null);
    assert.equal(await zoomGovOriginOfMeetingNumber('1601234567', failing), null);
    // A redirect that stays on zoom.us is not ZoomGov.
    assert.equal(
        await zoomGovOriginOfMeetingNumber('1601234567', async () => ({ status: 302, location: 'https://app.zoom.us/wc/1601234567/join' })),
        null,
    );
});

test('a ZoomGov meeting joined with the Meeting SDK is joined with the web client instead', async () => {
    const d = details('ZOOM', '1601234567', { zoomMethod: 'sdk' });
    const notes = await applyGovMeetingCloud(d, false, zoomUs);
    assert.equal(d.invite.zoomWebOrigin, 'https://zoomgov.com');
    assert.equal(d.zoomMethod, 'dom');
    assert.equal(notes.length, 2);
});

test('a ZoomGov link already names its origin, so zoom.us is not asked', async () => {
    let asked = 0;
    const d = details('ZOOM', '1601234567', { zoomMethod: 'sdk' });
    d.invite.zoomWebOrigin = 'https://zoomgov.com';
    await applyGovMeetingCloud(d, true, async (url) => {
        asked += 1;
        return zoomUs(url);
    });
    assert.equal(asked, 0);
    assert.equal(d.zoomMethod, 'dom');
});

test('a bare number is looked up when a stored Zoom account would sign in, and not otherwise', async () => {
    const signedIn = details('ZOOM', '1601234567');
    await applyGovMeetingCloud(signedIn, true, zoomUs);
    assert.equal(signedIn.invite.zoomWebOrigin, 'https://zoomgov.com');
    assert.equal(signedIn.zoomMethod, 'dom');

    let asked = 0;
    const guest = details('ZOOM', '1601234567');
    const notes = await applyGovMeetingCloud(guest, false, async (url) => {
        asked += 1;
        return zoomUs(url);
    });
    assert.equal(asked, 0, 'a guest web-client join follows the redirect in the browser');
    assert.equal(guest.invite.zoomWebOrigin, undefined);
    assert.deepEqual(notes, []);
});

test('a commercial Zoom meeting keeps its join method and origin', async () => {
    const d = details('ZOOM', '81234567890', { zoomMethod: 'sdk' });
    assert.deepEqual(await applyGovMeetingCloud(d, true, zoomUs), []);
    assert.equal(d.zoomMethod, 'sdk');
    assert.equal(d.invite.zoomWebOrigin, undefined);
});

test('a lookup that fails leaves the meeting on zoom.us and the method as chosen', async () => {
    const d = details('ZOOM', '1601234567', { zoomMethod: 'sdk' });
    assert.deepEqual(await applyGovMeetingCloud(d, false, failing), []);
    assert.equal(d.zoomMethod, 'sdk');
});

test('a GCC High or DoD Teams link is joined with the browser, not Azure Communication Services', async () => {
    for (const link of [
        'https://gov.teams.microsoft.us/meet/243574196567966?p=abc',
        'https://teams.microsoft.us/l/meetup-join/19%3ameeting_X%40thread.v2/0',
        'https://dod.teams.microsoft.us/l/meetup-join/19%3ameeting_X%40thread.v2/0',
    ]) {
        const d = details('TEAMS', link, { teamsMethod: 'sdk' });
        const notes = await applyGovMeetingCloud(d, false);
        assert.equal(d.teamsMethod, 'dom', link);
        assert.equal(notes.length, 2, link);
    }
});

test('a commercial or GCC Teams meeting keeps the ACS join', async () => {
    for (const id of ['243574196567966', 'https://teams.microsoft.com/meet/243574196567966?p=abc']) {
        const d = details('TEAMS', id, { teamsMethod: 'sdk' });
        assert.deepEqual(await applyGovMeetingCloud(d, false), []);
        assert.equal(d.teamsMethod, 'sdk');
    }
});

test('other platforms are left alone', async () => {
    const d = details('WEBEX', 'https://acme.webex.com/meet/pr123', { zoomMethod: 'sdk', teamsMethod: 'sdk' });
    assert.deepEqual(await applyGovMeetingCloud(d, true, failing), []);
    assert.equal(d.zoomMethod, 'sdk');
    assert.equal(d.teamsMethod, 'sdk');
});
