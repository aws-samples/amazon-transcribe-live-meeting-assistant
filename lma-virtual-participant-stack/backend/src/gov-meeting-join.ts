/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The join choices a government-cloud meeting changes, made before the
 * platform handler is chosen (index.ts):
 *
 * - Zoom. A ZoomGov meeting is joined with the web client on its ZoomGov
 *   domain. The Zoom Meeting SDK join uses the deployment's Meeting SDK app,
 *   a zoom.us Marketplace app, so a ZoomGov meeting is joined with the web
 *   client instead. A bare meeting number does not say its cloud; when the
 *   cloud changes the join (the SDK method, or a stored zoom.us account the
 *   web-client join would sign in with), it is asked of zoom.us, which
 *   redirects a ZoomGov meeting number to its ZoomGov host. Otherwise the
 *   web client opens zoom.us and follows that redirect itself.
 * - Teams. A GCC High or DoD meeting is joined with the browser on the
 *   meeting's own cloud (meeting-clouds.ts `teamsBrowserJoinUrl`). The Azure
 *   Communication Services join is not used for them: ACS identities are
 *   issued by an Azure resource in the commercial cloud, and its join has
 *   not been tried against a government tenant. GCC meetings use the
 *   commercial domains and are joined as before.
 */

import { isZoomGovOrigin, teamsCloudOfMeeting, type TeamsCloud } from './meeting-clouds.js';
import { requestZoomRedirect, zoomGovOriginOfMeetingNumber, type ZoomRedirectRequest } from './zoom-join-link.js';

/** The parts of the meeting details this reads and changes. */
export interface GovJoinDetails {
    invite: { meetingPlatform: string; meetingId: string; zoomWebOrigin?: string };
    zoomMethod: 'dom' | 'sdk';
    teamsMethod: 'dom' | 'sdk';
}

const TEAMS_CLOUD_NAME: Record<TeamsCloud, string> = {
    commercial: 'commercial',
    gcch: 'GCC High',
    dod: 'DoD',
};

/**
 * Settle the Zoom web origin and the join methods of a government-cloud
 * meeting, in place. Returns the lines to log, one per decision; none for a
 * commercial meeting. `zoomAccountStored` is whether the web-client join would
 * sign in with a stored Zoom account.
 */
export async function applyGovMeetingCloud(
    details: GovJoinDetails,
    zoomAccountStored: boolean,
    request: ZoomRedirectRequest = requestZoomRedirect,
): Promise<string[]> {
    const notes: string[] = [];
    const platform = (details.invite.meetingPlatform || '').toUpperCase();
    if (platform === 'ZOOM') {
        const invite = details.invite;
        const cloudMatters = details.zoomMethod === 'sdk' || zoomAccountStored;
        if (!invite.zoomWebOrigin && cloudMatters && /^\d+$/.test((invite.meetingId || '').trim())) {
            const origin = await zoomGovOriginOfMeetingNumber(invite.meetingId, request);
            if (origin) {
                invite.zoomWebOrigin = origin;
                notes.push(`[zoom] zoom.us redirects meeting ${invite.meetingId} to ZoomGov; joining it on ${origin}.`);
            }
        }
        if (isZoomGovOrigin(invite.zoomWebOrigin) && details.zoomMethod === 'sdk') {
            details.zoomMethod = 'dom';
            notes.push(
                '[zoom] The meeting is on ZoomGov, which the deployment\'s Zoom Meeting SDK app (a zoom.us app) does not join; joining with the web client.',
            );
        }
    } else if (platform === 'TEAMS') {
        const cloud = teamsCloudOfMeeting(details.invite.meetingId);
        if (cloud !== 'commercial') {
            notes.push(`[teams] The meeting link is on the Teams ${TEAMS_CLOUD_NAME[cloud]} cloud; joining on its web client.`);
            if (details.teamsMethod === 'sdk') {
                details.teamsMethod = 'dom';
                notes.push(
                    `[teams] Azure Communication Services is not used for a ${TEAMS_CLOUD_NAME[cloud]} meeting; joining with the browser.`,
                );
            }
        }
    }
    return notes;
}
