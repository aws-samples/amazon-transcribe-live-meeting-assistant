/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The clouds Zoom and Microsoft Teams serve meetings from, and the web-client
 * hosts of each, so a meeting on a government cloud is joined on that cloud's
 * own web client.
 *
 * Zoom
 *   - Zoom (commercial): zoom.us and its subdomains (us05web.zoom.us, vanity
 *     <org>.zoom.us), web client app.zoom.us.
 *   - ZoomGov: zoomgov.com and its subdomains (www.zoomgov.com,
 *     <org>.zoomgov.com). Zoom also sends some meeting numbers to
 *     www.zoomgov.mil, so zoomgov.mil is ZoomGov too. ZoomGov meeting numbers
 *     look like Zoom's: zoom.us answers a ZoomGov meeting number with a
 *     redirect to the ZoomGov host that serves it, which is how a bare
 *     meeting ID still reaches a ZoomGov meeting.
 *
 * Teams
 *   - Commercial, and GCC, which uses the commercial domains:
 *     teams.microsoft.com, teams.cloud.microsoft, teams.live.com.
 *   - GCC High: gov.teams.microsoft.us (Microsoft's GCC High endpoint list).
 *     A link on teams.microsoft.us itself is read as GCC High; that host has
 *     no HTTPS certificate of its own, so it is opened on gov.teams.microsoft.us.
 *   - DoD: dod.teams.microsoft.us.
 *   Each cloud serves the launcher (/dl/launcher/launcher.html) and the web
 *   client (/v2/) from its own host.
 */

/** The cloud a Zoom meeting is on. */
export type ZoomCloud = 'zoom' | 'zoomgov';

/** The cloud a Teams meeting is on. GCC uses the commercial cloud's domains. */
export type TeamsCloud = 'commercial' | 'gcch' | 'dod';

const ZOOM_COMMERCIAL_HOST = /^([a-z0-9-]+\.)*zoom\.us$/i;
const ZOOMGOV_HOST = /^([a-z0-9-]+\.)*zoomgov\.(com|mil)$/i;

/** Whether a hostname is a Zoom host, on either cloud. */
export function isZoomHost(hostname: string | undefined | null): boolean {
    return zoomCloudOfHost(hostname) !== null;
}

/** The Zoom cloud a hostname belongs to, or null when it is not a Zoom host. */
export function zoomCloudOfHost(hostname: string | undefined | null): ZoomCloud | null {
    const host = (hostname ?? '').trim().toLowerCase();
    if (!host) return null;
    if (ZOOM_COMMERCIAL_HOST.test(host)) return 'zoom';
    if (ZOOMGOV_HOST.test(host)) return 'zoomgov';
    return null;
}

/** The commercial Zoom web origin: bare meeting IDs are opened here. */
export const ZOOM_DEFAULT_ORIGIN = 'https://zoom.us';

/**
 * The origin a Zoom meeting's web client is opened on, from the host of the
 * link it was given as: zoom.us for a commercial host, and for a ZoomGov host
 * its registrable domain (zoomgov.com or zoomgov.mil), which serves
 * /wc/<number>/join itself. Null when the host is not a Zoom host.
 */
export function zoomWebOriginForHost(hostname: string | undefined | null): string | null {
    const host = (hostname ?? '').trim().toLowerCase();
    const cloud = zoomCloudOfHost(host);
    if (cloud === 'zoom') return ZOOM_DEFAULT_ORIGIN;
    if (cloud === 'zoomgov') return host.endsWith('.mil') || host === 'zoomgov.mil' ? 'https://zoomgov.mil' : 'https://zoomgov.com';
    return null;
}

/** Whether a Zoom web origin is a ZoomGov one. */
export function isZoomGovOrigin(origin: string | undefined | null): boolean {
    try {
        return zoomCloudOfHost(new URL(origin ?? '').hostname) === 'zoomgov';
    } catch {
        return false;
    }
}

const TEAMS_COMMERCIAL_SUFFIXES = ['teams.microsoft.com', 'teams.cloud.microsoft', 'teams.live.com'];

function hostIsOrUnder(host: string, suffix: string): boolean {
    return host === suffix || host.endsWith(`.${suffix}`);
}

/** The Teams cloud a hostname belongs to, or null when it is not a Teams host. */
export function teamsCloudOfHost(hostname: string | undefined | null): TeamsCloud | null {
    const host = (hostname ?? '').trim().toLowerCase();
    if (!host) return null;
    // DoD first: dod.teams.microsoft.us is under teams.microsoft.us too.
    if (hostIsOrUnder(host, 'dod.teams.microsoft.us')) return 'dod';
    if (hostIsOrUnder(host, 'teams.microsoft.us')) return 'gcch';
    if (TEAMS_COMMERCIAL_SUFFIXES.some((suffix) => hostIsOrUnder(host, suffix))) return 'commercial';
    return null;
}

/** The web-client origin of each Teams cloud. */
export const TEAMS_WEB_ORIGIN: Readonly<Record<TeamsCloud, string>> = {
    commercial: 'https://teams.microsoft.com',
    gcch: 'https://gov.teams.microsoft.us',
    dod: 'https://dod.teams.microsoft.us',
};

/** What a Teams meeting link given as the meeting ID says. */
export interface TeamsMeetingLink {
    cloud: TeamsCloud;
    /** The numeric meeting ID and passcode of a /meet/<id>?p=<passcode> link. */
    meetingId?: string;
    passcode?: string;
    /** The link, on https, on its cloud's web-client host when it named another host of that cloud. */
    url: string;
}

/**
 * A Teams meeting link: its cloud, and, for the /meet/<id>?p=<passcode> form,
 * its meeting ID and passcode. Other forms (/l/meetup-join/...) keep the link
 * whole. Null when the value is not a link on a Teams host.
 *
 * A GCC High link on teams.microsoft.us is moved onto gov.teams.microsoft.us,
 * which serves the same paths; teams.microsoft.us itself answers HTTPS with
 * another site's certificate.
 */
export function parseTeamsMeetingLink(value: string | undefined | null): TeamsMeetingLink | null {
    const text = (value ?? '').trim().replace(/\s/g, '');
    if (!/^https?:\/\//i.test(text)) return null;
    let url: URL;
    try {
        url = new URL(text);
    } catch {
        return null;
    }
    const cloud = teamsCloudOfHost(url.hostname);
    if (!cloud) return null;
    url.protocol = 'https:';
    if (cloud === 'gcch' && url.hostname.toLowerCase() === 'teams.microsoft.us') {
        url.hostname = new URL(TEAMS_WEB_ORIGIN.gcch).hostname;
    }
    const link: TeamsMeetingLink = { cloud, url: url.toString() };
    const meet = /^\/(?:v2\/)?meet\/(\d+)\/?$/.exec(url.pathname);
    if (meet) {
        link.meetingId = meet[1];
        const passcode = (url.searchParams.get('p') ?? '').trim();
        if (passcode) link.passcode = passcode;
    }
    return link;
}

/**
 * The URL the browser join opens for a Teams meeting: the web client's
 * anonymous meeting-join route (/v2/?meetingjoin=true#<route>&anon=true) on
 * the meeting's cloud. The route is /meet/<id>?p=<passcode> for a meeting ID
 * and passcode (a bare ID is a commercial or GCC meeting), and the link's own
 * path and query for a link without them (/l/meetup-join/...).
 *
 * Measured with an anonymous browser (2026-12-28): the commercial client
 * sends both routes on to the light-meetings pre-join, and the GCC High and
 * DoD clients show their own pre-join (the same prejoin-display-name-input
 * and prejoin-join-button) for a meetup-join route. Opening a meetup-join
 * link itself instead stops on the launcher's "Continue on this browser" page.
 */
export function teamsBrowserJoinUrl(meetingId: string, password: string | undefined | null): string {
    const link = parseTeamsMeetingLink(meetingId);
    if (link && !link.meetingId) {
        const url = new URL(link.url);
        const route = `${url.pathname}${url.search}`;
        const anon = /[?&]anon=true(&|$)/.test(url.search) ? '' : `${url.search ? '&' : '?'}anon=true`;
        return `${TEAMS_WEB_ORIGIN[link.cloud]}/v2/?meetingjoin=true#${route}${anon}`;
    }
    const origin = TEAMS_WEB_ORIGIN[link?.cloud ?? 'commercial'];
    const id = link?.meetingId ?? meetingId.trim();
    const passcode = (password ?? '').trim() || link?.passcode || '';
    return `${origin}/v2/?meetingjoin=true#/meet/${id}?p=${passcode}&anon=true`;
}

/** The Teams cloud of a meeting ID: the link's cloud, else commercial (which GCC shares). */
export function teamsCloudOfMeeting(meetingId: string | undefined | null): TeamsCloud {
    return parseTeamsMeetingLink(meetingId)?.cloud ?? 'commercial';
}
