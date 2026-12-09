/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { canonicalSentiment } from './channels';
import getRecordingStatus from './get-recording-status';
import { getSentimentTrendLabel, getWeightedSentimentLabel } from './sentiment';

/**
 * The meeting with no recording links once its recordings have been deleted
 * under the Retention settings (recordingsDeletedAt), and as it is otherwise.
 * The deletion removes the links from the meeting record with the files, and a
 * recording stored afterwards is deleted when it arrives; this keeps a copy
 * read before the deletion, or one that has not caught up yet, from offering a
 * file that is gone. A meeting deletion that stopped after it deleted the
 * recordings sets recordingsDeletedAt too (recordingDeletionTrigger
 * 'meeting-deleted'), but keeps the links on the record; this is what hides
 * them then. See docs/transcript-deletion.md.
 */
export const withoutDeletedRecordings = (meeting) =>
  meeting?.recordingsDeletedAt
    ? {
        ...meeting,
        recordingUrl: null,
        videoRecordingUrl: null,
        recordingUrls: [],
        recordingUrlSessions: [],
        videoRecordingUrls: [],
        videoRecordingUrlSessions: [],
      }
    : meeting;

/* Maps call attributes from API to a format that can be used in tables and panel */
// eslint-disable-next-line arrow-body-style
const mapCallsAttributes = (calls) => {
  return calls.map((item) => {
    const {
      CallId: callId,
      AgentId: agentId,
      CallSummaryText: callSummaryText,
      CallSummaryState: callSummaryState,
      SpeakerIdentities: speakerIdentities,
      Agenda: agenda,
      AgendaSource: agendaSource,
      AgendaUpdatedBy: agendaUpdatedBy,
      AgendaUpdatedAt: agendaUpdatedAt,
      Labels: labels,
      Audience: audience,
      MeetingMetadataUpdatedAt: meetingMetadataUpdatedAt,
      MeetingContext: meetingContext,
      MeetingContextUpdatedBy: meetingContextUpdatedBy,
      MeetingContextUpdatedAt: meetingContextUpdatedAt,
      Checklist: checklist,
      ChecklistUpdatedAt: checklistUpdatedAt,
      // The meeting's summary profile (absent: the default), the action items
      // listed with its summary, and the platform a Virtual Participant joined.
      SummaryProfile: summaryProfile,
      // Whether live guidance reads the meeting (docs/live-guidance.md).
      GuidanceEnabled: guidanceEnabled,
      ActionItems: actionItems,
      MeetingPlatform: meetingPlatform,
      // The people expected at the meeting; selected by getCall only.
      Participants: participants,
      ParticipantsUpdatedBy: participantsUpdatedBy,
      ParticipantsUpdatedAt: participantsUpdatedAt,
      // Whether the assistant keeps the meeting's whiteboards updated.
      WhiteboardsEnabled: whiteboardsEnabled,
      // The meeting playbook applied to the meeting (docs/meeting-playbooks.md).
      Playbook: playbook,
      PlaybookUpdatedAt: playbookUpdatedAt,
      TranscriptDeletionScheduledFor: transcriptDeletionScheduledFor,
      TranscriptDeletedAt: transcriptDeletedAt,
      TranscriptDeletionScope: transcriptDeletionScope,
      TranscriptSegmentsDeleted: transcriptSegmentsDeleted,
      TranscriptFilesDeleted: transcriptFilesDeleted,
      // The same for the recordings, under their own Retention setting.
      RecordingDeletionScheduledFor: recordingDeletionScheduledFor,
      RecordingsDeletedAt: recordingsDeletedAt,
      RecordingFilesDeleted: recordingFilesDeleted,
      RecordingDeletionTrigger: recordingDeletionTrigger,
      // When the meeting record expires (epoch seconds), by the deployment's
      // days to keep meeting records.
      ExpiresAfter: expiresAfter,
      CreatedAt: callTimestamp,
      // The name given for the other participants (CustomerPhoneNumber is the
      // stored attribute's historical name); see resolveSpeaker.
      CustomerPhoneNumber: remoteParticipantName,
      // The label the capturing client gave the meeting's system side; a
      // Virtual Participant writes 'LMA System' (see meeting-context.js).
      SystemPhoneNumber: systemLabel,
      UpdatedAt: updatedAt,
      RecordingUrl: recordingUrl,
      VideoRecordingUrl: videoRecordingUrl,
      // Every capture session's recording links with the session of each, and
      // where each session starts on the transcript: what the player reads to
      // play a continued meeting's sessions in turn (playbackSessions).
      RecordingUrls: recordingUrls,
      RecordingUrlSessions: recordingUrlSessions,
      VideoRecordingUrls: videoRecordingUrls,
      VideoRecordingUrlSessions: videoRecordingUrlSessions,
      Sessions: sessions,
      SessionNumber: sessionNumber,
      SessionOffsetSeconds: sessionOffsetSeconds,
      SessionStartedNumber: sessionStartedNumber,
      // How the meeting was captured and transcribed, as its START recorded it;
      // absent on a meeting started before these were stored (meeting-context.js).
      CaptureSource: captureSource,
      TranscriptionEngine: transcriptionEngine,
      TranscriptionLanguage: transcriptionLanguage,
      SpeakerSeparation: speakerSeparation,
      // The languages the speech engine identified, in the order first heard;
      // absent when it named none (detected-languages.js).
      DetectedLanguages: detectedLanguages,
      // Whether transcription is paused from the meeting chat (LMA pause), as a
      // JSON string; read by TranscriptionPauseAlert.
      TranscriptionPause: transcriptionPause,
      // Why an uploaded meeting could not be transcribed, one sentence; read by
      // TranscriptionFailureAlert. Absent on every other meeting.
      FailureReason: failureReason,
      TotalConversationDurationMillis: totalConversationDurationMillis = 0,
      Sentiment: storedSentiment = {},
      Owner: owner,
      SharedWith: sharedWith,
      ListPK: listPK,
      ListSK: listSK,
    } = item;
    const recordingStatus = getRecordingStatus(item);
    // Keyed REMOTE and LOCAL, also for a meeting stored before 0.4.0 under CALLER
    // and AGENT. The caller*/agent* names below are the REMOTE and LOCAL values.
    const sentiment = canonicalSentiment(storedSentiment);

    const callerAverageSentiment = sentiment?.OverallSentiment?.REMOTE || 0;
    const callerSentimentLabel = getWeightedSentimentLabel(callerAverageSentiment);
    const agentAverageSentiment = sentiment?.OverallSentiment?.LOCAL || 0;
    const agentSentimentLabel = getWeightedSentimentLabel(agentAverageSentiment);

    const callerSentimentByQuarter = sentiment?.SentimentByPeriod?.QUARTER?.REMOTE || [];
    const callerSentimentTrendLabel = getSentimentTrendLabel(callerSentimentByQuarter);
    const agentSentimentByQuarter = sentiment?.SentimentByPeriod?.QUARTER?.LOCAL || [];
    const agentSentimentTrendLabel = getSentimentTrendLabel(agentSentimentByQuarter);

    return withoutDeletedRecordings({
      callId,
      agentId,
      callSummaryText,
      // Raw JSON string; parsed by the readers via parseSummaryState, so a
      // meeting with no state at all reads as a generated summary with nothing
      // running rather than breaking the mapping.
      callSummaryState,
      // Raw JSON string; parsed by the readers via parseSpeakerIdentities so a
      // malformed blob degrades to "no names" instead of breaking the mapping.
      speakerIdentities,
      agenda,
      agendaSource,
      agendaUpdatedBy,
      agendaUpdatedAt,
      // The meeting's preparation; see docs/meeting-context-and-checklist.md.
      labels,
      audience,
      meetingMetadataUpdatedAt,
      meetingContext,
      meetingContextUpdatedBy,
      meetingContextUpdatedAt,
      checklist,
      checklistUpdatedAt,
      summaryProfile,
      guidanceEnabled,
      actionItems,
      meetingPlatform,
      participants,
      participantsUpdatedBy,
      participantsUpdatedAt,
      whiteboardsEnabled,
      playbook: playbook ?? null,
      playbookUpdatedAt,
      transcriptDeletionScheduledFor,
      transcriptDeletedAt,
      transcriptDeletionScope,
      transcriptSegmentsDeleted,
      transcriptFilesDeleted,
      recordingDeletionScheduledFor,
      recordingsDeletedAt,
      recordingFilesDeleted,
      recordingDeletionTrigger,
      expiresAfter,
      remoteParticipantName,
      systemLabel,
      updatedAt,
      recordingUrl,
      videoRecordingUrl,
      recordingUrls,
      recordingUrlSessions,
      videoRecordingUrls,
      videoRecordingUrlSessions,
      sessions,
      sessionNumber,
      sessionOffsetSeconds,
      sessionStartedNumber,
      captureSource,
      transcriptionEngine,
      transcriptionLanguage,
      speakerSeparation,
      transcriptionPause,
      failureReason,
      detectedLanguages: Array.isArray(detectedLanguages) ? detectedLanguages.filter(Boolean) : [],
      totalConversationDurationMillis,
      conversationDurationTimeStamp: new Date(totalConversationDurationMillis).toISOString().substr(11, 8),
      sentiment,
      // change callTimestamp to a sortable date format
      initiationTimeStamp: new Date(callTimestamp).toISOString(),
      recordingStatusLabel: recordingStatus.label,
      recordingStatusIcon: recordingStatus.icon,
      callerAverageSentiment,
      callerSentimentLabel,
      callerSentimentTrendLabel,
      agentAverageSentiment,
      agentSentimentLabel,
      agentSentimentTrendLabel,
      owner,
      sharedWith,
      listPK,
      listSK,
    });
  });
};

/**
 * A newer copy of the meeting a page shows (mapped), keeping from the copy on
 * screen the fields that only getCall selects when the newer copy has none.
 *
 * The meeting page reads its meeting with getCall, then takes up the copy in
 * the shared meeting list whenever the meeting changes. That copy is built from
 * the list query and the onUpdateCall subscription, and neither carries these
 * fields for an update the Kinesis pipeline made: a page opened during a live
 * meeting would otherwise lose them at the first transcript update.
 *
 * The agenda is one unit keyed on agendaUpdatedAt, as in mergeCallUpdate:
 * every agenda write sets that timestamp, so a copy that has one is
 * authoritative for all four fields, including an agenda that was cleared. The
 * meeting preparation is three such units: the labels and audience, keyed on
 * meetingMetadataUpdatedAt; the meeting context, on meetingContextUpdatedAt;
 * and the checklist, on checklistUpdatedAt.
 */
export const adoptMeetingCopy = (current, incoming) => {
  if (!current || !incoming) return incoming;
  const keep = (field) =>
    incoming[field] === undefined || incoming[field] === null ? current[field] : incoming[field];
  return withoutDeletedRecordings({
    ...incoming,
    ...(incoming.agendaUpdatedAt
      ? {}
      : {
          agenda: current.agenda,
          agendaSource: current.agendaSource,
          agendaUpdatedBy: current.agendaUpdatedBy,
          agendaUpdatedAt: current.agendaUpdatedAt,
        }),
    ...(incoming.meetingMetadataUpdatedAt
      ? {}
      : {
          labels: current.labels,
          audience: current.audience,
          meetingMetadataUpdatedAt: current.meetingMetadataUpdatedAt,
        }),
    ...(incoming.meetingContextUpdatedAt
      ? {}
      : {
          meetingContext: current.meetingContext,
          meetingContextUpdatedBy: current.meetingContextUpdatedBy,
          meetingContextUpdatedAt: current.meetingContextUpdatedAt,
        }),
    ...(incoming.checklistUpdatedAt
      ? {}
      : { checklist: current.checklist, checklistUpdatedAt: current.checklistUpdatedAt }),
    captureSource: keep('captureSource'),
    transcriptionEngine: keep('transcriptionEngine'),
    transcriptionLanguage: keep('transcriptionLanguage'),
    speakerSeparation: keep('speakerSeparation'),
    transcriptDeletionScheduledFor: keep('transcriptDeletionScheduledFor'),
    transcriptDeletedAt: keep('transcriptDeletedAt'),
    transcriptDeletionScope: keep('transcriptDeletionScope'),
    transcriptSegmentsDeleted: keep('transcriptSegmentsDeleted'),
    transcriptFilesDeleted: keep('transcriptFilesDeleted'),
    recordingDeletionScheduledFor: keep('recordingDeletionScheduledFor'),
    recordingsDeletedAt: keep('recordingsDeletedAt'),
    recordingFilesDeleted: keep('recordingFilesDeleted'),
    recordingDeletionTrigger: keep('recordingDeletionTrigger'),
    expiresAfter: keep('expiresAfter'),
    transcriptionPause: keep('transcriptionPause'),
    // Not selected by the list query; never cleared once written.
    failureReason: keep('failureReason'),
    // The session playback fields: every write published to onUpdateCall
    // selects them, but the meeting list's copy comes from listCallsDateRange,
    // which does not, and a Lambda or schema older than these fields publishes
    // them as null. Either would otherwise clear what getCall read.
    recordingUrls: keep('recordingUrls'),
    recordingUrlSessions: keep('recordingUrlSessions'),
    videoRecordingUrls: keep('videoRecordingUrls'),
    videoRecordingUrlSessions: keep('videoRecordingUrlSessions'),
    sessions: keep('sessions'),
    sessionNumber: keep('sessionNumber'),
    sessionOffsetSeconds: keep('sessionOffsetSeconds'),
    sessionStartedNumber: keep('sessionStartedNumber'),
    // Selected by every write published to onUpdateCall but not by the list
    // query. A null is a cleared profile, so only an absent one is kept.
    summaryProfile: incoming.summaryProfile === undefined ? current.summaryProfile : incoming.summaryProfile,
    actionItems: keep('actionItems'),
    // Not selected by the list query or the Kinesis pipeline's updates.
    guidanceEnabled: keep('guidanceEnabled'),
    meetingPlatform: keep('meetingPlatform'),
    // Selected by getCall and updateCallParticipants only; a cleared list is [].
    participants: keep('participants'),
    participantsUpdatedBy: keep('participantsUpdatedBy'),
    participantsUpdatedAt: keep('participantsUpdatedAt'),
    // Selected by getCall, onUpdateCall and updateCallWhiteboards only; a write
    // that does not select it arrives with it null, which keeps the copy held.
    whiteboardsEnabled: keep('whiteboardsEnabled'),
    // The playbook: a copy that names when it last changed is authoritative,
    // a removed playbook (null) included; one that does not (a write that does
    // not select it, or the list query) keeps the copy held.
    ...(incoming.playbookUpdatedAt
      ? {}
      : { playbook: current.playbook ?? null, playbookUpdatedAt: current.playbookUpdatedAt }),
  });
};

/** Whether a newer copy of a meeting carries a different agenda from the copy on screen. */
export const agendaChanged = (current, incoming) =>
  Boolean(incoming?.agendaUpdatedAt) && incoming.agendaUpdatedAt !== current?.agendaUpdatedAt;

/**
 * Whether a newer copy of a meeting carries different preparation (labels,
 * audience, meeting context, checklist or participant list) from the copy on
 * screen. Those writes leave UpdatedAt alone, as an agenda write does.
 */
export const preparationChanged = (current, incoming) =>
  [
    'meetingMetadataUpdatedAt',
    'meetingContextUpdatedAt',
    'checklistUpdatedAt',
    'participantsUpdatedAt',
    'playbookUpdatedAt',
  ].some((field) => Boolean(incoming?.[field]) && incoming[field] !== current?.[field]);

/**
 * Whether a newer copy of a meeting turns one of its switches (live guidance,
 * the whiteboards assistant) the other way from the copy on screen. Those
 * writes leave UpdatedAt alone, as an agenda write does. A copy that carries
 * no value for a switch (null or absent: a write that does not select it, or
 * the list query) says nothing about it.
 */
export const switchesChanged = (current, incoming) =>
  ['guidanceEnabled', 'whiteboardsEnabled'].some(
    (field) => typeof incoming?.[field] === 'boolean' && incoming[field] !== current?.[field],
  );

export default mapCallsAttributes;
