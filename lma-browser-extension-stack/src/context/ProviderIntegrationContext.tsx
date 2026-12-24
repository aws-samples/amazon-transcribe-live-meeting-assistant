/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/* eslint-disable @typescript-eslint/no-empty-function */
import React, { createContext, startTransition, useCallback, useContext, useEffect, useRef, useState } from 'react';
import useWebSocket, { ReadyState } from 'react-use-websocket';
import { useSettings } from './SettingsContext';
import { useUserContext } from './UserContext';
import { WebSocketHook } from 'react-use-websocket/dist/lib/types';
import {
  CAPTURE_KEEP_ALIVE_MS, CAPTURE_LEASE_MS, applyMuteAndPause, formatTimestamp, MeetingMetadata, MetadataForTab,
  mergeMetadataForTab, newCaptureId, platformFromBaseUrl, ReportSource, UNKNOWN_PLATFORM,
} from '../lib/capture';
import { refusalMessage, reopenMeeting } from '../lib/continue-meeting';
import { CONSENT_MODE_OPT_IN, OBJECTION_NOT_SENT, captureStopped, consentPayload, emptyStep, parseServerFrame, withoutConsent } from '../lib/consent';
import {
  TranscriberConnection,
  openTranscriberSocket,
  prepareTranscriberConnection,
} from '../lib/transcriber-connection';
import { VIDEO_OFF, VideoState, createPanelVideo } from '../lib/panel-video';

// A control frame of the WebSocket streaming API (docs/websocket-streaming-api.md).
// The meeting-audio speaker is reported as it changes, by SPEAKER_CHANGE, so the
// frame names only the local one.
type Call = {
  callEvent: string,
  // Which client captured the meeting, stored on its record as its capture source.
  clientType: string,
  localSpeakerName: string,
  callId: string,
  samplingRate: number,
  activeSpeaker: string,
  // Only to continue an existing meeting: the capture session reopenMeeting
  // allowed, with the meeting's own ID as callId.
  sessionNumber?: number,
  // The consent step (lib/consent.ts), sent with every START.
  consent?: Record<string, unknown>,
}

// The capture this panel started: from Start until it stops. `id` is sent to
// the recorder with StartTranscription and comes back on everything the
// recorder sends for it (public/content_scripts/recorder/recorder.js).
type Capture = {
  id: string,
  // The tab whose recorder runs it, once the recorder has been asked.
  tabId?: number,
  // The recorder reported that its audio runs, and START was sent.
  started: boolean,
};

const initialIntegration = {
  currentCall: {} as Call,
  // Capture is running: the recorder in the captured tab reported that its
  // audio runs, and START was sent.
  isTranscribing: false,
  // Start was confirmed and the capture is not running yet: the browser is
  // asking which tab to share, or the recorder is setting up. Stop ends it.
  isStarting: false,
  muted: false,
  setMuted: (muteValue: boolean) => { },
  paused: false,
  setPaused: (pauseValue: boolean) => { },
  fetchMetadata: () => { },
  // `continueMeeting`: the meeting ID or link of an existing meeting to continue.
  // `consent`: the consent step's START field (lib/consent.ts consentPayload).
  // `video`: whether to also record the meeting tab as screen video (lib/panel-video.ts).
  startTranscription: async (user: any, userName: string, meetingTopic: string, continueMeeting?: string, consent?: Record<string, unknown>, video?: boolean) => { },
  // Why capture did not start, or stopped: a reopenMeeting refusal, or the
  // transcriber's. Empty otherwise.
  startError: "",
  setStartError: (message: string) => { },
  // Ends the capture, starting or running: the recorder, the screen video and
  // the connection, with END once START has been sent.
  stopTranscription: () => { },
  metadata: { userName: "", meetingTopic: "" } as MeetingMetadata,
  platform: "n/a",
  activeSpeaker: "n/a",
  sendRecordingMessage: () => { },
  // The last CONSENT_STATE frame of this capture, or null.
  consentFrame: null as Record<string, any> | null,
  // Posts text in the meeting chat of the active tab; false when it could not be sent.
  postInMeetingChat: async (text: string) => false as boolean,
  // A participant objected: tells the transcriber, which ends the meeting, and stops capturing.
  reportObjection: (participantName: string) => { },
  // This capture's screen video, and Stop video.
  videoState: VIDEO_OFF as VideoState,
  stopVideo: () => { },
};
const IntegrationContext = createContext(initialIntegration);

function IntegrationProvider({ children }: any) {

  const [currentCall, setCurrentCall] = useState({} as Call);
  const { user, checkTokenExpired, login } = useUserContext();
  const settings = useSettings();
  // Open-ended: the Zoom reader forwards fields out of Zoom's own MeetingConfig,
  // so neither field is guaranteed to be present or to be a string.
  const [metadata, setMetadata] = useState<MeetingMetadata>({ userName: "", meetingTopic: "" });
  const [platform, setPlatform] = useState("n/a");
  const [activeSpeaker, setActiveSpeaker] = useState("n/a");
  const [isTranscribing, setIsTranscribing] = useState(false);
  const [isStarting, setIsStarting] = useState(false);
  const [shouldConnect, setShouldConnect] = useState(false);
  const [muted, setMuted] = useState(false);
  const [paused, setPaused] = useState(false);
  const [startError, setStartError] = useState("");
  const [consentFrame, setConsentFrame] = useState<Record<string, any> | null>(null);
  // Set when the transcriber has ended the meeting (its consent, or an
  // objection reported here): stopping then sends no END.
  const skipEndRef = useRef(false);

  // The capture this panel runs, or null. A ref, not state, so that a second
  // Start, a Stop or a message from the recorder sees it at once, whatever
  // has rendered since: there is never more than one, and only its own
  // recorder's messages are taken.
  const captureRef = useRef<Capture | null>(null);
  // The frame START sent for it, which SPEAKER_CHANGE and END repeat.
  const callRef = useRef<Call>({} as Call);
  // The capture whose screen video messages are taken: kept after a Stop, so
  // that the recorder's last chunk and VideoStopped still reach the video
  // connection, and replaced only by the next capture.
  const videoCaptureIdRef = useRef<string | undefined>(undefined);
  // When CaptureKeepAlive was last sent.
  const keepAliveSentRef = useRef(0);

  // Screen video of the meeting tab (lib/panel-video.ts): asked for at
  // startTranscription, started once START is sent and consent allows capture.
  const wantVideoRef = useRef(false);
  // The tab whose recorder captures this meeting.
  const capturedTabRef = useRef<number | undefined>(undefined);
  const [videoState, setVideoState] = useState<VideoState>(VIDEO_OFF);
  const userRef = useRef(user);
  userRef.current = user;
  const panelVideoRef = useRef<ReturnType<typeof createPanelVideo> | null>(null);
  if (panelVideoRef.current === null) {
    panelVideoRef.current = createPanelVideo({
      // The tokens as subprotocols, or in the query string for a transcriber
      // that answered that it does not read them (lib/transcriber-connection.ts).
      openSocket: async () => openTranscriberSocket(settings.wssEndpoint as string, userRef.current),
      // To the recorder in the captured tab only, as StartTranscription is
      // sent: every open tab has a recorder.
      sendToRecorder: (message) => {
        const tabId = capturedTabRef.current;
        if (tabId !== undefined && chrome.tabs) {
          chrome.tabs.sendMessage(tabId, { ...message, captureId: videoCaptureIdRef.current }).catch(() => undefined);
        }
      },
      onState: (state) => setVideoState(state),
      log: (message) => console.log(`LMA video: ${message}`),
    });
  }
  const panelVideo = panelVideoRef.current;
  // The meeting ID or link to continue, from startTranscription until the
  // capture has started.
  const continueMeetingRef = useRef<string | undefined>(undefined);
  // Whether this capture's START has been sent: the tab's audio is held back
  // until it has, since the transcriber drops audio that arrives before START
  // (a continued meeting is reopened between the recorder's report that its
  // audio runs and START).
  const startSentRef = useRef(false);

  // The audio connection's tokens (lib/transcriber-connection.ts): offered as
  // subprotocols, or in the query string only for a transcriber that answered
  // that it does not read them, and read through userRef when each connection
  // is made, so that a token refresh does not reopen the connection
  // mid-meeting.
  const connectionRef = useRef<TranscriberConnection | null>(null);
  const wssEndpoint = settings.wssEndpoint as string;
  const getSocketUrl = useCallback(async () => {
    const connection = await prepareTranscriberConnection(wssEndpoint, userRef.current);
    connectionRef.current = connection;
    return connection.url;
  }, [wssEndpoint]);

  // The connection a Stop closed: its own close event does not stop a capture
  // started after it.
  const closingSocketRef = useRef<unknown>(null);
  // stopTranscription, for the socket's handlers, which are given to
  // react-use-websocket before it is defined.
  const stopRef = useRef<() => void>(() => undefined);
  const closedByStop = (event: any) => event?.target !== undefined && event.target === closingSocketRef.current;

  const { sendMessage, readyState, getWebSocket } = useWebSocket(getSocketUrl, {
    // Read by react-use-websocket when it creates each socket, right after
    // getSocketUrl resolves.
    get protocols() {
      return connectionRef.current?.protocols;
    },
    onOpen: () => {
      console.log('Transcriber connection open');
    },
    onMessage: (event) => {
      // A START refused for the meeting it names, or capture the transcriber
      // stopped; it then closes the connection.
      const refusal = refusalMessage(event.data);
      if (refusal) setStartError(refusal);
      const frame = parseServerFrame(event.data);
      if (frame?.event === 'CONSENT_STATE') {
        setConsentFrame(frame);
        // The transcriber has ended the meeting and closes the connection:
        // nothing more is sent for it, END included.
        if (captureStopped(frame)) skipEndRef.current = true;
        if (frame.status === "granted" && frame.captureAllowed !== false) panelVideoRef.current?.granted();
      }
    },
    // The events are not logged whole: their socket's URL can carry the tokens.
    onClose: (event) => {
      console.log(`Transcriber connection closed (${event.code})`);
      if (!closedByStop(event)) stopRef.current();
    },
    onError: (event) => {
      console.log('Transcriber connection error');
      if (!closedByStop(event)) stopRef.current();
    },
    // Any close stops the capture, a connection that never opened included:
    // it is not retried with the tokens anywhere else.
    shouldReconnect: () => false,
  }, shouldConnect);
  // Read by stopTranscription, which may run from a handler registered before
  // the last render.
  const readyStateRef = useRef(readyState);
  readyStateRef.current = readyState;

  const connectionStatus = {
    [ReadyState.CONNECTING]: 'Connecting',
    [ReadyState.OPEN]: 'Open',
    [ReadyState.CLOSING]: 'Closing',
    [ReadyState.CLOSED]: 'Closed',
    [ReadyState.UNINSTANTIATED]: 'Uninstantiated',
  }[readyState];

  const dataUrlToBytes = async (dataUrl: string, isMuted: boolean, isPaused: boolean) => {
    const res = await fetch(dataUrl);
    const dataArray = new Uint8Array(await res.arrayBuffer());
    return applyMuteAndPause(dataArray, isMuted, isPaused);
  }

  // Holds what the readers have reported so far, and the tab it came from, so
  // that a partial update can be folded into it without `updateMetadata`
  // depending on the `metadata` state and being rebuilt on every change.
  const knownMetadata = useRef<MetadataForTab>({
    source: {},
    metadata: { userName: "", meetingTopic: "" },
  });

  // The tab the panel is showing. Every reader now reports unprompted when its
  // page becomes ready, so without this a meeting-platform tab opened in the
  // background would re-point the panel away from the tab being captured.
  const subjectTabId = useRef<number | undefined>(undefined);

  const updateMetadata = useCallback((newMetadata: any, source: ReportSource = {}) => {
    if (!newMetadata) {
      // A reader that had nothing to say, or a tab with no reader at all.
      return;
    }
    if (source.tabId !== undefined && subjectTabId.current !== undefined
      && source.tabId !== subjectTabId.current) {
      console.log("Ignoring metadata from a tab the panel is not showing", source.tabId);
      return;
    }
    const known = mergeMetadataForTab(knownMetadata.current, newMetadata, source);
    knownMetadata.current = known;
    const merged = known.metadata;

    const detected = platformFromBaseUrl(merged.baseUrl as string | undefined);
    // Left as-is when unrecognised, so a tab change away from a meeting does not
    // clear a platform that is still being captured.
    if (detected !== UNKNOWN_PLATFORM) {
      setPlatform(detected);
    }

    setMetadata(merged as any);
  }, [setMetadata, setPlatform]);

  const fetchMetadata = async () => {
    const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (tab && tab.id) {
      subjectTabId.current = tab.id;
      try {
        // Only the top frame. With `all_frames` enabled every frame holding a
        // reader answers, and Chrome keeps whichever replies first — which may
        // be a frame that has found less than another one has.
        const response = await chrome.tabs.sendMessage(
          tab.id, { action: "FetchMetadata" }, { frameId: 0 },
        );
        console.log("Received response from Metadata query!", response);
        updateMetadata(response, { tabId: tab.id, url: tab.url });
      } catch (error) {
        // No reader in this tab, or it did not answer. The platform stays as it
        // was and the user fills the fields in by hand.
        console.log("No meeting metadata available for this tab", error);
      }
    }
    return {};
  }

  const sendRecordingMessage = useCallback(async () => {
    const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (tab && tab.id) {
      try {
        await chrome.tabs.sendMessage(tab.id, { action: "SendChatMessage", message: settings.recordingMessage });
      } catch (error) {
        // No reader in this tab to post the notice. Neither caller awaits this,
        // so an unhandled rejection is the alternative.
        console.log("Unable to send the chat message to this tab", error);
      }
    }
    return {};
  }, [settings]);

  const sendStopMessage = useCallback(async () => {
    const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (tab && tab.id) {
      try {
        await chrome.tabs.sendMessage(tab.id, { action: "SendChatMessage", message: settings.stopRecordingMessage });
      } catch (error) {
        // No reader in this tab to post the notice. Neither caller awaits this,
        // so an unhandled rejection is the alternative.
        console.log("Unable to send the chat message to this tab", error);
      }
    }
    return {};
  }, [settings]);

  // True when the tab's reader was asked to post, not that the notice appeared:
  // the user's answer in the panel decides whether it counts as posted.
  const postInMeetingChat = useCallback(async (text: string) => {
    const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (!tab || !tab.id) return false;
    try {
      await chrome.tabs.sendMessage(tab.id, { action: "SendChatMessage", message: text });
      return true;
    } catch (error) {
      console.log("Unable to send the chat message to this tab", error);
      return false;
    }
  }, []);

  // Renews the capture's lease with the recorder (lib/capture.ts CAPTURE_LEASE_MS).
  const keepAlive = useCallback((force = false) => {
    const capture = captureRef.current;
    if (!capture || capture.tabId === undefined || !chrome.tabs) return;
    const now = Date.now();
    if (!force && now - keepAliveSentRef.current < CAPTURE_KEEP_ALIVE_MS) return;
    keepAliveSentRef.current = now;
    chrome.tabs.sendMessage(capture.tabId, { action: "CaptureKeepAlive", captureId: capture.id })
      .catch(() => undefined);
  }, []);

  // Ends this panel's capture, whether it is starting or running: the recorder
  // is told to stop that capture (all of it, its screen video included), END is
  // sent once START has been, and the connection is closed. Read from refs only,
  // so a call from any handler, however old, ends the capture there is.
  const stopTranscription = useCallback(() => {
    const capture = captureRef.current;
    if (!capture) return;
    captureRef.current = null;
    continueMeetingRef.current = undefined;
    const stop = { action: "StopTranscription", captureId: capture.id };
    if (chrome.runtime) {
      chrome.runtime.sendMessage(stop);
    }
    if (capture.tabId !== undefined && chrome.tabs) {
      // Also to the captured tab directly, which reaches its recorder even
      // where the broadcast above does not.
      chrome.tabs.sendMessage(capture.tabId, stop).catch(() => undefined);
    }
    if (startSentRef.current && readyStateRef.current === ReadyState.OPEN && !skipEndRef.current) {
      sendMessage(JSON.stringify(withoutConsent({ ...callRef.current, callEvent: 'END' })));
    }
    startSentRef.current = false;
    closingSocketRef.current = getWebSocket();
    (closingSocketRef.current as WebSocket | null)?.close?.();
    setShouldConnect(false);
    setIsTranscribing(false);
    setIsStarting(false);
    panelVideoRef.current?.end();
    setPaused(false);
    if (capture.started) sendStopMessage();
  }, [getWebSocket, sendMessage, sendStopMessage]);
  stopRef.current = stopTranscription;

  const startTranscription = useCallback(async (user: any, userName: string, meetingTopic: string, continueMeeting?: string, consent?: Record<string, unknown>, video?: boolean) => {
    // One capture at a time: a second Start (a double click, or Start again
    // while the browser asks which tab to share) starts nothing.
    if (captureRef.current) {
      console.log("A capture is already starting or running; Start ignored");
      return;
    }
    const capture: Capture = { id: newCaptureId(), started: false };
    captureRef.current = capture;
    setIsStarting(true);
    wantVideoRef.current = video === true;
    if (await checkTokenExpired(user)) {
      if (captureRef.current === capture) {
        captureRef.current = null;
        setIsStarting(false);
      }
      login();
      return;
    }
    // Stopped while the tokens were being refreshed.
    if (captureRef.current !== capture) return;
    setStartError("");
    // Continuing a meeting: reopened once the tab's capture has started, just
    // before START (the SamplingRate message below), so a capture that never
    // starts leaves no session allowed (reopenMeeting holds the meeting for an
    // allowed session for 15 minutes).
    continueMeetingRef.current = continueMeeting;
    startSentRef.current = false;
    skipEndRef.current = false;
    setConsentFrame(null);

    setShouldConnect(true);
    const callMetadata: Call = {
      callEvent: 'START',
      clientType: 'BROWSER_EXTENSION',
      localSpeakerName: userName,
      callId: `${meetingTopic} - ${formatTimestamp(new Date())}`,
      samplingRate: 8000,
      activeSpeaker: 'n/a',
      // Always sent, as mode off when the settings were not read, so an opt-in
      // deployment refuses a START this panel did not ask about.
      consent: consent ?? consentPayload(null, emptyStep(), { lmaUser: userName, meetingName: meetingTopic, noticeText: '' }),
    }

    callRef.current = callMetadata;
    setCurrentCall(callMetadata);

    try {
      if (chrome.runtime) {
        const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
        if (captureRef.current !== capture) return;
        if (!tab || !tab.id) {
          // No tab to capture: nothing was started.
          stopRef.current();
          return;
        }
        capturedTabRef.current = tab.id;
        capture.tabId = tab.id;
        videoCaptureIdRef.current = capture.id;
        await chrome.tabs.sendMessage(tab.id, {
          action: "StartTranscription", video: wantVideoRef.current, captureId: capture.id, leaseMs: CAPTURE_LEASE_MS,
        });
        // The capture starts once the recorder reports that its audio runs (SamplingRate).
      }
    } catch (exception) {
      // No recorder in this tab answered: nothing was started, so nothing is left open.
      stopRef.current();
      alert("If you recently installed or update LMA, please refresh the browser's page and try again.");
    }
  }, [checkTokenExpired, login]);

  const reportObjection = useCallback((participantName: string) => {
    if (readyState === ReadyState.OPEN) {
      sendMessage(JSON.stringify({
        callEvent: 'CONSENT_OBJECTION',
        ...(participantName ? { participantName } : {}),
        source: 'voice',
      }));
      // The transcriber ends the meeting on the objection and closes the
      // connection, so no END is sent; capture stops here at once. The panel
      // says so now, as the connection closes before the transcriber's answer.
      skipEndRef.current = true;
      setConsentFrame({ event: 'CONSENT_STATE', status: 'objected', captureAllowed: false });
    } else {
      // The extension does not reconnect, so the objection cannot reach the
      // transcriber: capture stops, and the user is told to record it.
      setStartError(OBJECTION_NOT_SENT);
    }
    stopTranscription();
  }, [readyState, sendMessage, stopTranscription]);

  useEffect(() => {
    if (chrome.runtime) {
      // Whether a recorder's message is for this panel's capture: its id, from
      // the tab it was started in. Any other capture's audio (one a closed
      // panel left running, or another window's) is not this meeting's.
      const ofCapture = (request: any, sender: any) => {
        const capture = captureRef.current;
        return capture !== null && request.captureId === capture.id
          && (!sender?.tab || sender.tab.id === capture.tabId);
      };
      const handleRuntimeMessage = async (request: any, sender: any, sendResponse: any) => {
        if (request.action === "TranscriptionStopped") {
          if (ofCapture(request, sender)) stopTranscription();
        } else if (request.action === "UpdateMetadata") {
          // Scoped to the reporting tab, so one meeting's topic is not carried
          // into the next. Messages from the panel itself have no `sender.tab`.
          updateMetadata(
            request.metadata,
            sender && sender.tab ? { tabId: sender.tab.id, url: sender.tab.url } : {},
          );
        } else if (request.action === "SamplingRate") {
          // Once per capture: the recorder's audio runs.
          const capture = captureRef.current;
          if (!ofCapture(request, sender) || capture === null || capture.started) return;
          capture.started = true;
          const call = callRef.current;
          const continueMeeting = continueMeetingRef.current;
          continueMeetingRef.current = undefined;
          if (continueMeeting !== undefined) {
            const result = await reopenMeeting(
              { apiEndpoint: settings.apiEndpoint, graphqlEndpoint: settings.graphqlEndpoint },
              user.id_token,
              continueMeeting,
            );
            if (captureRef.current !== capture) return;
            if (result.error !== undefined) {
              setStartError(result.error);
              // Nothing was sent or posted for this capture.
              capture.started = false;
              stopTranscription();
              return;
            }
            call.callId = result.session.callId;
            call.sessionNumber = result.session.sessionNumber;
          }
          call.samplingRate = request.samplingRate;
          call.callEvent = 'START';
          sendMessage(JSON.stringify(call));
          startSentRef.current = true;
          setCurrentCall({ ...call });
          setIsStarting(false);
          setIsTranscribing(true);
          panelVideo.begin(call.callId, wantVideoRef.current, (call.consent as { mode?: string } | undefined)?.mode === CONSENT_MODE_OPT_IN);
          sendRecordingMessage();
        } else if (request.action === "AudioData") {
          if (ofCapture(request, sender) && readyState === ReadyState.OPEN && startSentRef.current) {
            keepAlive();
            const audioData = await dataUrlToBytes(request.audio, muted, paused);
            sendMessage(audioData);
          }
        } else if (request.action === "ActiveSpeakerChange") {
          setActiveSpeaker(request.active_speaker);
          // Sent only for a capture whose START has been: the readers report
          // from every meeting tab, captured or not.
          if (startSentRef.current) {
            const call = callRef.current;
            call.callEvent = 'SPEAKER_CHANGE';
            call.activeSpeaker = request.active_speaker;
            sendMessage(JSON.stringify(withoutConsent(call)));
          }
        } else if (["VideoStarted", "VideoChunk", "VideoStopped", "VideoUnavailable"].includes(request.action)) {
          // Only from the recorder in the tab being captured, for this capture.
          if (sender && sender.tab && sender.tab.id === capturedTabRef.current
            && request.captureId === videoCaptureIdRef.current) {
            panelVideo.onRecorderMessage(request);
          }
        } else if (request.action === "MuteChange") {
          setMuted(request.mute);
        }
      };
      chrome.runtime.onMessage.addListener(handleRuntimeMessage);
      // Clean up the listener when the component unmounts
      return () => chrome.runtime.onMessage.removeListener(handleRuntimeMessage);
    }
    // `metadata` is deliberately absent: the handler no longer reads it, and
    // including it re-registered the listener on every reader report.
  }, [readyState, muted, paused, setMuted, keepAlive, stopTranscription,
    setActiveSpeaker, sendMessage, setPlatform, setIsTranscribing, sendRecordingMessage, updateMetadata,
    settings, user
  ]);

  // The capture's lease with the recorder is renewed while it is starting or
  // running, on a timer as well as with its audio, since there is no audio
  // while the browser asks which tab to share.
  useEffect(() => {
    if (!isStarting && !isTranscribing) return undefined;
    keepAlive(true);
    const timer = setInterval(() => keepAlive(true), CAPTURE_KEEP_ALIVE_MS);
    return () => clearInterval(timer);
  }, [isStarting, isTranscribing, keepAlive]);

  // Closing or reloading the side panel ends its capture here, END included;
  // a recorder this does not reach stops when its lease runs out.
  useEffect(() => {
    const onPageHide = () => stopRef.current();
    window.addEventListener('pagehide', onPageHide);
    return () => {
      window.removeEventListener('pagehide', onPageHide);
      stopRef.current();
    };
  }, []);

  // Signing out ends the capture: the panel no longer shows it, and nothing
  // else would stop it.
  const signedIn = Boolean(user?.access_token);
  useEffect(() => {
    if (!signedIn) stopRef.current();
  }, [signedIn]);

  // Follow the user to another meeting tab. Needed because reports from tabs the
  // panel is not showing are ignored, which would otherwise leave the panel
  // stuck on whichever tab was active when it opened. Not while transcribing:
  // the meeting being captured is the one whose details belong on screen.
  useEffect(() => {
    if (!chrome.tabs || !chrome.tabs.onActivated || isTranscribing) {
      return;
    }
    const handleTabActivated = () => { fetchMetadata(); };
    chrome.tabs.onActivated.addListener(handleTabActivated);
    return () => chrome.tabs.onActivated.removeListener(handleTabActivated);
    // Only `isTranscribing`: `fetchMetadata` is redefined on every render and
    // listing it would re-register the listener each time for no benefit.
  }, [isTranscribing]);

  return (
    <IntegrationContext.Provider value={{
      currentCall, isTranscribing, isStarting, muted, setMuted, paused, setPaused,
      fetchMetadata, startTranscription, stopTranscription, metadata, platform,
      activeSpeaker, sendRecordingMessage, startError, setStartError,
      consentFrame, postInMeetingChat, reportObjection,
      videoState, stopVideo: panelVideo.stop
    }}>
      {children}
    </IntegrationContext.Provider>
  );
}
export function useIntegration() {
  return useContext(IntegrationContext);
}
export default IntegrationProvider;
