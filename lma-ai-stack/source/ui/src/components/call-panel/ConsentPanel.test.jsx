/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Consent panel shows what the backend stored and offers each viewer only
 * what the backend would let them do: anyone who can change the meeting may
 * record an objection; the owner and Admins may run an evidence check; only the
 * owner may attest.
 */
import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';

import ConsentPanel, { ChatMessageEvidence } from './ConsentPanel';

/* eslint-disable react/prop-types */

const CONSENT = {
  Mode: 'opt_in',
  Rule: 'owner_attests',
  Status: 'pending',
  CaptureAllowed: false,
  NoticeText: 'Ana would like to record this meeting.',
  Participants: ['Bo Chen'],
  Events: [],
  Evidence: [
    {
      EvidenceId: 'e1',
      Kind: 'screenshot',
      CapturedAt: '2026-11-02T10:02:30.000Z',
      SignedUrl: 'https://example.com/e1.jpg',
    },
  ],
  StatusHistory: [{ Status: 'pending', CaptureAllowed: false, At: '2026-11-02T10:00:00.000Z', Reason: 'waiting' }],
};

const stateWith = (overrides = {}) => ({
  consent: CONSENT,
  error: null,
  recordObjection: vi.fn().mockResolvedValue(null),
  attest: vi.fn().mockResolvedValue(null),
  verifyEvidence: vi.fn().mockResolvedValue(null),
  ...overrides,
});

describe('ConsentPanel', () => {
  it('says so when the record could not be read', () => {
    render(<ConsentPanel state={stateWith({ consent: null, error: 'Network error' })} />);
    expect(screen.getByText('The consent record could not be read: Network error')).toBeInTheDocument();
  });

  it('shows present placeholder seats as one line and leaves out those no longer present', () => {
    const consent = {
      ...CONSENT,
      Participants: ['Bo Chen', 'Unidentified participant 1', 'Unidentified participant 2'],
      ParticipantsSeen: [
        'Bo Chen',
        'Unidentified participant 1',
        'Unidentified participant 2',
        'Unidentified participant 3',
      ],
    };
    render(<ConsentPanel state={stateWith({ consent })} />);
    expect(screen.getByText('2 participants not yet identified')).toBeInTheDocument();
    expect(screen.queryByText(/^Unidentified participant/)).not.toBeInTheDocument();
    expect(screen.getAllByText('No reply')).toHaveLength(1);
  });

  it('says an opt-in meeting stays withheld until its notice is recorded as posted', () => {
    render(<ConsentPanel state={stateWith()} />);
    expect(
      screen.getByText(
        'Not posted yet. Recording and transcription stay withheld until the notice is recorded as posted in ' +
          'the meeting.',
      ),
    ).toBeInTheDocument();
  });

  it("says only that a notify meeting's notice is not posted yet", () => {
    const notify = { ...CONSENT, Mode: 'notify', Rule: null };
    render(<ConsentPanel state={stateWith({ consent: notify })} />);
    expect(screen.getByText('Not posted yet')).toBeInTheDocument();
  });

  it('offers attestation only where it grants the meeting', () => {
    const eachParticipant = { ...CONSENT, Rule: 'each_participant' };
    render(<ConsentPanel state={stateWith({ consent: eachParticipant })} canEdit isOwner />);
    expect(screen.queryByText('Attest that everyone agreed')).not.toBeInTheDocument();
  });

  it('shows nothing for a meeting whose consent was never started', () => {
    const { container } = render(<ConsentPanel state={stateWith({ consent: null })} canEdit isOwner />);
    expect(container).toBeEmptyDOMElement();
  });

  it('shows the mode, the status, the gate, the notice and the evidence image', () => {
    render(<ConsentPanel state={stateWith()} />);
    expect(screen.getByText('Opt-in (consent needed first)')).toBeInTheDocument();
    expect(screen.getByText('The meeting owner attests that everyone agreed')).toBeInTheDocument();
    expect(screen.getByText('Pending')).toBeInTheDocument();
    expect(screen.getByText('Withheld')).toBeInTheDocument();
    expect(screen.getByText('Ana would like to record this meeting.')).toBeInTheDocument();
    expect(screen.getByRole('img')).toHaveAttribute('src', 'https://example.com/e1.jpg');
    expect(screen.getByText('Image check: not run')).toBeInTheDocument();
  });

  it('offers a viewer who may not change the meeting no actions', () => {
    render(<ConsentPanel state={stateWith()} />);
    expect(screen.queryByText('Record an objection')).not.toBeInTheDocument();
    expect(screen.queryByText('Attest that everyone agreed')).not.toBeInTheDocument();
    expect(screen.queryByText('Check with model')).not.toBeInTheDocument();
  });

  it('lets somebody the meeting is shared with record an objection, but not attest or check', async () => {
    const state = stateWith();
    render(<ConsentPanel state={state} canEdit />);
    expect(screen.queryByText('Attest that everyone agreed')).not.toBeInTheDocument();
    expect(screen.queryByText('Check with model')).not.toBeInTheDocument();
    fireEvent.click(screen.getByText('Record an objection'));
    fireEvent.change(screen.getByLabelText('Participant name'), { target: { value: ' Bo Chen ' } });
    fireEvent.click(screen.getAllByText('Record objection').find((el) => el.closest('button')));
    await waitFor(() => expect(state.recordObjection).toHaveBeenCalledWith('Bo Chen', ''));
  });

  it('lets the owner attest', async () => {
    const state = stateWith();
    render(<ConsentPanel state={state} canEdit isOwner />);
    fireEvent.click(screen.getByText('Attest that everyone agreed'));
    fireEvent.click(screen.getByText('Attest'));
    await waitFor(() => expect(state.attest).toHaveBeenCalledWith('verbal', ''));
  });

  it('shows a refused action in the dialog', async () => {
    const state = stateWith({ attest: vi.fn().mockResolvedValue('Unauthorized') });
    render(<ConsentPanel state={state} canEdit isOwner />);
    fireEvent.click(screen.getByText('Attest that everyone agreed'));
    fireEvent.click(screen.getByText('Attest'));
    expect(await screen.findByText('Unauthorized')).toBeInTheDocument();
  });

  it('runs an evidence check and shows its verdict once stored', async () => {
    const state = stateWith();
    const { rerender } = render(<ConsentPanel state={state} canEdit isAdmin />);
    fireEvent.click(screen.getByText('Check with model'));
    await waitFor(() => expect(state.verifyEvidence).toHaveBeenCalledWith('e1'));
    const checked = {
      ...CONSENT,
      Evidence: [
        {
          ...CONSENT.Evidence[0],
          Verification: {
            Verdict: 'contradicts',
            Explanation: 'The screenshot shows an objection from Bo Chen that the record does not hold.',
            Details: { ModelId: 'amazon.nova-lite-v1:0', Confidence: 0.9, Summary: 'Bo objects.' },
          },
        },
      ],
    };
    rerender(<ConsentPanel state={{ ...state, consent: checked }} canEdit isAdmin />);
    expect(screen.getByText('Image check:')).toBeInTheDocument();
    expect(screen.getByText('Contradicts the record')).toBeInTheDocument();
    expect(
      screen.getByText('The screenshot shows an objection from Bo Chen that the record does not hold.'),
    ).toBeInTheDocument();
    // The model, its confidence and its own summary are under the check's details.
    fireEvent.click(screen.getByText('Check details'));
    expect(screen.getByText('model amazon.nova-lite-v1:0, confidence 0.9')).toBeInTheDocument();
    expect(screen.getByText("The model's summary: Bo objects.")).toBeInTheDocument();
    expect(screen.getByText('Check again')).toBeInTheDocument();
  });

  it('shows an older check by its old verdict, marked as older, with the model summary as its sentence', () => {
    const consent = {
      ...CONSENT,
      Evidence: [
        {
          ...CONSENT.Evidence[0],
          Verification: { Verdict: 'objection_found', Confidence: 0.9, ModelId: 'm', Summary: 'Bo objects.' },
        },
      ],
    };
    render(<ConsentPanel state={stateWith({ consent })} />);
    expect(screen.getByText('Objection found (older check)')).toBeInTheDocument();
    expect(screen.getByText('Bo objects.')).toBeInTheDocument();
  });

  it('links each timeline line to the screenshot taken for its event', () => {
    const consent = {
      ...CONSENT,
      Events: [
        { EventId: 'ev1', ParticipantName: 'Bo Chen', Decision: 'objection', Source: 'chat', Text: 'LMA, I object' },
      ],
      Evidence: [
        {
          EvidenceId: 'e1',
          EventId: 'ev1',
          Kind: 'screenshot',
          S3Key: 'lma-consent-evidence/m/2026-11-02T10-01-00-000Z-chat-abc123.jpg',
          SignedUrl: 'https://example.com/chat.jpg',
          Note: 'Meeting chat when Bo Chen objected',
        },
      ],
    };
    render(<ConsentPanel state={stateWith({ consent })} />);
    fireEvent.click(screen.getByText(/^Timeline/));
    expect(screen.getByText(/Bo Chen objected, typed in the meeting chat: "LMA, I object"/)).toBeInTheDocument();
    const link = screen.getByRole('link', { name: /Open the screenshot 2026-11-02T10-01-00-000Z-chat-abc123\.jpg/ });
    expect(link).toHaveAttribute('href', 'https://example.com/chat.jpg');
  });

  it('says a participant list is kept as a record, and who consented outside the chat', () => {
    const consent = {
      ...CONSENT,
      Evidence: [
        { EvidenceId: 'p1', Kind: 'screenshot', CapturedAt: 'x', Note: 'Participant list when Bo Chen consented' },
        {
          EvidenceId: 'c1',
          Kind: 'screenshot',
          CapturedAt: 'y',
          Note: 'Meeting chat when Bo Chen consented',
          Verification: {
            Verdict: 'supports_consent',
            ModelId: 'm',
            Confidence: 0.8,
            ConsentedOutsideChat: ['Bo Chen'],
          },
        },
      ],
    };
    render(<ConsentPanel state={stateWith({ consent })} />);
    expect(screen.getByText('Not checked: participant lists are kept as a record')).toBeInTheDocument();
    expect(screen.queryByText('Image check: not run')).not.toBeInTheDocument();
    expect(screen.getByText('Consented aloud or in LMA, so not expected in this image: Bo Chen')).toBeInTheDocument();
  });

  it('says when an image was deleted after its check', () => {
    const deleted = { ...CONSENT, Evidence: [{ EvidenceId: 'e1', ImageDeletedAt: '2026-11-02T10:03:00.000Z' }] };
    render(<ConsentPanel state={stateWith({ consent: deleted })} canEdit isOwner />);
    expect(screen.getByText('Image deleted after its check')).toBeInTheDocument();
    expect(screen.queryByText('Check with model')).not.toBeInTheDocument();
  });

  it('shows a check that failed because the automatic check deleted the image as the deleted state', async () => {
    const state = stateWith({ verifyEvidence: vi.fn().mockResolvedValue('the evidence image could not be read') });
    const { rerender } = render(<ConsentPanel state={state} canEdit isOwner />);
    fireEvent.click(screen.getByText('Check with model'));
    await waitFor(() => expect(screen.getByText('the evidence image could not be read')).toBeInTheDocument());
    const checked = {
      ...CONSENT,
      Evidence: [
        {
          ...CONSENT.Evidence[0],
          SignedUrl: null,
          ImageDeletedAt: '2026-11-02T10:03:00.000Z',
          Verification: { Verdict: 'inconclusive', Confidence: 0.4, ModelId: 'amazon.nova-lite-v1:0' },
        },
      ],
    };
    rerender(<ConsentPanel state={{ ...state, consent: checked }} canEdit isOwner />);
    expect(screen.getByText('Image deleted after its check')).toBeInTheDocument();
    expect(screen.queryByText('the evidence image could not be read')).not.toBeInTheDocument();
    expect(screen.queryByText('Check again')).not.toBeInTheDocument();
  });

  it('says when an image has expired', () => {
    render(<ConsentPanel state={stateWith()} canEdit />);
    fireEvent.error(screen.getByRole('img'));
    expect(screen.getByText('Image no longer available')).toBeInTheDocument();
  });
});

describe('ChatMessageEvidence', () => {
  const message = {
    Sender: 'Bo Chen',
    Text: 'LMA, I consent',
    MessageId: 'm-7',
    PlatformTime: '4:17 AM',
    ReceivedAt: '2026-12-04T04:17:11.004Z',
    SnippetSource: 'page',
    SnippetSha256: 'a'.repeat(64),
    SnippetLength: 3000,
    Snippet: '<div data-message-id="m-7"><img src=x onerror="alert(1)">Bo Chen LMA, I consent</div>',
  };

  it('shows the reply as read, with the platform time and id', () => {
    render(<ChatMessageEvidence message={message} />);
    expect(screen.getByText('Bo Chen')).toBeTruthy();
    expect(screen.getByText(/shown at 4:17 AM/)).toBeTruthy();
    expect(screen.getByText(/message id m-7/)).toBeTruthy();
  });

  it('shows the message element as text, never as markup', () => {
    const { container } = render(<ChatMessageEvidence message={message} />);
    fireEvent.click(screen.getByText('Message element'));
    expect(container.querySelector('img')).toBeNull();
    expect(screen.getByText(/onerror="alert\(1\)"/)).toBeTruthy();
    expect(screen.getByText(/SHA-256 a{64}; the first \d+ shown/)).toBeTruthy();
  });

  it('says when the platform shows no time and the element was not found', () => {
    render(<ChatMessageEvidence message={{ Sender: 'Bo', Text: 'I object', SnippetSource: 'none' }} />);
    expect(screen.getByText(/no time shown by the platform/)).toBeTruthy();
    expect(screen.getByText(/element was not found/)).toBeTruthy();
  });

  it('says when the element was not kept to fit the record, with its SHA-256', () => {
    const { Snippet, ...withoutSnippet } = message;
    render(<ChatMessageEvidence message={withoutSnippet} />);
    expect(screen.getByText(/LMA, I consent/)).toBeTruthy();
    expect(screen.queryByText(/element was not found/)).toBeNull();
    expect(
      screen.getByText(
        `The message's element was not kept, to fit the consent record; its SHA-256 is ${'a'.repeat(
          64,
        )} (3000 characters).`,
      ),
    ).toBeTruthy();
  });

  it('says the element was removed with the transcript when the transcript was deleted', () => {
    const { Snippet, MessageId, ...removed } = message;
    render(<ChatMessageEvidence message={removed} transcriptDeleted />);
    expect(
      screen.getByText(
        `The message's element was removed with the transcript; its SHA-256 is ${'a'.repeat(64)} (3000 characters).`,
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/to fit the consent record/)).toBeNull();
  });

  it('says when the words and the rest of the message were not kept', () => {
    const { Text, ...withoutWords } = message;
    const { unmount } = render(<ChatMessageEvidence message={withoutWords} />);
    expect(screen.getByText(/its words were not kept, to fit the consent record/)).toBeTruthy();
    expect(screen.queryByText(/undefined/)).toBeNull();
    unmount();
    const { ReceivedAt, SnippetSource, SnippetSha256, SnippetLength } = message;
    render(<ChatMessageEvidence message={{ ReceivedAt, SnippetSource, SnippetSha256, SnippetLength }} />);
    expect(screen.getByText('Message as read: not kept, to fit the consent record.')).toBeTruthy();
    expect(screen.queryByText(/no time shown by the platform/)).toBeNull();
    expect(screen.getByText(/its SHA-256 is a{64}/)).toBeTruthy();
  });
});
