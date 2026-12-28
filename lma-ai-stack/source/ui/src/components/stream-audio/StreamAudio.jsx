/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React, { useState, useRef, useEffect } from 'react';
import PropTypes from 'prop-types';
import { ConsoleLogger } from 'aws-amplify/utils';

import {
  Form,
  FormField,
  SpaceBetween,
  Container,
  Button,
  Input,
  Header,
  ColumnLayout,
  Grid,
  Box,
  Link,
  Tiles,
  FileUpload,
  Checkbox,
  ProgressBar,
  Alert,
  Toggle,
} from '@cloudscape-design/components';
import '@cloudscape-design/global-styles/index.css';
import { fetchAuthSession, fetchUserAttributes } from 'aws-amplify/auth';
import { generateClient } from '../../api/client-shim';

import { DEFAULT_OTHER_SPEAKER_NAME, DEFAULT_LOCAL_SPEAKER_NAME, SYSTEM } from '../common/constants';
import useAppContext from '../../contexts/app';
import useSettingsContext from '../../contexts/settings';
import { getTimestampStr } from '../common/utilities';
import createUploadMeeting from '../../graphql/queries/createUploadMeeting';
import { uploadErrorMessage, uploadLanguageLabel } from './upload-language';
import useTranscriberSocket, { openTranscriberSocket } from '../../hooks/use-transcriber-socket';
import { STREAM_AUDIO_CLIENT_TYPE, toStreamingFrame } from '../common/streaming-frame';
import {
  noticeWithVideo,
  VIDEO_CONSTRAINTS,
  WHOLE_SCREEN_WARNING,
  describeSurface,
  pickVideoMimeType,
  startScreenVideo,
  videoStopMessage,
} from './screen-video';
import ConsentStep from './ConsentStep';
import './StreamAudio.css';
import {
  captureEvidenceScreenshot,
  CONSENT_MODE_OPT_IN,
  captureStopped,
  consentPayload,
  consentRequired,
  describeConsentState,
  frameToJpeg,
  parseServerFrame,
  renderNotice,
  START_REFUSALS,
  startBlockedReason,
} from './consent';
import { CONNECTION_LOST_MESSAGE } from './transcriber-stream';
import { INVALID_MEETING_ID, MEETING_REFUSALS, meetingIdFrom, reopenMeeting } from './continue-meeting';
import { formatClock } from '../meeting-player/playback-sync';

let SOURCE_SAMPLING_RATE;

const logger = new ConsoleLogger('StreamAudio');
const DEFAULT_BLANK_FIELD_MSG = 'This will be set back to the default value if left blank.';

// Shown when the share chosen in the browser's picker carries no audio.
export const NO_SHARED_AUDIO =
  'The shared tab, window or screen has no audio, so nothing was streamed. Click Start Streaming again and, ' +
  'in the browser\'s share picker, turn on the audio switch: "Share tab audio" for a tab, or ' +
  '"Also share system audio" for a window or the entire screen.';

// Mode values for the top-of-page Tiles selector (only shown when the
// `mode` prop is not provided).
const MODE_STREAM = 'stream';
const MODE_UPLOAD = 'upload';
const MODE_SELECT = 'select'; // render the Tiles mode switcher

/**
 * Shown above the file picker. LMA cannot ask the people in a recording made
 * outside it, so an upload relies on the consent obtained when it was recorded
 * (Meeting Consent › Uploaded recordings: Allow); a deployment that refuses
 * uploads answers the upload with why.
 */
export const UPLOAD_CONSENT_NOTICE =
  'By uploading a recording, you confirm that everyone in it agreed to being recorded when it was made, ' +
  'and that it may be transcribed and summarized.';

// Upload-phase labels shown in the progress card.
const UPLOAD_PHASE = {
  IDLE: 'idle',
  REQUESTING_URL: 'requesting_url',
  UPLOADING: 'uploading',
  DONE: 'done',
  ERROR: 'error',
};

// The LMA API client, used for the upload and continue-meeting mutations.
const appsyncClient = generateClient();

// Only the field this form needs; the Configuration page's Transcription Engine section owns the full record.
const getAsrEngineDefaultQuery = `
  query GetAsrConfig($AsrConfigId: ID!) {
    getAsrConfig(AsrConfigId: $AsrConfigId) {
      streamingEngineMicrovm
    }
  }
`;

/**
 * StreamAudio — unified component for both live streaming and uploading
 * pre-recorded meetings.
 *
 * Props:
 *   mode: 'stream' | 'upload' | 'select' | undefined
 *     - 'stream'  → stream-only, hides the Input mode Tiles switcher
 *     - 'upload'  → upload-only, hides the Input mode Tiles switcher
 *     - 'select'  → shows the Input mode Tiles switcher (previous behavior)
 *     - undefined → defaults to 'select' (preserves legacy standalone use)
 */
const StreamAudio = ({ mode: modeProp = undefined }) => {
  const { currentSession, user, authState } = useAppContext();
  const { settings } = useSettingsContext();
  // The on-demand ASR engine is offered per meeting only where it is deployed.
  // Distinct from AsrDiarizationAvailable, which is also false for a
  // transcription-only bundle.
  const asrEngineAvailable = `${settings?.AsrEngineAvailable}` === 'true';
  // Which engine transcribes streaming meetings is a deployment setting in the
  // Transcription Engine section of the Configuration page, not a per-meeting
  // choice. It is read live through getAsrConfig so
  // this form follows what an admin has set: the capture sample rate and the
  // speaker-count field below depend on it.
  const [asrEngineDefault, setAsrEngineDefault] = useState('transcribe');
  useEffect(() => {
    if (!asrEngineAvailable) return undefined;
    let cancelled = false;
    appsyncClient
      .graphql({ query: getAsrEngineDefaultQuery, variables: { AsrConfigId: 'CustomAsrConfig' } })
      .then((result) => {
        if (!cancelled && result.data?.getAsrConfig?.streamingEngineMicrovm === true) {
          setAsrEngineDefault('microvm');
        }
      })
      .catch(() => {
        // Stays 'transcribe', which is also what the server falls back to.
      });
    return () => {
      cancelled = true;
    };
  }, [asrEngineAvailable]);
  // In Amplify v6 the `user` object from the Authenticator does NOT reliably
  // expose `.attributes.email`; we must call fetchUserAttributes() for email.
  // Fall back to the Cognito loginId / username which are available on `user`.
  const fallbackUserId = user?.signInDetails?.loginId || user?.username || '';
  const [userEmail, setUserEmail] = useState('');
  const userIdentifier = userEmail || fallbackUserId;

  // --- Shared meeting-metadata form state (used by both modes) ------------
  const effectiveInitialMode = modeProp === MODE_UPLOAD ? MODE_UPLOAD : MODE_STREAM;
  const showTiles = modeProp === undefined || modeProp === MODE_SELECT;
  const [mode, setMode] = useState(effectiveInitialMode);
  const [meetingTopic, setMeetingTopic] = useState('Stream Audio');
  const [callMetaData, setCallMetaData] = useState({
    callId: `${meetingTopic} - ${getTimestampStr()}`,
    agentId: userIdentifier || DEFAULT_LOCAL_SPEAKER_NAME,
    fromNumber: DEFAULT_OTHER_SPEAKER_NAME,
    toNumber: SYSTEM,
    // Per-channel Amazon Transcribe speaker partitioning. Sent in the START
    // frame; both default off so the transcript is unchanged unless asked for.
    // Distinct from the upload mode's `enableDiarization` below, which drives a
    // Transcribe *batch* job and is a different feature.
    diarizeSystemChannel: false,
    diarizeMicChannel: false,
  });
  // Track whether the user has manually edited the agentId field so we don't
  // overwrite their input when the authenticated user's identifier becomes
  // available asynchronously after initial render.
  const [agentIdEdited, setAgentIdEdited] = useState(false);

  // Fetch the authenticated user's email attribute from Cognito (Amplify v6
  // does not include it on the useAuthenticator `user` object).
  useEffect(() => {
    let cancelled = false;
    const loadEmail = async () => {
      try {
        const attrs = await fetchUserAttributes();
        if (!cancelled && attrs?.email) {
          setUserEmail(attrs.email);
        }
      } catch (err) {
        // Non-fatal; we'll fall back to loginId / 'Me'.
        logger.debug(`DEBUG - StreamAudio: fetchUserAttributes failed: ${err}`);
      }
    };
    if (authState === 'authenticated') {
      loadEmail();
    }
    return () => {
      cancelled = true;
    };
  }, [authState]);

  // When the authenticated user's identifier becomes available (it may not
  // be present on the first render), default the microphone label to that
  // identifier instead of the generic 'Me'.
  useEffect(() => {
    if (!userIdentifier || agentIdEdited) return;
    setCallMetaData((prev) => {
      if (prev.agentId === userIdentifier) return prev;
      // Only override if the current value is the placeholder default
      // ('Me') or empty — never clobber a user-entered value.
      if (prev.agentId && prev.agentId !== DEFAULT_LOCAL_SPEAKER_NAME) return prev;
      return { ...prev, agentId: userIdentifier };
    });
  }, [userIdentifier, agentIdEdited]);

  // --- Streaming mode state (unchanged behavior) --------------------------
  const [recording, setRecording] = useState(false);
  const [streamingStarted, setStreamingStarted] = useState(false);
  const [isFlashing, setIsFlashing] = useState(false);
  const [micMuted, setMicMuted] = useState(false);
  const [recordedMeetingId, setRecordedMeetingId] = useState('');

  // --- Meeting consent (docs/meeting-consent.md) ---------------------------
  // The settings come from the transcriber over this page's socket; a
  // transcriber that does not answer leaves them null and no step is shown.
  const [consentSettings, setConsentSettings] = useState(null);
  const [consentStep, setConsentStep] = useState({ confirmed: false, method: '', statement: '' });
  const [consentEvidence, setConsentEvidence] = useState({ dataUrl: '', capturing: false, error: '' });
  const [consentFrame, setConsentFrame] = useState(null);
  const [evidenceFrame, setEvidenceFrame] = useState(null);
  const [startError, setStartError] = useState('');
  // Set when the connection stayed down until the transcriber ended the meeting.
  const [connectionLost, setConnectionLost] = useState(false);
  const recordingRef = useRef(false);
  // Set when the transcriber already ended the meeting, so stopping sends no END.
  const skipEndRef = useRef(false);
  // Set when the transcriber refused the START itself: no meeting was created.
  const refusedRef = useRef(false);

  // "Continue an existing meeting…" (continue-meeting.js): the meeting ID or
  // link typed, and the session reopenMeeting allowed for the stream being
  // started, which its START names. Cleared when that stream stops: each
  // continuation reopens the meeting again.
  const [continuing, setContinuing] = useState(false);
  const [continueInput, setContinueInput] = useState('');
  const [continueSession, setContinueSession] = useState(null);
  const [reopening, setReopening] = useState(false);
  const continueSessionRef = useRef(null);

  // Screen video (screen-video.js): offered only when the transcriber's
  // settings answer allows it for this page; it goes back to off once a
  // meeting has streamed (stopRecording). `videoState.status` is off, waiting (for an opt-in meeting's
  // consent), on, stopped (by the user) or failed (stopped on its own).
  const [videoEnabled, setVideoEnabled] = useState(false);
  // Whether the consent notice has been copied for this meeting (see videoSwitchLocked).
  const [noticeCopied, setNoticeCopied] = useState(false);
  const [videoState, setVideoState] = useState({ status: 'off', surface: null, message: '', slowGap: null });
  const screenVideoRef = useRef(null);
  // The meeting whose video waits for its consent to be granted.
  const pendingVideoRef = useRef(null);
  const audioStartedAtRef = useRef(0);
  // When this meeting's consent was granted (performance.now()), or 0.
  const grantedAtRef = useRef(0);
  const previewRef = useRef(null);
  const videoMimeType = pickVideoMimeType();

  // How many people share this microphone/tab. Nobody but the user can know it, so
  // it is asked for rather than guessed — the same question Upload Audio asks.
  // Blank means "discover as many speakers as appear".
  const [streamMaxSpeakers, setStreamMaxSpeakers] = useState('');

  // --- Upload mode state --------------------------------------------------
  const [uploadFiles, setUploadFiles] = useState([]);
  const [enableDiarization, setEnableDiarization] = useState(false);
  const [maxSpeakers, setMaxSpeakers] = useState('4');
  const [uploadPhase, setUploadPhase] = useState(UPLOAD_PHASE.IDLE);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [uploadError, setUploadError] = useState(null);
  const [uploadedCallId, setUploadedCallId] = useState('');
  // The language createUploadMeeting says the recording is transcribed in.
  const [uploadedLanguage, setUploadedLanguage] = useState(null);
  const uploadXhrRef = useRef(null);

  useEffect(() => {
    let interval;
    if (recording) {
      interval = setInterval(() => {
        setIsFlashing((prevState) => !prevState);
      }, 500);
    } else {
      clearInterval(interval);
      setIsFlashing(false);
    }
    return () => clearInterval(interval);
  }, [recording]);

  // Every connection that opens during a meeting sends the meeting's START
  // again before anything else, so the transcriber continues the meeting
  // (see transcriber-stream.js).
  const transcriber = useTranscriberSocket({
    endpoint: settings.WSEndpoint,
    session: currentSession,
    onOpen: (event) => {
      // Read the consent settings on every connection, so a reconnect after
      // the transcriber refused or ended a meeting shows the settings in force.
      // The clientType names this client to the consent answer; its videoAllowed
      // is the same for every client.
      event.target.send(JSON.stringify({ callEvent: 'CONSENT_SETTINGS', clientType: STREAM_AUDIO_CLIENT_TYPE }));
    },
    onMessage: (event) => {
      const frame = parseServerFrame(event.data);
      if (!frame) return;
      if (frame.event === 'CONSENT_SETTINGS') {
        setConsentSettings(frame);
        return;
      }
      if (frame.event !== 'CONSENT_STATE') return;
      if (frame.evidence || String(frame.code || '').startsWith('EVIDENCE_')) {
        setEvidenceFrame(frame);
        return;
      }
      setConsentFrame(frame);
      if (frame.status === 'granted' && frame.captureAllowed !== false && !grantedAtRef.current) {
        grantedAtRef.current = performance.now();
      }
      // A START refused for the meeting it names: said with the form, also
      // when there is no consent step to show it.
      if (captureStopped(frame) && MEETING_REFUSALS.has(frame.code) && frame.message) {
        setStartError(frame.message);
      }
      if (captureStopped(frame) && recordingRef.current) {
        // The transcriber has stopped capturing on this connection, and ended the
        // meeting unless the code says only this connection was dropped: nothing
        // more is sent for it, and a reconnect does not send its START again.
        transcriber.abandon();
        skipEndRef.current = true;
        refusedRef.current = START_REFUSALS.has(frame.code);
        setRecording(false);
      }
    },
    onResumeExpired: () => {
      // The transcriber has ended the meeting, so stopping sends no END.
      setConnectionLost(true);
      setRecording(false);
    },
  });

  const handleCallIdChange = (e) => {
    setMeetingTopic(e.detail.value);
    setCallMetaData({
      ...callMetaData,
      callId: `${e.detail.value} - ${getTimestampStr()}`,
    });
  };

  const handleAgentIdChange = (e) => {
    setAgentIdEdited(true);
    setCallMetaData({
      ...callMetaData,
      agentId: e.detail.value,
    });
  };

  const handlefromNumberChange = (e) => {
    setCallMetaData({
      ...callMetaData,
      fromNumber: e.detail.value,
    });
  };

  const handleDiarizeSystemChannelChange = (e) => {
    setCallMetaData({
      ...callMetaData,
      diarizeSystemChannel: e.detail.checked,
    });
  };

  const handleDiarizeMicChannelChange = (e) => {
    setCallMetaData({
      ...callMetaData,
      diarizeMicChannel: e.detail.checked,
    });
  };

  const audioProcessor = useRef();
  const audioContext = useRef();
  const displayStream = useRef();
  const micStream = useRef();
  const displayAudioSource = useRef();
  const micAudioSource = useRef();
  const channelMerger = useRef();
  const agreeToRecord = useRef();

  // --- Screen video ---------------------------------------------------------
  const videoAllowed = consentSettings?.videoAllowed === true;
  const videoOn = videoAllowed && videoEnabled;

  // The video's own connection, authenticated like the audio one.
  const openVideoSocket = async () => {
    let tokens;
    try {
      tokens = (await fetchAuthSession()).tokens;
    } catch (error) {
      logger.debug(`DEBUG - StreamAudio: no fresh session for the video connection: ${error}`);
    }
    tokens = tokens || currentSession?.tokens;
    return openTranscriberSocket(
      settings.WSEndpoint,
      tokens?.accessToken?.toString() ?? '',
      tokens?.idToken?.toString() ?? '',
    );
  };

  // Starts the meeting's screen video. `sinceMs` is where the transcript's
  // clock started (performance.now()): when the audio started, or when an
  // opt-in meeting's consent was granted, before which its audio is discarded.
  const beginScreenVideo = (callId, sinceMs) => {
    pendingVideoRef.current = null;
    if (!displayStream.current || screenVideoRef.current) return;
    try {
      // Events from an earlier meeting's video, still closing, are ignored.
      let video = null;
      video = startScreenVideo({
        stream: displayStream.current,
        callId,
        offsetMs: performance.now() - sinceMs,
        openSocket: openVideoSocket,
        log: (message) => logger.debug(`DEBUG - StreamAudio video: ${message}`),
        onEvent: (event) => {
          if (screenVideoRef.current !== video) return;
          if (event.type === 'slow-keyframes') {
            setVideoState((prev) => ({ ...prev, slowGap: event.gapSeconds }));
            return;
          }
          if (event.type === 'stopped') {
            screenVideoRef.current = null;
            setVideoState((prev) =>
              prev.status === 'off'
                ? prev
                : {
                    ...prev,
                    status: event.reason === 'stopped' ? 'stopped' : 'failed',
                    message: event.reason === 'stopped' ? '' : videoStopMessage(event.reason),
                  },
            );
          }
        },
      });
      screenVideoRef.current = video;
      setVideoState((prev) => ({ ...prev, status: 'on' }));
    } catch (error) {
      setVideoState((prev) => ({ ...prev, status: 'failed', message: error?.message || String(error) }));
    }
  };

  const stopScreenVideo = () => {
    pendingVideoRef.current = null;
    screenVideoRef.current?.stop();
  };

  const handleStopVideo = () => {
    if (!screenVideoRef.current) {
      // Still waiting for consent: nothing was recorded.
      pendingVideoRef.current = null;
      setVideoState((prev) => ({ ...prev, status: 'stopped' }));
      return;
    }
    stopScreenVideo();
  };

  // An opt-in meeting's video starts when its consent is granted.
  useEffect(() => {
    const pending = pendingVideoRef.current;
    if (pending && consentFrame?.status === 'granted' && consentFrame.captureAllowed !== false) {
      beginScreenVideo(pending.callId, grantedAtRef.current || performance.now());
    }
  }, [consentFrame]);

  // The preview shows what the video records.
  useEffect(() => {
    if (previewRef.current) {
      previewRef.current.srcObject = videoState.status === 'off' ? null : displayStream.current || null;
    }
  }, [videoState.status]);

  const convertToMono = (audioSource) => {
    const splitter = audioContext.current.createChannelSplitter(2);
    const merger = audioContext.current.createChannelMerger(1);
    audioSource.connect(splitter);
    splitter.connect(merger, 0, 0);
    splitter.connect(merger, 1, 0);
    return merger;
  };

  // Consent is per meeting: a confirmation or screenshot given for one stream is
  // never sent with the next.
  const resetConsentStep = () => {
    setConsentStep({ confirmed: false, method: '', statement: '' });
    setConsentEvidence({ dataUrl: '', capturing: false, error: '' });
    setNoticeCopied(false);
  };

  const stopRecording = async () => {
    logger.debug(`DEBUG - [${new Date().toISOString()}]: Stopping recording...`);
    // The video ends with the meeting (the transcriber takes END_VIDEO and the
    // audio's END in either order). Its switch goes back to off for the next
    // meeting only once this one has streamed: a start that failed, or a share
    // picker the user cancelled, keeps the user's choice for the next Start.
    const streamed = audioStartedAtRef.current > 0;
    audioStartedAtRef.current = 0;
    stopScreenVideo();
    screenVideoRef.current = null;
    if (streamed) setVideoEnabled(false);
    setVideoState({ status: 'off', surface: null, message: '', slowGap: null });
    if (audioProcessor.current) {
      audioProcessor.current.port.postMessage({
        message: 'UPDATE_RECORDING_STATE',
        setRecording: false,
      });
      audioProcessor.current.port.close();
      audioProcessor.current.disconnect();
      setMicMuted(false);
      setRecordedMeetingId(callMetaData.callId);
    } else {
      logger.debug(`
        DEBUG - [${new Date().toISOString()}]: Error trying to stop recording. AudioWorklet Processor node is not active.
      `);
    }
    if (streamingStarted && !recording && skipEndRef.current) {
      // The transcriber ended this meeting for its consent; there is nothing to END.
      skipEndRef.current = false;
      setStreamingStarted(false);
      resetConsentStep();
      // A refused START created no meeting, so there is none to open.
      if (refusedRef.current) setRecordedMeetingId('');
      refusedRef.current = false;
      setCallMetaData({
        ...callMetaData,
        callId: crypto.randomUUID(),
      });
    } else if (streamingStarted && !recording) {
      callMetaData.callEvent = 'END';
      // eslint-disable-next-line prettier/prettier
      logger.debug(`
        DEBUG - [${new Date().toISOString()}]: Send Call END msg: ${JSON.stringify(callMetaData)}
      `);
      // Nothing is sent if the transcriber already ended the meeting.
      transcriber.end(toStreamingFrame(callMetaData));
      setStreamingStarted(false);
      resetConsentStep();
      setCallMetaData({
        ...callMetaData,
        callId: crypto.randomUUID(),
      });
    }
    continueSessionRef.current = null;
    setContinueSession(null);
    setRecording(false);
  };

  // Default any missing fields in the call metadata
  // The callMetaData state is updated so onscreen fields are updated, but a copy is returned
  //  to avoid the scenario of the state not updating before it is used
  const getFinalCallMetadata = () => {
    // eslint-disable-next-line no-useless-escape
    const meetingPrefix = meetingTopic.replace(/[\/?#%\+&]/g, '|') || 'Stream Audio';

    setMeetingTopic(meetingPrefix);
    // A continued meeting is streamed under its own ID, naming the session
    // reopenMeeting allowed; any other stream under a new one, naming none.
    const withoutSession = { ...callMetaData };
    delete withoutSession.sessionNumber;
    const session = continueSessionRef.current;
    const callMetaDataCopy = {
      ...withoutSession,
      callId: session ? session.callId : `${meetingPrefix} - ${getTimestampStr()}`,
      ...(session ? { sessionNumber: session.sessionNumber } : {}),
      agentId: callMetaData.agentId || DEFAULT_LOCAL_SPEAKER_NAME,
      fromNumber: callMetaData.fromNumber || DEFAULT_OTHER_SPEAKER_NAME,
      // Omitted when blank rather than sent as 0, so leaving the field alone means
      // "no opinion" and the deployment's own cap applies.
      ...(Number.parseInt(streamMaxSpeakers, 10) > 0 ? { maxSpeakers: Number.parseInt(streamMaxSpeakers, 10) } : {}),
    };
    setCallMetaData(callMetaDataCopy);
    return callMetaDataCopy;
  };

  // The meeting the consent notice and START name: the continued meeting while
  // continuing (its Meeting Topic field is disabled then), else the topic.
  const consentMeetingName = (continuing && meetingIdFrom(continueInput)) || meetingTopic;

  // The notice the consent step shows, as START records it: with screen video
  // on, it ends with the deployment's video sentence (Meeting Consent ›
  // videoNoticeText), which the consent record then keeps with the notice.
  const noticeText = consentRequired(consentSettings)
    ? noticeWithVideo(
        renderNotice(consentSettings.noticeTemplate, {
          lmaUser: callMetaData.agentId,
          meeting: consentMeetingName,
          consentPhrase: consentSettings.consentPhrase,
          objectionPhrase: consentSettings.objectionPhrase,
          retention: consentSettings.retentionText,
        }),
        consentSettings,
        videoOn,
      )
    : '';
  // Once the notice has been copied, or the user has confirmed it was given,
  // the video switch stays as it is: the notice shared in the meeting says
  // whether the screen is recorded, and START records that same notice.
  const videoSwitchLocked = consentRequired(consentSettings) && (noticeCopied || consentStep.confirmed);
  let videoSwitchHint;
  if (!videoMimeType) {
    videoSwitchHint = 'This browser cannot record screen video in the format LMA needs.';
  } else if (videoSwitchLocked) {
    videoSwitchHint = 'Fixed once the notice is copied or confirmed: the notice says whether the screen is recorded.';
  }

  const startRecording = async () => {
    logger.debug(`
      DEBUG - [${new Date().toISOString()}]: Start Recording and Streaming Audio to Websocket server.
    `);
    try {
      // 16 kHz is the ASR models' native rate, so capturing there means no
      // resampling anywhere in the chain. Other rates still work (the
      // transcriber resamples), they just cost CPU and buy no accuracy.
      audioContext.current =
        asrEngineDefault === 'microvm' ? new window.AudioContext({ sampleRate: 16000 }) : new window.AudioContext();
      displayStream.current = await window.navigator.mediaDevices.getDisplayMedia({
        // Recorded as video: 5 frames a second, the long edge at most 1920.
        video: videoOn ? VIDEO_CONSTRAINTS : true,
        audio: true,
        // Offer the screen's system audio in the picker where the browser can.
        systemAudio: 'include',
        selfBrowserSurface: 'exclude',
      });
      // The share picker's audio toggle is off by default for a window or a
      // screen. Without it the share has no audio track: say so, before START,
      // so no meeting is created that would never receive audio.
      if (!displayStream.current.getAudioTracks().length) {
        displayStream.current.getTracks().forEach((track) => track.stop());
        displayStream.current = null;
        audioContext.current?.close?.();
        setStartError(NO_SHARED_AUDIO);
        setRecording(false);
        return;
      }
      if (videoOn) {
        const [videoTrack] = displayStream.current.getVideoTracks();
        const surface = videoTrack?.getSettings?.().displaySurface;
        setVideoState({ status: 'waiting', surface: surface || null, message: '', slowGap: null });
      }

      micStream.current = await window.navigator.mediaDevices.getUserMedia({
        video: false,
        audio: true,
      });
      SOURCE_SAMPLING_RATE = audioContext.current.sampleRate;

      // Continuing a meeting: reopened only now that the tab and microphone
      // are shared, just before START, so a start abandoned at the browser's
      // prompts leaves no session allowed that never starts (reopenMeeting
      // holds the meeting for an allowed session for 15 minutes).
      if (continuing) {
        setReopening(true);
        const { session, error } = await reopenMeeting(appsyncClient, continueInput);
        setReopening(false);
        if (error) {
          [displayStream.current, micStream.current].forEach((stream) =>
            stream?.getTracks().forEach((track) => track.stop()),
          );
          audioContext.current?.close?.();
          setStartError(error);
          setRecording(false);
          return;
        }
        continueSessionRef.current = session;
        setContinueSession(session);
      }
      const recordingCallMetaData = getFinalCallMetadata();
      recordingCallMetaData.samplingRate = SOURCE_SAMPLING_RATE;
      recordingCallMetaData.callEvent = 'START';

      // The consent step travels with START only: the transcriber records it on
      // the meeting once the meeting exists, and gates capture on the record.
      // It is sent even when no step was shown -- as mode off when the settings
      // were not known -- so the transcriber refuses an opt-in meeting this page
      // did not ask about rather than taking it for a client without the step.
      const startFrame = {
        ...toStreamingFrame(recordingCallMetaData),
        consent: consentPayload(consentRequired(consentSettings) ? consentSettings : { mode: 'off' }, consentStep, {
          lmaUser: recordingCallMetaData.agentId,
          meetingName: consentMeetingName,
          noticeText,
        }),
      };
      // eslint-disable-next-line prettier/prettier
      logger.debug(`DEBUG - [${new Date().toISOString()}]: Send Call START msg: ${JSON.stringify(startFrame)}`);
      setConsentFrame(null);
      grantedAtRef.current = 0;
      setEvidenceFrame(null);
      skipEndRef.current = false;
      setConnectionLost(false);
      transcriber.begin(startFrame);
      setStreamingStarted(true);
      if (consentRequired(consentSettings) && consentEvidence.dataUrl) {
        transcriber.sendControl(
          JSON.stringify({
            callEvent: 'CONSENT_EVIDENCE',
            image: consentEvidence.dataUrl,
            capturedAt: consentEvidence.capturedAt,
            note: 'Captured on the Stream Audio/Video page before streaming started',
          }),
        );
      }

      displayAudioSource.current = audioContext.current.createMediaStreamSource(displayStream.current);
      micAudioSource.current = audioContext.current.createMediaStreamSource(micStream.current);

      const monoDisplaySource = convertToMono(displayAudioSource.current);
      const monoMicSource = convertToMono(micAudioSource.current);

      channelMerger.current = audioContext.current.createChannelMerger(2);
      monoMicSource.connect(channelMerger.current, 0, 0);
      monoDisplaySource.connect(channelMerger.current, 0, 1);

      logger.debug(`
        DEBUG - [${new Date().toISOString()}]: Registering and adding AudioWorklet processor to capture audio
      `);
      try {
        await audioContext.current.audioWorklet.addModule(`${import.meta.env.BASE_URL}worklets/recording-processor.js`);
      } catch (error) {
        logger.debug(`
          DEBUG - [${new Date().toISOString()}]: Error registering AudioWorklet processor: ${error}
        `);
      }

      audioProcessor.current = new AudioWorkletNode(audioContext.current, 'recording-processor');

      audioProcessor.current.port.onmessageerror = (error) => {
        logger.debug(`
          DEBUG - [${new Date().toISOString()}]: Error receiving message from worklet ${error}
        `);
      };

      audioProcessor.current.port.onmessage = (event) => {
        // this is pcm audio
        transcriber.sendAudio(event.data);
      };
      channelMerger.current.connect(audioProcessor.current);
      audioStartedAtRef.current = performance.now();
      if (videoOn) {
        // Video starts once the meeting's consent allows capture: at once,
        // except in opt-in, where it waits for the consent to be granted.
        // Its offset is measured from the grant in opt-in, and from the audio
        // start otherwise.
        const optIn = consentSettings?.mode === CONSENT_MODE_OPT_IN;
        if (optIn && !grantedAtRef.current) {
          pendingVideoRef.current = { callId: recordingCallMetaData.callId };
        } else {
          beginScreenVideo(recordingCallMetaData.callId, optIn ? grantedAtRef.current : audioStartedAtRef.current);
        }
      }
    } catch (error) {
      alert(`An error occurred while recording: ${error}`);
      await stopRecording();
    }
  };

  async function toggleRecording() {
    if (recording) {
      await startRecording();
    } else {
      await stopRecording();
    }
  }

  useEffect(() => {
    recordingRef.current = recording;
    toggleRecording();
  }, [recording]);

  const handleRecording = () => {
    if (!recording) {
      const blocked =
        startBlockedReason(consentSettings, consentStep) ||
        (continuing && !meetingIdFrom(continueInput) ? INVALID_MEETING_ID : '');
      setStartError(blocked);
      if (blocked) return recording;
      // eslint-disable-next-line no-restricted-globals
      agreeToRecord.current = confirm(settings.recordingDisclaimer);

      if (agreeToRecord.current) {
        if (!settings.WSEndpoint) {
          alert('Enable Websocket Audio input to use this feature');
          return recording;
        }
        continueSessionRef.current = null;
        setContinueSession(null);
        setRecording(!recording);
      }
    } else {
      setRecording(!recording);
    }
    return recording;
  };

  // --- Consent step handlers ----------------------------------------------
  const handleCaptureEvidence = async () => {
    setConsentEvidence((prev) => ({ ...prev, capturing: true, error: '' }));
    try {
      // While streaming, the shared tab is already being captured: take a frame
      // of it and send it at once. Before, ask for the meeting's tab or window.
      const sharedTrack = recording ? displayStream.current?.getVideoTracks()[0] : undefined;
      const dataUrl = sharedTrack ? await frameToJpeg(sharedTrack) : await captureEvidenceScreenshot();
      const capturedAt = new Date().toISOString();
      if (recording) {
        transcriber.sendControl(
          JSON.stringify({
            callEvent: 'CONSENT_EVIDENCE',
            image: dataUrl,
            capturedAt,
            note: 'Captured from the streamed tab on the Stream Audio/Video page',
          }),
        );
      }
      setConsentEvidence({ dataUrl, capturedAt, capturing: false, error: '' });
    } catch (error) {
      setConsentEvidence((prev) => ({
        ...prev,
        capturing: false,
        error: `No screenshot was taken: ${error?.message || error}`,
      }));
    }
  };

  const handleObjection = (participantName) => {
    transcriber.sendControl(
      JSON.stringify({
        callEvent: 'CONSENT_OBJECTION',
        ...(participantName ? { participantName } : {}),
        source: 'voice',
      }),
    );
    // The transcriber ends the meeting on the objection, so the meeting ends
    // here with no END of its own (after a reconnect, if the objection waits for one).
    transcriber.end(null);
    // The transcriber ends the meeting on an objection; stop capturing here at once.
    skipEndRef.current = true;
    setRecording(false);
  };

  const toggleMicrophoneEnabled = () => {
    micStream.current.getAudioTracks()[0].enabled = !micStream.current.getAudioTracks()[0].enabled;
    setMicMuted(!micStream.current.getAudioTracks()[0].enabled);
  };

  // ------------------------------------------------------------------------
  // Upload-mode helpers
  // ------------------------------------------------------------------------

  /**
   * Put the file to S3 via a presigned URL, reporting progress.
   * Returns a Promise that resolves on HTTP 2xx or rejects with an Error.
   * Uses XMLHttpRequest so we can surface progress events (fetch() cannot).
   */
  const putFileToS3 = (file, presignedUrl, contentType) =>
    new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      uploadXhrRef.current = xhr;
      xhr.open('PUT', presignedUrl, true);
      xhr.setRequestHeader('Content-Type', contentType);
      xhr.upload.onprogress = (evt) => {
        if (evt.lengthComputable) {
          const pct = Math.round((evt.loaded / evt.total) * 100);
          setUploadProgress(pct);
        }
      };
      xhr.onload = () => {
        uploadXhrRef.current = null;
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve();
        } else {
          reject(new Error(`S3 upload failed: HTTP ${xhr.status} ${xhr.statusText}`));
        }
      };
      xhr.onerror = () => {
        uploadXhrRef.current = null;
        reject(new Error('Network error while uploading to S3.'));
      };
      xhr.onabort = () => {
        uploadXhrRef.current = null;
        reject(new Error('Upload cancelled.'));
      };
      xhr.send(file);
    });

  const resetUploadForm = () => {
    setUploadFiles([]);
    setUploadProgress(0);
    setUploadError(null);
    setUploadedCallId('');
    setUploadedLanguage(null);
    setUploadPhase(UPLOAD_PHASE.IDLE);
  };

  const cancelUpload = () => {
    if (uploadXhrRef.current) {
      uploadXhrRef.current.abort();
    }
  };

  const uploadDisabled =
    uploadFiles.length !== 1 ||
    !meetingTopic ||
    !callMetaData.agentId ||
    !callMetaData.fromNumber ||
    uploadPhase === UPLOAD_PHASE.REQUESTING_URL ||
    uploadPhase === UPLOAD_PHASE.UPLOADING;

  const handleUploadSubmit = async () => {
    setUploadError(null);
    setUploadProgress(0);
    setUploadedCallId('');
    setUploadedLanguage(null);

    const file = uploadFiles[0];
    if (!file) {
      setUploadError('Please select an audio or video file.');
      return;
    }
    if (!/^(audio|video)\//.test(file.type || '')) {
      setUploadError(
        `Selected file has unsupported content type "${
          file.type || 'unknown'
        }". Please pick an audio/* or video/* file.`,
      );
      return;
    }

    try {
      // 1. Ask the LMA API for a presigned PUT URL + callId.
      setUploadPhase(UPLOAD_PHASE.REQUESTING_URL);
      // eslint-disable-next-line no-useless-escape
      const meetingPrefix = (meetingTopic || 'Uploaded Meeting').replace(/[\/?#%\+&]/g, '|');
      const input = {
        meetingTopic: meetingPrefix,
        localSpeakerName: callMetaData.agentId || DEFAULT_LOCAL_SPEAKER_NAME,
        remoteSpeakerName: callMetaData.fromNumber || DEFAULT_OTHER_SPEAKER_NAME,
        filename: file.name,
        contentType: file.type || 'application/octet-stream',
        fileSize: file.size,
        enableDiarization,
        maxSpeakers: Number.parseInt(maxSpeakers, 10) || 4,
      };
      const response = await appsyncClient.graphql({
        query: createUploadMeeting,
        variables: { input },
      });

      const result = response?.data?.createUploadMeeting;
      if (!result?.uploadUrl || !result?.callId) {
        throw new Error('Server did not return a presigned upload URL.');
      }

      // 2. PUT the file to S3 directly from the browser.
      setUploadPhase(UPLOAD_PHASE.UPLOADING);
      await putFileToS3(file, result.uploadUrl, result.contentType || input.contentType);

      // 3. Hand off to the backend pipeline.
      setUploadedCallId(result.callId);
      setUploadedLanguage(result.transcriptionLanguage || null);
      setUploadProgress(100);
      setUploadPhase(UPLOAD_PHASE.DONE);
    } catch (err) {
      logger.error('Upload failed:', err);
      setUploadError(uploadErrorMessage(err));
      setUploadPhase(UPLOAD_PHASE.ERROR);
    }
  };

  const submitLabel = (() => {
    if (mode === MODE_STREAM) return recording ? 'Stop Streaming' : 'Start Streaming';
    switch (uploadPhase) {
      case UPLOAD_PHASE.REQUESTING_URL:
        return 'Preparing upload…';
      case UPLOAD_PHASE.UPLOADING:
        return `Uploading… ${uploadProgress}%`;
      case UPLOAD_PHASE.DONE:
        return 'Upload new file';
      default:
        return 'Upload & Transcribe';
    }
  })();

  const handleSubmit = async () => {
    if (mode === MODE_STREAM) {
      handleRecording();
      return;
    }
    if (uploadPhase === UPLOAD_PHASE.DONE || uploadPhase === UPLOAD_PHASE.ERROR) {
      resetUploadForm();
      return;
    }
    await handleUploadSubmit();
  };

  const uploadInProgress = uploadPhase === UPLOAD_PHASE.UPLOADING || uploadPhase === UPLOAD_PHASE.REQUESTING_URL;

  return (
    <div>
      <form onSubmit={(e) => e.preventDefault()}>
        <Form
          errorText={mode === MODE_STREAM && !recording ? startError : undefined}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              {mode === MODE_UPLOAD && uploadInProgress && (
                <Button variant="link" onClick={cancelUpload}>
                  Cancel
                </Button>
              )}
              <Button
                variant={
                  // eslint-disable-next-line no-nested-ternary
                  mode === MODE_STREAM ? (recording ? 'secondary' : 'primary') : 'primary'
                }
                onClick={handleSubmit}
                disabled={mode === MODE_UPLOAD ? uploadDisabled : reopening}
                loading={mode === MODE_STREAM && reopening}
              >
                {submitLabel}
              </Button>
            </SpaceBetween>
          }
        >
          <SpaceBetween direction="vertical" size="l">
            {showTiles && (
              <Container
                header={
                  <Header variant="h2" description="Choose how you want to add a meeting to LMA.">
                    Input mode
                  </Header>
                }
              >
                <Tiles
                  value={mode}
                  onChange={({ detail }) => setMode(detail.value)}
                  items={[
                    {
                      value: MODE_STREAM,
                      label: 'Stream live from a browser tab',
                      description: 'Capture a meeting happening right now in another Chrome tab.',
                    },
                    {
                      value: MODE_UPLOAD,
                      label: 'Upload a pre-recorded audio or video file',
                      description: 'Send an existing recording to LMA for transcription and automatic summary.',
                    },
                  ]}
                />
              </Container>
            )}

            <Container
              header={
                <Header
                  variant="h2"
                  actions={
                    <div>
                      {mode === MODE_STREAM && recording && (
                        <Button
                          href={`#/calls/${encodeURIComponent(callMetaData.callId)}`}
                          variant="link"
                          iconName="external"
                          target="blank"
                        >
                          Open in progress meeting
                        </Button>
                      )}
                      {mode === MODE_UPLOAD && uploadedCallId && (
                        <Button
                          href={`#/calls/${encodeURIComponent(uploadedCallId)}`}
                          variant="link"
                          iconName="external"
                          target="blank"
                        >
                          Open meeting detail
                        </Button>
                      )}
                    </div>
                  }
                >
                  Meeting Information
                </Header>
              }
            >
              <ColumnLayout columns={2}>
                <FormField
                  label="Meeting Topic"
                  stretch
                  required
                  description="Prefix for unique meeting identifier"
                  errorText={meetingTopic.length < 1 && DEFAULT_BLANK_FIELD_MSG}
                >
                  <Input
                    value={meetingTopic}
                    onChange={handleCallIdChange}
                    disabled={recording || uploadInProgress || (mode === MODE_STREAM && continuing)}
                  />
                </FormField>
                <FormField
                  label={mode === MODE_UPLOAD ? 'Participants' : 'Participants (stream)'}
                  stretch
                  required
                  description={
                    mode === MODE_UPLOAD ? 'Label for the remote side of the conversation' : 'Label for stream audio'
                  }
                  errorText={callMetaData.fromNumber.length < 1 && DEFAULT_BLANK_FIELD_MSG}
                >
                  <Input
                    value={callMetaData.fromNumber}
                    onChange={handlefromNumberChange}
                    disabled={recording || uploadInProgress}
                  />
                </FormField>

                <FormField
                  label={mode === MODE_UPLOAD ? 'Meeting owner' : 'Meeting owner (microphone)'}
                  stretch
                  required
                  description={mode === MODE_UPLOAD ? 'Label for the meeting owner' : 'Label for microphone input'}
                  errorText={callMetaData.agentId.length < 1 && DEFAULT_BLANK_FIELD_MSG}
                >
                  <Grid gridDefinition={[{ colspan: 10 }, { colspan: 1 }]}>
                    <Input
                      value={callMetaData.agentId}
                      onChange={handleAgentIdChange}
                      disabled={recording || uploadInProgress}
                    />
                    {mode === MODE_STREAM && (
                      <Button
                        variant={micMuted ? 'secondary' : 'primary'}
                        onClick={toggleMicrophoneEnabled}
                        disabled={!recording}
                        iconAlign="left"
                        iconName={micMuted ? 'microphone-off' : 'microphone'}
                      />
                    )}
                  </Grid>
                </FormField>
              </ColumnLayout>

              {mode === MODE_STREAM && (
                <Box margin={{ top: 'l' }}>
                  <SpaceBetween size="xs">
                    <Checkbox
                      checked={continuing}
                      onChange={({ detail }) => {
                        setContinuing(detail.checked);
                        setStartError('');
                      }}
                      disabled={recording || reopening}
                      description={
                        'Add to a meeting that already exists, even one shown as Done, on the same transcript. ' +
                        "For the meeting's owner and Admins."
                      }
                    >
                      Continue an existing meeting…
                    </Checkbox>
                    {continuing && (
                      <FormField
                        label="Meeting ID or link"
                        description="The meeting ID, or the link to the meeting's page in LMA."
                        stretch
                      >
                        <Input
                          value={continueInput}
                          onChange={({ detail }) => {
                            setContinueInput(detail.value);
                            setStartError('');
                          }}
                          disabled={recording || reopening}
                          placeholder="Meeting ID or https://…/#/calls/…"
                          ariaLabel="Meeting ID or link"
                        />
                      </FormField>
                    )}
                    {continueSession && recording && (
                      <Box color="text-body-secondary" data-testid="continue-session">
                        {`Continuing meeting ${continueSession.callId} as session ${
                          continueSession.sessionNumber
                        }, from ${formatClock(continueSession.offsetSeconds)} on its transcript.`}
                      </Box>
                    )}
                  </SpaceBetween>
                </Box>
              )}

              {mode === MODE_STREAM && videoAllowed && (
                <Box margin={{ top: 'l' }}>
                  <FormField
                    label="Screen video"
                    description={
                      'Also record the tab, window or screen you share as video, with the meeting. Its slides ' +
                      'appear on the meeting page. Off at the start of every meeting.'
                    }
                    constraintText={videoSwitchHint}
                    stretch
                  >
                    <Toggle
                      checked={videoEnabled}
                      onChange={({ detail }) => setVideoEnabled(detail.checked)}
                      disabled={recording || !videoMimeType || videoSwitchLocked}
                    >
                      Also record screen video
                    </Toggle>
                  </FormField>
                </Box>
              )}

              {mode === MODE_STREAM && recording && videoState.status !== 'off' && (
                <Box margin={{ top: 'l' }} data-testid="screen-video-status">
                  <SpaceBetween size="s">
                    {videoState.status === 'on' && (
                      <Alert
                        type="info"
                        header="Screen video is ON"
                        action={<Button onClick={handleStopVideo}>Stop video</Button>}
                      >
                        {`Recording ${describeSurface(videoState.surface).label.toLowerCase()} as video. ` +
                          'Stop video keeps the audio streaming.'}
                      </Alert>
                    )}
                    {videoState.status === 'waiting' && (
                      <Alert
                        type="info"
                        header="Screen video"
                        action={<Button onClick={handleStopVideo}>Stop video</Button>}
                      >
                        {`${describeSurface(videoState.surface).label} is shared. Its video starts once the ` +
                          "meeting's consent allows capture."}
                      </Alert>
                    )}
                    {videoState.status === 'stopped' && (
                      <Box color="text-body-secondary">Screen video stopped. Audio is still being streamed.</Box>
                    )}
                    {videoState.status === 'failed' && (
                      <Alert type="warning" header="Screen video stopped">
                        {videoState.message}
                      </Alert>
                    )}
                    {describeSurface(videoState.surface).wholeScreen &&
                      ['on', 'waiting'].includes(videoState.status) && (
                        <Alert type="warning" header="Your whole screen is shared">
                          {WHOLE_SCREEN_WARNING}
                        </Alert>
                      )}
                    {videoState.slowGap !== null && (
                      <Alert type="warning" header="Some slides may be missed">
                        {`This browser's video encoder puts key frames up to ${videoState.slowGap} seconds apart, ` +
                          'and LMA takes slides from key frames at least every 2 seconds. The video is still recorded.'}
                      </Alert>
                    )}
                    {['on', 'waiting'].includes(videoState.status) && (
                      <video
                        ref={previewRef}
                        data-testid="screen-video-preview"
                        aria-label="Preview of the screen video"
                        muted
                        autoPlay
                        playsInline
                        className="stream-audio-preview"
                      />
                    )}
                  </SpaceBetween>
                </Box>
              )}

              {mode === MODE_STREAM && (
                <Box margin={{ top: 'l' }}>
                  <FormField
                    label="Speaker identification"
                    description={
                      'Optionally tell apart individual voices within a channel. Each distinct voice ' +
                      'is labelled (spk_0), (spk_1), … alongside the names above. Works best with ' +
                      'five or fewer speakers per channel.'
                    }
                    stretch
                  >
                    <SpaceBetween direction="vertical" size="xxs">
                      <Checkbox
                        checked={callMetaData.diarizeSystemChannel}
                        onChange={handleDiarizeSystemChannelChange}
                        disabled={recording}
                        description="Use when the shared tab has several people on the call."
                      >
                        Identify separate speakers in the shared tab audio
                      </Checkbox>
                      <Checkbox
                        checked={callMetaData.diarizeMicChannel}
                        onChange={handleDiarizeMicChannelChange}
                        disabled={recording}
                        description="Use when several people share this microphone, e.g. in a meeting room."
                      >
                        Identify separate speakers on my microphone
                      </Checkbox>
                    </SpaceBetween>
                  </FormField>
                  {(callMetaData.diarizeSystemChannel || callMetaData.diarizeMicChannel) &&
                    asrEngineDefault === 'microvm' && (
                      <Box margin={{ top: 's' }}>
                        <FormField
                          label="Speakers per channel (optional)"
                          description={
                            'How many people share your microphone or the shared tab, if you know. ' +
                            'Leave blank to discover as many voices as appear. Setting it caps the ' +
                            'labels per channel, which helps when short utterances would otherwise ' +
                            'be mistaken for new speakers.'
                          }
                          errorText={
                            streamMaxSpeakers !== '' &&
                            (Number.isNaN(Number.parseInt(streamMaxSpeakers, 10)) ||
                              Number.parseInt(streamMaxSpeakers, 10) < 1 ||
                              Number.parseInt(streamMaxSpeakers, 10) > 30)
                              ? 'Must be between 1 and 30, or blank'
                              : undefined
                          }
                        >
                          <Input
                            value={streamMaxSpeakers}
                            type="number"
                            placeholder="discover automatically"
                            onChange={({ detail }) => setStreamMaxSpeakers(detail.value)}
                            disabled={recording}
                          />
                        </FormField>
                      </Box>
                    )}
                </Box>
              )}

              {recording && mode === MODE_STREAM && (
                <Box
                  margin={{ top: 'xl' }}
                  float="right"
                  color={isFlashing && recording ? 'text-status-error' : 'text-body-secondary'}
                >
                  Recording in progress, do not close or refresh this tab.
                </Box>
              )}
            </Container>

            {mode === MODE_STREAM && connectionLost && !recording && (
              <Alert
                type="warning"
                header="Connection lost: meeting ended"
                dismissible
                onDismiss={() => setConnectionLost(false)}
              >
                {CONNECTION_LOST_MESSAGE}
              </Alert>
            )}

            {mode === MODE_STREAM && consentSettings?.available === false && (
              <Alert type="warning" header="Meeting consent settings unavailable">
                {consentSettings.message} The transcriber applies the settings in force when you start.
              </Alert>
            )}

            {mode === MODE_STREAM && consentRequired(consentSettings) && (
              <ConsentStep
                settings={consentSettings}
                noticeText={noticeText}
                onNoticeCopied={() => setNoticeCopied(true)}
                step={consentStep}
                onStepChange={(next) => {
                  setConsentStep(next);
                  setStartError('');
                }}
                evidence={consentEvidence}
                onCaptureEvidence={handleCaptureEvidence}
                onClearEvidence={() => setConsentEvidence({ dataUrl: '', capturing: false, error: '' })}
                streaming={recording}
                status={describeConsentState(consentFrame)}
                evidenceStatus={describeConsentState(evidenceFrame)}
                onObjection={handleObjection}
              />
            )}

            {mode === MODE_UPLOAD && (
              <Container
                header={
                  <Header
                    variant="h2"
                    description={
                      'Pick a recording and (optionally) enable speaker diarization ' +
                      "for Amazon Transcribe's batch job."
                    }
                  >
                    Recording
                  </Header>
                }
              >
                <SpaceBetween direction="vertical" size="m">
                  <Alert type="info" data-testid="upload-consent-notice">
                    {UPLOAD_CONSENT_NOTICE}
                  </Alert>
                  <FormField
                    label="Audio or video file"
                    description={
                      'Accepts audio/* and video/* formats supported by Amazon Transcribe ' +
                      '(wav, mp3, mp4, mov, m4a, webm, flac, ogg, amr).'
                    }
                    errorText={uploadError || undefined}
                  >
                    <FileUpload
                      value={uploadFiles}
                      onChange={({ detail }) => {
                        setUploadFiles(detail.value);
                        setUploadError(null);
                      }}
                      showFileLastModified
                      showFileSize
                      accept="audio/*,video/*"
                      i18nStrings={{
                        uploadButtonText: (e) => (e ? 'Choose files' : 'Choose file'),
                        dropzoneText: (e) => (e ? 'Drop files to upload' : 'Drop file to upload'),
                        removeFileAriaLabel: (e) => `Remove file ${e + 1}`,
                        limitShowFewer: 'Show fewer files',
                        limitShowMore: 'Show more files',
                        errorIconAriaLabel: 'Error',
                      }}
                      constraintText={
                        'Max file size 5 GB. Uploaded directly to S3 from your browser — ' +
                        'the file never transits a Lambda or API Gateway.'
                      }
                    />
                  </FormField>

                  <ColumnLayout columns={2}>
                    <FormField
                      label="Enable speaker diarization"
                      description={
                        'Identifies up to N distinct speakers from a mixed audio track. ' +
                        'Adds a few seconds to the Transcribe job.'
                      }
                    >
                      <Checkbox
                        checked={enableDiarization}
                        onChange={({ detail }) => setEnableDiarization(detail.checked)}
                        disabled={uploadInProgress}
                      >
                        Diarize speakers
                      </Checkbox>
                    </FormField>
                    <FormField
                      label="Max speakers"
                      description="2–30. Used when diarization is enabled."
                      errorText={
                        enableDiarization &&
                        (Number.isNaN(Number.parseInt(maxSpeakers, 10)) ||
                          Number.parseInt(maxSpeakers, 10) < 2 ||
                          Number.parseInt(maxSpeakers, 10) > 30)
                          ? 'Must be between 2 and 30'
                          : undefined
                      }
                    >
                      <Input
                        value={maxSpeakers}
                        type="number"
                        onChange={({ detail }) => setMaxSpeakers(detail.value)}
                        disabled={!enableDiarization || uploadInProgress}
                      />
                    </FormField>
                  </ColumnLayout>

                  {(uploadPhase === UPLOAD_PHASE.UPLOADING ||
                    uploadPhase === UPLOAD_PHASE.REQUESTING_URL ||
                    uploadPhase === UPLOAD_PHASE.DONE) && (
                    <ProgressBar
                      status={uploadPhase === UPLOAD_PHASE.DONE ? 'success' : 'in-progress'}
                      value={uploadProgress}
                      label={
                        // eslint-disable-next-line no-nested-ternary
                        uploadPhase === UPLOAD_PHASE.REQUESTING_URL
                          ? 'Preparing secure upload…'
                          : uploadPhase === UPLOAD_PHASE.DONE
                          ? 'Upload complete. Transcription will begin shortly.'
                          : 'Uploading file to Amazon S3…'
                      }
                      description={uploadFiles[0]?.name}
                    />
                  )}

                  {uploadPhase === UPLOAD_PHASE.ERROR && uploadError && (
                    <Alert type="error" header="Upload failed">
                      {uploadError}
                    </Alert>
                  )}

                  {uploadPhase === UPLOAD_PHASE.DONE && uploadedCallId && (
                    <Alert type="success" header="Upload complete">
                      <SpaceBetween direction="vertical" size="xs">
                        <span>
                          The recording has been uploaded and a new meeting has been queued for transcription.
                        </span>
                        <span>
                          Meeting ID: <code>{uploadedCallId}</code>
                        </span>
                        {uploadLanguageLabel(uploadedLanguage) && (
                          <span data-testid="upload-language">
                            Transcription language: {uploadLanguageLabel(uploadedLanguage)}
                          </span>
                        )}
                        <Link href={`#/calls/${encodeURIComponent(uploadedCallId)}`} external>
                          Open meeting detail page
                        </Link>
                      </SpaceBetween>
                    </Alert>
                  )}
                </SpaceBetween>
              </Container>
            )}
          </SpaceBetween>
        </Form>
      </form>
      {mode === MODE_STREAM && !recording && recordedMeetingId !== '' && (
        <Box margin={{ top: 'xl' }} float="right" color="text-label">
          <SpaceBetween direction="horizontal" size="s">
            <span>Stream ended:</span>
            <Link href={`#/calls/${encodeURIComponent(recordedMeetingId)}`} external>
              Open recorded meeting
            </Link>
          </SpaceBetween>
        </Box>
      )}
    </div>
  );
};

StreamAudio.propTypes = {
  mode: PropTypes.oneOf([MODE_STREAM, MODE_UPLOAD, MODE_SELECT]),
};

export default StreamAudio;
