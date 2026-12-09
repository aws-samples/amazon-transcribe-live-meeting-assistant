/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/*
 * The recorder runs one capture at a time: the shared tab's audio and the
 * microphone, mixed into two channels by an audio worklet at 8 kHz, and
 * optionally the tab as screen video. Everything one capture holds (its audio
 * context, its two media streams, its worklet node and its video recorder)
 * belongs to its pipeline object, and every message it sends the side panel
 * carries the capture's id (`captureId`, chosen by the panel in
 * StartTranscription), so that the panel takes audio and video only from the
 * capture it started.
 *
 * - A StartTranscription for a new capture ends the one running first, and a
 *   start that is overtaken while it waits for the share or the microphone
 *   releases what it was granted. The same StartTranscription delivered twice
 *   starts one capture.
 * - StopTranscription ends the capture it names (all of it, video included),
 *   or the running capture when it names none.
 * - The panel renews the capture's lease with CaptureKeepAlive. A capture
 *   whose panel has sent nothing for longer than the lease (`leaseMs` in
 *   StartTranscription), because the side panel was closed or reloaded, ends
 *   here on its own.
 * - Whenever a capture ends, for whatever reason, the panel is told
 *   (TranscriptionStopped, with the capture's id and why).
 *
 * src/lib/recorder.test.ts runs this file against fake browser objects.
 */
chrome.runtime.onMessage.addListener(function (request) {
  const captureId = request.captureId;
  if (request.action === "StartTranscription") {
    console.log("Received recorder start streaming message", request.action, captureId);
    startStreaming(request.video === true, captureId, request.leaseMs);
  } else if (request.action === "StopTranscription") {
    console.log("Received recorder stop streaming message", request.action, captureId);
    if (pipelineMatches(captureId)) endPipeline(pipeline, "stopped");
  } else if (request.action === "CaptureKeepAlive") {
    if (pipeline && pipeline.id === captureId) pipeline.lastSeen = Date.now();
  } else if (request.action === "StartVideo") {
    if (pipelineMatches(captureId)) startVideo(pipeline);
  } else if (request.action === "StopVideo") {
    if (pipelineMatches(captureId)) stopVideo(pipeline, "stopped");
  }
});

/*
 * Screen video (the side panel's "Also record screen video"): the meeting tab,
 * recorded with MediaRecorder as fragmented MP4 and handed to the side panel
 * chunk by chunk ("VideoChunk"), which sends it to the transcriber on its own
 * connection (src/lib/screen-video.js). Recorded only when the shared surface
 * is the meeting tab, the tab this recorder runs in, as meeting-tab.js checks
 * it. Another tab, a window or a screen leaves the audio running and tells the
 * panel why ("VideoUnavailable"). These values match src/lib/screen-video.js,
 * which a test holds them to.
 */
const VIDEO_MIME_TYPES = ['video/mp4;codecs=avc1.640028', 'video/mp4;codecs=avc1'];
const VIDEO_RECORDER_OPTIONS = { videoKeyFrameIntervalDuration: 1800, videoBitsPerSecond: 1500000 };
const VIDEO_TIMESLICE_MS = 2000;
const VIDEO_CONSTRAINTS = { frameRate: { ideal: 5, max: 5 }, width: { max: 1920 }, height: { max: 1920 } };

/* How long a capture runs without hearing from its panel, unless StartTranscription says. */
const DEFAULT_LEASE_MS = 30000;
/* The shortest lease a StartTranscription may ask for. */
const MIN_LEASE_MS = 1000;
/* How often the lease is checked while no audio is flowing (each audio block checks it too). */
const LEASE_CHECK_MS = 1000;

/* The capture this recorder runs, or null. */
let pipeline = null;
/* Ids for a StartTranscription that names no capture. */
let unnamedCaptures = 0;

/* A message to the side panel; there may be none listening. */
const tellPanel = (message) => {
  try {
    const sent = chrome.runtime.sendMessage(message);
    if (sent && typeof sent.catch === "function") sent.catch(() => undefined);
  } catch (error) {
    // The extension was reloaded: there is no panel to tell.
  }
};

const pipelineMatches = (captureId) => pipeline !== null && (captureId === undefined || captureId === pipeline.id);

const stopTracks = (stream) => {
  if (stream) stream.getTracks().forEach((track) => track.stop());
};

const pickVideoMimeType = () => {
  if (typeof MediaRecorder === 'undefined' || typeof MediaRecorder.isTypeSupported !== 'function') return null;
  return VIDEO_MIME_TYPES.find((type) => MediaRecorder.isTypeSupported(type)) || null;
};

const startVideo = (p) => {
  // Only the recorder that is capturing this meeting answers.
  if (p.ended || p.videoRecorder || !p.capturing) return;
  if (!p.videoTrack) {
    // Told now, when the panel is ready for it: the share was not the meeting
    // tab, or this browser could not confirm that it was.
    tellPanel({ action: "VideoUnavailable", reason: p.videoUnavailableReason, captureId: p.id });
    return;
  }
  const mimeType = pickVideoMimeType();
  if (!mimeType) {
    tellPanel({ action: "VideoUnavailable", reason: "unsupported", captureId: p.id });
    return;
  }
  try {
    p.videoTrack.contentHint = 'detail';
  } catch (error) {
    // not settable in this browser
  }
  p.videoStopReason = null;
  const recorder = new MediaRecorder(new MediaStream([p.videoTrack]), { mimeType, ...VIDEO_RECORDER_OPTIONS });
  p.videoRecorder = recorder;
  let chain = Promise.resolve();
  recorder.ondataavailable = (event) => {
    if (!event.data || !event.data.size) return;
    chain = chain.then(async () => {
      const data = await bytesToBase64DataUrl(await event.data.arrayBuffer(), "video/mp4");
      tellPanel({ action: "VideoChunk", data, captureId: p.id });
    });
  };
  recorder.onstop = () => {
    chain = chain.then(() => tellPanel({ action: "VideoStopped", reason: p.videoStopReason || "stopped", captureId: p.id }));
    if (p.videoRecorder === recorder) p.videoRecorder = null;
  };
  recorder.start(VIDEO_TIMESLICE_MS);
  tellPanel({ action: "VideoStarted", mimeType, captureId: p.id });
};

const stopVideo = (p, reason) => {
  if (!p.videoRecorder) return;
  if (p.videoStopReason === null) p.videoStopReason = reason;
  if (p.videoRecorder.state !== 'inactive') p.videoRecorder.stop();
};

/* Helper funcs */
const bytesToBase64DataUrl = async (bytes, type = "application/octet-stream") => {
  return await new Promise((resolve, reject) => {
    const reader = Object.assign(new FileReader(), {
      onload: () => resolve(reader.result),
      onerror: () => reject(reader.error),
    });
    reader.readAsDataURL(new File([bytes], "", { type }));
  });
}

const convertToMono = (audioContext, audioSource) => {
  const splitter = audioContext.createChannelSplitter(2);
  const merger = audioContext.createChannelMerger(1);
  audioSource.connect(splitter);
  splitter.connect(merger, 0, 0);
  splitter.connect(merger, 1, 0);
  return merger;
};

const leaseExpired = (p) => Date.now() - p.lastSeen > p.leaseMs;

/*
 * Ends a capture and releases everything it holds: the video recorder (whose
 * last chunk and VideoStopped still go to the panel), the worklet, both media
 * streams (which ends the browser's sharing indicator) and the audio context.
 * Then the panel is told. Ending a capture twice does nothing.
 */
const endPipeline = (p, reason) => {
  if (p.ended) return;
  p.ended = true;
  if (pipeline === p) pipeline = null;
  console.log("recorder stop streaming", p.id, reason);
  clearInterval(p.leaseTimer);
  stopVideo(p, reason === "ended" ? "ended" : "stopped");
  p.capturing = false;
  p.videoTrack = null;
  const node = p.audioProcessor;
  p.audioProcessor = null;
  if (node) {
    try {
      node.port.postMessage({ message: 'UPDATE_RECORDING_STATE', setRecording: false });
      node.port.close();
      node.disconnect();
    } catch (error) {
      // already torn down
    }
  }
  stopTracks(p.displayStream);
  stopTracks(p.micStream);
  p.displayStream = null;
  p.micStream = null;
  const stopped = () => tellPanel({ action: "TranscriptionStopped", captureId: p.id, reason });
  const context = p.audioContext;
  p.audioContext = null;
  if (context && context.state !== 'closed') {
    context.close().then(() => {
      console.log('AudioContext closed.');
      stopped();
    }, stopped);
  } else {
    stopped();
  }
};

const startStreaming = async (withVideo, captureId, leaseMs) => {
  const id = typeof captureId === "string" && captureId ? captureId : `unnamed-${unnamedCaptures += 1}`;
  if (pipeline && pipeline.id === id) {
    // The same start, delivered again: one capture.
    return;
  }
  if (pipeline) {
    // A capture is already running here (its panel may have been closed): it
    // ends first, so that only one capture's audio and video are ever sent.
    endPipeline(pipeline, "replaced");
  }
  const p = {
    id,
    ended: false,
    capturing: false,
    lastSeen: Date.now(),
    leaseMs: typeof leaseMs === "number" && leaseMs >= MIN_LEASE_MS ? leaseMs : DEFAULT_LEASE_MS,
    leaseTimer: null,
    audioContext: null,
    displayStream: null,
    micStream: null,
    audioProcessor: null,
    videoTrack: null,
    videoRecorder: null,
    videoStopReason: null,
    // Why the share is not recorded as video, when it is not (lmaMeetingTabCheck).
    videoUnavailableReason: "not-meeting-tab",
  };
  pipeline = p;
  p.leaseTimer = setInterval(() => {
    if (leaseExpired(p)) endPipeline(p, "lease");
  }, LEASE_CHECK_MS);
  try {
    p.audioContext = new window.AudioContext({
      sampleRate: 8000
    });
    // Labelled before the share is asked for, so that the share can be checked
    // against the label (meeting-tab.js).
    const meetingTabLabel = withVideo ? await lmaLabelMeetingTab(window) : null;
    if (p.ended) return;
    /* Get display media works */
    const displayStream = await navigator.mediaDevices.getDisplayMedia({
      preferCurrentTab: true,
      // Recorded as video only with the panel's switch on: 5 frames a second,
      // the long edge at most 1920, and no switching to another tab part-way
      // through, which would record something other than the meeting.
      video: withVideo ? VIDEO_CONSTRAINTS : true,
      ...(withVideo ? { surfaceSwitching: "exclude" } : {}),
      audio: {
        noiseSuppression: true,
        autoGainControl: true,
        echoCancellation: true,
      }
    });
    if (p.ended) {
      // Overtaken while the share was being chosen.
      stopTracks(displayStream);
      return;
    }
    p.displayStream = displayStream;

    p.capturing = true;
    if (withVideo) {
      const [track] = displayStream.getVideoTracks();
      const reason = lmaMeetingTabCheck(track, meetingTabLabel);
      if (reason === null) {
        p.videoTrack = track;
        track.addEventListener("ended", () => stopVideo(p, "ended"));
      } else {
        // Another tab, a window or the whole screen: the audio goes on, with
        // no video. The panel is told when it asks for the video (StartVideo).
        p.videoUnavailableReason = reason;
        console.log("LMA: the shared surface is not recorded as video:", reason);
      }
    }

    // The user stopped sharing from the browser's own controls.
    displayStream.getAudioTracks()[0].onended = () => {
      endPipeline(p, "ended");
    };

    const micStream = await navigator.mediaDevices.getUserMedia({
      video: false,
      audio: {
        noiseSuppression: true,
        autoGainControl: true,
        echoCancellation: true,
      }
    });
    if (p.ended) {
      stopTracks(micStream);
      return;
    }
    p.micStream = micStream;

    const audioContext = p.audioContext;
    const displayAudioSource = audioContext.createMediaStreamSource(displayStream);
    const micAudioSource = audioContext.createMediaStreamSource(micStream);

    const monoDisplaySource = convertToMono(audioContext, displayAudioSource);
    const monoMicSource = convertToMono(audioContext, micAudioSource);

    const channelMerger = audioContext.createChannelMerger(2);
    monoMicSource.connect(channelMerger, 0, 0);
    monoDisplaySource.connect(channelMerger, 0, 1);

    try {
      await audioContext.audioWorklet.addModule('audio-worklet.js');
    } catch (error) {
      console.log(`Add module error ${error}`);
    }
    if (p.ended) return;

    const audioProcessor = new AudioWorkletNode(audioContext, 'recording-processor');
    p.audioProcessor = audioProcessor;
    audioProcessor.port.onmessageerror = (error) => {
      console.log(`Error receving message from worklet ${error}`);
    };

    audioProcessor.port.onmessage = async (event) => {
      if (p.ended) return;
      // Checked on every block as well as by the timer, which a browser may
      // slow down in a tab in the background.
      if (leaseExpired(p)) {
        endPipeline(p, "lease");
        return;
      }
      // this is pcm audio
      const base64AudioData = await bytesToBase64DataUrl(event.data);
      if (!p.ended) tellPanel({ action: "AudioData", audio: base64AudioData, captureId: p.id });
    };
    channelMerger.connect(audioProcessor);

    // Sent once the audio is running, so that the panel shows a capture only
    // when there is one.
    console.log("Sending sampling rate:", audioContext.sampleRate);
    tellPanel({ action: "SamplingRate", samplingRate: audioContext.sampleRate, captureId: p.id });
  } catch (error) {
    // The share or the microphone was refused, or the audio graph failed.
    console.log("LMA: the capture could not start:", String(error));
    endPipeline(p, "failed");
  }
};

console.log("Inside the recorder.js");
