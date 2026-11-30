/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The top of the meeting page: what the meeting was, in one compact block,
 * above the tabs.
 *
 * The title is the meeting's name, without the time stamp its source appended
 * to the Meeting ID (common/meeting-header.js); the full ID is in the title's
 * tooltip, one click away on the copy button, and on the Details tab. The line
 * under it gives the status, the start time in the viewer's own time zone (the
 * UTC value in its tooltip), the length, the platform when a Virtual
 * Participant joined it, the owner, the consent setting that applied ("Consent
 * Opt-in · granted", or "Consent enforcement off"), which opens the consent
 * record, and a cost chip that opens the itemised estimate. Then the people
 * heard in it, from the transcript and the names given to its voices.
 *
 * The actions are the meeting's: Assistant, which opens and closes the
 * meeting assistant's panel (when the assistant is enabled), Share, Download
 * (MeetingDownloadMenu.jsx: the summary and transcript in each format, the
 * recordings, the screen share, the chat attachments, and everything as one
 * .zip), Diagnose (the troubleshooting
 * agent's diagnosis of this meeting, for Admins; troubleshooting/DiagnoseButton.jsx)
 * and, under the "more" menu, Copy link and Delete. Share and Delete are the
 * meeting list's own dialogs (common/meeting-controls.js), offered to the
 * meeting's owner and Admins only (`canManage`), the people the server lets
 * share or delete it; a user it is shared with gets Download and Copy link.
 *
 * On a Participant's page (`participantMode`) the header shows the meeting and
 * the Assistant button only: Share, Download, Diagnose, Delete and the cost
 * estimate are the owner's.
 */
import React, { useEffect, useState } from 'react';
import PropTypes from 'prop-types';
import {
  Alert,
  Badge,
  Box,
  Button,
  ButtonDropdown,
  Container,
  CopyToClipboard,
  Header,
  Popover,
  SpaceBetween,
  StatusIndicator,
  ToggleButton,
} from '@cloudscape-design/components';

import useCallsContext from '../../contexts/calls';
import { shareModal, deleteModal } from '../common/meeting-controls';
import { InfoLink } from '../common/info-link';
import DiagnoseButton from '../troubleshooting/DiagnoseButton';
import { formatDuration, formatMeetingStart, meetingTitle } from '../common/meeting-header';
import { consentSummary } from '../common/meeting-context';
import { CallCostBreakdown, costSummaryText } from './CallCostPanel';
import { ASSISTANT_PANEL_ID } from './MeetingAssistantPanel';
import MeetingDownloadMenu from './MeetingDownloadMenu';

// The share and delete controls as components of their own, so their state hooks
// belong to them: whether the header shows them (canManage) can change after the
// first render, and the header's own hooks must be the same on every render.
const ShareControl = (props) => shareModal(props);
const DeleteControl = (props) => deleteModal(props);

/** How many speakers are named in the header before the rest are counted. */
export const MAX_SPEAKER_CHIPS = 6;
/** How long the header says what a share did, and that the link was copied. */
export const SHARE_NOTICE_MS = 8000;
const LINK_COPIED_MS = 3000;

/** The address of a meeting's page, to paste for someone it is shared with. */
export const meetingLink = (callId, location = window.location) =>
  `${location.origin}${location.pathname}#/calls/${encodeURIComponent(callId)}`;

const Meta = ({ label, children, title = undefined }) => (
  <Box variant="span" fontSize="body-s">
    <span title={title}>
      <Box variant="span" color="text-body-secondary" fontSize="body-s">
        {`${label} `}
      </Box>
      {children}
    </span>
  </Box>
);

Meta.propTypes = {
  label: PropTypes.string.isRequired,
  children: PropTypes.node.isRequired,
  title: PropTypes.string,
};

const COST_SHAPE = PropTypes.shape({
  // eslint-disable-next-line react/forbid-prop-types
  estimate: PropTypes.object,
  loading: PropTypes.bool,
  error: PropTypes.string,
  refresh: PropTypes.func,
});

export const CostChip = ({ cost }) => {
  const text = costSummaryText(cost, { short: true });
  return (
    // Its room is kept from the first render (meeting-header-slot-cost), so the
    // first figure does not move the line or wrap it onto another.
    <span className="meeting-header-slot meeting-header-slot-cost">
      <Box variant="span" fontSize="body-s">
        <Box variant="span" color="text-body-secondary" fontSize="body-s">
          {'Est. cost '}
        </Box>
        <Popover
          header="Estimated cost"
          size="large"
          position="bottom"
          triggerType="text"
          content={
            <SpaceBetween size="s">
              <Box float="right">
                <Button iconName="refresh" variant="inline-link" loading={cost.loading} onClick={cost.refresh}>
                  Refresh
                </Button>
              </Box>
              <CallCostBreakdown estimate={cost.estimate} error={cost.error} compact />
            </SpaceBetween>
          }
        >
          <span data-testid="meeting-cost-chip">{text}</span>
        </Popover>
      </Box>
    </span>
  );
};

CostChip.propTypes = {
  cost: COST_SHAPE.isRequired,
};

const MeetingHeader = ({
  item,
  durationMillis,
  platform = '',
  speakers = [],
  cost,
  consentState = null,
  onShowConsent = undefined,
  callTranscriptPerCallId,
  keyframeCount = 0,
  chapters = [],
  whiteboards = [],
  whiteboardsWritable = true,
  getCallDetailsFromCallIds = undefined,
  setToolsOpen = undefined,
  onShowSpeakers = undefined,
  onSelectSpeaker = undefined,
  assistant = undefined,
  participantMode = false,
  signRecording = undefined,
  canManage = true,
}) => {
  // Not provided on a Participant's page.
  const { calls } = useCallsContext() || {};
  const consent = consentState?.consent || null;
  const consentInfo = consentSummary(consentState);
  const [deleteRequest, setDeleteRequest] = useState(0);
  // What the last share did, said under the header once its dialog has closed.
  const [shareNotice, setShareNotice] = useState(null);
  const [linkCopied, setLinkCopied] = useState(null);
  useEffect(() => {
    if (!shareNotice) return undefined;
    const timer = setTimeout(() => setShareNotice(null), SHARE_NOTICE_MS);
    return () => clearTimeout(timer);
  }, [shareNotice]);
  useEffect(() => {
    if (!linkCopied) return undefined;
    const timer = setTimeout(() => setLinkCopied(null), LINK_COPIED_MS);
    return () => clearTimeout(timer);
  }, [linkCopied]);
  const controls = {
    calls,
    selectedItems: [item],
    loading: false,
    getCallDetailsFromCallIds,
    onShared: (text) => setShareNotice(text || 'The meeting was shared.'),
  };
  const copyLink = async () => {
    try {
      await navigator.clipboard.writeText(meetingLink(item.callId));
      setLinkCopied({ type: 'success', text: 'Link copied' });
    } catch (error) {
      setLinkCopied({ type: 'error', text: 'The link could not be copied' });
    }
  };

  const title = meetingTitle(item.callId);
  const started = formatMeetingStart(item.initiationTimeStamp);
  const shownSpeakers = speakers.slice(0, MAX_SPEAKER_CHIPS);
  const hiddenSpeakers = speakers.length - shownSpeakers.length;

  return (
    <Container
      header={
        <Header
          variant="h2"
          info={setToolsOpen ? <InfoLink onFollow={() => setToolsOpen(true)} /> : undefined}
          actions={
            <SpaceBetween size="xs" direction="horizontal">
              {assistant && (
                <ToggleButton
                  ref={assistant.buttonRef}
                  iconName="contact"
                  pressed={assistant.open}
                  onChange={({ detail }) => assistant.onToggle(detail.pressed)}
                  ariaControls={ASSISTANT_PANEL_ID}
                >
                  {assistant.label || 'Assistant'}
                  {assistant.unread && (
                    <>
                      <span className="meeting-assistant-unread" aria-hidden="true" />
                      <span className="meeting-assistant-visually-hidden">
                        {assistant.unreadText || ', new answer'}
                      </span>
                    </>
                  )}
                </ToggleButton>
              )}
              {/* An array, not a fragment: the row spaces and wraps each of its
                  own items, and a fragment would make these one item. */}
              {!participantMode && [
                ...(canManage
                  ? [
                      // eslint-disable-next-line react/jsx-props-no-spreading -- the controls the share dialog takes
                      <ShareControl key="share" {...controls} triggerText="Share" />,
                    ]
                  : []),
                <MeetingDownloadMenu
                  key="download"
                  item={item}
                  consent={consent}
                  speakers={speakers}
                  callTranscriptPerCallId={callTranscriptPerCallId}
                  keyframeCount={keyframeCount}
                  chapters={chapters}
                  whiteboards={whiteboards}
                  whiteboardsWritable={whiteboardsWritable}
                  sign={signRecording}
                />,
                <DiagnoseButton key="diagnose" callId={item.callId} resourceLabel={title} />,
                <ButtonDropdown
                  key="more"
                  variant="icon"
                  ariaLabel="More actions"
                  items={[
                    { id: 'copy-link', text: 'Copy link to this meeting', iconName: 'copy' },
                    ...(canManage ? [{ id: 'delete', text: 'Delete meeting', iconName: 'remove' }] : []),
                  ]}
                  onItemClick={({ detail }) => {
                    if (detail.id === 'copy-link') copyLink();
                    if (detail.id === 'delete') setDeleteRequest(Date.now());
                  }}
                />,
                ...(linkCopied
                  ? [
                      <Box key="copied" nativeAttributes={{ role: 'status' }} padding={{ top: 'xxs' }}>
                        <StatusIndicator type={linkCopied.type}>{linkCopied.text}</StatusIndicator>
                      </Box>,
                    ]
                  : []),
                ...(canManage
                  ? [
                      // eslint-disable-next-line react/jsx-props-no-spreading -- the controls the delete dialog takes
                      <DeleteControl key="delete" {...controls} hideTrigger openRequest={deleteRequest} />,
                    ]
                  : []),
              ]}
            </SpaceBetween>
          }
        >
          <span title={item.callId} data-testid="meeting-title">
            {title}
          </span>{' '}
          <CopyToClipboard
            variant="icon"
            textToCopy={item.callId}
            copyButtonAriaLabel="Copy the Meeting ID"
            copySuccessText="Meeting ID copied"
            copyErrorText="The Meeting ID could not be copied"
          />
        </Header>
      }
    >
      <SpaceBetween size="s">
        {shareNotice && (
          <Alert type="success" dismissible onDismiss={() => setShareNotice(null)} data-testid="meeting-share-notice">
            {shareNotice}
          </Alert>
        )}
        <SpaceBetween size="l" direction="horizontal" alignItems="center">
          <StatusIndicator type={item.recordingStatusIcon}>{item.recordingStatusLabel}</StatusIndicator>
          {started && (
            <Meta label="Started" title={`${item.initiationTimeStamp} (UTC)`}>
              <span data-testid="meeting-start">{started}</span>
            </Meta>
          )}
          <Meta label="Duration">
            <span data-testid="meeting-duration">{formatDuration(durationMillis)}</span>
          </Meta>
          {platform && (
            <Meta label="Platform">
              <span>{platform}</span>
            </Meta>
          )}
          {item.owner && (
            <Meta label="Owner">
              <span>{item.owner}</span>
            </Meta>
          )}
          {!consentInfo.known && consentState?.loading && (
            // The consent setting's room while it is read, so its arrival does
            // not push the cost onto a line of its own.
            <span className="meeting-header-slot meeting-header-slot-consent" aria-hidden="true" />
          )}
          {consentInfo.known && (
            // The consent setting that applied, and where the meeting stands
            // with it; it opens the consent record on the Details tab.
            <span className="meeting-header-slot meeting-header-slot-consent">
              <Box variant="span" fontSize="body-s" data-testid="meeting-consent-indicator">
                {consentInfo.enforced && (
                  <Box variant="span" color="text-body-secondary" fontSize="body-s">
                    {'Consent '}
                  </Box>
                )}
                {onShowConsent ? (
                  <Button
                    variant="inline-link"
                    onClick={onShowConsent}
                    ariaLabel={
                      consentInfo.enforced
                        ? `Consent: ${consentInfo.text}. Show the consent record`
                        : 'Consent enforcement off. Show the consent setting'
                    }
                  >
                    {consentInfo.text}
                  </Button>
                ) : (
                  consentInfo.text
                )}
              </Box>
            </span>
          )}
          {!participantMode && <CostChip cost={cost} />}
        </SpaceBetween>
        {shownSpeakers.length > 0 && (
          <SpaceBetween size="xxs" direction="horizontal" alignItems="center">
            <Box variant="span" color="text-body-secondary" fontSize="body-s">
              Speakers
            </Box>
            {shownSpeakers.map((speaker) =>
              // A speaker's chip opens that speaker in the Speakers panel on
              // the Details tab, where its voices are named.
              onSelectSpeaker ? (
                <button
                  key={speaker.key}
                  type="button"
                  className="meeting-speaker-chip"
                  aria-label={`${speaker.label}: show in the Speakers panel`}
                  title="Show in the Speakers panel"
                  onClick={() => onSelectSpeaker(speaker.key)}
                >
                  <Badge color="grey">{speaker.label}</Badge>
                </button>
              ) : (
                <Badge key={speaker.key} color="grey">
                  {speaker.label}
                </Badge>
              ),
            )}
            {hiddenSpeakers > 0 && (
              <Box variant="span" color="text-body-secondary" fontSize="body-s">
                {`+${hiddenSpeakers} more`}
              </Box>
            )}
            {onShowSpeakers && (
              <Button variant="inline-link" onClick={onShowSpeakers}>
                Name speakers
              </Button>
            )}
          </SpaceBetween>
        )}
      </SpaceBetween>
    </Container>
  );
};

MeetingHeader.propTypes = {
  // eslint-disable-next-line react/forbid-prop-types
  item: PropTypes.object.isRequired,
  durationMillis: PropTypes.number.isRequired,
  platform: PropTypes.string,
  /** One per name the transcript shows (headerSpeakers): `key` is the voice the Speakers panel opens at. */
  speakers: PropTypes.arrayOf(PropTypes.shape({ key: PropTypes.string, label: PropTypes.string })),
  cost: COST_SHAPE.isRequired,
  // What useMeetingConsent returns: the consent record, for the header's
  // indicator and the summary downloads.
  // eslint-disable-next-line react/forbid-prop-types
  consentState: PropTypes.object,
  onShowConsent: PropTypes.func,
  // eslint-disable-next-line react/forbid-prop-types
  callTranscriptPerCallId: PropTypes.object.isRequired,
  /** How many key frames the meeting has, for the Screen share downloads. */
  keyframeCount: PropTypes.number,
  /** The meeting's chapters, which label the slide deck. */
  // eslint-disable-next-line react/forbid-prop-types
  chapters: PropTypes.array,
  /** The meeting's whiteboards, for Whiteboards (PDF) and the meeting pack; none on a Participant's page. */
  // eslint-disable-next-line react/forbid-prop-types
  whiteboards: PropTypes.array,
  /** False once the transcript, and the whiteboards with it, has been deleted. */
  whiteboardsWritable: PropTypes.bool,
  /** Gives a playable link for a stored recording link (common/recording-links.js). */
  signRecording: PropTypes.func,
  getCallDetailsFromCallIds: PropTypes.func,
  setToolsOpen: PropTypes.func,
  onShowSpeakers: PropTypes.func,
  /** Opens one speaker in the Speakers panel, by its `key`; the chips are plain badges without it. */
  onSelectSpeaker: PropTypes.func,
  /** The Assistant button: absent when the meeting assistant is not enabled. */
  assistant: PropTypes.shape({
    open: PropTypes.bool.isRequired,
    unread: PropTypes.bool,
    // What the button is called ("Live panel" for the people running the meeting) and what its mark says.
    label: PropTypes.string,
    unreadText: PropTypes.string,
    onToggle: PropTypes.func.isRequired,
    // eslint-disable-next-line react/forbid-prop-types
    buttonRef: PropTypes.object,
  }),
  /** A Participant's page: the meeting and the Assistant button, without the owner's actions. */
  participantMode: PropTypes.bool,
  /** The meeting's owner or an Admin: Share and Delete meeting are offered. */
  canManage: PropTypes.bool,
};

export default MeetingHeader;
