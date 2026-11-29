/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * One meeting's live guidance status, read from the live guidance analyzer:
 * whether it is on, the checks it runs and where they come from, and when a
 * run last read the meeting. See docs/live-guidance.md.
 */
export default /* GraphQL */ `
  query MeetingGuidanceStatus($CallId: ID!) {
    meetingGuidanceStatus(CallId: $CallId) {
      CallId
      Available
      Enabled
      ChecksFrom
      Checks
      LastRunAt
      RunCount
      MinNewSegments
      IntervalSeconds
    }
  }
`;
