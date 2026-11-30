/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * A START is accepted only for the user its connection was verified as, whose
 * token is verified again at START, and that user is the meeting's Owner on the
 * START event whatever the frame says. The token checks go through the real
 * checkBearer with a stub in place of the user pool.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import type { AuthenticatedCaller } from '../utils/jwt-verifier';
import type { CallMetaData } from './eventtypes';
import { START_IDENTITY_CLOSE, refuseUnverifiedStart, verifyStartIdentity, withVerifiedOwner } from './start-identity';
import { applySpeakerFieldAliases } from './speaker-fields';
import { callStartEventFor } from './transcribe';

// jwt-verifier constructs its Cognito verifier when it is loaded, which needs a
// syntactically valid user pool id; the stub below does the verification.
process.env['USERPOOL_ID'] = process.env['USERPOOL_ID'] || 'us-east-1_aBcDeFgHi';

const TOKENS: Record<string, Record<string, unknown>> = {
    'ana-token': { sub: 'sub-ana', username: 'ana', 'cognito:groups': ['User'] },
    'bob-token': { sub: 'sub-bob', username: 'bob', 'cognito:groups': ['User'] },
    'nameless-token': { sub: 'sub-ana', 'cognito:groups': ['User'] },
};

const stubVerify = async (token: string): Promise<Record<string, unknown>> => {
    const claims = TOKENS[token];
    if (!claims) {
        throw new Error('token is not valid');
    }
    return claims;
};

const check = async (auth: string | undefined) => {
    const { checkBearer } = await import('../utils/jwt-verifier');
    return checkBearer(auth, stubVerify);
};

const ANA: AuthenticatedCaller = { sub: 'sub-ana', username: 'ana', groups: ['User'] };

test('a START whose token fails verification is refused and its connection closed', async () => {
    for (const auth of [undefined, '', 'ana-token', 'Bearer not-a-valid-token', 'Bearer ']) {
        const identity = await verifyStartIdentity(auth, ANA, check);
        if (identity.ok) {
            assert.fail(`a START with authorization ${String(auth)} was accepted`);
        }
        assert.equal(identity.refusal.code, 'CALLER_NOT_VERIFIED');

        const sent: Array<Record<string, unknown>> = [];
        const closed: Array<[number, string]> = [];
        refuseUnverifiedStart(identity, 'meeting-1', (frame) => sent.push(frame), {
            close: (code, reason) => closed.push([code, reason]),
        });
        assert.deepEqual(sent, [
            {
                event: 'CONSENT_STATE',
                callId: 'meeting-1',
                captureAllowed: false,
                code: 'CALLER_NOT_VERIFIED',
                message: identity.refusal.message,
            },
        ]);
        assert.deepEqual(closed, [[START_IDENTITY_CLOSE.code, START_IDENTITY_CLOSE.reason]]);
        assert.equal(START_IDENTITY_CLOSE.code, 1008);
    }
});

test('a START whose token names another user than the connection is refused', async () => {
    const identity = await verifyStartIdentity('Bearer bob-token', ANA, check);
    assert.equal(identity.ok, false);
    assert.equal(!identity.ok && identity.refusal.code, 'CALLER_NOT_VERIFIED');
});

test('a START on a connection with no verified caller is refused without checking its token', async () => {
    let checked = false;
    const identity = await verifyStartIdentity('Bearer ana-token', undefined, async (auth) => {
        checked = true;
        return check(auth);
    });
    assert.equal(identity.ok, false);
    assert.equal(checked, false);
});

test('a START whose token carries no username is refused', async () => {
    const identity = await verifyStartIdentity('Bearer nameless-token', ANA, check);
    assert.equal(identity.ok, false);
});

test('a START with a verified token for the connection user is accepted for that user', async () => {
    const identity = await verifyStartIdentity('Bearer ana-token', ANA, check);
    assert.equal(identity.ok, true);
    assert.equal(identity.ok && identity.caller.username, 'ana');
    assert.equal(identity.ok && identity.caller.sub, 'sub-ana');
});

test('a START with a client-chosen agentId and owner is written with the verified user as Owner', async () => {
    // The frame as a client might send it: every field that could name a user
    // names somebody else.
    const frame = applySpeakerFieldAliases(
        JSON.parse(
            JSON.stringify({
                callEvent: 'START',
                callId: 'meeting-1',
                samplingRate: 16000,
                activeSpeaker: 'n/a',
                agentId: 'bob',
                localSpeakerName: 'Bob Smith',
                owner: 'bob',
                Owner: 'bob',
            })
        ) as CallMetaData
    );
    const identity = await verifyStartIdentity('Bearer ana-token', ANA, check);
    assert.ok(identity.ok);
    withVerifiedOwner(frame, identity.caller);

    const event = callStartEventFor(frame);
    assert.equal(event.EventType, 'START');
    assert.equal(event.Owner, 'ana');
    // The microphone channel's speaker name stays the client's: it labels the
    // transcript and names nobody's meeting.
    assert.equal(event.AgentId, 'Bob Smith');
    assert.equal(Object.keys(event).filter((key) => key.toLowerCase() === 'owner').length, 1);
});
