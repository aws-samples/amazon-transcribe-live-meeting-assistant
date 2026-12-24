/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/* eslint-disable */

export const listUsers = /* GraphQL */ `
  query ListUsers {
    listUsers {
      users {
        username
        email
        role
        status
        enabled
        createdAt
        lastSignInAt
        lastActiveAt
        accountName
        displayName
        shortNames
        unconfirmedNames
        phoneNumbers
        unconfirmedPhoneNumbers
      }
      lastSignInAvailable
    }
  }
`;

export const createUser = /* GraphQL */ `
  mutation CreateUser($input: CreateUserInput!) {
    createUser(input: $input) {
      username
      email
      role
      status
      enabled
      createdAt
      displayName
      shortNames
    }
  }
`;

// A user's names in meetings, set by an Admin.
export const setUserAccountNames = /* GraphQL */ `
  mutation SetUserAccountNames($input: SetUserAccountNamesInput!) {
    setUserAccountNames(input: $input) {
      username
      email
      accountName
      displayName
      shortNames
      unconfirmedNames
      phoneNumbers
      unconfirmedPhoneNumbers
    }
  }
`;

// The meetings the Create user form offers to invite the person to: the
// Virtual Participants the Admin can see, and the meetings of the last days.
// Two requests (the API serves one field per request), read in parallel by
// readInvitableMeetings.
export const listInvitableVirtualParticipants = /* GraphQL */ `
  query ListInvitableVirtualParticipants {
    listVirtualParticipants {
      id
      CallId
      meetingName
      status
      scheduledFor
      createdAt
    }
  }
`;

export const listInvitableCalls = /* GraphQL */ `
  query ListInvitableCalls($startDateTime: AWSDateTime!, $endDateTime: AWSDateTime!) {
    listCallsDateRange(startDateTime: $startDateTime, endDateTime: $endDateTime, limit: 50) {
      Calls {
        CallId
        CreatedAt
        Status
      }
    }
  }
`;

/** `{ listVirtualParticipants, listCallsDateRange }` for the given window. */
export const readInvitableMeetings = async (client, variables) => {
  const [vps, calls] = await Promise.all([
    client.graphql({ query: listInvitableVirtualParticipants }),
    client.graphql({ query: listInvitableCalls, variables }),
  ]);
  return {
    listVirtualParticipants: vps?.data?.listVirtualParticipants,
    listCallsDateRange: calls?.data?.listCallsDateRange,
  };
};

export const setUserRole = /* GraphQL */ `
  mutation SetUserRole($input: SetUserRoleInput!) {
    setUserRole(input: $input) {
      username
      email
      role
      status
      enabled
      createdAt
    }
  }
`;

export const deleteUser = /* GraphQL */ `
  mutation DeleteUser($input: DeleteUserInput!) {
    deleteUser(input: $input) {
      username
      success
      consentRecordsDeleted
    }
  }
`;
