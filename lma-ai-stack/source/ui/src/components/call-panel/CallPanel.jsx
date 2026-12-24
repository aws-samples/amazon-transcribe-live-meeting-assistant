/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { ConsoleLogger } from 'aws-amplify/utils';
import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  Alert,
  Badge,
  Box,
  Button,
  ColumnLayout,
  Container,
  FormField,
  Grid,
  Header,
  Input,
  Link,
  Modal,
  Multiselect,
  Popover,
  SegmentedControl,
  Select,
  SpaceBetween,
  StatusIndicator,
  Tabs,
  TextContent,
  Textarea,
  Toggle,
} from '@cloudscape-design/components';
import ReactMarkdown from 'react-markdown';
import { TranslateClient } from '@aws-sdk/client-translate';
import { generateClient } from '../../api/client-shim';
import markdownRehypePlugins from '../common/markdown-plugins';
import { getMarkdownSummary, getSummarySection, orderSummarySections, summarySections } from '../common/summary';
import {
  SOURCE_MANUAL,
  STATUS_IDLE,
  SUMMARY_EMPTY_TEXT,
  SUMMARY_IN_PROGRESS_TEXT,
  SUMMARY_OVERDUE_TEXT,
  isHandEdited,
  isRegenerating,
  isSummaryEmpty,
  isSummaryInProgress,
  isSummaryOverdue,
  msUntilSummaryOverdue,
  parseSummaryState,
  regenerationFailure,
} from '../common/summary-state';
import { COMPREHEND_PII_TYPES, LANGUAGE_CODES } from '../common/constants';
import {
  buildSpeakerRoster,
  headerSpeakers,
  identityKeyFor,
  parseSpeakerIdentities,
  resolveSpeaker,
  serializeSpeakerIdentities,
  speakerDisplayRows,
  speakerGroups,
  withSpeakerName,
} from '../common/speaker-identities';
import { speakerChipLayout, withSpeakerMode } from '../common/speaker-modes';
import SpeakerIdentitiesPanel from './SpeakerIdentitiesPanel';
import SpeakerAssignmentModal from './SpeakerAssignmentModal';
import TranscriptSpeakerChips from './TranscriptSpeakerChips';
import AgendaPanel from './AgendaPanel';
import ChecklistPanel from './ChecklistPanel';
import LivePreparationStrip, {
  agendaStripPart,
  checklistStripPart,
  LIVE_PREPARATION_OPEN_KEY,
} from './LivePreparationStrip';
import LiveGuidancePanel from './LiveGuidancePanel';
import MeetingPlaybookPanel, { useMeetingPlaybook } from '../meeting-playbooks/MeetingPlaybookPanel';
import { meetingPlaybook, quickActions } from '../meeting-playbooks/playbook-model';
import GuidanceFeed from '../live-panel/GuidanceFeed';
import LiveStatusLine, { statusParts } from '../live-panel/LiveStatusLine';
import LiveTabLabel from '../live-panel/LiveTabLabel';
import {
  FROM_STATUS,
  GuidanceStatusControl,
  PlaybookStatusControl,
  WhiteboardsStatusControl,
} from '../live-panel/StatusControls';
import '../live-panel/LivePanel.css';
import './LiveLayout.css';
import useJustChanged from '../../hooks/use-just-changed';
import useLivePanelLayout from '../../hooks/use-live-panel-layout';
import useGuidanceStatus from '../../hooks/use-guidance-status';
import useMeetingNotifications from '../../hooks/use-meeting-notifications';
import useMeetingNotificationsContext from '../../contexts/meeting-notifications';
import { drawerView, livePanelView } from '../meeting-notifications/notification-views';
import WhiteboardsTab, { useMeetingWhiteboards } from '../meeting-whiteboards';
import PinToWhiteboardModal from '../meeting-whiteboards/PinToWhiteboardModal';
import { PINNED_ANSWERS } from '../meeting-whiteboards/pin-to-whiteboard';
import { ASSISTANT_UPDATED_BY } from '../meeting-whiteboards/whiteboard-model';
import {
  ADD_TO_WHITEBOARD,
  ASK_ASSISTANT,
  OPEN_WHITEBOARD,
  requestMeetingAction,
  useMeetingActions,
} from '../common/meeting-actions';
import MeetingContextPanel from './MeetingContextPanel';
import MeetingLabels from './MeetingLabels';
import MeetingParticipants from './MeetingParticipants';
import { participantListRequests } from './participant-list-requests';
import ConsentPanel from './ConsentPanel';
import ConsentPauseAlert from './ConsentPauseAlert';
import TranscriptionPauseAlert from './TranscriptionPauseAlert';
import TranscriptionFailureAlert from './TranscriptionFailureAlert';
import MeetingNotificationsInline from '../meeting-notifications/MeetingNotificationsInline';
import CaptureContextPanel, { CONSENT_SETTING_ID } from './CaptureContextPanel';
import { consentEnforced, hasRecordings } from '../common/meeting-context';
import { meetingRecordingLinks } from '../common/recording-links';
import TranscriptDeletionNotice from './TranscriptDeletionNotice';
import RecordingDeletionNotice from './RecordingDeletionNotice';
import useMeetingConsent from '../../hooks/use-meeting-consent';
import CallCostPanel, { costSummaryText } from './CallCostPanel';
import MeetingHeader from './MeetingHeader';
import MeetingAttributes from './MeetingAttributes';
import MeetingAssistantPanel from './MeetingAssistantPanel';
import { chatConversationKey } from '../common/chat-conversation';
import { isAssistantShortcut } from './assistant-shortcut';
import useAssistantPanel from '../../hooks/use-assistant-panel';
import { NodeSlot, useDetachedNode } from './NodeSlot';
import { TAB_DETAILS, TAB_LIVE, TAB_SCREEN_SHARE, TAB_SUMMARY, TAB_TRANSCRIPT } from './meeting-tabs';
import SummarySections from './SummarySections';
import useMeetingTab from '../../hooks/use-meeting-tab';
import useRememberedChoice from '../../hooks/use-remembered-choice';
import useTranscriptTranslation from '../../hooks/use-transcript-translation';
import useCallCost from '../../hooks/use-call-cost';

import VideoTimeline from '../video-timeline';
import MeetingChapters from '../meeting-chapters/MeetingChapters';
import { chaptersFromSummary } from '../common/chapters';
import { agendaCoverageStatuses, parseAgendaItems } from '../common/agenda';
import { formatDurationClock, meetingDurationMillis, platformLabel } from '../common/meeting-header';
import { frameIdSeconds, scrollTranscriptToTime } from '../common/video-keyframes';
import {
  SEEK_STEP_SECONDS,
  VIDEO_FALLBACK_NOTICE,
  chooseMeetingMedia,
  defaultMediaPreference,
  currentSegmentId,
  nextSession,
  playbackSessions,
  playerShortcut,
  recordingSecondsForFrame,
  sameAnchors,
  sessionAnchors,
  sessionAtTranscript,
  sessionClock,
  sessionLabel,
  toRecordingSeconds,
  toTranscriptSeconds,
  withinSession,
} from '../meeting-player/playback-sync';
import { usePlaybackSelector, usePlaybackStore } from '../meeting-player/playback-store';
import MeetingPlayer from '../meeting-player';
import {
  passesTranscriptFilter,
  rehypeMarkMatches,
  speakerFilterOptions,
  stepMatch,
  TRANSCRIPT_VIEW_OPTIONS,
  TRANSCRIPT_VIEWS,
  textMatches,
} from '../common/transcript-search';
import useSettingsContext from '../../contexts/settings';

import { DONE_STATUS, IN_PROGRESS_STATUS } from '../common/get-recording-status';
import { InfoLink } from '../common/info-link';
import { getWeightedSentimentLabel } from '../common/sentiment';

import { SentimentFluctuationChart, SentimentPerQuarterChart } from './sentiment-charts';

import './CallPanel.css';
import { SentimentTrendIcon } from '../sentiment-trend-icon/SentimentTrendIcon';
import { SentimentIcon } from '../sentiment-icon/SentimentIcon';
import useAppContext from '../../contexts/app';
import useUserGroups from '../../hooks/use-user-groups';
import awsExports from '../../aws-exports';
import useCallsContext from '../../contexts/calls';
import VNCViewer from '../virtual-participant-layout/VNCViewer';
import { listVirtualParticipants, onUpdateVirtualParticipant } from '../../graphql/queries/virtualParticipantQueries';
import { mergeMeetingVpUpdate } from '../virtual-participant-layout/vp-details';
import useChatKeyframeLinks from '../../hooks/use-chat-keyframe-links';
import { isSharedWith } from '../common/shared-with';
import useStrandsChatBridge from '../../hooks/use-strands-chat-bridge';
import { isChatChannel, isSpeechChannel } from '../common/channels';
import { meetingLanguages, segmentLanguageMark } from '../common/detected-languages';
import ChatSegment from '../chat-segment/ChatSegment';
import { ChatAttachmentsContext } from '../chat-segment/ChatAttachments';
import useChatAttachments, { ATTACHMENT_NOTE } from '../../hooks/use-chat-attachments';
import useSummaryProfiles from '../../hooks/use-summary-profiles';
import ActionItemsTable from './ActionItemsTable';
import { participantConsentState } from '../participant-meetings/participant-meeting';
import { RegenerateDialog, SummaryProfileSetting } from './SummaryProfileControls';
import runtimeEnv from '../../runtime-env';

const client = generateClient();
const logger = new ConsoleLogger('CallPanel');

// comprehend PII types
const piiTypesSplitRegEx = new RegExp(`\\[(${COMPREHEND_PII_TYPES.join('|')})\\]`);

const PAUSE_TO_MERGE_IN_SECONDS = 1;

/**
 * The transcript's height before it has been measured (useFillWindowHeight):
 * about the viewport less the page chrome above it, and never less than a
 * readable box. The transcript keeps its own scroll, rather than using the
 * page's, because following a live meeting means holding the newest line in
 * view while the reader can still scroll back, and that is a property of one
 * scrolling box.
 */
const TRANSCRIPT_HEIGHT = 'max(360px, calc(100vh - 420px))';
/**
 * The transcript's box reaches down to the foot of the window from where it
 * starts on the page, so its newest lines (at the foot of the box while the
 * meeting is live) are in view without scrolling the page, on a laptop as on a
 * large screen; never shorter than this. TRANSCRIPT_HEIGHT is its height until
 * it has been measured.
 */
export const MIN_TRANSCRIPT_HEIGHT_PX = 200;
const TRANSCRIPT_BOTTOM_GAP_PX = 16;

/** The height that takes a box from where it starts on the page to the foot of the window. */
export const fillWindowHeight = (pageTop, windowHeight) =>
  Math.max(MIN_TRANSCRIPT_HEIGHT_PX, Math.round(windowHeight - pageTop - TRANSCRIPT_BOTTOM_GAP_PX));

/** fillWindowHeight for a shown element, measured again as the page and the window change size. */
const useFillWindowHeight = (ref, active) => {
  const [height, setHeight] = useState(null);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!active || !element || typeof window === 'undefined') return undefined;
    const measure = () => {
      const box = element.getBoundingClientRect();
      // A hidden tab has no layout to measure.
      if (!box.width) return;
      setHeight(fillWindowHeight(box.top + window.scrollY, window.innerHeight));
    };
    measure();
    window.addEventListener('resize', measure);
    // What lies above it changing size (the header's speakers arriving, the
    // agenda opening) moves it, and the page's height changes with it.
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(document.body);
    return () => {
      window.removeEventListener('resize', measure);
      observer?.disconnect();
    };
  }, [active]);
  return height;
};

/** Below this width of the page, the assistant panel lies over the tabs instead of beside them. */
export const ASSISTANT_OVERLAY_BELOW_PX = 900;
/** The assistant panel's least height, and its distance from the top navigation and the window's foot. */
const ASSISTANT_MIN_HEIGHT_PX = 420;
const ASSISTANT_GAP_PX = 12;
/** The class that keeps the row of tabs below the top navigation while the panel lies over the tabs. */
export const STICKY_TABS_CLASS = 'meeting-tabs-sticky';

/**
 * The row of tabs (Cloudscape's tab header, which holds the tab list and its
 * scroll buttons) made sticky while the panel lies over the tabs, and plain
 * otherwise. Returns the row while it is sticky, else null.
 */
export const stickyTabRow = (tabList, overlays) => {
  if (!tabList) return null;
  // Cloudscape's own class for the row; should it change, the tab list's parent
  // (the list alone, without its scroll buttons) is made sticky instead.
  const row = tabList.closest('[class*="awsui_tabs-header_"]') || tabList.parentElement || tabList;
  row.classList.toggle(STICKY_TABS_CLASS, Boolean(overlays));
  return overlays ? row : null;
};

/**
 * The bottom of the row of tabs where the page lays it out, in window
 * coordinates: while the row is sticky (`tabRow`), the top of its container,
 * which scrolls with the page, plus the row's height, rather than where the row
 * is stuck; otherwise the tab list's own bottom.
 */
export const tabRowBottom = (tabList, tabRow, rowHeight) => {
  const container = tabRow?.parentElement;
  if (container) return container.getBoundingClientRect().top + rowHeight;
  return tabList.getBoundingClientRect().bottom;
};
/** How long the status line's notice of a playbook applied from it stays: a full apply, and a partial one. */
export const STATUS_NOTICE_MS = 4000;
export const STATUS_NOTICE_WARNING_MS = 10000;
/** How often the cost estimate is read again while the Live panel shows a meeting in progress. */
const COST_REFRESH_MS = 120000;
/** What the Live panel's status line leads to: the Live tab's sections, and the cost on the Details tab. */
export const PLAYBOOK_SETTING_ID = 'meeting-playbook-setting';
export const GUIDANCE_SETTING_ID = 'live-guidance-setting';
export const WHITEBOARDS_SECTION_ID = 'meeting-whiteboards-section';
export const COST_PANEL_ID = 'meeting-cost-estimate';

/* eslint-disable react/prop-types, react/destructuring-assignment */
/**
 * How long the local "starting" state bridges the gap to the backend's own mark.
 *
 * Pressing Regenerate returns before the run finishes -- summarising calls a
 * model once per prompt template and outlives a GraphQL request -- so progress
 * after that point is read from the meeting's stored summary state, which
 * arrives through onUpdateCall. This covers only the second or two before that
 * mark lands, and is a safety net for the case where it never does.
 */
const REGENERATE_HANDOVER_MS = 30000;

// Where the consent record is on the Details tab, for the links that open it.
const CONSENT_RECORD_ID = 'meeting-consent-record';

// The chat frame's key frames on a Participant's page: none are read, as the
// key frames are the owner's (see participantMode on CallPanel).
const NO_KEYFRAMES = async () => ({});

// Where the Summary tab's other sections are, for the links above the summary.
export const SUMMARY_TAB_SECTION_IDS = {
  agenda: 'summary-tab-agenda',
  chapters: 'summary-tab-chapters',
  meetingContext: 'summary-tab-meeting-context',
  checklist: 'summary-tab-checklist',
  sentiment: 'summary-tab-sentiment',
};
const NO_PAGE_LINKS = [];

const EDIT_AFTER_MEETING_REASON =
  'Available once the meeting has ended, so the end-of-meeting summary cannot replace your text.';

const GENERATING_REASON = 'Available once the summary being generated for this meeting has arrived.';

/**
 * The summary's text, or -- when it has none to show yet -- what is happening
 * instead: the end-of-meeting summary on its way, a run that failed or is
 * overdue (with the way out, when the viewer can take it), or "Not available".
 */
const SummaryBody = ({
  callId,
  sections,
  keyframes,
  onKeyframeSelect,
  generating,
  overdue,
  failed,
  empty,
  canRegenerate,
  pageLinks,
}) => {
  if (!sections.length && generating) {
    return (
      <Box nativeAttributes={{ role: 'status', 'aria-live': 'polite' }}>
        <StatusIndicator type="loading">{SUMMARY_IN_PROGRESS_TEXT}</StatusIndicator>
        <Box color="text-body-secondary" padding={{ top: 'xs' }}>
          The meeting has ended and its summary is being written. It appears here when it is ready.
        </Box>
      </Box>
    );
  }
  // A statement about the meeting, not an error: nothing was said, typed or
  // shown, so there is nothing to retry.
  if (!sections.length && empty) {
    return <Box color="text-body-secondary">{SUMMARY_EMPTY_TEXT}</Box>;
  }
  if (!sections.length && (failed || overdue)) {
    return (
      <Box color="text-body-secondary">
        {failed ? 'No summary is available for this meeting.' : SUMMARY_OVERDUE_TEXT}
        {canRegenerate && ' Use Regenerate to try again.'}
      </Box>
    );
  }
  return (
    <SummarySections
      callId={callId}
      sections={sections}
      keyframes={keyframes}
      onKeyframeSelect={onKeyframeSelect}
      pageLinks={pageLinks}
    />
  );
};

// Exported for its own tests: regenerating is an asynchronous run whose
// progress and failure are read back from the meeting rather than from the
// mutation's answer, and that handover is worth driving directly.
// eslint-disable-next-line arrow-body-style
export const CallSummary = ({
  item,
  onSave,
  onRegenerate,
  readOnly,
  omitSections = [],
  keyframes = 'image',
  onKeyframeSelect = undefined,
  summaryProfiles = undefined,
  onSummaryProfileChange = undefined,
  // The Summary tab's sections below the summary, linked from the line above
  // the summary's own (see SummarySections).
  pageLinks = NO_PAGE_LINKS,
}) => {
  const summaryState = useMemo(() => parseSummaryState(item.callSummaryState), [item.callSummaryState]);
  // With a profile to choose, Regenerate asks which one to write the summary with.
  const [choosingProfile, setChoosingProfile] = useState(false);
  const profileChoice = (summaryProfiles || []).length > 1;
  // Local, and deliberately not the only source of progress: a second browser
  // tab, or another user, learns that a run is going from the stored state.
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState(null);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState('');
  const [saving, setSaving] = useState(false);
  const [confirmReplace, setConfirmReplace] = useState(false);

  // Re-rendered once when an end-of-meeting summary in progress becomes
  // overdue, so the fallback below appears without anything else having to
  // change on the meeting.
  const [, setOverdueTick] = useState(0);
  useEffect(() => {
    const wait = msUntilSummaryOverdue(summaryState);
    if (wait === null) {
      return undefined;
    }
    const timer = setTimeout(() => setOverdueTick((n) => n + 1), wait + 100);
    return () => clearTimeout(timer);
  }, [summaryState]);

  const regenerating = starting || isRegenerating(summaryState);
  // The end-of-meeting summary, queued when the meeting ended and not yet
  // written. A press of Regenerate in this tab takes over from it.
  const generating = !starting && isSummaryInProgress(summaryState);
  const overdue = !starting && isSummaryOverdue(summaryState);
  const failure = startError || regenerationFailure(summaryState);
  // The last run found no transcript to summarise.
  const empty = !starting && !failure && isSummaryEmpty(summaryState);
  const handEdited = isHandEdited(summaryState);
  // Editing waits until the meeting has ended, and then until its
  // end-of-meeting summary has been written. That write replaces the text
  // without asking -- so an edit made before it lands would be discarded with
  // none of the confirmation an edit is promised. The pipeline marks the
  // summary as in progress in the same write that sets `ENDED`, and marks it
  // generated when the summary lands, so both waits are read from the state.
  //
  // Regenerate stays available during a meeting, which is one of the documented
  // reasons to press it: a meeting summarised while it was still going has
  // since continued. A run that is still going when the meeting ends is
  // discarded by the regenerator rather than written, because the pipeline's
  // summary covers more of the transcript than that run saw.
  const meetingInProgress = item.recordingStatusLabel === IN_PROGRESS_STATUS;

  // Hand over from the local flag to the stored state as soon as anything about
  // the summary changes -- which the backend's "running" mark is. Keyed on the
  // raw strings so a re-render with an identical summary does not reset it.
  const fingerprint = `${item.callSummaryText ?? ''}|${item.callSummaryState ?? ''}`;
  const fingerprintAtStart = useRef(null);
  useEffect(() => {
    if (!starting) {
      return undefined;
    }
    if (fingerprintAtStart.current !== null && fingerprint !== fingerprintAtStart.current) {
      setStarting(false);
      return undefined;
    }
    const timer = setTimeout(() => setStarting(false), REGENERATE_HANDOVER_MS);
    return () => clearTimeout(timer);
  }, [starting, fingerprint]);

  // A refusal belongs to the press that produced it and does not outlive the
  // summary it was refused for. The common refusal is "a run is already going",
  // raised against a run in another tab; it is hidden while that run is in
  // flight and would otherwise come back beside the result when the run landed
  // and the spinner stopped covering it.
  useEffect(() => {
    setStartError(null);
  }, [fingerprint]);

  const startRegeneration = async (summaryProfile = undefined) => {
    setConfirmReplace(false);
    setChoosingProfile(false);
    setStartError(null);
    fingerprintAtStart.current = fingerprint;
    setStarting(true);
    const result = summaryProfile ? await onRegenerate(summaryProfile) : await onRegenerate();
    if (!result?.Success) {
      // Said out loud rather than left as a stopped spinner: the commonest
      // refusals are "a run is already going" and "not permitted", and neither
      // is something the user can work out from the button going quiet.
      setStartError(result?.Message || 'could not regenerate the summary');
      setStarting(false);
    }
  };

  const handleRegenerateClick = () => {
    // A profile to choose is asked for in one dialog, which also warns about a
    // hand-edited summary.
    if (profileChoice) {
      setChoosingProfile(true);
      return;
    }
    // A hand-written summary is somebody's own work, and regenerating discards
    // it, so that case asks first. A generated one has nothing to lose.
    if (handEdited) {
      setConfirmReplace(true);
      return;
    }
    startRegeneration();
  };

  const beginEditing = () => {
    // Seeded with the text as rendered, not the raw stored value: a summary
    // produced from several prompt templates is stored as a JSON object, and
    // asking somebody to edit JSON to fix a sentence would be absurd. Saving
    // therefore turns a structured summary into the plain markdown document it
    // was being read as, which is what a hand-written summary is.
    setDraft(getMarkdownSummary(item.callSummaryText));
    setStartError(null);
    setEditing(true);
  };

  const saveEdit = async () => {
    setSaving(true);
    try {
      const saved = await onSave(draft);
      if (saved) {
        setEditing(false);
      }
    } finally {
      setSaving(false);
    }
  };

  // The meeting page shows some sections in their own place -- the chapters as
  // a list, the agenda coverage under the agenda -- and leaves them out here.
  // The rest are in the reading order every download uses
  // (orderSummarySections). The downloads, which hold every section, are in
  // the page header's Download menu.
  const omitKey = omitSections.join('|');
  const sections = useMemo(
    () => orderSummarySections(summarySections(item.callSummaryText, omitSections)),
    [item.callSummaryText, omitKey],
  );

  return (
    <Container
      header={
        <Header
          variant="h4"
          actions={
            <SpaceBetween size="xxs" direction="horizontal" alignItems="center">
              {regenerating && <StatusIndicator type="loading">Regenerating</StatusIndicator>}
              {/* In the header only beside text already shown (a summary made
                  while the meeting ran); otherwise the body says it. */}
              {generating && sections.length > 0 && (
                <StatusIndicator type="loading">{SUMMARY_IN_PROGRESS_TEXT}</StatusIndicator>
              )}
              {/* In the header only beside text already shown (a summary
                  kept from before); otherwise the body says it. */}
              {!regenerating && empty && sections.length > 0 && (
                <StatusIndicator type="info">{SUMMARY_EMPTY_TEXT}</StatusIndicator>
              )}
              {!regenerating && overdue && !failure && (
                <StatusIndicator type="warning">{SUMMARY_OVERDUE_TEXT}</StatusIndicator>
              )}
              {!regenerating && failure && (
                // Announced, because the outcome of pressing Regenerate -- and
                // especially a refusal -- is the whole feedback for that action.
                // Through nativeAttributes: Cloudscape's Box accepts neither
                // `role` nor `ariaLive` as a prop.
                <Box nativeAttributes={{ role: 'status', 'aria-live': 'polite' }}>
                  <StatusIndicator type="error">{failure}</StatusIndicator>
                </Box>
              )}
              {/* Shown beside a failure, not instead of it: whose words the
                  stored summary is does not depend on how the last run went,
                  and a failed regeneration is exactly when it matters that the
                  text on screen is somebody's own. */}
              {!regenerating && handEdited && !editing && <Badge color="blue">Edited</Badge>}
              {editing ? (
                <SpaceBetween size="xxs" direction="horizontal">
                  <Button onClick={() => setEditing(false)} disabled={saving}>
                    Cancel
                  </Button>
                  {/* A blank summary would store as an empty string, which
                      leaves nothing to read and disables Edit, so the only way
                      back would be Regenerate. */}
                  <Button variant="primary" onClick={saveEdit} loading={saving} disabled={!draft.trim()}>
                    Save summary
                  </Button>
                </SpaceBetween>
              ) : (
                <SpaceBetween size="xxs" direction="horizontal">
                  {onRegenerate && (
                    <Button
                      iconName="refresh"
                      loading={regenerating}
                      disabled={readOnly || saving || generating}
                      disabledReason={generating && !readOnly ? GENERATING_REASON : undefined}
                      onClick={handleRegenerateClick}
                    >
                      Regenerate
                    </Button>
                  )}
                  {onSave && (
                    <Button
                      iconName="edit"
                      disabled={readOnly || regenerating || generating || meetingInProgress || !item.callSummaryText}
                      disabledReason={meetingInProgress && !readOnly ? EDIT_AFTER_MEETING_REASON : undefined}
                      onClick={beginEditing}
                    >
                      Edit
                    </Button>
                  )}
                </SpaceBetween>
              )}
            </SpaceBetween>
          }
          description={
            summaryProfiles ? (
              <SummaryProfileSetting
                value={item.summaryProfile}
                profiles={summaryProfiles}
                onChange={onSummaryProfileChange}
                readOnly={readOnly}
              />
            ) : undefined
          }
        >
          Meeting Summary
        </Header>
      }
    >
      {choosingProfile && (
        <RegenerateDialog
          profiles={summaryProfiles}
          initial={item.summaryProfile || 'default'}
          handEdited={handEdited}
          onCancel={() => setChoosingProfile(false)}
          onConfirm={(profile) => startRegeneration(profile)}
        />
      )}
      {/* Mounted only while it is wanted: Cloudscape renders a Modal's footer
          even when it is not visible, so a permanently mounted one leaves a
          second "Regenerate" button in the page for a click to land on. */}
      {confirmReplace && (
        <Modal
          visible
          onDismiss={() => setConfirmReplace(false)}
          header="Replace the edited summary?"
          footer={
            <Box float="right">
              <SpaceBetween size="xs" direction="horizontal">
                <Button onClick={() => setConfirmReplace(false)}>Cancel</Button>
                <Button variant="primary" onClick={startRegeneration}>
                  Regenerate
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          This summary was edited by hand. Regenerating replaces it with a newly generated one, and the edited text
          cannot be recovered.
        </Modal>
      )}
      {editing ? (
        <FormField
          label="Meeting summary"
          description="Markdown. Saving replaces the summary everywhere it is read, the download included."
          stretch
        >
          <Textarea
            value={draft}
            onChange={({ detail }) => setDraft(detail.value)}
            rows={16}
            disabled={saving}
            ariaLabel="Meeting summary text"
          />
        </FormField>
      ) : (
        <SummaryBody
          callId={item.callId}
          sections={sections}
          keyframes={keyframes}
          onKeyframeSelect={onKeyframeSelect}
          generating={generating}
          overdue={overdue && !regenerating}
          failed={Boolean(failure) && !regenerating}
          empty={empty && !regenerating}
          canRegenerate={Boolean(onRegenerate) && !readOnly}
          pageLinks={pageLinks}
        />
      )}
      {!editing && <ActionItemsTable items={item.actionItems} />}
      {!editing && !regenerating && summaryState.actionItems === 'failed' && (
        <Box variant="small" color="text-status-warning">
          The action items could not be listed for this summary. Regenerate tries again.
        </Box>
      )}
    </Container>
  );
};

const getSentimentImage = (segment, enableSentimentAnalysis) => {
  const { sentiment, sentimentScore, sentimentWeighted } = segment;
  if (!sentiment || !enableSentimentAnalysis) {
    // returns an empty div to maintain spacing
    return <div className="sentiment-image" />;
  }
  const weightedSentimentLabel = getWeightedSentimentLabel(sentimentWeighted);
  return (
    <Popover
      dismissAriaLabel="Close"
      header="Sentiment"
      size="medium"
      triggerType="custom"
      content={
        <SpaceBetween size="s">
          <div>
            <Box margin={{ bottom: 'xxxs' }} color="text-label">
              Sentiment
            </Box>
            <div>{sentiment}</div>
          </div>
          <div>
            <Box margin={{ bottom: 'xxxs' }} color="text-label">
              Sentiment Scores
            </Box>
            <div>{JSON.stringify(sentimentScore)}</div>
          </div>
          <div>
            <Box margin={{ bottom: 'xxxs' }} color="text-label">
              Weighted Sentiment
            </Box>
            <div>{sentimentWeighted}</div>
          </div>
        </SpaceBetween>
      }
    >
      <div className="sentiment-image-popover">
        <SentimentIcon sentiment={weightedSentimentLabel} />
      </div>
    </Popover>
  );
};

const getTimestampFromSeconds = (secs) => {
  if (!secs || Number.isNaN(secs)) {
    return '00:00.0';
  }
  // ISO string is YYYY-MM-DDTHH:MM:SS.sssZ. The previous code took substr(14, 7)
  // = "MM:SS.s", which silently DROPPED the hours field — so a segment at
  // 1h48m rendered as "48:00.0". Include the hours component once the offset
  // reaches an hour (e.g. "1:48:00") and keep the compact "MM:SS.s" form below.
  const iso = new Date(secs * 1000).toISOString();
  if (secs >= 3600) {
    const hours = Math.floor(secs / 3600);
    return `${hours}:${iso.substr(14, 5)}`; // H:MM:SS
  }
  return iso.substr(14, 7); // MM:SS.s
};

// The translation of a segment's text, once it has one; '' until then.
const translationOf = ({ segmentId, targetLanguage, translateOn }, translateCache) => {
  if (!translateOn || !targetLanguage) return '';
  return translateCache?.[segmentId.concat('-', targetLanguage)]?.translated ?? '';
};

const TranscriptContent = ({ segment, translation = '', query = '' }) => {
  const { transcript, segmentId, channel } = segment;
  // The search's words marked in the segment's own text (not its translation).
  const transcriptPlugins = useMemo(
    () => (query ? [...markdownRehypePlugins, rehypeMarkMatches(query)] : markdownRehypePlugins),
    [query],
  );

  const result = translation;

  const transcriptPiiSplit = transcript.split(piiTypesSplitRegEx);

  const transcriptComponents = transcriptPiiSplit.map((t, i) => {
    if (COMPREHEND_PII_TYPES.includes(t)) {
      // eslint-disable-next-line react/no-array-index-key
      return <Badge key={`${segmentId}-pii-${i}`} color="red">{`${t}`}</Badge>;
    }

    let className = '';
    const text = t;
    const translatedText = result;

    switch (channel) {
      case 'AGENT_ASSISTANT':
      case 'MEETING_ASSISTANT':
        className = 'transcript-segment-agent-assist';
        break;
      case 'LOCAL':
      case 'REMOTE':
        break;
      default:
        break;
    }

    return (
      // prettier-ignore
      // eslint-disable-next-line react/no-array-index-key
      <TextContent key={`${segmentId}-text-${i}`} color="red" className={className}>
        <ReactMarkdown rehypePlugins={transcriptPlugins}>{text.trim()}</ReactMarkdown>
        {/* react-markdown 9 and later take no className: wrapped, so the translation keeps its colour. */}
        <div className="translated-text">
          <ReactMarkdown rehypePlugins={markdownRehypePlugins}>{translatedText.trim()}</ReactMarkdown>
        </div>
      </TextContent>
    );
  });

  return (
    <SpaceBetween direction="horizontal" size="xxs">
      {transcriptComponents}
    </SpaceBetween>
  );
};

/**
 * Rename the voice behind one segment, from the segment itself.
 *
 * Correcting a name where you are reading it is the natural gesture; making
 * someone leave the transcript and find the Speakers panel is not. The wording
 * spells out how many segments move, because the instinct is to assume you are
 * editing the one line in front of you -- naming is per voice, and the
 * single-segment option is the escape hatch for the case where separation put
 * one turn on the wrong voice.
 */
const SpeakerRenamePopover = ({ segment, onRenameSpeaker, locked }) => {
  const [draft, setDraft] = useState('');
  const [onlyThisSegment, setOnlyThisSegment] = useState(false);
  const [saving, setSaving] = useState(false);

  // Clearing the draft is what signals the save landed: the field's placeholder
  // is the segment's current speaker, which re-renders to the new name. The
  // result is awaited so a rejected write does not read as a successful one.
  const save = async () => {
    if (!draft.trim()) {
      return;
    }
    setSaving(true);
    try {
      const ok = await onRenameSpeaker(segment, draft.trim(), onlyThisSegment);
      if (ok !== false) {
        setDraft('');
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <Popover
      triggerType="custom"
      position="bottom"
      size="medium"
      dismissButton={false}
      content={
        <SpaceBetween direction="vertical" size="xs">
          {locked && (
            <Box variant="small" color="text-status-info">
              This name is locked. Unlock it in the Speakers panel to change it.
            </Box>
          )}
          <FormField
            label="Speaker name"
            description={
              onlyThisSegment
                ? 'Applies to this segment only.'
                : 'Applies to every segment from this voice, including earlier ones.'
            }
          >
            <Input
              value={draft}
              onChange={({ detail }) => setDraft(detail.value)}
              onKeyDown={({ detail }) => {
                if (detail.key === 'Enter') {
                  save();
                }
              }}
              placeholder={`${segment.speaker}`.trim()}
              disabled={saving || locked}
              autoFocus
            />
          </FormField>
          <Toggle checked={onlyThisSegment} onChange={({ detail }) => setOnlyThisSegment(detail.checked)}>
            Only this segment
          </Toggle>
          <Button variant="primary" disabled={!draft.trim() || saving || locked} loading={saving} onClick={save}>
            Save
          </Button>
        </SpaceBetween>
      }
    >
      <Button variant="inline-link">
        <strong
          className={segment.speakerProposed ? 'transcript-speaker-proposed' : undefined}
          title={
            segment.speakerProposed
              ? 'Suggested from the transcript. Confirm or reject it in the Speakers panel.'
              : undefined
          }
        >
          {segment.speaker}
        </strong>
      </Button>
    </Popover>
  );
};

/**
 * The language a line was identified in, beside its time: a short code in a
 * badge ("ES"), with the language's name as its tooltip and accessible label.
 * Shown only in a meeting with more than one language (detected-languages.js).
 */
export const LanguageMark = ({ mark }) => (
  <span className="transcript-language-mark" role="img" aria-label={`Language: ${mark.name}`} title={mark.name}>
    <Badge color="grey">{mark.text}</Badge>
  </span>
);

const TranscriptSegment = ({
  segment,
  translation = '',
  enableSentimentAnalysis,
  onRenameSpeaker,
  readOnly,
  onSeek = null,
  query = '',
}) => {
  const { channel } = segment;

  // A message typed in the meeting chat: at one moment, the one it was read.
  if (isChatChannel(channel)) {
    return (
      <Grid className="transcript-segment" disableGutters gridDefinition={[{ colspan: 1 }, { colspan: 10 }]}>
        <div className="sentiment-image" />
        <ChatSegment
          segment={segment}
          time={getTimestampFromSeconds(segment.startTime)}
          onSeek={onSeek}
          query={query}
          translation={translation}
        />
      </Grid>
    );
  }

  const times = `${getTimestampFromSeconds(segment.startTime)} - ${getTimestampFromSeconds(segment.endTime)}`;

  let displayChannel = `${segment.channel}`;
  let channelClass = '';

  if (channel === 'LOCAL' || channel === 'REMOTE') {
    displayChannel = `${segment.speaker}`.trim();
  } else if (channel === 'AGENT_ASSISTANT' || channel === 'MEETING_ASSISTANT') {
    displayChannel = 'MEETING_ASSISTANT';
    channelClass = 'transcript-segment-agent-assist';
  }

  return (
    <Grid className="transcript-segment" disableGutters gridDefinition={[{ colspan: 1 }, { colspan: 10 }]}>
      {getSentimentImage(segment, enableSentimentAnalysis)}
      <SpaceBetween direction="vertical" size="xxs" className={channelClass}>
        <SpaceBetween direction="horizontal" size="xs">
          {onRenameSpeaker && !readOnly && (channel === 'LOCAL' || channel === 'REMOTE') ? (
            <SpeakerRenamePopover segment={segment} onRenameSpeaker={onRenameSpeaker} locked={segment.speakerLocked} />
          ) : (
            <TextContent>
              <strong
                className={segment.speakerProposed ? 'transcript-speaker-proposed' : undefined}
                title={
                  segment.speakerProposed
                    ? 'Suggested from the transcript. Confirm or reject it in the Speakers panel.'
                    : undefined
                }
              >
                {displayChannel}
              </strong>
            </TextContent>
          )}
          {onSeek ? (
            // With a recording to play, the time plays it from this line.
            <Button
              variant="inline-link"
              ariaLabel={`Play from ${getTimestampFromSeconds(segment.startTime)}`}
              onClick={() => onSeek(segment.startTime)}
            >
              {times}
            </Button>
          ) : (
            <TextContent>{times}</TextContent>
          )}
          {segment.languageMark && <LanguageMark mark={segment.languageMark} />}
        </SpaceBetween>
        <TranscriptContent segment={segment} translation={translation} query={query} />
      </SpaceBetween>
    </Grid>
  );
};

/**
 * Check whether the current segment should be merged to the previous segment to get better
 * user experience. The conditions for merge are:
 * - Same speaker
 * - Same channel
 * - The gap between two segments is less than PAUSE_TO_MERGE_IN_SECONDS second
 * - Not in two different identified languages, so each block has one language
 * @param previous previous segment
 * @param current current segment
 * @returns {boolean} indicates whether to merge or not
 */
const shouldAppendToPreviousSegment = ({ previous, current }) =>
  // prettier-ignore
  // eslint-disable-next-line implicit-arrow-linebreak
  previous.speaker === current.speaker
  && previous.channel === current.channel
  // Each chat message is its own row.
  && !isChatChannel(current.channel)
  && (!previous.languageCode || !current.languageCode || previous.languageCode === current.languageCode)
  && current.startTime - previous.endTime < PAUSE_TO_MERGE_IN_SECONDS;

/**
 * Append current segment to its previous segment
 * @param previous previous segment
 * @param current current segment
 */
const appendToPreviousSegment = ({ previous, current }) => {
  /* eslint-disable no-param-reassign */
  previous.transcript += ` ${current.transcript}`;
  previous.endTime = current.endTime;
  previous.isPartial = current.isPartial;
  previous.languageCode = previous.languageCode || current.languageCode;
  // Keep every id that went into this block. A merged block renders under the
  // first segment's id, so a "only this segment" rename recorded against that id
  // alone would cover only part of the text the user was looking at -- visibly so
  // in the transcript download, which does not merge.
  previous.mergedSegmentIds = [...(previous.mergedSegmentIds || [previous.segmentId]), current.segmentId];
};

// Whether a segment is somebody speaking: not the assistants' answers, and not
// a message typed in the meeting chat.
const isSpeechSegment = (segment) => isSpeechChannel(segment?.channel);

// The segments the transcript shows, of those it holds: not the chat
// assistant's (it has its own panel), and only complete ones.
const isDisplayedSegment = (s) =>
  // prettier-ignore
  s?.segmentId
  && s?.createdAt
  && (s.agentTranscript === undefined || s.agentTranscript || s.channel !== 'LOCAL')
  && s.channel !== 'CHAT_ASSISTANT';

const rowIdFor = (s) => `${s.segmentId}-${s.createdAt}`;

// How often, at most, the lines on screen are read while the reader scrolls,
// for the translation to do those first.
const VISIBLE_ROWS_THROTTLE_MS = 200;

/**
 * How far translating the transcript has got, and what to do about the lines
 * that could not be translated. Says nothing once every line is done; during a
 * live meeting, says nothing about the line or two that are always just
 * arriving. Exported for its own tests.
 */
export const TranslationProgress = ({ status, live, onRetry }) => {
  const { total, done, failed, reason, translating } = status;
  const remaining = total - done - failed;
  if (translating && (!live || remaining > 2)) {
    return (
      <Box padding={{ horizontal: 's', bottom: 'xxs' }}>
        <StatusIndicator type="loading">{`Translating ${done} of ${total} lines`}</StatusIndicator>
      </Box>
    );
  }
  if (!translating && failed > 0) {
    return (
      <Box padding={{ horizontal: 's', bottom: 'xxs' }} nativeAttributes={{ role: 'status', 'aria-live': 'polite' }}>
        <SpaceBetween direction="horizontal" size="xs" alignItems="center">
          <StatusIndicator type="error">
            {`Could not translate ${failed} of ${total} lines${reason ? `: ${reason}` : ''}`}
          </StatusIndicator>
          <Button variant="inline-link" onClick={onRetry}>
            Try again
          </Button>
        </SpaceBetween>
      </Box>
    );
  }
  return null;
};

// How long after the page scrolls the transcript itself a scroll event is
// taken to be that scroll rather than the reader's. A smooth scroll over a long
// transcript takes most of a second.
const PROGRAMMATIC_SCROLL_MS = 1000;

/**
 * One line of the transcript. Memoised: while a recording plays, the
 * transcript re-renders each time the segment being heard changes, and only
 * the two rows whose highlight moved need to.
 */
const TranscriptRow = React.memo(
  ({
    segment,
    current,
    match,
    query,
    translation,
    enableSentimentAnalysis,
    participantName,
    onRenameSpeaker,
    readOnly,
    onSeek,
  }) => {
    const classes = ['transcript-row'];
    if (current) classes.push('transcript-row-current');
    if (match) classes.push('transcript-row-match');
    if (match === 'active') classes.push('transcript-row-match-active');
    return (
      <div
        className={classes.join(' ')}
        data-start-time={segment.startTime}
        data-row-id={rowIdFor(segment)}
        data-segment-id={segment.segmentId}
        aria-current={current ? 'true' : undefined}
      >
        <TranscriptSegment
          segment={segment}
          translation={translation}
          enableSentimentAnalysis={enableSentimentAnalysis}
          participantName={participantName}
          onRenameSpeaker={onRenameSpeaker}
          readOnly={readOnly}
          onSeek={onSeek}
          query={match ? query : ''}
        />
      </div>
    );
  },
);
TranscriptRow.displayName = 'TranscriptRow';

/**
 * The part of the transcript's box that can be seen: all of it, less the top
 * when the page has been scrolled and the player, which stays at the top of
 * the window, lies over it.
 */
const visibleBounds = (container) => {
  const box = container.getBoundingClientRect();
  const player = container.closest('.transcript-column')?.querySelector('.meeting-player');
  const cover = player ? player.getBoundingClientRect().bottom : -Infinity;
  return { top: Math.max(box.top, Math.min(cover, box.bottom)), bottom: box.bottom };
};

/** Whether a row is wholly inside the visible part of its scrolling container. */
const rowInView = (container, row) => {
  const { top, bottom } = visibleBounds(container);
  const r = row.getBoundingClientRect();
  return r.top >= top && r.bottom <= bottom;
};

const findRow = (container, rowId) =>
  [...(container?.querySelectorAll('[data-row-id]') || [])].find((row) => row.getAttribute('data-row-id') === rowId);

/**
 * Search and speaker filter for the transcript, above its lines. The search
 * marks the segments holding every word typed and steps through them; one
 * multiselect limits the transcript to some speakers, and **Names** opens the
 * speakers' names for naming them in place.
 */
const TranscriptToolbar = ({
  query,
  onQueryChange,
  matchCount,
  activeMatch,
  onStep,
  speakerNames,
  selectedSpeakers,
  onSpeakersChange,
  hasChat = false,
  view = TRANSCRIPT_VIEWS.ALL,
  onViewChange = () => {},
  editableSpeakers = null,
  onEditSpeaker = undefined,
  chipEntries = null,
  onSetSpeakerMode = undefined,
  onRenameVoices = undefined,
  // The transcript's switches (Auto-scroll, Translate), at the end of the search's row.
  controls = null,
}) => {
  let countText = '';
  if (query.trim()) {
    countText = matchCount ? `${activeMatch + 1 > 0 ? activeMatch + 1 : 0} of ${matchCount}` : 'No matches';
  }
  const canEdit = Boolean(onEditSpeaker && editableSpeakers?.size);
  // The names, grouped by platform name; one plain chip per name when the
  // caller has not grouped them. Shown on request (Names), for naming the
  // speakers in place; the filter is the one multiselect on the row under the search.
  const entries = chipEntries ?? speakerNames.map((name) => ({ type: 'name', name, keys: [] }));
  const hasGroups = entries.some((entry) => entry.type === 'group');
  const [namesOpen, setNamesOpen] = useState(false);
  // With the chat shown alone, no spoken line is shown, so there is nothing to filter.
  const filterable = speakerNames.length > 1 && view !== TRANSCRIPT_VIEWS.CHAT;
  const offersNames = canEdit || hasGroups;
  const speakerOptions = speakerNames.map((name) => ({ label: name, value: name }));
  return (
    <>
      <div className="transcript-toolbar" data-testid="transcript-toolbar">
        <div className="transcript-search">
          <Input
            type="search"
            value={query}
            placeholder="Search the transcript"
            ariaLabel="Search the transcript"
            onChange={({ detail }) => onQueryChange(detail.value)}
            onKeyDown={({ detail }) => {
              if (detail.key === 'Enter') onStep(detail.shiftKey ? -1 : 1);
            }}
          />
          <Button
            variant="icon"
            iconName="angle-up"
            ariaLabel="Previous match"
            disabled={!matchCount}
            onClick={() => onStep(-1)}
          />
          <Button
            variant="icon"
            iconName="angle-down"
            ariaLabel="Next match"
            disabled={!matchCount}
            onClick={() => onStep(1)}
          />
          <span className="transcript-search-count" aria-live="polite" data-testid="transcript-search-count">
            {countText}
          </span>
        </div>
        {controls && <div className="transcript-toolbar-controls">{controls}</div>}
        {(filterable || hasChat || offersNames) && (
          <div className="transcript-speaker-filter" role="group" aria-label="Show speakers">
            {filterable && (
              <div className="transcript-speaker-select">
                <Multiselect
                  selectedOptions={speakerOptions.filter((option) => selectedSpeakers.includes(option.value))}
                  options={speakerOptions}
                  onChange={({ detail }) => onSpeakersChange(detail.selectedOptions.map((option) => option.value))}
                  placeholder="All speakers"
                  ariaLabel="Speakers to show"
                  inlineTokens
                  expandToViewport
                  i18nStrings={{ tokenLimitShowMore: 'Show more', tokenLimitShowFewer: 'Show fewer' }}
                  data-testid="transcript-speaker-select"
                />
              </div>
            )}
            {filterable && selectedSpeakers.length > 0 && (
              <Button variant="inline-link" onClick={() => onSpeakersChange([])} ariaLabel="All speakers">
                All
              </Button>
            )}
            {offersNames && (
              <Button
                iconName="edit"
                variant="normal"
                ariaExpanded={namesOpen}
                ariaLabel="Speaker names"
                onClick={() => setNamesOpen((open) => !open)}
              >
                Names
              </Button>
            )}
            {/* The meeting chat is shown, hidden or shown alone, whichever speakers are chosen. */}
            {hasChat && (
              <span className="transcript-chat-filter">
                <SegmentedControl
                  label="Transcript lines"
                  selectedId={view}
                  onChange={({ detail }) => onViewChange(detail.selectedId)}
                  options={TRANSCRIPT_VIEW_OPTIONS}
                />
              </span>
            )}
          </div>
        )}
      </div>
      {offersNames && namesOpen && (
        <div
          className="transcript-speaker-names"
          role="group"
          aria-label="Speaker names"
          data-testid="transcript-speaker-names"
        >
          <TranscriptSpeakerChips
            entries={entries}
            filterable={false}
            selectedSpeakers={selectedSpeakers}
            onToggleSpeaker={() => undefined}
            editableSpeakers={canEdit ? editableSpeakers : null}
            onEditSpeaker={canEdit ? onEditSpeaker : undefined}
            onSetMode={onSetSpeakerMode}
            onRenameVoices={onRenameVoices}
          />
        </div>
      )}
    </>
  );
};

const CallInProgressTranscript = ({
  item,
  callTranscriptPerCallId,
  autoScroll,
  scrollRequest,
  translateClient,
  targetLanguage,
  agentTranscript,
  translateOn,
  enableSentimentAnalysis,
  speakerIdentities,
  onRenameSpeaker,
  readOnly,
  active = true,
  playback = null,
  onSeek = null,
  onSaveSpeakerIdentities = undefined,
  controls = null,
}) => {
  const containerRef = useRef();
  const transcriptHeight = useFillWindowHeight(containerRef, active);
  // The speaker whose chip opened the speaker modal, or null.
  const [editingSpeaker, setEditingSpeaker] = useState(null);
  const [turnByTurnSegments, setTurnByTurnSegments] = useState([]);
  const [userHasScrolled, setUserHasScrolled] = useState(false);
  const [query, setQuery] = useState('');
  const [activeMatch, setActiveMatch] = useState(-1);
  const [selectedSpeakers, setSelectedSpeakers] = useState([]);
  // Which lines are shown: speech and chat (the default), speech only or chat only.
  const [transcriptView, setTranscriptView] = useState(TRANSCRIPT_VIEWS.ALL);
  // Until when a scroll event is the page's own scrolling, not the reader's.
  const programmaticUntilRef = useRef(0);

  const isLive = item.recordingStatusLabel === IN_PROGRESS_STATUS;
  // After the meeting, with a recording to play, Auto-scroll keeps the line
  // being heard in view; during it, the newest line.
  const followPlayback = Boolean(playback && onSeek && autoScroll && !isLive);

  // Every channel the meeting has: REMOTE, LOCAL, the assistants, the voice-tone
  // readings and MEETING_CHAT. Which of them are shown is isDisplayedSegment's call.
  const { callId } = item;
  const transcriptsForThisCallId = callTranscriptPerCallId[callId] || {};
  const transcriptChannels = Object.keys(transcriptsForThisCallId);

  // The chat lines that name an attachment, and the attachments themselves,
  // shown on their lines (ChatAttachments.jsx).
  const chatSegments = transcriptsForThisCallId.MEETING_CHAT?.segments;
  const segmentIdsWithAttachments = useMemo(
    () =>
      (chatSegments || [])
        .filter((s) => typeof s?.transcript === 'string' && s.transcript.includes(ATTACHMENT_NOTE))
        .map((s) => s.segmentId),
    [chatSegments],
  );
  // Read on a Participant's page too, for a meeting shared with them: the
  // cards are read-only, and every download is a link the server signs.
  const chatAttachments = useChatAttachments(callId, segmentIdsWithAttachments);

  const getSegments = () => {
    const currentTurnByTurnSegments = transcriptChannels
      .map((c) => {
        const { segments } = transcriptsForThisCallId[c];
        return segments;
      })
      // sort entries by end time
      .reduce((p, c) => [...p, ...c].sort((a, b) => a.endTime - b.endTime), [])
      .map((c) => {
        const t = c;
        return t;
      });

    return currentTurnByTurnSegments;
  };

  // Whether each platform name's voices are one person or several, decided over
  // the whole transcript (speaker-modes.js). Recomputed as segments arrive, so
  // a name's new voices are numbered as they are first heard, and whenever the
  // map changes.
  const groups = useMemo(
    () => speakerGroups(getSegments(), speakerIdentities),
    [callTranscriptPerCallId, callId, speakerIdentities],
  );
  // The meeting's languages, from its record and its segments: each line is
  // marked with its language only when there is more than one.
  const languages = useMemo(
    () => meetingLanguages(item.detectedLanguages, getSegments()),
    [callTranscriptPerCallId, callId, item.detectedLanguages],
  );

  const getTurnByTurnSegments = () =>
    transcriptChannels
      .map((c) => {
        const { segments } = transcriptsForThisCallId[c];
        return segments;
      })
      // sort entries by end time
      .reduce((p, c) => [...p, ...c].sort((a, b) => a.endTime - b.endTime), [])
      .reduce((accumulator, current) => {
        if (
          // prettier-ignore
          !accumulator.length
          || !shouldAppendToPreviousSegment(
            { previous: accumulator[accumulator.length - 1], current },
          )
          // Enable it once it is compatible with translation
          || translateOn
        ) {
          // Get copy of current segment to avoid direct modification
          accumulator.push({ ...current });
        } else {
          appendToPreviousSegment({ previous: accumulator[accumulator.length - 1], current });
        }
        return accumulator;
      }, [])
      .map((c) => {
        const t = c;
        t.agentTranscript = agentTranscript;
        t.targetLanguage = targetLanguage;
        t.translateOn = translateOn;
        t.languageMark = segmentLanguageMark(t, languages);
        // Resolve the stored speaker to a display name. This covers both the
        // meeting's speaker identity map (a voice a user has named) and the older
        // behaviour of substituting the participant name typed on the Stream Audio
        // form for the 'Other Participant' placeholder. Resolution happens on
        // read, which is what makes naming a voice apply to segments that were
        // written before the name was known.
        // Capture the stored speaker before overwriting it: it is what the
        // identity map is keyed on, so the popover on this segment needs it to
        // rename the voice.
        // The key a name is stored under, resolved THROUGH any merge -- writing
        // to the segment's own key once it has been merged would store an entry
        // nothing reads.
        // A chat message stays under the sender the meeting's chat gave: it is
        // not a voice, so the names given to voices do not apply to it.
        if (isChatChannel(t.channel)) return t;
        t.speakerKey = identityKeyFor(t, speakerIdentities);
        // remoteParticipantName is the remote side's name, so it substitutes for the
        // placeholder on the REMOTE channel only. The download path has always
        // scoped it this way; the other readers now match.
        const resolved = resolveSpeaker(
          t,
          speakerIdentities,
          t.channel === 'REMOTE' ? item.remoteParticipantName : undefined,
          groups,
        );
        t.speaker = resolved.name;
        // The platform name this line was shown under as one person or
        // several, for the grouped speaker chips.
        t.speakerGroup = resolved.group;
        t.speakerLocked = resolved.locked;
        // A name given to this segment alone, not to its voice.
        t.speakerOverridden = resolved.overridden;
        // An inferred name that nobody has confirmed. Rendered differently
        // below, because showing a guess as indistinguishable from a name a
        // person typed is the one thing that would make this actively harmful.
        t.speakerProposed = resolved.status === 'proposed';
        // A placeholder nobody gave ('ConfRm_1 · Voice 2'), which a voice's
        // chip opens empty to rename rather than prefilled.
        t.speakerUnnamed = resolved.status === 'unnamed';

        return t;
      })
      .filter(isDisplayedSegment);

  // What is shown: the speakers chosen, then the segments holding the search.
  const speakerNames = useMemo(() => speakerFilterOptions(turnByTurnSegments, isSpeechSegment), [turnByTurnSegments]);
  // A chosen speaker who is no longer in the transcript (renamed) stops filtering.
  const activeSpeakers = useMemo(
    () => selectedSpeakers.filter((name) => speakerNames.includes(name)),
    [selectedSpeakers, speakerNames],
  );
  const hasChat = useMemo(() => turnByTurnSegments.some((s) => isChatChannel(s.channel)), [turnByTurnSegments]);
  // The view chosen, while there is chat to choose about; every line otherwise.
  const view = hasChat ? transcriptView : TRANSCRIPT_VIEWS.ALL;
  // The voices each speaker's chip stands for: usually one, and several when
  // voices that were never merged were given the same name. A name given to a
  // single segment stands for no voice, so it is not edited from its chip.
  const voiceKeysByName = useMemo(() => {
    const byName = new Map();
    turnByTurnSegments.forEach((s) => {
      if (!isSpeechSegment(s) || s.speakerOverridden || !s.speakerKey) return;
      const name = `${s.speaker ?? ''}`.trim();
      if (!byName.has(name)) byName.set(name, new Set());
      byName.get(name).add(s.speakerKey);
    });
    return byName;
  }, [turnByTurnSegments]);
  const editableSpeakers = useMemo(
    () => (onSaveSpeakerIdentities && !readOnly ? new Set(voiceKeysByName.keys()) : null),
    [voiceKeysByName, onSaveSpeakerIdentities, readOnly],
  );
  // The chips, grouped by platform name, with each group's one-person /
  // several-people toggle.
  const chipEntries = useMemo(
    () => speakerChipLayout(turnByTurnSegments.filter(isSpeechSegment), groups),
    [turnByTurnSegments, groups],
  );
  const canWriteSpeakers = Boolean(onSaveSpeakerIdentities && !readOnly);
  // One write each: the chosen mode, or the name for every voice behind a chip
  // (an empty name returns them to "Voice N").
  const setSpeakerMode = (key, mode) =>
    onSaveSpeakerIdentities(serializeSpeakerIdentities(withSpeakerMode(speakerIdentities, key, mode)));
  const renameVoices = (keys, name) =>
    onSaveSpeakerIdentities(
      serializeSpeakerIdentities(keys.reduce((map, key) => withSpeakerName(map, key, name), speakerIdentities)),
    );
  // The meeting's voices as the Speakers panel lists them, each with the name
  // its lines carry, read when the modal opens.
  const roster = useMemo(
    () =>
      editingSpeaker === null
        ? []
        : speakerDisplayRows(
            buildSpeakerRoster(getSegments(), speakerIdentities, item.remoteParticipantName, {
              captureSource: item.captureSource,
            }),
            speakerIdentities,
            groups,
            item.remoteParticipantName,
          ),
    [
      editingSpeaker,
      callTranscriptPerCallId,
      speakerIdentities,
      groups,
      item.remoteParticipantName,
      item.captureSource,
    ],
  );
  const editingKeys = editingSpeaker === null ? null : voiceKeysByName.get(editingSpeaker);
  const editingRows = editingKeys ? roster.filter((row) => editingKeys.has(row.key)) : [];
  const visibleSegments = useMemo(
    () =>
      turnByTurnSegments.filter((s) => passesTranscriptFilter(s, { speakers: activeSpeakers, view }, isSpeechSegment)),
    [turnByTurnSegments, activeSpeakers, view],
  );
  // Translated a bounded number of lines at a time, newest first while the
  // meeting runs and the lines on screen first after it (see
  // use-transcript-translation.js), each line shown as soon as it arrives.
  const {
    translateCache,
    status: translation,
    prioritize: prioritizeTranslation,
    retry: retryTranslation,
  } = useTranscriptTranslation({
    segments: visibleSegments,
    enabled: translateOn,
    targetLanguage,
    translateClient,
    newestFirst: isLive,
  });
  const matchIds = useMemo(
    () => (query.trim() ? visibleSegments.filter((s) => textMatches(s.transcript, query)).map(rowIdFor) : []),
    [visibleSegments, query],
  );
  const matchSet = useMemo(() => new Set(matchIds), [matchIds]);
  const activeMatchId = activeMatch >= 0 ? matchIds[activeMatch] : null;

  // The line being heard, from the player's position. Re-renders the
  // transcript only when that line changes. A chat message is never what is
  // being heard: it was typed, not said, so the highlight and the scrolling
  // that follow the recording pass over it.
  const playbackRows = useMemo(
    () =>
      visibleSegments
        .filter((s) => !isChatChannel(s.channel))
        .map((s) => ({ id: rowIdFor(s), startTime: s.startTime, endTime: s.endTime })),
    [visibleSegments],
  );
  const selectCurrent = useCallback(
    (state) => (state.engaged ? currentSegmentId(playbackRows, state.seconds) : null),
    [playbackRows],
  );
  const currentRowId = usePlaybackSelector(onSeek ? playback : null, selectCurrent);
  const selectSeekCount = useCallback((state) => state.seekCount || 0, []);
  const seekCount = usePlaybackSelector(onSeek ? playback : null, selectSeekCount);

  const scrollToRow = useCallback((row) => {
    const container = containerRef.current;
    if (!container || !row) return;
    programmaticUntilRef.current = Date.now() + PROGRAMMATIC_SCROLL_MS;
    const box = container.getBoundingClientRect();
    const visible = visibleBounds(container);
    const top = row.getBoundingClientRect().top - box.top + container.scrollTop;
    // A third of the way down what can be seen, so what comes next is in view too.
    const target = top - (visible.top - box.top) - (visible.bottom - visible.top) / 3;
    if (container.scrollTo) container.scrollTo({ top: Math.max(0, target), behavior: 'smooth' });
  }, []);

  // The lines on screen, for the translation to do first. Read at most every
  // VISIBLE_ROWS_THROTTLE_MS while the reader scrolls.
  const visibleRowsTimer = useRef(null);
  const reportVisibleRows = useCallback(() => {
    const container = containerRef.current;
    if (!container || !translateOn || !targetLanguage) return;
    const { top, bottom } = visibleBounds(container);
    const ids = [];
    container.querySelectorAll('[data-segment-id]').forEach((row) => {
      const r = row.getBoundingClientRect();
      if (r.bottom >= top && r.top <= bottom) ids.push(row.getAttribute('data-segment-id'));
    });
    prioritizeTranslation(ids);
  }, [translateOn, targetLanguage, prioritizeTranslation]);
  useEffect(() => {
    reportVisibleRows();
  }, [reportVisibleRows, visibleSegments.length, active]);
  useEffect(() => () => clearTimeout(visibleRowsTimer.current), []);

  // Detect when user manually scrolls
  const handleScroll = (e) => {
    const container = e.target;
    if (translateOn && visibleRowsTimer.current === null) {
      visibleRowsTimer.current = setTimeout(() => {
        visibleRowsTimer.current = null;
        reportVisibleRows();
      }, VISIBLE_ROWS_THROTTLE_MS);
    }
    if (isLive) {
      const threshold = 50; // pixels from bottom
      const isAtBottom = container.scrollHeight - container.scrollTop - container.clientHeight < threshold;
      if (!isAtBottom && autoScroll) {
        setUserHasScrolled(true);
      } else if (isAtBottom) {
        setUserHasScrolled(false);
      }
      return;
    }
    // While a recording plays, scrolling away stops the transcript following
    // it, until Resume or the next move of the recording.
    if (Date.now() < programmaticUntilRef.current) return;
    if (followPlayback && playback?.get().playing) setUserHasScrolled(true);
  };

  const scrollTranscriptToBottom = useCallback(() => {
    if (containerRef.current) {
      containerRef.current.scrollTo({
        top: containerRef.current.scrollHeight,
        behavior: 'smooth',
      });
    }
  }, []);

  useEffect(() => {
    setTurnByTurnSegments(getTurnByTurnSegments);
    // speakerIdentities belongs here: naming a voice has to re-label the
    // segments already on screen, which is the whole point of resolving the
    // speaker on read. Without it a rename would only affect later segments.
  }, [
    callTranscriptPerCallId,
    item.recordingStatusLabel,
    targetLanguage,
    agentTranscript,
    translateOn,
    speakerIdentities,
    languages,
  ]);

  // Move to the segment at a requested time (a key frame or a chapter was
  // selected). During a live meeting this pauses following the live end, so
  // the transcript stays there; after it, the recording has been moved to the
  // same time, so following it carries on from there.
  // The transcript is on its own tab, and a hidden element has no layout to
  // scroll by, so a request made while another tab is shown is kept and
  // carried out when the Transcript tab is opened.
  const appliedScrollRef = useRef(null);
  useEffect(() => {
    if (!scrollRequest || !active || appliedScrollRef.current === scrollRequest.at) return;
    appliedScrollRef.current = scrollRequest.at;
    programmaticUntilRef.current = Date.now() + PROGRAMMATIC_SCROLL_MS;
    const row = scrollTranscriptToTime(containerRef.current, scrollRequest.seconds);
    if (row && isLive) setUserHasScrolled(true);
    if (!isLive) setUserHasScrolled(false);
  }, [scrollRequest, active]);

  useEffect(() => {
    // prettier-ignore
    if (
      active
      && isLive
      && autoScroll
      && !userHasScrolled
      && containerRef.current
    ) {
      scrollTranscriptToBottom();
    }
  }, [
    active,
    turnByTurnSegments,
    autoScroll,
    userHasScrolled,
    item.recordingStatusLabel,
    targetLanguage,
    agentTranscript,
    translateOn,
    scrollTranscriptToBottom,
    // A box made shorter or taller keeps the newest line at its foot.
    transcriptHeight,
  ]);

  // An explicit move of the recording (a click on a line, a chapter, the seek
  // bar, the arrow keys) is where the reader wants to be: follow it again.
  useEffect(() => {
    if (seekCount) setUserHasScrolled(false);
  }, [seekCount]);

  // Keep the line being heard in view, unless the reader has scrolled away.
  useEffect(() => {
    if (!followPlayback || userHasScrolled || !active || !currentRowId) return;
    const container = containerRef.current;
    const row = findRow(container, currentRowId);
    if (row && !rowInView(container, row)) scrollToRow(row);
  }, [currentRowId, followPlayback, userHasScrolled, active, scrollToRow]);

  // A new search starts at its first match.
  useEffect(() => {
    setActiveMatch(query.trim() && matchIds.length ? 0 : -1);
  }, [query]);
  useEffect(() => {
    if (activeMatch >= matchIds.length) setActiveMatch(matchIds.length ? 0 : -1);
  }, [matchIds.length]);
  useEffect(() => {
    if (!activeMatchId || !active) return;
    scrollToRow(findRow(containerRef.current, activeMatchId));
  }, [activeMatchId, active, scrollToRow]);

  const stepSearch = (step) => {
    if (!matchIds.length) return;
    // Reading the matches is a move away from the line being heard.
    if (followPlayback && playback?.get().playing) setUserHasScrolled(true);
    setActiveMatch((index) => stepMatch(matchIds.length, index, step));
  };

  const resumeFollowing = () => {
    setUserHasScrolled(false);
    if (isLive) scrollTranscriptToBottom();
  };

  let pausedNotice = null;
  if (userHasScrolled && autoScroll && isLive) pausedNotice = 'Auto-scroll paused - scroll to bottom to resume';
  if (userHasScrolled && followPlayback) pausedNotice = 'Following the recording is paused';

  return (
    <ChatAttachmentsContext.Provider value={chatAttachments}>
      <TranscriptToolbar
        query={query}
        onQueryChange={setQuery}
        matchCount={matchIds.length}
        activeMatch={activeMatch}
        onStep={stepSearch}
        speakerNames={speakerNames}
        selectedSpeakers={activeSpeakers}
        onSpeakersChange={setSelectedSpeakers}
        hasChat={hasChat}
        view={view}
        onViewChange={setTranscriptView}
        editableSpeakers={editableSpeakers}
        onEditSpeaker={editableSpeakers ? setEditingSpeaker : undefined}
        chipEntries={chipEntries}
        onSetSpeakerMode={canWriteSpeakers ? setSpeakerMode : undefined}
        onRenameVoices={canWriteSpeakers ? renameVoices : undefined}
        controls={controls}
      />
      {editingRows.length > 0 && (
        <SpeakerAssignmentModal
          speaker={editingSpeaker}
          rows={editingRows}
          roster={roster}
          identities={speakerIdentities}
          groups={groups}
          onSave={onSaveSpeakerIdentities}
          onDismiss={() => setEditingSpeaker(null)}
          readOnly={readOnly}
        />
      )}
      {/* The notice lies over the lines rather than among them: shown and
          hidden among them, it would move them, and the browser's scroll
          anchoring would then scroll the box -- which reads as the reader
          scrolling, and shows the notice again. */}
      {translateOn && targetLanguage && (
        <TranslationProgress status={translation} live={isLive} onRetry={retryTranslation} />
      )}
      <div className="transcript-scroll-frame">
        {pausedNotice && (
          <div className="transcript-follow-paused" role="status">
            {`⚠️ ${pausedNotice}`}
            <Button
              onClick={resumeFollowing}
              variant="inline-link"
              iconName="angle-down"
              style={{ marginLeft: '10px', fontSize: '12px' }}
            >
              Resume
            </Button>
          </div>
        )}
        <div
          ref={containerRef}
          onScroll={handleScroll}
          data-testid="transcript-scroll"
          style={{
            overflowY: 'auto',
            height: transcriptHeight ? `${transcriptHeight}px` : TRANSCRIPT_HEIGHT,
            maxHeight: transcriptHeight ? `${transcriptHeight}px` : TRANSCRIPT_HEIGHT,
            paddingLeft: '10px',
            paddingTop: '5px',
            paddingRight: '10px',
          }}
        >
          {visibleSegments.length === 0 && turnByTurnSegments.length > 0 && (
            <Box color="text-body-secondary" padding="s">
              {view === TRANSCRIPT_VIEWS.SPEECH && !activeSpeakers.length
                ? 'No lines to show with the chat hidden.'
                : 'No lines from the speakers chosen.'}
            </Box>
          )}
          <ColumnLayout borders="horizontal" columns={1}>
            {visibleSegments.map((s) => {
              const rowId = rowIdFor(s);
              let match = null;
              if (matchSet.has(rowId)) match = rowId === activeMatchId ? 'active' : 'match';
              return (
                <TranscriptRow
                  key={rowId}
                  segment={s}
                  current={rowId === currentRowId}
                  match={match}
                  query={query}
                  // The row's own translation rather than the whole cache, so
                  // a translation arriving re-renders its row and no other.
                  translation={translationOf(s, translateCache)}
                  enableSentimentAnalysis={enableSentimentAnalysis}
                  participantName={item.remoteParticipantName}
                  onRenameSpeaker={onRenameSpeaker}
                  readOnly={readOnly}
                  onSeek={onSeek}
                />
              );
            })}
          </ColumnLayout>
        </div>
      </div>
    </ChatAttachmentsContext.Provider>
  );
};

const LANGUAGE_OPTIONS = LANGUAGE_CODES.filter(({ value }) => value).map(({ value, label }) => ({ value, label }));

const CallTranscriptContainer = ({
  setToolsOpen,
  item,
  callTranscriptPerCallId,
  translateClient,
  enableSentimentAnalysis,
  speakerIdentities,
  onRenameSpeaker,
  readOnly,
  scrollRequest,
  active = true,
  player = null,
  playback = null,
  onSeek = null,
  onSaveSpeakerIdentities = undefined,
}) => {
  // Auto-scroll follows the newest line while the meeting runs, and the line
  // being heard once it has ended and there is a recording to play; it is on
  // by default in both. With neither there is nothing for it to follow.
  const canFollow = item.recordingStatusLabel === IN_PROGRESS_STATUS || Boolean(onSeek);
  const [autoScroll, setAutoScroll] = useState(canFollow);
  const [autoScrollDisabled, setAutoScrollDisabled] = useState(!canFollow);

  const [translateOn, setTranslateOn] = useState(false);
  const [targetLanguage, setTargetLanguage] = useState(localStorage.getItem('targetLanguage') || '');
  const [agentTranscript] = useState(true);

  const handleLanguageSelect = ({ detail }) => {
    const value = detail.selectedOption?.value || '';
    setTargetLanguage(value);
    localStorage.setItem('targetLanguage', value);
  };

  useEffect(() => {
    setAutoScrollDisabled(!canFollow);
    setAutoScroll(canFollow);
  }, [canFollow]);

  const selectedLanguage = LANGUAGE_OPTIONS.find((option) => option.value === targetLanguage) || null;

  return (
    <div className="transcript-column">
      {player}
      {/* No heading of its own: the tab names it, and its switches are in the
          toolbar's first row, which leaves the lines more of the window. */}
      <Container fitHeight="true" disableContentPaddings>
        <h2 className="meeting-assistant-visually-hidden">Transcript</h2>
        <TranscriptDeletionNotice
          deletedAt={item.transcriptDeletedAt}
          scope={item.transcriptDeletionScope}
          scheduledFor={item.transcriptDeletionScheduledFor}
        />
        <RecordingDeletionNotice
          deletedAt={item.recordingsDeletedAt}
          scheduledFor={item.recordingDeletionScheduledFor}
          filesDeleted={item.recordingFilesDeleted ?? null}
          trigger={item.recordingDeletionTrigger}
          hasRecordings={hasRecordings(item)}
        />
        <CallInProgressTranscript
          item={item}
          callTranscriptPerCallId={callTranscriptPerCallId}
          autoScroll={autoScroll}
          scrollRequest={scrollRequest}
          translateClient={translateClient}
          targetLanguage={targetLanguage}
          agentTranscript={agentTranscript}
          translateOn={translateOn}
          enableSentimentAnalysis={enableSentimentAnalysis}
          speakerIdentities={speakerIdentities}
          onRenameSpeaker={onRenameSpeaker}
          readOnly={readOnly}
          active={active}
          playback={playback}
          onSeek={onSeek}
          onSaveSpeakerIdentities={onSaveSpeakerIdentities}
          controls={
            // The transcript's downloads are in the page header's Download menu.
            <SpaceBetween direction="horizontal" size="m" alignItems="center">
              <Toggle
                onChange={({ detail }) => setAutoScroll(detail.checked)}
                checked={autoScroll}
                disabled={autoScrollDisabled}
              >
                Auto-scroll
              </Toggle>
              {/* Translation calls Amazon Translate with the viewer's own
                  identity pool credentials, for a Participant too: their
                  role allows translation and nothing else. */}
              <Toggle onChange={({ detail }) => setTranslateOn(detail.checked)} checked={translateOn}>
                Translate
              </Toggle>
              {translateOn && (
                <Select
                  selectedOption={selectedLanguage}
                  onChange={handleLanguageSelect}
                  options={LANGUAGE_OPTIONS}
                  placeholder="Choose a language"
                  filteringType="auto"
                  ariaLabel="Translation language"
                  expandToViewport
                />
              )}
              <InfoLink onFollow={() => setToolsOpen(true)} />
            </SpaceBetween>
          }
        />
      </Container>
    </div>
  );
};

const CallStatsContainer = ({ item, callTranscriptPerCallId, collapseSentiment, setCollapseSentiment }) => (
  <>
    <Container
      disableContentPaddings={collapseSentiment ? '' : 'true'}
      header={
        <Header
          variant="h4"
          info={
            <Link
              variant="info"
              target="_blank"
              href="https://docs.aws.amazon.com/transcribe/latest/dg/call-analytics-insights.html#call-analytics-insights-sentiment"
            >
              Info
            </Link>
          }
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button
                variant="inline-icon"
                iconName={collapseSentiment ? 'angle-up' : 'angle-down'}
                onClick={() => setCollapseSentiment(!collapseSentiment)}
              />
            </SpaceBetween>
          }
        >
          Meeting Sentiment Analysis
        </Header>
      }
    >
      {collapseSentiment ? (
        <Grid gridDefinition={[{ colspan: 6 }, { colspan: 6 }]}>
          <SentimentFluctuationChart item={item} callTranscriptPerCallId={callTranscriptPerCallId} />
          <SentimentPerQuarterChart item={item} callTranscriptPerCallId={callTranscriptPerCallId} />
        </Grid>
      ) : null}
    </Container>
    {collapseSentiment ? (
      <Container style={{ display: collapseSentiment ? 'block' : 'none' }}>
        <ColumnLayout columns={4} variant="text-grid">
          <SpaceBetween size="xs">
            <div>
              <Box margin={{ bottom: 'xxxs' }} color="text-label">
                <strong>Remote Avg Sentiment:</strong>
              </Box>
              <div>
                <SentimentIcon sentiment={item.callerSentimentLabel} />
                &nbsp;
                {item.callerAverageSentiment.toFixed(3)}
                <br />
                (min: -5, max: +5)
              </div>
            </div>
          </SpaceBetween>
          <SpaceBetween size="xs">
            <div>
              <Box margin={{ bottom: 'xxxs' }} color="text-label">
                <strong>Remote Sentiment Trend:</strong>
              </Box>
              <div>
                <SentimentTrendIcon trend={item.callerSentimentTrendLabel} />
              </div>
            </div>
          </SpaceBetween>
          <SpaceBetween size="xs">
            <div>
              <Box margin={{ bottom: 'xxxs' }} color="text-label">
                <strong>Local Avg Sentiment:</strong>
              </Box>
              <div>
                <SentimentIcon sentiment={item.agentSentimentLabel} />
                &nbsp;
                {item.agentAverageSentiment.toFixed(3)}
                <br />
                (min: -5, max: +5)
              </div>
            </div>
          </SpaceBetween>
          <SpaceBetween size="xs">
            <div>
              <Box margin={{ bottom: 'xxxs' }} color="text-label">
                <strong>Local Sentiment Trend:</strong>
              </Box>
              <div>
                <SentimentTrendIcon trend={item.agentSentimentTrendLabel} />
              </div>
            </div>
          </SpaceBetween>
        </ColumnLayout>
      </Container>
    ) : null}
  </>
);

export const CallPanel = ({
  item,
  callTranscriptPerCallId,
  setToolsOpen,
  getCallDetailsFromCallIds,
  tabInUrl = false,
  assistantDefaultOpen = undefined,
  onRefreshMeeting = undefined,
  // Where the page has no Notifications drawer (an embedded meeting page), the
  // meeting's notifications are shown above the tabs instead.
  notificationsInline = false,
  // A Participant's read-only page of a meeting shared with them
  // (participant-meetings/ParticipantMeetingPage.jsx). The page is this one,
  // with the meeting, its transcript and its recordings read by the
  // Participant operations and passed in, and with nothing that reads or
  // changes the owner's material: no other query or subscription is made, and
  // the owner's panels and controls are not rendered. See
  // docs/user-based-access-control.md#participant.
  participantMode = false,
  // With participantMode: { consent, participantNames, signRecording } --
  // the consent record as the Participant view returns it, the names on the
  // meeting's participant list, and the function that gives the player a
  // playable link for a recording (the server signs them).
  participantMeeting = null,
}) => {
  const { currentCredentials, user } = useAppContext();
  const { isAdmin: isAdminUser } = useUserGroups();
  // The meeting as the owner's queries and subscriptions name it; null on a
  // Participant's page, which turns each of them off.
  const ownerCallId = participantMode ? null : item.callId;
  // Playable links to the meeting's recordings, which the server signs after
  // checking that the reader can open the meeting: the Participant view's
  // reader on a Participant's page, getMeetingRecordingLinks otherwise. One
  // reader for the player, the Details tab's file links and the Download menu.
  const ownerRecordings = useMemo(() => (ownerCallId ? meetingRecordingLinks(ownerCallId) : null), [ownerCallId]);
  const signRecording = participantMeeting?.signRecording || ownerRecordings?.sign;

  // Neither context is provided on a Participant's page.
  const { settings } = useSettingsContext() || {};
  const [collapseSentiment, setCollapseSentiment] = useState(false);

  const enableSentimentAnalysis = settings?.IsSentimentAnalysisEnabled === 'true';

  // None of the writers is offered on a Participant's page.
  const callsContext = useCallsContext();
  const {
    sendUpdateSpeakerIdentities,
    sendResolveSpeakerNames,
    sendUpdateCallSummary,
    sendRegenerateCallSummary,
    sendUpdateCallAgenda,
    sendDeriveCallAgenda,
    sendUpdateMeetingPreparation,
    sendRequestMeetingDigest,
  } = (participantMode ? null : callsContext) || {};
  // Memoised on the raw string: created in the component body it would be a new
  // object identity every render, and it is a dependency of the effect that
  // rebuilds the entire transcript element list.
  const speakerIdentities = useMemo(() => parseSpeakerIdentities(item.speakerIdentities), [item.speakerIdentities]);

  const saveSpeakerIdentities = (serialized) => sendUpdateSpeakerIdentities(item.callId, serialized);

  /**
   * Store a summary somebody wrote by hand.
   *
   * Recorded as source 'manual', which is what puts the Edited badge on the
   * panel and what makes a later regeneration ask before replacing it.
   */
  const saveCallSummary = (text) =>
    sendUpdateCallSummary(item.callId, text, {
      source: SOURCE_MANUAL,
      status: STATUS_IDLE,
      updatedAt: new Date().toISOString(),
    });

  const regenerateCallSummaryForItem = useCallback(
    (summaryProfile) => sendRegenerateCallSummary(item.callId, summaryProfile),
    [item.callId, sendRegenerateCallSummary],
  );
  // The summary profiles the meeting's summary panel offers.
  const summaryProfiles = useSummaryProfiles(
    !participantMode && Boolean(sendRegenerateCallSummary || sendUpdateMeetingPreparation),
  );

  // Presentation only -- it greys out controls the write would reject anyway.
  // The rule itself is enforced as a condition on the mutation (and, for the
  // regeneration, in the Lambda behind it). Shared by the Speakers panel, the
  // transcript's inline rename, the summary controls and the Agenda panel so
  // all four agree.
  const speakerNamesReadOnly =
    participantMode ||
    (!isAdminUser && item.owner !== user?.username && !isSharedWith(item.sharedWith, user?.username));

  // The consent record, for the Consent panel and the summary downloads. Read
  // with its own query, which signs the evidence links, and kept current by
  // its own subscription.
  // On a Participant's page, the record the Participant view returned.
  const ownerConsent = useMeetingConsent(ownerCallId);
  const participantConsent = participantMeeting?.consent;
  const meetingConsent = useMemo(
    () => (participantMode ? participantConsentState(participantConsent) : ownerConsent),
    [participantMode, participantConsent, ownerConsent],
  );

  /**
   * Apply a rename made from a transcript segment.
   *
   * Two different writes behind one gesture: by default the name is attached to
   * the VOICE, which relabels every segment that voice produced; with "only this
   * segment" it is recorded against the segment id instead, for the case where
   * speaker separation attributed a single turn to the wrong voice and no
   * voice-level rename can fix it.
   */
  // Memoised because it is a dependency of the effect that rebuilds the entire
  // transcript element list. A fresh identity each render would rebuild it on
  // every unrelated re-render of this page -- the calls context is reconstructed
  // on each render of the layout above, so those are frequent.
  const handleRenameSpeaker = useCallback(
    (segment, name, onlyThisSegment) => {
      if (onlyThisSegment) {
        const overrides = { ...speakerIdentities.segmentOverrides };
        (segment.mergedSegmentIds || [segment.segmentId]).forEach((id) => {
          overrides[id] = name;
        });
        return saveSpeakerIdentities(serializeSpeakerIdentities({ ...speakerIdentities, segmentOverrides: overrides }));
      }
      return saveSpeakerIdentities(
        serializeSpeakerIdentities({
          ...speakerIdentities,
          identities: {
            ...speakerIdentities.identities,
            [segment.speakerKey]: {
              ...(speakerIdentities.identities[segment.speakerKey] || {}),
              name,
              status: 'confirmed',
              source: 'manual',
              updatedAt: new Date().toISOString(),
            },
          },
        }),
      );
    },
    [speakerIdentities, item.callId, sendUpdateSpeakerIdentities],
  );

  const identifySpeakers = useCallback(
    ({ force }) => sendResolveSpeakerNames(item.callId, { force }),
    [item.callId, sendResolveSpeakerNames],
  );

  // Flattened final segments, for the Speakers panel's one-row-per-voice list.
  const transcriptSegmentsForCall = Object.values(callTranscriptPerCallId[item.callId] || {}).flatMap(
    (channel) => channel.segments || [],
  );

  // One client per set of credentials, which go stale and are refreshed when
  // a user stays signed in for a long time. One attempt per request: the
  // transcript's translation queue does its own retrying, with backoff, so
  // that a throttled request is visible to it and counted against a bounded
  // number of requests in flight -- an SDK retrying each of hundreds of lines
  // on its own is what kept a long meeting from showing any translation.
  const translateClient = useMemo(
    () =>
      new TranslateClient({
        region: awsExports.aws_project_region,
        credentials: currentCredentials,
        maxAttempts: 1,
      }),
    [currentCredentials],
  );

  const isLive = item.recordingStatusLabel === IN_PROGRESS_STATUS;
  // Which of the agenda and the checklist are open in full on the Transcript
  // tab while a meeting is live (LivePreparationStrip); folded until opened.
  const [preparationOpen, setPreparationOpen] = useRememberedChoice(LIVE_PREPARATION_OPEN_KEY, user?.username, {});
  // Opening a part, or folding its section, replaces the control that had the
  // focus, so the focus follows: to the section's header, or back to the part.
  const [preparationFocus, setPreparationFocus] = useState(null);
  const setPreparationPart = useCallback(
    (part, open) => {
      setPreparationOpen((previous) => ({ ...(previous || {}), [part]: open }));
      setPreparationFocus({ part, open, at: Date.now() });
    },
    [setPreparationOpen],
  );
  useEffect(() => {
    if (!preparationFocus) return;
    const { part, open } = preparationFocus;
    const target = open
      ? document.querySelector(`[data-testid="${part}-collapsible"] [aria-expanded]`)
      : document.querySelector(`[data-testid="live-preparation-strip"] [data-part="${part}"]`);
    target?.focus();
  }, [preparationFocus]);

  // The Live panel, beside the tabs on every tab (MeetingAssistantPanel with
  // the live-panel/ parts): for the people running the meeting (its owner,
  // the users it is shared with and Admins), the meeting's status line and
  // guidance feed above the assistant chat; on a Participant's page, the chat
  // alone, as before. Whether it is open is remembered per user, and a live
  // meeting opens with it open the first time (use-assistant-panel.js). See
  // docs/web-ui-guide.md#the-live-panel.
  // Read here rather than once at load, so a test can set the flag.
  const assistantEnabled = runtimeEnv.VITE_ENABLE_AGENT_ASSIST === 'true';
  const livePanelEnabled = !participantMode;
  const panelEnabled = assistantEnabled || livePanelEnabled;
  // Whether the panel lies over the tabs (a narrow page) rather than beside
  // them; null until the page has been measured (see the layout effect below).
  const [assistantOverlays, setAssistantOverlays] = useState(null);
  const assistant = useAssistantPanel({
    enabled: panelEnabled,
    callId: item.callId,
    isLive,
    username: user?.username,
    defaultOpen: assistantDefaultOpen,
    besideTabs: assistantOverlays === null ? null : !assistantOverlays,
  });
  const setAssistantOpen = assistant.setOpen;
  const livePanelLayout = useLivePanelLayout({ username: user?.username });
  // Whether a question has been asked in this meeting's chat on this page: the
  // guidance has most of the panel until then.
  const [chatUsed, setChatUsed] = useState(false);
  useEffect(() => setChatUsed(false), [item.callId]);
  const onQuestion = useCallback(() => setChatUsed(true), []);
  // A new value each time the viewer opens the panel: the focus goes into the composer.
  const [assistantFocusRequest, setAssistantFocusRequest] = useState(0);
  // An answer finished, or guidance arrived, while the panel was closed; shown
  // on the header button.
  const [assistantUnread, setAssistantUnread] = useState(false);
  const [guidanceUnread, setGuidanceUnread] = useState(false);
  const assistantOpenRef = useRef(assistant.open);
  assistantOpenRef.current = assistant.open;
  const assistantButtonRef = useRef(null);
  useEffect(() => {
    if (assistant.open) {
      setAssistantUnread(false);
      setGuidanceUnread(false);
    }
  }, [assistant.open]);
  useEffect(() => {
    setAssistantUnread(false);
    setGuidanceUnread(false);
  }, [item.callId]);
  const toggleAssistant = useCallback(
    (open) => {
      setAssistantOpen(open);
      if (open) setAssistantFocusRequest((previous) => previous + 1);
    },
    [setAssistantOpen],
  );
  // "/" when not typing puts the focus in the assistant's question box, opening
  // the panel if it is closed (assistant-shortcut.js); only where there is a chat.
  useEffect(() => {
    if (!panelEnabled || !assistantEnabled) return undefined;
    const onKeyDown = (event) => {
      if (!isAssistantShortcut(event)) return;
      event.preventDefault();
      toggleAssistant(true);
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [panelEnabled, assistantEnabled, toggleAssistant]);
  const closeAssistant = useCallback(
    ({ returnFocus = false } = {}) => {
      setAssistantOpen(false);
      if (returnFocus) assistantButtonRef.current?.focus();
    },
    [setAssistantOpen],
  );
  const onAnswerComplete = useCallback(() => {
    if (!assistantOpenRef.current) setAssistantUnread(true);
  }, []);

  // The meeting's notifications: guidance for the Live panel, the rest for the
  // Notifications drawer or, on a page without it, the section above the tabs
  // (notification-views.js). The meetings layout reads them for its drawer
  // and shares that copy; a page outside it (an embed, the meeting list's
  // preview) reads them here. None on a Participant's page.
  const notificationsContext = useMeetingNotificationsContext();
  const layoutNotifications =
    notificationsContext && ownerCallId && notificationsContext.callId === ownerCallId
      ? notificationsContext.notifications
      : null;
  const ownNotifications = useMeetingNotifications(livePanelEnabled && !layoutNotifications ? ownerCallId : null);
  const meetingNotifications = layoutNotifications || ownNotifications;
  const liveNotifications = livePanelView(meetingNotifications);
  const otherNotifications = drawerView(meetingNotifications);
  // The requests to be added to the participant list, which the Participants
  // section shows its owner and Admins (participant-list-requests.js).
  const listRequests = useMemo(
    () => participantListRequests(meetingNotifications?.items),
    [meetingNotifications?.items],
  );
  const seenGuidanceArrivals = useRef(0);
  useEffect(() => {
    seenGuidanceArrivals.current = 0;
  }, [item.callId]);
  useEffect(() => {
    if (liveNotifications.liveArrivals > seenGuidanceArrivals.current && !assistantOpenRef.current) {
      setGuidanceUnread(true);
    }
    seenGuidanceArrivals.current = liveNotifications.liveArrivals;
  }, [liveNotifications.liveArrivals]);

  // Answers the meeting assistant chat frame, and its requests for frames of
  // the shared screen; the embeddable chat panel uses the same two hooks.
  // The meeting playbook's quick actions, first in the chat's row of buttons at
  // the composer, for the people running the meeting (docs/meeting-playbooks.md).
  const playbook = participantMode ? null : meetingPlaybook(item);
  const playbookQuickActions = useMemo(() => quickActions(playbook), [playbook]);
  useStrandsChatBridge(item.callId, { onAnswerComplete, onQuestion });
  useChatKeyframeLinks(item.callId, participantMode ? NO_KEYFRAMES : undefined);

  // Whether the Virtual Participant's live view is shown, at the top of the
  // Transcript tab. Opened and closed from the assistant's settings menu and
  // by the assistant itself (the VNC preview subscription below).
  const [showVNCPreview, setShowVNCPreview] = useState(false);

  // How many key frames the strip has loaded. It decides whether the meeting
  // has a Screen share tab, and the tab's label.
  const [keyframes, setKeyframes] = useState({ count: 0, more: false, loaded: false });
  useEffect(() => {
    setKeyframes({ count: 0, more: false, loaded: false });
  }, [item.callId]);
  const hasKeyframes = keyframes.count > 0;
  // The meeting's whiteboards, kept current by their own subscription; held
  // here so the Live panel's status line can count them and change their
  // switch. See docs/meeting-whiteboards.md.
  const whiteboards = useMeetingWhiteboards(ownerCallId);
  // No Live tab on a Participant's page: a link to it opens the default tab.
  const [activeTab, setActiveTab] = useMeetingTab({
    inUrl: tabInUrl,
    isLive,
    callId: item.callId,
    // The meeting's own page, and a Participant's page of it.
    summaryWhenEnded: tabInUrl || participantMode,
    hasKeyframes,
    hasLive: !participantMode,
  });
  // The whiteboards' assistant switch, one for the Live tab and the status
  // line: a change made on the page is shown from the moment it is stored, and
  // the meeting's own value is followed again once it moves.
  const [boardsChosen, setBoardsChosen] = useState(undefined);
  const [boardsSwitchError, setBoardsSwitchError] = useState(null);
  useEffect(() => {
    setBoardsChosen(undefined);
    setBoardsSwitchError(null);
  }, [item.whiteboardsEnabled, item.callId]);
  const boardsAssistantOn = Boolean(
    boardsChosen ??
      (typeof item.whiteboardsEnabled === 'boolean' ? item.whiteboardsEnabled : whiteboards.whiteboardsEnabled),
  );
  const setBoardsAssistant = whiteboards.setAssistantEnabled;
  const toggleBoardsAssistant = useCallback(
    async (checked) => {
      const message = await setBoardsAssistant(checked);
      if (!message) setBoardsChosen(checked);
      setBoardsSwitchError(message || null);
      return message;
    },
    [setBoardsAssistant],
  );

  // The links between the assistant, the guidance cards and the whiteboards
  // (common/meeting-actions.js): ask the assistant about something on the
  // page, add something to a whiteboard, show a whiteboard. Each is the
  // signed-in user's own request, so the server's rules apply to it.
  const canChangeWhiteboards = !participantMode && !speakerNamesReadOnly && whiteboards.writable;
  const [assistantContext, setAssistantContext] = useState(null);
  const [pinRequest, setPinRequest] = useState(null);
  // The whiteboard the viewer last looked at or added to in this meeting: the
  // one Add to whiteboard offers first.
  const [lastWhiteboardId, setLastWhiteboardId] = useState(null);
  const [whiteboardSelect, setWhiteboardSelect] = useState(null);
  const [whiteboardNotice, setWhiteboardNotice] = useState(null);
  useEffect(() => {
    setAssistantContext(null);
    setPinRequest(null);
    setLastWhiteboardId(null);
    setWhiteboardSelect(null);
    setWhiteboardNotice(null);
  }, [item.callId]);
  const askAssistant = useCallback(
    ({ label, text, question }) => {
      if (!text) return;
      toggleAssistant(true);
      setAssistantContext({ label, text, question });
    },
    [toggleAssistant],
  );
  const openWhiteboard = useCallback(
    ({ whiteboardId, panelId }) => {
      setActiveTab(TAB_LIVE);
      // A new object each time (`at`), so asking for the same whiteboard again shows it again.
      setWhiteboardSelect({ whiteboardId, panelId, at: Date.now() });
      // On a narrow page the assistant lies over the tabs.
      if (assistantOverlays) setAssistantOpen(false);
    },
    [setActiveTab, assistantOverlays, setAssistantOpen],
  );
  useMeetingActions(ownerCallId, {
    [ASK_ASSISTANT]: assistantEnabled ? askAssistant : null,
    [ADD_TO_WHITEBOARD]: canChangeWhiteboards
      ? ({ title, text, panelTitle }) =>
          setPinRequest({
            text: title && text !== title ? `**${title}**\n\n${text}` : text,
            title: panelTitle || title,
            heading: 'Add to whiteboard',
          })
      : null,
    [OPEN_WHITEBOARD]: participantMode ? null : openWhiteboard,
  });
  const onPinAnswer = useCallback(
    ({ text }) => setPinRequest({ text, title: PINNED_ANSWERS, heading: 'Pin the answer to a whiteboard' }),
    [],
  );
  const onAskAboutPanel = useCallback(
    (board, panel) =>
      requestMeetingAction(ownerCallId, ASK_ASSISTANT, {
        label: `Whiteboard panel "${panel.Title}" (${board.Title})`,
        text: (panel.Content || '').trim() || '(This panel is empty.)',
        question:
          panel.Kind === 'mermaid'
            ? 'Explain this diagram, and tell me what the meeting said that it is missing.'
            : 'Summarize this panel, and tell me what the meeting said that it is missing.',
      }),
    [ownerCallId],
  );
  // Opening the live view also opens the tab it is on, wherever it was asked for.
  const setVncPreview = useCallback(
    (show) => {
      setShowVNCPreview(show);
      if (show) setActiveTab(TAB_TRANSCRIPT);
    },
    [setActiveTab],
  );
  const setVncPreviewRef = useRef(setVncPreview);
  setVncPreviewRef.current = setVncPreview;
  const timelineNode = useDetachedNode();

  // The Virtual Participant that joined this meeting, if one did: for the
  // platform in the header and, once its browser can be watched, the live view.
  const [meetingVp, setMeetingVp] = useState(null);
  const [loadingVP, setLoadingVP] = useState(false);
  const vpData = meetingVp?.vncReady ? meetingVp : null;

  // The meeting's one player, above the transcript (meeting-player/). It plays
  // the video recording when there is one and the audio recording otherwise,
  // and nothing while the meeting is live; the viewer can switch between them
  // when there are both. The video recording's clock against the
  // transcript's comes from the key frames (each carries both); empty until
  // the strip has loaded frames that do.
  const [clockAnchors, setClockAnchors] = useState([]);
  // The viewer's own choice of recording; null until they make one.
  const [chosenMedia, setChosenMedia] = useState(null);
  // A continued meeting is recorded in one file per capture session, each at
  // its session's place on the transcript's timeline (playbackSessions). The
  // player plays one session's recording at a time: the first, until the
  // viewer chooses another or plays on, or a seek lands in another session.
  // A meeting never continued is one session at 0.
  const [chosenSession, setChosenSession] = useState(null);
  // The video recordings the browser could not decode (onUndecodable): their
  // sessions play the audio recording instead, unless the viewer chooses the
  // video again.
  const [undecodableVideos, setUndecodableVideos] = useState([]);
  useEffect(() => {
    setClockAnchors([]);
    setChosenMedia(null);
    setChosenSession(null);
    setUndecodableVideos([]);
  }, [item.callId]);
  const sessions = useMemo(
    () => playbackSessions(item),
    [
      item.recordingUrl,
      item.videoRecordingUrl,
      item.recordingUrls,
      item.recordingUrlSessions,
      item.videoRecordingUrls,
      item.videoRecordingUrlSessions,
      item.sessions,
      item.sessionNumber,
      item.sessionOffsetSeconds,
      item.sessionStartedNumber,
    ],
  );
  const session = sessions.find((s) => s.number === chosenSession) || sessions[0];
  const sessionsRef = useRef(sessions);
  sessionsRef.current = sessions;
  const sessionRef = useRef(session);
  sessionRef.current = session;
  const anchorsOfSession = useMemo(() => sessionAnchors(session, clockAnchors), [session, clockAnchors]);
  // Without a choice, a Virtual Participant's video with no key frames to
  // line it up gives way to the audio recording (defaultMediaPreference).
  const mediaDefault = defaultMediaPreference({
    hasBoth: Boolean(session?.recordingUrl && session?.videoRecordingUrl),
    isVirtualParticipant: Boolean(meetingVp),
    framesLoaded: keyframes.loaded,
    hasAnchors: anchorsOfSession.length > 0,
  });
  const videoUndecodable = Boolean(session?.videoRecordingUrl && undecodableVideos.includes(session.videoRecordingUrl));
  const media = chooseMeetingMedia({
    recordingUrl: session?.recordingUrl,
    videoRecordingUrl: session?.videoRecordingUrl,
    isLive,
    prefer: chosenMedia || (videoUndecodable ? 'audio' : mediaDefault.prefer),
  });
  let audioDefaultReason = null;
  if (media?.kind === 'audio' && videoUndecodable) audioDefaultReason = VIDEO_FALLBACK_NOTICE;
  else if (!chosenMedia && media?.kind === 'audio') audioDefaultReason = mediaDefault.reason;
  const mediaKind = media?.kind || null;
  const canPlayRecording = Boolean(media);
  const playerRef = useRef(null);
  const playback = usePlaybackStore();

  const onClockAnchors = useCallback((anchors) => {
    setClockAnchors((previous) => (sameAnchors(previous, anchors) ? previous : anchors));
  }, []);
  const clock = useMemo(() => sessionClock(mediaKind, session, clockAnchors), [mediaKind, session, clockAnchors]);
  const clockRef = useRef(clock);
  clockRef.current = clock;
  // Set by a request that changes the recording, and carried out once the new
  // one is shown (see the effect on media?.url below).
  const pendingSwitchRef = useRef(null);

  /**
   * Move the player to a time on the transcript's clock (or to a key frame's
   * own place in the video recording), and play from there when `play`. A
   * time in another capture session's part of the transcript switches to that
   * session's recording first.
   */
  const seekPlayer = useCallback(
    ({ transcriptSeconds = null, frame = null, play = false }) => {
      const player = playerRef.current;
      if (!player || !mediaKind) return;
      const at = frame ? Number(frame.Timestamp) : transcriptSeconds;
      const target = sessionAtTranscript(sessionsRef.current, at);
      if (target && sessionRef.current && target.number !== sessionRef.current.number) {
        pendingSwitchRef.current = { seconds: at, frame, playing: play };
        setChosenSession(target.number);
        return;
      }
      const seconds = frame
        ? recordingSecondsForFrame(frame, { kind: mediaKind, clock: clockRef.current })
        : toRecordingSeconds(clockRef.current, transcriptSeconds);
      player.seek(seconds, { play });
    },
    [mediaKind],
  );

  // Requests from the key frame strip, the chapters and the summary's slides:
  // move the transcript to a time, and the player with it. `at` makes a
  // repeated request distinct. `reveal` is an explicit "show me": it opens the
  // Transcript tab, where the player is. Without it the transcript and the
  // player are only moved, ready for when the tab is next opened, and nothing
  // plays out of sight.
  const [transcriptScrollRequest, setTranscriptScrollRequest] = useState(null);
  const [frameSelectRequest, setFrameSelectRequest] = useState(null);
  const showInTranscript = useCallback(
    (seconds, { reveal = false } = {}) => {
      setTranscriptScrollRequest({ seconds, at: Date.now() });
      seekPlayer({ transcriptSeconds: seconds, play: false });
      if (reveal) setActiveTab(TAB_TRANSCRIPT);
    },
    [setActiveTab, seekPlayer],
  );
  // "Play recording from here" on a key frame (reveal), or a frame selected in
  // the strip (no reveal: positioned, not played).
  const playRecordingFrom = useCallback(
    (frame, { reveal = false } = {}) => {
      if (reveal) {
        setTranscriptScrollRequest({ seconds: Number(frame?.Timestamp) || 0, at: Date.now() });
        setActiveTab(TAB_TRANSCRIPT);
      }
      seekPlayer({ frame, play: reveal });
    },
    [setActiveTab, seekPlayer],
  );
  // A slide named in the summary: open the Screen share tab at its frame, and
  // move the player to it for when the recording is played from there.
  const showKeyframe = useCallback(
    (frameId) => {
      setFrameSelectRequest({ frameId, at: Date.now() });
      setActiveTab(TAB_SCREEN_SHARE);
      const seconds = frameIdSeconds(frameId);
      if (seconds !== null) {
        setTranscriptScrollRequest({ seconds, at: Date.now() });
        seekPlayer({ transcriptSeconds: seconds, play: false });
      }
    },
    [setActiveTab, seekPlayer],
  );
  // "Show in transcript" under a frame the assistant showed: as the same
  // action on the Screen share tab, from the time in the frame's id. Where the
  // panel lies over the page, it is closed so the transcript can be seen; the
  // remembered choice is left as it was.
  const assistantOverlaysRef = useRef(assistantOverlays);
  assistantOverlaysRef.current = assistantOverlays;
  const showChatFrameInTranscript = useCallback(
    (frameId) => {
      const seconds = frameIdSeconds(frameId);
      if (seconds === null) return;
      showInTranscript(seconds, { reveal: true });
      if (assistantOverlaysRef.current) setAssistantOpen(false, { remember: false });
    },
    [showInTranscript, setAssistantOpen],
  );
  const onFramesChange = useCallback(({ count, more, loaded }) => {
    setKeyframes((previous) =>
      previous.count === count && previous.more === more && previous.loaded === Boolean(loaded)
        ? previous
        : { count, more, loaded: Boolean(loaded) },
    );
  }, []);
  // The key frames the Screen share tab counts, which the player marks on its
  // seek bar as screen shares beside the chapters.
  const [screenShares, setScreenShares] = useState([]);
  useEffect(() => {
    setScreenShares([]);
  }, [item.callId]);
  const onScreenShares = useCallback((frames) => {
    setScreenShares((previous) =>
      previous.length === frames.length &&
      previous.every(
        (f, i) =>
          f.FrameId === frames[i].FrameId && f.Title === frames[i].Title && f.VideoOffset === frames[i].VideoOffset,
      )
        ? previous
        : frames,
    );
  }, []);

  // Chapters from the summary, on the transcript's clock.
  const chapters = useMemo(() => chaptersFromSummary(item.callSummaryText), [item.callSummaryText]);
  // A chapter selected on the Summary tab: the Transcript tab at that time, the
  // recording playing from it.
  const selectChapter = useCallback(
    (chapter) => {
      showInTranscript(chapter.seconds, { reveal: true });
      seekPlayer({ transcriptSeconds: chapter.seconds, play: true });
    },
    [showInTranscript, seekPlayer],
  );
  // A line of the transcript: play from its start.
  const playFromTranscript = useCallback(
    (seconds) => seekPlayer({ transcriptSeconds: seconds, play: true }),
    [seekPlayer],
  );
  // The Details tab's "Play" on a recording: the Transcript tab, playing that
  // recording from where the player is. `sessionNumber` names one capture
  // session's recording, of a meeting with more than one, which is played
  // from the session's start.
  const playOnTranscriptTab = useCallback(
    (kind, sessionNumber = null) => {
      setActiveTab(TAB_TRANSCRIPT);
      const target = sessionsRef.current.find((s) => s.number === sessionNumber);
      const state = playback.get();
      const where = state.engaged ? state.seconds : 0;
      const seconds = target ? target.offset : where;
      if ((target && target.number !== sessionRef.current?.number) || (kind && kind !== mediaKind)) {
        // Played once the other recording has loaded.
        pendingSwitchRef.current = { seconds, playing: true };
        if (target) setChosenSession(target.number);
        if (kind) setChosenMedia(kind);
        return;
      }
      playerRef.current?.seek(toRecordingSeconds(clockRef.current, seconds), { play: true });
    },
    [setActiveTab, playback, mediaKind],
  );
  // A change of recording -- chosen, or the default settling -- keeps the
  // place. Read here, while rendering: the player resets the position when
  // its recording changes, and its effects run before this component's.
  const shownMediaRef = useRef({ callId: item.callId, url: media?.url });
  if (shownMediaRef.current.url !== media?.url) {
    const { seconds, playing, engaged } = playback.get();
    const sameMeeting = shownMediaRef.current.callId === item.callId;
    if (!sameMeeting) {
      pendingSwitchRef.current = null;
    } else if (!pendingSwitchRef.current && engaged && shownMediaRef.current.url) {
      pendingSwitchRef.current = { seconds, playing };
    }
    shownMediaRef.current = { callId: item.callId, url: media?.url };
  }
  useEffect(() => {
    const pending = pendingSwitchRef.current;
    pendingSwitchRef.current = null;
    if (pending) seekPlayer({ transcriptSeconds: pending.seconds, frame: pending.frame, play: pending.playing });
  }, [media?.url]);

  // The session's video could not be decoded: its audio recording, from the
  // same place on the transcript, playing if the video was. A viewer's choice
  // of the video gives way, and can be made again.
  const playAudioInstead = useCallback((at) => {
    const url = sessionRef.current?.videoRecordingUrl;
    if (!url) return;
    pendingSwitchRef.current = at
      ? { seconds: toTranscriptSeconds(clockRef.current, at.seconds), playing: at.playing }
      : null;
    setUndecodableVideos((previous) => (previous.includes(url) ? previous : [...previous, url]));
    setChosenMedia((previous) => (previous === 'video' ? null : previous));
  }, []);

  // The session selector: that session's recording, from its start, playing
  // if the player was.
  const selectSession = useCallback(
    (id) => {
      const target = sessionsRef.current.find((s) => String(s.number) === id);
      if (!target || target.number === sessionRef.current?.number) return;
      pendingSwitchRef.current = { seconds: target.offset, playing: playback.get().playing };
      setChosenSession(target.number);
    },
    [playback],
  );
  // A session's recording played to its end: on to the next session's.
  const playNextSession = useCallback(() => {
    const next = nextSession(sessionsRef.current, sessionRef.current);
    if (!next) return;
    pendingSwitchRef.current = { seconds: next.offset, playing: true };
    setChosenSession(next.number);
  }, []);
  const attributeSessions = useMemo(
    () =>
      sessions.length > 1
        ? sessions.map((s, i) => ({ ...s, label: sessionLabel(sessions, s), name: `session ${i + 1}` }))
        : [],
    [sessions],
  );
  const sessionOptions = useMemo(
    () => sessions.map((s) => ({ id: String(s.number), label: sessionLabel(sessions, s) })),
    [sessions],
  );
  // The seek bar marks what falls within the recording being played.
  const sessionChapters = useMemo(
    () => withinSession(chapters, session, (chapter) => chapter.seconds),
    [chapters, session],
  );
  const sessionScreenShares = useMemo(
    () => withinSession(screenShares, session, (share) => share.Timestamp),
    [screenShares, session],
  );

  // Nothing plays out of sight: leaving the Transcript tab pauses the player.
  useEffect(() => {
    if (activeTab !== TAB_TRANSCRIPT) playerRef.current?.pause();
  }, [activeTab]);

  // Space plays or pauses, Left and Right move 5 seconds: on the Transcript
  // tab, with a recording, while focus is on nothing in particular or within
  // this panel and not in a field (playerShortcut). Within this panel, so the
  // meeting list's split panel does not take the keys of the list beside it.
  const panelRef = useRef(null);
  useEffect(() => {
    if (activeTab !== TAB_TRANSCRIPT || !mediaKind) return undefined;
    const onKeyDown = (event) => {
      const { target } = event;
      const inPanel = target === document.body || panelRef.current?.contains(target);
      const action = inPanel ? playerShortcut(event) : null;
      const player = playerRef.current;
      if (!action || !player) return;
      event.preventDefault();
      if (action === 'toggle') player.toggle();
      if (action === 'back') player.nudge(-SEEK_STEP_SECONDS);
      if (action === 'forward') player.nudge(SEEK_STEP_SECONDS);
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [activeTab, mediaKind]);

  // Fetch Virtual Participant data for this call
  useEffect(() => {
    const fetchVPData = async () => {
      if (!ownerCallId) return;

      try {
        setLoadingVP(true);
        const result = await client.graphql({ query: listVirtualParticipants });

        const vps = result.data.listVirtualParticipants || [];
        const matchingVP = vps.find((vp) => vp.CallId === item.callId);
        setMeetingVp(matchingVP || null);
        if (matchingVP) logger.info('Found VP for call:', matchingVP);
      } catch (error) {
        logger.error('Error fetching VP data:', error);
        setMeetingVp(null);
      } finally {
        setLoadingVP(false);
      }
    };

    fetchVPData();
  }, [ownerCallId]);

  // Subscribe to VP updates
  useEffect(() => {
    if (!meetingVp?.id) return undefined;

    const subscription = client.graphql({ query: onUpdateVirtualParticipant }).subscribe({
      next: (message) => {
        const updated = message?.data?.onUpdateVirtualParticipant;
        if (updated && updated.id === meetingVp.id) {
          setMeetingVp((prev) => mergeMeetingVpUpdate(prev, updated));
          logger.info('VP updated:', updated);
        }
      },
      error: (err) => logger.error('VP subscription error:', err),
    });

    return () => subscription.unsubscribe();
  }, [meetingVp?.id]);

  // Subscribe to VNC preview control from agent
  useEffect(() => {
    if (!ownerCallId) return undefined;

    const subscription = client
      .graphql({
        query: `
        subscription OnVNCPreviewToggle($callId: ID!) {
          onVNCPreviewToggle(CallId: $callId) {
            CallId
            Action
            Success
            RequestedBy
          }
        }
      `,
        variables: { callId: ownerCallId },
      })
      .subscribe({
        next: (message) => {
          const control = message?.data?.onVNCPreviewToggle;
          if (control) {
            if (control.Success) {
              const shouldShow = control.Action === 'open';
              setVncPreviewRef.current(shouldShow);
              logger.info(`VNC preview ${control.Action} by ${control.RequestedBy || 'agent'}`);
            }
          }
        },
        error: (err) => {
          logger.error('VNC control subscription error:', err);
        },
      });

    return () => {
      subscription.unsubscribe();
    };
  }, [ownerCallId]);

  // The header's figures. The length is read from the transcript as well as
  // from the stored value (see meetingDurationMillis), and the downloads carry
  // the same figure the page shows.
  const durationMillis = meetingDurationMillis(item, transcriptSegmentsForCall);
  const displayItem = useMemo(
    () => ({ ...item, conversationDurationTimeStamp: formatDurationClock(durationMillis) }),
    [item, durationMillis],
  );
  const platform = platformLabel(meetingVp?.meetingPlatform);
  const roster = buildSpeakerRoster(transcriptSegmentsForCall, speakerIdentities, item.remoteParticipantName, {
    captureSource: item.captureSource,
  });
  // The header names the speakers the transcript's lines carry: through the
  // meeting's speaker modes, so a name shown as one person is one speaker
  // however many voices it has, and a name shown as several people is one per
  // voice. Recomputed on every render, so a mode or a name arriving through
  // the meeting's subscription reaches the header with the transcript.
  const speakers = headerSpeakers(
    speakerDisplayRows(
      roster,
      speakerIdentities,
      speakerGroups(transcriptSegmentsForCall, speakerIdentities),
      item.remoteParticipantName,
    ),
  );
  // A speaker chosen in the header, opened in the Speakers panel on the
  // Details tab. Kept as a request until the panel has carried it out, like
  // the consent record's.
  const [speakerFocusRequest, setSpeakerFocusRequest] = useState(null);
  const showSpeaker = useCallback(
    (key) => {
      setActiveTab(TAB_DETAILS);
      setSpeakerFocusRequest({ key, at: Date.now() });
    },
    [setActiveTab],
  );

  // The consent record is shown on the Details tab when consent was enforced
  // for the meeting (or could not be read); the header's indicator and the
  // paused-transcription alert open it, or the consent setting when it was off.
  const showConsentRecordPanel = participantMode
    ? Boolean(meetingConsent.consent)
    : Boolean(meetingConsent.error) || consentEnforced(meetingConsent.consent?.Mode);
  const [consentScrollRequest, setConsentScrollRequest] = useState(null);
  const showConsent = useCallback(() => {
    setActiveTab(TAB_DETAILS);
    setConsentScrollRequest({ at: Date.now() });
  }, [setActiveTab]);
  useEffect(() => {
    if (!consentScrollRequest || activeTab !== TAB_DETAILS) return;
    const target =
      document.getElementById(showConsentRecordPanel ? CONSENT_RECORD_ID : CONSENT_SETTING_ID) ||
      document.getElementById(CONSENT_SETTING_ID);
    target?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
    setConsentScrollRequest(null);
  }, [consentScrollRequest, activeTab, showConsentRecordPanel]);
  const cost = useCallCost(
    ownerCallId,
    `${item.recordingStatusLabel || ''}|${(item.callSummaryText || '').length}|${item.callSummaryState || ''}`,
  );
  // Live guidance's status for the Live panel's feed and the Live tab: the
  // checks it runs and when it last read the meeting (docs/live-guidance.md).
  const guidanceStatus = useGuidanceStatus(ownerCallId, {
    active: isLive && item.guidanceEnabled === true,
    refreshKey: `${item.guidanceEnabled === true}|${playbook?.SkillId || ''}`,
  });
  // While the meeting is in progress the estimate grows with each run of live
  // guidance and the whiteboards' assistant: read again every two minutes
  // while the Live panel shows it.
  const refreshCost = cost.refresh;
  useEffect(() => {
    if (!isLive || !ownerCallId || !assistant.open) return undefined;
    const timer = setInterval(refreshCost, COST_REFRESH_MS);
    return () => clearInterval(timer);
  }, [isLive, ownerCallId, assistant.open, refreshCost]);

  // Which part of the status line has its control open in place.
  const [statusOpen, setStatusOpen] = useState(null);
  useEffect(() => setStatusOpen(null), [item.callId]);
  // What a playbook chosen from the status line did, said under the line for a
  // few seconds (STATUS_NOTICE_MS) rather than over the guidance, and the
  // focus put back on the line's playbook part.
  const [statusNoticeAt, setStatusNoticeAt] = useState(null);
  const [statusFocus, setStatusFocus] = useState(null);
  useEffect(() => setStatusNoticeAt(null), [item.callId]);

  // A control the Live panel's status line or feed points to: its tab is
  // shown and the control is scrolled into view and marked for a moment.
  const [controlRequest, setControlRequest] = useState(null);
  const showControl = useCallback(
    (tab, elementId) => {
      setActiveTab(tab);
      setControlRequest({ elementId, tab, at: Date.now() });
      // On a narrow page the panel lies over the tabs.
      if (assistantOverlays) setAssistantOpen(false, { remember: false });
    },
    [setActiveTab, assistantOverlays, setAssistantOpen],
  );
  useEffect(() => {
    if (!controlRequest || activeTab !== controlRequest.tab) return undefined;
    const target = document.getElementById(controlRequest.elementId);
    setControlRequest(null);
    if (!target) return undefined;
    target.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
    target.classList.add('live-control-highlight');
    const timer = setTimeout(() => target.classList.remove('live-control-highlight'), 2000);
    return () => clearTimeout(timer);
  }, [controlRequest, activeTab]);

  // What the Live panel's status line says.
  const updatingBoards =
    isLive && boardsAssistantOn ? whiteboards.items.filter((board) => board.AssistantUpdates !== false).length : 0;
  // A moment after the assistant changed a whiteboard while the page was open,
  // the Live tab's live mark pulses.
  const latestAssistantUpdate = whiteboards.items
    .filter((board) => board.UpdatedBy === ASSISTANT_UPDATED_BY)
    .reduce((latest, board) => (board.UpdatedAt > latest ? board.UpdatedAt : latest), '');
  const boardsJustUpdated = useJustChanged(latestAssistantUpdate, item.callId);
  // The part of the status line that has no control of its own leads to it.
  const onStatusSelect = (part) => {
    if (part === 'cost') showControl(TAB_DETAILS, COST_PANEL_ID);
  };

  // The summary's sections that the Summary tab shows in their own place: the
  // chapters as the clickable list, and the agenda coverage under the agenda.
  // Each is left in the summary when there is nothing to show it in instead.
  const agendaItems = parseAgendaItems(item.agenda);
  const agendaCoverage = getSummarySection(item.callSummaryText, 'AGENDA COVERAGE');
  const coverageSaysNoAgenda = /^\s*no agenda was set/i.test(agendaCoverage || '');
  const omitSections = [
    ...(chapters.length ? ['CHAPTERS'] : []),
    ...(agendaCoverage !== null && (agendaItems.length || coverageSaysNoAgenda) ? ['AGENDA COVERAGE'] : []),
  ];

  const showVnc = showVNCPreview && vpData && vpData.vncReady && isLive;
  const sideColumn = chapters.length > 0 || agendaItems.length > 0;

  const agendaProps = {
    item,
    onSave: sendUpdateCallAgenda ? (text) => sendUpdateCallAgenda(item.callId, text, user?.username) : undefined,
    onDerive: sendDeriveCallAgenda ? () => sendDeriveCallAgenda(item.callId) : undefined,
    readOnly: speakerNamesReadOnly,
    compactWhenEmpty: true,
    coverage: agendaItems.length && !coverageSaysNoAgenda ? agendaCoverage : null,
  };
  // eslint-disable-next-line react/jsx-props-no-spreading
  const agendaPanel = <AgendaPanel {...agendaProps} />;

  // The agenda again at the top of the Transcript tab while the meeting is
  // live, where it is followed: one part of the one-line LivePreparationStrip,
  // with the checklist, which opens in full from there (which of them are open
  // is remembered for the user). A meeting without an agenda shows the part
  // when the viewer can change it. Once the meeting is over the agenda is on
  // the Summary tab only, beside the summary's coverage of it.
  const canChangeAgenda = !speakerNamesReadOnly && Boolean(sendUpdateCallAgenda || sendDeriveCallAgenda);
  const showTranscriptAgenda = isLive && (agendaItems.length > 0 || canChangeAgenda);
  const agendaOpenLive = isLive && preparationOpen?.agenda === true;
  const transcriptAgenda =
    showTranscriptAgenda && agendaOpenLive ? (
      <AgendaPanel
        // eslint-disable-next-line react/jsx-props-no-spreading
        {...agendaProps}
        // Opened from the strip, an empty agenda is a section that folds back into it.
        compactWhenEmpty={false}
        collapsible
        expanded
        onExpandedChange={(open) => setPreparationPart('agenda', open)}
      />
    ) : null;

  // The meeting's preparation: labels and audience, meeting context and
  // checklist. Editable by the people who can change the agenda, and each part
  // is hidden when it is empty and the viewer cannot change it. See
  // docs/meeting-context-and-checklist.md.
  const savePreparation = sendUpdateMeetingPreparation
    ? (kind, input) => sendUpdateMeetingPreparation(item.callId, kind, input)
    : undefined;
  const meetingLabels = (
    <MeetingLabels
      item={item}
      readOnly={speakerNamesReadOnly}
      onSaveLabels={savePreparation ? (labels) => savePreparation('labels', { Labels: labels }) : undefined}
      onSaveAudience={savePreparation ? (audience) => savePreparation('audience', { Audience: audience }) : undefined}
    />
  );
  const contextPanel = (
    <MeetingContextPanel
      item={item}
      readOnly={speakerNamesReadOnly}
      onSave={savePreparation ? (text) => savePreparation('meetingContext', { MeetingContext: text }) : undefined}
    />
  );
  const checklistProps = {
    item,
    readOnly: speakerNamesReadOnly,
    onSaveList: savePreparation
      ? (definitions, reset) => savePreparation('checklist', { Checklist: definitions, ResetStatuses: reset })
      : undefined,
    onUpdateItem: savePreparation
      ? (itemId, change) => savePreparation('checklistItem', { ItemId: itemId, ...change })
      : undefined,
    // Evidence is a time in the meeting: open the transcript there.
    onShowTime: (seconds) => showInTranscript(seconds, { reveal: true }),
  };
  const hasChecklist = Array.isArray(item.checklist) && item.checklist.length > 0;
  // Live guidance, on the Live tab. See docs/live-guidance.md.
  const toggleGuidance = savePreparation
    ? (enabled) => savePreparation('guidance', { GuidanceEnabled: enabled })
    : undefined;
  const liveGuidancePanel = (
    <LiveGuidancePanel
      item={item}
      readOnly={speakerNamesReadOnly}
      isLive={isLive}
      onToggle={toggleGuidance}
      onRequestDigest={sendRequestMeetingDigest ? () => sendRequestMeetingDigest(item.callId) : undefined}
      notifications={liveNotifications}
      playbook={playbook}
      status={guidanceStatus.status}
      isAdmin={!!isAdminUser}
    />
  );
  // The meeting playbook, chosen by the meeting's owner or an Admin; others who
  // can see the meeting see which one it runs. One choosing for the Live tab's
  // panel and the status line, whose dialogs are rendered below; a change
  // made from the status line opens its popover again to say what it did.
  // See docs/meeting-playbooks.md.
  const canChoosePlaybook =
    !participantMode &&
    Boolean(savePreparation) &&
    (!!isAdminUser || (!!user?.username && item.owner === user.username));
  const playbookControl = useMeetingPlaybook({
    item,
    isLive,
    canChoose: canChoosePlaybook,
    onApply: (input) => savePreparation('playbook', input),
    onApplied: (from) => {
      if (from === FROM_STATUS) {
        setStatusNoticeAt(Date.now());
        setStatusFocus({ id: 'playbook', at: Date.now() });
      }
    },
  });
  const statusNoticeType = statusNoticeAt ? playbookControl.notice?.type : null;
  useEffect(() => {
    if (!statusNoticeAt) return undefined;
    const timer = setTimeout(
      () => setStatusNoticeAt(null),
      statusNoticeType === 'success' ? STATUS_NOTICE_MS : STATUS_NOTICE_WARNING_MS,
    );
    return () => clearTimeout(timer);
  }, [statusNoticeAt, statusNoticeType]);
  const liveStatus = statusParts({
    playbookName: playbook?.SkillId ? playbook.DisplayName || playbook.Name || '' : '',
    canChoosePlaybook,
    boards: whiteboards.items.length,
    updatingBoards,
    boardsAssistantOn,
    canChangeBoards: canChangeWhiteboards && whiteboards.assistantAvailable,
    guidanceEnabled: item.guidanceEnabled === true,
    isLive,
    costText: cost.estimate?.RecordCount ? costSummaryText(cost, { short: true }) : '',
  });
  // Each part's control, opened in place under the status line.
  const renderStatusControl = (part, { close }) => {
    if (part === 'playbook') {
      return (
        <PlaybookStatusControl
          control={playbookControl}
          onShowOnTab={() => showControl(TAB_LIVE, PLAYBOOK_SETTING_ID)}
          close={close}
        />
      );
    }
    if (part === 'guidance') {
      return (
        <GuidanceStatusControl
          enabled={item.guidanceEnabled === true}
          isLive={isLive}
          readOnly={speakerNamesReadOnly}
          onToggle={toggleGuidance}
          notifications={liveNotifications}
          onShowOnTab={() => showControl(TAB_LIVE, GUIDANCE_SETTING_ID)}
          close={close}
        />
      );
    }
    if (part === 'whiteboards') {
      return (
        <WhiteboardsStatusControl
          count={whiteboards.items.length}
          assistantOn={boardsAssistantOn}
          canChange={canChangeWhiteboards}
          available={whiteboards.assistantAvailable}
          isLive={isLive}
          onToggle={toggleBoardsAssistant}
          error={boardsSwitchError}
          onShowOnTab={() => showControl(TAB_LIVE, WHITEBOARDS_SECTION_ID)}
          close={close}
        />
      );
    }
    return null;
  };
  // eslint-disable-next-line react/jsx-props-no-spreading
  const checklistPanel = <ChecklistPanel {...checklistProps} />;
  // The checklist again at the top of the Transcript tab while the meeting is
  // live, as the agenda is, and on the Summary tab only once it is over.
  const canChangeChecklist = !speakerNamesReadOnly && Boolean(savePreparation);
  const showTranscriptChecklist = isLive && (hasChecklist || canChangeChecklist);
  const checklistOpenLive = isLive && preparationOpen?.checklist === true;
  const transcriptChecklist =
    showTranscriptChecklist && checklistOpenLive ? (
      <ChecklistPanel
        // eslint-disable-next-line react/jsx-props-no-spreading
        {...checklistProps}
        collapsible
        expanded
        onExpandedChange={(open) => setPreparationPart('checklist', open)}
      />
    ) : null;
  // The folded parts while the meeting is live: a Participant's page has no checklist.
  const preparationStripParts = isLive
    ? [
        ...(showTranscriptAgenda && !agendaOpenLive
          ? [
              agendaStripPart({
                items: agendaItems,
                statuses: agendaCoverageStatuses(agendaProps.coverage, agendaItems),
                canChange: canChangeAgenda,
              }),
            ]
          : []),
        ...(!participantMode && showTranscriptChecklist && !checklistOpenLive
          ? [checklistStripPart({ items: (item.checklist || []).filter(Boolean), canChange: canChangeChecklist })]
          : []),
      ]
    : [];

  // The owner's preparation panels: not on a Participant's page.
  const ownerPanels = !participantMode;
  // The links to the tab's sections below the summary, in the order they
  // appear, and only for those it shows (each panel's own rule for rendering
  // nothing, repeated here). An empty agenda is a line above the summary, in
  // view beside the links, and has none.
  const sectionTarget = (key, content) => (
    <div id={SUMMARY_TAB_SECTION_IDS[key]} className="summary-tab-target" tabIndex={-1}>
      {content}
    </div>
  );
  const pageLink = (key, label) => ({ label, targetId: SUMMARY_TAB_SECTION_IDS[key] });
  const hasMeetingContext = typeof item.meetingContext === 'string' && Boolean(item.meetingContext.trim());
  const showContextPanel = ownerPanels && (hasMeetingContext || (Boolean(savePreparation) && !speakerNamesReadOnly));
  const showChecklistPanel = ownerPanels && ((item.checklist || []).filter(Boolean).length > 0 || canChangeChecklist);
  const summaryPageLinks = [
    ...(sideColumn && chapters.length ? [pageLink('chapters', 'Chapters')] : []),
    ...(agendaItems.length ? [pageLink('agenda', 'Agenda')] : []),
    ...(showContextPanel ? [pageLink('meetingContext', 'Meeting context')] : []),
    ...(showChecklistPanel ? [pageLink('checklist', 'Checklist')] : []),
    ...(enableSentimentAnalysis ? [pageLink('sentiment', 'Meeting Sentiment Analysis')] : []),
  ];
  const summaryTab = (
    <SpaceBetween size="l">
      {ownerPanels && meetingLabels}
      {!agendaItems.length && agendaPanel}
      <Grid
        gridDefinition={
          sideColumn ? [{ colspan: { default: 12, m: 8 } }, { colspan: { default: 12, m: 4 } }] : [{ colspan: 12 }]
        }
      >
        <CallSummary
          item={displayItem}
          // Conditional on the context actually supplying the writer. Three
          // separate components build the calls context by enumerating its
          // fields, and a control wired to a missing one would render and then
          // throw on the click rather than not being offered.
          onSave={sendUpdateCallSummary ? saveCallSummary : undefined}
          onRegenerate={sendRegenerateCallSummary ? regenerateCallSummaryForItem : undefined}
          readOnly={speakerNamesReadOnly}
          omitSections={omitSections}
          // The slides the summary names are shown as their thumbnails, read
          // once their section is opened; a click shows one on the Screen
          // share tab when the meeting has one, and otherwise opens it full size.
          // A Participant reads no key frames: the slides are named as text.
          keyframes={participantMode ? 'text' : 'image'}
          onKeyframeSelect={hasKeyframes ? showKeyframe : undefined}
          summaryProfiles={participantMode ? undefined : summaryProfiles}
          onSummaryProfileChange={
            savePreparation
              ? (name) => savePreparation('summaryProfile', { SummaryProfile: name === 'default' ? null : name })
              : undefined
          }
          pageLinks={summaryPageLinks}
        />
        {sideColumn && (
          <SpaceBetween size="l">
            {chapters.length > 0 &&
              sectionTarget(
                'chapters',
                <MeetingChapters chapters={chapters} onSelect={selectChapter} canPlayRecording={canPlayRecording} />,
              )}
            {agendaItems.length > 0 && sectionTarget('agenda', agendaPanel)}
          </SpaceBetween>
        )}
      </Grid>
      {showContextPanel && sectionTarget('meetingContext', contextPanel)}
      {showChecklistPanel && sectionTarget('checklist', checklistPanel)}
      {enableSentimentAnalysis &&
        sectionTarget(
          'sentiment',
          <Grid gridDefinition={[{ colspan: 12 }]}>
            <CallStatsContainer
              item={item}
              callTranscriptPerCallId={callTranscriptPerCallId}
              collapseSentiment={collapseSentiment}
              setCollapseSentiment={setCollapseSentiment}
            />
          </Grid>,
        )}
    </SpaceBetween>
  );

  const transcript = (
    <SpaceBetween size="l">
      {/* The Virtual Participant's live view, while the meeting runs and it has been opened. */}
      {showVnc && (
        <VNCViewer
          vpId={vpData.id}
          vncEndpoint={vpData.vncEndpoint}
          status={vpData.status}
          manualActionType={vpData.manualActionType}
          manualActionMessage={vpData.manualActionMessage}
          manualActionTimeoutSeconds={vpData.manualActionTimeoutSeconds}
          manualActionStartTime={vpData.manualActionStartTime}
          compact
          onOpenNewTab={() => window.open(`#/virtual-participant/${vpData.id}`, '_blank')}
          showHeader
        />
      )}
      <LivePreparationStrip parts={preparationStripParts} onOpen={(part) => setPreparationPart(part, true)} />
      {transcriptAgenda}
      {/* The playbook and live guidance are in the Live panel's status line while
          the meeting is followed here, with their panels on the Live tab. */}
      {ownerPanels && transcriptChecklist}
      <CallTranscriptContainer
        item={item}
        player={
          media ? (
            <MeetingPlayer
              controllerRef={playerRef}
              kind={media.kind}
              url={media.url}
              clock={clock}
              chapters={sessionChapters}
              screenShares={sessionScreenShares}
              store={playback}
              alternative={media.alternative}
              onSwitch={setChosenMedia}
              hint={audioDefaultReason}
              sessions={sessionOptions}
              sessionId={session ? String(session.number) : null}
              onSessionChange={selectSession}
              onEnded={playNextSession}
              onUndecodable={playAudioInstead}
              sign={signRecording}
            />
          ) : null
        }
        playback={media ? playback : null}
        onSeek={media ? playFromTranscript : null}
        setToolsOpen={setToolsOpen}
        callTranscriptPerCallId={callTranscriptPerCallId}
        translateClient={translateClient}
        enableSentimentAnalysis={enableSentimentAnalysis}
        speakerIdentities={speakerIdentities}
        onRenameSpeaker={handleRenameSpeaker}
        onSaveSpeakerIdentities={sendUpdateSpeakerIdentities ? saveSpeakerIdentities : undefined}
        readOnly={speakerNamesReadOnly}
        scrollRequest={transcriptScrollRequest}
        active={activeTab === TAB_TRANSCRIPT}
      />
    </SpaceBetween>
  );

  // A Participant's Details tab: the names on the participant list and the
  // consent record, which is all of the meeting's details they are sent.
  const participantNames = participantMeeting?.participantNames || [];
  const participantDetails = (
    <SpaceBetween size="l">
      <Container header={<Header variant="h4">Participants</Header>}>
        {participantNames.length > 0 ? (
          <ul aria-label="Participants">
            {participantNames.map((name) => (
              <li key={name}>{name}</li>
            ))}
          </ul>
        ) : (
          <Box color="text-status-inactive">The meeting has no participant list.</Box>
        )}
      </Container>
      {showConsentRecordPanel ? (
        <div id={CONSENT_RECORD_ID}>
          <ConsentPanel state={meetingConsent} transcriptDeleted={!!item.transcriptDeletedAt} />
        </div>
      ) : (
        <Container header={<Header variant="h4">Consent</Header>}>
          <Box color="text-status-inactive">No consent was asked for in this meeting.</Box>
        </Container>
      )}
    </SpaceBetween>
  );

  const details = participantMode ? (
    participantDetails
  ) : (
    <SpaceBetween size="l">
      <MeetingAttributes
        item={item}
        durationMillis={durationMillis}
        platform={platform}
        onPlay={canPlayRecording ? playOnTranscriptTab : undefined}
        audioDefaultReason={audioDefaultReason}
        sessions={attributeSessions}
        sign={signRecording}
      />
      <CaptureContextPanel
        item={item}
        vp={meetingVp}
        platform={platform}
        roster={roster}
        languages={meetingLanguages(item.detectedLanguages, transcriptSegmentsForCall)}
        consentState={meetingConsent}
        onShowConsentRecord={showConsentRecordPanel ? showConsent : undefined}
      />
      {/* The participant list: names for everyone who can see the meeting;
          account status, accounts and changes for its owner and Admins only
          (not the people it is shared with). */}
      <MeetingParticipants
        participants={item.participants}
        callId={item.callId}
        canManage={!!isAdminUser || (!!user?.username && item.owner === user.username)}
        isOwner={!!user?.username && item.owner === user.username}
        isAdmin={!!isAdminUser}
        owner={item.owner}
        requests={listRequests}
        onSave={
          savePreparation
            ? (participants) => savePreparation('participants', { Participants: participants })
            : undefined
        }
      />
      <SpeakerIdentitiesPanel
        item={item}
        segments={transcriptSegmentsForCall}
        setToolsOpen={setToolsOpen}
        onSave={saveSpeakerIdentities}
        onIdentify={identifySpeakers}
        readOnly={speakerNamesReadOnly}
        isLive={isLive}
        onMeetingEnded={onRefreshMeeting}
        focusRequest={speakerFocusRequest}
        active={activeTab === TAB_DETAILS}
      />
      {showConsentRecordPanel && (
        <div id={CONSENT_RECORD_ID}>
          <ConsentPanel
            state={meetingConsent}
            canEdit={!speakerNamesReadOnly}
            isOwner={!!user?.username && item.owner === user.username}
            isAdmin={!!isAdminUser}
            transcriptDeleted={!!item.transcriptDeletedAt}
          />
        </div>
      )}
      <div id={COST_PANEL_ID}>
        <CallCostPanel callId={item.callId} state={cost} />
      </div>
    </SpaceBetween>
  );

  // The Live tab: running the meeting, from the top its playbook, live
  // guidance and whiteboards. The status line in the Live panel opens the
  // same controls in place.
  const liveTab = (
    <SpaceBetween size="l">
      <div id={PLAYBOOK_SETTING_ID}>
        <MeetingPlaybookPanel control={playbookControl} />
      </div>
      <div id={GUIDANCE_SETTING_ID}>{liveGuidancePanel}</div>
      <div id={WHITEBOARDS_SECTION_ID}>
        <WhiteboardsTab
          whiteboards={whiteboards}
          selectRequest={whiteboardSelect}
          onAskAboutPanel={assistantEnabled ? onAskAboutPanel : undefined}
          readOnly={speakerNamesReadOnly}
          assistantEnabled={boardsAssistantOn}
          onToggleAssistant={toggleBoardsAssistant}
          meetingEnded={item.recordingStatusLabel === DONE_STATUS}
          onSelect={setLastWhiteboardId}
          visible={activeTab === TAB_LIVE}
        />
      </div>
    </SpaceBetween>
  );
  // Every tab stays mounted while another is shown ('eager'): switching tabs
  // keeps the transcript's translations and scroll position, a summary or
  // agenda being edited, and the assistant's conversation.
  // No Live tab on a Participant's page; no Screen share tab either, as
  // no key frames are read there (hasKeyframes stays false).
  const liveTabs = participantMode
    ? []
    : [
        {
          id: TAB_LIVE,
          label: <LiveTabLabel updating={updatingBoards > 0} justUpdated={boardsJustUpdated} />,
          content: liveTab,
          contentRenderStrategy: 'eager',
        },
      ];
  const tabs = [
    { id: TAB_SUMMARY, label: 'Summary', content: summaryTab, contentRenderStrategy: 'eager' },
    { id: TAB_TRANSCRIPT, label: 'Transcript', content: transcript, contentRenderStrategy: 'eager' },
    ...liveTabs,
    ...(hasKeyframes
      ? [
          {
            id: TAB_SCREEN_SHARE,
            label: `Screen share (${keyframes.count}${keyframes.more ? '+' : ''})`,
            content: <NodeSlot node={timelineNode} />,
            contentRenderStrategy: 'eager',
          },
        ]
      : []),
    { id: TAB_DETAILS, label: 'Details', content: details, contentRenderStrategy: 'eager' },
  ];

  // The Live panel's place: a column beside the tabs, or, where the page is
  // narrower than ASSISTANT_OVERLAY_BELOW_PX (a phone, the meeting list's
  // split panel at the side, a narrow embed), over the right of the tabs'
  // content, below their row. Measured on the page's own width rather than the
  // window's, because the same page is shown full width, in the split panel
  // and in embeds. Sticky below the application's top navigation, as the
  // player is, and as tall as the window leaves below its top as it is now, so
  // the composer at its foot is in view without scrolling and the panel fills
  // the window once it sticks. Measured again when the page is scrolled, and
  // when the page, the header above it (speaker names arriving) or the window
  // change size. Measured before the first paint, because with no choice made
  // the width decides whether the panel starts open.
  const bodyRef = useRef(null);
  const headerRef = useRef(null);
  useLayoutEffect(() => {
    const body = bodyRef.current;
    if (!body || !panelEnabled) return undefined;
    const nav = document.getElementById('top-navigation');
    const measure = () => {
      const navHeight = nav ? nav.offsetHeight : 0;
      const bodyBox = body.getBoundingClientRect();
      const overlays = body.clientWidth > 0 && body.clientWidth < ASSISTANT_OVERLAY_BELOW_PX;
      const tabList = body.querySelector('[role="tablist"]');
      // Lying over the tabs, the row of tabs sticks below the top navigation as
      // the page scrolls, and the panel below the row, so the tabs are never
      // under the top navigation or the panel.
      const tabRow = stickyTabRow(tabList, overlays);
      const rowHeight = tabRow ? tabRow.getBoundingClientRect().height : 0;
      const stuckAt = navHeight + rowHeight;
      // And the panel starts below the row where the row is in the page, not
      // where it is stuck: measured from the row's container, which scrolls.
      const offset = overlays && tabList ? Math.max(0, tabRowBottom(tabList, tabRow, rowHeight) - bodyBox.top + 8) : 0;
      // Where the panel's top is in the window now: where it starts on the page,
      // or, once the page is scrolled past that, just below the top navigation
      // (and the row of tabs), where it sticks. So the panel fills the window
      // below it either way.
      const top = Math.max(bodyBox.top + offset, stuckAt + ASSISTANT_GAP_PX);
      setAssistantOverlays(overlays);
      body.style.setProperty('--meeting-tabs-top', `${navHeight}px`);
      // What sticks below the navigation inside the page (the player) sticks below the row.
      body.style.setProperty('--meeting-tabs-row', `${Math.round(rowHeight)}px`);
      body.style.setProperty('--meeting-assistant-top', `${stuckAt}px`);
      body.style.setProperty('--live-panel-offset', `${Math.round(offset)}px`);
      // Lying over the tabs, it also ends where the tab's content ends: a sticky
      // panel cannot pass the end of the page's content, so a taller one would
      // be pushed up over the row of tabs at the foot of the page. A tab shorter
      // than the panel's least height still gets that height, and the page grows.
      const main = overlays ? body.querySelector('.meeting-main') : null;
      const room = main ? main.getBoundingClientRect().bottom - top : Infinity;
      body.style.setProperty(
        '--meeting-assistant-height',
        `${Math.max(ASSISTANT_MIN_HEIGHT_PX, Math.min(window.innerHeight - top - ASSISTANT_GAP_PX, room))}px`,
      );
    };
    measure();
    window.addEventListener('resize', measure);
    let frame = null;
    const onScroll = () => {
      if (frame !== null) return;
      frame = window.requestAnimationFrame(() => {
        frame = null;
        measure();
      });
    };
    window.addEventListener('scroll', onScroll, { passive: true });
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(body);
    if (headerRef.current) observer?.observe(headerRef.current);
    if (nav) observer?.observe(nav);
    return () => {
      window.removeEventListener('resize', measure);
      window.removeEventListener('scroll', onScroll);
      if (frame !== null) window.cancelAnimationFrame(frame);
      observer?.disconnect();
      // No panel, no sticky row of tabs.
      stickyTabRow(body.querySelector('[role="tablist"]'), false);
    };
  }, [panelEnabled]);

  const bodyClass = [
    'meeting-body',
    assistant.open ? 'meeting-body-assistant-open' : '',
    assistantOverlays ? 'meeting-body-assistant-overlay' : '',
  ]
    .filter(Boolean)
    .join(' ');

  return (
    <div ref={panelRef}>
      <SpaceBetween size="m">
        <div ref={headerRef}>
          <MeetingHeader
            item={displayItem}
            durationMillis={durationMillis}
            platform={platform}
            speakers={speakers}
            cost={cost}
            consentState={meetingConsent}
            onShowConsent={showConsent}
            callTranscriptPerCallId={callTranscriptPerCallId}
            keyframeCount={keyframes.count}
            chapters={chapters}
            whiteboards={whiteboards.items}
            whiteboardsWritable={whiteboards.writable}
            getCallDetailsFromCallIds={getCallDetailsFromCallIds}
            setToolsOpen={setToolsOpen}
            onShowSpeakers={speakerNamesReadOnly ? undefined : () => showSpeaker(null)}
            // The Speakers panel is not on a Participant's page.
            onSelectSpeaker={participantMode ? undefined : showSpeaker}
            participantMode={participantMode}
            signRecording={signRecording}
            // Sharing and deleting the meeting are its owner's and Admins'.
            canManage={!!isAdminUser || (!!user?.username && item.owner === user.username)}
            assistant={
              panelEnabled
                ? {
                    open: assistant.open,
                    unread: assistantUnread || guidanceUnread,
                    unreadText: guidanceUnread && !assistantUnread ? ', new guidance' : ', new answer',
                    label: livePanelEnabled ? 'Live panel' : 'Assistant',
                    onToggle: toggleAssistant,
                    buttonRef: assistantButtonRef,
                  }
                : undefined
            }
          />
        </div>
        <ConsentPauseAlert
          isLive={isLive}
          consentState={meetingConsent}
          startedAt={item.initiationTimeStamp}
          onShowRecord={showConsentRecordPanel ? showConsent : undefined}
        />
        <TranscriptionPauseAlert isLive={isLive} transcriptionPause={item.transcriptionPause} />
        <TranscriptionFailureAlert failureReason={item.failureReason} />
        {notificationsInline && livePanelEnabled && <MeetingNotificationsInline notifications={otherNotifications} />}
        {whiteboardNotice && (
          <Alert
            type="success"
            dismissible
            onDismiss={() => setWhiteboardNotice(null)}
            action={
              activeTab === TAB_LIVE ? null : (
                <Button
                  onClick={() => {
                    openWhiteboard(whiteboardNotice);
                    setWhiteboardNotice(null);
                  }}
                >
                  Open whiteboard
                </Button>
              )
            }
          >
            {whiteboardNotice.text}
          </Alert>
        )}
        {playbookControl.dialogs}
        {pinRequest && (
          <PinToWhiteboardModal
            whiteboards={whiteboards}
            text={pinRequest.text}
            title={pinRequest.title}
            heading={pinRequest.heading}
            defaultWhiteboardId={lastWhiteboardId}
            onDismiss={() => setPinRequest(null)}
            onDone={(board, panelTitle) => {
              setPinRequest(null);
              if (board?.WhiteboardId) setLastWhiteboardId(board.WhiteboardId);
              const panel = (board?.Panels || []).find((p) => p.Title === panelTitle);
              setWhiteboardNotice({
                text: `Added to "${board?.Title}"${panelTitle ? `, in the panel "${panelTitle}"` : ''}.`,
                whiteboardId: board?.WhiteboardId,
                panelId: panel?.PanelId,
              });
              // Shown on the Live tab now, or when it is next opened, so the
              // tab and the next addition offer the whiteboard just added to.
              setWhiteboardSelect({ whiteboardId: board?.WhiteboardId, panelId: panel?.PanelId, at: Date.now() });
            }}
          />
        )}
        <div ref={bodyRef} className={bodyClass} style={{ '--live-panel-width': livePanelLayout.widthCss }}>
          <div className="meeting-main">
            <Tabs
              tabs={tabs}
              activeTabId={activeTab}
              onChange={({ detail }) => {
                setActiveTab(detail.activeTabId);
                // Lying over the tabs, the panel makes way for the tab chosen.
                if (assistantOverlays && assistant.open) setAssistantOpen(false, { remember: false });
              }}
              ariaLabel="Meeting"
            />
          </div>
          {/* Created on first opening, then hidden rather than removed, so the chat keeps its conversation. */}
          {assistant.mounted && (
            <MeetingAssistantPanel
              callId={item.callId}
              open={assistant.open}
              onClose={closeAssistant}
              focusRequest={assistantFocusRequest}
              onShowInTranscript={showChatFrameInTranscript}
              showVNCPreview={showVNCPreview}
              setShowVNCPreview={setVncPreview}
              vpData={vpData}
              loadingVP={loadingVP}
              participantMode={participantMode}
              contextRequest={assistantContext}
              onPinAnswer={canChangeWhiteboards ? onPinAnswer : undefined}
              onOpenWhiteboard={participantMode ? undefined : (whiteboardId) => openWhiteboard({ whiteboardId })}
              chatEnabled={assistantEnabled}
              conversationKey={chatConversationKey(user?.username, item.callId)}
              // The Live panel's parts, for the people running the meeting.
              // eslint-disable-next-line react/jsx-props-no-spreading
              {...(livePanelEnabled
                ? {
                    title: 'Live panel',
                    live: isLive,
                    statusLine: (
                      <LiveStatusLine
                        parts={liveStatus}
                        onSelect={onStatusSelect}
                        openId={statusOpen}
                        onOpenChange={setStatusOpen}
                        notice={
                          statusNoticeAt && playbookControl.notice
                            ? { ...playbookControl.notice, at: statusNoticeAt }
                            : null
                        }
                        focusRequest={statusFocus}
                        renderControl={renderStatusControl}
                      />
                    ),
                    feed: (
                      <GuidanceFeed
                        // Another meeting is another feed: what was there before it opened is not new.
                        key={item.callId}
                        notifications={liveNotifications}
                        folded={livePanelLayout.feedFolded}
                        onFold={livePanelLayout.setFeedFolded}
                        guidanceEnabled={item.guidanceEnabled === true}
                        isLive={isLive}
                        onDigest={
                          sendRequestMeetingDigest && !speakerNamesReadOnly
                            ? () => sendRequestMeetingDigest(item.callId)
                            : undefined
                        }
                        onShowSetting={() => showControl(TAB_LIVE, GUIDANCE_SETTING_ID)}
                        status={guidanceStatus.status}
                        onChoosePlaybook={
                          canChoosePlaybook ? () => showControl(TAB_LIVE, PLAYBOOK_SETTING_ID) : undefined
                        }
                        onTurnOn={
                          savePreparation && !speakerNamesReadOnly
                            ? () => savePreparation('guidance', { GuidanceEnabled: true })
                            : undefined
                        }
                      />
                    ),
                    feedShare: livePanelLayout.feedFolded ? 1 : livePanelLayout.feedShareFor(chatUsed),
                    onFeedShare: livePanelLayout.feedFolded ? undefined : livePanelLayout.setFeedShare,
                    quickActions: playbookQuickActions,
                    quickActionsLabel: playbook?.DisplayName || playbook?.Name || '',
                    onResize: assistantOverlays ? undefined : livePanelLayout.setWidth,
                  }
                : // A Participant's page: the chat alone, named as its header button is.
                  { title: 'Assistant' })}
            />
          )}
        </div>
        {timelineNode &&
          !participantMode &&
          createPortal(
            <VideoTimeline
              key={item.callId}
              callId={item.callId}
              title={item.callId}
              isLive={isLive}
              canPlayRecording={canPlayRecording}
              onShowInTranscript={showInTranscript}
              onPlayFrom={playRecordingFrom}
              chapters={chapters}
              onClockAnchors={onClockAnchors}
              onFramesChange={onFramesChange}
              onScreenShares={onScreenShares}
              selectRequest={frameSelectRequest}
            />,
            timelineNode,
          )}
      </SpaceBetween>
    </div>
  );
};

export default CallPanel;
