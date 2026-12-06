/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Details tab's "Capture and processing": where the meeting came from, the
 * consent setting that applied, and what happened to its transcript, so a
 * transcript that is missing can be explained from the page.
 */
import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';

import CaptureContextPanel from './CaptureContextPanel';
import { DONE_STATUS, IN_PROGRESS_STATUS } from '../common/get-recording-status';

const ITEM = {
  callId: 'Weekly sync-2026-11-03-14-05-09-123',
  remoteParticipantName: 'Virtual Participant',
  systemLabel: 'LMA System',
  recordingStatusLabel: DONE_STATUS,
  recordingUrl: 's3://bucket/a.wav',
};
const OPT_IN = {
  consent: { Mode: 'opt_in', Rule: 'each_participant', Status: 'granted', CaptureAllowed: true },
  captureAllowed: true,
  settings: { Mode: 'opt_in' },
};

const renderPanel = ({
  item = ITEM,
  vp = null,
  platform = '',
  roster = [],
  consentState = null,
  onShowConsentRecord,
} = {}) =>
  render(
    <CaptureContextPanel
      item={item}
      vp={vp}
      platform={platform}
      roster={roster}
      consentState={consentState}
      onShowConsentRecord={onShowConsentRecord}
    />,
  );

describe('CaptureContextPanel', () => {
  it('names a Virtual Participant meeting with its platform, and links to the Virtual Participant', () => {
    renderPanel({ vp: { id: 'vp-7', enableVideoRecording: false }, platform: 'Microsoft Teams' });
    expect(screen.getByText('Virtual Participant · Microsoft Teams')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Virtual Participant vp-7' }).getAttribute('href')).toBe(
      '#/virtual-participant/vp-7',
    );
    expect(screen.getByText('Recorded')).toBeTruthy();
    expect(screen.getByText('Off for this Virtual Participant')).toBeTruthy();
  });

  it('gives the join method of a Teams Virtual Participant, with the refusal it fell back from', () => {
    renderPanel({
      vp: { id: 'vp-7', joinMethod: 'browser:acs-refused:5723' },
      platform: 'Microsoft Teams',
    });
    expect(screen.getByText('Join method')).toBeTruthy();
    expect(
      screen.getByText('Browser, after Teams refused the Azure Communication Services join (subCode 5723)'),
    ).toBeTruthy();
  });

  it('shows no join method where the Virtual Participant has not recorded one', () => {
    renderPanel({ vp: { id: 'vp-7' }, platform: 'Zoom' });
    expect(screen.queryByText('Join method')).toBeNull();
    renderPanel();
    expect(screen.queryByText('Join method')).toBeNull();
  });

  it('says when the source is read from the form of the Meeting ID', () => {
    const item = { ...ITEM, callId: 'TOH5 - 2026-08-14 12:12', remoteParticipantName: 'Others', systemLabel: 'System' };
    renderPanel({ item });
    expect(screen.getByText('Desktop Capture App')).toBeTruthy();
    expect(screen.getByText(/Inferred from the form of the Meeting ID/)).toBeTruthy();
  });

  it('counts the voices told apart', () => {
    const roster = [
      { key: 'a', channel: 'REMOTE', voiceId: '(spk_0)', mergedKeys: [] },
      { key: 'b', channel: 'REMOTE', voiceId: '(spk_1)', mergedKeys: [] },
    ];
    renderPanel({ roster });
    expect(screen.getByText('On: 2 voices told apart')).toBeTruthy();
  });

  it('highlights an enforced consent setting and opens its record', () => {
    const onShowConsentRecord = vi.fn();
    renderPanel({ consentState: OPT_IN, onShowConsentRecord });
    expect(screen.getByText('Opt-in (consent needed first)')).toBeTruthy();
    expect(screen.getByText('granted')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'View the consent record' }));
    expect(onShowConsentRecord).toHaveBeenCalled();
  });

  it('says consent was off for a meeting with no record', () => {
    renderPanel({ consentState: { consent: null, settings: { Mode: 'off' } } });
    expect(screen.getByText(/No consent notice was required/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'View the consent record' })).toBeNull();
  });

  it('explains a deleted transcript: when, why, and what is kept', () => {
    renderPanel({
      item: {
        ...ITEM,
        transcriptDeletedAt: '2026-11-03T15:00:00Z',
        transcriptSegmentsDeleted: 120,
        transcriptFilesDeleted: 1,
      },
    });
    expect(screen.getByText(/^Deleted \d/)).toBeTruthy();
    expect(
      screen.getByText(/Deleted on schedule by the Retention setting "Delete the transcript after the summary"/),
    ).toBeTruthy();
    expect(screen.getByText(/120 segments and 1 file removed/)).toBeTruthy();
    expect(screen.getByText('Not known: the transcript was deleted')).toBeTruthy();
  });

  it('says when a transcript is to be deleted, and that one is kept otherwise', () => {
    const { unmount } = renderPanel({ item: { ...ITEM, transcriptDeletionScheduledFor: '2026-11-03T15:30:00Z' } });
    expect(screen.getByText(/^To be deleted /)).toBeTruthy();
    unmount();
    renderPanel({ item: { ...ITEM, expiresAfter: 1793000000 } });
    expect(screen.getByText(/Kept for the deployment's days to keep transcript segments/)).toBeTruthy();
    expect(screen.getByText(/The meeting record is kept until/)).toBeTruthy();
  });

  it('shows what the meeting recorded about its capture, and infers nothing', () => {
    const item = {
      ...ITEM,
      callId: 'Weekly sync - 2026-11-03-14:05:09.123',
      remoteParticipantName: 'Others',
      systemLabel: 'System',
      captureSource: 'BROWSER_EXTENSION',
      transcriptionEngine: 'TRANSCRIBE',
      transcriptionLanguage: 'identify-language',
      speakerSeparation: 'BOTH',
    };
    const roster = [{ key: 'a', channel: 'REMOTE', voiceId: '(spk_0)', mergedKeys: [] }];
    renderPanel({ item, roster });
    expect(screen.getByText('Browser extension')).toBeTruthy();
    expect(screen.getByText('Amazon Transcribe')).toBeTruthy();
    expect(screen.getByText('Identified by Amazon Transcribe (one language)')).toBeTruthy();
    expect(screen.getByText('On for both channels')).toBeTruthy();
    expect(screen.getByText('1 voice told apart in the transcript.')).toBeTruthy();
    expect(screen.queryByText(/Inferred/)).toBeNull();
    expect(screen.queryByText(/started before LMA recorded/)).toBeNull();
  });

  it('says what is inferred for a meeting started before its capture was recorded', () => {
    const roster = [{ key: 'a', channel: 'REMOTE', voiceId: '(spk_0)', mergedKeys: [] }];
    renderPanel({ item: { ...ITEM, remoteParticipantName: 'Others', systemLabel: 'System' }, roster });
    expect(screen.getByText(/started before LMA recorded how meetings are captured/)).toBeTruthy();
    expect(screen.getByText(/Inferred from the form of the Meeting ID/)).toBeTruthy();
    expect(screen.getByText('Inferred from the voice labels in the transcript.')).toBeTruthy();
    expect(screen.queryByText('Transcription engine')).toBeNull();
  });

  it('explains deleted recordings: when, why, how many files, and what is kept', () => {
    renderPanel({
      item: { ...ITEM, recordingUrl: null, recordingsDeletedAt: '2026-11-03T15:00:00Z', recordingFilesDeleted: 3 },
    });
    expect(
      screen.getByText(/Deleted on schedule by the Retention setting "Delete the recordings after the summary"/),
    ).toBeTruthy();
    expect(screen.getByText(/3 recording files removed/)).toBeTruthy();
    expect(screen.getByText(/A recording stored for the meeting afterwards is deleted when it arrives/)).toBeTruthy();
    expect(screen.getAllByText('Deleted after the summary')).toHaveLength(2);
    expect(screen.queryByText('Recorded')).toBeNull();
  });

  it('says recordings deleted with a meeting deletion went when the meeting was deleted', () => {
    const deleted = {
      ...ITEM,
      recordingUrl: null,
      recordingsDeletedAt: '2026-11-03T15:00:00Z',
      recordingFilesDeleted: 2,
      recordingDeletionTrigger: 'meeting-deleted',
    };
    const { unmount } = renderPanel({ item: deleted });
    expect(screen.getByText(/Deleted when the meeting was deleted\. 2 recording files removed/)).toBeTruthy();
    expect(screen.getAllByText('Deleted when the meeting was deleted')).toHaveLength(2);
    expect(screen.queryByText('Deleted after the summary')).toBeNull();
    expect(screen.queryByText(/Retention setting/)).toBeNull();
    unmount();
    renderPanel({ item: { ...deleted, recordingFilesDeleted: 0 } });
    expect(screen.getByText('No recording to delete')).toBeTruthy();
    expect(screen.getByText(/A deletion of this meeting found no recording stored for it/)).toBeTruthy();
    expect(screen.queryByText(/Retention setting "Delete the recordings/)).toBeNull();
    expect(screen.getAllByText('Not recorded')).toHaveLength(2);
  });

  it('says a meeting with no recording had nothing to delete, and keeps the reason on each row', () => {
    renderPanel({
      item: { ...ITEM, recordingUrl: null, recordingsDeletedAt: '2026-11-03T15:00:00Z', recordingFilesDeleted: 0 },
      vp: { id: 'vp-1', enableVideoRecording: false },
    });
    expect(screen.getByText('No recording to delete')).toBeTruthy();
    expect(screen.queryByText('Deleted after the summary')).toBeNull();
    expect(screen.getByText('Not recorded')).toBeTruthy();
    expect(screen.getByText('Off for this Virtual Participant')).toBeTruthy();
  });

  it('says when recordings are to be deleted, and that they are kept otherwise', () => {
    const { unmount } = renderPanel({ item: { ...ITEM, recordingDeletionScheduledFor: '2026-11-03T15:30:00Z' } });
    expect(screen.getByText(/^To be deleted /)).toBeTruthy();
    expect(screen.getByText(/Delete the recordings after the summary/)).toBeTruthy();
    expect(screen.getByText('Recorded')).toBeTruthy();
    unmount();
    renderPanel();
    expect(screen.getByText(/Kept as the deployment's recording retention says/)).toBeTruthy();
  });

  it('says a deleted transcript leaves the recordings to their own setting', () => {
    renderPanel({ item: { ...ITEM, transcriptDeletedAt: '2026-11-03T15:00:00Z' } });
    expect(screen.getByText(/the recordings follow their own setting/)).toBeTruthy();
    expect(screen.getByText('Recorded')).toBeTruthy();
  });

  it('says a live meeting has no recordings yet', () => {
    renderPanel({ item: { ...ITEM, recordingStatusLabel: IN_PROGRESS_STATUS, recordingUrl: undefined } });
    expect(screen.getByText('Stored when the meeting ends, if audio is recorded')).toBeTruthy();
  });

  it('names the languages the speech engine detected, in the order first heard', () => {
    renderPanel({ item: { ...ITEM, transcriptionLanguage: 'identify-language', detectedLanguages: ['es-US'] } });
    expect(screen.getByText('Identified by Amazon Transcribe (one language)')).toBeTruthy();
    expect(screen.getByText('Detected language')).toBeTruthy();
    expect(screen.getByText('Spanish (US)')).toBeTruthy();
  });

  it('says nothing about detected languages when the engine named none', () => {
    renderPanel({ item: { ...ITEM, transcriptionLanguage: 'en-US' } });
    expect(screen.getByText('en-US')).toBeTruthy();
    expect(screen.queryByText(/^Detected language/)).toBeNull();
  });
});
