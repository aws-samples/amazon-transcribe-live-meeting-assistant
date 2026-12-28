// Copyright (c) 2025 Amazon.com
// This file is licensed under the MIT-0 License.
// See the LICENSE file in the project root for full license information.
//
// The meeting consent path of a local deployment's Virtual Participant, without
// a meeting (docs/local-deployment.md#tests). Run inside the `vp` image by
// `./lma-local vp-consent-check`, with the VP's own credential and its own
// clients (dist/consent-api.js, dist/lma-api.js, the AWS SDK), it:
//
//   1. starts a meeting on the call data stream, as the VP's START does;
//   2. starts the meeting's consent with the deployment's default mode, records
//      the notice as posted, and records one participant's reply in the chat;
//   3. stores an evidence image in the recordings bucket and adds it to the
//      record, and asks for its check (Amazon Bedrock, when it is on);
//   4. checks that the VP may not store anything else there;
//   5. reads the record back, prints it, and ends the meeting.
//
// Exits non-zero when a step fails.
import { readFileSync } from 'node:fs';
import { KinesisClient, PutRecordCommand } from '@aws-sdk/client-kinesis';
import { PutObjectCommand, S3Client } from '@aws-sdk/client-s3';
import { NodeHttpHandler } from '@smithy/node-http-handler';
import { createConsentApi, signedGraphqlSender } from './dist/consent-api.js';
import { posixifyFilename } from './dist/keyframe-sampler.js';

const key = JSON.parse(readFileSync(process.env.LMA_LOCAL_VP_CREDENTIALS, 'utf8'));
process.env.AWS_ACCESS_KEY_ID = key.accessKeyId;
process.env.AWS_SECRET_ACCESS_KEY = key.secretAccessKey;
const region = process.env.AWS_REGION || 'us-east-1';
const callId = `local-consent-check-${Date.now()}`;
const owner = process.env.LMA_LOCAL_CHECK_OWNER || 'admin';
const summary = { callId, steps: [] };
const fail = (message) => {
    console.log(JSON.stringify({ ok: false, error: message, ...summary }, null, 2));
    process.exit(1);
};
const step = (name, detail) => summary.steps.push(detail === undefined ? name : { [name]: detail });

const kinesis = new KinesisClient({ region, requestHandler: new NodeHttpHandler() });
const put = (record) =>
    kinesis.send(
        new PutRecordCommand({
            StreamName: process.env.CALL_DATA_STREAM_NAME,
            PartitionKey: callId,
            Data: Buffer.from(JSON.stringify(record)),
        }),
    );

await put({
    EventType: 'START',
    CallId: callId,
    CustomerPhoneNumber: 'Virtual Participant',
    SystemPhoneNumber: 'LMA System',
    AgentId: owner,
    CreatedAt: new Date().toISOString(),
    AccessToken: '',
    IdToken: '',
    RefreshToken: '',
    CaptureSource: 'VIRTUAL_PARTICIPANT',
    MeetingPlatform: 'Teams',
});
step('meeting started on the call data stream');

const api = createConsentApi(callId, signedGraphqlSender(region));
let record = null;
for (let attempt = 0; attempt < 30 && !record; attempt += 1) {
    try {
        record = await api.start({ LmaUser: owner, MeetingName: 'Local consent check' });
    } catch (error) {
        if (!/no meeting/i.test(String(error?.message))) fail(`startMeetingConsent: ${error}`);
        await new Promise((resolve) => setTimeout(resolve, 1000));
    }
}
if (!record) fail('the meeting never appeared');
step('consent started', { Mode: record.Mode, Status: record.Status, CaptureAllowed: record.CaptureAllowed });

record = await api.recordNotice(record.NoticeText || 'This meeting is recorded and transcribed.');
step('notice recorded as posted', { Status: record.Status, CaptureAllowed: record.CaptureAllowed });

await api.setParticipants(['Pat Example']);
record = await api.recordEvent({
    ParticipantName: 'Pat Example',
    Decision: 'consent',
    Source: 'chat',
    Text: 'I consent',
    OccurredAt: new Date().toISOString(),
});
const event = (record.Events || []).at(-1);
step('reply recorded', { Decision: event?.Decision, Status: record.Status });

// A real JPEG (1x1), so the evidence check has an image to read.
const jpeg = Buffer.from(
    '/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAAMCAgICAgMCAgIDAwMDBAYEBAQEBAgGBgUGCQgKCgkICQkKDA8MCgsOCwkJDRENDg8QEBEQCgwSExIQEw8QEBD/yQALCAABAAEBAREA/8wABgAQEAX/2gAIAQEAAD8A0s8g/9k=',
    'base64',
);
const s3 = new S3Client({ region });
const evidenceKey = `lma-consent-evidence/${posixifyFilename(callId)}/${new Date().toISOString().replace(/[:.]/g, '-')}-chat-check.jpg`;
await s3.send(
    new PutObjectCommand({ Bucket: process.env.RECORDINGS_BUCKET_NAME, Key: evidenceKey, Body: jpeg, ContentType: 'image/jpeg' }),
);
step('evidence image stored', evidenceKey);

try {
    await s3.send(
        new PutObjectCommand({ Bucket: process.env.RECORDINGS_BUCKET_NAME, Key: `lma-audio-recordings/${callId}.wav`, Body: jpeg }),
    );
    fail('the VP stored an object outside the consent evidence folder');
} catch (error) {
    if (error?.$metadata?.httpStatusCode !== 403) fail(`unexpected refusal: ${error}`);
    step('an object outside the evidence folder is refused');
}

record = await api.addEvidence({
    S3Key: evidenceKey,
    CapturedAt: new Date().toISOString(),
    Note: 'local consent check',
    EventId: event?.EventId,
});
const evidence = (record.Evidence || []).at(-1);
if (!evidence || evidence.S3Key !== evidenceKey) fail('the evidence was not added to the record');
step('evidence added to the record', evidence.EvidenceId);
await api.verifyEvidence(evidence.EvidenceId);

const state = await api.get();
summary.record = {
    Mode: state.record?.Mode,
    Status: state.record?.Status,
    CaptureAllowed: state.captureAllowed,
    NoticePostedAt: state.record?.NoticePostedAt,
    Events: (state.record?.Events || []).map((e) => `${e.ParticipantName}: ${e.Decision} (${e.Source})`),
    Evidence: (state.record?.Evidence || []).map((e) => e.S3Key),
    StatusHistory: (state.record?.StatusHistory || []).map((h) => `${h.Status}: ${h.Reason}`),
    Settings: state.settings,
};
await put({ EventType: 'END', CallId: callId, CreatedAt: new Date().toISOString() });
step('meeting ended');
console.log(JSON.stringify({ ok: true, ...summary }, null, 2));
