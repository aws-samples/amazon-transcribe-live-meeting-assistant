/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Store a meeting's summary text, the state object beside it, or both.
 *
 * Both fields are optional server-side so the same mutation can record a
 * regeneration starting or failing without touching the text. From the UI only
 * the hand-edit path uses it, which always sends both.
 *
 * The selection set must be the FULL Call field set -- matching onUpdateCall's --
 * not just the fields being written. This mutation is in onUpdateCall's
 * @aws_subscribe list, and AppSync publishes the mutation's own response to
 * subscribers: any field the subscription selects that the mutation did not
 * arrives as null. Since the subscription handler replaces the stored call with
 * what it receives, a two-field payload would blank out the meeting's status,
 * timestamps and speaker names in every connected client's meeting list. Every
 * other browser-reachable Call mutation enumerates the full set for the same
 * reason. The pipeline's own Call mutations select CallSummaryState only when
 * the deployed schema declares it; when one arrives without it, mergeCallUpdate
 * (in use-calls-graphql-api.js) carries the stored value over.
 */
export default /* GraphQL */ `
  mutation UpdateCallSummaryText($input: UpdateCallSummaryTextInput!) {
    updateCallSummaryText(input: $input) {
      PK
      SK
      CallId
      AgentId
      CallSummaryText
      CallSummaryState
      SpeakerIdentities
      Agenda
      AgendaSource
      AgendaUpdatedBy
      AgendaUpdatedAt
      Labels {
        Key
        Value
      }
      Audience
      MeetingMetadataUpdatedAt
      MeetingContext
      MeetingContextUpdatedBy
      MeetingContextUpdatedAt
      Checklist {
        ItemId
        Text
        Kind
        Priority
        Source
        Status
        StatusSource
        Evidence {
          SegmentId
          StartTime
          Quote
        }
        Note
        UpdatedBy
        UpdatedAt
      }
      ChecklistUpdatedAt
      SummaryProfile
      GuidanceEnabled
      ActionItems {
        Text
        Owner
        DueDate
        DueText
        StartTime
        SegmentId
      }
      MeetingPlatform
      WhiteboardsEnabled
      Playbook {
        SkillId
        Name
        DisplayName
        Requested
        AppliedAt
        AppliedBy
        Origin
        Guidance {
          Checks
          Assertiveness
          MaxItemsPer10Min
        }
        QuickActions {
          Label
          Prompt
        }
        Whiteboards {
          WhiteboardId
          Title
          Template
          Reused
        }
        Notes
        Previous {
          GuidanceEnabled
          WhiteboardsEnabled
        }
      }
      PlaybookUpdatedAt
      Status
      FailureReason
      UpdatedAt
      CreatedAt
      CustomerPhoneNumber
      SystemPhoneNumber
      RecordingUrl
      VideoRecordingUrl
      RecordingUrls
      RecordingUrlSessions
      VideoRecordingUrls
      VideoRecordingUrlSessions
      SessionNumber
      SessionOffsetSeconds
      SessionStartedNumber
      Sessions {
        SessionNumber
        OffsetSeconds
        StartedAt
      }
      Owner
      SharedWith
      TotalConversationDurationMillis
      DetectedLanguages
      TranscriptionPause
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
  }
`;
