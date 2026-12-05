/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

export default /* GraphQL */ `
  query ListCallsDateRange($startDateTime: AWSDateTime!, $endDateTime: AWSDateTime!, $limit: Int, $nextToken: String) {
    listCallsDateRange(startDateTime: $startDateTime, endDateTime: $endDateTime, limit: $limit, nextToken: $nextToken) {
      Calls {
        PK
        SK
        CallId
        AgentId
        Owner
        SharedWith
        CallSummaryText
        # Selected here as well as in getCall, for the same reason
        # SpeakerIdentities is below: the meetings-list split panel renders the
        # meeting detail from a list-derived object, which exists before
        # setCallsDeduped has any stored value to carry over. Without this the
        # panel would read a hand-edited summary as generated and show no
        # regeneration in flight.
        CallSummaryState
        # Selected here as well as in getCall, even though only the open meeting
        # needs it. The meetings-list split panel renders the full meeting
        # detail from a list-derived object, and a rename made there with this
        # field absent writes a map with every other name, merge, override and
        # candidate missing -- destroying them. A little extra payload per
        # meeting is much cheaper than that.
        SpeakerIdentities
        # Labels and audience for the meeting list's filters. The meeting
        # context and checklist are not listed: the split panel reads each
        # meeting through getCall.
        Labels {
          Key
          Value
        }
        Audience
        MeetingMetadataUpdatedAt
        CreatedAt
        CustomerPhoneNumber
        Status
        SystemPhoneNumber
        UpdatedAt
        RecordingUrl
        VideoRecordingUrl
        # The deletion notices above the transcript read these. The meetings
        # list's split panel and a meeting opened from the list render from this
        # row, so without them the notices show nothing until getCall returns.
        TranscriptDeletionScheduledFor
        TranscriptDeletedAt
        TranscriptDeletionScope
        TranscriptSegmentsDeleted
        TranscriptFilesDeleted
        RecordingDeletionScheduledFor
        RecordingsDeletedAt
        RecordingFilesDeleted
        RecordingDeletionTrigger
        TotalConversationDurationMillis
        Sentiment {
          OverallSentiment {
            REMOTE
            LOCAL
            AGENT
            CALLER
          }
          SentimentByPeriod {
            QUARTER {
              REMOTE {
                BeginOffsetMillis
                EndOffsetMillis
                Score
              }
              LOCAL {
                BeginOffsetMillis
                EndOffsetMillis
                Score
              }
              AGENT {
                BeginOffsetMillis
                EndOffsetMillis
                Score
              }
              CALLER {
                BeginOffsetMillis
                EndOffsetMillis
                Score
              }
            }
          }
        }
      }
      nextToken
    }
  }
`;
