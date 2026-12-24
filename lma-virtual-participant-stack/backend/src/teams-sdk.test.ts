import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { readFileSync } from 'node:fs';
import { INVALID_CONNECTION_STRING_MESSAGE, endpointFromConnectionString, resolveTeamsLocator } from './teams-sdk.js';
import { resolveJoinMethod } from './details.js';

test('endpointFromConnectionString extracts and trims the endpoint', () => {
    assert.equal(
        endpointFromConnectionString('endpoint=https://r.unitedstates.communication.azure.com/;accesskey=k'),
        'https://r.unitedstates.communication.azure.com',
    );
    assert.equal(
        endpointFromConnectionString('accesskey=k;endpoint=https://r.communication.azure.com'),
        'https://r.communication.azure.com',
    );
    assert.equal(
        endpointFromConnectionString('ENDPOINT=https://r.communication.azure.com/;accesskey=k'),
        'https://r.communication.azure.com',
    );
});

test('endpointFromConnectionString throws when the endpoint segment is missing', () => {
    assert.throws(() => endpointFromConnectionString('accesskey=k'), /missing an endpoint/);
    assert.throws(() => endpointFromConnectionString(''), /missing an endpoint/);
});

test('resolveTeamsLocator uses meetingId for numeric ids', () => {
    assert.deepEqual(resolveTeamsLocator('243574196567966', 'pw'), {
        meetingId: '243574196567966',
        meetingLink: '',
    });
    assert.deepEqual(resolveTeamsLocator('  243 574 196 567 966  ', 'pw'), {
        meetingId: '243574196567966',
        meetingLink: '',
    });
});

test('resolveTeamsLocator passes full join URLs through untouched', () => {
    const meetupJoin =
        'https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc%40thread.v2/0?context=%7b%22Tid%22%3a%22x%22%7d';
    assert.deepEqual(resolveTeamsLocator(meetupJoin, undefined), {
        meetingId: '',
        meetingLink: meetupJoin,
    });
    const shortLink = 'https://teams.microsoft.com/meet/9372362162554?p=secret';
    assert.deepEqual(resolveTeamsLocator(shortLink, undefined), {
        meetingId: '',
        meetingLink: shortLink,
    });
});

test('resolveTeamsLocator builds a meeting link for non-numeric slugs', () => {
    assert.deepEqual(resolveTeamsLocator('ht4523003444357', 'pw1'), {
        meetingId: '',
        meetingLink: 'https://teams.microsoft.com/meet/ht4523003444357?p=pw1',
    });
    assert.deepEqual(resolveTeamsLocator('ht4523003444357?p=pw1', 'pw1'), {
        meetingId: '',
        meetingLink: 'https://teams.microsoft.com/meet/ht4523003444357?p=pw1',
    });
    assert.deepEqual(resolveTeamsLocator('ht4523003444357', undefined), {
        meetingId: '',
        meetingLink: 'https://teams.microsoft.com/meet/ht4523003444357',
    });
});

test('resolveTeamsLocator returns empty for blank input', () => {
    assert.deepEqual(resolveTeamsLocator('', undefined), { meetingId: '', meetingLink: '' });
    assert.deepEqual(resolveTeamsLocator('   ', undefined), { meetingId: '', meetingLink: '' });
});

test('resolveJoinMethod honors an explicit override', () => {
    assert.equal(resolveJoinMethod('sdk', false), 'sdk');
    assert.equal(resolveJoinMethod('dom', true), 'dom');
    assert.equal(resolveJoinMethod('SDK', false), 'sdk');
});

test('resolveJoinMethod falls back to credential presence', () => {
    assert.equal(resolveJoinMethod('auto', true), 'sdk');
    assert.equal(resolveJoinMethod('auto', false), 'dom');
    assert.equal(resolveJoinMethod(undefined, true), 'sdk');
    assert.equal(resolveJoinMethod(undefined, false), 'dom');
    assert.equal(resolveJoinMethod('nonsense', false), 'dom');
});

test('a connection string the ACS client cannot read fails with a fixed message that names none of it', () => {
    // teams-sdk.ts replaces the ACS client's own error for a string it cannot
    // read, because that error repeats the string (true of
    // @azure/communication-identity when this was written). The test checks
    // only LMA's side, so an SDK release that words its error differently does
    // not fail it.
    assert.doesNotMatch(INVALID_CONNECTION_STRING_MESSAGE, /c2VjcmV0|communication\.azure\.com/);
    const sdk = readFileSync(new URL('./teams-sdk.ts', import.meta.url).pathname.replace('/dist/', '/src/'), 'utf8');
    assert.match(
        sdk,
        /identityClient = new CommunicationIdentityClient\(connectionString\);\s*\} catch \(error\) \{[\s\S]{0,300}?log\.warn\([^;]*\(error as Error\)\?\.name[^;]*;\s*throw new Error\(INVALID_CONNECTION_STRING_MESSAGE\);/,
    );
    // The warning logs the error's name and never its message.
    const handler = sdk.slice(sdk.indexOf('} catch (error) {', sdk.indexOf('new CommunicationIdentityClient(connectionString)')));
    assert.doesNotMatch(handler.slice(0, handler.indexOf('throw new Error(INVALID_CONNECTION_STRING_MESSAGE)')), /error as Error\)\??\.message/);
});
