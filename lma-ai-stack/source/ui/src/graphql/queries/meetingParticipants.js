/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * A meeting's participant list against the user pool, for the meeting's owner
 * and Admins: whether each person has an LMA account (none, or its role), and
 * Participant accounts for the people who have none. The meeting is named by
 * CallId, or by VirtualParticipantId before the Virtual Participant has created
 * it. See docs/user-management.md#participant-accounts-for-a-meeting.
 */
export const getMeetingParticipantAccounts = /* GraphQL */ `
  query GetMeetingParticipantAccounts($CallId: ID, $VirtualParticipantId: ID) {
    getMeetingParticipantAccounts(CallId: $CallId, VirtualParticipantId: $VirtualParticipantId) {
      name
      email
      account
    }
  }
`;

/**
 * The participant list of the meeting a Virtual Participant created, for its
 * page, which shows and changes that list once the meeting exists.
 */
export const getCallParticipants = /* GraphQL */ `
  query GetCallParticipants($CallId: ID!) {
    getCall(CallId: $CallId) {
      CallId
      Owner
      Participants {
        name
        email
      }
    }
  }
`;

/**
 * Replace the participant list from a Virtual Participant's page, named by its
 * id: the answer is the meeting once the meeting exists (its list was changed),
 * and null before (the Virtual Participant's own list was changed).
 */
export const updateVirtualParticipantMeetingParticipants = /* GraphQL */ `
  mutation UpdateCallParticipants($input: UpdateCallParticipantsInput!) {
    updateCallParticipants(input: $input) {
      CallId
      Owner
      Participants {
        name
        email
      }
    }
  }
`;

/**
 * The participant list editor's account search, for the meeting's owner and
 * Admins: at most 10 accounts whose display name, short name or email address
 * starts with the text (at least 3 characters), each with its display name and
 * address only.
 */
export const searchAccounts = /* GraphQL */ `
  query SearchAccounts($text: String!) {
    searchAccounts(text: $text) {
      name
      email
      nameConfirmed
    }
  }
`;

export const createParticipantAccounts = /* GraphQL */ `
  mutation CreateParticipantAccounts($input: CreateParticipantAccountsInput!) {
    createParticipantAccounts(input: $input) {
      results {
        email
        outcome
        message
      }
      created
      remainingToday
    }
  }
`;
