/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * A ZoomGov or Teams GCC High / DoD link given as the meeting ID: the invite
 * `details` builds keeps the ZoomGov web origin, a Teams link stays whole for
 * the join URL, and a passcode inside either link is a secret from the start.
 * `details` is built once at import from the environment, so each case runs
 * in a child process of its own.
 */
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

const TOKEN = 'Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0.1';

function inviteFor(env: Record<string, string>): { invite: Record<string, unknown>; logged: string } {
    const script = `
        const { details } = await import('./details.js');
        const { redactText } = await import('./logger.js');
        process.stdout.write('@@' + JSON.stringify({
            invite: details.invite,
            logged: redactText('Meeting ID: ' + process.env.MEETING_ID),
        }));
    `;
    const out = execFileSync(process.execPath, ['--input-type=module', '-e', script], {
        cwd: fileURLToPath(new URL('.', import.meta.url)),
        env: { PATH: process.env.PATH ?? '', LOG_LEVEL: 'error', ...env },
        encoding: 'utf8',
    });
    return JSON.parse(out.slice(out.lastIndexOf('@@') + 2));
}

test('a ZoomGov join link becomes its meeting number on the ZoomGov origin', () => {
    const { invite, logged } = inviteFor({
        MEETING_PLATFORM: 'ZOOM',
        MEETING_ID: `https://agency.zoomgov.com/j/1601234567?pwd=${TOKEN}`,
    });
    assert.equal(invite.meetingId, '1601234567');
    assert.equal(invite.meetingPassword, TOKEN);
    assert.equal(invite.zoomWebOrigin, 'https://zoomgov.com');
    assert.equal(logged.includes(TOKEN), false, logged);
});

test('a ZoomGov personal meeting link keeps its ZoomGov origin until it is resolved', () => {
    const { invite } = inviteFor({ MEETING_PLATFORM: 'ZOOM', MEETING_ID: 'https://agency.zoomgov.com/my/someone' });
    assert.equal(invite.zoomWebOrigin, 'https://zoomgov.com');
    assert.ok(invite.zoomPersonalLink);
});

test('a zoom.us link, a zoom.us personal link and a bare number have no ZoomGov origin', () => {
    assert.equal(inviteFor({ MEETING_PLATFORM: 'ZOOM', MEETING_ID: 'https://us05web.zoom.us/j/81234567890' }).invite.zoomWebOrigin, undefined);
    assert.equal(inviteFor({ MEETING_PLATFORM: 'ZOOM', MEETING_ID: '1601234567' }).invite.zoomWebOrigin, undefined);
    assert.equal(inviteFor({ MEETING_PLATFORM: 'ZOOM', MEETING_ID: 'https://acme.zoom.us/my/someone' }).invite.zoomWebOrigin, undefined);
});

test('a GCC High Teams link stays whole and its passcode is a secret', () => {
    const link = 'https://gov.teams.microsoft.us/meet/243574196567966?p=ixpjsDWNj8cLxyHlQD';
    const { invite, logged } = inviteFor({ MEETING_PLATFORM: 'TEAMS', MEETING_ID: link });
    assert.equal(invite.meetingId, link);
    assert.equal(logged.includes('ixpjsDWNj8cLxyHlQD'), false, logged);
});
