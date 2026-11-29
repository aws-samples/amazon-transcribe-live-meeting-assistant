/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

// Signed links to a meeting's recordings, for an Admin or a User who can open
// the meeting (participant_meeting_resolver); see components/common/recording-links.js.
export default /* GraphQL */ `
  query GetMeetingRecordingLinks($CallId: ID!) {
    getMeetingRecordingLinks(CallId: $CallId) {
      Kind
      SessionNumber
      RecordingUrl
      Url
      ExpiresInSeconds
    }
  }
`;
