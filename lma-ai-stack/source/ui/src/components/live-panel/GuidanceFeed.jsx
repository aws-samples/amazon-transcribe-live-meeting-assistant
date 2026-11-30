/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The Live panel's guidance feed: the meeting's guidance, fact checks, lookups
 * and digests, and the notes AI assistants push over MCP (notification
 * category `guidance`; see notification-views.js), as compact cards, the ones
 * that need attention first and then newest first (guidance-feed.js).
 *
 * Each card has the actions guidance cards have on the meeting page: Ask the
 * assistant and Add to whiteboard (where the page offers them), the
 * notification's own buttons (Mark covered, Copy question, Copy), and Dismiss.
 * Dismissing changes only the signed-in user's view, as it did in the drawer.
 *
 * The feed folds to its heading, which still counts what arrived since it was
 * folded. Its menu asks for a digest of the meeting so far, shows dismissed
 * cards, and goes to the meeting's Live guidance setting. With no card to show
 * it says where live guidance is (off, waiting for enough of the meeting, or
 * listening and when it last read the meeting), and a meeting without a
 * playbook gets a one-line, dismissible hint to choose one. The cards live
 * guidance's final pass raised once the meeting ended are shown first, under
 * "After the meeting", and the others then under "During the meeting".
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import PropTypes from 'prop-types';
import ReactMarkdown from 'react-markdown';
import { ConsoleLogger } from 'aws-amplify/utils';
import { Box, Button, ButtonDropdown, Icon, StatusIndicator } from '@cloudscape-design/components';

import { notificationActions } from '../meeting-notifications/notification-actions';
import { GUIDANCE_QUESTION, markdownComponents } from '../meeting-notifications/MeetingNotificationsPanel';
import {
  ADD_TO_WHITEBOARD,
  ASK_ASSISTANT,
  guidanceText,
  requestMeetingAction,
  useMeetingActionAvailable,
} from '../common/meeting-actions';
import { FROM_GUIDANCE } from '../meeting-whiteboards/pin-to-whiteboard';
import { DIGEST_FAILED_MESSAGE } from '../call-panel/LiveGuidancePanel';
import { GUIDANCE_CATEGORY } from '../meeting-notifications/notification-views';
import {
  AFTER_MEETING_LABEL,
  DURING_MEETING_LABEL,
  ago,
  byPhase,
  factCheckHeadline,
  isAfterMeeting,
  isLongBody,
  kindLabel,
  severityClass,
  stableOrder,
} from './guidance-feed';

const logger = new ConsoleLogger('GuidanceFeed');

/** How long a card that arrived while the page was open is marked New. */
export const NEW_FOR_MS = 2 * 60 * 1000;

const SEVERITY_ICONS = {
  urgent: 'status-negative',
  warning: 'status-warning',
  suggestion: 'status-info',
  info: 'status-info',
};

const SEVERITY_WORDS = { urgent: 'Urgent', warning: 'Warning', suggestion: 'Suggestion', info: 'Info' };

export const GuidanceCard = ({ notification, dismissed = false, isNew = false, now, onDismiss, onRestore, client }) => {
  const [status, setStatus] = useState(null);
  const [expanded, setExpanded] = useState(false);
  const level = severityClass(notification.Severity);
  const title = notification.Title || 'Guidance for this meeting';
  // A fact check is headed by its correction; its quote and sources are the details.
  const factCheck = factCheckHeadline(notification);
  const actions = notificationActions(notification);
  const canAsk = useMeetingActionAvailable(notification.CallId, ASK_ASSISTANT);
  const canPin = useMeetingActionAvailable(notification.CallId, ADD_TO_WHITEBOARD);
  const long = Boolean(factCheck) || isLongBody(notification.Body);
  const ask = () =>
    requestMeetingAction(notification.CallId, ASK_ASSISTANT, {
      label: `Guidance: ${title}`,
      text: guidanceText(notification),
      question: GUIDANCE_QUESTION,
    });
  const pin = () =>
    requestMeetingAction(notification.CallId, ADD_TO_WHITEBOARD, {
      title,
      text: notification.Body || title,
      panelTitle: FROM_GUIDANCE,
    });
  const run = async (action) => {
    setStatus(null);
    try {
      if (action.kind === 'copy') {
        await navigator.clipboard.writeText(action.text);
        setStatus({ type: 'success', text: 'Copied' });
      } else {
        await action.run(client());
        setStatus({ type: 'success', text: 'Done' });
      }
    } catch (err) {
      logger.error('guidance action failed', err);
      setStatus({ type: 'error', text: action.kind === 'copy' ? 'Could not copy' : 'Could not do that' });
    }
  };
  const fromMcp = notification.Source === 'mcp';
  const updated = (notification.Revision || 1) > 1;
  return (
    <li
      className={`live-card live-card-${level}${dismissed ? ' live-card-dismissed' : ''}${
        isNew ? ' live-card-new' : ''
      }`}
      data-testid="live-guidance-card"
      data-notification-id={notification.NotificationId}
      data-severity={notification.Severity}
      data-after-meeting={isAfterMeeting(notification) ? 'true' : undefined}
    >
      <div className="live-card-head">
        <span className="live-card-kind">
          <Icon name={SEVERITY_ICONS[level]} size="small" ariaLabel={SEVERITY_WORDS[level]} />
          <span>
            {kindLabel(notification)}
            {factCheck?.verdict ? ` · ${factCheck.verdict}` : ''}
          </span>
        </span>
        <span className="live-card-time" title={new Date(notification.CreatedAt || 0).toLocaleString()}>
          {isNew && <span className="live-card-new-pill">New</span>}
          {ago(notification.UpdatedAt || notification.CreatedAt, now)}
          {updated ? ' · updated' : ''}
        </span>
        {dismissed ? (
          <Button variant="inline-link" onClick={() => onRestore(notification.NotificationId)}>
            Restore
          </Button>
        ) : (
          <Button
            variant="inline-icon"
            iconName="close"
            ariaLabel={`Dismiss ${title}`}
            onClick={() => onDismiss(notification.NotificationId)}
          />
        )}
      </div>
      <div className="live-card-title" role="heading" aria-level={4} title={factCheck ? title : undefined}>
        {factCheck ? factCheck.headline : title}
      </div>
      {notification.Body && (!factCheck || expanded) && (
        <div className={`live-card-body${long && !expanded ? ' live-card-body-clamped' : ''}`}>
          <ReactMarkdown disallowedElements={['img']} unwrapDisallowed components={markdownComponents}>
            {notification.Body}
          </ReactMarkdown>
        </div>
      )}
      <div className="live-card-actions">
        {long && (
          <Button variant="inline-link" onClick={() => setExpanded((open) => !open)}>
            {expanded ? 'Show less' : 'Show more'}
          </Button>
        )}
        {canAsk && (
          <Button variant="inline-link" iconName="contact" ariaLabel="Ask the assistant" onClick={ask}>
            Ask
          </Button>
        )}
        {canPin && (
          <Button variant="inline-link" iconName="add-plus" ariaLabel="Add to whiteboard" onClick={pin}>
            Whiteboard
          </Button>
        )}
        {actions.map((action) => (
          <Button key={`${action.kind}:${action.label}`} variant="inline-link" onClick={() => run(action)}>
            {action.label}
          </Button>
        ))}
        {status && <StatusIndicator type={status.type}>{status.text}</StatusIndicator>}
      </div>
      {fromMcp && (
        <Box variant="small" color="text-body-secondary">
          {notification.CreatedBy ? `From ${notification.CreatedBy}, through an MCP client` : 'From an MCP client'}
        </Box>
      )}
    </li>
  );
};

GuidanceCard.propTypes = {
  // eslint-disable-next-line react/forbid-prop-types
  notification: PropTypes.object.isRequired,
  dismissed: PropTypes.bool,
  isNew: PropTypes.bool,
  now: PropTypes.number.isRequired,
  onDismiss: PropTypes.func.isRequired,
  onRestore: PropTypes.func.isRequired,
  client: PropTypes.func.isRequired,
};

/** How long ago an ISO time was, as m:ss ("0:45") or h:mm:ss, or '' when it cannot be read. */
export const sinceText = (iso, now) => {
  const then = Date.parse(iso || '');
  if (Number.isNaN(then)) return '';
  const seconds = Math.max(0, Math.round((now - then) / 1000));
  const minutes = Math.floor(seconds / 60);
  const secs = String(seconds % 60).padStart(2, '0');
  if (minutes >= 60) return `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, '0')}:${secs}`;
  return `${minutes}:${secs}`;
};

/**
 * What the feed says when it has no card to show. `status` is the meeting's
 * live guidance status (meetingGuidanceStatus), absent until it is read.
 */
export const emptyFeedText = ({ guidanceEnabled, isLive, hiddenCount, muted = false, status = null, now = 0 }) => {
  if (muted) return 'Guidance is muted for you. Show it again from this menu.';
  if (hiddenCount > 0) return 'Nothing new. Dismissed cards are under Show dismissed.';
  if (!isLive) return 'No guidance was given in this meeting.';
  if (!guidanceEnabled) return 'Guidance is off for this meeting.';
  if (status?.Available === false) return 'Live guidance is turned off for this deployment.';
  if (!status) return 'Guidance appears here as the meeting goes on. Nothing yet.';
  if (!status.LastRunAt) return 'Waiting for enough of the meeting to read.';
  const since = sinceText(status.LastRunAt, now);
  return since ? `Listening · last checked ${since} ago · nothing to flag yet` : 'Listening · nothing to flag yet';
};

/** Where a dismissed "choose a playbook" hint is remembered, for every meeting. */
export const NO_PLAYBOOK_HINT_KEY = 'lma.liveGuidance.noPlaybookHintDismissed';
export const NO_PLAYBOOK_HINT = 'No playbook, so the default checks run.';

const hintDismissed = () => {
  try {
    return window.localStorage.getItem(NO_PLAYBOOK_HINT_KEY) === '1';
  } catch (err) {
    return false;
  }
};

/** Whether the feed offers the "choose a playbook" hint. */
export const showsNoPlaybookHint = ({ guidanceEnabled, isLive, status, dismissed }) =>
  !!(isLive && guidanceEnabled && status?.ChecksFrom === 'default' && status?.Available !== false && !dismissed);

/**
 * `notifications` is the Live panel's view of useMeetingNotifications
 * (livePanelView). `folded` and `onFold` are the feed's folded state, which the
 * panel remembers. `onDigest` asks for a digest (absent where it is not
 * offered); `onShowSetting` goes to the meeting's Live guidance setting.
 */
const GuidanceFeed = ({
  notifications,
  folded = false,
  onFold,
  guidanceEnabled = false,
  isLive = false,
  onDigest = undefined,
  onShowSetting = undefined,
  onTurnOn = undefined,
  onChoosePlaybook = undefined,
  status = null,
  nowForTests = undefined,
}) => {
  const { items, dismissed, isMuted, client, dismiss, restore } = notifications;
  const mutedHere = (notifications.mutedHere || []).includes(GUIDANCE_CATEGORY);
  const mutedEverywhere = (notifications.mutedEverywhere || []).includes(GUIDANCE_CATEGORY);
  const [showDismissed, setShowDismissed] = useState(false);
  const [digesting, setDigesting] = useState(false);
  const [digestNotice, setDigestNotice] = useState(null);
  const [tick, setTick] = useState(Date.now());
  const [hintGone, setHintGone] = useState(hintDismissed);
  const dismissHint = () => {
    setHintGone(true);
    try {
      window.localStorage.setItem(NO_PLAYBOOK_HINT_KEY, '1');
    } catch (err) {
      // Storage refused (private browsing): dismissed for this page only.
    }
  };
  // Arrivals while the page is open, by id, with when each arrived: marked New
  // for a while, and counted on the folded heading until it is unfolded.
  const [arrivedAt, setArrivedAt] = useState(() => new Map());
  const known = useRef(null);
  const [unseen, setUnseen] = useState(0);

  useEffect(() => {
    if (nowForTests !== undefined) return undefined;
    // Often enough for "last checked 0:45 ago" to keep up, and for the cards' ages.
    const timer = setInterval(() => setTick(Date.now()), 15000);
    return () => clearInterval(timer);
  }, [nowForTests]);
  const now = nowForTests ?? tick;

  // Every card that may be shown, dismissed and muted ones included, so a card
  // keeps its place whether or not they are being shown.
  const candidates = useMemo(
    () => items.filter((item) => !(item.ExpiresAt && Date.parse(item.ExpiresAt) <= now)),
    [items, now],
  );
  // Cards keep their places while the page is open; new ones arrive at the
  // top. Places are taken once the meeting's notifications have all been read
  // (they arrive a page at a time, newest first); until then, orderFeed.
  const ready = notifications.loaded ?? !notifications.loading;
  const placed = useRef(null);
  const ordered = useMemo(() => {
    const next = stableOrder(candidates, placed.current, now);
    if (ready) placed.current = next.map((item) => item.NotificationId);
    return next;
    // `now` only orders cards not yet placed; a tick of the clock moves none.
  }, [candidates, ready]);
  const shown = useMemo(
    () =>
      ordered.filter((item) => !isMuted(item.Category) && (showDismissed || !dismissed.includes(item.NotificationId))),
    [ordered, isMuted, showDismissed, dismissed],
  );
  const hiddenCount = items.filter((item) => dismissed.includes(item.NotificationId)).length;
  const phases = useMemo(() => byPhase(shown), [shown]);

  // The first set of cards is what was there when the page opened; anything
  // added later arrived live.
  useEffect(() => {
    const revisions = new Map(items.map((item) => [item.NotificationId, item.Revision || 1]));
    if (known.current === null) {
      // What was there once the meeting's notifications were first read.
      if (ready) known.current = revisions;
      return;
    }
    const arrived = [];
    // A card seen for the first time is New; an update keeps its place and says updated.
    revisions.forEach((revision, id) => {
      if (!known.current.has(id)) arrived.push(id);
    });
    known.current = revisions;
    if (arrived.length) {
      setArrivedAt((previous) => {
        const next = new Map(previous);
        arrived.forEach((id) => next.set(id, Date.now()));
        return next;
      });
    }
    const added = arrived.filter((id) => !dismissed.includes(id)).length;
    if (added && folded) setUnseen((count) => count + added);
  }, [items, notifications.loading, notifications.loaded]);

  useEffect(() => {
    if (!folded) setUnseen(0);
  }, [folded]);

  const isNew = (id) => {
    const at = arrivedAt.get(id);
    return Boolean(at) && Date.now() - at < NEW_FOR_MS;
  };

  const digest = async () => {
    setDigesting(true);
    setDigestNotice(null);
    try {
      const result = await onDigest();
      if (result?.Success) setDigestNotice(null);
      else if (result?.Failed || !result?.Message) setDigestNotice(DIGEST_FAILED_MESSAGE);
      else setDigestNotice(result.Message);
    } finally {
      setDigesting(false);
    }
  };

  const [turningOn, setTurningOn] = useState(false);
  const turnOn = async () => {
    setTurningOn(true);
    setDigestNotice(null);
    try {
      const result = await onTurnOn();
      if (result && result.ok === false) setDigestNotice(result.message || 'Live guidance could not be turned on.');
    } finally {
      setTurningOn(false);
    }
  };

  const menuItems = [
    ...(onDigest ? [{ id: 'digest', text: 'Digest so far', disabled: digesting }] : []),
    { id: 'dismissed', text: showDismissed ? 'Hide dismissed' : 'Show dismissed', disabled: hiddenCount === 0 },
    // Muting changes only this user's view; live guidance and its cost go on.
    { id: 'mute-here', text: mutedHere ? 'Show guidance on this meeting' : 'Mute guidance on this meeting' },
    {
      id: 'mute-everywhere',
      text: mutedEverywhere ? 'Show guidance on every meeting' : 'Mute guidance on every meeting',
    },
    ...(onShowSetting ? [{ id: 'setting', text: 'Live guidance setting' }] : []),
  ];
  const onMenu = ({ detail }) => {
    if (detail.id === 'digest') digest();
    else if (detail.id === 'dismissed') setShowDismissed((value) => !value);
    else if (detail.id === 'mute-here')
      (mutedHere ? notifications.unmuteHere : notifications.muteHere)(GUIDANCE_CATEGORY);
    else if (detail.id === 'mute-everywhere') {
      (mutedEverywhere ? notifications.unmuteEverywhere : notifications.muteEverywhere)(GUIDANCE_CATEGORY);
    } else if (detail.id === 'setting') onShowSetting();
  };

  const count = shown.filter((item) => !dismissed.includes(item.NotificationId)).length;
  return (
    <section className={`live-feed${folded ? ' live-feed-folded' : ''}`} aria-label="Guidance" data-testid="live-feed">
      <div className="live-feed-head">
        <button
          type="button"
          className="live-feed-toggle"
          aria-expanded={!folded}
          aria-controls="live-feed-list"
          onClick={() => onFold(!folded)}
        >
          <Icon name={folded ? 'caret-right-filled' : 'caret-down-filled'} size="small" />
          <span className="live-feed-title">Guidance</span>
          <span className="live-feed-count" data-testid="live-feed-count">
            {count}
          </span>
          {folded && unseen > 0 && <span className="live-feed-unseen">{unseen} new</span>}
        </button>
        {digesting && <StatusIndicator type="loading">Making a digest</StatusIndicator>}
        <ButtonDropdown variant="icon" items={menuItems} onItemClick={onMenu} ariaLabel="Guidance options" />
      </div>
      {!folded && (
        <div className="live-feed-scroll" id="live-feed-list">
          {digestNotice && (
            <Box variant="small" color="text-status-warning" padding={{ horizontal: 's', bottom: 'xs' }}>
              {digestNotice}
            </Box>
          )}
          {notifications.error && (
            <Box variant="small" color="text-status-error" padding={{ horizontal: 's', bottom: 'xs' }}>
              {notifications.error}
            </Box>
          )}
          {showsNoPlaybookHint({ guidanceEnabled, isLive, status, dismissed: hintGone }) && (
            <div className="live-feed-hint" data-testid="live-feed-no-playbook-hint">
              <span>{NO_PLAYBOOK_HINT}</span>
              {onChoosePlaybook && (
                <Button variant="inline-link" onClick={onChoosePlaybook}>
                  Choose a playbook
                </Button>
              )}
              <Button variant="inline-icon" iconName="close" ariaLabel="Dismiss this hint" onClick={dismissHint} />
            </div>
          )}
          {shown.length === 0 ? (
            <div className="live-feed-empty" data-testid="live-feed-empty">
              <span>
                {emptyFeedText({
                  guidanceEnabled,
                  isLive,
                  hiddenCount,
                  muted: mutedHere || mutedEverywhere,
                  status,
                  now,
                })}
              </span>
              {isLive && !guidanceEnabled && onTurnOn && (
                <Button variant="inline-link" loading={turningOn} onClick={turnOn}>
                  Turn it on
                </Button>
              )}
            </div>
          ) : (
            // The cards live guidance raised after the meeting, under their own
            // heading, above the ones raised while it was in progress.
            [
              { id: 'after', label: AFTER_MEETING_LABEL, cards: phases.after },
              { id: 'during', label: phases.after.length ? DURING_MEETING_LABEL : null, cards: phases.during },
            ]
              .filter((group) => group.cards.length > 0)
              .map((group) => (
                <React.Fragment key={group.id}>
                  {group.label && (
                    <div
                      className="live-feed-phase"
                      role="heading"
                      aria-level={3}
                      data-testid={`live-feed-phase-${group.id}`}
                    >
                      {group.label}
                    </div>
                  )}
                  <ul className="live-card-list">
                    {group.cards.map((notification) => (
                      <GuidanceCard
                        key={notification.NotificationId}
                        notification={notification}
                        dismissed={dismissed.includes(notification.NotificationId)}
                        isNew={isNew(notification.NotificationId)}
                        now={now}
                        onDismiss={dismiss}
                        onRestore={restore}
                        client={client}
                      />
                    ))}
                  </ul>
                </React.Fragment>
              ))
          )}
        </div>
      )}
    </section>
  );
};

GuidanceFeed.propTypes = {
  // eslint-disable-next-line react/forbid-prop-types
  notifications: PropTypes.object.isRequired,
  folded: PropTypes.bool,
  onFold: PropTypes.func.isRequired,
  guidanceEnabled: PropTypes.bool,
  isLive: PropTypes.bool,
  onDigest: PropTypes.func,
  onShowSetting: PropTypes.func,
  onTurnOn: PropTypes.func,
  onChoosePlaybook: PropTypes.func,
  // eslint-disable-next-line react/forbid-prop-types
  status: PropTypes.object,
  nowForTests: PropTypes.number,
};

export default GuidanceFeed;
