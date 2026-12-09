/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting page's one player: the meeting's video recording when it has
 * one, and otherwise its audio recording, above the transcript and kept in
 * step with it (see playback-sync.js for the arithmetic, and
 * docs/web-ui-guide.md for the behaviour).
 *
 * Its own controls rather than the browser's, so the seek bar can carry the
 * meeting's chapters and its screen shares as marks -- a bar for each chapter
 * (from the summary) and a dot for each key frame of the shared screen (the
 * frames the Screen share tab shows, `screenShares`), named in a legend under
 * the bar and on hover or focus: play/pause, the time, the seek bar, the speed,
 * mute and (for video) full screen. Each has an accessible name; the seek bar
 * is a native range input, so it is operable from the keyboard as it is.
 *
 * A meeting continued in more than one capture session has a recording per
 * session; the page passes the one to play, its clock, and `sessions` for a
 * selector between them (with `sessionId` and `onSessionChange`), and is told
 * through `onEnded` when a recording plays to its end, to go on to the next.
 *
 * The page drives it through `controllerRef`: `seek(recordingSeconds, { play })`,
 * `toggle()`, `pause()` and `nudge(seconds)`. A request made before the
 * recording's metadata has loaded is kept and applied once it has. Where it
 * is, on the transcript's clock, is published to `store` for the transcript
 * to follow.
 *
 * The recording is a private S3 object, read through a link the server signs
 * for a few minutes after checking that the viewer can open the meeting:
 * `sign(url)` asks for it (common/recording-links.js). A long recording
 * outlives the link (the player keeps fetching ranges as it plays), so a
 * failed load asks for a fresh link and carries on from the same place, at
 * most once a minute.
 *
 * A recording opened just as its meeting ends can fail to load for a few
 * seconds and then load (reloading the page plays it). Until the recording's
 * metadata has loaded once, a failed load is tried again after a short wait,
 * each time with a fresh link, for EARLY_RETRY_DELAYS_MS (about a minute and a
 * half in all) before the player says the recording could not be loaded.
 *
 * A video the browser fetched but could not decode -- at its start, or part of
 * the way through, as some screen recordings do -- does not get better with a
 * fresh link. When the session also has an audio recording (`alternative` is
 * 'audio') and the page passes `onUndecodable`, the player tells it where it
 * was instead of failing, and the page plays the audio recording from there
 * (call-panel/CallPanel.jsx).
 */
import { ConsoleLogger } from 'aws-amplify/utils';
import React, { useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState } from 'react';
import PropTypes from 'prop-types';
import { Box, Button, ButtonDropdown, SegmentedControl, SpaceBetween, Spinner } from '@cloudscape-design/components';

import {
  IDENTITY_CLOCK,
  chapterAt,
  chapterMarkers,
  formatClock,
  screenShareMarkers,
  toTranscriptSeconds,
} from './playback-sync';
import './MeetingPlayer.css';

const logger = new ConsoleLogger('MeetingPlayer');

const SPEEDS = [0.75, 1, 1.25, 1.5, 2];
const RESIGN_AFTER_MS = 60 * 1000;
// MediaError.MEDIA_ERR_DECODE. A link S3 refuses is reported as
// MEDIA_ERR_SRC_NOT_SUPPORTED, so that code is retried like any other.
const MEDIA_ERR_DECODE = 3;
/** The waits before each new attempt at a recording that has not loaded yet: about 90 seconds in all. */
export const EARLY_RETRY_DELAYS_MS = [1000, 2000, 4000, 8000, 15000, 30000, 30000];

const MeetingPlayer = ({
  kind,
  url,
  controllerRef = null,
  clock = IDENTITY_CLOCK,
  chapters = [],
  screenShares = [],
  store = null,
  alternative = null,
  onSwitch = undefined,
  hint = null,
  sessions = [],
  sessionId = null,
  onSessionChange = undefined,
  onEnded = undefined,
  onUndecodable = undefined,
  sign,
}) => {
  const mediaRef = useRef(null);
  const frameRef = useRef(null);
  const [signedUrl, setSignedUrl] = useState(null);
  const [failed, setFailed] = useState(false);
  const [waiting, setWaiting] = useState(false);
  const [duration, setDuration] = useState(0);
  const [position, setPosition] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [muted, setMuted] = useState(false);
  const [speed, setSpeed] = useState(1);
  const [fullScreen, setFullScreen] = useState(false);
  // A seek asked for before the recording could take it.
  const pendingRef = useRef(null);
  // Where to carry on from after the link was signed again.
  const resumeRef = useRef(null);
  const lastSignRef = useRef(0);
  const engagedRef = useRef(false);
  const seekCountRef = useRef(0);
  const clockRef = useRef(clock);
  clockRef.current = clock;
  // True from a change of recording until the new one's metadata has loaded:
  // a seek asked for in between is for the new recording, not the old one.
  const loadingRef = useRef(true);
  // Whether this recording's metadata has loaded at least once, how many early
  // attempts have been made, and the timer of the next one.
  const loadedOnceRef = useRef(false);
  const earlyAttemptsRef = useRef(0);
  const retryTimerRef = useRef(null);
  const signedUrlRef = useRef(null);
  signedUrlRef.current = signedUrl;
  const urlRef = useRef(url);
  urlRef.current = url;

  // Asked for once per recording, and again only when the link stops working
  // (onError): a new link reloads the element and loses the place. `sign`
  // must keep its identity across renders for the same reason.
  useEffect(() => {
    let current = true;
    setSignedUrl(null);
    setFailed(false);
    setWaiting(false);
    setDuration(0);
    setPosition(0);
    engagedRef.current = false;
    loadingRef.current = true;
    loadedOnceRef.current = false;
    earlyAttemptsRef.current = 0;
    if (store) store.reset();
    if (!url) return undefined;
    sign(url)
      .then((signed) => {
        if (current) setSignedUrl(signed);
      })
      .catch((error) => {
        logger.error('could not sign the recording link', error);
        if (current) setFailed(true);
      });
    return () => {
      current = false;
      clearTimeout(retryTimerRef.current);
      retryTimerRef.current = null;
    };
  }, [url, sign]);

  // Gives the element a fresh link. A link the same as the one it has would
  // not reload it, so it is told to load again. The answer to a request made
  // before the recording changed, a link or a failure, is not used. A failure
  // to sign ends the attempts at once, as it does for the first link: it means
  // the server would not give a link, which waiting for the file does not fix.
  const resign = useCallback(() => {
    lastSignRef.current = Date.now();
    const asked = url;
    sign(url, { fresh: true })
      .then((signed) => {
        if (asked !== urlRef.current) return;
        if (signed === signedUrlRef.current) mediaRef.current?.load();
        else setSignedUrl(signed);
      })
      .catch((error) => {
        if (asked !== urlRef.current) return;
        logger.error('could not sign the recording link', error);
        setFailed(true);
      });
  }, [url, sign]);

  const publish = useCallback(() => {
    const media = mediaRef.current;
    if (!media || !store) return;
    store.set({
      seconds: toTranscriptSeconds(clockRef.current, media.currentTime),
      playing: !media.paused && !media.ended,
      engaged: engagedRef.current,
      seekCount: seekCountRef.current,
    });
  }, [store]);

  // The clock can be learnt after the recording has loaded (the key frames
  // load on their own); the transcript's position follows it.
  useEffect(() => {
    publish();
  }, [clock, publish]);

  const apply = useCallback(
    ({ seconds, play }) => {
      const media = mediaRef.current;
      if (!media) return;
      engagedRef.current = true;
      seekCountRef.current += 1;
      const end = Number.isFinite(media.duration) ? media.duration : Infinity;
      // eslint-disable-next-line no-param-reassign
      media.currentTime = Math.min(Math.max(0, seconds), end);
      setPosition(media.currentTime);
      if (play) media.play()?.catch((error) => logger.debug('playing was not allowed', error));
      if (play === false && !media.paused) media.pause();
      publish();
    },
    [publish],
  );

  const seek = useCallback(
    (seconds, { play } = {}) => {
      if (!Number.isFinite(Number(seconds))) return;
      const request = { seconds: Number(seconds), play };
      const media = mediaRef.current;
      if (!media || loadingRef.current || media.readyState < 1) {
        pendingRef.current = request;
        return;
      }
      apply(request);
    },
    [apply],
  );

  const toggle = useCallback(() => {
    const media = mediaRef.current;
    if (!media) return;
    engagedRef.current = true;
    if (media.paused || media.ended) {
      media.play()?.catch((error) => logger.debug('playing was not allowed', error));
    } else {
      media.pause();
    }
  }, []);

  const pause = useCallback(() => {
    const media = mediaRef.current;
    if (media && !media.paused) media.pause();
  }, []);

  const nudge = useCallback(
    (delta) => {
      const media = mediaRef.current;
      if (!media) return;
      seek(media.currentTime + delta, {});
    },
    [seek],
  );

  useImperativeHandle(controllerRef, () => ({ seek, toggle, pause, nudge }), [seek, toggle, pause, nudge]);

  const onLoadedMetadata = () => {
    const media = mediaRef.current;
    if (!media) return;
    loadingRef.current = false;
    loadedOnceRef.current = true;
    setWaiting(false);
    setDuration(Number.isFinite(media.duration) ? media.duration : 0);
    media.playbackRate = speed;
    const resume = resumeRef.current;
    resumeRef.current = null;
    const pending = pendingRef.current || resume;
    pendingRef.current = null;
    if (pending) apply(pending);
  };

  // A video that cannot be decoded, with the session's audio recording to
  // play instead: the page is told where the player was -- or where it was
  // asked to go, before the video loaded -- and switches to the audio.
  const fallBackToAudio = (media) => {
    if (kind !== 'video' || alternative !== 'audio' || !onUndecodable) return false;
    if (media?.error?.code !== MEDIA_ERR_DECODE) return false;
    clearTimeout(retryTimerRef.current);
    retryTimerRef.current = null;
    // While a link is loading, the place is the one asked for (a seek made
    // before the video loaded, or where a fresh link was to carry on from).
    const asked = loadingRef.current ? pendingRef.current || resumeRef.current : null;
    let at = null;
    if (asked) at = { seconds: asked.seconds, playing: Boolean(asked.play) };
    else if (loadedOnceRef.current && media) at = { seconds: media.currentTime, playing: playing || !media.paused };
    pendingRef.current = null;
    resumeRef.current = null;
    logger.warn('the video recording could not be decoded; playing the audio recording instead', {
      loaded: loadedOnceRef.current,
      seconds: at ? Math.round(at.seconds) : null,
    });
    setWaiting(false);
    onUndecodable(at);
    return true;
  };

  const onError = () => {
    const media = mediaRef.current;
    if (!url) {
      setFailed(true);
      return;
    }
    if (fallBackToAudio(media)) return;
    // Not loaded yet: the file may not be readable yet, so wait and try again.
    // A file the browser could fetch but not decode will not get better.
    if (!loadedOnceRef.current) {
      const attempt = earlyAttemptsRef.current;
      const undecodable = media?.error?.code === MEDIA_ERR_DECODE;
      if (undecodable || attempt >= EARLY_RETRY_DELAYS_MS.length) {
        setWaiting(false);
        setFailed(true);
        return;
      }
      earlyAttemptsRef.current = attempt + 1;
      setWaiting(true);
      clearTimeout(retryTimerRef.current);
      retryTimerRef.current = setTimeout(() => {
        retryTimerRef.current = null;
        resign();
      }, EARLY_RETRY_DELAYS_MS[attempt]);
      return;
    }
    if (Date.now() - lastSignRef.current < RESIGN_AFTER_MS) {
      setFailed(true);
      return;
    }
    resumeRef.current = media ? { seconds: media.currentTime, play: playing } : null;
    loadingRef.current = true;
    resign();
  };

  const onTimeUpdate = () => {
    const media = mediaRef.current;
    if (!media) return;
    setPosition(media.currentTime);
    publish();
  };

  const onPlayState = () => {
    const media = mediaRef.current;
    setPlaying(Boolean(media && !media.paused && !media.ended));
    publish();
  };

  const onMediaEnded = () => {
    onPlayState();
    if (onEnded) onEnded();
  };

  // Sticky below the application's top navigation, which is sticky itself;
  // measured as it changes (its height settles once its fonts have loaded).
  useEffect(() => {
    const nav = document.getElementById('top-navigation');
    const frame = frameRef.current;
    if (!nav || !frame) return undefined;
    const place = () => frame.style.setProperty('--meeting-player-top', `${nav.offsetHeight}px`);
    place();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(place);
    observer.observe(nav);
    return () => observer.disconnect();
  }, [signedUrl, failed]);

  useEffect(() => {
    const onChange = () => setFullScreen(Boolean(document.fullscreenElement));
    document.addEventListener('fullscreenchange', onChange);
    return () => document.removeEventListener('fullscreenchange', onChange);
  }, []);

  const toggleFullScreen = () => {
    if (document.fullscreenElement) {
      document.exitFullscreen?.();
    } else {
      frameRef.current?.requestFullscreen?.()?.catch((error) => logger.debug('full screen refused', error));
    }
  };

  const changeSpeed = (rate) => {
    setSpeed(rate);
    if (mediaRef.current) mediaRef.current.playbackRate = rate;
  };

  const toggleMute = () => {
    const next = !muted;
    setMuted(next);
    if (mediaRef.current) mediaRef.current.muted = next;
  };

  const markers = useMemo(() => chapterMarkers(chapters, duration, clock), [chapters, duration, clock]);
  const shareMarkers = useMemo(
    () => screenShareMarkers(screenShares, duration, { kind, clock }),
    [screenShares, duration, kind, clock],
  );
  const chapter = chapterAt(markers, position);
  const ready = duration > 0;
  const progress = ready ? Math.min(100, (position / duration) * 100) : 0;
  const label = kind === 'video' ? 'Meeting video recording' : 'Meeting audio recording';

  if (failed) {
    return (
      <div className="meeting-player" data-testid="meeting-player">
        <Box color="text-status-error">The recording could not be loaded.</Box>
      </div>
    );
  }

  const mediaProps = {
    ref: mediaRef,
    src: signedUrl || undefined,
    preload: 'metadata',
    onLoadedMetadata,
    onDurationChange: () => {
      const media = mediaRef.current;
      if (media && Number.isFinite(media.duration)) setDuration(media.duration);
    },
    onTimeUpdate,
    onSeeked: onTimeUpdate,
    onPlay: onPlayState,
    onPause: onPlayState,
    onEnded: onMediaEnded,
    onError,
    'aria-label': label,
  };

  return (
    <section
      className={`meeting-player meeting-player-kind-${kind}`}
      ref={frameRef}
      aria-label={label}
      data-testid="meeting-player"
    >
      {/* The meeting's own words are its captions: the transcript beneath. */}
      {kind === 'video'
        ? React.createElement('video', {
            ...mediaProps,
            className: 'meeting-player-video',
            onClick: toggle,
            playsInline: true,
          })
        : React.createElement('audio', mediaProps)}
      <div className="meeting-player-controls">
        <Button
          variant="icon"
          iconName={playing ? 'pause' : 'play'}
          ariaLabel={playing ? 'Pause' : 'Play'}
          disabled={!signedUrl}
          onClick={toggle}
        />
        <span className="meeting-player-time" data-testid="meeting-player-time">
          {`${formatClock(position)} / ${ready ? formatClock(duration) : '--:--'}`}
        </span>
        <div className="meeting-player-seek">
          <div className="meeting-player-track" aria-hidden="true">
            <div className="meeting-player-progress" style={{ width: `${progress}%` }} />
          </div>
          <input
            type="range"
            className="meeting-player-range"
            min={0}
            max={ready ? duration : 0}
            step={0.1}
            value={Math.min(position, duration || 0)}
            disabled={!ready}
            aria-label="Seek"
            aria-valuetext={`${formatClock(position)} of ${formatClock(duration)}${
              chapter ? `, chapter ${chapter.title}` : ''
            }`}
            onChange={(event) => seek(Number(event.target.value), {})}
          />
          {/* Screen shares first, so a chapter that starts with one is drawn over it. */}
          {shareMarkers.map((marker) => {
            const name = marker.title ? `Screen share: ${marker.title}` : 'Screen share';
            return (
              <button
                type="button"
                key={marker.key}
                className="meeting-player-marker meeting-player-marker-share"
                style={{ left: `${marker.percent}%` }}
                aria-label={`Screen share at ${marker.label}${marker.title ? `: ${marker.title}` : ''}`}
                data-testid="meeting-player-share-marker"
                onClick={() => seek(marker.recordingSeconds, { play: true })}
              >
                <span className="meeting-player-marker-tip" aria-hidden="true">
                  <span className="meeting-player-marker-time">{marker.label}</span> {name}
                </span>
              </button>
            );
          })}
          {markers.map((marker) => (
            <button
              type="button"
              key={marker.key}
              className="meeting-player-marker meeting-player-marker-chapter"
              style={{ left: `${marker.percent}%` }}
              aria-label={`Chapter at ${marker.label}: ${marker.title}`}
              data-testid="meeting-player-marker"
              onClick={() => seek(marker.recordingSeconds, { play: true })}
            >
              <span className="meeting-player-marker-tip" aria-hidden="true">
                <span className="meeting-player-marker-time">{marker.label}</span> Chapter: {marker.title}
              </span>
            </button>
          ))}
        </div>
        <ButtonDropdown
          variant="normal"
          ariaLabel={`Playback speed, ${speed}x`}
          expandToViewport
          items={SPEEDS.map((rate) => ({ id: String(rate), text: `${rate}x`, checked: rate === speed }))}
          onItemClick={({ detail }) => changeSpeed(Number(detail.id))}
        >
          {`${speed}x`}
        </ButtonDropdown>
        <Button
          variant="icon"
          iconName={muted ? 'audio-off' : 'audio-full'}
          ariaLabel={muted ? 'Unmute' : 'Mute'}
          onClick={toggleMute}
        />
        {kind === 'video' && (
          <Button
            variant="icon"
            iconName={fullScreen ? 'exit-full-screen' : 'full-screen'}
            ariaLabel={fullScreen ? 'Exit full screen' : 'Full screen'}
            onClick={toggleFullScreen}
          />
        )}
      </div>
      <SpaceBetween direction="horizontal" size="xs" alignItems="center">
        {sessions.length > 1 && onSessionChange && (
          // One recording per capture session; the transcript holds them all.
          <span data-testid="meeting-player-sessions">
            <SegmentedControl
              label="Capture session to play"
              selectedId={sessionId}
              onChange={({ detail }) => onSessionChange(detail.selectedId)}
              options={sessions.map((session) => ({ id: session.id, text: session.label }))}
            />
          </span>
        )}
        {alternative && onSwitch && (
          <SegmentedControl
            label="Recording to play"
            selectedId={kind}
            onChange={({ detail }) => onSwitch(detail.selectedId)}
            options={[
              { id: 'video', text: 'Video' },
              { id: 'audio', text: 'Audio only' },
            ]}
          />
        )}
        {(!signedUrl || waiting) && <Spinner />}
        {waiting && (
          <Box variant="small" color="text-body-secondary">
            <span role="status" data-testid="meeting-player-waiting">
              Waiting for the recording to become available
            </span>
          </Box>
        )}
        {(markers.length > 0 || shareMarkers.length > 0) && (
          // What the marks on the seek bar are, and how many of each.
          <span className="meeting-player-legend" data-testid="meeting-player-legend">
            {markers.length > 0 && (
              <span className="meeting-player-legend-item">
                <span className="meeting-player-legend-swatch meeting-player-legend-chapter" aria-hidden="true" />
                {`${markers.length} ${markers.length === 1 ? 'chapter' : 'chapters'}`}
              </span>
            )}
            {shareMarkers.length > 0 && (
              <span className="meeting-player-legend-item">
                <span className="meeting-player-legend-swatch meeting-player-legend-share" aria-hidden="true" />
                {`${shareMarkers.length} ${shareMarkers.length === 1 ? 'screen share' : 'screen shares'}`}
              </span>
            )}
          </span>
        )}
        {chapter && (
          <Box variant="small" color="text-body-secondary">
            <span data-testid="meeting-player-chapter">{`Chapter: ${chapter.title}`}</span>
          </Box>
        )}
      </SpaceBetween>
      {hint && (
        <Box variant="small" color="text-body-secondary">
          <span data-testid="meeting-player-hint">{hint}</span>
        </Box>
      )}
    </section>
  );
};

MeetingPlayer.propTypes = {
  // eslint-disable-next-line react/forbid-prop-types
  controllerRef: PropTypes.object,
  kind: PropTypes.oneOf(['audio', 'video']).isRequired,
  url: PropTypes.string.isRequired,
  clock: PropTypes.shape({
    anchors: PropTypes.arrayOf(PropTypes.shape({ transcript: PropTypes.number, recording: PropTypes.number })),
  }),
  chapters: PropTypes.arrayOf(
    PropTypes.shape({ seconds: PropTypes.number, label: PropTypes.string, title: PropTypes.string }),
  ),
  /** The key frames of the shared screen the Screen share tab shows: FrameId, Timestamp, VideoOffset, Title. */
  screenShares: PropTypes.arrayOf(
    PropTypes.shape({
      FrameId: PropTypes.string,
      Timestamp: PropTypes.number,
      VideoOffset: PropTypes.number,
      Title: PropTypes.string,
    }),
  ),
  // eslint-disable-next-line react/forbid-prop-types
  store: PropTypes.object,
  alternative: PropTypes.oneOf(['audio', 'video', null]),
  // Why this recording is the one playing, when that is not the obvious one.
  hint: PropTypes.string,
  onSwitch: PropTypes.func,
  /** The meeting's capture sessions that have a recording: { id, label }, in order. */
  sessions: PropTypes.arrayOf(PropTypes.shape({ id: PropTypes.string, label: PropTypes.string })),
  sessionId: PropTypes.string,
  onSessionChange: PropTypes.func,
  /** The recording has played to its end. */
  onEnded: PropTypes.func,
  /**
   * The video could not be decoded and `alternative` is 'audio': called with
   * where the player was, { seconds (in this recording), playing }, or null
   * when it had not loaded and had not been asked to go anywhere.
   */
  onUndecodable: PropTypes.func,
  // Gives a playable link for `url`: sign(url, { fresh }) -> Promise<string>.
  sign: PropTypes.func.isRequired,
};

export default MeetingPlayer;
