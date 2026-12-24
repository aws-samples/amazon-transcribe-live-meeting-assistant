/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { ConsoleLogger } from 'aws-amplify/utils';
import { useCallback, useEffect, useRef, useState } from 'react';
import { generateClient } from '../api/client-shim';
import useAppContext from '../contexts/app';

import listCallsDateRange from '../graphql/queries/listCallsDateRange';
import getCallCount from '../graphql/queries/getCallCount';
import getCall from '../graphql/queries/getCall';

import onCreateCall from '../graphql/queries/onCreateCall';
import onAddTranscriptSegment from '../graphql/queries/onAddTranscriptSegment';
import onUpdateCall from '../graphql/queries/onUpdateCall';
import onShareMeetings from '../graphql/queries/onShareMeetings';
import onDeleteCall from '../graphql/queries/onDeleteCall';
import onUnshareCall from '../graphql/queries/onUnshareCall';
import getTranscriptSegments from '../graphql/queries/getTranscriptSegments';
import updateSpeakerIdentities from '../graphql/queries/updateSpeakerIdentities';
import resolveSpeakerNames from '../graphql/queries/resolveSpeakerNames';
import updateCallSummaryText from '../graphql/queries/updateCallSummaryText';
import regenerateCallSummary from '../graphql/queries/regenerateCallSummary';
import updateCallAgenda from '../graphql/queries/updateCallAgenda';
import updateCallMeetingContext from '../graphql/queries/updateCallMeetingContext';
import updateCallChecklist from '../graphql/queries/updateCallChecklist';
import updateCallChecklistItem from '../graphql/queries/updateCallChecklistItem';
import updateCallLabels from '../graphql/queries/updateCallLabels';
import updateCallAudience from '../graphql/queries/updateCallAudience';
import updateCallSummaryProfile from '../graphql/queries/updateCallSummaryProfile';
import deriveCallAgenda from '../graphql/queries/deriveCallAgenda';
import updateCallGuidance from '../graphql/queries/updateCallGuidance';
import updateCallParticipants from '../graphql/queries/updateCallParticipants';
import applyMeetingPlaybook from '../graphql/queries/applyMeetingPlaybook';
import requestMeetingDigest from '../graphql/queries/requestMeetingDigest';

import { DEFAULT_DATE_RANGE_HOURS, hoursToDateRange } from '../components/call-list/calls-table-config';
import { serializeSummaryState } from '../components/common/summary-state';
import { canonicalChannel } from '../components/common/channels';

const client = generateClient();

/**
 * Whether a GraphQL request failed because AppSync stopped waiting for the
 * resolver -- its 30-second limit -- rather than because it was refused.
 * AppSync reports that as errorType "ExecutionTimeout" with the message
 * "Execution timed out."; both are checked, since the type is not always set.
 */
/** The meeting preparation mutations, by the name the panels send them under. */
export const PREPARATION_MUTATIONS = {
  meetingContext: ['updateCallMeetingContext', updateCallMeetingContext],
  checklist: ['updateCallChecklist', updateCallChecklist],
  checklistItem: ['updateCallChecklistItem', updateCallChecklistItem],
  labels: ['updateCallLabels', updateCallLabels],
  audience: ['updateCallAudience', updateCallAudience],
  summaryProfile: ['updateCallSummaryProfile', updateCallSummaryProfile],
  // Live guidance on or off for the meeting (docs/live-guidance.md).
  guidance: ['updateCallGuidance', updateCallGuidance],
  // The participant list (docs/virtual-participant.md#participant-list).
  participants: ['updateCallParticipants', updateCallParticipants],
  // The meeting playbook: apply, switch or remove (docs/meeting-playbooks.md).
  playbook: ['applyMeetingPlaybook', applyMeetingPlaybook],
};

/** The server's own words for a refused write, which name the limit that was broken. */
export const preparationErrorMessage = (error) => {
  const message = (error?.errors || []).map((e) => e?.message).find(Boolean) || error?.message || '';
  if (/unauthorized/i.test(message)) return 'You do not have permission to change this meeting.';
  return message || 'The change could not be saved. Please try again.';
};

export const isRequestTimeout = (error) =>
  (error?.errors || []).some((e) => /timeout/i.test(e?.errorType || '') || /timed out/i.test(e?.message || ''));

/**
 * Whether a getCall that failed failed only because the meeting cannot be read
 * by this user. For a User, a meeting that no longer exists (deleted, say, by
 * its owner or a script a moment before) answers this way, exactly as one
 * that is not theirs does, so it is nothing to report: the meeting is simply
 * not shown. Any other failure is.
 */
export const isCallUnavailable = (reason) => {
  const errors = Array.isArray(reason?.errors) ? reason.errors : [];
  return errors.length > 0 && errors.every((error) => error?.errorType === 'AuthorizationError');
};

/**
 * The meetings of a listCallsDateRange page, each with the list row's key as
 * ListPK/ListSK (the delete and share payloads name it).
 *
 * An entry with no Status has no meeting record behind it: createCall stores
 * Status on the record, never on the list row, and the resolver overlays the
 * record onto the row. Such an entry cannot be opened, so it is not listed. The
 * resolver already leaves these out; this keeps the list right against one that
 * does not.
 */
export const listedMeetings = (page) =>
  (page || []).filter((c) => c?.CallId && c.Status).map((c) => ({ ...c, ListPK: c.PK, ListSK: c.SK }));

/**
 * A meeting as it reads after an update: the update's fields, with the ones only
 * getCall selects (and the list keys) kept from what the page already holds when
 * the update leaves them out.
 *
 * An incoming call object replaces the stored one, so a field that the query or
 * subscription which produced it did not select would otherwise be dropped from
 * state. ListPK/ListSK come only from the list query, and SpeakerIdentities is
 * deliberately left out of the list query (it would ship a name map for every
 * meeting in the range when only the open one needs it), so a list refresh
 * would otherwise blank the names on the meeting being viewed. The transcript
 * deletion fields and the capture context are selected only by getCall.
 *
 * CallSummaryState is kept for a different reason: the Kinesis pipeline's Call
 * mutations are published to onUpdateCall too, and they select it only when the
 * deployed schema declares it, so a status or aggregation update arriving
 * without it during a live meeting would otherwise blank it -- making a hand-edited summary read as generated and
 * hiding a regeneration in flight.
 *
 * The agenda is kept for the same reason, as one unit keyed on AgendaUpdatedAt:
 * every agenda write sets that timestamp, so an incoming call without one came
 * from a mutation that did not select the agenda, while one with it is
 * authoritative for all four fields -- including an agenda that was cleared,
 * which a per-field `||` would resurrect. The meeting preparation is kept the
 * same way, as three units: the labels and audience (MeetingMetadataUpdatedAt),
 * the meeting context (MeetingContextUpdatedAt) and the checklist
 * (ChecklistUpdatedAt). The list query carries the first and not the others.
 */
export const mergeCallUpdate = (existing, call) => ({
  ...call,
  ListPK: call.ListPK || existing?.ListPK,
  ListSK: call.ListSK || existing?.ListSK,
  SpeakerIdentities: call.SpeakerIdentities || existing?.SpeakerIdentities,
  CallSummaryState: call.CallSummaryState || existing?.CallSummaryState,
  // Only getCall selects these, so they are kept from the existing object when
  // any other update leaves them out.
  TranscriptDeletionScheduledFor: call.TranscriptDeletionScheduledFor || existing?.TranscriptDeletionScheduledFor,
  TranscriptDeletedAt: call.TranscriptDeletedAt || existing?.TranscriptDeletedAt,
  TranscriptDeletionScope: call.TranscriptDeletionScope || existing?.TranscriptDeletionScope,
  TranscriptSegmentsDeleted: call.TranscriptSegmentsDeleted ?? existing?.TranscriptSegmentsDeleted,
  TranscriptFilesDeleted: call.TranscriptFilesDeleted ?? existing?.TranscriptFilesDeleted,
  RecordingDeletionScheduledFor: call.RecordingDeletionScheduledFor || existing?.RecordingDeletionScheduledFor,
  RecordingsDeletedAt: call.RecordingsDeletedAt || existing?.RecordingsDeletedAt,
  RecordingFilesDeleted: call.RecordingFilesDeleted ?? existing?.RecordingFilesDeleted,
  RecordingDeletionTrigger: call.RecordingDeletionTrigger || existing?.RecordingDeletionTrigger,
  ExpiresAfter: call.ExpiresAfter ?? existing?.ExpiresAfter,
  // Recorded when the meeting starts and selected only by getCall.
  CaptureSource: call.CaptureSource || existing?.CaptureSource,
  TranscriptionEngine: call.TranscriptionEngine || existing?.TranscriptionEngine,
  TranscriptionLanguage: call.TranscriptionLanguage ?? existing?.TranscriptionLanguage,
  SpeakerSeparation: call.SpeakerSeparation || existing?.SpeakerSeparation,
  // Selected by getCall, onUpdateCall and the writes it follows: the Kinesis
  // pipeline's, the agenda, speaker-name and summary Lambdas', and the page's
  // own (updateCallAgenda, updateCallSummaryText, updateSpeakerIdentities).
  // Not by the list query, so an update without it keeps the stored list.
  DetectedLanguages: call.DetectedLanguages ?? existing?.DetectedLanguages,
  // Selected by getCall and by the one write that sets it (published to
  // onUpdateCall); the pipeline's other updates leave it out. Every write is
  // the whole value, a resume included, so it is never cleared to empty.
  TranscriptionPause: call.TranscriptionPause || existing?.TranscriptionPause,
  // Selected by getCall, onUpdateCall and the pipeline's writes, but written
  // only with the END of an uploaded meeting that could not be transcribed, and
  // never cleared, so an update without it keeps the stored reason.
  FailureReason: call.FailureReason || existing?.FailureReason,
  // Selected by getCall and by the writes the meeting page and the Lambdas
  // make, but not by the Kinesis pipeline's updates or the list query, so an
  // update without it keeps the value. Every write of it is true or false.
  GuidanceEnabled: call.GuidanceEnabled ?? existing?.GuidanceEnabled,
  // Selected by getCall, onUpdateCall and updateCallWhiteboards; every other
  // write published to onUpdateCall arrives with it null, which is not a change.
  WhiteboardsEnabled: call.WhiteboardsEnabled ?? existing?.WhiteboardsEnabled,
  // Only getCall and updateCallParticipants select the participant list.
  Participants: call.Participants ?? existing?.Participants,
  // The meeting playbook: an update that names when it changed is the value, a
  // removed playbook (null) included; any other keeps the stored one.
  Playbook: call.PlaybookUpdatedAt ? call.Playbook ?? null : existing?.Playbook ?? call.Playbook ?? null,
  PlaybookUpdatedAt: call.PlaybookUpdatedAt || existing?.PlaybookUpdatedAt,
  ParticipantsUpdatedBy: call.ParticipantsUpdatedBy ?? existing?.ParticipantsUpdatedBy,
  ParticipantsUpdatedAt: call.ParticipantsUpdatedAt ?? existing?.ParticipantsUpdatedAt,
  ...(call.AgendaUpdatedAt
    ? {}
    : {
        Agenda: existing?.Agenda,
        AgendaSource: existing?.AgendaSource,
        AgendaUpdatedBy: existing?.AgendaUpdatedBy,
        AgendaUpdatedAt: existing?.AgendaUpdatedAt,
      }),
  ...(call.MeetingMetadataUpdatedAt
    ? {}
    : {
        Labels: existing?.Labels,
        Audience: existing?.Audience,
        MeetingMetadataUpdatedAt: existing?.MeetingMetadataUpdatedAt,
      }),
  ...(call.MeetingContextUpdatedAt
    ? {}
    : {
        MeetingContext: existing?.MeetingContext,
        MeetingContextUpdatedBy: existing?.MeetingContextUpdatedBy,
        MeetingContextUpdatedAt: existing?.MeetingContextUpdatedAt,
      }),
  ...(call.ChecklistUpdatedAt
    ? {}
    : { Checklist: existing?.Checklist, ChecklistUpdatedAt: existing?.ChecklistUpdatedAt }),
});

/**
 * Every stored segment of a meeting. A long meeting's segments span several
 * pages of the table, and a page can come back empty with a nextToken (the
 * query's filters apply after each page is read: partial segments, and the
 * segments the caller may not read), so pages are read until there is no
 * nextToken.
 */
export const fetchAllTranscriptSegments = async (graphql, callId) => {
  const segments = [];
  let nextToken = null;
  do {
    // eslint-disable-next-line no-await-in-loop
    const response = await graphql({ query: getTranscriptSegments, variables: { callId, nextToken } });
    const page = response?.data?.getTranscriptSegments;
    segments.push(...(page?.TranscriptSegments || []).filter(Boolean));
    nextToken = page?.nextToken || null;
  } while (nextToken);
  return segments;
};

/** A transcript segment from the API, as the UI holds it. */
export const mapTranscriptSegmentValue = (transcriptSegmentValue) => {
  const {
    CallId: callId,
    SegmentId: segmentId,
    StartTime: startTime,
    EndTime: endTime,
    Speaker: speaker,
    Transcript: transcript,
    IsPartial: isPartial,
    Channel: channel,
    CreatedAt: createdAt,
    Sentiment: sentiment,
    SentimentScore: sentimentScore,
    SentimentWeighted: sentimentWeighted,
    LanguageCode: languageCode,
  } = transcriptSegmentValue;

  return {
    callId,
    segmentId,
    startTime,
    endTime,
    speaker,
    transcript,
    isPartial,
    // A meeting stored before 0.4.0 has its segments on CALLER and AGENT; they
    // are held, rendered and exported under REMOTE and LOCAL.
    channel: canonicalChannel(channel),
    createdAt,
    sentiment,
    sentimentScore,
    sentimentWeighted,
    // The language the speech engine identified, when it named one (see
    // common/detected-languages.js); absent otherwise.
    ...(languageCode ? { languageCode } : {}),
  };
};

/**
 * Whether a meeting created at createdAtIso belongs in the meeting list's
 * window: { startDateIso, endDateIso }, with `hours` when it is a "Last N
 * hours" window.
 *
 * A "Last N hours" window ends now, not when it was chosen: its endDateIso is
 * the time the page loaded it, and every meeting started since is in it. Only
 * a custom window has a fixed end. A meeting with no CreatedAt, or a window
 * with no bounds, is in the window.
 */
export const withinDateRange = (createdAtIso, range) => {
  if (!createdAtIso) return true;
  const { startDateIso, endDateIso, hours } = range || {};
  if (!startDateIso || !endDateIso) return true;
  const t = new Date(createdAtIso).getTime();
  if (t < new Date(startDateIso).getTime()) return false;
  // Open-ended, so a CreatedAt a little ahead of this browser's clock is in it too.
  return Boolean(hours) || t <= new Date(endDateIso).getTime();
};

/**
 * The end the meeting list and count queries read a window to: now for a
 * "Last N hours" window, so a reload of the list (Refresh) keeps the meetings
 * started since the window was chosen; a custom window's own end otherwise.
 */
export const queryEndIso = (range, now = new Date()) => (range?.hours ? now.toISOString() : range?.endDateIso);

const logger = new ConsoleLogger('useCallsGraphQlApi');

// Matches the `limit` used server-side by the ListCallsGsiResolver.  One
// round-trip of 100 meeting rows covers the typical preset windows; we
// then paginate via nextToken in the background until the server returns
// a null token or MAX_PAGES_PER_LOAD is hit.
const LIST_PAGE_SIZE = 100;
const MAX_PAGES_PER_LOAD = 20;

// The message the meeting-list resolver returns when a date range takes too
// long to read in one request. It asks for a shorter range, so it is shown as
// it is rather than as "try again later".
export const LIST_READ_BUDGET_PREFIX = 'The meeting list for this date range could not be read in time.';

/**
 * The message the meeting list shows when listCallsDateRange fails.
 */
export const listCallsErrorMessage = (error) => {
  const messages = (error?.errors || []).map((entry) => entry?.message || '');
  const budget = messages.find((message) => message.startsWith(LIST_READ_BUDGET_PREFIX));
  return budget || 'failed to list calls - please try again later';
};

// How long after a meeting's summary arrives it is read again, for the
// transcript deletion time (see the onUpdateCall subscription).
const SUMMARY_REFRESH_DELAY_MS = 5000;

const useCallsGraphQlApi = ({ initialDateRange } = {}) => {
  // dateRange is { startDateIso, endDateIso }, plus `hours` for a "Last N
  // hours" window (open at its end; see withinDateRange) — the active
  // meeting-list window.
  const [dateRange, setDateRange] = useState(initialDateRange || hoursToDateRange(DEFAULT_DATE_RANGE_HOURS));
  // Mirror of dateRange held in a ref so subscription callbacks (which close
  // over an old dateRange otherwise) always see the latest value.
  const dateRangeRef = useRef(dateRange);
  // Meetings already read again after their summary arrived.
  const summaryRefreshes = useRef(new Set());
  const summaryRefreshTimers = useRef([]);
  useEffect(() => {
    dateRangeRef.current = dateRange;
  }, [dateRange]);

  const [isCallsListLoading, setIsCallsListLoading] = useState(false);
  const [calls, setCalls] = useState([]);
  const [liveTranscriptCallId, setLiveTranscriptCallId] = useState();
  const [callTranscriptPerCallId, setCallTranscriptPerCallId] = useState({});
  // Server-side total matching the active dateRange + caller's RBAC scope.
  // `null` = not yet loaded; number = known count.  Used by the UI to
  // display e.g. "5 loaded of 27 total" in the list header.
  const [totalCallCount, setTotalCallCount] = useState(null);
  const [totalCallCountTruncated, setTotalCallCountTruncated] = useState(false);
  const { setErrorMessage } = useAppContext();

  /**
   * Whether a call (identified by CreatedAt) falls within the currently active
   * dateRange; see withinDateRange. Used by subscription handlers to drop
   * out-of-range events so the UI list stays consistent.
   */
  const isWithinActiveRange = (createdAtIso) => withinDateRange(createdAtIso, dateRangeRef.current);

  /**
   * Replace calls in state with freshly fetched ones, keeping the fields an
   * update did not select; see mergeCallUpdate for which and why.
   */
  const setCallsDeduped = (callValues) => {
    setCalls((currentCalls) => {
      const callValuesCallIds = callValues.map((c) => c.CallId);
      return [
        ...currentCalls.filter((c) => !callValuesCallIds.includes(c.CallId)),
        ...callValues.map((call) => {
          const existing = currentCalls.find((c) => c.CallId === call.CallId);
          return mergeCallUpdate(existing, call);
        }),
      ];
    });
  };

  const getCallDetailsFromCallIds = async (callIds) => {
    const getCallPromises = callIds.map((callId) => client.graphql({ query: getCall, variables: { callId } }));
    const getCallResolutions = await Promise.allSettled(getCallPromises);
    const getCallRejected = getCallResolutions.filter((r) => r.status === 'rejected');
    const getCallFailed = getCallRejected.filter((r) => !isCallUnavailable(r.reason));
    if (getCallRejected.length > getCallFailed.length) {
      logger.debug('meetings that cannot be read now are not shown', getCallRejected.length - getCallFailed.length);
    }
    if (getCallFailed.length) {
      setErrorMessage('failed to get call details - please try again later');
      logger.error('get call promises rejected', getCallFailed);
    }
    return getCallResolutions.filter((r) => r.status === 'fulfilled').map((r) => r.value?.data?.getCall);
  };

  useEffect(() => {
    logger.debug('onCreateCall subscription');
    const subscription = client.graphql({ query: onCreateCall }).subscribe({
      next: async (message) => {
        logger.debug('call list subscription update', message);
        const callId = message.data?.onCreateCall?.CallId || '';
        if (!callId) return;
        const callValues = await getCallDetailsFromCallIds([callId]);
        // Filter out calls whose CreatedAt falls outside the currently
        // active date range (stale-closure safe via useRef).
        const inRange = callValues.filter((c) => isWithinActiveRange(c?.CreatedAt));
        if (inRange.length) setCallsDeduped(inRange);
      },
      error: (error) => {
        logger.error(error);
        setErrorMessage('call list network subscription failed - please reload the page');
      },
    });
    return () => subscription.unsubscribe();
  }, []);

  useEffect(() => {
    logger.debug('onUpdateCall subscription');
    const subscription = client.graphql({ query: onUpdateCall }).subscribe({
      next: async (message) => {
        logger.debug('call update', message);
        const callUpdateEvent = message.data?.onUpdateCall;
        if (!callUpdateEvent?.CallId) return;
        if (!isWithinActiveRange(callUpdateEvent?.CreatedAt)) return;
        setCallsDeduped([callUpdateEvent]);
        // The transcript deletion writes when the transcript is due to be
        // deleted (or was) onto the meeting record directly, so no update
        // carries it. Read the meeting once more shortly after its summary
        // first arrives, which is when that time is set.
        const { CallId: callId, CallSummaryText: summary } = callUpdateEvent;
        if (summary && !summaryRefreshes.current.has(callId)) {
          summaryRefreshes.current.add(callId);
          const timer = setTimeout(async () => {
            const callValues = await getCallDetailsFromCallIds([callId]);
            if (callValues.length) setCallsDeduped(callValues);
          }, SUMMARY_REFRESH_DELAY_MS);
          summaryRefreshTimers.current.push(timer);
        }
      },
      error: (error) => {
        logger.error(error);
        setErrorMessage('call update network request failed - please reload the page');
      },
    });
    return () => {
      subscription.unsubscribe();
      summaryRefreshTimers.current.forEach(clearTimeout);
      summaryRefreshTimers.current = [];
    };
  }, []);

  useEffect(() => {
    logger.debug('onShareMeetings subscription');
    const subscription = client.graphql({ query: onShareMeetings }).subscribe({
      next: async (message) => {
        logger.debug('share meetings subscription update', message);
        const sharedCalls = message.data?.onShareMeetings?.Calls || '';
        if (sharedCalls && sharedCalls.length > 0) {
          const callValues = await getCallDetailsFromCallIds(sharedCalls);
          const inRange = callValues.filter((c) => isWithinActiveRange(c?.CreatedAt));
          if (inRange.length) setCallsDeduped(inRange);
        }
      },
      error: (error) => {
        logger.error(error);
        setErrorMessage('share meetings subscription failed - please reload the page');
      },
    });
    return () => subscription.unsubscribe();
  }, []);

  useEffect(() => {
    logger.debug('onDeleteCall subscription');
    const subscription = client.graphql({ query: onDeleteCall }).subscribe({
      next: async (message) => {
        logger.debug('call delete subscription update', message);
        const callId = message.data?.onDeleteCall?.CallId || '';
        if (callId) {
          setCalls((currentCalls) => currentCalls.filter((c) => c.CallId !== callId));
        }
      },
      error: (error) => {
        logger.error(error);
        setErrorMessage('call delete subscription failed - please reload the page');
      },
    });
    return () => subscription.unsubscribe();
  }, []);

  useEffect(() => {
    logger.debug('onUnshareCall subscription');
    const subscription = client.graphql({ query: onUnshareCall }).subscribe({
      next: async (message) => {
        logger.debug('call unshare subscription update', message);
        const callId = message.data?.onUnshareCall?.CallId || '';
        if (callId) {
          setCalls((currentCalls) => currentCalls.filter((c) => c.CallId !== callId));
        }
      },
      error: (error) => {
        logger.error(error);
        setErrorMessage('call delete subscription failed - please reload the page');
      },
    });
    return () => subscription.unsubscribe();
  }, []);

  const handleCallTranscriptSegmentMessage = (transcriptSegment) => {
    const { callId, transcript, isPartial, channel } = transcriptSegment;

    setCallTranscriptPerCallId((current) => {
      const currentContactEntry = current[callId] || {};
      const currentChannelEntry = currentContactEntry[channel] || {};
      const currentBase = currentChannelEntry?.base || '';
      const currentSegments = currentChannelEntry?.segments || [];
      const lastSameSegmentId = currentSegments.filter((s) => s.segmentId === transcriptSegment.segmentId).pop();
      const dedupedSegments = currentSegments.filter((s) => s.segmentId !== transcriptSegment.segmentId);

      const segments = [
        ...dedupedSegments,
        // prettier-ignore
        (lastSameSegmentId?.isPartial === false && transcriptSegment?.isPartial === true)
        || (lastSameSegmentId?.isPartial === false && lastSameSegmentId?.sentiment)
          ? lastSameSegmentId
          : transcriptSegment,
      ].sort((a, b) => new Date(a.createdAt) - new Date(b.createdAt));

      const entry = {
        ...currentContactEntry,
        [channel]: {
          base: !isPartial ? `${currentBase} ${transcript}`.trim() : currentBase,
          lastPartial: isPartial ? transcript : '',
          segments,
        },
      };
      return { ...current, [callId]: { ...entry } };
    });
  };

  useEffect(() => {
    let subscription;
    logger.debug('onAddTranscriptSegment effect');

    if (!liveTranscriptCallId) {
      if (subscription?.unsubscribe) {
        subscription.unsubscribe();
      }
      return () => {};
    }

    subscription = client
      .graphql({ query: onAddTranscriptSegment, variables: { callId: liveTranscriptCallId } })
      .subscribe({
        next: async (message) => {
          const transcriptSegmentValue = message.data?.onAddTranscriptSegment;
          if (!transcriptSegmentValue) return;
          const transcriptSegment = mapTranscriptSegmentValue(transcriptSegmentValue);
          const { callId, transcript, segmentId } = transcriptSegment;
          if (callId !== liveTranscriptCallId) return;
          if (transcript && segmentId) {
            handleCallTranscriptSegmentMessage(transcriptSegment);
          }
        },
        error: (error) => {
          logger.error(error);
          setErrorMessage('transcript update network subscription failed - please reload the page');
        },
      });

    return () => subscription.unsubscribe();
  }, [liveTranscriptCallId]);

  /**
   * Load all calls whose CreatedAt falls within the active dateRange by
   * calling listCallsDateRange and following the server-provided nextToken
   * until exhausted or we hit the MAX_PAGES_PER_LOAD safety limit.
   *
   * Calls returned by the GSI resolver are already fully hydrated (the
   * resolver BatchGetItems the `c#<CallId>` detail rows internally) so we
   * don't need to follow up with per-call getCall requests.
   */
  /**
   * Load the total server-side count of calls matching the active range
   * (RBAC-filtered server-side).  Runs in parallel with loadCallsForDateRange
   * so the header can show the total even before the full list is paginated.
   */
  const loadCallCountForDateRange = async (activeRange, endDateTime) => {
    const { startDateIso, endDateIso } = activeRange || {};
    if (!startDateIso || !endDateIso) return;
    try {
      const response = await client.graphql({
        query: getCallCount,
        variables: { startDateTime: startDateIso, endDateTime: endDateTime || endDateIso },
      });
      // Abort if the user changed the range while we were waiting
      if (
        dateRangeRef.current !== activeRange &&
        JSON.stringify(dateRangeRef.current) !== JSON.stringify(activeRange)
      ) {
        return;
      }
      const count = response?.data?.getCallCount?.count;
      const truncated = !!response?.data?.getCallCount?.truncated;
      setTotalCallCount(typeof count === 'number' ? count : null);
      setTotalCallCountTruncated(truncated);
    } catch (error) {
      // Non-fatal — just leave the counter unset.
      logger.warn('getCallCount failed (header counter will be hidden)', error);
      setTotalCallCount(null);
      setTotalCallCountTruncated(false);
    }
  };

  const loadCallsForDateRange = async () => {
    const { startDateIso, endDateIso } = dateRange || {};
    if (!startDateIso || !endDateIso) {
      setIsCallsListLoading(false);
      return;
    }
    try {
      setCalls([]);
      setTotalCallCount(null);
      setTotalCallCountTruncated(false);
      let nextToken = null;
      let pages = 0;
      const collected = [];
      // Snapshot the range we started this load with. If the user changes
      // the range while we're still paginating, stop early so we don't
      // populate the list with calls from a stale window.
      const activeRange = dateRange;
      // One end for every page of this load (and the count), so the pages
      // follow on from each other.
      const endDateTime = queryEndIso(activeRange);
      // Fire-and-forget the count query in parallel with the list query.
      loadCallCountForDateRange(activeRange, endDateTime);
      do {
        // eslint-disable-next-line no-await-in-loop
        const response = await client.graphql({
          query: listCallsDateRange,
          variables: {
            startDateTime: activeRange.startDateIso,
            endDateTime,
            limit: LIST_PAGE_SIZE,
            nextToken,
          },
        });
        const page = response?.data?.listCallsDateRange?.Calls || [];
        // Early-out if the range changed under us.
        if (
          dateRangeRef.current !== activeRange &&
          JSON.stringify(dateRangeRef.current) !== JSON.stringify(activeRange)
        ) {
          logger.debug('date range changed during pagination — aborting');
          return;
        }
        const listed = listedMeetings(page);
        collected.push(...listed);
        setCallsDeduped(listed);
        nextToken = response?.data?.listCallsDateRange?.nextToken || null;
        pages += 1;
      } while (nextToken && pages < MAX_PAGES_PER_LOAD);
      logger.debug(`loaded ${collected.length} calls across ${pages} page(s)`);
    } catch (error) {
      setErrorMessage(listCallsErrorMessage(error));
      logger.error('loadCallsForDateRange failed', error);
    } finally {
      setIsCallsListLoading(false);
    }
  };

  useEffect(() => {
    if (isCallsListLoading) {
      // defer so we don't block rendering
      setTimeout(() => {
        loadCallsForDateRange();
      }, 1);
    }
  }, [isCallsListLoading]);

  useEffect(() => {
    logger.debug('date range changed', dateRange);
    setIsCallsListLoading(true);
  }, [dateRange]);

  const sendGetTranscriptSegmentsRequest = async (callId) => {
    try {
      const transcriptSegments = await fetchAllTranscriptSegments((request) => client.graphql(request), callId);
      if (transcriptSegments?.length > 0) {
        const transcriptSegmentsReduced = transcriptSegments
          .map((t) => mapTranscriptSegmentValue(t))
          .reduce((p, c) => {
            const previousSegments = p[c.channel]?.segments || [];
            const lastSameSegmentId = previousSegments.filter((s) => s?.segmentId === c?.segmentId).pop();
            const dedupedSegments = previousSegments.filter((s) => s.segmentId !== c.segmentId);
            const segment = !lastSameSegmentId?.sentiment && c?.sentiment ? c : lastSameSegmentId || c;
            return { ...p, [c.channel]: { segments: [...dedupedSegments, segment] } };
          }, {});

        setCallTranscriptPerCallId((current) => ({
          ...current,
          [callId]: transcriptSegmentsReduced,
        }));
      }
    } catch (error) {
      setErrorMessage('failed to get transcript - please try again later');
      logger.error('failed to set transcript segments', error);
    }
  };

  /**
   * Write a meeting's speaker identity map.
   *
   * State is updated optimistically so the transcript re-labels on the keystroke
   * that confirmed the name rather than on the subscription round trip. Other
   * clients get the same change pushed through onUpdateCall. A rejected write is
   * rolled back, because leaving a name on screen that was never stored means the
   * next reload silently loses it.
   */
  const sendUpdateSpeakerIdentities = async (callId, serializedIdentities) => {
    // Captured from inside the updater, not from `calls` in the render closure:
    // renaming two voices in quick succession (blurring one field straight into
    // the next) runs both calls against the same stale `calls`, so a closure read
    // would roll the second failure back to the state before the FIRST rename and
    // drop a name that was in fact stored.
    let previous;
    // Patch in place rather than via setCallsDeduped: that helper REPLACES the
    // stored call with the object handed to it, so a two-field payload would
    // strip the rest of the meeting's attributes out of state.
    setCalls((currentCalls) => {
      previous = currentCalls.find((c) => c.CallId === callId)?.SpeakerIdentities;
      return currentCalls.map((c) => (c.CallId === callId ? { ...c, SpeakerIdentities: serializedIdentities } : c));
    });
    try {
      await client.graphql({
        query: updateSpeakerIdentities,
        variables: { input: { CallId: callId, SpeakerIdentities: serializedIdentities } },
      });
      return true;
    } catch (error) {
      logger.error('failed to update speaker identities', error);
      const refused = JSON.stringify(error?.errors ?? error ?? '').includes('condition failure');
      setErrorMessage(
        refused
          ? 'you do not have permission to change speaker names on this meeting'
          : 'failed to save speaker names - please try again later',
      );
      // Roll back only if what is on screen is still what THIS call put there.
      // Two renames can be in flight at once (blurring one field straight into
      // the next), and a blind revert would discard a later write that succeeded.
      setCalls((currentCalls) =>
        currentCalls.map((c) =>
          c.CallId === callId && c.SpeakerIdentities === serializedIdentities
            ? { ...c, SpeakerIdentities: previous }
            : c,
        ),
      );
      return false;
    }
  };

  /**
   * Ask the backend to infer speaker names for a meeting.
   *
   * Nothing is patched into state here: the resolver writes the names through
   * updateSpeakerIdentities, so they arrive via onUpdateCall like any other
   * rename and the transcript re-labels itself. Returns the backend's own count
   * so the caller can say what happened.
   */
  // Memoised, unlike its neighbours in this hook, because the Speakers panel
  // uses it as the dependency of an interval. A fresh identity each render would
  // tear down and rebuild that interval on every arriving transcript segment, so
  // it would only ever elapse during silence -- which is exactly when there is
  // nothing new to read.
  const sendResolveSpeakerNames = useCallback(async (callId, { force = false } = {}) => {
    try {
      const response = await client.graphql({
        query: resolveSpeakerNames,
        variables: { input: { CallId: callId, Force: force } },
      });
      return response?.data?.resolveSpeakerNames ?? { Success: false, NamesApplied: 0 };
    } catch (error) {
      logger.error('failed to resolve speaker names', error);
      // Deliberately not surfaced as a global error for an automatic pass: it
      // runs on a timer and a transient failure is not something the user asked
      // for or can act on. The on-demand caller reports it itself.
      return { Success: false, Message: 'request failed', NamesApplied: 0 };
    }
  }, []);

  /**
   * Store a meeting's summary text, and record that a person wrote it.
   *
   * State is updated optimistically so the edited text appears on the keystroke
   * that saved it rather than on the subscription round trip. Other clients get
   * the same change pushed through onUpdateCall. A rejected write is rolled
   * back, because leaving text on screen that was never stored means the next
   * reload silently loses it.
   */
  const sendUpdateCallSummary = async (callId, text, state) => {
    const serializedState = serializeSummaryState(state);
    // Captured from inside the updater, not from `calls` in the render closure,
    // for the same reason the speaker identity write does it: two saves can be
    // in flight at once, and a closure read would roll the second failure back
    // past the first success.
    let previousText;
    let previousState;
    setCalls((currentCalls) => {
      const existing = currentCalls.find((c) => c.CallId === callId);
      previousText = existing?.CallSummaryText;
      previousState = existing?.CallSummaryState;
      return currentCalls.map((c) =>
        c.CallId === callId ? { ...c, CallSummaryText: text, CallSummaryState: serializedState } : c,
      );
    });
    try {
      await client.graphql({
        query: updateCallSummaryText,
        variables: { input: { CallId: callId, CallSummaryText: text, CallSummaryState: serializedState } },
      });
      return true;
    } catch (error) {
      logger.error('failed to update the meeting summary', error);
      const refused = JSON.stringify(error?.errors ?? error ?? '').includes('condition failure');
      setErrorMessage(
        refused
          ? 'you do not have permission to edit the summary of this meeting'
          : 'failed to save the summary - please try again later',
      );
      // Roll back only if what is on screen is still what THIS call put there.
      setCalls((currentCalls) =>
        currentCalls.map((c) =>
          c.CallId === callId && c.CallSummaryText === text
            ? { ...c, CallSummaryText: previousText, CallSummaryState: previousState }
            : c,
        ),
      );
      return false;
    }
  };

  /**
   * Store a meeting's agenda as typed on the meeting page.
   *
   * Optimistic, with a rollback on a rejected write, like the summary and
   * speaker-name writers above. The resolver records the source as 'ui' and the
   * caller's own username whatever the browser sends, so the patch here only
   * anticipates what the subscription will confirm.
   */
  const sendUpdateCallAgenda = async (callId, agenda, username) => {
    const AGENDA_FIELDS = ['Agenda', 'AgendaSource', 'AgendaUpdatedBy', 'AgendaUpdatedAt'];
    let previous;
    setCalls((currentCalls) => {
      const existing = currentCalls.find((c) => c.CallId === callId);
      previous = Object.fromEntries(AGENDA_FIELDS.map((field) => [field, existing?.[field]]));
      return currentCalls.map((c) =>
        c.CallId === callId
          ? {
              ...c,
              Agenda: agenda,
              AgendaSource: 'ui',
              AgendaUpdatedBy: username ?? c.AgendaUpdatedBy,
              AgendaUpdatedAt: new Date().toISOString(),
            }
          : c,
      );
    });
    try {
      await client.graphql({
        query: updateCallAgenda,
        variables: { input: { CallId: callId, Agenda: agenda } },
      });
      return true;
    } catch (error) {
      logger.error('failed to update the meeting agenda', error);
      const refused = JSON.stringify(error?.errors ?? error ?? '').includes('condition failure');
      setErrorMessage(
        refused
          ? 'you do not have permission to edit the agenda of this meeting'
          : 'failed to save the agenda - please try again later',
      );
      // Roll back only if what is on screen is still what THIS call put there.
      setCalls((currentCalls) =>
        currentCalls.map((c) => (c.CallId === callId && c.Agenda === agenda ? { ...c, ...previous } : c)),
      );
      return false;
    }
  };

  /**
   * Store part of a meeting's preparation: its labels, audience, meeting
   * context, checklist or one checklist item (`kind`, one of
   * PREPARATION_MUTATIONS). `input` is the mutation's input without CallId.
   *
   * Not optimistic: the server checks every limit and decides the merge of a
   * replaced checklist and who an item's status is from, so the page shows
   * what it stored. The answer is merged at once (the subscription brings the
   * same to every other open page). Returns `{ ok, message }`, where a refusal
   * carries the server's message for the panel to show.
   */
  const sendUpdateMeetingPreparation = useCallback(async (callId, kind, input) => {
    const [field, query] = PREPARATION_MUTATIONS[kind] || [];
    if (!query) return { ok: false, message: `unknown change ${kind}` };
    try {
      const response = await client.graphql({ query, variables: { input: { CallId: callId, ...input } } });
      const stored = response?.data?.[field];
      if (stored) {
        setCalls((currentCalls) => currentCalls.map((c) => (c.CallId === callId ? mergeCallUpdate(c, stored) : c)));
      }
      // The stored meeting as the mutation answered it, for a caller that reports on it.
      return { ok: true, message: '', stored: stored || null };
    } catch (error) {
      logger.error(`failed to save the meeting ${kind}`, error);
      return { ok: false, message: preparationErrorMessage(error) };
    }
  }, []);

  /**
   * Ask the backend to read a meeting's transcript for a stated agenda.
   *
   * Nothing is patched into state here: a found agenda is stored through
   * updateCallAgenda and arrives through onUpdateCall. Returns the backend's own
   * answer so the panel can say what happened, including "none was stated".
   */
  const sendDeriveCallAgenda = useCallback(async (callId) => {
    try {
      const response = await client.graphql({ query: deriveCallAgenda, variables: { input: { CallId: callId } } });
      return response?.data?.deriveCallAgenda ?? { Success: false, Message: 'no answer from the server' };
    } catch (error) {
      logger.error('failed to derive the meeting agenda', error);
      // A timeout is not a refusal: a pass that outlasts AppSync's limit still
      // finishes, so the panel is told the result may yet arrive. Any other
      // failure -- refused, unreachable, an error in the resolver -- is one.
      return isRequestTimeout(error)
        ? { Success: false, Message: 'the request timed out', NoAnswer: true }
        : { Success: false, Message: 'could not derive an agenda' };
    }
  }, []);

  /**
   * Ask live guidance for a digest of the meeting so far, which it publishes to
   * the meeting's notifications. Returns the backend's answer; a request that
   * failed or that AppSync stopped waiting for answers `{ Success: false,
   * Failed: true }`, since the digest may still arrive in the notifications.
   */
  const sendRequestMeetingDigest = useCallback(async (callId) => {
    try {
      const response = await client.graphql({ query: requestMeetingDigest, variables: { CallId: callId } });
      return response?.data?.requestMeetingDigest ?? { Success: false, Failed: true };
    } catch (error) {
      logger.error('failed to request a meeting digest', error);
      return { Success: false, Failed: true };
    }
  }, []);

  /**
   * Ask the backend to summarise a meeting again.
   *
   * Nothing is patched into state here: the run outlives the request, and the
   * new summary arrives through onUpdateCall like an end-of-meeting one does.
   * Returns the backend's own answer so the caller can say what happened.
   * `summaryProfile` writes this summary with that profile; omitted, the
   * meeting's own.
   */
  const sendRegenerateCallSummary = useCallback(async (callId, summaryProfile = undefined) => {
    try {
      const response = await client.graphql({
        query: regenerateCallSummary,
        variables: { input: { CallId: callId, ...(summaryProfile ? { SummaryProfile: summaryProfile } : {}) } },
      });
      return response?.data?.regenerateCallSummary ?? { Success: false, Message: 'no answer from the server' };
    } catch (error) {
      logger.error('failed to start regenerating the summary', error);
      return { Success: false, Message: 'request failed' };
    }
  }, []);

  return {
    calls,
    callTranscriptPerCallId,
    isCallsListLoading,
    getCallDetailsFromCallIds,
    sendGetTranscriptSegmentsRequest,
    sendUpdateSpeakerIdentities,
    sendResolveSpeakerNames,
    sendUpdateCallSummary,
    sendRegenerateCallSummary,
    sendUpdateCallAgenda,
    sendDeriveCallAgenda,
    sendUpdateMeetingPreparation,
    sendRequestMeetingDigest,
    setIsCallsListLoading,
    setLiveTranscriptCallId,
    // New date-range-based API (replaces setPeriodsToLoad/periodsToLoad)
    setDateRange,
    dateRange,
    // Server-side total for the current range (null until loaded)
    totalCallCount,
    totalCallCountTruncated,
  };
};

export default useCallsGraphQlApi;
