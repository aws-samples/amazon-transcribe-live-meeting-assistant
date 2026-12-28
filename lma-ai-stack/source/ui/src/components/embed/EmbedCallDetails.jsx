/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 *
 * EmbedCallDetails - Embeddable call details with selectable sub-panels.
 * Renders only the requested panels (transcript, summary, chat) for a given callId.
 *
 * Query params:
 *   callId  - The meeting/call ID to load
 *   show    - Comma-separated panels: transcript, summary, chat
 *   layout  - Layout: vertical, horizontal, grid
 *
 * When show includes all panels or component=call-details, renders the full CallPanel.
 * When show is a subset (e.g., just 'chat'), renders only that specific panel.
 */
import { ConsoleLogger } from 'aws-amplify/utils';
import React, { useEffect, useState, useRef, useCallback } from 'react';
import PropTypes from 'prop-types';
import ReactMarkdown from 'react-markdown';
import {
  Badge,
  Box,
  ColumnLayout,
  Container,
  Grid,
  Header,
  Popover,
  SpaceBetween,
  Spinner,
  StatusIndicator,
  Alert,
  TextContent,
  Toggle,
  Link,
} from '@cloudscape-design/components';
import { generateClient } from '../../api/client-shim';

import markdownRehypePlugins from '../common/markdown-plugins';
import useSettingsContext from '../../contexts/settings';
import { CallsContext } from '../../contexts/calls';
import useCallsGraphQlApi from '../../hooks/use-calls-graphql-api';
import useChatKeyframeLinks from '../../hooks/use-chat-keyframe-links';
import useStrandsChatBridge from '../../hooks/use-strands-chat-bridge';
import SummaryMarkdown from '../summary-markdown/SummaryMarkdown';
import mapCallsAttributes, {
  adoptMeetingCopy,
  agendaChanged,
  preparationChanged,
  switchesChanged,
} from '../common/map-call-attributes';
import { IN_PROGRESS_STATUS } from '../common/get-recording-status';
import { CallPanel } from '../call-panel/CallPanel';
import { getMarkdownSummary } from '../common/summary';
import { SUMMARY_IN_PROGRESS_TEXT, parseSummaryState, summaryStatusText } from '../common/summary-state';
import { COMPREHEND_PII_TYPES, LANGUAGE_CODES } from '../common/constants';
import { parseSpeakerIdentities, resolveSpeakerName, speakerGroups } from '../common/speaker-identities';
import { SentimentIcon } from '../sentiment-icon/SentimentIcon';
import { getWeightedSentimentLabel } from '../common/sentiment';
import onCreateCall from '../../graphql/queries/onCreateCall';
import onUpdateCall from '../../graphql/queries/onUpdateCall';
import { isChatChannel } from '../common/channels';
import ChatSegment from '../chat-segment/ChatSegment';
import runtimeEnv from '../../runtime-env';

const gqlClient = generateClient();
const logger = new ConsoleLogger('EmbedCallDetails');

const PAUSE_TO_MERGE_IN_SECONDS = 1;
const piiTypesSplitRegEx = new RegExp(`\\[(${COMPREHEND_PII_TYPES.join('|')})\\]`);

/**
 * Standalone summary panel - renders just the meeting summary.
 */
const EmbedSummaryPanel = ({ item }) => {
  // A meeting whose summary is on its way, or failed, says so rather than
  // "Not available", in the meeting page's words. The panel updates from the
  // same subscription the page does, so the summary replaces this when it lands.
  const status = item.callSummaryText ? null : summaryStatusText(parseSummaryState(item.callSummaryState));
  return (
    <Container header={<Header variant="h4">Meeting Summary</Header>}>
      {status === SUMMARY_IN_PROGRESS_TEXT && <StatusIndicator type="loading">{status}</StatusIndicator>}
      {status && status !== SUMMARY_IN_PROGRESS_TEXT && <Box color="text-body-secondary">{status}</Box>}
      {!status && (
        <TextContent color="gray">
          <SummaryMarkdown callId={item.callId}>{getMarkdownSummary(item.callSummaryText)}</SummaryMarkdown>
        </TextContent>
      )}
    </Container>
  );
};

EmbedSummaryPanel.propTypes = {
  // eslint-disable-next-line react/forbid-prop-types
  item: PropTypes.object.isRequired,
};

/**
 * Standalone chat panel - renders just the Meeting Assist Bot iframe.
 */
const EmbedChatPanel = ({ item }) => {
  // The chat frame asks its host page to run every request (answers, streamed
  // tokens, buttons, user context, frames of the shared screen); these are the
  // same two hooks the meeting page's CallPanel answers it with.
  useStrandsChatBridge(item.callId);
  useChatKeyframeLinks(item.callId);
  // Note: encodeURIComponent is required because callId may contain characters like '+'
  // which URLSearchParams.get() would otherwise decode as a space.
  const iframeSrc = `${import.meta.env.BASE_URL}strands-chat.html?callId=${encodeURIComponent(item.callId)}`;

  if (runtimeEnv.VITE_ENABLE_AGENT_ASSIST !== 'true') {
    return (
      <Container header={<Header variant="h4">Meeting Assist Bot</Header>}>
        <Box textAlign="center" padding="l" color="text-body-secondary">
          Agent Assist is not enabled in this deployment.
        </Box>
      </Container>
    );
  }

  return (
    <Container
      disableContentPaddings
      header={
        <Header
          variant="h4"
          info={
            <Link variant="info" target="_blank" href="https://amazon.com/live-meeting-assistant">
              Info
            </Link>
          }
        >
          Meeting Assist Bot
        </Header>
      }
    >
      <div className="embed-chat-panel">
        {/* Same sandbox rationale as the meeting page's frame; see the comment in MeetingAssistantPanel.jsx. */}
        <iframe
          style={{ border: '0px', height: '60vh', margin: '0' }}
          title="Meeting Assist"
          src={iframeSrc}
          sandbox="allow-scripts allow-same-origin"
          width="100%"
        />
      </div>
    </Container>
  );
};

EmbedChatPanel.propTypes = {
  // eslint-disable-next-line react/forbid-prop-types
  item: PropTypes.object.isRequired,
};

/* eslint-disable react/prop-types */

const getTimestampFromSeconds = (secs) => {
  if (!secs || Number.isNaN(secs)) {
    return '00:00.0';
  }
  // Include hours past an hour (substr(14,7) alone drops the hour, so a 1h48m
  // segment would render as "48:00.0").
  const iso = new Date(secs * 1000).toISOString();
  if (secs >= 3600) {
    return `${Math.floor(secs / 3600)}:${iso.substr(14, 5)}`; // H:MM:SS
  }
  return iso.substr(14, 7); // MM:SS.s
};

const getSentimentImage = (segment, enableSentimentAnalysis) => {
  const { sentiment, sentimentScore, sentimentWeighted } = segment;
  if (!sentiment || !enableSentimentAnalysis) {
    return <div className="sentiment-image" />;
  }
  const weightedSentimentLabel = getWeightedSentimentLabel(sentimentWeighted);
  return (
    <Popover
      dismissAriaLabel="Close"
      header="Sentiment"
      size="medium"
      triggerType="custom"
      content={
        <SpaceBetween size="s">
          <div>
            <Box margin={{ bottom: 'xxxs' }} color="text-label">
              Sentiment
            </Box>
            <div>{sentiment}</div>
          </div>
          <div>
            <Box margin={{ bottom: 'xxxs' }} color="text-label">
              Sentiment Scores
            </Box>
            <div>{JSON.stringify(sentimentScore)}</div>
          </div>
          <div>
            <Box margin={{ bottom: 'xxxs' }} color="text-label">
              Weighted Sentiment
            </Box>
            <div>{sentimentWeighted}</div>
          </div>
        </SpaceBetween>
      }
    >
      <div className="sentiment-image-popover">
        <SentimentIcon sentiment={weightedSentimentLabel} />
      </div>
    </Popover>
  );
};

const TranscriptContent = ({ segment, translateCache }) => {
  const { transcript, segmentId, channel, targetLanguage, translateOn } = segment;
  const k = segmentId.concat('-', targetLanguage);

  // prettier-ignore
  const currTranslated = translateOn
    && targetLanguage !== ''
    && translateCache[k] !== undefined
    && translateCache[k].translated !== undefined
    ? translateCache[k].translated
    : '';

  const result = currTranslated !== undefined ? currTranslated : '';
  const transcriptPiiSplit = transcript.split(piiTypesSplitRegEx);

  const transcriptComponents = transcriptPiiSplit.map((t, i) => {
    if (COMPREHEND_PII_TYPES.includes(t)) {
      // eslint-disable-next-line react/no-array-index-key
      return <Badge key={`${segmentId}-pii-${i}`} color="red">{`${t}`}</Badge>;
    }

    let className = '';
    const text = t;
    const translatedText = result;

    switch (channel) {
      case 'AGENT_ASSISTANT':
      case 'MEETING_ASSISTANT':
        className = 'transcript-segment-agent-assist';
        break;
      case 'LOCAL':
      case 'REMOTE':
        break;
      default:
        break;
    }

    return (
      // eslint-disable-next-line react/no-array-index-key
      <TextContent key={`${segmentId}-text-${i}`} color="red" className={className}>
        <ReactMarkdown rehypePlugins={markdownRehypePlugins}>{text.trim()}</ReactMarkdown>
        {/* react-markdown 9 and later take no className: wrapped, so the translation keeps its colour. */}
        <div className="translated-text">
          <ReactMarkdown rehypePlugins={markdownRehypePlugins}>{translatedText.trim()}</ReactMarkdown>
        </div>
      </TextContent>
    );
  });

  return (
    <SpaceBetween direction="horizontal" size="xxs">
      {transcriptComponents}
    </SpaceBetween>
  );
};

const TranscriptSegment = ({ segment, translateCache, enableSentimentAnalysis }) => {
  const { channel } = segment;

  // A message typed in the meeting chat, shown as on the meeting page.
  if (isChatChannel(channel)) {
    const k = `${segment.segmentId}-${segment.targetLanguage}`;
    const translation = segment.translateOn && segment.targetLanguage ? translateCache[k]?.translated ?? '' : '';
    return (
      <Grid className="transcript-segment" disableGutters gridDefinition={[{ colspan: 1 }, { colspan: 10 }]}>
        <div className="sentiment-image" />
        <ChatSegment segment={segment} time={getTimestampFromSeconds(segment.startTime)} translation={translation} />
      </Grid>
    );
  }

  let displayChannel = `${segment.channel}`;
  let channelClass = '';

  if (channel === 'LOCAL' || channel === 'REMOTE') {
    displayChannel = `${segment.speaker}`.trim();
  } else if (channel === 'AGENT_ASSISTANT' || channel === 'MEETING_ASSISTANT') {
    displayChannel = 'MEETING_ASSISTANT';
    channelClass = 'transcript-segment-agent-assist';
  }

  return (
    <Grid className="transcript-segment" disableGutters gridDefinition={[{ colspan: 1 }, { colspan: 10 }]}>
      {getSentimentImage(segment, enableSentimentAnalysis)}
      <SpaceBetween direction="vertical" size="xxs" className={channelClass}>
        <SpaceBetween direction="horizontal" size="xs">
          <TextContent>
            <strong>{displayChannel}</strong>
          </TextContent>
          <TextContent>
            {`${getTimestampFromSeconds(segment.startTime)} - ${getTimestampFromSeconds(segment.endTime)}`}
          </TextContent>
        </SpaceBetween>
        <TranscriptContent segment={segment} translateCache={translateCache} />
      </SpaceBetween>
    </Grid>
  );
};

const shouldAppendToPreviousSegment = ({ previous, current }) =>
  // prettier-ignore
  previous.speaker === current.speaker
  && previous.channel === current.channel
  // Each chat message is its own row.
  && !isChatChannel(current.channel)
  && current.startTime - previous.endTime < PAUSE_TO_MERGE_IN_SECONDS;

const appendToPreviousSegment = ({ previous, current }) => {
  /* eslint-disable no-param-reassign */
  previous.transcript += ` ${current.transcript}`;
  previous.endTime = current.endTime;
  previous.isPartial = current.isPartial;
};

/**
 * Standalone transcript panel - renders just the meeting transcript.
 */
const EmbedTranscriptPanel = ({ item, callTranscriptPerCallId }) => {
  const { settings } = useSettingsContext();
  const enableSentimentAnalysis = settings?.IsSentimentAnalysisEnabled === 'true';

  const bottomRef = useRef();
  const containerRef = useRef();
  const [autoScroll, setAutoScroll] = useState(item.recordingStatusLabel === IN_PROGRESS_STATUS);
  const [translateOn, setTranslateOn] = useState(false);
  const [targetLanguage, setTargetLanguage] = useState(localStorage.getItem('targetLanguage') || '');
  const translateCache = {};
  const [userHasScrolled, setUserHasScrolled] = useState(false);

  // Every channel the meeting has; which are shown is decided below.
  const { callId } = item;
  const transcriptsForThisCallId = callTranscriptPerCallId[callId] || {};
  const transcriptChannels = Object.keys(transcriptsForThisCallId);
  const speakerIdentities = parseSpeakerIdentities(item.speakerIdentities);

  const handleLanguageSelect = (event) => {
    setTargetLanguage(event.target.value);
    localStorage.setItem('targetLanguage', event.target.value);
  };

  const getTurnByTurnSegments = useCallback(() => {
    const allSegments = transcriptChannels
      .map((c) => {
        const { segments: segs } = transcriptsForThisCallId[c];
        return segs;
      })
      .reduce((p, c) => [...p, ...c].sort((a, b) => a.endTime - b.endTime), []);
    // One person or several per platform name, over the whole transcript, as the
    // meeting page decides it.
    const groups = speakerGroups(allSegments, speakerIdentities);
    const segments = allSegments
      .reduce((accumulator, current) => {
        if (
          // prettier-ignore
          !accumulator.length
          || !shouldAppendToPreviousSegment({ previous: accumulator[accumulator.length - 1], current })
          || translateOn
        ) {
          accumulator.push({ ...current });
        } else {
          appendToPreviousSegment({ previous: accumulator[accumulator.length - 1], current });
        }
        return accumulator;
      }, [])
      .map((c) => {
        const t = { ...c };
        t.targetLanguage = targetLanguage;
        t.translateOn = translateOn;
        // Resolve through the meeting's speaker identity map so an embedded
        // transcript shows the same names as the full UI. This also fixes the
        // placeholder substitution for a diarized meeting: matching the whole
        // speaker string never fired once a voice id was appended, and assigning
        // the bare name would have dropped the id that keeps two voices on one
        // channel apart.
        // A chat message stays under the sender the meeting's chat gave.
        if (isChatChannel(t.channel)) return t;
        t.speaker = resolveSpeakerName(
          t,
          speakerIdentities,
          t.channel === 'REMOTE' ? item.remoteParticipantName : undefined,
          groups,
        );
        return t;
      })
      .filter((s) => s?.segmentId && s?.createdAt && s.channel !== 'CHAT_ASSISTANT')
      .map((s) => (
        <TranscriptSegment
          key={`${s.segmentId}-${s.createdAt}`}
          segment={s}
          translateCache={translateCache}
          enableSentimentAnalysis={enableSentimentAnalysis}
        />
      ));

    segments.push(<div key="bottom" ref={bottomRef} />);
    return segments;
  }, [callTranscriptPerCallId, targetLanguage, translateOn, translateCache]);

  const handleScroll = (e) => {
    const container = e.target;
    const threshold = 50;
    const isAtBottom = container.scrollHeight - container.scrollTop - container.clientHeight < threshold;
    if (!isAtBottom && autoScroll) {
      setUserHasScrolled(true);
    } else if (isAtBottom) {
      setUserHasScrolled(false);
    }
  };

  const scrollToBottom = useCallback(() => {
    if (containerRef.current) {
      containerRef.current.scrollTo({ top: containerRef.current.scrollHeight, behavior: 'smooth' });
    }
  }, []);

  useEffect(() => {
    if (item.recordingStatusLabel === IN_PROGRESS_STATUS && autoScroll && !userHasScrolled && containerRef.current) {
      scrollToBottom();
    }
  }, [callTranscriptPerCallId, autoScroll, userHasScrolled, item.recordingStatusLabel]);

  const languageChoices = () => {
    if (translateOn) {
      return (
        <div>
          <select value={targetLanguage} onChange={handleLanguageSelect}>
            {LANGUAGE_CODES.map(({ value, label }) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </div>
      );
    }
    return null;
  };

  return (
    <Container
      fitHeight="true"
      disableContentPaddings
      header={
        <Header
          variant="h4"
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Toggle
                onChange={({ detail }) => setAutoScroll(detail.checked)}
                checked={autoScroll}
                disabled={item.recordingStatusLabel !== IN_PROGRESS_STATUS}
              />
              <span>Auto Scroll</span>
              <Toggle onChange={({ detail }) => setTranslateOn(detail.checked)} checked={translateOn} />
              <span>Enable Translation</span>
              {languageChoices()}
            </SpaceBetween>
          }
        >
          Meeting Transcript
        </Header>
      }
    >
      <div
        ref={containerRef}
        onScroll={handleScroll}
        style={{
          overflowY: 'auto',
          height: '68vh',
          maxHeight: '68vh',
          paddingLeft: '10px',
          paddingTop: '5px',
          paddingRight: '10px',
        }}
      >
        <ColumnLayout borders="horizontal" columns={1}>
          {getTurnByTurnSegments()}
        </ColumnLayout>
      </div>
    </Container>
  );
};

EmbedTranscriptPanel.propTypes = {
  // eslint-disable-next-line react/forbid-prop-types
  item: PropTypes.object.isRequired,
  // eslint-disable-next-line react/forbid-prop-types
  callTranscriptPerCallId: PropTypes.object.isRequired,
};

/* eslint-enable react/prop-types */

/**
 * Standalone wrapper that provides CallsContext and renders
 * either the full CallPanel or individual sub-panels based on 'show'.
 */
const EmbedCallDetails = ({ params, sendToParent }) => {
  const { callId, show, layout } = params;

  const [call, setCall] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [waitingForMeeting, setWaitingForMeeting] = useState(false);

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
  const showTranscript = show.includes('transcript');
  const showSummary = show.includes('summary');
  const showChat = show.includes('chat');
  const showAll = showTranscript && showSummary && showChat;

  /**
   * Load the call details for our callId. Returns true if found, false if not
   * yet created. When `notifyParent` is true, a LMA_CALL_LOADED postMessage is
   * sent on successful load.
   */
  const loadCall = useCallback(
    async ({ notifyParent = false } = {}) => {
      if (!callId) return false;
      try {
        const response = await getCallDetailsFromCallIds([callId]);
        logger.debug('Call detail response:', response);

        const validResponses = (response || []).filter((r) => r && r.CallId);
        if (!validResponses.length) {
          return false;
        }

        const callsMap = mapCallsAttributes(validResponses);
        const callDetails = callsMap[0];

        if (!callDetails) {
          return false;
        }

        setCall(callDetails);
        setError(null);
        setWaitingForMeeting(false);

        if (!callTranscriptPerCallId[callId]) {
          await sendGetTranscriptSegmentsRequest(callId);
        }
        if (callDetails?.recordingStatusLabel === IN_PROGRESS_STATUS) {
          setLiveTranscriptCallId(callId);
        }

        if (notifyParent) {
          sendToParent({
            type: 'LMA_CALL_LOADED',
            callId,
            status: callDetails.recordingStatusLabel,
          });
        }
        return true;
      } catch (err) {
        logger.error('Error fetching call details:', err);
        throw err;
      }
    },
    [callId],
  );

  // Initial fetch on mount / callId change.
  // If the meeting isn't found yet (e.g. the parent UI just started the
  // stream and this iframe raced the backend's onCreateCall event), we do
  // NOT hard-error. We enter a "waiting for meeting" state and let the
  // onCreateCall / onUpdateCall realtime subscriptions below auto-load it
  // once it appears.
  useEffect(() => {
    if (!callId) {
      setError('No callId provided. Use ?callId=<meeting-id> to specify a meeting.');
      setLoading(false);
      return () => {};
    }

    let cancelled = false;
    const run = async () => {
      try {
        setLoading(true);
        setError(null);
        const found = await loadCall({ notifyParent: true });
        if (cancelled) return;
        if (!found) {
          setWaitingForMeeting(true);
        }
      } catch (err) {
        if (cancelled) return;
        const msg = (err?.message || err?.errors?.[0]?.message || '').toLowerCase();
        const isNotFound =
          msg.includes('not found') ||
          msg.includes('no call') ||
          msg.includes('does not exist') ||
          msg.includes('null') ||
          msg.includes('unauthorized');
        if (isNotFound) {
          setWaitingForMeeting(true);
        } else {
          setError('Failed to load meeting details. Please check the callId and try again.');
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    run();

    return () => {
      cancelled = true;
      setLiveTranscriptCallId(null);
    };
  }, [callId]);

  // Watch the shared calls list (populated by onCreateCall / onUpdateCall
  // subscriptions inside useCallsGraphQlApi) for our callId. If we were
  // waiting for the meeting and it just appeared, auto-load it.
  useEffect(() => {
    if (!callId || !calls?.length) return;

    const matching = calls.find((c) => c.CallId === callId);
    if (!matching) return;

    if (waitingForMeeting && !call) {
      logger.info('Meeting appeared via realtime subscription, auto-loading:', callId);
      loadCall({ notifyParent: true }).catch((err) => {
        logger.error('Auto-load on subscription event failed:', err);
      });
      return;
    }

    // Refresh in-place when the call is updated (status transitions etc).
    if (call) {
      const callsMap = mapCallsAttributes([matching]);
      const callDetails = callsMap[0];
      // See the note in CallDetails.js: a speaker rename does not move
      // UpdatedAt, so the embedded transcript needs the same second test to
      // re-label without a reload -- and the same undefined guard, since this
      // view runs its own meeting-list load.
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
          setLiveTranscriptCallId(callId);
        }
      }
    }
  }, [calls, callId, waitingForMeeting, call]);

  // Dedicated realtime subscriptions scoped to THIS embed instance.
  // Even though useCallsGraphQlApi already subscribes, it only reacts when
  // the event falls into its currently-loaded "period" window. For robustness
  // in the embed (which is often loaded in parallel with a meeting start),
  // we also listen directly and auto-load whenever our specific callId
  // appears or is updated.
  useEffect(() => {
    if (!callId) return () => {};

    const createSub = gqlClient.graphql({ query: onCreateCall }).subscribe({
      next: (message) => {
        const createdId = message?.data?.onCreateCall?.CallId;
        if (createdId && createdId === callId) {
          logger.info('onCreateCall matched our callId, auto-loading:', callId);
          loadCall({ notifyParent: true }).catch((err) => {
            logger.error('Auto-load on onCreateCall failed:', err);
          });
        }
      },
      error: (err) => logger.error('Embed onCreateCall subscription error:', err),
    });

    const updateSub = gqlClient.graphql({ query: onUpdateCall }).subscribe({
      next: (message) => {
        const updatedId = message?.data?.onUpdateCall?.CallId;
        if (updatedId && updatedId === callId) {
          // On any update for our callId, ensure we have the call loaded.
          // If we're still waiting (e.g. onCreateCall was missed), load now;
          // otherwise the calls-list effect above will pick up the refresh.
          if (!call) {
            logger.info('onUpdateCall for our callId while not loaded, loading:', callId);
            loadCall({ notifyParent: true }).catch((err) => {
              logger.error('Auto-load on onUpdateCall failed:', err);
            });
          }
        }
      },
      error: (err) => logger.error('Embed onUpdateCall subscription error:', err),
    });

    return () => {
      try {
        createSub.unsubscribe();
      } catch (e) {
        /* ignore */
      }
      try {
        updateSub.unsubscribe();
      } catch (e) {
        /* ignore */
      }
    };
  }, [callId, call]);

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
        <Box margin={{ top: 's' }}>Loading meeting details...</Box>
      </Box>
    );
  }

  if (error) {
    return (
      <Box padding="l">
        <Alert type="error" header="Error Loading Meeting">
          {error}
        </Alert>
      </Box>
    );
  }

  // No call yet: either actively waiting for the meeting to be created
  // (auto-refresh via realtime subscription), or genuinely not found.
  if (!call) {
    if (waitingForMeeting) {
      return (
        <Box textAlign="center" padding="xxl">
          <Spinner size="large" />
          <Box margin={{ top: 's' }} fontSize="heading-s">
            Waiting for meeting to start...
          </Box>
          <Box margin={{ top: 'xs' }} color="text-body-secondary">
            This view will load automatically as soon as the meeting
            <br />
            <code>{callId}</code>
            <br />
            is created.
          </Box>
        </Box>
      );
    }
    return (
      <Box padding="l">
        <Alert type="warning">Meeting not found</Alert>
      </Box>
    );
  }

  // If showing all panels, render the full CallPanel
  if (showAll) {
    return (
      <CallsContext.Provider value={callsContextValue}>
        <div className={`embed-layout-${layout}`}>
          <CallPanel
            item={call}
            setToolsOpen={setToolsOpen}
            callTranscriptPerCallId={callTranscriptPerCallId}
            getCallDetailsFromCallIds={getCallDetailsFromCallIds}
            // The embed asked for the chat, so its panel starts open.
            assistantDefaultOpen
            // An embed has no drawers, so the meeting's notifications show above the tabs.
            notificationsInline
          />
        </div>
      </CallsContext.Provider>
    );
  }

  // Otherwise, render only the requested individual panels
  return (
    <CallsContext.Provider value={callsContextValue}>
      <div className={`embed-layout-${layout}`}>
        {showSummary && (
          <div className="embed-panel">
            <EmbedSummaryPanel item={call} />
          </div>
        )}

        {showTranscript && (
          <div className="embed-panel">
            <EmbedTranscriptPanel item={call} callTranscriptPerCallId={callTranscriptPerCallId} />
          </div>
        )}

        {showChat && (
          <div className="embed-panel">
            <EmbedChatPanel item={call} />
          </div>
        )}
      </div>
    </CallsContext.Provider>
  );
};

EmbedCallDetails.propTypes = {
  params: PropTypes.shape({
    callId: PropTypes.string,
    show: PropTypes.arrayOf(PropTypes.string),
    layout: PropTypes.string,
  }).isRequired,
  sendToParent: PropTypes.func.isRequired,
};

export { EmbedChatPanel, EmbedTranscriptPanel };
export default EmbedCallDetails;
