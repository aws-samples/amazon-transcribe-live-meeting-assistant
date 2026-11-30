/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting's technical attributes, on the Details tab: the full Meeting ID,
 * the stored times as UTC (with the local time beside them), the length, who
 * owns it and who it is shared with, and the recordings.
 *
 * The recordings are played by the one player on the Transcript tab, kept in
 * step with the transcript; here each has a Play that opens that tab, and a
 * link to the file itself. No second player, so only one thing ever plays.
 * A meeting continued in more than one capture session lists each session's
 * recordings, named by session.
 */
import React, { useMemo, useState } from 'react';
import PropTypes from 'prop-types';
import { ConsoleLogger } from 'aws-amplify/utils';
import {
  Box,
  Button,
  Container,
  CopyToClipboard,
  Header,
  KeyValuePairs,
  SpaceBetween,
  StatusIndicator,
} from '@cloudscape-design/components';

import { meetingRecordingLinks } from '../common/recording-links';
import { IN_PROGRESS_STATUS } from '../common/get-recording-status';
import { formatDuration, formatMeetingStart } from '../common/meeting-header';
import { sharedWithEntries } from '../common/shared-with';

const timeValue = (iso) => {
  if (!iso) return '—';
  const local = formatMeetingStart(iso);
  return (
    <>
      <div>{iso}</div>
      {local && (
        <Box variant="small" color="text-body-secondary">
          {local}
        </Box>
      )}
    </>
  );
};

const logger = new ConsoleLogger('MeetingAttributes');

/**
 * A recording's actions: Play (on the Transcript tab) and Open, which opens
 * the file in a new browser tab, to watch or save. The tab is opened within
 * the click, before the link is asked for, because a browser blocks one opened
 * after an await; the server's link lasts minutes, so it is asked for on demand.
 */
const RecordingActions = ({ url, kind, name = '', onPlay = undefined, sign }) => {
  const which = name ? `${name} ${kind}` : kind;
  const [error, setError] = useState(false);
  const open = async () => {
    setError(false);
    const tab = window.open('', '_blank');
    if (tab) tab.opener = null;
    try {
      const signed = await sign(url);
      if (tab) tab.location.href = signed;
    } catch (e) {
      logger.error('could not sign the recording link', e);
      if (tab) tab.close();
      setError(true);
    }
  };
  return (
    <SpaceBetween direction="horizontal" size="xs" alignItems="center">
      {onPlay && (
        <Button variant="inline-link" iconName="play" onClick={onPlay} ariaLabel={`Play the ${which} recording`}>
          Play
        </Button>
      )}
      <Button
        variant="inline-link"
        iconName="external"
        iconAlign="right"
        onClick={open}
        ariaLabel={`Open the ${which} recording file in a new tab`}
      >
        Open file
      </Button>
      {error && <StatusIndicator type="error">Could not open the recording</StatusIndicator>}
    </SpaceBetween>
  );
};

RecordingActions.propTypes = {
  url: PropTypes.string.isRequired,
  kind: PropTypes.string.isRequired,
  // The capture session's name, for a meeting with more than one.
  name: PropTypes.string,
  onPlay: PropTypes.func,
  // Gives a playable link for `url` (common/recording-links.js).
  sign: PropTypes.func.isRequired,
};

const MeetingAttributes = ({
  item,
  durationMillis,
  platform = '',
  onPlay = undefined,
  audioDefaultReason = null,
  sessions = [],
  sign = undefined,
}) => {
  // The page's own reader of the meeting's recording links when it passes one.
  const signRecording = useMemo(() => sign || meetingRecordingLinks(item.callId).sign, [sign, item.callId]);
  const recordingsReady = item.recordingStatusLabel !== IN_PROGRESS_STATUS;
  const storedMillis = Number(item.totalConversationDurationMillis) || 0;
  const sharedWith = sharedWithEntries(item.sharedWith);

  const items = [
    {
      label: 'Meeting ID',
      value: <CopyToClipboard variant="inline" textToCopy={item.callId} copySuccessText="Meeting ID copied" />,
    },
    {
      label: 'Status',
      value: <StatusIndicator type={item.recordingStatusIcon}>{item.recordingStatusLabel}</StatusIndicator>,
    },
    {
      label: 'Duration',
      value: (
        <>
          <div>{formatDuration(durationMillis)}</div>
          {Math.floor(storedMillis / 1000) !== Math.floor(durationMillis / 1000) && (
            // Said, rather than silently corrected: the meeting list and the
            // MCP tools still read the stored figure.
            <Box variant="small" color="text-body-secondary">
              {`From the transcript; the stored duration is ${formatDuration(storedMillis)}`}
            </Box>
          )}
        </>
      ),
    },
    { label: 'Started (UTC)', value: timeValue(item.initiationTimeStamp) },
    { label: 'Last updated (UTC)', value: timeValue(item.updatedAt) },
    ...(platform ? [{ label: 'Platform', value: platform }] : []),
    { label: 'Owner', value: item.owner || '—' },
    { label: 'Shared with', value: sharedWith.length ? sharedWith.join(', ') : '—' },
  ];

  if (sessions.length > 1 && recordingsReady) {
    // A recording per capture session: each played from its session's start.
    sessions.forEach((session) => {
      [
        ['video', 'Video recording', session.videoRecordingUrl],
        ['audio', 'Audio recording', session.recordingUrl],
      ].forEach(([kind, label, url]) => {
        if (!url) return;
        items.push({
          label: `${label}, ${session.label}`,
          value: (
            <RecordingActions
              url={url}
              kind={kind}
              name={session.name}
              onPlay={onPlay && (() => onPlay(kind, session.number))}
              sign={signRecording}
            />
          ),
        });
      });
    });
  } else if (item.videoRecordingUrl && recordingsReady) {
    items.push({
      label: 'Video recording',
      value: (
        <>
          <RecordingActions
            url={item.videoRecordingUrl}
            kind="video"
            onPlay={onPlay && (() => onPlay('video'))}
            sign={signRecording}
          />
          {audioDefaultReason && (
            <Box variant="small" color="text-body-secondary">
              The Transcript tab plays the audio recording for this meeting: its video has no key frames to line it up
              with the transcript, and starts before transcription.
            </Box>
          )}
        </>
      ),
    });
  }
  if (sessions.length <= 1 && item.recordingUrl && recordingsReady) {
    items.push({
      label: 'Audio recording',
      value: (
        <RecordingActions
          url={item.recordingUrl}
          kind="audio"
          onPlay={onPlay && (() => onPlay('audio'))}
          sign={signRecording}
        />
      ),
    });
  }

  return (
    <Container header={<Header variant="h3">Meeting attributes</Header>}>
      <KeyValuePairs columns={3} items={items} />
    </Container>
  );
};

MeetingAttributes.propTypes = {
  // eslint-disable-next-line react/forbid-prop-types
  item: PropTypes.object.isRequired,
  durationMillis: PropTypes.number.isRequired,
  platform: PropTypes.string,
  onPlay: PropTypes.func,
  audioDefaultReason: PropTypes.string,
  /** The capture sessions with a recording, for a continued meeting: number, label, name and the links. */
  sessions: PropTypes.arrayOf(
    PropTypes.shape({
      number: PropTypes.number,
      label: PropTypes.string,
      name: PropTypes.string,
      recordingUrl: PropTypes.string,
      videoRecordingUrl: PropTypes.string,
    }),
  ),
  /** Gives a playable link for a stored recording link; by default, through getMeetingRecordingLinks. */
  sign: PropTypes.func,
};

export default MeetingAttributes;
