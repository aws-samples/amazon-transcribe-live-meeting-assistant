/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Which of the two Teams joins the Virtual Participant used, and when the
 * Azure Communication Services (ACS) join hands over to the browser join.
 *
 * With an ACS connection string configured and `MEETING_TEAMS_METHOD` left at
 * `auto`, a Teams meeting is joined through ACS (teams-sdk.ts). ACS users are
 * external application users to Teams, which a meeting's tenant controls
 * separately from browser guests, so a meeting the browser join is admitted to
 * can still turn the ACS join away. For the refusals that are the meeting's
 * tenant or meeting type deciding, the VP then joins the same meeting with the
 * browser (teams.ts) instead of ending FAILED. The same happens when the VP
 * cannot use ACS at all before it asks Teams anything: the ACS resource
 * refuses to issue an identity (a disabled subscription or resource, a rotated
 * access key), or the embedded ACS meeting client does not load. The browser
 * join needs neither, so the meeting is still joined, and the log and the VP
 * row's `joinMethod` say that ACS was unavailable, for an administrator to
 * act on. Everything else stays a failure: it is either something the
 * browser join would hit as well (a wrong meeting ID, a declined admission, a
 * meeting that has ended) or a configuration problem an administrator has to
 * see (a connection string without an endpoint or access key).
 *
 * See docs/teams-acs-sdk.md.
 */
import { details } from './details.js';
import { createLogger } from './logger.js';

const log = createLogger('teams');

/** ACS subCode: anonymous (external) join turned off for the meeting's tenant by policy. */
export const ACS_SUBCODE_ANONYMOUS_JOIN_DISABLED = 5723;
/** ACS subCode: a personal (teams.live.com) meeting, which ACS never joins. */
export const ACS_SUBCODE_PERSONAL_MEETING = 5222;

/**
 * The ACS subCodes after which the browser join is tried in the same meeting,
 * with the plain-words reason used in the log and the JOINING sub-step.
 */
export const ACS_FALLBACK_SUBCODES: Readonly<Record<number, string>> = {
    [ACS_SUBCODE_ANONYMOUS_JOIN_DISABLED]: "the meeting's organisation does not let Azure Communication Services users join",
    [ACS_SUBCODE_PERSONAL_MEETING]: 'Azure Communication Services cannot join personal (teams.live.com) meetings',
};

/** What the ACS join saw when Teams turned it away. */
export interface AcsRefusal {
    /** The callEnded / join-rejection subCode, when Teams gave one. */
    subCode?: number | null;
    /** The call composite page (`__lmaCallState().page`), when that is the signal. */
    page?: string | null;
}

/**
 * Whether the browser join is tried after this ACS refusal.
 *
 * Only by subCode, and only for the ones in ACS_FALLBACK_SUBCODES. The call
 * composite's `accessDeniedTeamsMeeting` page does not fall back: the
 * composite shows it for subCode 5854 alone, which is the organiser or a lobby
 * admitter declining the participant. That is a person's decision about this
 * meeting, not a setting that treats ACS users differently, so asking again
 * from the browser would put the same request in front of the same person.
 * 5751 (invalid meeting identifier) is a wrong meeting ID, which the browser
 * join would fail on too.
 */
export function acsRefusalFallsBack(refusal: AcsRefusal | null | undefined): boolean {
    const subCode = refusal?.subCode;
    if (typeof subCode !== 'number' || !Number.isFinite(subCode)) return false;
    return Object.prototype.hasOwnProperty.call(ACS_FALLBACK_SUBCODES, subCode);
}

/**
 * Whether the ACS join may hand over to the browser join: only when the join
 * method was chosen automatically. `MEETING_TEAMS_METHOD=sdk` asks for ACS and
 * nothing else, so a refusal stays a failure there. Read the same way as
 * resolveJoinMethod in details.ts, which treats every value other than `sdk`
 * and `dom` as `auto`.
 */
export function teamsSdkFallbackAllowed(override: string | undefined): boolean {
    const mode = (override || 'auto').toLowerCase();
    return mode !== 'sdk' && mode !== 'dom';
}

/**
 * Thrown by the ACS join when Teams refused it for a reason in
 * ACS_FALLBACK_SUBCODES. The message keeps the form the join failure has
 * always had ("Teams SDK join failed: …"), so where no fallback runs the
 * failure reads as before.
 */
export class AcsJoinRefusedError extends Error {
    constructor(
        readonly subCode: number,
        reason: string,
    ) {
        super(`Teams SDK join failed: ${reason}`);
        this.name = 'AcsJoinRefusedError';
    }
}

/** The step of the ACS join that could not be completed before Teams was asked. */
export type AcsUnavailableStage = 'identity' | 'setup';

/**
 * Thrown by the ACS join when ACS could not be used before the VP asked Teams
 * anything: `identity` when the ACS resource did not issue an identity and
 * token, `setup` when the embedded ACS meeting client did not load. The
 * message keeps the "Teams SDK setup failed: …" form setup failures have
 * always had, and names the identity step, so where no fallback runs the
 * failure says which part of ACS refused.
 */
export class AcsUnavailableError extends Error {
    constructor(
        readonly stage: AcsUnavailableStage,
        reason: string,
    ) {
        super(
            stage === 'identity'
                ? `Teams SDK setup failed: Azure Communication Services did not issue an identity (${reason})`
                : `Teams SDK setup failed: ${reason}`,
        );
        this.name = 'AcsUnavailableError';
    }
}

/** Why the browser join took over from the ACS join. */
export type AcsFallback = { kind: 'refused'; subCode: number } | { kind: 'unavailable'; stage: AcsUnavailableStage };

/** The fallback an ACS join error leads to, or null when the error is not one that falls back. */
export function acsFallbackOf(error: unknown): AcsFallback | null {
    if (error instanceof AcsJoinRefusedError) return { kind: 'refused', subCode: error.subCode };
    if (error instanceof AcsUnavailableError) return { kind: 'unavailable', stage: error.stage };
    return null;
}

const UNAVAILABLE_REASONS: Readonly<Record<AcsUnavailableStage, string>> = {
    identity: 'the Azure Communication Services resource did not issue an identity',
    setup: 'the Azure Communication Services meeting client did not load',
};

/** The log line written when the browser join takes over. */
export function acsFallbackLogLine(fallback: AcsFallback): string {
    if (fallback.kind === 'unavailable') {
        return `[teams-sdk] Azure Communication Services is unavailable (${UNAVAILABLE_REASONS[fallback.stage]}); joining with the browser instead`;
    }
    const why = ACS_FALLBACK_SUBCODES[fallback.subCode] ?? 'Teams refused it';
    return `[teams-sdk] Teams refused the ACS join (subCode ${fallback.subCode}: ${why}); joining with the browser instead`;
}

/** The JOINING sub-step shown while the browser join takes over. */
export function acsFallbackSubstep(fallback: AcsFallback): string {
    if (fallback.kind === 'unavailable') {
        return `Azure Communication Services is unavailable (${UNAVAILABLE_REASONS[fallback.stage]}); joining with the browser instead…`;
    }
    const why = ACS_FALLBACK_SUBCODES[fallback.subCode] ?? 'Teams refused it';
    return `Teams did not accept the Azure Communication Services join (${why}); joining with the browser instead…`;
}

export type TeamsJoinMethod = 'acs' | 'browser';

/**
 * The value stored in the VP row's `joinMethod`: `acs`, `browser`,
 * `browser:acs-refused:<subCode>` when the browser join took over from a
 * refused ACS join, or `browser:acs-unavailable` when it took over because
 * ACS could not be used. The UI turns it into words (vp-details.js).
 */
export function teamsJoinMethodValue(method: TeamsJoinMethod, fallback: AcsFallback | null): string {
    if (method === 'acs') return 'acs';
    if (fallback === null) return 'browser';
    return fallback.kind === 'refused' ? `browser:acs-refused:${fallback.subCode}` : 'browser:acs-unavailable';
}

/** The always-level log line written once Teams has admitted the VP. */
export function teamsJoinedLogLine(method: TeamsJoinMethod, fallback: AcsFallback | null): string {
    if (method === 'acs') return '[teams] joined with Azure Communication Services';
    if (fallback === null) return '[teams] joined with the browser';
    return fallback.kind === 'refused'
        ? `[teams] joined with the browser after Teams refused the ACS join (subCode ${fallback.subCode})`
        : `[teams] joined with the browser because Azure Communication Services was unavailable (${fallback.stage})`;
}

// Why the browser join took over from the ACS join, if it did. Module state:
// one container joins one meeting, and the two handlers that report the join
// are separate objects.
let acsFallback: AcsFallback | null = null;

/** Record that the browser join is taking over from the ACS join. */
export function noteAcsFallback(fallback: AcsFallback): void {
    acsFallback = fallback;
}

/**
 * Report which method joined: one always-level log line, and the VP row's
 * `joinMethod`, which the Virtual Participant page shows for as long as the
 * row exists. Called by teams-sdk.ts and teams.ts once Teams has admitted the
 * VP. Never throws: the VP is in the meeting either way.
 */
export async function reportTeamsJoined(method: TeamsJoinMethod): Promise<void> {
    log.always(teamsJoinedLogLine(method, acsFallback));
    const vpId = details.invite.virtualParticipantId;
    if (!vpId || process.env.LOCAL_TEST === 'true') return;
    try {
        const { createStatusManager } = await import('./status-manager.js');
        await createStatusManager(vpId).setJoinMethod(teamsJoinMethodValue(method, acsFallback));
    } catch (err) {
        log.warn('[teams] could not record the join method on the VP row (non-fatal):', err);
    }
}
