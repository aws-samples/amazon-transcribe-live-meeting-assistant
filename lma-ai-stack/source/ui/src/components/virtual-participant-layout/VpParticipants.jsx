/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React, { useEffect, useState } from 'react';
import PropTypes from 'prop-types';
import { ConsoleLogger } from 'aws-amplify/utils';
import { generateClient } from '../../api/client-shim';

import MeetingParticipants from '../call-panel/MeetingParticipants';
import {
  getCallParticipants,
  updateVirtualParticipantMeetingParticipants,
} from '../../graphql/queries/meetingParticipants';
import listMeetingNotifications from '../../graphql/queries/listMeetingNotifications';
import { participantListRequests } from '../call-panel/participant-list-requests';

const client = generateClient();
const logger = new ConsoleLogger('VpParticipants');

/** How often, and how many times, the meeting record is looked for once the row names a CallId. */
export const MEETING_LOOKUP_INTERVAL_MS = 5000;
const MEETING_LOOKUPS = 120;

/** The most of the meeting's notifications read for its requests to be added. */
const REQUEST_NOTIFICATIONS_READ = 200;

const errorText = (error, fallback) => error?.errors?.[0]?.message || error?.message || fallback;

/**
 * The Participants section of a Virtual Participant's page, at any status.
 *
 * One list at a time. Until the Virtual Participant has created its meeting,
 * the list shown and changed is the one on the Virtual Participant (it reads
 * it again just before it creates the meeting, so a change made while it joins
 * reaches the meeting). Once the meeting record exists, the list shown and
 * changed is the meeting's, the same one its meeting page shows; the server
 * decides which (updateCallParticipants named by VirtualParticipantId). See
 * docs/virtual-participant.md#participant-list.
 */
const VpParticipants = ({ vp, username = '', isAdmin = false, onVpListSaved = () => {} }) => {
  // The meeting's list once the meeting exists; null before (or unreadable).
  const [meetingList, setMeetingList] = useState(null);
  const callId = vp?.CallId || '';
  const owner = vp?.Owner || '';

  useEffect(() => {
    let cancelled = false;
    let timer = null;
    if (!callId) {
      setMeetingList(null);
      return undefined;
    }
    // The CallId is on the row a few seconds (or, while the Virtual Participant
    // waits to be admitted, minutes) before the meeting record exists, so the
    // record is looked for again until it is found, for a bounded time.
    let attempts = 0;
    const look = async () => {
      let found = null;
      try {
        const response = await client.graphql({ query: getCallParticipants, variables: { CallId: callId } });
        const meeting = response?.data?.getCall;
        // Followed only when the meeting has the Virtual Participant's owner, as the server follows it.
        found = meeting && meeting.Owner === owner ? meeting.Participants || [] : null;
      } catch (error) {
        // No meeting yet, or one this viewer cannot read: the Virtual Participant's list is shown.
        logger.debug('the meeting’s participant list was not read', error);
      }
      if (cancelled) return;
      setMeetingList(found);
      attempts += 1;
      if (found === null && attempts < MEETING_LOOKUPS) timer = setTimeout(look, MEETING_LOOKUP_INTERVAL_MS);
    };
    look();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
    // Looked for afresh as the status moves on, too.
  }, [callId, owner, vp?.status]);

  const isOwner = Boolean(username) && owner === username;
  const canManage = isAdmin || isOwner;

  // Once the meeting exists, a request to be added made on it is the meeting's
  // notification rather than the row's (participant-list-requests.js), so the
  // owner and Admins see those here too, read with the meeting's list.
  const [meetingRequests, setMeetingRequests] = useState([]);
  const meetingFound = meetingList !== null;
  useEffect(() => {
    let cancelled = false;
    if (!canManage || !callId || !meetingFound) {
      setMeetingRequests([]);
      return undefined;
    }
    (async () => {
      try {
        const response = await client.graphql({
          query: listMeetingNotifications,
          variables: { callId, category: 'meeting', limit: REQUEST_NOTIFICATIONS_READ, newestFirst: true },
        });
        const items = response?.data?.listMeetingNotifications?.Items || [];
        if (!cancelled) setMeetingRequests(participantListRequests(items));
      } catch (error) {
        logger.debug('the meeting’s requests to be added were not read', error);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [canManage, callId, meetingFound, vp?.status]);

  // The row's requests and the meeting's, once per address.
  const requests = [...(vp.participantListRequests || []), ...meetingRequests].filter(
    (r, i, all) => r?.email && all.findIndex((o) => o?.email?.toLowerCase() === r.email.toLowerCase()) === i,
  );

  const save = async (participants) => {
    try {
      const response = await client.graphql({
        query: updateVirtualParticipantMeetingParticipants,
        variables: { input: { VirtualParticipantId: vp.id, Participants: participants } },
      });
      const meeting = response?.data?.updateCallParticipants;
      if (meeting) setMeetingList(meeting.Participants || []);
      else onVpListSaved(participants);
      return { ok: true };
    } catch (error) {
      logger.error('could not save the participant list', error);
      return { ok: false, message: errorText(error, 'The change could not be saved.') };
    }
  };

  return (
    <MeetingParticipants
      participants={meetingList ?? vp.participants ?? []}
      callId=""
      virtualParticipantId={vp.id}
      canManage={canManage}
      isOwner={isOwner}
      isAdmin={!!isAdmin}
      meetingName={vp.meetingName || ''}
      owner={owner}
      scheduledFor={vp.scheduledFor || ''}
      requests={requests}
      onSave={canManage ? save : undefined}
      description={
        meetingList
          ? "This is the meeting's list, the same one its meeting page shows."
          : 'The Virtual Participant puts this list on the meeting when it creates it.'
      }
    />
  );
};

VpParticipants.propTypes = {
  vp: PropTypes.shape({
    id: PropTypes.string.isRequired,
    CallId: PropTypes.string,
    Owner: PropTypes.string,
    status: PropTypes.string,
    meetingName: PropTypes.string,
    scheduledFor: PropTypes.string,
    participants: PropTypes.arrayOf(PropTypes.shape({ name: PropTypes.string, email: PropTypes.string })),
    participantListRequests: PropTypes.arrayOf(PropTypes.shape({ name: PropTypes.string, email: PropTypes.string })),
  }).isRequired,
  username: PropTypes.string,
  isAdmin: PropTypes.bool,
  // The Virtual Participant's own list was changed (no meeting yet).
  onVpListSaved: PropTypes.func,
};

export default VpParticipants;
