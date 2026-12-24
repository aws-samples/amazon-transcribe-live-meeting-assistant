/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 *
 * EmbedVirtualParticipant - Embeddable virtual participant component.
 * Shows VNC live view, transcript, summary, and/or chat for a VP session.
 *
 * Query params:
 *   vpId    - Virtual participant ID to load
 *   callId  - Optional: directly specify the call ID for transcript/summary/chat
 *   show    - Comma-separated panels: vnc, transcript, summary, chat, details
 *   layout  - Layout: vertical, horizontal, grid
 */
import { ConsoleLogger } from 'aws-amplify/utils';
import React, { useEffect, useState, useCallback } from 'react';
import PropTypes from 'prop-types';
import { Box, Container, Header, SpaceBetween, Spinner, Alert } from '@cloudscape-design/components';
import { generateClient } from '../../api/client-shim';

import VNCViewer from '../virtual-participant-layout/VNCViewer';
import {
  StatusBadge as VPStatusBadge,
  StatusDetails as VPStatusDetails,
  ConnectionDetails as VPConnectionDetails,
} from '../virtual-participant-layout/VirtualParticipantDetails';
import useSettingsContext from '../../contexts/settings';
import { CallsContext } from '../../contexts/calls';
import useCallsGraphQlApi from '../../hooks/use-calls-graphql-api';
import mapCallsAttributes, {
  adoptMeetingCopy,
  agendaChanged,
  preparationChanged,
  switchesChanged,
} from '../common/map-call-attributes';
import { IN_PROGRESS_STATUS } from '../common/get-recording-status';
import { CallPanel } from '../call-panel/CallPanel';

const client = generateClient();
const logger = new ConsoleLogger('EmbedVirtualParticipant');

const getVirtualParticipant = `
  query GetVirtualParticipant($id: ID!) {
    getVirtualParticipant(id: $id) {
      id
      meetingName
      meetingPlatform
      meetingId
      meetingTime
      scheduledFor
      isScheduled
      scheduleId
      status
      createdAt
      updatedAt
      owner
      Owner
      SharedWith
      CallId
      vncEndpoint
      vncPort
      vncReady
    }
  }
`;

const onUpdateVirtualParticipantDetailed = `
  subscription OnUpdateVirtualParticipant {
    onUpdateVirtualParticipant {
      id
      status
      updatedAt
      meetingName
      owner
      Owner
      SharedWith
      CallId
      vncEndpoint
      vncPort
      vncReady
      manualActionType
      manualActionMessage
      manualActionTimeoutSeconds
      manualActionStartTime
    }
  }
`;

/**
 * Full VP details panel — mirrors the main LMA Virtual Participant details page
 * by composing the exported `StatusDetails` + `ConnectionDetails` cards so the
 * embed view matches the host application's design.
 */
const VPDetailsPanel = ({ vpDetails, launchType = null }) => (
  <SpaceBetween direction="vertical" size="l">
    <VPStatusDetails
      status={vpDetails.status}
      updatedAt={vpDetails.updatedAt}
      scheduledFor={vpDetails.scheduledFor}
      launchType={launchType}
    />
    <Container header={<Header variant="h3">Connection Details</Header>}>
      <VPConnectionDetails vpDetails={vpDetails} />
    </Container>
  </SpaceBetween>
);

VPDetailsPanel.propTypes = {
  vpDetails: PropTypes.shape({
    meetingName: PropTypes.string,
    meetingPlatform: PropTypes.string,
    meetingId: PropTypes.string,
    status: PropTypes.string,
    owner: PropTypes.string,
    updatedAt: PropTypes.string,
    scheduledFor: PropTypes.string,
  }).isRequired,
  // Deployment hosting mode ('FARGATE' | 'EC2') for launch-type-aware copy.
  launchType: PropTypes.string,
};

const EmbedVirtualParticipant = ({ params, sendToParent }) => {
  const { vpId, callId: paramCallId, show, layout } = params;
  const { settings } = useSettingsContext();

  const [vpDetails, setVpDetails] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  // Call details state (for transcript/summary/chat panels)
  const [call, setCall] = useState(null);
  const [callLoading, setCallLoading] = useState(false);

  const {
    calls,
    callTranscriptPerCallId,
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
    setLiveTranscriptCallId,
    isCallsListLoading,
    setIsCallsListLoading,
    setDateRange,
    dateRange,
  } = useCallsGraphQlApi();

  const [toolsOpen, setToolsOpen] = useState(false);
  const [selectedItems, setSelectedItems] = useState([]);

  // Determine which panels to show
  const showVNC = show.includes('vnc');
  const showTranscript = show.includes('transcript');
  const showSummary = show.includes('summary');
  const showChat = show.includes('chat');
  const showDetails = show.includes('details');
  const showCallPanels = showTranscript || showSummary || showChat;

  // Load VP details
  useEffect(() => {
    if (!vpId) {
      setError('No vpId provided. Use ?vpId=<virtual-participant-id> to specify a VP.');
      setLoading(false);
      return;
    }

    const loadVP = async () => {
      try {
        setLoading(true);
        const result = await client.graphql({ query: getVirtualParticipant, variables: { id: vpId } });

        if (result.data.getVirtualParticipant) {
          const vpData = result.data.getVirtualParticipant;
          setVpDetails(vpData);

          sendToParent({
            type: 'LMA_VP_LOADED',
            vpId,
            status: vpData.status,
            callId: vpData.CallId,
          });
        } else {
          setError('Virtual Participant not found');
        }
      } catch (err) {
        logger.error('Error loading VP details:', err);
        setError('Failed to load Virtual Participant details');
      } finally {
        setLoading(false);
      }
    };

    loadVP();
  }, [vpId]);

  // Subscribe to VP updates
  useEffect(() => {
    if (!vpId) return undefined;

    const subscription = client.graphql({ query: onUpdateVirtualParticipantDetailed }).subscribe({
      next: (message) => {
        const updated = message?.data?.onUpdateVirtualParticipant;
        if (updated && updated.id === vpId) {
          setVpDetails((prev) => ({
            ...prev,
            status: updated.status,
            updatedAt: updated.updatedAt,
            CallId: updated.CallId || prev?.CallId,
            vncEndpoint: updated.vncEndpoint || prev?.vncEndpoint,
            vncPort: updated.vncPort || prev?.vncPort,
            vncReady: updated.vncReady !== undefined ? updated.vncReady : prev?.vncReady,
            manualActionType: updated.manualActionType || prev?.manualActionType,
            manualActionMessage: updated.manualActionMessage || prev?.manualActionMessage,
            manualActionTimeoutSeconds: updated.manualActionTimeoutSeconds || prev?.manualActionTimeoutSeconds,
            manualActionStartTime: updated.manualActionStartTime || prev?.manualActionStartTime,
          }));

          sendToParent({
            type: 'LMA_VP_STATUS_CHANGED',
            vpId,
            status: updated.status,
            callId: updated.CallId,
          });
        }
      },
      error: (err) => logger.error('VP subscription error:', err),
    });

    return () => subscription.unsubscribe();
  }, [vpId]);

  // Load call details when VP has a CallId and we need call panels.
  // If the call hasn't been created yet (VP still joining the meeting),
  // don't error out — just wait. The useCallsGraphQlApi onCreateCall /
  // onUpdateCall subscriptions will populate `calls` when it appears,
  // and the effect below will auto-load it.
  const effectiveCallId = paramCallId || vpDetails?.CallId;

  const fetchCallForVP = useCallback(async (cid) => {
    if (!cid) return false;
    try {
      setCallLoading(true);
      const response = await getCallDetailsFromCallIds([cid]);
      const callsMap = mapCallsAttributes(response);
      const callDetails = callsMap[0];

      if (!callDetails) {
        return false;
      }

      setCall(callDetails);
      if (!callTranscriptPerCallId[cid]) {
        await sendGetTranscriptSegmentsRequest(cid);
      }
      if (callDetails?.recordingStatusLabel === IN_PROGRESS_STATUS) {
        setLiveTranscriptCallId(cid);
      }
      return true;
    } catch (err) {
      logger.error('Error fetching call details for VP:', err);
      return false;
    } finally {
      setCallLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!effectiveCallId || !showCallPanels) return () => {};
    fetchCallForVP(effectiveCallId);
    return () => setLiveTranscriptCallId(null);
  }, [effectiveCallId, showCallPanels]);

  // Auto-refresh via the realtime API: when the shared calls list updates (driven by
  // onCreateCall / onUpdateCall subscriptions in useCallsGraphQlApi), either
  // auto-load the call if we didn't have it yet, or refresh it in place.
  useEffect(() => {
    if (!effectiveCallId || !showCallPanels || !calls?.length) return;

    const matching = calls.find((c) => c.CallId === effectiveCallId);
    if (!matching) return;

    if (!call) {
      logger.info('Call for VP appeared via realtime subscription, auto-loading:', effectiveCallId);
      fetchCallForVP(effectiveCallId);
      return;
    }

    const callsMap = mapCallsAttributes([matching]);
    const callDetails = callsMap[0];
    // Same guard as CallDetails.js and EmbedCallDetails.jsx: this view renders
    // CallPanel too, and a speaker rename deliberately does not move UpdatedAt,
    // so without the second test a rename made here would not re-label until
    // the page was reloaded -- and a second rename would serialize from the
    // pre-first-rename map and lose the first name.
    const timestampAdvanced = callDetails?.updatedAt && call.updatedAt < callDetails.updatedAt;
    const speakerNamesChanged =
      callDetails?.speakerIdentities !== undefined && call.speakerIdentities !== callDetails.speakerIdentities;
    const summaryChanged =
      (callDetails?.callSummaryText !== undefined && call.callSummaryText !== callDetails.callSummaryText) ||
      (callDetails?.callSummaryState !== undefined && call.callSummaryState !== callDetails.callSummaryState);
    // A meeting that started or ended is a change whatever its UpdatedAt says
    // (CallDetails.js); an update carrying no status says nothing about it.
    const statusChanged =
      callDetails?.recordingStatusLabel !== 'Unknown' &&
      call.recordingStatusLabel !== callDetails?.recordingStatusLabel &&
      // ...unless this copy is older than the one on screen.
      !(callDetails?.updatedAt && call.updatedAt && callDetails.updatedAt < call.updatedAt);
    const changed = timestampAdvanced || speakerNamesChanged || summaryChanged || statusChanged;
    const untimedChange =
      agendaChanged(call, callDetails) || preparationChanged(call, callDetails) || switchesChanged(call, callDetails);
    if (changed || untimedChange) {
      // Keeping the fields only getCall reads, as CallDetails.js does.
      setCall(adoptMeetingCopy(call, callDetails));
      if (callDetails?.recordingStatusLabel === IN_PROGRESS_STATUS) {
        setLiveTranscriptCallId(effectiveCallId);
      }
    }
  }, [calls, effectiveCallId, showCallPanels, call]);

  // Build calls context
  // eslint-disable-next-line react/jsx-no-constructed-context-values
  const callsContextValue = {
    calls,
    callTranscriptPerCallId,
    getCallDetailsFromCallIds,
    isCallsListLoading,
    selectedItems,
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
    setDateRange,
    setToolsOpen,
    setSelectedItems,
    dateRange,
    toolsOpen,
  };

  if (loading) {
    return (
      <Box textAlign="center" padding="xxl">
        <Spinner size="large" />
        <Box margin={{ top: 's' }}>Loading Virtual Participant...</Box>
      </Box>
    );
  }

  if (error) {
    return (
      <Box padding="l">
        <Alert type="error" header="Error">
          {error}
        </Alert>
      </Box>
    );
  }

  if (!vpDetails) {
    return (
      <Box padding="l">
        <Alert type="warning">Virtual Participant not found</Alert>
      </Box>
    );
  }

  const isVNCActive =
    vpDetails.vncReady &&
    vpDetails.vncEndpoint &&
    ['VNC_READY', 'CONNECTING', 'JOINING', 'JOINED', 'ACTIVE', 'MANUAL_ACTION_REQUIRED'].includes(vpDetails.status);

  const isVNCPreparing = !vpDetails.vncReady && ['INITIALIZING', 'CONNECTING', 'JOINING'].includes(vpDetails.status);

  return (
    <CallsContext.Provider value={callsContextValue}>
      <div className={`embed-layout-${layout}`}>
        {/* VP Details panel */}
        {showDetails && (
          <div className="embed-panel">
            <VPDetailsPanel vpDetails={vpDetails} launchType={settings?.VPLaunchType} />
          </div>
        )}

        {/* VNC Live View */}
        {showVNC && isVNCActive && (
          <div className="embed-panel embed-vnc-panel">
            <VNCViewer
              vpId={vpId}
              vncEndpoint={vpDetails.vncEndpoint}
              status={vpDetails.status}
              manualActionType={vpDetails.manualActionType}
              manualActionMessage={vpDetails.manualActionMessage}
              manualActionTimeoutSeconds={vpDetails.manualActionTimeoutSeconds}
              manualActionStartTime={vpDetails.manualActionStartTime}
              showHeader
            />
          </div>
        )}

        {/* VNC Preparing state */}
        {showVNC && isVNCPreparing && (
          <div className="embed-panel">
            <Container>
              <Box textAlign="center" padding="l">
                <Spinner size="large" />
                <Box margin={{ top: 's' }}>
                  <strong>Preparing live view...</strong>
                </Box>
                <Box margin={{ top: 'xs' }} color="text-body-secondary">
                  VNC viewer is waiting for the VP to start up. This may take ~60 seconds.
                </Box>
              </Box>
            </Container>
          </div>
        )}

        {/* VNC not available */}
        {showVNC && !isVNCActive && !isVNCPreparing && (
          <div className="embed-panel">
            <Container header={<Header variant="h3">Live View</Header>}>
              <Box textAlign="center" padding="l" color="text-body-secondary">
                Live view is not available. VP status: <VPStatusBadge status={vpDetails.status} />
              </Box>
            </Container>
          </div>
        )}

        {/* Call panels (transcript, summary, chat) */}
        {showCallPanels && call && (
          <div className="embed-panel">
            <CallPanel
              item={call}
              setToolsOpen={setToolsOpen}
              callTranscriptPerCallId={callTranscriptPerCallId}
              getCallDetailsFromCallIds={getCallDetailsFromCallIds}
              // Open from the start when the embed asked for the chat;
              // otherwise as on the meeting page (open on a live meeting the
              // first time, then as the user last left it).
              assistantDefaultOpen={showChat ? true : undefined}
              // An embed has no drawers, so the meeting's notifications show above the tabs.
              notificationsInline
            />
          </div>
        )}

        {/* Call panels loading */}
        {showCallPanels && !call && callLoading && (
          <div className="embed-panel">
            <Box textAlign="center" padding="l">
              <Spinner size="normal" />
              <Box margin={{ top: 'xs' }}>Loading meeting transcript...</Box>
            </Box>
          </div>
        )}

        {/* Call panels - no call ID yet */}
        {showCallPanels && !call && !callLoading && !effectiveCallId && (
          <div className="embed-panel">
            <Container>
              <Box textAlign="center" padding="l" color="text-body-secondary">
                Meeting transcript will appear once the virtual participant joins and starts recording.
              </Box>
            </Container>
          </div>
        )}
      </div>
    </CallsContext.Provider>
  );
};

EmbedVirtualParticipant.propTypes = {
  params: PropTypes.shape({
    vpId: PropTypes.string,
    callId: PropTypes.string,
    show: PropTypes.arrayOf(PropTypes.string),
    layout: PropTypes.string,
  }).isRequired,
  sendToParent: PropTypes.func.isRequired,
};

export default EmbedVirtualParticipant;
