/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Start now: after createVirtualParticipant has written the Virtual
 * Participant's row, startVirtualParticipant launches it. The request names the
 * row only; the server builds the launch from the row and the signed-in user
 * (virtual_participant_manager/start.py). Used by the Virtual Participant page's
 * Create form and by the embed view.
 */
export const startVirtualParticipantMutation = /* GraphQL */ `
  mutation StartVirtualParticipant($input: StartVirtualParticipantInput!) {
    startVirtualParticipant(input: $input) {
      id
      status
      errorMessage
      updatedAt
      CallId
    }
  }
`;

/** The variables of a Start now request for the Virtual Participant `id`. */
export const startVirtualParticipantVariables = (id) => ({ input: { id } });

/** The message of a refused or failed Start now, or `fallback` when it gives none. */
export const startErrorText = (error, fallback) => error?.errors?.[0]?.message || error?.message || fallback;
