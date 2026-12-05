/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { describe, expect, it } from 'vitest';

import {
  buildTimeline,
  consentAsText,
  evidenceKindLabel,
  isCaptionEvidence,
  isPlaceholderSeat,
  latestDecisions,
  participantRows,
  signalsLabel,
  statusIndicatorType,
  unidentifiedLabel,
  unidentifiedPresentCount,
  verificationView,
} from './meeting-consent';
import { getTextFileFormattedMeetingDetails } from './summary';

const CONSENT = {
  Mode: 'opt_in',
  Rule: 'each_participant',
  Status: 'objected',
  CaptureAllowed: false,
  NoticeText: 'Ana would like to record this meeting. Reply "I consent".',
  NoticePostedAt: '2026-11-02T10:00:05.000Z',
  StartedAt: '2026-11-02T10:00:00.000Z',
  StartedBy: 'LMA',
  Notices: [{ Channel: 'chat', PostedAt: '2026-11-02T10:00:05.000Z', PostedBy: 'LMA' }],
  Participants: ['Ana Silva', 'Bo Chen'],
  ParticipantsSeen: ['Ana Silva', 'Bo Chen', 'Cy Diaz'],
  Events: [
    { ParticipantName: 'ana silva', Decision: 'consent', Source: 'chat', OccurredAt: '2026-11-02T10:01:00.000Z' },
    { ParticipantName: 'Bo Chen', Decision: 'objection', Source: 'voice', OccurredAt: '2026-11-02T10:02:00.000Z' },
    { ParticipantName: 'Bo Chen', Decision: 'consent', Source: 'attestation', OccurredAt: '2026-11-02T10:03:00.000Z' },
  ],
  StatusHistory: [
    { Status: 'pending', CaptureAllowed: false, At: '2026-11-02T10:00:00.000Z', Reason: 'no participants' },
    { Status: 'objected', CaptureAllowed: false, At: '2026-11-02T10:02:00.000Z', Reason: '1 participant objected' },
  ],
  Evidence: [
    {
      EvidenceId: 'e1',
      Kind: 'screenshot',
      CapturedAt: '2026-11-02T10:02:30.000Z',
      Verification: { Verdict: 'objection_found', ModelId: 'amazon.nova-lite-v1:0', Confidence: 0.9 },
    },
  ],
};

describe('meeting-consent', () => {
  it('takes each participant’s latest reply and leaves attestations out', () => {
    const decisions = latestDecisions(CONSENT.Events);
    expect(decisions.get('ana silva')).toBe('consent');
    expect(decisions.get('bo chen')).toBe('objection');
  });

  it('counts a consent given in advance only while the participant has no other reply', () => {
    const advance = {
      ParticipantName: 'Cy Diaz',
      Decision: 'consent',
      Source: 'pre_meeting',
      PreMeeting: { MatchBasis: 'display_name' },
    };
    expect(latestDecisions([advance]).get('cy diaz')).toBe('consent');
    // An objection wins, whether it was recorded before the consent given in advance or after it.
    const objection = { ParticipantName: 'Cy Diaz', Decision: 'objection', Source: 'chat' };
    expect(latestDecisions([objection, advance]).get('cy diaz')).toBe('objection');
    expect(latestDecisions([advance, objection]).get('cy diaz')).toBe('objection');
    const withdrawn = { ParticipantName: 'Cy Diaz', Decision: 'objection', Source: 'pre_meeting' };
    expect(latestDecisions([advance, withdrawn]).get('cy diaz')).toBe('objection');
    const texts = buildTimeline({ Events: [advance, withdrawn] }).map((e) => e.text);
    expect(texts).toEqual([
      'Cy Diaz consented, given in advance, matched to the participant list by display name',
      'Cy Diaz withdrew the consent they gave in advance',
    ]);
  });

  it('lists the participants present first, then the others seen', () => {
    expect(participantRows(CONSENT)).toEqual([
      { name: 'Ana Silva', present: true, decision: 'consent' },
      { name: 'Bo Chen', present: true, decision: 'objection' },
      { name: 'Cy Diaz', present: false, decision: null },
    ]);
  });

  it('orders the timeline by time, starting with the start of consent', () => {
    const kinds = buildTimeline(CONSENT).map((entry) => entry.kind);
    expect(kinds).toEqual(['started', 'status', 'notice', 'consent', 'objection', 'status', 'attestation']);
    expect(buildTimeline(null)).toEqual([]);
  });

  it('shows placeholder seats as one count while present, and not at all once they are not', () => {
    const consent = {
      Mode: 'opt_in',
      Participants: ['Ana Silva', 'Unidentified participant 1', 'Unidentified participant 2'],
      ParticipantsSeen: [
        'Ana Silva',
        'Unidentified participant 1',
        'Unidentified participant 2',
        'Unidentified participant 3',
      ],
      Events: [
        { ParticipantName: 'Ana Silva', Decision: 'consent', Source: 'chat' },
        // A reply with no sender is recorded under the name without a number.
        { ParticipantName: 'Unidentified participant', Decision: 'objection', Source: 'chat' },
      ],
    };
    expect(isPlaceholderSeat('Unidentified participant 3')).toBe(true);
    expect(isPlaceholderSeat('unidentified  PARTICIPANT 12')).toBe(true);
    expect(isPlaceholderSeat('Unidentified participant')).toBe(false);
    expect(isPlaceholderSeat('Unidentified participant Bob')).toBe(false);
    expect(participantRows(consent)).toEqual([
      { name: 'Ana Silva', present: true, decision: 'consent' },
      { name: 'Unidentified participant', present: false, decision: 'objection' },
    ]);
    expect(unidentifiedPresentCount(consent)).toBe(2);
    expect(unidentifiedLabel(2)).toBe('2 participants not yet identified');
    expect(unidentifiedLabel(1)).toBe('1 participant not yet identified');
    const text = consentAsText(consent);
    expect(text).toContain('- 2 participants not yet identified');
    expect(text).not.toContain('Unidentified participant 1');
    expect(text).not.toContain('Unidentified participant 3');
    // Nobody unidentified present: no line.
    expect(unidentifiedPresentCount({ Participants: ['Ana Silva'], Events: [] })).toBe(0);
    expect(consentAsText({ Mode: 'opt_in', Participants: ['Ana Silva'] })).not.toContain('not yet identified');
  });

  it('matches names as the backend case-folds them', () => {
    const consent = {
      Participants: ['Strauß'],
      Events: [{ ParticipantName: 'STRAUSS', Decision: 'consent', Source: 'chat' }],
    };
    expect(participantRows(consent)).toEqual([{ name: 'Strauß', present: true, decision: 'consent' }]);
  });

  it('orders the timeline by instant, and replies by when they were recorded', () => {
    const consent = {
      StatusHistory: [{ Status: 'objected', CaptureAllowed: false, At: '2026-11-02T10:00:00.900Z' }],
      Events: [
        {
          ParticipantName: 'Bo',
          Decision: 'objection',
          Source: 'chat',
          OccurredAt: '2026-11-02T11:00:00+01:00',
          RecordedAt: '2026-11-02T10:00:00.500Z',
        },
      ],
    };
    expect(buildTimeline(consent).map((entry) => entry.kind)).toEqual(['objection', 'status']);
  });

  it('maps statuses to indicator types', () => {
    expect(statusIndicatorType('granted')).toBe('success');
    expect(statusIndicatorType('objected')).toBe('error');
    expect(statusIndicatorType('unknown')).toBe('info');
  });

  it('writes the record as text with its caveat', () => {
    const text = consentAsText(CONSENT);
    expect(text).toContain('CONSENT');
    expect(text).toContain('Status: Objected');
    expect(text).toContain('- Bo Chen: objection');
    expect(text).toContain('- Cy Diaz: no reply (not present at the time of this download)');
    expect(text).toContain(
      '- screenshot captured 2026-11-02T10:02:30.000Z. ' +
        'Image check: Objection found (older check). Details: model amazon.nova-lite-v1:0, confidence 0.9',
    );
    expect(text).toContain('not a legal determination');
    expect(consentAsText(null)).toBe('');
  });

  it('describes each evidence image by its note in the download', () => {
    const text = consentAsText({
      ...CONSENT,
      Evidence: [
        { ...CONSENT.Evidence[0], Note: 'Meeting chat when Bo Chen objected' },
        {
          EvidenceId: 'e2',
          Kind: 'screenshot',
          CapturedAt: '2026-11-02T10:02:31.000Z',
          Note: 'Participant list\nwhen Bo Chen objected',
        },
      ],
    });
    expect(text).toContain(
      '- Meeting chat when Bo Chen objected (screenshot captured 2026-11-02T10:02:30.000Z). ' +
        'Image check: Objection found (older check). Details: model amazon.nova-lite-v1:0, confidence 0.9',
    );
    expect(text).toContain(
      '- Participant list when Bo Chen objected (screenshot captured 2026-11-02T10:02:31.000Z). ' +
        'Not checked: participant lists are kept as a record',
    );
  });

  it('says a chat image with no check was not run, and names consent given outside the chat', () => {
    const text = consentAsText({
      ...CONSENT,
      Evidence: [
        { EvidenceId: 'e3', Kind: 'screenshot', CapturedAt: 'x', Note: 'Meeting chat when Bo Chen consented' },
        {
          EvidenceId: 'e4',
          Kind: 'screenshot',
          CapturedAt: 'y',
          S3Key: 'lma-consent-evidence/m1/2026-11-02T10-02-31-000Z-participants-abc123.jpg',
        },
        {
          EvidenceId: 'e5',
          Kind: 'screenshot',
          CapturedAt: 'z',
          Note: 'Meeting chat when Jeremy Feldman consented',
          Verification: {
            Verdict: 'supports_consent',
            ModelId: 'm',
            Confidence: 0.8,
            ConsentedOutsideChat: ['Bo Chen'],
          },
        },
      ],
    });
    expect(text).toContain('- Meeting chat when Bo Chen consented (screenshot captured x). Image check: not run');
    expect(text).toContain(
      '- screenshot 2026-11-02T10-02-31-000Z-participants-abc123.jpg captured y. ' +
        'Not checked: participant lists are kept as a record',
    );
    expect(text).toContain(
      'Image check: Supports consent (older check). ' +
        'Consented aloud or in LMA, so not expected in this image: Bo Chen. Details: model m, confidence 0.8',
    );
  });

  it('says which signals confirmed a reply said aloud', () => {
    const spoken = (EventId, Signals, extra = {}) => ({
      EventId,
      ParticipantName: 'Bo Chen',
      Decision: 'consent',
      Source: 'voice',
      Text: 'LMA, I consent.',
      Signals,
      ...extra,
    });
    const consent = {
      Events: [
        spoken('a', ['listening']),
        spoken('b', ['captions']),
        spoken('c', ['listening', 'captions'], { SpeakerLink: { Basis: 'same_segment' } }),
        spoken('d', null),
        { EventId: 'e', ParticipantName: 'Ana Silva', Decision: 'consent', Source: 'chat', Signals: ['captions'] },
      ],
      Evidence: [
        {
          EvidenceId: 'v1',
          EventId: 'b',
          S3Key: 'lma-consent-evidence/m1/2026-11-02T10-01-00-000Z-caption-aaa111.jpg',
          Note: 'Caption line when Bo Chen consented aloud',
        },
      ],
    };
    const lines = buildTimeline(consent);
    expect(lines.map((entry) => entry.text)).toEqual([
      `Bo Chen consented, said aloud, confirmed by LMA's listening: "LMA, I consent."`,
      `Bo Chen consented, said aloud, confirmed by the meeting's captions: "LMA, I consent."`,
      `Bo Chen consented, said aloud, confirmed by LMA's listening and the meeting's captions, from its transcript line: "LMA, I consent."`,
      'Bo Chen consented, said aloud: "LMA, I consent."',
      'Ana Silva consented, typed in the meeting chat',
    ]);
    expect(evidenceKindLabel(lines[1].evidence[0])).toBe('caption line');
    const [differed] = buildTimeline({
      Events: [spoken('f', ['listening', 'captions'], { ListeningSpeakerDiffered: true })],
    });
    expect(differed.text).toBe(
      `Bo Chen consented, said aloud, confirmed by LMA's listening and the meeting's captions ` +
        `(LMA's listening named another speaker): "LMA, I consent."`,
    );
    expect(signalsLabel(['nope'])).toBe('');
  });

  it('tells a caption line image from a chat screenshot and a participant list by its key', () => {
    const key = (view) => `lma-consent-evidence/m1/2026-11-02T10-01-00-000Z-${view}-aaa111.jpg`;
    expect(isCaptionEvidence({ S3Key: key('caption') })).toBe(true);
    expect(isCaptionEvidence({ S3Key: key('chat') })).toBe(false);
    expect(evidenceKindLabel({ S3Key: key('chat') })).toBe('screenshot');
    expect(evidenceKindLabel({ S3Key: key('participants'), Note: 'Participant list when Bo Chen consented' })).toBe(
      'participant list',
    );
  });

  it('gives one timeline line per event: who, typed or aloud, the words, and its screenshots', () => {
    const consent = {
      Events: [
        { EventId: 'a', ParticipantName: 'Ana Silva', Decision: 'consent', Source: 'chat', Text: 'LMA, I consent' },
        {
          EventId: 'b',
          ParticipantName: 'Bo Chen',
          Decision: 'objection',
          Source: 'voice',
          Text: 'LMA, I object',
          SpeakerLink: { Basis: 'same_segment' },
        },
        { EventId: 'c', ParticipantName: 'Cy Diaz', Decision: 'objection', Source: 'ui', RecordedBy: 'owner' },
      ],
      Evidence: [
        {
          EvidenceId: 'v1',
          EventId: 'a',
          S3Key: 'lma-consent-evidence/m1/2026-11-02T10-01-00-000Z-chat-aaa111.jpg',
          SignedUrl: 'https://example.com/chat',
          Note: 'Meeting chat when Ana Silva consented',
        },
        {
          EvidenceId: 'v2',
          EventId: 'a',
          S3Key: 'lma-consent-evidence/m1/2026-11-02T10-01-01-000Z-participants-bbb222.jpg',
          ImageDeletedAt: '2026-11-02T10:01:05.000Z',
          Note: 'Participant list when Ana Silva consented',
        },
        { EvidenceId: 'v3', S3Key: 'lma-consent-evidence/m1/notice-chat-ccc333.jpg' },
      ],
    };
    const lines = buildTimeline(consent);
    expect(lines.map((entry) => entry.text)).toEqual([
      'Ana Silva consented, typed in the meeting chat: "LMA, I consent"',
      'Bo Chen objected, said aloud, from its transcript line: "LMA, I object"',
      'Cy Diaz objected, entered on the meeting page by owner',
    ]);
    expect(lines.map((entry) => entry.evidence.map((item) => item.EvidenceId))).toEqual([['v1', 'v2'], [], []]);
    const text = consentAsText(consent);
    expect(text).toContain(
      '(no time) Ana Silva consented, typed in the meeting chat: "LMA, I consent" ' +
        '[screenshot 2026-11-02T10-01-00-000Z-chat-aaa111.jpg; screenshot deleted after its check]',
    );
    expect(text).not.toContain('https://example.com/chat');
  });

  it('shows a check compared with the record: its verdict, its sentence and its details', () => {
    const view = verificationView({
      Verdict: 'confirmed',
      Explanation:
        'The screenshot shows the latest typed reply of Ana Silva as the record holds it; an earlier objection ' +
        'from Ana Silva is in view too, and the verdict follows the latest reply, as the record does.',
      LatestReplyApplied: true,
      Details: { ModelId: 'amazon.nova-lite-v1:0', Confidence: 0.9, Summary: 'Ana objects, then consents.' },
    });
    expect(view.label).toBe('Confirmed');
    expect(view.color).toBe('green');
    expect(view.explanation).toMatch(/follows the latest reply/);
    expect(view.details).toBe('model amazon.nova-lite-v1:0, confidence 0.9');
    expect(view.modelSummary).toBe('Ana objects, then consents.');
    const missing = verificationView({ Verdict: 'not_visible', MissingParticipants: ['Bo Chen'], Details: {} });
    expect(missing.label).toBe('Not visible in the screenshot');
    expect(missing.missing).toBe('Typed reply not visible for: Bo Chen');
    expect(verificationView({ Verdict: 'contradicts' }).color).toBe('red');
  });

  it('still shows a check stored before the image was compared with the record', () => {
    const view = verificationView({
      Verdict: 'inconclusive',
      Summary: 'The notice is visible; one reply is cut off.',
      MissingParticipants: ['Bo Chen'],
      ModelId: 'amazon.nova-lite-v1:0',
      Confidence: 0.4,
      InputTokens: 2630,
      OutputTokens: 110,
    });
    expect(view.label).toBe('Inconclusive (older check)');
    expect(view.legacy).toBe(true);
    expect(view.color).toBe('grey');
    expect(view.explanation).toBe('The notice is visible; one reply is cut off.');
    expect(view.modelSummary).toBe('');
    expect(view.missing).toBe('No visible consent from: Bo Chen');
    expect(view.details).toBe('model amazon.nova-lite-v1:0, confidence 0.4, 2630 input and 110 output tokens');
    expect(verificationView(null)).toBeNull();
  });

  it('adds the record to the summary download only when there is one', () => {
    const meeting = { callId: 'm1', callSummaryText: 'All good.' };
    expect(getTextFileFormattedMeetingDetails(meeting)).not.toContain('CONSENT');
    expect(getTextFileFormattedMeetingDetails(meeting, CONSENT)).toContain('Mode: Opt-in (consent needed first)');
  });
});
