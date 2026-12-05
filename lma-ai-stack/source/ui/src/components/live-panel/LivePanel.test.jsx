/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Live panel's parts: where each category of notification is shown, the
 * guidance feed's order, labels and cards, the status line, the remembered
 * layout, and the Live tab's mark.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, renderHook, screen, within } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';

import GuidanceFeed, { NO_PLAYBOOK_HINT_KEY, emptyFeedText, sinceText } from './GuidanceFeed';
import LiveStatusLine, { statusParts } from './LiveStatusLine';
import LiveTabLabel from './LiveTabLabel';
import {
  AFTER_MEETING_REF,
  ago,
  byPhase,
  factCheckHeadline,
  isAfterMeeting,
  kindLabel,
  needsAttention,
  orderFeed,
  severityClass,
  stableOrder,
} from './guidance-feed';
import { drawerView, isLivePanelCategory, livePanelView } from '../meeting-notifications/notification-views';
import useLivePanelLayout, {
  DEFAULT_FEED_SHARE,
  DEFAULT_WIDTH_CSS,
  FEED_FOLDED_KEY,
  MAX_FEED_SHARE,
  MIN_WIDTH,
  UNUSED_CHAT_FEED_SHARE,
  WIDTH_KEY,
  clampWidth,
  keyFor,
} from '../../hooks/use-live-panel-layout';
import useJustChanged from '../../hooks/use-just-changed';
import { notification } from '../meeting-notifications/__mocks__/notification-client';

const NOW = Date.parse('2026-11-28T15:00:00.000Z');
const at = (minutesAgo) => new Date(NOW - minutesAgo * 60000).toISOString();

const memoryStorage = () => {
  const values = {};
  return {
    getItem: (key) => values[key] ?? null,
    setItem: (key, value) => {
      values[key] = String(value);
    },
  };
};

/** What useMeetingNotifications returns, for the feed, from a list of notifications. */
const notificationsOf = (items, extra = {}) => ({
  items,
  visible: items,
  dismissed: [],
  mutedHere: [],
  mutedEverywhere: [],
  isMuted: () => false,
  liveArrivals: 0,
  arrivalsByCategory: {},
  loading: false,
  error: null,
  now: NOW,
  client: () => ({ graphql: vi.fn() }),
  dismiss: vi.fn(),
  restore: vi.fn(),
  muteHere: vi.fn(),
  unmuteHere: vi.fn(),
  muteEverywhere: vi.fn(),
  unmuteEverywhere: vi.fn(),
  ...extra,
});

afterEach(() => {
  window.localStorage.clear();
});

describe('where each category is shown', () => {
  const items = [
    notification('g1', { Category: 'guidance' }),
    notification('s1', { Category: 'meeting', Type: 'summary_ready' }),
    notification('x1', { Category: 'status' }),
  ];
  const all = notificationsOf(items, {
    arrivalsByCategory: { guidance: 2, meeting: 1, status: 1 },
    mutedHere: ['guidance', 'status'],
  });

  it('puts guidance in the Live panel and every other category in the drawer, never both', () => {
    expect(isLivePanelCategory('guidance')).toBe(true);
    expect(isLivePanelCategory('meeting')).toBe(false);
    expect(livePanelView(all).items.map((n) => n.NotificationId)).toEqual(['g1']);
    expect(drawerView(all).items.map((n) => n.NotificationId)).toEqual(['s1', 'x1']);
  });

  it('counts the live arrivals and the mutes of the categories each place shows', () => {
    expect(livePanelView(all).liveArrivals).toBe(2);
    expect(drawerView(all).liveArrivals).toBe(2);
    expect(drawerView(all).mutedHere).toEqual(['status']);
    expect(livePanelView(all).mutedHere).toEqual(['guidance']);
  });
});

describe('the guidance feed, as data', () => {
  it('tells the cards raised after the meeting by their ref, and keeps each group in order', () => {
    const after = notification('a', { Refs: ['checklist:x', AFTER_MEETING_REF] });
    const during = notification('d', { Refs: ['segment:s1'] });
    const other = notification('e', { Refs: null });
    expect(isAfterMeeting(after)).toBe(true);
    expect(isAfterMeeting(during)).toBe(false);
    expect(isAfterMeeting(other)).toBe(false);
    expect(byPhase([during, after, other])).toEqual({ after: [after], during: [during, other] });
    expect(byPhase(undefined)).toEqual({ after: [], during: [] });
  });

  it('shows urgent and warning cards from the last ten minutes first, then the rest newest first', () => {
    const items = [
      notification('old-warning', { Severity: 'WARNING', CreatedAt: at(30), UpdatedAt: at(30) }),
      notification('info-new', { Severity: 'INFO', CreatedAt: at(1), UpdatedAt: at(1) }),
      notification('urgent', { Severity: 'URGENT', CreatedAt: at(5), UpdatedAt: at(5) }),
      notification('suggestion', { Severity: 'SUGGESTION', CreatedAt: at(3), UpdatedAt: at(3) }),
    ];
    expect(orderFeed(items, NOW).map((n) => n.NotificationId)).toEqual([
      'urgent',
      'info-new',
      'suggestion',
      'old-warning',
    ]);
    expect(needsAttention(items[0], NOW)).toBe(false);
  });

  it('counts an update through its dedup key as news', () => {
    const items = [
      notification('a', { CreatedAt: at(20), UpdatedAt: at(1), Revision: 2 }),
      notification('b', { CreatedAt: at(5), UpdatedAt: at(5) }),
    ];
    expect(orderFeed(items, NOW).map((n) => n.NotificationId)).toEqual(['a', 'b']);
  });

  it('names each kind in a few words, and a pushed note as a note', () => {
    expect(kindLabel({ Type: 'fact_check' })).toBe('Fact check');
    expect(kindLabel({ Type: 'lookup' })).toBe('Lookup');
    expect(kindLabel({ Type: 'ask_question' })).toBe('Question to ask');
    expect(kindLabel({ Type: 'next_best_question' })).toBe('Next question');
    expect(kindLabel({ Type: 'note', Source: 'mcp' })).toBe('Note');
    expect(kindLabel({ Type: 'budget_alert' })).toBe('Budget alert');
    expect(severityClass('WARNING')).toBe('warning');
    expect(severityClass('INFO')).toBe('info');
  });

  it('keeps every card where it was shown, and puts new ones on top', () => {
    const warning = notification('w', { Severity: 'WARNING', CreatedAt: at(9), UpdatedAt: at(9) });
    const older = notification('o', { CreatedAt: at(5), UpdatedAt: at(5) });
    const first = stableOrder([older, warning], null, NOW);
    expect(first.map((n) => n.NotificationId)).toEqual(['w', 'o']);
    // Twenty minutes on, the warning is past its ten minutes: it does not move.
    const placed = first.map((n) => n.NotificationId);
    const fresh = notification('n', { CreatedAt: at(-20), UpdatedAt: at(-20) });
    const later = stableOrder([older, warning, fresh], placed, NOW + 20 * 60000);
    expect(later.map((n) => n.NotificationId)).toEqual(['n', 'w', 'o']);
    // A card that left (dismissed, withdrawn) leaves no gap.
    expect(stableOrder([older], placed, NOW).map((n) => n.NotificationId)).toEqual(['o']);
  });

  it('heads a fact check by what the sources say, with its verdict beside the kind', () => {
    const card = notification('f', {
      Type: 'fact_check',
      Title: 'Possibly inaccurate: Lambda timeout',
      Body:
        '> “Lambda stops after 5 minutes” — Ana, 03:12\n\n**What the sources say:** A Lambda function runs for up' +
        ' to 15 minutes\\. The default is 3 seconds\\.\n\n[AWS Lambda quotas](<https://docs.example>) (Web)',
    });
    expect(factCheckHeadline(card)).toEqual({
      headline: 'A Lambda function runs for up to 15 minutes.',
      verdict: 'Possibly inaccurate',
    });
    expect(factCheckHeadline(notification('q'))).toBeNull();
    expect(factCheckHeadline({ ...card, Body: 'no sources line' })).toBeNull();
  });

  it('says how long ago a card arrived', () => {
    expect(ago(at(0.2), NOW)).toBe('just now');
    expect(ago(at(4), NOW)).toBe('4 min ago');
    expect(ago(at(120), NOW)).toBe('2 h ago');
    expect(ago('', NOW)).toBe('');
  });

  it('says why the feed is empty', () => {
    expect(emptyFeedText({ guidanceEnabled: false, isLive: true, hiddenCount: 0 })).toMatch(/off for this meeting/);
    expect(emptyFeedText({ guidanceEnabled: true, isLive: true, hiddenCount: 0 })).toMatch(/Nothing yet/);
    expect(emptyFeedText({ guidanceEnabled: true, isLive: false, hiddenCount: 0 })).toMatch(/No guidance was given/);
    expect(emptyFeedText({ guidanceEnabled: true, isLive: true, hiddenCount: 2 })).toMatch(/Show dismissed/);
  });

  it('says where live guidance is once its status is read', () => {
    const live = { guidanceEnabled: true, isLive: true, hiddenCount: 0, now: NOW };
    expect(emptyFeedText({ ...live, guidanceEnabled: false, status: { LastRunAt: null } })).toBe(
      'Guidance is off for this meeting.',
    );
    expect(emptyFeedText({ ...live, status: { Available: true, LastRunAt: null } })).toBe(
      'Waiting for enough of the meeting to read.',
    );
    expect(emptyFeedText({ ...live, status: { Available: true, LastRunAt: at(0.75) } })).toBe(
      'Listening · last checked 0:45 ago · nothing to flag yet',
    );
    expect(emptyFeedText({ ...live, status: { Available: false } })).toMatch(/turned off for this deployment/);
  });

  it('gives how long ago as m:ss', () => {
    expect(sinceText(at(0.75), NOW)).toBe('0:45');
    expect(sinceText(at(12.5), NOW)).toBe('12:30');
    expect(sinceText(at(65.5), NOW)).toBe('1:05:30');
    expect(sinceText('', NOW)).toBe('');
  });
});

describe('GuidanceFeed', () => {
  const cards = () => screen.queryAllByTestId('live-guidance-card');
  const renderFeed = (props = {}) =>
    render(
      <GuidanceFeed
        notifications={notificationsOf([])}
        onFold={vi.fn()}
        guidanceEnabled
        isLive
        nowForTests={NOW}
        // eslint-disable-next-line react/jsx-props-no-spreading
        {...props}
      />,
    );

  it('shows each card with its kind, title, time and buttons, the one needing attention first', () => {
    const items = [
      notification('q', {
        Title: 'Ask who signs off',
        CreatedAt: at(2),
        UpdatedAt: at(2),
        Actions: [{ Label: 'Copy question', Kind: 'COPY', Payload: JSON.stringify({ text: 'Who signs off?' }) }],
      }),
      notification('f', {
        Type: 'fact_check',
        Severity: 'WARNING',
        Title: 'Possibly inaccurate: the limit',
        CreatedAt: at(4),
        UpdatedAt: at(4),
      }),
    ];
    renderFeed({ notifications: notificationsOf(items) });
    const [first, second] = cards();
    expect(within(first).getByRole('heading').textContent).toBe('Possibly inaccurate: the limit');
    expect(first.textContent).toContain('Fact check');
    expect(first.textContent).toContain('4 min ago');
    expect(within(second).getByRole('button', { name: 'Copy question' })).toBeTruthy();
    expect(screen.getByTestId('live-feed-count').textContent).toBe('2');
  });

  it('puts the cards raised after the meeting under their own heading, above the others', () => {
    const items = [
      notification('during', { Title: 'Raised live', CreatedAt: at(1), UpdatedAt: at(1) }),
      notification('after', {
        Type: 'action_missing_owner',
        Title: 'Nobody owns the integration session',
        Refs: ['segment:s1', AFTER_MEETING_REF],
        CreatedAt: at(3),
        UpdatedAt: at(3),
      }),
    ];
    renderFeed({ notifications: notificationsOf(items), isLive: false });
    const [first, second] = cards();
    expect(within(first).getByRole('heading').textContent).toBe('Nobody owns the integration session');
    expect(first.getAttribute('data-after-meeting')).toBe('true');
    expect(second.getAttribute('data-after-meeting')).toBeNull();
    const headings = screen.getAllByRole('heading', { level: 3 }).map((heading) => heading.textContent);
    expect(headings).toEqual(['After the meeting', 'During the meeting']);
    expect(screen.getByTestId('live-feed-count').textContent).toBe('2');
  });

  it('shows no phase heading while no card was raised after the meeting', () => {
    renderFeed({ notifications: notificationsOf([notification('a'), notification('b')]) });
    expect(cards()).toHaveLength(2);
    expect(screen.queryByTestId('live-feed-phase-after')).toBeNull();
    expect(screen.queryByTestId('live-feed-phase-during')).toBeNull();
  });

  it('hides the cards raised after the meeting from a user who muted guidance', () => {
    const items = [notification('after', { Refs: [AFTER_MEETING_REF] })];
    renderFeed({ notifications: notificationsOf(items, { isMuted: () => true, mutedHere: ['guidance'] }) });
    expect(cards()).toHaveLength(0);
    expect(screen.queryByTestId('live-feed-phase-after')).toBeNull();
  });

  describe('the hint to choose a playbook', () => {
    afterEach(() => window.localStorage.removeItem(NO_PLAYBOOK_HINT_KEY));
    const hint = () => screen.queryByTestId('live-feed-no-playbook-hint');

    it('shows on a meeting without a playbook, opens the playbook, and stays dismissed', () => {
      const onChoosePlaybook = vi.fn();
      const status = { Available: true, ChecksFrom: 'default', LastRunAt: null };
      const { unmount } = renderFeed({ status, onChoosePlaybook });
      expect(hint().textContent).toContain('No playbook, so the default checks run.');
      expect(screen.getByTestId('live-feed-empty').textContent).toContain('Waiting for enough of the meeting');
      fireEvent.click(within(hint()).getByRole('button', { name: 'Choose a playbook' }));
      expect(onChoosePlaybook).toHaveBeenCalled();
      fireEvent.click(within(hint()).getByRole('button', { name: 'Dismiss this hint' }));
      expect(hint()).toBeNull();
      unmount();
      renderFeed({ status, onChoosePlaybook });
      expect(hint()).toBeNull();
    });

    it('is not shown with a playbook, with guidance off, or before the status is read', () => {
      const { unmount } = renderFeed({ status: { Available: true, ChecksFrom: 'playbook' } });
      expect(hint()).toBeNull();
      unmount();
      const own = renderFeed({ status: { Available: true, ChecksFrom: 'playbook_defaults' } });
      expect(hint()).toBeNull();
      own.unmount();
      const second = renderFeed({ guidanceEnabled: false, status: { Available: true, ChecksFrom: 'default' } });
      expect(hint()).toBeNull();
      second.unmount();
      renderFeed();
      expect(hint()).toBeNull();
    });
  });

  it('dismisses a card for the user', () => {
    const dismiss = vi.fn();
    renderFeed({ notifications: notificationsOf([notification('a', { Title: 'One' })], { dismiss }) });
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss One' }));
    expect(dismiss).toHaveBeenCalledWith('a');
  });

  it('leaves out expired and dismissed cards, and shows dismissed ones from its menu', () => {
    const items = [
      notification('gone', { Title: 'Withdrawn', ExpiresAt: at(1) }),
      notification('hidden', { Title: 'Dismissed one' }),
      notification('shown', { Title: 'Still here' }),
    ];
    renderFeed({ notifications: notificationsOf(items, { dismissed: ['hidden'] }) });
    expect(cards().map((card) => within(card).getByRole('heading').textContent)).toEqual(['Still here']);
  });

  it('cuts a long card to a few lines until Show more', () => {
    const body = 'A long finding. '.repeat(30);
    renderFeed({ notifications: notificationsOf([notification('a', { Body: body })]) });
    const card = cards()[0];
    expect(card.querySelector('.live-card-body-clamped')).not.toBeNull();
    fireEvent.click(within(card).getByRole('button', { name: 'Show more' }));
    expect(card.querySelector('.live-card-body-clamped')).toBeNull();
  });

  it('folds to its heading and counts what arrived while folded', () => {
    const onFold = vi.fn();
    const { rerender } = renderFeed({ folded: true, onFold, notifications: notificationsOf([notification('a')]) });
    expect(cards()).toHaveLength(0);
    rerender(
      <GuidanceFeed
        notifications={notificationsOf([notification('a'), notification('b')])}
        folded
        onFold={onFold}
        guidanceEnabled
        isLive
        nowForTests={NOW}
      />,
    );
    expect(screen.getByText('1 new')).toBeTruthy();
    fireEvent.click(document.querySelector('.live-feed-toggle'));
    expect(onFold).toHaveBeenCalledWith(false);
  });

  it('marks a card that arrives while the page is open as new', () => {
    const { rerender } = renderFeed({ notifications: notificationsOf([notification('a')]) });
    rerender(
      <GuidanceFeed
        notifications={notificationsOf([notification('a'), notification('b', { Title: 'Arrived' })])}
        onFold={vi.fn()}
        guidanceEnabled
        isLive
        nowForTests={NOW}
      />,
    );
    const arrived = cards().find((card) => card.textContent.includes('Arrived'));
    expect(arrived.classList.contains('live-card-new')).toBe(true);
    expect(within(arrived).getByText('New')).toBeTruthy();
  });

  it('marks nothing New that was there when the meeting was first read', () => {
    const { rerender } = renderFeed({ notifications: notificationsOf([], { loaded: false, loading: false }) });
    const feed = (items, extra = {}) => (
      <GuidanceFeed
        notifications={notificationsOf(items, { loaded: true, ...extra })}
        onFold={vi.fn()}
        guidanceEnabled
        isLive
        nowForTests={NOW}
      />
    );
    rerender(feed([notification('a', { Title: 'Was there' })]));
    expect(document.querySelector('.live-card-new')).toBeNull();
    rerender(feed([notification('a', { Title: 'Was there' }), notification('b', { Title: 'Arrived' })]));
    const arrived = cards().find((card) => card.textContent.includes('Arrived'));
    expect(arrived.classList.contains('live-card-new')).toBe(true);
    expect(document.querySelectorAll('.live-card-new')).toHaveLength(1);
  });

  it('shows a fact check by its correction, with the quote and sources under Show more', () => {
    const card = notification('f', {
      Type: 'fact_check',
      Severity: 'WARNING',
      Title: 'Possibly inaccurate: Lambda timeout',
      Body: '> “Lambda stops after 5 minutes”\n\n**What the sources say:** It runs for up to 15 minutes.',
    });
    renderFeed({ notifications: notificationsOf([card]) });
    const shown = cards()[0];
    expect(within(shown).getByRole('heading').textContent).toBe('It runs for up to 15 minutes.');
    expect(shown.textContent).toContain('Fact check · Possibly inaccurate');
    expect(shown.textContent).not.toContain('Lambda stops after 5 minutes');
    fireEvent.click(within(shown).getByRole('button', { name: 'Show more' }));
    expect(shown.textContent).toContain('Lambda stops after 5 minutes');
  });

  it('shows dismissed cards again in their places, not as new arrivals on top', () => {
    const older = notification('old', { Title: 'Older', CreatedAt: at(4), UpdatedAt: at(4) });
    const newer = notification('new', { Title: 'Newer', CreatedAt: at(1), UpdatedAt: at(1) });
    const { rerender } = renderFeed({ notifications: notificationsOf([older, newer], { dismissed: ['old'] }) });
    const titles = () => cards().map((card) => within(card).getByRole('heading').textContent);
    expect(titles()).toEqual(['Newer']);
    const wrapper = createWrapper(document.body);
    wrapper.findButtonDropdown().openDropdown();
    wrapper.findButtonDropdown().findItemById('dismissed').click();
    rerender(
      <GuidanceFeed
        notifications={notificationsOf([older, newer], { dismissed: ['old'] })}
        onFold={vi.fn()}
        guidanceEnabled
        isLive
        nowForTests={NOW}
      />,
    );
    expect(titles()).toEqual(['Newer', 'Older']);
    expect(document.querySelector('.live-card-new')).toBeNull();
  });

  it('keeps an escaped mark of the correction as text', () => {
    const card = notification('f', {
      Type: 'fact_check',
      Title: 'Worth checking: retries',
      Body: '**What the sources say:** `max\\_attempts` defaults to **50**\\.',
    });
    expect(factCheckHeadline(card).headline).toBe('max_attempts defaults to 50.');
  });

  it('undoes every escape the analyzer makes, and does not end a sentence at an abbreviation', () => {
    const card = (said) => ({
      Type: 'fact_check',
      Title: 'Worth checking: x',
      Body: `**What the sources say:** ${said}`,
    });
    expect(factCheckHeadline(card('Latency stays \\< 100 ms\\. Then more.')).headline).toBe('Latency stays < 100 ms.');
    expect(factCheckHeadline(card('Limits differ, e.g. us-east-1 allows 10. More here.')).headline).toBe(
      'Limits differ, e.g. us-east-1 allows 10.',
    );
  });

  it('names only a known verdict beside a fact check', () => {
    const card = notification('f', {
      Type: 'fact_check',
      Title: 'Something else entirely',
      Body: '**What the sources say:** It is 15 minutes.',
    });
    expect(factCheckHeadline(card)).toEqual({ headline: 'It is 15 minutes.', verdict: '' });
  });

  it('takes places only once every page of the meeting has been read', () => {
    const newer = notification('n', { Title: 'Newer', CreatedAt: at(1), UpdatedAt: at(1) });
    const older = notification('o', { Title: 'Older', CreatedAt: at(9), UpdatedAt: at(9) });
    const { rerender } = renderFeed({ notifications: notificationsOf([newer], { loaded: false, loading: true }) });
    const titles = () => cards().map((card) => within(card).getByRole('heading').textContent);
    // The older page arrives second, then the read is done.
    rerender(
      <GuidanceFeed
        notifications={notificationsOf([newer, older], { loaded: true })}
        onFold={vi.fn()}
        guidanceEnabled
        isLive
        nowForTests={NOW}
      />,
    );
    expect(titles()).toEqual(['Newer', 'Older']);
  });

  it('does not move a card the reader can see when a newer one arrives', () => {
    const a = notification('a', { Title: 'First', CreatedAt: at(3), UpdatedAt: at(3) });
    const b = notification('b', { Title: 'Second', CreatedAt: at(2), UpdatedAt: at(2) });
    const { rerender } = renderFeed({ notifications: notificationsOf([a, b]) });
    const titles = () => cards().map((card) => within(card).getByRole('heading').textContent);
    expect(titles()).toEqual(['Second', 'First']);
    // An update to the older card is news, but it stays where it is.
    const updated = { ...a, Revision: 2, UpdatedAt: at(0) };
    const c = notification('c', { Title: 'Third', CreatedAt: at(0), UpdatedAt: at(0) });
    rerender(
      <GuidanceFeed
        notifications={notificationsOf([updated, b, c])}
        onFold={vi.fn()}
        guidanceEnabled
        isLive
        nowForTests={NOW}
      />,
    );
    expect(titles()).toEqual(['Third', 'Second', 'First']);
  });

  it('mutes guidance for the user from its menu, says so, and shows it again', () => {
    const muteHere = vi.fn();
    const unmuteEverywhere = vi.fn();
    const { rerender } = renderFeed({ notifications: notificationsOf([notification('a')], { muteHere }) });
    const wrapper = createWrapper(document.body);
    wrapper.findButtonDropdown().openDropdown();
    wrapper.findButtonDropdown().findItemById('mute-here').click();
    expect(muteHere).toHaveBeenCalledWith('guidance');
    rerender(
      <GuidanceFeed
        notifications={notificationsOf([notification('a')], {
          mutedEverywhere: ['guidance'],
          isMuted: (category) => category === 'guidance',
          unmuteEverywhere,
        })}
        onFold={vi.fn()}
        guidanceEnabled
        isLive
        nowForTests={NOW}
      />,
    );
    expect(cards()).toHaveLength(0);
    expect(screen.getByTestId('live-feed-empty').textContent).toMatch(/muted for you/);
    wrapper.findButtonDropdown().openDropdown();
    wrapper.findButtonDropdown().findItemById('mute-everywhere').click();
    expect(unmuteEverywhere).toHaveBeenCalledWith('guidance');
  });

  it('offers to turn live guidance on when it is off', async () => {
    const onTurnOn = vi.fn().mockResolvedValue({ ok: true });
    renderFeed({ guidanceEnabled: false, onTurnOn });
    expect(screen.getByTestId('live-feed-empty').textContent).toMatch(/off for this meeting/);
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Turn it on' })));
    expect(onTurnOn).toHaveBeenCalled();
  });
});

describe('the status line', () => {
  it('names the playbook, the whiteboards being updated, live guidance and the cost so far', () => {
    const parts = statusParts({
      playbookName: 'Sprint planning',
      boards: 3,
      updatingBoards: 3,
      guidanceEnabled: true,
      isLive: true,
      costText: '$0.04',
    });
    expect(parts.map((part) => part.text)).toEqual([
      'Sprint planning',
      '3 whiteboards, assistant on',
      'Guidance on',
      '$0.04 so far',
    ]);
  });

  it('leaves out what has nothing to say', () => {
    const parts = statusParts({
      playbookName: '',
      boards: 1,
      updatingBoards: 0,
      guidanceEnabled: true,
      isLive: false,
      costText: '',
    });
    expect(parts.map((part) => part.text)).toEqual(['1 whiteboard']);
  });

  it('gives an ended meeting its estimate without "so far", and no live guidance state', () => {
    const parts = statusParts({
      boards: 0,
      updatingBoards: 0,
      guidanceEnabled: true,
      isLive: false,
      costText: '$0.01',
    });
    expect(parts.map((part) => part.text)).toEqual(['Est. $0.01']);
  });

  it('offers a choice where there is nothing yet to name, to the people who may make it', () => {
    const base = { boards: 0, updatingBoards: 0, guidanceEnabled: false, isLive: true };
    expect(statusParts(base).map((part) => part.text)).toEqual(['Guidance off']);
    const parts = statusParts({ ...base, canChoosePlaybook: true, canChangeBoards: true });
    expect(parts.map((part) => part.text)).toEqual(['No playbook', 'Whiteboards off', 'Guidance off']);
    expect(statusParts({ ...base, canChangeBoards: true, boardsAssistantOn: true })[0].text).toBe('Whiteboards on');
    // After the meeting there is nothing to choose.
    expect(statusParts({ ...base, isLive: false, canChoosePlaybook: true, canChangeBoards: true })).toEqual([]);
  });

  it('opens each part but the cost in place, and leads the cost to its estimate', () => {
    const onSelect = vi.fn();
    const parts = statusParts({
      playbookName: 'Retro',
      boards: 0,
      updatingBoards: 0,
      guidanceEnabled: true,
      isLive: true,
      costText: '$0.02',
    });
    const Line = () => {
      const [openId, setOpenId] = React.useState(null);
      return (
        <LiveStatusLine
          parts={parts}
          onSelect={onSelect}
          openId={openId}
          onOpenChange={setOpenId}
          renderControl={(id) => <button type="button">{`control of ${id}`}</button>}
        />
      );
    };
    render(<Line />);
    const guidance = screen.getByRole('button', { name: /Guidance on/ });
    expect(guidance.getAttribute('aria-haspopup')).toBe('dialog');
    fireEvent.click(guidance);
    expect(guidance.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByRole('dialog', { name: 'Live guidance is on' })).toBeTruthy();
    expect(document.activeElement.textContent).toBe('control of guidance');
    expect(onSelect).not.toHaveBeenCalled();
    // Another part replaces it; a second click on the same part closes it.
    const playbook = screen.getByRole('button', { name: /Retro/ });
    fireEvent.click(playbook);
    expect(screen.queryByRole('dialog', { name: 'Live guidance is on' })).toBeNull();
    expect(screen.getByRole('dialog', { name: 'Playbook: Retro' })).toBeTruthy();
    fireEvent.click(playbook);
    expect(screen.queryByRole('dialog')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /\$0.02 so far/ }));
    expect(onSelect).toHaveBeenCalledWith('cost');
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('closes on Escape or its close button with the focus back on the part, and on a click elsewhere', () => {
    const parts = statusParts({ boards: 2, updatingBoards: 2, guidanceEnabled: true, isLive: true });
    const Line = () => {
      const [openId, setOpenId] = React.useState(null);
      return (
        <div>
          <LiveStatusLine
            parts={parts}
            onSelect={vi.fn()}
            openId={openId}
            onOpenChange={setOpenId}
            renderControl={() => <button type="button">switch</button>}
          />
          <p>elsewhere</p>
        </div>
      );
    };
    render(<Line />);
    const boards = screen.getByRole('button', { name: '2 whiteboards, assistant on' });
    fireEvent.click(boards);
    const outer = vi.fn();
    document.addEventListener('keydown', outer);
    fireEvent.keyDown(document.activeElement, { key: 'Escape' });
    document.removeEventListener('keydown', outer);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.activeElement).toBe(boards);
    // The Live panel around the line does not see the Escape the popover took.
    expect(outer).not.toHaveBeenCalled();
    fireEvent.click(boards);
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.activeElement).toBe(boards);
    fireEvent.click(boards);
    fireEvent.mouseDown(screen.getByText('elsewhere'));
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});

describe('the remembered layout', () => {
  it('starts at its defaults and remembers a width and a share where a drag ends', () => {
    const storage = memoryStorage();
    const { result } = renderHook(() => useLivePanelLayout({ username: 'ana', storage }));
    expect(result.current.width).toBeNull();
    expect(result.current.widthCss).toBe(DEFAULT_WIDTH_CSS);
    // Most of the panel for guidance until the chat is used, then DEFAULT_FEED_SHARE.
    expect(result.current.feedShareFor(false)).toBe(UNUSED_CHAT_FEED_SHARE);
    expect(result.current.feedShareFor(true)).toBe(DEFAULT_FEED_SHARE);
    act(() => result.current.setWidth(600, { remember: false }));
    expect(storage.getItem(keyFor(WIDTH_KEY, 'ana'))).toBeNull();
    act(() => result.current.setWidth(600));
    act(() => result.current.setFeedShare(0.95));
    act(() => result.current.setFeedFolded(true));
    expect(result.current.feedShareFor(false)).toBe(MAX_FEED_SHARE);
    // Another user of the browser keeps their own layout.
    const other = renderHook(() => useLivePanelLayout({ username: 'ben', storage }));
    expect(other.result.current.width).toBeNull();
    expect(other.result.current.feedFolded).toBe(false);
    const again = renderHook(() => useLivePanelLayout({ username: 'ana', storage }));
    expect(again.result.current.width).toBe(600);
    expect(again.result.current.widthCss).toBe('max(320px, min(600px, calc(100% - 600px)))');
    expect(again.result.current.feedShare).toBe(MAX_FEED_SHARE);
    expect(again.result.current.feedFolded).toBe(true);
    expect(storage.getItem(keyFor(FEED_FOLDED_KEY, 'ana'))).toBe('true');
  });

  it('keeps the panel between its least width and what leaves the tabs their room', () => {
    expect(clampWidth(100)).toBe(MIN_WIDTH);
    expect(clampWidth(700, 1000)).toBe(400);
  });
});

describe('the Live tab label', () => {
  it('is Live, marked while the assistant keeps the whiteboards up to date', () => {
    const { rerender } = render(<LiveTabLabel />);
    expect(screen.getByTestId('live-tab-label').textContent).toBe('Live');
    expect(screen.queryByTestId('live-tab-live')).toBeNull();
    rerender(<LiveTabLabel updating />);
    expect(screen.getByTestId('live-tab-live').textContent).toMatch(/whiteboards updated by the assistant/);
    expect(screen.getByTestId('live-tab-live').getAttribute('title')).toMatch(/keeping the whiteboards up to date/);
    rerender(<LiveTabLabel updating justUpdated />);
    expect(screen.getByTestId('live-tab-live').classList.contains('live-tab-live-just')).toBe(true);
  });

  it('is marked for a moment after a change, but not when first read or for another meeting', () => {
    vi.useFakeTimers();
    try {
      const { result, rerender } = renderHook(({ value, key }) => useJustChanged(value, key), {
        initialProps: { value: 't1', key: 'm1' },
      });
      expect(result.current).toBe(false);
      rerender({ value: 't2', key: 'm1' });
      expect(result.current).toBe(true);
      act(() => vi.advanceTimersByTime(9000));
      expect(result.current).toBe(false);
      rerender({ value: 't3', key: 'm2' });
      expect(result.current).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });
});
