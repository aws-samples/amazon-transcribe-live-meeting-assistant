/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 *
 * ComponentSelector - Routes to the appropriate embedded component based on query params.
 */
import React from 'react';
import PropTypes from 'prop-types';
import { Box, Alert } from '@cloudscape-design/components';

import EmbedStreamAudio from './EmbedStreamAudio';
import EmbedUploadAudio from './EmbedUploadAudio';
import EmbedSelectAudio from './EmbedSelectAudio';
import EmbedCallDetails from './EmbedCallDetails';
import EmbedVirtualParticipant from './EmbedVirtualParticipant';
import EmbedMeetingLoader from './EmbedMeetingLoader';
import EmbedVpLoader from './EmbedVpLoader';

/**
 * Maps component name to the appropriate React component.
 */
const COMPONENT_MAP = {
  'stream-audio': EmbedStreamAudio,
  'upload-audio': EmbedUploadAudio,
  'select-audio': EmbedSelectAudio,
  'call-details': EmbedCallDetails,
  transcript: EmbedCallDetails,
  summary: EmbedCallDetails,
  chat: EmbedCallDetails,
  'vp-details': EmbedVirtualParticipant,
  vnc: EmbedVirtualParticipant,
  'meeting-loader': EmbedMeetingLoader,
  'vp-loader': EmbedVpLoader,
};

/**
 * For single-component views (transcript, summary, chat, vnc),
 * automatically set the 'show' param if not explicitly provided.
 */
const getEffectiveShow = (component, show) => {
  if (show && show.length > 0) return show;

  switch (component) {
    case 'transcript':
      return ['transcript'];
    case 'summary':
      return ['summary'];
    case 'chat':
      return ['chat'];
    case 'vnc':
      return ['vnc'];
    case 'call-details':
      return ['transcript', 'summary', 'chat'];
    case 'vp-details':
      return ['vnc', 'transcript', 'summary', 'chat'];
    default:
      return [];
  }
};

const ComponentSelector = ({ params, sendToParent }) => {
  const { component } = params;

  const Component = COMPONENT_MAP[component];

  if (!Component) {
    return (
      <Box padding="l">
        <Alert type="error" header="Unknown Component">
          <p>
            The component <strong>&quot;{component}&quot;</strong> is not recognized.
          </p>
          <p>Available components:</p>
          <ul>
            <li>
              <strong>stream-audio</strong> - Stream Audio meeting component (live audio streaming only; screen video is
              on the full Stream Audio/Video page)
            </li>
            <li>
              <strong>upload-audio</strong> - Upload a pre-recorded audio / video file
            </li>
            <li>
              <strong>select-audio</strong> - Combined page with a Stream / Upload mode switcher
            </li>
            <li>
              <strong>call-details</strong> - Full call details (transcript + summary + chat)
            </li>
            <li>
              <strong>transcript</strong> - Live meeting transcript only
            </li>
            <li>
              <strong>summary</strong> - Meeting/transcript summary only
            </li>
            <li>
              <strong>chat</strong> - Meeting Assist Bot chat only
            </li>
            <li>
              <strong>vp-details</strong> - Virtual participant details with selectable panels
            </li>
            <li>
              <strong>vnc</strong> - VNC live view of virtual participant
            </li>
            <li>
              <strong>meeting-loader</strong> - Meeting starter/loader page
            </li>
          </ul>
        </Alert>
      </Box>
    );
  }

  const effectiveParams = {
    ...params,
    show: getEffectiveShow(component, params.show),
  };

  return <Component params={effectiveParams} sendToParent={sendToParent} />;
};

ComponentSelector.propTypes = {
  params: PropTypes.shape({
    component: PropTypes.string.isRequired,
    show: PropTypes.arrayOf(PropTypes.string),
    layout: PropTypes.string,
    callId: PropTypes.string,
    vpId: PropTypes.string,
    meetingTopic: PropTypes.string,
    participants: PropTypes.string,
    owner: PropTypes.string,
    autoStart: PropTypes.bool,
    autoStartRequested: PropTypes.bool,
    diarizeSystem: PropTypes.bool,
    diarizeMic: PropTypes.bool,
    authMode: PropTypes.string,
    meetingName: PropTypes.string,
    meetingPlatform: PropTypes.string,
    meetingId: PropTypes.string,
    meetingPassword: PropTypes.string,
    simple: PropTypes.bool,
  }).isRequired,
  sendToParent: PropTypes.func.isRequired,
};

export default ComponentSelector;
