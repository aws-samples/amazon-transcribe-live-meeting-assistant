/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Who a START captures for.
 *
 * The connection's access token was verified when the connection was upgraded
 * (utils/request-auth.ts). A START verifies it again, and is accepted only when
 * it names the same user as the upgrade did. That user's username is the
 * meeting's owner: the transcriber writes it as `Owner` on the meeting's START
 * event, and the call event processor creates the meeting with it. Nothing the
 * client sends in its frames names the owner; `agentId` (`localSpeakerName`)
 * is only the microphone channel's speaker name.
 */
// Type-only: the verifier module constructs a Cognito verifier when it is
// loaded, and the checks here take the verification as a parameter instead.
import type { AuthenticatedCaller, BearerCheck } from '../utils/jwt-verifier';
import { MeetingAccess, meetingRefusal } from './meeting-session';

/** A caller whose username is known: the one a meeting is created for. */
export type VerifiedStartCaller = AuthenticatedCaller & { readonly username: string };

export type StartIdentity =
    | { readonly ok: true; readonly caller: VerifiedStartCaller }
    | { readonly ok: false; readonly reason: string; readonly refusal: MeetingAccess & { kind: 'refuse' } };

/** How the connection of a START whose caller could not be verified is closed. */
export const START_IDENTITY_CLOSE = { code: 1008, reason: 'caller could not be verified' } as const;

const notVerified = (reason: string): StartIdentity => ({
    ok: false,
    reason,
    refusal: meetingRefusal('CALLER_NOT_VERIFIED') as MeetingAccess & { kind: 'refuse' },
});

/**
 * Verify the caller of a START: `auth` is the connection's `authorization`
 * value, `upgradeCaller` the identity its upgrade was verified as, and `check`
 * verifies a bearer value (utils/jwt-verifier.ts checkBearer).
 */
export const verifyStartIdentity = async (
    auth: string | undefined,
    upgradeCaller: AuthenticatedCaller | undefined,
    check: (auth: string | undefined) => Promise<BearerCheck>
): Promise<StartIdentity> => {
    if (!upgradeCaller) {
        return notVerified('the connection has no verified caller');
    }
    const result = await check(auth);
    if (!result.ok) {
        return notVerified(result.reason);
    }
    if (result.caller.sub !== upgradeCaller.sub) {
        return notVerified('the START token names another user than the connection');
    }
    const username = result.caller.username;
    if (!username) {
        return notVerified('the access token names no username');
    }
    return { ok: true, caller: { ...result.caller, username } };
};

/** The client's connection, as far as refusing a START needs it (a ws WebSocket is one). */
export interface ClosableConnection {
    close(code: number, reason: string): void;
}

/**
 * Refuse a START whose caller could not be verified: the client is told why in
 * a CONSENT_STATE frame sent with `sendFrame`, as for the other refusals of a
 * START, and `connection` is closed. Nothing is written for the meeting.
 */
export const refuseUnverifiedStart = (
    identity: Extract<StartIdentity, { ok: false }>,
    callId: string,
    sendFrame: (frame: Record<string, unknown>) => void,
    connection: ClosableConnection
): void => {
    sendFrame({
        event: 'CONSENT_STATE',
        callId,
        captureAllowed: false,
        code: identity.refusal.code,
        message: identity.refusal.message,
    });
    connection.close(START_IDENTITY_CLOSE.code, START_IDENTITY_CLOSE.reason);
};

/** The fields of a START frame that name its owner. */
export type StartOwnerFields = { owner?: string };

/**
 * The frame with its owner set to the verified caller, replacing any `owner`
 * the client sent. Mutates and returns the frame.
 */
export const withVerifiedOwner = <T extends StartOwnerFields>(frame: T, caller: VerifiedStartCaller): T => {
    frame.owner = caller.username;
    return frame;
};
