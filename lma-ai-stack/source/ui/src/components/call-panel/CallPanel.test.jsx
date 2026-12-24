/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting page as a whole: the header above the tabs, which tab is shown
 * (and that the choice lives in the URL), the Screen share tab appearing once
 * the meeting has key frames, and the Summary tab showing the summary a section
 * at a time, the slides as thumbnails and the chapters once.
 *
 * Everything that talks to AWS is replaced: the GraphQL client answers the
 * handful of queries the page makes, and the contexts supply a signed-in user.
 */
import React from 'react';
import { describe, it, expect, vi, afterEach, beforeAll, beforeEach } from 'vitest';
import { act, cleanup, render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import createWrapper from '@cloudscape-design/components/test-utils/dom';

const responses = vi.hoisted(() => ({
  frames: [],
  cost: null,
  vps: [],
  vncToggle: null,
  attachments: [],
  whiteboards: null,
  whiteboardsEnabled: undefined,
  whiteboardsAvailable: false,
  // Every query and subscription the page made, in order.
  requests: [],
}));
// The calls context, which a test can give the writers the page offers controls for.
const callsContext = vi.hoisted(() => ({ value: { calls: [] } }));
// What useMeetingConsent answers; nothing read yet unless a test says otherwise.
const consentState = vi.hoisted(() => ({ value: { consent: null } }));
// The options the page gives the chat bridge, so a test can finish an answer.
const bridge = vi.hoisted(() => ({ options: null }));

vi.mock('../../api/client-shim', () => {
  const answer = ({ query }) => {
    if (query.includes('listVirtualParticipants')) return { data: { listVirtualParticipants: responses.vps } };
    if (query.includes('getVideoKeyframes')) {
      return { data: { getVideoKeyframes: { VideoKeyframes: responses.frames, nextToken: null } } };
    }
    if (query.includes('getCallCost')) return { data: { getCallCost: responses.cost } };
    if (responses.whiteboards && query.includes('listMeetingWhiteboards')) {
      return {
        data: {
          listMeetingWhiteboards: {
            Items: responses.whiteboards,
            WhiteboardsEnabled: responses.whiteboardsEnabled ?? true,
            AssistantAvailable: Boolean(responses.whiteboardsAvailable),
          },
        },
      };
    }
    if (query.includes('getChatAttachments')) {
      return { data: { getChatAttachments: { ChatAttachments: responses.attachments, nextToken: null } } };
    }
    return { data: {} };
  };
  const graphql = (options) => {
    responses.requests.push(options.query);
    const result = Promise.resolve(answer(options));
    result.subscribe = (observer) => {
      // The assistant opening and closing the live view.
      if (options.query.includes('OnVNCPreviewToggle')) responses.vncToggle = observer;
      return { unsubscribe: () => undefined };
    };
    return result;
  };
  return { generateClient: () => ({ graphql }) };
});
vi.mock('../../contexts/app', () => ({
  default: () => ({ currentCredentials: {}, user: { username: 'alice' }, setErrorMessage: vi.fn() }),
}));
vi.mock('../../contexts/settings', () => ({ default: () => ({ settings: {} }) }));
vi.mock('../../contexts/calls', () => ({ default: () => callsContext.value }));
vi.mock('../../hooks/use-user-groups', () => ({ default: () => ({ isAdmin: false, isLoading: false }) }));
vi.mock('../../hooks/use-meeting-consent', () => ({ default: () => consentState.value }));
vi.mock('../../hooks/use-strands-chat-bridge', () => ({
  default: (callId, options) => {
    bridge.options = options;
  },
}));
vi.mock('../virtual-participant-layout/VNCViewer', () => ({ default: () => <div data-testid="vnc" /> }));
vi.mock('../mcp-servers', () => ({ default: () => null }));
// The meeting's recording links, which the server signs (getMeetingRecordingLinks).
const sign = vi.hoisted(() => vi.fn().mockResolvedValue('https://signed.example/x'));
vi.mock('../common/recording-links', async (importOriginal) => ({
  ...(await importOriginal()),
  meetingRecordingLinks: vi.fn(() => ({ load: vi.fn(async () => []), sign })),
}));

// eslint-disable-next-line import/first
import {
  CallPanel,
  fillWindowHeight,
  MIN_TRANSCRIPT_HEIGHT_PX,
  STICKY_TABS_CLASS,
  stickyTabRow,
  SUMMARY_TAB_SECTION_IDS,
  tabRowBottom,
} from './CallPanel';
// eslint-disable-next-line import/first
import { DONE_STATUS, IN_PROGRESS_STATUS } from '../common/get-recording-status';
// eslint-disable-next-line import/first
import { installMediaElementStub, loadMedia } from '../meeting-player/media-element-stub';
// eslint-disable-next-line import/first
import { meetingRecordingLinks } from '../common/recording-links';
// eslint-disable-next-line import/first
import { MeetingNotificationsContext } from '../../contexts/meeting-notifications';
// eslint-disable-next-line import/first
import { notification as notificationFixture } from '../meeting-notifications/__mocks__/notification-client';

/* eslint-disable react/prop-types */

const SCREEN_SHARE = '**[00:30] Budget**\n\n![Slide at 00:30](keyframe:0000030000-ab12cd)\n\nSarah covered Q3.';
// `title` is the screen share section's title: SLIDES PRESENTED in a summary
// written before it was renamed.
const summaryWith = (title) =>
  JSON.stringify({
    SUMMARY: 'Sarah walked through the plan.',
    [title]: SCREEN_SHARE,
    CHAPTERS: '- [00:00] Welcome\n- [05:12] Budget review',
  });
const SUMMARY = summaryWith('SCREEN SHARE SUMMARY');

const ITEM = {
  callId: 'Weekly sync-2026-11-03-14-05-09-123',
  callSummaryText: SUMMARY,
  initiationTimeStamp: '2026-11-03T14:05:09.123Z',
  updatedAt: '2026-11-03T14:30:00.000Z',
  totalConversationDurationMillis: 177000,
  conversationDurationTimeStamp: '00:02:57',
  recordingStatusLabel: DONE_STATUS,
  recordingStatusIcon: 'success',
  owner: 'alice',
};

const TRANSCRIPT = {
  [ITEM.callId]: {
    CALLER: {
      segments: [
        {
          segmentId: 's1',
          createdAt: '2026-11-03T14:05:10.000Z',
          channel: 'CALLER',
          speaker: 'Sarah Lee',
          transcript: 'Hello everyone.',
          startTime: 1,
          endTime: 1036,
          isPartial: false,
        },
      ],
    },
  },
};

const frame = (ms) => ({
  CallId: ITEM.callId,
  FrameId: `${String(ms).padStart(10, '0')}-ab12cd`,
  Timestamp: ms / 1000,
  VideoOffset: null,
  ThumbnailSignedUrl: `https://signed.example/${ms}_thumb.jpg`,
  ImageSignedUrl: `https://signed.example/${ms}.jpg`,
});

const LocationProbe = () => {
  const location = useLocation();
  return <div data-testid="location">{`${location.pathname}${location.search}`}</div>;
};

const renderPage = ({
  item = ITEM,
  url = '/calls/m',
  tabInUrl = true,
  transcript = TRANSCRIPT,
  assistantDefaultOpen = undefined,
  // The meetings layout's copy of the meeting's notifications (MeetingNotificationsContext).
  notifications = null,
  notificationsInline = false,
} = {}) => {
  const page = (
    <MemoryRouter initialEntries={[url]}>
      <CallPanel
        item={item}
        callTranscriptPerCallId={transcript}
        setToolsOpen={vi.fn()}
        getCallDetailsFromCallIds={vi.fn()}
        tabInUrl={tabInUrl}
        assistantDefaultOpen={assistantDefaultOpen}
        notificationsInline={notificationsInline}
      />
      <LocationProbe />
    </MemoryRouter>
  );
  return render(
    notifications ? (
      <MeetingNotificationsContext.Provider value={{ callId: item.callId, notifications }}>
        {page}
      </MeetingNotificationsContext.Provider>
    ) : (
      page
    ),
  );
};

/** What useMeetingNotifications returns, from a list of notifications. */
const notificationsOf = (items) => ({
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
  now: Date.now(),
  client: () => ({ graphql: vi.fn() }),
  dismiss: vi.fn(),
  restore: vi.fn(),
  muteHere: vi.fn(),
  unmuteHere: vi.fn(),
  muteEverywhere: vi.fn(),
  unmuteEverywhere: vi.fn(),
});

const selectedTab = () => screen.getAllByRole('tab').find((tab) => tab.getAttribute('aria-selected') === 'true');

beforeAll(installMediaElementStub);

beforeEach(() => {
  // jsdom lays nothing out and has no scrolling.
  Element.prototype.scrollTo = vi.fn();
  Element.prototype.scrollIntoView = vi.fn();
  responses.frames = [];
  responses.cost = null;
  responses.vps = [];
  responses.attachments = [];
  responses.requests = [];
  callsContext.value = { calls: [] };
  consentState.value = { consent: null };
  // Which summary sections a viewer opened is remembered between visits.
  window.localStorage.removeItem('lma-summary-sections');
  // Which of the agenda and the checklist are open in full on a live meeting's Transcript tab.
  Object.keys(window.localStorage)
    .filter((key) => key.startsWith('lma-live-preparation-open'))
    .forEach((key) => window.localStorage.removeItem(key));
});

// The transcript's speaker filter, one multiselect on the toolbar's row under the search.
const speakerSelect = () => createWrapper(screen.getByTestId('transcript-toolbar')).findMultiselect();
const chooseSpeaker = (name) => {
  const select = speakerSelect();
  select.openDropdown();
  select.selectOptionByValue(name, { expandToViewport: true });
};
const speakerOptionLabels = () => {
  const select = speakerSelect();
  select.openDropdown();
  const labels = select
    .findDropdown({ expandToViewport: true })
    .findOptions()
    .map((option) => option.findLabel().getElement().textContent);
  select.closeDropdown();
  return labels;
};
// The names row under the toolbar, where the speakers are named in place: opened with Names.
const openSpeakerNames = () => {
  const button = screen.queryByRole('button', { name: 'Speaker names' });
  if (button && button.getAttribute('aria-expanded') !== 'true') fireEvent.click(button);
  return screen.queryByRole('group', { name: 'Speaker names' });
};

describe('the meeting header', () => {
  it('titles the meeting by its name, keeping the full Meeting ID in reach', () => {
    renderPage();
    const title = screen.getByTestId('meeting-title');
    expect(title.textContent).toBe('Weekly sync');
    expect(title.getAttribute('title')).toBe(ITEM.callId);
  });

  it("shows the start in the viewer's time zone, with the UTC value in its tooltip", () => {
    renderPage();
    const start = screen.getByTestId('meeting-start');
    expect(start.textContent).toMatch(/2026/);
    expect(start.textContent).not.toContain('T14:05');
    expect(start.closest('[title]').getAttribute('title')).toBe('2026-11-03T14:05:09.123Z (UTC)');
  });

  it('shows the length the transcript reaches when the stored one is shorter', () => {
    renderPage();
    expect(screen.getByTestId('meeting-duration').textContent).toBe('17:16');
  });

  it('opens the itemised cost estimate from the cost chip', async () => {
    responses.cost = {
      Currency: 'USD',
      TotalCost: 0.29,
      RecordCount: 2,
      UnpricedCount: 0,
      PricesAsOf: '2026-10-01',
      Lines: [],
      NotIncluded: [],
    };
    renderPage();
    await waitFor(() => expect(screen.getByTestId('meeting-cost-chip').textContent).toMatch(/\$0\.29/));
    fireEvent.click(screen.getByTestId('meeting-cost-chip'));
    const popover = await screen.findByRole('dialog', { name: 'Estimated cost' });
    expect(within(popover).getByText('This is an estimate')).toBeTruthy();
    expect(within(popover).getByText(/Total: \$0\.29/)).toBeTruthy();
  });

  it('names the platform when a Virtual Participant joined the meeting', async () => {
    responses.vps = [{ id: 'vp-1', CallId: ITEM.callId, meetingPlatform: 'TEAMS', vncReady: false }];
    renderPage();
    expect((await screen.findAllByText('Microsoft Teams')).length).toBeGreaterThan(0);
  });
});

describe('the tabs', () => {
  it('opens an ended meeting on the summary when the link names no tab', () => {
    renderPage();
    expect(selectedTab().textContent).toBe('Summary');
  });

  it('stays on the transcript of a meeting that ends while it is open', () => {
    const live = { ...ITEM, recordingStatusLabel: IN_PROGRESS_STATUS, recordingStatusIcon: 'in-progress' };
    const { rerender } = renderPage({ item: live });
    expect(selectedTab().textContent).toBe('Transcript');
    rerender(
      <MemoryRouter initialEntries={['/calls/m']}>
        <CallPanel
          item={ITEM}
          callTranscriptPerCallId={TRANSCRIPT}
          setToolsOpen={vi.fn()}
          getCallDetailsFromCallIds={vi.fn()}
          tabInUrl
        />
      </MemoryRouter>,
    );
    expect(selectedTab().textContent).toBe('Transcript');
  });

  it('opens on the transcript for a live meeting', () => {
    renderPage({ item: { ...ITEM, recordingStatusLabel: IN_PROGRESS_STATUS, recordingStatusIcon: 'in-progress' } });
    expect(selectedTab().textContent).toBe('Transcript');
  });

  it('opens the tab the link names, and the default for one the meeting does not have', () => {
    const { unmount } = renderPage({ url: '/calls/m?tab=details' });
    expect(selectedTab().textContent).toBe('Details');
    unmount();
    renderPage({ url: '/calls/m?tab=screen-share' });
    expect(selectedTab().textContent).toBe('Summary');
  });

  it('keeps the selected tab in the URL', () => {
    renderPage({ url: '/calls/m' });
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    expect(selectedTab().textContent).toBe('Transcript');
    expect(screen.getByTestId('location').textContent).toBe('/calls/m?tab=transcript');
  });

  it("leaves the host page's URL alone where the panel is embedded", () => {
    renderPage({ url: '/calls', tabInUrl: false });
    fireEvent.click(screen.getByRole('tab', { name: 'Details' }));
    expect(selectedTab().textContent).toBe('Details');
    expect(screen.getByTestId('location').textContent).toBe('/calls');
  });

  it('offers Screen share, with its count, once the meeting has key frames', async () => {
    responses.frames = [frame(30000), frame(60000)];
    renderPage({ url: '/calls/m?tab=screen-share' });
    const tab = await screen.findByRole('tab', { name: 'Screen share (2)' });
    await waitFor(() => expect(selectedTab()).toBe(tab));
    expect(screen.getByTestId('video-timeline')).toBeTruthy();
  });

  it('offers no Screen share tab for a meeting without key frames', async () => {
    renderPage();
    await waitFor(() => expect(screen.getAllByRole('tab')).toHaveLength(4));
    expect(screen.queryByRole('tab', { name: /Screen share/ })).toBeNull();
  });
});

describe('the Summary tab', () => {
  const openSection = (title) => fireEvent.click(screen.getByRole('button', { name: title, expanded: false }));

  it('shows the SUMMARY section open and the others closed, with links to each', () => {
    renderPage({ url: '/calls/m?tab=summary' });
    expect(screen.getByText('Sarah walked through the plan.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'SUMMARY', expanded: true })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'SCREEN SHARE SUMMARY', expanded: false })).toBeTruthy();
    expect(screen.queryByText('Sarah covered Q3.')).toBeNull();
    const toc = screen.getByRole('navigation', { name: 'Summary sections' });
    fireEvent.click(within(toc).getByRole('button', { name: 'SCREEN SHARE SUMMARY' }));
    expect(screen.getByText('Sarah covered Q3.')).toBeTruthy();
  });

  it('lists its sections in the reading order the downloads use, custom ones last in their configured order', () => {
    const stored = JSON.stringify({
      'CHAT & SHARED LINKS': 'Chat.',
      RISKS: 'Risks.',
      DETAILS: 'Details.',
      'SCREEN SHARE SUMMARY': 'Shared.',
      ACTIONS: 'Actions.',
      SUMMARY: 'Sarah walked through the plan.',
      'CUSTOMER QUOTES': 'Quotes.',
    });
    renderPage({ item: { ...ITEM, callSummaryText: stored }, url: '/calls/m?tab=summary' });
    const toc = screen.getByRole('navigation', { name: 'Summary sections' });
    expect(
      within(toc)
        .getAllByRole('button')
        .map((button) => button.textContent),
    ).toEqual([
      'SUMMARY',
      'ACTIONS',
      'DETAILS',
      'SCREEN SHARE SUMMARY',
      'CHAT & SHARED LINKS',
      'RISKS',
      'CUSTOMER QUOTES',
    ]);
  });

  it('opens and closes every section at once, and remembers the choice', () => {
    const { unmount } = renderPage({ url: '/calls/m?tab=summary' });
    fireEvent.click(screen.getByRole('button', { name: 'Expand all' }));
    expect(screen.getByText('Sarah covered Q3.')).toBeTruthy();
    unmount();
    renderPage({ url: '/calls/m?tab=summary' });
    expect(screen.getByText('Sarah covered Q3.')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Collapse all' }));
    expect(screen.queryByText('Sarah walked through the plan.')).toBeNull();
  });

  it.each(['SCREEN SHARE SUMMARY', 'SLIDES PRESENTED'])(
    'shows the frames its %s section names as thumbnails once opened, and opens one on Screen share',
    async (title) => {
      responses.frames = [frame(30000)];
      renderPage({ item: { ...ITEM, callSummaryText: summaryWith(title) }, url: '/calls/m?tab=summary' });
      await screen.findByRole('tab', { name: 'Screen share (1)' });
      const summary = screen.getByText('Sarah walked through the plan.').closest('[role="tabpanel"]');
      // Closed, the section reads no frame and shows none.
      expect(within(summary).queryAllByRole('img')).toHaveLength(0);
      openSection(title);
      const thumbnail = await within(summary).findByRole('img', { name: 'Slide at 00:30' });
      expect(thumbnail.getAttribute('src')).toBe('https://signed.example/30000_thumb.jpg');
      fireEvent.click(thumbnail);
      expect(selectedTab().textContent).toBe('Screen share (1)');
      expect(await screen.findByAltText('Shared screen at 0:30, full size')).toBeTruthy();
    },
  );

  it('lists the chapters once, as the list that moves the transcript', () => {
    renderPage({ url: '/calls/m?tab=summary' });
    expect(screen.getAllByText('Budget review')).toHaveLength(1);
    expect(screen.queryByText('CHAPTERS')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Budget review' }));
    expect(selectedTab().textContent).toBe('Transcript');
  });

  const tocLinks = () =>
    within(screen.getByRole('navigation', { name: 'Summary sections' }))
      .getAllByRole('button')
      .map((button) => button.textContent);
  const PANELS = {
    agenda: 'Introductions\nBudget',
    agendaSource: 'ui',
    meetingContext: '**Goal**: agree the budget',
    checklist: [{ ItemId: 'q1', Text: 'Who owns the budget?', Kind: 'question', Priority: 'must', Status: 'open' }],
  };

  it("links the tab's other sections after the summary's own, in the order they appear", () => {
    renderPage({ item: { ...ITEM, ...PANELS }, url: '/calls/m?tab=summary' });
    expect(tocLinks()).toEqual([
      'SUMMARY',
      'SCREEN SHARE SUMMARY',
      'Chapters',
      'Agenda',
      'Meeting context',
      'Checklist',
    ]);
    const tab = screen.getByText('Sarah walked through the plan.').closest('[role="tabpanel"]');
    const targets = [...tab.querySelectorAll('.summary-tab-target')].map((node) => node.id);
    expect(targets).toEqual([
      SUMMARY_TAB_SECTION_IDS.chapters,
      SUMMARY_TAB_SECTION_IDS.agenda,
      SUMMARY_TAB_SECTION_IDS.meetingContext,
      SUMMARY_TAB_SECTION_IDS.checklist,
    ]);
  });

  it('has no link for a section the tab does not show', () => {
    renderPage({ url: '/calls/m?tab=summary' });
    expect(tocLinks()).toEqual(['SUMMARY', 'SCREEN SHARE SUMMARY', 'Chapters']);
    cleanup();
    const noChapters = JSON.stringify({ SUMMARY: 'Sarah walked through the plan.', ACTIONS: 'Send the deck.' });
    renderPage({ item: { ...ITEM, callSummaryText: noChapters }, url: '/calls/m?tab=summary' });
    expect(tocLinks()).toEqual(['SUMMARY', 'ACTIONS']);
  });

  it('shows the links for a one-section summary when the tab has other sections', () => {
    const summaryOnly = JSON.stringify({ SUMMARY: 'Sarah walked through the plan.' });
    renderPage({ item: { ...ITEM, ...PANELS, callSummaryText: summaryOnly }, url: '/calls/m?tab=summary' });
    expect(tocLinks()).toEqual(['SUMMARY', 'Agenda', 'Meeting context', 'Checklist']);
  });

  it('moves to and focuses the section a link names', () => {
    renderPage({ item: { ...ITEM, ...PANELS }, url: '/calls/m?tab=summary' });
    const toc = screen.getByRole('navigation', { name: 'Summary sections' });
    Element.prototype.scrollIntoView.mockClear();
    fireEvent.click(within(toc).getByRole('button', { name: 'Checklist' }));
    const target = document.getElementById(SUMMARY_TAB_SECTION_IDS.checklist);
    expect(within(target).getByTestId('checklist-panel')).toBeTruthy();
    expect(Element.prototype.scrollIntoView).toHaveBeenCalledWith({ behavior: 'smooth', block: 'start' });
    expect(Element.prototype.scrollIntoView.mock.contexts).toEqual([target]);
    expect(document.activeElement).toBe(target);
  });

  it('opens for a link saved when the tab was called Overview', () => {
    renderPage({ url: '/calls/m?tab=overview' });
    expect(selectedTab().textContent).toBe('Summary');
  });

  it('has no download of its own: the downloads are in the header', () => {
    renderPage({ url: '/calls/m?tab=summary' });
    expect(screen.queryByRole('button', { name: 'Download the summary' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Download' })).toBeTruthy();
  });
});

describe('a message typed in the meeting chat', () => {
  const chat = (id, transcript, startTime, speaker = 'Bo Chen') => ({
    segmentId: id,
    createdAt: `2026-11-03T14:05:${String(startTime).padStart(2, '0')}.000Z`,
    channel: 'MEETING_CHAT',
    speaker,
    transcript,
    startTime,
    endTime: startTime,
    isPartial: false,
  });
  const spoken = (id, channel, speaker, transcript, startTime, endTime) => ({
    segmentId: id,
    createdAt: `2026-11-03T14:05:${String(startTime).padStart(2, '0')}.000Z`,
    channel,
    speaker,
    transcript,
    startTime,
    endTime,
    isPartial: false,
  });
  const WITH_CHAT = {
    [ITEM.callId]: {
      REMOTE: {
        segments: [
          spoken('s1', 'REMOTE', 'Sarah Lee', 'Welcome to the budget review.', 0, 8),
          spoken('s3', 'REMOTE', 'Sarah Lee', 'Any questions?', 30, 34),
        ],
      },
      LOCAL: { segments: [spoken('s2', 'LOCAL', 'Bob Chen', 'Thanks, Sarah.', 20, 24)] },
      MEETING_CHAT: {
        segments: [
          chat('chat-zoom-1', '**not bold** [the doc](https://example.com/doc)', 2),
          chat('chat-zoom-2', '+1', 3),
          chat('chat-zoom-3', 'Budget sheet: https://example.com/budget.', 26, 'Sarah Lee'),
        ],
      },
    },
  };
  const rows = () => [...document.querySelectorAll('[data-row-id]')];
  const rowOf = (text) => rows().find((row) => row.textContent.includes(text));
  const labels = () => [...document.querySelectorAll('.chat-segment-label')].map((l) => l.textContent);

  it('is shown under its sender as chat, as typed, one row per message', () => {
    renderPage({ transcript: WITH_CHAT });
    expect(labels()).toEqual(['Bo Chen · chat', 'Bo Chen · chat', 'Sarah Lee · chat']);
    // Not rendered as markdown: no emphasis and no link; the address is code to copy.
    const first = rowOf('**not bold**');
    expect(first.querySelector('.chat-segment-text').textContent).toBe(
      '**not bold** [the doc](https://example.com/doc)',
    );
    expect(document.querySelector('a[href]')).toBeNull();
    expect([...first.querySelectorAll('code')].map((c) => c.textContent)).toEqual(['https://example.com/doc']);
    expect(within(first).getByRole('button', { name: 'Copy https://example.com/doc' })).toBeTruthy();
    expect(screen.getByText('+1')).toBeTruthy();
  });

  it('is shown at its time among the spoken lines', () => {
    renderPage({ transcript: WITH_CHAT });
    expect(rows().map((row) => row.querySelector('.chat-segment-text, p')?.textContent)).toEqual([
      '**not bold** [the doc](https://example.com/doc)',
      '+1',
      'Welcome to the budget review.',
      'Thanks, Sarah.',
      'Budget sheet: https://example.com/budget.',
      'Any questions?',
    ]);
    expect(within(rowOf('+1')).getByText('00:03.0')).toBeTruthy();
  });

  // The transcript view control and its three choices.
  const viewControl = () => screen.getByRole('toolbar', { name: 'Transcript lines' });
  const chooseView = (name) => fireEvent.click(within(viewControl()).getByRole('button', { name }));
  const chosenView = () =>
    within(viewControl())
      .getAllByRole('button')
      .filter((b) => b.getAttribute('aria-pressed') === 'true')
      .map((b) => b.textContent);

  it('offers no chat sender as a speaker, and a view control after the speaker filter, on speech and chat', () => {
    renderPage({ transcript: WITH_CHAT });
    const filter = screen.getByRole('group', { name: 'Show speakers' });
    // One multiselect for the speakers, with every speaker shown until some are chosen.
    expect(speakerSelect().findTrigger().getElement().textContent).toBe('All speakers');
    expect(speakerOptionLabels()).toEqual(['Sarah Lee', 'Bob Chen']);
    // The view control is the filter's last part. (Cloudscape also renders a
    // Select for narrow screens beside it, which CSS hides at other widths.)
    expect(filter.querySelector('.transcript-chat-filter').contains(viewControl())).toBe(true);
    expect(
      within(viewControl())
        .getAllByRole('button')
        .map((b) => b.textContent),
    ).toEqual(['Speech and chat', 'Speech only', 'Chat only']);
    expect(chosenView()).toEqual(['Speech and chat']);
    expect(document.querySelectorAll('.chat-segment')).toHaveLength(3);
    expect(screen.getByText('Thanks, Sarah.')).toBeTruthy();
  });

  it('hides every chat message and nothing else in speech only, and shows them again in speech and chat', () => {
    renderPage({ transcript: WITH_CHAT });
    chooseView('Speech only');
    expect(chosenView()).toEqual(['Speech only']);
    expect(document.querySelectorAll('.chat-segment')).toHaveLength(0);
    expect(rows()).toHaveLength(3);
    chooseView('Speech and chat');
    expect(document.querySelectorAll('.chat-segment')).toHaveLength(3);
    expect(rows()).toHaveLength(6);
  });

  it('shows only the chat messages in chat only, in time order with their times and copyable links', () => {
    renderPage({ transcript: WITH_CHAT });
    chooseView('Chat only');
    expect(chosenView()).toEqual(['Chat only']);
    expect(screen.queryByText('Thanks, Sarah.')).toBeNull();
    expect(screen.queryByText('Welcome to the budget review.')).toBeNull();
    expect(rows().map((row) => row.querySelector('.chat-segment-text')?.textContent)).toEqual([
      '**not bold** [the doc](https://example.com/doc)',
      '+1',
      'Budget sheet: https://example.com/budget.',
    ]);
    expect(labels()).toEqual(['Bo Chen · chat', 'Bo Chen · chat', 'Sarah Lee · chat']);
    expect(within(rowOf('+1')).getByText('00:03.0')).toBeTruthy();
    expect(within(rowOf('**not bold**')).getByRole('button', { name: 'Copy https://example.com/doc' })).toBeTruthy();
  });

  it('keeps a chat message attachment on its line in chat only', async () => {
    responses.attachments = [
      { CallId: ITEM.callId, AttachmentId: 'a1', SegmentId: 'chat-file', FileName: 'plan.pdf', Status: 'NOT_STORED' },
    ];
    const transcript = {
      [ITEM.callId]: {
        ...WITH_CHAT[ITEM.callId],
        MEETING_CHAT: {
          segments: [...WITH_CHAT[ITEM.callId].MEETING_CHAT.segments, chat('chat-file', '(attachment: plan.pdf)', 28)],
        },
      },
    };
    renderPage({ transcript });
    chooseView('Chat only');
    const row = rowOf('(attachment: plan.pdf)');
    await waitFor(() => expect(within(row).getByTestId('chat-attachment').textContent).toContain('plan.pdf'));
  });

  it('shows the chat in chat only whichever speakers were chosen, and keeps the choice for speech and chat', () => {
    renderPage({ transcript: WITH_CHAT });
    chooseSpeaker('Bob Chen');
    chooseView('Chat only');
    expect(labels()).toHaveLength(3);
    expect(rows()).toHaveLength(3);
    // Nothing to filter while no spoken line is shown.
    expect(createWrapper(screen.getByTestId('transcript-toolbar')).findMultiselect()).toBeNull();
    chooseView('Speech and chat');
    expect(screen.queryByText('Welcome to the budget review.')).toBeNull();
    expect(screen.getByText('Thanks, Sarah.')).toBeTruthy();
    expect(labels()).toHaveLength(3);
  });

  it("keeps the chat beside a chosen speaker's lines, not the speaker's chat alone", () => {
    renderPage({ transcript: WITH_CHAT });
    chooseSpeaker('Bob Chen');
    expect(screen.queryByText('Welcome to the budget review.')).toBeNull();
    expect(screen.getByText('Thanks, Sarah.')).toBeTruthy();
    expect(labels()).toHaveLength(3);
    chooseView('Speech only');
    expect(labels()).toHaveLength(0);
    expect(rows()).toHaveLength(1);
  });

  it('offers the view control with a single speaker, and says why nothing is shown with only chat hidden', () => {
    renderPage({
      transcript: {
        [ITEM.callId]: {
          MEETING_CHAT: { segments: [chat('chat-1', 'hello', 2)] },
        },
      },
    });
    expect(createWrapper(screen.getByTestId('transcript-toolbar')).findMultiselect()).toBeNull();
    chooseView('Speech only');
    expect(screen.getByText('No lines to show with the chat hidden.')).toBeTruthy();
  });

  it('offers no view control when the transcript holds no chat', () => {
    renderPage();
    expect(screen.queryByRole('toolbar', { name: 'Transcript lines' })).toBeNull();
    expect(screen.getByText('Hello everyone.')).toBeTruthy();
  });

  it('searches only the lines the view shows', () => {
    renderPage({ transcript: WITH_CHAT });
    const search = screen.getByRole('searchbox', { name: 'Search the transcript' });
    fireEvent.change(search, { target: { value: 'budget' } });
    expect(screen.getByTestId('transcript-search-count').textContent).toBe('1 of 2');
    chooseView('Chat only');
    expect(screen.getByTestId('transcript-search-count').textContent).toBe('1 of 1');
    expect(rowOf('Budget sheet').className).toContain('transcript-row-match');
    chooseView('Speech only');
    expect(screen.getByTestId('transcript-search-count').textContent).toBe('1 of 1');
    expect(rowOf('Welcome to the budget review.').className).toContain('transcript-row-match');
  });

  it('is found by the search, with its words marked in the plain text', () => {
    renderPage({ transcript: WITH_CHAT });
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search the transcript' }), {
      target: { value: 'budget' },
    });
    expect(screen.getByTestId('transcript-search-count').textContent).toBe('1 of 2');
    const row = rowOf('Budget sheet');
    expect(row.className).toContain('transcript-row-match');
    expect([...row.querySelectorAll('mark.transcript-search-match')].map((m) => m.textContent)).toEqual([
      'Budget',
      'budget',
    ]);
    expect(row.querySelector('code mark').textContent).toBe('budget');
    expect(row.querySelector('.chat-segment-text').textContent).toBe('Budget sheet: https://example.com/budget.');
  });

  it('keeps the sender the chat gave, whatever names the voices are given', () => {
    renderPage({
      transcript: WITH_CHAT,
      item: { ...ITEM, speakerIdentities: JSON.stringify({ identities: { 'MEETING_CHAT#Bo Chen': { name: 'X' } } }) },
    });
    expect(labels()[0]).toBe('Bo Chen · chat');
  });

  it('appears in order as it arrives while the meeting is live', () => {
    const live = { ...ITEM, recordingStatusLabel: IN_PROGRESS_STATUS, recordingStatusIcon: 'in-progress' };
    const at = (chatSegments, speech) => ({
      [ITEM.callId]: {
        REMOTE: { segments: speech },
        MEETING_CHAT: { segments: chatSegments },
      },
    });
    const first = spoken('s1', 'REMOTE', 'Sarah Lee', 'Welcome.', 0, 8);
    const second = spoken('s2', 'REMOTE', 'Sarah Lee', 'Next item.', 12, 15);
    const view = render(
      <MemoryRouter>
        <CallPanel
          item={live}
          callTranscriptPerCallId={at([], [first])}
          setToolsOpen={vi.fn()}
          getCallDetailsFromCallIds={vi.fn()}
        />
      </MemoryRouter>,
    );
    const rerender = (transcript) =>
      view.rerender(
        <MemoryRouter>
          <CallPanel
            item={live}
            callTranscriptPerCallId={transcript}
            setToolsOpen={vi.fn()}
            getCallDetailsFromCallIds={vi.fn()}
          />
        </MemoryRouter>,
      );
    rerender(at([chat('c1', 'first message', 9)], [first]));
    rerender(at([chat('c1', 'first message', 9)], [first, second]));
    rerender(at([chat('c1', 'first message', 9), chat('c2', 'second message', 16)], [first, second]));
    expect(rows().map((row) => row.querySelector('.chat-segment-text, p')?.textContent)).toEqual([
      'Welcome.',
      'first message',
      'Next item.',
      'second message',
    ]);
  });

  it('keeps every channel the meeting has, however many', () => {
    const many = {
      [ITEM.callId]: {
        CHAT_ASSISTANT: { segments: [] },
        AGENT_ASSISTANT: { segments: [] },
        MEETING_ASSISTANT: { segments: [] },
        REMOTE: { segments: [spoken('s1', 'REMOTE', 'Sarah Lee', 'Welcome.', 0, 8)] },
        LOCAL: { segments: [spoken('s2', 'LOCAL', 'Bob Chen', 'Thanks.', 10, 12)] },
        MEETING_CHAT: { segments: [chat('c1', 'hello', 9)] },
      },
    };
    renderPage({ transcript: many });
    expect(screen.getByText('Welcome.')).toBeTruthy();
    expect(screen.getByText('Thanks.')).toBeTruthy();
    expect(screen.getByText('hello')).toBeTruthy();
  });
});

describe('the player kept in step with the transcript', () => {
  const RECORDED = {
    ...ITEM,
    recordingUrl: 'https://bucket.s3.us-east-1.amazonaws.com/lma-audio-recordings/m.wav',
    videoRecordingUrl: 'https://bucket.s3.us-east-1.amazonaws.com/lma-video-recordings/m.mp4',
  };
  const line = (id, channel, speaker, transcript, startTime, endTime) => ({
    segmentId: id,
    createdAt: `2026-11-03T14:05:${String(startTime % 60).padStart(2, '0')}.000Z`,
    channel,
    speaker,
    transcript,
    startTime,
    endTime,
    isPartial: false,
  });
  const LINES = {
    [ITEM.callId]: {
      REMOTE: {
        segments: [
          line('s1', 'REMOTE', 'Sarah Lee', 'Welcome to the budget review.', 0, 8),
          line('s3', 'REMOTE', 'Sarah Lee', 'The budget is four percent under plan.', 330, 340),
        ],
      },
      LOCAL: { segments: [line('s2', 'LOCAL', 'Bob Chen', 'Thanks, Sarah.', 20, 24)] },
    },
  };
  const keyframe = (seconds, videoOffset) => ({ ...frame(seconds * 1000), VideoOffset: videoOffset });

  const media = () =>
    document.querySelector('[data-testid="meeting-player"] video, [data-testid="meeting-player"] audio');
  const openRecording = async ({ item = RECORDED, ...options } = {}) => {
    const view = renderPage({ item, transcript: LINES, url: '/calls/m?tab=transcript', ...options });
    await waitFor(() => expect(media()?.getAttribute('src')).toBe('https://signed.example/x'));
    loadMedia(media(), 1200);
    return view;
  };
  // By the row's whole text: a search's marks split it into pieces.
  const rowOf = (text) => [...document.querySelectorAll('[data-row-id]')].find((row) => row.textContent.includes(text));

  it('is not shown while the meeting is live, and the times are not links', () => {
    renderPage({
      item: { ...RECORDED, recordingStatusLabel: IN_PROGRESS_STATUS, recordingStatusIcon: 'in-progress' },
      transcript: LINES,
    });
    expect(screen.queryByTestId('meeting-player')).toBeNull();
    expect(screen.queryByRole('button', { name: /^Play from/ })).toBeNull();
  });

  it('plays the recording through a link the server signs for this meeting', async () => {
    meetingRecordingLinks.mockClear();
    sign.mockClear();
    await openRecording();
    expect(meetingRecordingLinks).toHaveBeenCalledWith(ITEM.callId);
    expect(new Set(meetingRecordingLinks.mock.calls.map(([callId]) => callId))).toEqual(new Set([ITEM.callId]));
    expect(sign).toHaveBeenCalledWith(RECORDED.videoRecordingUrl);
    // The Details tab's file link asks the same reader, by the stored link.
    fireEvent.click(screen.getByRole('tab', { name: 'Details' }));
    const open = vi.spyOn(window, 'open').mockReturnValue({ location: {}, close: vi.fn() });
    try {
      fireEvent.click(screen.getByRole('button', { name: 'Open the audio recording file in a new tab' }));
      await waitFor(() => expect(sign).toHaveBeenCalledWith(RECORDED.recordingUrl));
    } finally {
      open.mockRestore();
    }
  });

  it('plays the video on the Transcript tab, and the Details tab has no player of its own', async () => {
    await openRecording();
    expect(media().tagName).toBe('VIDEO');
    expect(media().closest('[role="tabpanel"]')).toBe(screen.getByText('Thanks, Sarah.').closest('[role="tabpanel"]'));
    expect(document.querySelectorAll('video, audio')).toHaveLength(1);
    fireEvent.click(screen.getByRole('tab', { name: 'Details' }));
    expect(screen.getByRole('button', { name: 'Play the video recording' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Open the audio recording file in a new tab' })).toBeTruthy();
  });

  describe('a Virtual Participant meeting', () => {
    const vpJoined = () => {
      responses.vps = [{ id: 'vp-1', CallId: ITEM.callId, meetingPlatform: 'ZOOM', vncReady: false }];
    };

    it('plays the audio when its video has no key frames, says why, and keeps the video selectable', async () => {
      vpJoined();
      renderPage({ item: RECORDED, transcript: LINES });
      await waitFor(() => expect(media()?.tagName).toBe('AUDIO'));
      expect(screen.getByTestId('meeting-player-hint').textContent).toMatch(/no key frames/);
      fireEvent.click(screen.getByRole('tab', { name: 'Details' }));
      expect(screen.getByText(/plays the audio recording for this meeting/)).toBeTruthy();
      fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
      fireEvent.click(screen.getByRole('button', { name: 'Video' }));
      await waitFor(() => expect(media()?.tagName).toBe('VIDEO'));
      expect(screen.queryByTestId('meeting-player-hint')).toBeNull();
    });

    it('plays the video when its key frames line it up', async () => {
      vpJoined();
      responses.frames = [keyframe(300, 330)];
      renderPage({ item: RECORDED, transcript: LINES });
      await screen.findByRole('tab', { name: 'Screen share (1)' });
      await waitFor(() => expect(media()?.tagName).toBe('VIDEO'));
      expect(screen.queryByTestId('meeting-player-hint')).toBeNull();
    });

    it('plays the video recording from the Details tab when asked', async () => {
      vpJoined();
      renderPage({ item: RECORDED, transcript: LINES, url: '/calls/m?tab=details' });
      await waitFor(() => expect(media()?.tagName).toBe('AUDIO'));
      fireEvent.click(screen.getByRole('button', { name: 'Play the video recording' }));
      expect(selectedTab().textContent).toBe('Transcript');
      await waitFor(() => expect(media()?.tagName).toBe('VIDEO'));
      await waitFor(() => expect(media().getAttribute('src')).toBe('https://signed.example/x'));
      loadMedia(media(), 1200);
      expect(media().paused).toBe(false);
    });
  });

  it('plays the video of a meeting without a Virtual Participant even with no key frames', async () => {
    await openRecording();
    await waitFor(() => expect(screen.getAllByRole('tab')).toHaveLength(4));
    expect(media().tagName).toBe('VIDEO');
  });

  describe('a video the browser cannot decode', () => {
    const undecodable = (element) => {
      Object.defineProperty(element, 'error', { configurable: true, value: { code: 3 } });
      fireEvent(element, new Event('error'));
    };
    const audioLoaded = async () => {
      await waitFor(() => expect(media()?.tagName).toBe('AUDIO'));
      await waitFor(() => expect(media().getAttribute('src')).toBe('https://signed.example/x'));
      loadMedia(media(), 1200);
    };

    it('plays the audio recording instead when the video cannot be decoded before it loads, and says so', async () => {
      renderPage({ item: RECORDED, transcript: LINES, url: '/calls/m?tab=transcript' });
      await waitFor(() => expect(media()?.getAttribute('src')).toBe('https://signed.example/x'));
      expect(media().tagName).toBe('VIDEO');
      sign.mockClear();
      undecodable(media());
      await audioLoaded();
      expect(sign).toHaveBeenCalledWith(RECORDED.recordingUrl);
      expect(screen.getByTestId('meeting-player-hint').textContent).toBe(
        'The video could not be played, so the audio recording is playing instead.',
      );
      expect(screen.queryByText('The recording could not be loaded.')).toBeNull();
      expect(media().currentTime).toBe(0);
      fireEvent.click(screen.getByRole('button', { name: 'Play' }));
      expect(media().paused).toBe(false);
    });

    it('plays the audio recording on from the same place when the video stops decoding as it plays', async () => {
      await openRecording();
      fireEvent.click(screen.getByRole('button', { name: 'Play from 00:20.0' }));
      act(() => {
        media().currentTime = 33;
        fireEvent(media(), new Event('timeupdate'));
      });
      undecodable(media());
      await audioLoaded();
      expect(media().currentTime).toBe(33);
      expect(media().paused).toBe(false);
      expect(screen.getByTestId('meeting-player-hint').textContent).toMatch(/audio recording is playing instead/);
      // The video can be chosen again.
      fireEvent.click(screen.getByRole('button', { name: 'Video' }));
      await waitFor(() => expect(media()?.tagName).toBe('VIDEO'));
      expect(screen.queryByTestId('meeting-player-hint')).toBeNull();
    });

    it('says the recording could not be loaded when the meeting has no audio recording', async () => {
      renderPage({ item: { ...RECORDED, recordingUrl: '' }, transcript: LINES, url: '/calls/m?tab=transcript' });
      await waitFor(() => expect(media()?.getAttribute('src')).toBe('https://signed.example/x'));
      undecodable(media());
      expect(await screen.findByText('The recording could not be loaded.')).toBeTruthy();
      expect(document.querySelector('audio')).toBeNull();
    });

    it('signs the video link again for an error that is not a decoding one, and stays on the video', async () => {
      await openRecording();
      sign.mockClear();
      Object.defineProperty(media(), 'error', { configurable: true, value: { code: 2 } });
      fireEvent(media(), new Event('error'));
      await waitFor(() => expect(sign).toHaveBeenCalledWith(RECORDED.videoRecordingUrl, { fresh: true }));
      expect(media().tagName).toBe('VIDEO');
      expect(screen.queryByTestId('meeting-player-hint')).toBeNull();
    });
  });

  it('plays the audio when that is the only recording', async () => {
    await openRecording({ item: { ...RECORDED, videoRecordingUrl: '' } });
    expect(media().tagName).toBe('AUDIO');
  });

  it("plays from a line's time when it is clicked, and highlights the line", async () => {
    await openRecording();
    fireEvent.click(screen.getByRole('button', { name: 'Play from 00:20.0' }));
    expect(media().currentTime).toBe(20);
    expect(media().paused).toBe(false);
    expect(rowOf('Thanks, Sarah.').getAttribute('aria-current')).toBe('true');
    expect(rowOf('Welcome to the budget review.').getAttribute('aria-current')).toBeNull();
  });

  it('moves the highlight with the recording, on the clock the key frames give', async () => {
    // The video started 30 s before transcription, as a Virtual Participant's does.
    responses.frames = [keyframe(300, 330)];
    await openRecording();
    await screen.findByRole('tab', { name: 'Screen share (1)' });
    fireEvent.click(screen.getByRole('button', { name: 'Play from 05:30.0' }));
    expect(media().currentTime).toBe(360);
    act(() => {
      media().currentTime = 52;
      fireEvent(media(), new Event('timeupdate'));
    });
    expect(rowOf('Thanks, Sarah.').getAttribute('aria-current')).toBe('true');
  });

  it('passes over a chat message while following the recording, and plays from its time when clicked', async () => {
    const withChat = {
      [ITEM.callId]: {
        ...LINES[ITEM.callId],
        MEETING_CHAT: {
          segments: [{ ...line('c1', 'MEETING_CHAT', 'Alice', 'Slides: https://example.com/s', 21, 21) }],
        },
      },
    };
    await openRecording({ transcript: withChat });
    // The chat message sits inside "Thanks, Sarah." (20-24 s): that line is the one heard.
    fireEvent.click(screen.getByRole('button', { name: 'Play from 00:21.0' }));
    expect(media().currentTime).toBe(21);
    expect(media().paused).toBe(false);
    expect(rowOf('Slides:').getAttribute('aria-current')).toBeNull();
    expect(rowOf('Thanks, Sarah.').getAttribute('aria-current')).toBe('true');
    act(() => {
      media().currentTime = 26;
      fireEvent(media(), new Event('timeupdate'));
    });
    expect(rowOf('Slides:').getAttribute('aria-current')).toBeNull();
  });

  it('marks the chapters on the seek bar', async () => {
    await openRecording();
    expect(screen.getAllByTestId('meeting-player-marker').map((m) => m.getAttribute('aria-label'))).toEqual([
      'Chapter at 00:00: Welcome',
      'Chapter at 05:12: Budget review',
    ]);
  });

  it("marks the Screen share tab's frames on the seek bar as screen shares, beside the chapters", async () => {
    responses.frames = [keyframe(60, 90), keyframe(300, 330), { ...keyframe(400, 430), DuplicateOf: 'x' }];
    await openRecording();
    await waitFor(() => expect(screen.getAllByTestId('meeting-player-share-marker')).toHaveLength(2));
    expect(screen.getAllByTestId('meeting-player-share-marker').map((m) => m.getAttribute('aria-label'))).toEqual([
      'Screen share at 1:00',
      'Screen share at 5:00',
    ]);
    expect(screen.getByTestId('meeting-player-legend').textContent).toBe('2 chapters2 screen shares');
  });

  it('opens the Transcript tab and plays from a chapter selected on the Summary tab', async () => {
    await openRecording({ url: '/calls/m?tab=summary' });
    fireEvent.click(screen.getByRole('button', { name: 'Budget review' }));
    expect(selectedTab().textContent).toBe('Transcript');
    expect(media().currentTime).toBe(312);
    expect(media().paused).toBe(false);
  });

  it('moves the player to a frame selected on Screen share without playing, and plays from it on request', async () => {
    responses.frames = [keyframe(300, 330)];
    await openRecording({ url: '/calls/m?tab=screen-share' });
    fireEvent.click(await screen.findByTitle('Key frame at 5:00'));
    expect(media().currentTime).toBe(330);
    expect(media().paused).toBe(true);
    expect(selectedTab().textContent).toBe('Screen share (1)');
    fireEvent.click(screen.getByRole('button', { name: 'Play recording from here' }));
    expect(selectedTab().textContent).toBe('Transcript');
    expect(media().paused).toBe(false);
  });

  it('moves the player to a slide named in the summary', async () => {
    responses.frames = [frame(30000)];
    await openRecording({ url: '/calls/m?tab=summary' });
    await screen.findByRole('tab', { name: 'Screen share (1)' });
    fireEvent.click(screen.getByRole('button', { name: 'SCREEN SHARE SUMMARY', expanded: false }));
    fireEvent.click(await screen.findByRole('img', { name: 'Slide at 00:30' }));
    expect(selectedTab().textContent).toBe('Screen share (1)');
    expect(media().currentTime).toBe(30);
    expect(media().paused).toBe(true);
  });

  it('pauses when another tab is opened', async () => {
    await openRecording();
    fireEvent.click(screen.getByRole('button', { name: 'Play from 00:20.0' }));
    fireEvent.click(screen.getByRole('tab', { name: 'Summary' }));
    expect(media().paused).toBe(true);
  });

  it('plays and pauses on Space and moves 5 seconds on the arrows, but not while typing', async () => {
    await openRecording();
    fireEvent.keyDown(document.body, { key: ' ', code: 'Space' });
    expect(media().paused).toBe(false);
    fireEvent.keyDown(document.body, { key: ' ', code: 'Space' });
    expect(media().paused).toBe(true);
    fireEvent.keyDown(document.body, { key: 'ArrowRight' });
    fireEvent.keyDown(document.body, { key: 'ArrowRight' });
    expect(media().currentTime).toBe(10);
    fireEvent.keyDown(document.body, { key: 'ArrowLeft' });
    expect(media().currentTime).toBe(5);
    const search = screen.getByRole('searchbox', { name: 'Search the transcript' });
    fireEvent.keyDown(search, { key: ' ', code: 'Space' });
    fireEvent.keyDown(search, { key: 'ArrowLeft' });
    expect(media().paused).toBe(true);
    expect(media().currentTime).toBe(5);
  });

  it('leaves the keys alone on another tab', async () => {
    await openRecording({ url: '/calls/m?tab=details' });
    fireEvent.keyDown(document.body, { key: ' ', code: 'Space' });
    expect(media().paused).toBe(true);
  });

  it('marks the lines holding a search and steps through them', async () => {
    await openRecording();
    const search = screen.getByRole('searchbox', { name: 'Search the transcript' });
    fireEvent.change(search, { target: { value: 'budget' } });
    expect(screen.getByTestId('transcript-search-count').textContent).toBe('1 of 2');
    expect([...document.querySelectorAll('mark.transcript-search-match')].map((m) => m.textContent)).toEqual([
      'budget',
      'budget',
    ]);
    expect(rowOf('Thanks, Sarah.').className).not.toContain('transcript-row-match');
    expect(rowOf('Welcome to the budget review.').className).toContain('transcript-row-match-active');
    fireEvent.click(screen.getByRole('button', { name: 'Next match' }));
    expect(screen.getByTestId('transcript-search-count').textContent).toBe('2 of 2');
    expect(rowOf('The budget is four percent under plan.').className).toContain('transcript-row-match-active');
    fireEvent.click(screen.getByRole('button', { name: 'Next match' }));
    expect(screen.getByTestId('transcript-search-count').textContent).toBe('1 of 2');
    fireEvent.change(search, { target: { value: 'nothing like it' } });
    expect(screen.getByTestId('transcript-search-count').textContent).toBe('No matches');
  });

  it('shows only the speakers chosen', async () => {
    await openRecording();
    chooseSpeaker('Bob Chen');
    expect(screen.queryByText('Welcome to the budget review.')).toBeNull();
    expect(screen.getByText('Thanks, Sarah.')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'All speakers' }));
    expect(screen.getByText('Welcome to the budget review.')).toBeTruthy();
  });

  it('has no session selector for a meeting captured in one session', async () => {
    await openRecording();
    expect(screen.queryByTestId('meeting-player-sessions')).toBeNull();
  });
});

describe('the player of a meeting continued in a second session', () => {
  // Session 2 starts at 317 s on the transcript's clock; each session has an
  // audio recording of its own, which starts at 0.
  const AUDIO_1 = 'https://bucket.s3.us-east-1.amazonaws.com/lma-audio-recordings/m.wav';
  const AUDIO_2 = 'https://bucket.s3.us-east-1.amazonaws.com/lma-audio-recordings/m_s2.wav';
  const CONTINUED = {
    ...ITEM,
    recordingUrl: AUDIO_2,
    recordingUrls: [AUDIO_1, AUDIO_2],
    recordingUrlSessions: [1, 2],
    sessions: [{ SessionNumber: 2, OffsetSeconds: 317, StartedAt: '2026-11-03T15:00:00.000Z' }],
    sessionNumber: 2,
    sessionOffsetSeconds: 317,
    sessionStartedNumber: 2,
  };
  const line = (id, speaker, transcript, startTime, endTime) => ({
    segmentId: id,
    createdAt: `2026-11-03T14:05:${String(startTime % 60).padStart(2, '0')}.000Z`,
    channel: 'REMOTE',
    speaker,
    transcript,
    startTime,
    endTime,
    isPartial: false,
  });
  const LINES = {
    [ITEM.callId]: {
      REMOTE: {
        segments: [
          line('s1', 'Sarah Lee', 'Thanks for joining.', 20, 24),
          line('s2-s1', 'Sarah Lee', 'We are back after the break.', 330, 340),
        ],
      },
    },
  };
  const media = () => document.querySelector('[data-testid="meeting-player"] audio');
  const rowOf = (text) => [...document.querySelectorAll('[data-row-id]')].find((row) => row.textContent.includes(text));
  // Each file signed under a link of its own, so the test can tell them apart.
  const signedOf = (url) => `${url}?signed`;
  const playing = async (url, duration) => {
    await waitFor(() => expect(media()?.getAttribute('src')).toBe(signedOf(url)));
    loadMedia(media(), duration);
  };

  beforeEach(() => {
    sign.mockImplementation((url) => Promise.resolve(signedOf(url)));
  });
  afterEach(() => {
    sign.mockResolvedValue('https://signed.example/x');
  });

  it("starts on the first session's recording and offers both sessions", async () => {
    renderPage({ item: CONTINUED, transcript: LINES });
    await playing(AUDIO_1, 300);
    const selector = screen.getByTestId('meeting-player-sessions');
    expect(within(selector).getByRole('button', { name: 'Session 1 (from 0:00)' })).toBeTruthy();
    expect(within(selector).getByRole('button', { name: 'Session 2 (from 5:17)' })).toBeTruthy();
  });

  it("plays a second-session line from its own file at the line's time less the session's start", async () => {
    renderPage({ item: CONTINUED, transcript: LINES });
    await playing(AUDIO_1, 300);
    fireEvent.click(screen.getByRole('button', { name: 'Play from 05:30.0' }));
    await playing(AUDIO_2, 120);
    expect(media().currentTime).toBe(13);
    expect(media().paused).toBe(false);
    expect(rowOf('We are back after the break.').getAttribute('aria-current')).toBe('true');
    // And back: a first-session line plays the first session's file.
    fireEvent.click(screen.getByRole('button', { name: 'Play from 00:20.0' }));
    await playing(AUDIO_1, 300);
    expect(media().currentTime).toBe(20);
    expect(rowOf('Thanks for joining.').getAttribute('aria-current')).toBe('true');
  });

  it('follows the second session on the transcript timeline as it plays', async () => {
    renderPage({ item: CONTINUED, transcript: LINES });
    await playing(AUDIO_1, 300);
    fireEvent.click(within(screen.getByTestId('meeting-player-sessions')).getByRole('button', { name: /^Session 2/ }));
    await playing(AUDIO_2, 120);
    act(() => {
      media().play();
      media().currentTime = 15;
      fireEvent(media(), new Event('timeupdate'));
    });
    expect(rowOf('We are back after the break.').getAttribute('aria-current')).toBe('true');
    expect(rowOf('Thanks for joining.').getAttribute('aria-current')).toBeNull();
  });

  it("plays on into the second session's recording when the first ends", async () => {
    renderPage({ item: CONTINUED, transcript: LINES });
    await playing(AUDIO_1, 300);
    act(() => {
      media().play();
      media().currentTime = 300;
      fireEvent(media(), new Event('ended'));
    });
    await playing(AUDIO_2, 120);
    expect(media().currentTime).toBe(0);
    expect(media().paused).toBe(false);
  });

  it("lists each session's recording on the Details tab, and plays one from its session's start", async () => {
    renderPage({ item: CONTINUED, transcript: LINES, url: '/calls/m?tab=details' });
    expect(await screen.findByText('Audio recording, Session 1 (from 0:00)')).toBeTruthy();
    expect(screen.getByText('Audio recording, Session 2 (from 5:17)')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Play the session 2 audio recording' }));
    expect(selectedTab().textContent).toBe('Transcript');
    await playing(AUDIO_2, 120);
    expect(media().currentTime).toBe(0);
    expect(media().paused).toBe(false);
  });

  it("plays the loaded session's recording from its start from the Details tab, not from where it was", async () => {
    renderPage({ item: CONTINUED, transcript: LINES });
    await playing(AUDIO_1, 300);
    fireEvent.click(screen.getByRole('button', { name: 'Play from 05:30.0' }));
    await playing(AUDIO_2, 120);
    expect(media().currentTime).toBe(13);
    fireEvent.click(screen.getByRole('tab', { name: 'Details' }));
    fireEvent.click(screen.getByRole('button', { name: 'Play the session 2 audio recording' }));
    expect(selectedTab().textContent).toBe('Transcript');
    expect(media().currentTime).toBe(0);
    expect(media().paused).toBe(false);
  });
});

describe('the meeting assistant panel', () => {
  const LIVE = { ...ITEM, recordingStatusLabel: IN_PROGRESS_STATUS, recordingStatusIcon: 'in-progress' };
  const assistantButton = () => screen.getByRole('button', { name: /^Live panel/ });
  const panel = () => document.getElementById('meeting-assistant-panel');
  const chatFrame = () => document.querySelector('iframe[src*="strands-chat.html"]');
  const fromFrame = (data, source = chatFrame().contentWindow) =>
    act(() => {
      window.dispatchEvent(new MessageEvent('message', { data, origin: window.location.origin, source }));
    });

  // The page's measured width: wide enough for the panel beside the tabs
  // unless a test narrows it.
  let pageWidth;
  // A user who has closed the panel before, for tests that start from closed.
  const chooseClosed = () => window.localStorage.setItem('lma-meeting-assistant-open:alice', 'false');

  beforeEach(() => {
    vi.stubEnv('VITE_ENABLE_AGENT_ASSIST', 'true');
    window.localStorage.clear();
    bridge.options = null;
    pageWidth = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(1200);
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    pageWidth.mockRestore();
  });

  it('shows the Live panel without the chat when the assistant is not enabled', () => {
    vi.stubEnv('VITE_ENABLE_AGENT_ASSIST', 'false');
    renderPage({ item: LIVE });
    expect(assistantButton()).toBeTruthy();
    expect(panel()).not.toBeNull();
    expect(screen.getByTestId('live-feed')).toBeTruthy();
    expect(chatFrame()).toBeNull();
  });

  it('starts open beside the tabs when the user has made no choice, and closes to give the tabs the full width', () => {
    renderPage();
    const body = document.querySelector('.meeting-body');
    expect(assistantButton().getAttribute('aria-pressed')).toBe('true');
    expect(panel().hidden).toBe(false);
    expect(chatFrame()).not.toBeNull();
    expect(body.classList.contains('meeting-body-assistant-open')).toBe(true);
    expect(body.classList.contains('meeting-body-assistant-overlay')).toBe(false);
    // Opening by itself does not take the focus.
    expect(document.activeElement).toBe(document.body);

    fireEvent.click(assistantButton());
    expect(assistantButton().getAttribute('aria-pressed')).toBe('false');
    expect(panel().hidden).toBe(true);
    expect(body.classList.contains('meeting-body-assistant-open')).toBe(false);
  });

  it('starts closed where it would lie over the tabs, when the user has made no choice', () => {
    pageWidth.mockReturnValue(600);
    renderPage();
    expect(assistantButton().getAttribute('aria-pressed')).toBe('false');
    expect(chatFrame()).toBeNull();
    fireEvent.click(assistantButton());
    expect(panel().hidden).toBe(false);
    expect(document.querySelector('.meeting-body').classList.contains('meeting-body-assistant-overlay')).toBe(true);
  });

  it('starts closed for a user who closed it, even on a wide page', () => {
    chooseClosed();
    renderPage();
    expect(assistantButton().getAttribute('aria-pressed')).toBe('false');
    expect(chatFrame()).toBeNull();
    expect(document.querySelector('.meeting-body').classList.contains('meeting-body-assistant-open')).toBe(false);
  });

  it('remembers whether the user left it open', () => {
    chooseClosed();
    const first = renderPage();
    fireEvent.click(assistantButton());
    first.unmount();

    const second = renderPage();
    expect(assistantButton().getAttribute('aria-pressed')).toBe('true');
    fireEvent.click(assistantButton());
    second.unmount();

    renderPage();
    expect(assistantButton().getAttribute('aria-pressed')).toBe('false');
  });

  it('opens by itself the first time a live meeting is viewed, without taking the focus', () => {
    chooseClosed();
    pageWidth.mockReturnValue(600);
    const first = renderPage({ item: LIVE });
    expect(assistantButton().getAttribute('aria-pressed')).toBe('true');
    expect(panel().hidden).toBe(false);
    expect(document.activeElement).toBe(document.body);
    fireEvent.click(assistantButton());
    first.unmount();

    // Seen once; from then on it is as the user left it.
    renderPage({ item: LIVE });
    expect(assistantButton().getAttribute('aria-pressed')).toBe('false');
  });

  it('keeps the same chat frame across tab changes and closing and reopening', () => {
    chooseClosed();
    renderPage();
    fireEvent.click(assistantButton());
    const chat = chatFrame();

    fireEvent.click(screen.getByRole('tab', { name: 'Summary' }));
    expect(chatFrame()).toBe(chat);
    expect(panel().hidden).toBe(false);

    fireEvent.click(assistantButton());
    expect(panel().hidden).toBe(true);
    expect(chatFrame()).toBe(chat);

    fireEvent.click(screen.getByRole('tab', { name: 'Details' }));
    fireEvent.click(assistantButton());
    expect(panel().hidden).toBe(false);
    expect(chatFrame()).toBe(chat);
  });

  it('opens the panel and puts the focus in the composer on "/", but not while typing', () => {
    chooseClosed();
    renderPage();
    fireEvent.keyDown(document.body, { key: '/' });
    expect(assistantButton().getAttribute('aria-pressed')).toBe('true');
    const chat = chatFrame();
    expect(document.activeElement).toBe(chat);
    const post = vi.spyOn(chat.contentWindow, 'postMessage');
    const search = screen.getByRole('searchbox', { name: 'Search the transcript' });
    search.focus();
    fireEvent.keyDown(search, { key: '/' });
    expect(document.activeElement).toBe(search);
    expect(post).not.toHaveBeenCalled();
    search.blur();
    fireEvent.keyDown(document.body, { key: '/' });
    expect(post).toHaveBeenCalledWith({ type: 'STRANDS_FOCUS_INPUT' }, window.location.origin);
  });

  it('puts the focus in the composer when opened', () => {
    chooseClosed();
    renderPage();
    fireEvent.click(assistantButton());
    const chat = chatFrame();
    const post = vi.spyOn(chat.contentWindow, 'postMessage');
    fireEvent.click(assistantButton());
    fireEvent.click(assistantButton());
    expect(document.activeElement).toBe(chat);
    expect(post).toHaveBeenCalledWith({ type: 'STRANDS_FOCUS_INPUT' }, window.location.origin);
  });

  it('closes on Escape from within the panel, returning the focus to the Live panel button', () => {
    chooseClosed();
    renderPage();
    fireEvent.click(assistantButton());
    const close = within(panel()).getByRole('button', { name: /^Close the/ });
    close.focus();
    fireEvent.keyDown(close, { key: 'Escape' });
    expect(panel().hidden).toBe(true);
    expect(assistantButton().getAttribute('aria-pressed')).toBe('false');
    expect(document.activeElement).toBe(assistantButton());
  });

  it('closes on Escape pressed in the chat frame, and ignores the message from any other window', () => {
    chooseClosed();
    renderPage();
    fireEvent.click(assistantButton());
    fromFrame({ type: 'STRANDS_ESCAPE' }, window);
    expect(panel().hidden).toBe(false);
    fromFrame({ type: 'STRANDS_ESCAPE' });
    expect(panel().hidden).toBe(true);
  });

  it('leaves Escape alone when the focus is elsewhere on the page', () => {
    chooseClosed();
    renderPage();
    fireEvent.click(assistantButton());
    fireEvent.keyDown(screen.getByRole('tab', { name: 'Transcript' }), { key: 'Escape' });
    expect(panel().hidden).toBe(false);
  });

  it("opens the Transcript tab at a frame the assistant showed, from the frame's Show in transcript", () => {
    chooseClosed();
    renderPage();
    fireEvent.click(assistantButton());
    fireEvent.click(screen.getByRole('tab', { name: 'Summary' }));
    expect(selectedTab().textContent).toBe('Summary');
    fromFrame({ type: 'STRANDS_SHOW_IN_TRANSCRIPT', frameId: '0000030000-ab12cd' });
    expect(selectedTab().textContent).toBe('Transcript');
    // Beside the tabs, the panel stays open.
    expect(panel().hidden).toBe(false);
  });

  it('lies over the tabs on a narrow page, and makes way when it shows a moment in the transcript', () => {
    pageWidth.mockReturnValue(600);
    renderPage();
    fireEvent.click(assistantButton());
    const body = document.querySelector('.meeting-body');
    expect(body.classList.contains('meeting-body-assistant-overlay')).toBe(true);
    fireEvent.click(screen.getByRole('tab', { name: 'Summary' }));
    fromFrame({ type: 'STRANDS_SHOW_IN_TRANSCRIPT', frameId: '0000030000-ab12cd' });
    expect(selectedTab().textContent).toBe('Transcript');
    expect(panel().hidden).toBe(true);
    // Closed for the viewer, not by them: the choice to have it open is kept.
    expect(window.localStorage.getItem('lma-meeting-assistant-open:alice')).toBe('true');
  });

  it('is sized again to the window when the header above it changes height', () => {
    const observers = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        constructor(callback) {
          this.callback = callback;
          this.targets = [];
          observers.push(this);
        }

        observe(target) {
          this.targets.push(target);
        }

        disconnect() {
          this.targets = [];
        }
      },
    );
    let top = 200;
    const rect = vi
      .spyOn(HTMLElement.prototype, 'getBoundingClientRect')
      .mockImplementation(() => ({ top, left: 0, right: 0, bottom: 0, width: 0, height: 0 }));
    try {
      renderPage();
      const body = document.querySelector('.meeting-body');
      const height = () => body.style.getPropertyValue('--meeting-assistant-height');
      expect(height()).toBe(`${window.innerHeight - 200 - 12}px`);
      const observer = observers.find((o) => o.targets.includes(body));
      // The same observer watches the header.
      const title = screen.getByTestId('meeting-title');
      expect(observer.targets.some((target) => target !== body && target.contains(title))).toBe(true);
      // Speaker names arrive and the header grows: the panel starts lower.
      top = 260;
      act(() => observer.callback());
      expect(height()).toBe(`${window.innerHeight - 260 - 12}px`);
    } finally {
      rect.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it('marks the Live panel button when an answer finishes while the panel is closed', () => {
    chooseClosed();
    renderPage();
    act(() => bridge.options.onAnswerComplete());
    expect(assistantButton().textContent).toContain('new answer');
    fireEvent.click(assistantButton());
    expect(assistantButton().textContent).not.toContain('new answer');
    act(() => bridge.options.onAnswerComplete());
    expect(assistantButton().textContent).not.toContain('new answer');
  });

  it('shows the live view at the top of the Transcript tab when the assistant opens it', async () => {
    responses.vps = [{ id: 'vp-1', CallId: ITEM.callId, meetingPlatform: 'ZOOM', vncReady: true }];
    renderPage({ item: LIVE });
    expect((await screen.findAllByText('Zoom')).length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole('tab', { name: 'Summary' }));
    expect(screen.queryByTestId('vnc')).toBeNull();
    act(() => responses.vncToggle.next({ data: { onVNCPreviewToggle: { Success: true, Action: 'open' } } }));
    expect(selectedTab().textContent).toBe('Transcript');
    expect(screen.getByTestId('vnc')).not.toBeNull();
    act(() => responses.vncToggle.next({ data: { onVNCPreviewToggle: { Success: true, Action: 'close' } } }));
    expect(screen.queryByTestId('vnc')).toBeNull();
  });

  it("opens as an embed asks, without changing the user's remembered choice", () => {
    chooseClosed();
    pageWidth.mockReturnValue(600);
    const embed = renderPage({ tabInUrl: false, assistantDefaultOpen: true });
    expect(panel().hidden).toBe(false);
    fireEvent.click(assistantButton());
    fireEvent.click(assistantButton());
    embed.unmount();
    renderPage();
    expect(assistantButton().getAttribute('aria-pressed')).toBe('false');
    expect(window.localStorage.getItem('lma-meeting-assistant-open:alice')).toBe('false');
  });
});

describe('the Download menu', () => {
  const openMenu = () => fireEvent.click(screen.getByRole('button', { name: 'Download' }));
  const menuItems = () => screen.getAllByRole('menuitem').map((item) => item.textContent);

  // An expandable group positions its submenu against an ancestor that clips
  // overflow, which jsdom's default styles never give it.
  const expandGroup = (name) => {
    [...document.body.children].forEach((child) => {
      // eslint-disable-next-line no-param-reassign -- the test's own render container
      child.style.overflow = 'hidden';
    });
    fireEvent.click(screen.getByRole('menuitem', { name }));
  };
  const GROUPS = [
    'Summary',
    'Transcript',
    'Recordings',
    'Screen share',
    'Whiteboards (PDF)',
    'Chat attachments',
    'Meeting pack (PDF files)…',
    'Email participants…',
    'Meeting export (.json)',
    'Everything (.zip)',
  ];
  const FORMATS = ['Word (.docx)', 'PDF (.pdf)', 'Web page (.html)', 'Markdown (.md)', 'Plain text (.txt)'];

  it('offers each kind of file in its own group', () => {
    renderPage();
    openMenu();
    expect(menuItems()).toEqual(GROUPS);
  });

  it('offers the summary and the transcript in the same formats, and a copy of each as Markdown', () => {
    renderPage();
    openMenu();
    expandGroup('Summary');
    expect(menuItems()).toEqual(['Summary', ...FORMATS, 'Copy to clipboard (Markdown)', ...GROUPS.slice(1)]);
    expandGroup('Transcript');
    const shown = menuItems();
    const transcript = shown.slice(shown.indexOf('Transcript') + 1, shown.indexOf('Recordings'));
    expect(transcript).toEqual([...FORMATS, 'Excel (.xlsx)', 'Copy to clipboard (Markdown)']);
  });

  it('disables the screen share downloads, with the reason, for a meeting nothing was shared in', () => {
    renderPage();
    openMenu();
    expandGroup('Screen share');
    ['Slides (PDF)', 'Key frames (.zip)'].forEach((name) => {
      expect(
        screen.getByRole('menuitem', { name: new RegExp(name.replace(/[()]/g, '\\$&')) }).getAttribute('aria-disabled'),
      ).toBe('true');
    });
  });

  it('copies the summary as Markdown, and says so', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    renderPage();
    openMenu();
    expandGroup('Summary');
    fireEvent.click(screen.getAllByRole('menuitem', { name: /Copy to clipboard/ })[0]);
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(writeText.mock.calls[0][0]).toMatch(/^# Weekly sync\n/);
    expect(writeText.mock.calls[0][0]).toContain('## SUMMARY\n\nSarah walked through the plan.');
    expect(await screen.findByText('Summary copied as Markdown')).toBeTruthy();
  });
});

describe('naming a speaker from the Transcript tab', () => {
  const line = (id, channel, speaker, transcript, startTime) => ({
    segmentId: id,
    createdAt: `2026-11-03T14:05:${String(startTime).padStart(2, '0')}.000Z`,
    channel,
    speaker,
    transcript,
    startTime,
    endTime: startTime + 3,
    isPartial: false,
  });
  const LINES = {
    [ITEM.callId]: {
      REMOTE: { segments: [line('s1', 'REMOTE', 'Sarah Lee', 'Welcome.', 0)] },
      LOCAL: { segments: [line('s2', 'LOCAL', 'Bob Chen', 'Thanks, Sarah.', 10)] },
    },
  };

  it("renames a voice from its chip's speaker modal, through the same write as the Speakers panel", async () => {
    const sendUpdateSpeakerIdentities = vi.fn().mockResolvedValue(true);
    callsContext.value = { calls: [], sendUpdateSpeakerIdentities };
    renderPage({ transcript: LINES });
    const names = openSpeakerNames();
    fireEvent.click(within(names).getByRole('button', { name: 'Name or combine Bob Chen' }));
    const dialog = screen.getByRole('dialog', { name: 'Speaker: Bob Chen' });
    fireEvent.change(within(dialog).getByRole('textbox', { name: 'Name' }), { target: { value: 'Robert Chen' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sendUpdateSpeakerIdentities).toHaveBeenCalledTimes(1));
    const [callId, serialized] = sendUpdateSpeakerIdentities.mock.calls[0];
    expect(callId).toBe(ITEM.callId);
    expect(JSON.parse(serialized).identities['LOCAL#Bob Chen']).toMatchObject({
      name: 'Robert Chen',
      source: 'manual',
    });
  });

  it('names the speakers in place on request, from Names beside the speaker filter', () => {
    callsContext.value = { calls: [], sendUpdateSpeakerIdentities: vi.fn() };
    renderPage({ transcript: LINES });
    const names = screen.getByRole('button', { name: 'Speaker names' });
    expect(names.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByRole('group', { name: 'Speaker names' })).toBeNull();
    fireEvent.click(names);
    expect(names.getAttribute('aria-expanded')).toBe('true');
    const row = screen.getByRole('group', { name: 'Speaker names' });
    expect(within(row).getByRole('button', { name: 'Name or combine Bob Chen' })).toBeTruthy();
    fireEvent.click(names);
    expect(screen.queryByRole('group', { name: 'Speaker names' })).toBeNull();
  });

  it('offers no speaker modal to a user who may not name speakers', () => {
    callsContext.value = { calls: [], sendUpdateSpeakerIdentities: vi.fn() };
    renderPage({ transcript: LINES, item: { ...ITEM, owner: 'someone-else' } });
    expect(screen.queryByRole('button', { name: /^Name or combine/ })).toBeNull();
  });

  describe('one person or several people per platform name', () => {
    // A Virtual Participant meeting: an individual whose voice was split into two
    // labels, and a conference room with two people in it.
    const VP = {
      [ITEM.callId]: {
        REMOTE: {
          segments: [
            { ...line('v1', 'REMOTE', 'Bob Strahan (spk_0)', 'Shall we start?', 0), endTime: 100 },
            { ...line('v2', 'REMOTE', 'Bob Strahan (spk_1)', 'Yes.', 1), startTime: 100, endTime: 101 },
            { ...line('v3', 'REMOTE', 'ConfRm_1 (spk_0)', 'Hello from the room.', 2), startTime: 101, endTime: 110 },
            { ...line('v4', 'REMOTE', 'ConfRm_1 (spk_1)', 'And me.', 3), startTime: 110, endTime: 120 },
          ],
        },
      },
    };
    const page = (item = ITEM) => (
      <MemoryRouter initialEntries={['/calls/m?tab=transcript']}>
        <CallPanel
          item={item}
          callTranscriptPerCallId={VP}
          setToolsOpen={vi.fn()}
          getCallDetailsFromCallIds={vi.fn()}
          tabInUrl
        />
      </MemoryRouter>
    );
    const groupOf = (base) => {
      openSpeakerNames();
      return screen.getByRole('group', { name: `Voices under ${base}` });
    };
    const transcriptText = () => screen.getByTestId('transcript-scroll').textContent;
    const modeToggle = (base) => within(groupOf(base)).getByRole('button', { name: `Show ${base} as several people` });
    // The speakers named in the page header, each a button opening the Speakers panel.
    const headerChips = () =>
      screen
        .getAllByRole('button', { name: /: show in the Speakers panel$/ })
        .map((chip) => chip.getAttribute('aria-label').replace(/: show in the Speakers panel$/, ''));
    const withMap = (map) => ({ ...ITEM, speakerIdentities: JSON.stringify(map) });

    it("shows an individual's voices under the name and a room's voices apart", () => {
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities: vi.fn() };
      render(page());
      expect(within(groupOf('Bob Strahan')).getByText('Bob Strahan')).toBeTruthy();
      expect(within(groupOf('ConfRm_1')).getByText('ConfRm_1 · Voice 1')).toBeTruthy();
      expect(within(groupOf('ConfRm_1')).getByText('ConfRm_1 · Voice 2')).toBeTruthy();
      expect(transcriptText()).not.toContain('spk_');
    });

    it('stores the choice with one click, and the lines follow it', async () => {
      const sendUpdateSpeakerIdentities = vi.fn().mockResolvedValue(true);
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities };
      const { rerender } = render(page());
      expect(modeToggle('Bob Strahan').getAttribute('aria-pressed')).toBe('false');
      fireEvent.click(modeToggle('Bob Strahan'));
      await waitFor(() => expect(sendUpdateSpeakerIdentities).toHaveBeenCalledTimes(1));
      const [, serialized] = sendUpdateSpeakerIdentities.mock.calls[0];
      expect(JSON.parse(serialized).speakerModes['REMOTE#Bob Strahan']).toMatchObject({
        mode: 'several',
        source: 'manual',
      });
      // The write comes back through onUpdateCall as the meeting's new map.
      rerender(page({ ...ITEM, speakerIdentities: serialized }));
      expect(within(groupOf('Bob Strahan')).getByText('Bob Strahan · Voice 1')).toBeTruthy();
      expect(within(groupOf('Bob Strahan')).getByText('Bob Strahan · Voice 2')).toBeTruthy();
    });

    it("renames one of a room's voices in place, for every line it spoke", async () => {
      const sendUpdateSpeakerIdentities = vi.fn().mockResolvedValue(true);
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities };
      const { rerender } = render(page());
      fireEvent.click(within(groupOf('ConfRm_1')).getByRole('button', { name: 'Rename ConfRm_1 · Voice 2' }));
      const field = within(groupOf('ConfRm_1')).getByRole('textbox', { name: 'Name for ConfRm_1 · Voice 2' });
      fireEvent.change(field, { target: { value: 'Priya' } });
      fireEvent.keyDown(field, { key: 'Enter', keyCode: 13 });
      await waitFor(() => expect(sendUpdateSpeakerIdentities).toHaveBeenCalledTimes(1));
      const [, serialized] = sendUpdateSpeakerIdentities.mock.calls[0];
      expect(JSON.parse(serialized).identities['REMOTE#ConfRm_1 (spk_1)']).toMatchObject({
        name: 'Priya',
        source: 'manual',
      });
      rerender(page({ ...ITEM, speakerIdentities: serialized }));
      expect(within(groupOf('ConfRm_1')).getByText('Priya')).toBeTruthy();
      expect(transcriptText()).toContain('Priya');
    });

    it('offers the toggle and the renames only to those who may name speakers', () => {
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities: vi.fn() };
      render(page({ ...ITEM, owner: 'someone-else' }));
      expect(modeToggle('Bob Strahan').disabled).toBe(true);
      expect(screen.queryByRole('button', { name: /^Rename / })).toBeNull();
    });

    it('switching a participant to one person updates the speaker chips', () => {
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities: vi.fn() };
      const several = withMap({ speakerModes: { 'REMOTE#Bob Strahan': { mode: 'several', source: 'manual' } } });
      const { rerender } = render(page(several));
      expect(headerChips()).toEqual([
        'Bob Strahan · Voice 1',
        'Bob Strahan · Voice 2',
        'ConfRm_1 · Voice 1',
        'ConfRm_1 · Voice 2',
      ]);
      // The map comes back through the meeting's subscription with the new mode.
      rerender(page(withMap({ speakerModes: { 'REMOTE#Bob Strahan': { mode: 'one', source: 'manual' } } })));
      expect(headerChips()).toEqual(['Bob Strahan', 'ConfRm_1 · Voice 1', 'ConfRm_1 · Voice 2']);
      expect(within(groupOf('Bob Strahan')).queryByText('Bob Strahan · Voice 1')).toBeNull();
      expect(within(groupOf('Bob Strahan')).getByText('Bob Strahan')).toBeTruthy();
    });

    it('the speaker chips follow a speaker identity map that arrives live', () => {
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities: vi.fn() };
      const { rerender } = render(page());
      expect(headerChips()).toEqual(['Bob Strahan', 'ConfRm_1 · Voice 1', 'ConfRm_1 · Voice 2']);
      // Another viewer shows Bob's voices apart and names one of the room's.
      rerender(
        page(
          withMap({
            identities: { 'REMOTE#ConfRm_1 (spk_0)': { name: 'Dana', status: 'confirmed', source: 'manual' } },
            speakerModes: { 'REMOTE#Bob Strahan': { mode: 'several', source: 'manual' } },
          }),
        ),
      );
      expect(headerChips()).toEqual(['Bob Strahan · Voice 1', 'Bob Strahan · Voice 2', 'Dana', 'ConfRm_1 · Voice 2']);
    });

    it('a renamed voice shows its new name in the chips and the transcript', () => {
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities: vi.fn() };
      render(page(withMap({ identities: { 'REMOTE#ConfRm_1 (spk_1)': { name: 'Priya', status: 'confirmed' } } })));
      expect(headerChips()).toContain('Priya');
      expect(headerChips()).not.toContain('ConfRm_1 · Voice 2');
      expect(within(groupOf('ConfRm_1')).getByText('Priya')).toBeTruthy();
      expect(transcriptText()).toContain('Priya');
      expect(transcriptText()).not.toContain('ConfRm_1 · Voice 2');
    });

    it('clicking a speaker chip opens that speaker in the Speakers panel', () => {
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities: vi.fn() };
      render(page());
      fireEvent.click(screen.getByRole('button', { name: 'ConfRm_1 · Voice 2: show in the Speakers panel' }));
      expect(selectedTab().textContent).toBe('Details');
      const row = document.querySelector('[data-speaker-key="REMOTE#ConfRm_1 (spk_1)"]');
      expect(row.className).toBe('speaker-row-focused');
      expect(row.contains(document.activeElement)).toBe(true);
      expect(document.activeElement.getAttribute('placeholder')).toBe('ConfRm_1 · Voice 2');
      expect(Element.prototype.scrollIntoView).toHaveBeenCalled();
    });

    it("opens a voice's name field empty, with its Voice N placeholder", () => {
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities: vi.fn() };
      render(page());
      fireEvent.click(within(groupOf('ConfRm_1')).getByRole('button', { name: 'Rename ConfRm_1 · Voice 1' }));
      const field = within(groupOf('ConfRm_1')).getByRole('textbox', { name: 'Name for ConfRm_1 · Voice 1' });
      expect(field.value).toBe('');
      expect(field.getAttribute('placeholder')).toBe('ConfRm_1 · Voice 1');
    });

    it("saves a voice's name once when Enter is followed by the field closing", async () => {
      const sendUpdateSpeakerIdentities = vi.fn().mockResolvedValue(true);
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities };
      render(page());
      fireEvent.click(within(groupOf('ConfRm_1')).getByRole('button', { name: 'Rename ConfRm_1 · Voice 1' }));
      const field = within(groupOf('ConfRm_1')).getByRole('textbox', { name: 'Name for ConfRm_1 · Voice 1' });
      fireEvent.change(field, { target: { value: 'Dana' } });
      fireEvent.keyDown(field, { key: 'Enter', keyCode: 13 });
      fireEvent.blur(field);
      await waitFor(() => expect(sendUpdateSpeakerIdentities).toHaveBeenCalledTimes(1));
      expect(JSON.parse(sendUpdateSpeakerIdentities.mock.calls[0][1]).identities['REMOTE#ConfRm_1 (spk_0)'].name).toBe(
        'Dana',
      );
    });

    it("keeps a voice's More options reachable while its name is being typed", () => {
      const sendUpdateSpeakerIdentities = vi.fn().mockResolvedValue(true);
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities };
      render(page());
      fireEvent.click(within(groupOf('ConfRm_1')).getByRole('button', { name: 'Rename ConfRm_1 · Voice 1' }));
      const field = within(groupOf('ConfRm_1')).getByRole('textbox', { name: 'Name for ConfRm_1 · Voice 1' });
      const more = within(groupOf('ConfRm_1')).getByRole('button', { name: 'More options' });
      // Pressing the link moves focus from the field to it before the click lands.
      fireEvent.blur(field, { relatedTarget: more });
      fireEvent.click(more);
      expect(screen.getByRole('dialog', { name: 'Speaker: ConfRm_1 · Voice 1' })).toBeTruthy();
      expect(sendUpdateSpeakerIdentities).not.toHaveBeenCalled();
    });
  });

  describe('a Virtual Participant meeting whose attendees have one voice label each', () => {
    // A Zoom stand-up with voice separation on: each attendee's lines carry one
    // voice label, and one of Bob's lines -- named by the meeting page before his
    // label was attributed to him -- carries his bare name.
    const STANDUP = {
      [ITEM.callId]: {
        REMOTE: {
          segments: [
            line('s0', 'REMOTE', 'Chris Lott (spk_0)', 'Can you hear me?', 1),
            line('s1', 'REMOTE', 'Jeremy [C] Feldman (spk_1)', 'Yes.', 5),
            line('s2', 'REMOTE', 'Bob Strahan (spk_2)', 'Let us start.', 11),
            line('s9', 'REMOTE', 'Bob Strahan', 'Yeah.', 21),
            line('s10', 'REMOTE', 'Bob Strahan (spk_2)', 'Next item.', 31),
          ],
        },
      },
    };
    const groupOf = (base) => {
      openSpeakerNames();
      return screen.getByRole('group', { name: `Voices under ${base}` });
    };
    const modeToggle = (base) => within(groupOf(base)).getByRole('button', { name: `Show ${base} as several people` });

    it("offers the meeting's owner the one-person / several-people toggle for each attendee", () => {
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities: vi.fn() };
      renderPage({ transcript: STANDUP });
      ['Chris Lott', 'Jeremy [C] Feldman', 'Bob Strahan'].forEach((name) => {
        expect(modeToggle(name).disabled).toBe(false);
        expect(modeToggle(name).getAttribute('aria-pressed')).toBe('false');
      });
      // Bob's labelled and unlabelled lines are one chip, and no line shows a label.
      expect(within(groupOf('Bob Strahan')).getAllByText('Bob Strahan')).toHaveLength(1);
      expect(screen.getByTestId('transcript-scroll').textContent).not.toContain('spk_');
    });

    it('stores several people for a name with one voice label when its owner says so', async () => {
      const sendUpdateSpeakerIdentities = vi.fn().mockResolvedValue(true);
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities };
      renderPage({ transcript: STANDUP });
      fireEvent.click(modeToggle('Bob Strahan'));
      await waitFor(() => expect(sendUpdateSpeakerIdentities).toHaveBeenCalledTimes(1));
      expect(JSON.parse(sendUpdateSpeakerIdentities.mock.calls[0][1]).speakerModes['REMOTE#Bob Strahan']).toMatchObject(
        { mode: 'several', source: 'manual' },
      );
    });

    it("opens one person's speaker modal with no voices to combine, and other speakers by name", () => {
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities: vi.fn().mockResolvedValue(true) };
      renderPage({ transcript: STANDUP });
      fireEvent.click(within(groupOf('Bob Strahan')).getByRole('button', { name: 'Name or combine Bob Strahan' }));
      const dialog = screen.getByRole('dialog', { name: 'Speaker: Bob Strahan' });
      expect(within(dialog).queryByText(/separate voices are shown as/)).toBeNull();
      expect(within(dialog).queryByRole('checkbox', { name: 'They are one person: combine them' })).toBeNull();
      const picker = createWrapper(dialog).findSelect();
      picker.openDropdown();
      const offered = picker
        .findDropdown()
        .findOptions()
        .map((option) => option.getElement().textContent);
      expect(offered).toEqual(['No one else (a person of their own)', 'Chris Lott', 'Jeremy [C] Feldman']);
    });

    it("names all of one person's lines, the unlabelled one included, from its modal", async () => {
      const sendUpdateSpeakerIdentities = vi.fn().mockResolvedValue(true);
      callsContext.value = { calls: [], sendUpdateSpeakerIdentities };
      renderPage({ transcript: STANDUP });
      fireEvent.click(within(groupOf('Bob Strahan')).getByRole('button', { name: 'Name or combine Bob Strahan' }));
      const dialog = screen.getByRole('dialog', { name: 'Speaker: Bob Strahan' });
      fireEvent.change(within(dialog).getByRole('textbox', { name: 'Name' }), { target: { value: 'Robert Strahan' } });
      fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
      await waitFor(() => expect(sendUpdateSpeakerIdentities).toHaveBeenCalledTimes(1));
      const { identities, merges } = JSON.parse(sendUpdateSpeakerIdentities.mock.calls[0][1]);
      expect(identities['REMOTE#Bob Strahan (spk_2)'].name).toBe('Robert Strahan');
      expect(identities['REMOTE#Bob Strahan'].name).toBe('Robert Strahan');
      expect(merges).toEqual({});
    });
  });
});

describe('the consent that applied to the meeting', () => {
  const OPT_IN = {
    consent: { Mode: 'opt_in', Rule: 'each_participant', Status: 'granted', CaptureAllowed: true },
    captureAllowed: true,
    settings: { Mode: 'opt_in' },
  };
  const indicator = () => screen.queryByTestId('meeting-consent-indicator');
  const consentRecordHeading = () => screen.queryByRole('heading', { name: /^Consent/ });

  it('is not named in the header before the record has been read', () => {
    renderPage();
    expect(indicator()).toBeNull();
  });

  it('is named in the header, which opens the consent record on the Details tab', () => {
    consentState.value = OPT_IN;
    renderPage();
    expect(indicator().textContent).toBe('Consent Opt-in · granted');
    fireEvent.click(within(indicator()).getByRole('button'));
    expect(selectedTab().textContent).toBe('Details');
    expect(document.getElementById('meeting-consent-record')).toBeTruthy();
    expect(consentRecordHeading()).toBeTruthy();
  });

  it('says when consent enforcement was off, and shows no consent record', () => {
    consentState.value = { consent: null, captureAllowed: true, settings: { Mode: 'off' } };
    renderPage({ url: '/calls/m?tab=details' });
    expect(indicator().textContent).toBe('Consent enforcement off');
    expect(document.getElementById('meeting-consent-record')).toBeNull();
    expect(screen.getByText('Capture and processing')).toBeTruthy();
  });

  it('says above the tabs that transcription is paused while a live meeting waits for consent', () => {
    consentState.value = {
      consent: { Mode: 'opt_in', Status: 'pending', CaptureAllowed: false },
      captureAllowed: false,
      settings: { Mode: 'opt_in' },
    };
    const live = { ...ITEM, recordingStatusLabel: IN_PROGRESS_STATUS, recordingStatusIcon: 'in-progress' };
    const { unmount } = renderPage({ item: live });
    // The meeting started days ago, so the grace period is long past.
    expect(screen.getByText('Transcription is paused until consent is recorded')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Show the consent record' }));
    expect(selectedTab().textContent).toBe('Details');
    unmount();
    renderPage();
    expect(screen.queryByText('Transcription is paused until consent is recorded')).toBeNull();
  });
});

describe('the agenda on the Transcript tab', () => {
  const LIVE = { ...ITEM, recordingStatusLabel: IN_PROGRESS_STATUS, recordingStatusIcon: 'in-progress' };
  const AGENDA = { agenda: 'Introductions\nBudget\nHiring', agendaSource: 'ui' };
  const transcriptPanel = () => screen.getByTestId('transcript-scroll').closest('[role="tabpanel"]');
  const agendaToggle = () =>
    within(transcriptPanel()).getByTestId('agenda-collapsible').querySelector('[aria-expanded]');

  const stripPart = (id) =>
    within(transcriptPanel()).getByTestId('live-preparation-strip').querySelector(`[data-part="${id}"]`);

  it('is one part of a one-line strip beside the transcript of a live meeting, with its first item', () => {
    renderPage({ item: { ...LIVE, ...AGENDA } });
    expect(selectedTab().textContent).toBe('Transcript');
    expect(within(transcriptPanel()).queryByTestId('agenda-collapsible')).toBeNull();
    const part = stripPart('agenda');
    expect(part.textContent).toBe('▶Agenda3 items· 1. Introductions');
    expect(part.getAttribute('aria-expanded')).toBe('false');
  });

  it('opens in full from the strip, folds back into it, and is remembered open for the user', () => {
    renderPage({ item: { ...LIVE, ...AGENDA } });
    fireEvent.click(stripPart('agenda'));
    expect(agendaToggle().getAttribute('aria-expanded')).toBe('true');
    const items = [...within(transcriptPanel()).getByTestId('agenda-collapsible').querySelectorAll('ol li')];
    expect(items.map((li) => li.textContent)).toEqual(['Introductions', 'Budget', 'Hiring']);
    expect(JSON.parse(window.localStorage.getItem('lma-live-preparation-open:alice'))).toEqual({ agenda: true });
    cleanup();
    renderPage({ item: { ...LIVE, ...AGENDA } });
    expect(agendaToggle().getAttribute('aria-expanded')).toBe('true');
    fireEvent.click(agendaToggle());
    expect(within(transcriptPanel()).queryByTestId('agenda-collapsible')).toBeNull();
    expect(stripPart('agenda')).toBeTruthy();
  });

  it('leaves the Transcript tab for the Summary tab when the meeting ends while it is open', () => {
    const { rerender } = renderPage({ item: { ...LIVE, ...AGENDA } });
    fireEvent.click(stripPart('agenda'));
    expect(agendaToggle().getAttribute('aria-expanded')).toBe('true');
    rerender(
      <MemoryRouter initialEntries={['/calls/m']}>
        <CallPanel
          item={{ ...ITEM, ...AGENDA }}
          callTranscriptPerCallId={TRANSCRIPT}
          setToolsOpen={vi.fn()}
          getCallDetailsFromCallIds={vi.fn()}
          tabInUrl
        />
      </MemoryRouter>,
    );
    expect(within(transcriptPanel()).queryByTestId('agenda-collapsible')).toBeNull();
    expect(within(transcriptPanel()).queryByTestId('live-preparation-strip')).toBeNull();
  });

  it("moves the focus to the opened section's header, and back to its part when it is folded", () => {
    renderPage({ item: { ...LIVE, ...AGENDA } });
    fireEvent.click(stripPart('agenda'));
    expect(document.activeElement).toBe(agendaToggle());
    fireEvent.click(agendaToggle());
    expect(document.activeElement).toBe(stripPart('agenda'));
  });

  it('leaves the focus on Edit in an agenda opened from the strip', () => {
    callsContext.value = { calls: [], sendUpdateCallAgenda: vi.fn() };
    renderPage({ item: { ...LIVE, ...AGENDA } });
    fireEvent.click(stripPart('agenda'));
    const edit = within(screen.getByTestId('agenda-collapsible')).getByRole('button', { name: 'Edit' });
    edit.focus();
    fireEvent.click(edit);
    expect(document.activeElement).not.toBe(agendaToggle());
  });

  it('says how far the meeting got and what is next, when the coverage pairs a line with each item', () => {
    const coverage = '- Introductions: Covered\n- Budget: Partly covered\n- Hiring: Not covered';
    renderPage({ item: { ...LIVE, ...AGENDA, callSummaryText: JSON.stringify({ 'AGENDA COVERAGE': coverage }) } });
    const part = stripPart('agenda');
    expect(part.querySelector('.live-prep-progress').textContent).toBe('1 of 3 covered');
    expect(part.querySelector('.live-prep-next').textContent).toBe('· Next: Budget');
  });

  it('is on the Summary tab only once the meeting has ended', () => {
    renderPage({ item: { ...ITEM, ...AGENDA }, url: '/calls/m?tab=transcript' });
    expect(selectedTab().textContent).toBe('Transcript');
    expect(within(transcriptPanel()).queryByTestId('agenda-collapsible')).toBeNull();
    expect(within(transcriptPanel()).queryByTestId('live-preparation-strip')).toBeNull();
    expect(within(transcriptPanel()).queryByText('Budget')).toBeNull();
    cleanup();
    renderPage({ item: { ...ITEM, ...AGENDA }, url: '/calls/m?tab=summary' });
    expect(selectedTab().textContent).toBe('Summary');
    expect(screen.getByText('Hiring')).toBeTruthy();
  });

  it('offers Add agenda during a live meeting that has none, to a viewer who can change it', () => {
    callsContext.value = { calls: [], sendUpdateCallAgenda: vi.fn() };
    renderPage({ item: LIVE });
    expect(stripPart('agenda').textContent).toBe('▶AgendaNone· Add an agenda');
    fireEvent.click(stripPart('agenda'));
    expect(within(transcriptPanel()).getByRole('button', { name: /Add agenda/ })).toBeTruthy();
  });

  it('is left out of the Transcript tab for an ended meeting without one', () => {
    callsContext.value = { calls: [], sendUpdateCallAgenda: vi.fn() };
    renderPage();
    expect(within(transcriptPanel()).queryByTestId('agenda-compact')).toBeNull();
    expect(within(transcriptPanel()).queryByTestId('agenda-collapsible')).toBeNull();
  });
});

describe('the meeting preparation', () => {
  const PREPARED = {
    labels: [{ Key: 'project', Value: 'website-relaunch' }],
    audience: 'external',
    meetingMetadataUpdatedAt: '2026-11-03T14:00:00.000Z',
    meetingContext: '**Goal**: agree the budget',
    meetingContextUpdatedBy: 'alice',
    meetingContextUpdatedAt: '2026-11-03T14:00:00.000Z',
    checklist: [
      {
        ItemId: 'q1',
        Text: 'Who owns the budget?',
        Kind: 'question',
        Priority: 'must',
        Status: 'covered',
        StatusSource: 'assistant',
        Evidence: [{ SegmentId: 's1', StartTime: 64, Quote: 'Dana owns it' }],
        UpdatedBy: 'LMA',
        UpdatedAt: '2026-11-03T14:10:00.000Z',
      },
    ],
    checklistUpdatedAt: '2026-11-03T14:10:00.000Z',
  };
  const VIEWERS = {
    owner: { owner: 'alice', sharedWith: '' },
    'a shared user': { owner: 'bob', sharedWith: '[carol, alice]' },
  };

  it.each(Object.keys(VIEWERS))('can be edited by %s', (viewer) => {
    const send = vi.fn(async () => ({ ok: true }));
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: send };
    renderPage({ item: { ...ITEM, ...VIEWERS[viewer], ...PREPARED }, url: '/calls/m?tab=summary' });
    const summary = screen.getByTestId('meeting-context-panel').closest('[role="tabpanel"]');
    expect(within(summary).getByText('project=website-relaunch')).toBeTruthy();
    expect(within(summary).getByText('External')).toBeTruthy();
    expect(within(screen.getByTestId('meeting-context-panel')).getByRole('button', { name: 'Edit' })).toBeTruthy();
    expect(within(screen.getByTestId('checklist-panel')).getByRole('button', { name: 'Edit list' })).toBeTruthy();
    expect(within(summary).getByRole('button', { name: 'Edit labels and audience' })).toBeTruthy();
    // A status is set from the item's own control, as a user's.
    expect(within(screen.getByTestId('checklist-panel')).getByLabelText('Status of Who owns the budget?')).toBeTruthy();
  });

  it('is shown read-only to a viewer who is neither the owner nor shared with', () => {
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: vi.fn() };
    renderPage({ item: { ...ITEM, owner: 'bob', sharedWith: '', ...PREPARED }, url: '/calls/m?tab=summary' });
    const context = screen.getByTestId('meeting-context-panel');
    expect(within(context).queryByRole('button', { name: 'Edit' })).toBeNull();
    const checklist = screen.getByTestId('checklist-panel');
    expect(within(checklist).queryByRole('button', { name: 'Edit list' })).toBeNull();
    expect(within(checklist).queryByLabelText('Status of Who owns the budget?')).toBeNull();
    expect(within(checklist).getByText('Covered')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Edit labels and audience' })).toBeNull();
  });

  it('is left out for a viewer who cannot change a meeting that has none', () => {
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: vi.fn() };
    renderPage({ item: { ...ITEM, owner: 'bob', sharedWith: '' }, url: '/calls/m?tab=summary' });
    expect(screen.queryByTestId('meeting-context-panel')).toBeNull();
    expect(screen.queryByTestId('checklist-panel')).toBeNull();
    expect(screen.queryByTestId('meeting-labels')).toBeNull();
  });

  it('sends a status the owner sets as a checklist item update', async () => {
    const send = vi.fn(async () => ({ ok: true }));
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: send };
    renderPage({ item: { ...ITEM, ...PREPARED }, url: '/calls/m?tab=summary' });
    const select = createWrapper(screen.getByTestId('checklist-panel')).findSelect();
    select.openDropdown();
    select.selectOptionByValue('deferred', { expandToViewport: true });
    await waitFor(() =>
      expect(send).toHaveBeenCalledWith(ITEM.callId, 'checklistItem', { ItemId: 'q1', Status: 'deferred' }),
    );
  });

  it('sends live guidance on as an updateCallGuidance change while the meeting is in progress', async () => {
    const send = vi.fn(async () => ({ ok: true }));
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: send, sendRequestMeetingDigest: vi.fn() };
    renderPage({ item: { ...ITEM, recordingStatusLabel: IN_PROGRESS_STATUS }, url: '/calls/m?tab=live' });
    fireEvent.click(
      within(screen.getByTestId('live-guidance-panel')).getByRole('switch', { name: /for this meeting/ }),
    );
    await waitFor(() => expect(send).toHaveBeenCalledWith(ITEM.callId, 'guidance', { GuidanceEnabled: true }));
  });

  it('asks for a digest of the meeting from its Live guidance panel', async () => {
    const digest = vi.fn(async () => ({ Success: true }));
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: vi.fn(), sendRequestMeetingDigest: digest };
    renderPage({ item: ITEM, url: '/calls/m?tab=live' });
    fireEvent.click(within(screen.getByTestId('live-guidance-panel')).getByRole('button', { name: 'Digest so far' }));
    await waitFor(() => expect(digest).toHaveBeenCalledWith(ITEM.callId));
  });

  it("folds a live meeting's checklist into the strip with its progress and next item, opened from there", () => {
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: vi.fn() };
    renderPage({ item: { ...ITEM, ...PREPARED, recordingStatusLabel: IN_PROGRESS_STATUS } });
    expect(screen.queryByTestId('checklist-collapsible')).toBeNull();
    const part = screen.getByTestId('live-preparation-strip').querySelector('[data-part="checklist"]');
    expect(part.querySelector('.live-prep-progress').textContent).toMatch(/^\d+ of \d+ covered$/);
    fireEvent.click(part);
    const toggle = screen.getByTestId('checklist-collapsible').querySelector('[aria-expanded]');
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(screen.queryByTestId('live-preparation-strip')?.querySelector('[data-part="checklist"]') ?? null).toBeNull();
  });

  it("shows an ended meeting's checklist on the Summary tab only, with evidence opening the transcript there", () => {
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: vi.fn() };
    renderPage({ item: { ...ITEM, ...PREPARED }, url: '/calls/m?tab=transcript' });
    expect(selectedTab().textContent).toBe('Transcript');
    const transcriptPanel = screen.getByTestId('transcript-scroll').closest('[role="tabpanel"]');
    expect(screen.queryByTestId('checklist-collapsible')).toBeNull();
    expect(within(transcriptPanel).queryByTestId('checklist-panel')).toBeNull();
    expect(within(transcriptPanel).queryByText('Who owns the budget?')).toBeNull();
    cleanup();
    renderPage({ item: { ...ITEM, ...PREPARED }, url: '/calls/m?tab=summary' });
    const panel = screen.getByTestId('checklist-panel');
    fireEvent.click(within(panel).getByRole('button', { name: 'Show the transcript at 1:04' }));
    expect(selectedTab().textContent).toBe('Transcript');
  });

  it("shows a live meeting's checklist, opened from the strip, with evidence that opens the transcript there", () => {
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: vi.fn() };
    renderPage({ item: { ...ITEM, ...PREPARED, recordingStatusLabel: IN_PROGRESS_STATUS } });
    fireEvent.click(screen.getByTestId('live-preparation-strip').querySelector('[data-part="checklist"]'));
    const collapsible = screen.getByTestId('checklist-collapsible');
    fireEvent.click(within(collapsible).getByRole('button', { name: 'Show the transcript at 1:04' }));
    expect(selectedTab().textContent).toBe('Transcript');
  });
});

describe('the language of each line', () => {
  const line = (id, transcript, startTime, languageCode) => ({
    segmentId: id,
    createdAt: `2026-11-03T14:05:${String(startTime).padStart(2, '0')}.000Z`,
    channel: 'REMOTE',
    speaker: 'Ana',
    transcript,
    startTime,
    endTime: startTime + 2,
    isPartial: false,
    ...(languageCode ? { languageCode } : {}),
  });
  const transcriptOf = (...segments) => ({ [ITEM.callId]: { REMOTE: { segments } } });
  const marks = () => [...document.querySelectorAll('.transcript-language-mark')].map((m) => m.textContent);

  it('marks no line of a meeting in one language', () => {
    renderPage({
      item: { ...ITEM, detectedLanguages: ['es-US'] },
      transcript: transcriptOf(line('s1', 'Hola a todos.', 0, 'es-US'), line('s2', 'Empecemos.', 10, 'es-US')),
    });
    expect(screen.getByText('Hola a todos.')).toBeTruthy();
    expect(marks()).toEqual([]);
  });

  it('marks each line of a meeting in two languages, naming the language in its tooltip and label', () => {
    renderPage({
      transcript: transcriptOf(line('s1', 'Good morning.', 0, 'en-US'), line('s2', 'Buenos días.', 10, 'es-US')),
    });
    expect(marks()).toEqual(['EN', 'ES']);
    const spanish = screen.getByRole('img', { name: 'Language: Spanish (United States)' });
    expect(spanish.getAttribute('title')).toBe('Spanish (United States)');
  });

  it('marks the lines once the meeting record lists a second language, and not a line with none', () => {
    renderPage({
      item: { ...ITEM, detectedLanguages: ['en-US', 'fr-FR'] },
      transcript: transcriptOf(line('s1', 'Good morning.', 0, 'en-US'), line('s2', 'No language.', 10)),
    });
    expect(marks()).toEqual(['EN']);
  });

  it("does not run one speaker's lines in two languages together", () => {
    renderPage({
      transcript: transcriptOf(
        line('s1', 'Good morning.', 0, 'en-US'),
        line('s2', 'Buenos días.', 2.5, 'es-US'),
        line('s3', 'Bienvenidos.', 4.6, 'es-US'),
      ),
    });
    expect(document.querySelectorAll('[data-row-id]').length).toBe(2);
    expect(marks()).toEqual(['EN', 'ES']);
  });

  it('names the detected languages on the Details tab, beside the language setting', () => {
    renderPage({
      url: '/calls/m?tab=details',
      item: { ...ITEM, transcriptionLanguage: 'identify-multiple-languages', detectedLanguages: ['en-US'] },
      transcript: transcriptOf(line('s1', 'Buenos días.', 0, 'es-US')),
    });
    expect(screen.getByText('Identified by Amazon Transcribe (several languages)')).toBeTruthy();
    expect(screen.getByText('Detected languages')).toBeTruthy();
    expect(screen.getByText('English (US), Spanish (US)')).toBeTruthy();
  });
});

describe('the Participant mode', () => {
  // A meeting with the owner's own material on it, viewed with every writer
  // the calls context can supply: the mode, not missing data, is what keeps
  // the owner's panels and controls off a Participant's page.
  const OWNED = {
    ...ITEM,
    labels: [{ Key: 'project', Value: 'website-relaunch' }],
    audience: 'external',
    meetingContext: '**Goal**: agree the budget',
    checklist: [{ ItemId: 'q1', Text: 'Who owns the budget?', Kind: 'question', Priority: 'must', Status: 'open' }],
    guidanceEnabled: true,
    whiteboardsEnabled: true,
    agenda: 'Intro',
  };
  const WRITERS = {
    calls: [],
    sendUpdateSpeakerIdentities: vi.fn(),
    sendResolveSpeakerNames: vi.fn(),
    sendUpdateCallSummary: vi.fn(),
    sendRegenerateCallSummary: vi.fn(),
    sendUpdateCallAgenda: vi.fn(),
    sendDeriveCallAgenda: vi.fn(),
    sendUpdateMeetingPreparation: vi.fn(),
    sendRequestMeetingDigest: vi.fn(),
  };
  const PARTICIPANT_MEETING = {
    consent: { Mode: 'notify', Status: 'not_required', CaptureAllowed: true, Replies: [] },
    participantNames: ['Pat'],
    signRecording: vi.fn(async () => 'https://signed.example/participant'),
  };
  const renderMode = (participantMode) =>
    render(
      <MemoryRouter initialEntries={['/calls/m']}>
        <CallPanel
          item={OWNED}
          callTranscriptPerCallId={TRANSCRIPT}
          setToolsOpen={vi.fn()}
          getCallDetailsFromCallIds={vi.fn()}
          participantMode={participantMode}
          participantMeeting={participantMode ? PARTICIPANT_MEETING : null}
        />
      </MemoryRouter>,
    );
  const tabLabels = () => screen.getAllByRole('tab').map((tab) => tab.textContent);

  beforeEach(() => {
    callsContext.value = WRITERS;
  });

  it("leaves the owner's page as it was", async () => {
    renderMode(false);
    expect(tabLabels()).toEqual(['Summary', 'Transcript', 'Live', 'Details']);
    expect(screen.getByRole('button', { name: 'Share' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Download' })).toBeTruthy();
    // Each header action is its own item of the actions row, so they line up in one row.
    const rowItem = (name) => screen.getByRole('button', { name }).closest('[class*="awsui_child_"]');
    const items = ['Live panel', 'Share', 'Download', 'More actions']
      .filter((name) => screen.queryByRole('button', { name }))
      .map(rowItem);
    expect(new Set(items).size).toBe(items.length);
    expect(screen.getByRole('switch', { name: 'Translate' })).toBeTruthy();
    expect(screen.getByTestId('meeting-cost-chip')).toBeTruthy();
    expect(screen.getByTestId('meeting-context-panel')).toBeTruthy();
    expect(screen.getAllByTestId('checklist-panel').length).toBeGreaterThan(0);
    await waitFor(() => expect(responses.requests.some((q) => q.includes('listVirtualParticipants'))).toBe(true));
  });

  it('offers a user the meeting is shared with Download and Copy link, but not Share or Delete meeting', () => {
    render(
      <MemoryRouter initialEntries={['/calls/m']}>
        <CallPanel
          item={{ ...OWNED, owner: 'someone-else', sharedWith: ['alice'] }}
          callTranscriptPerCallId={TRANSCRIPT}
          setToolsOpen={vi.fn()}
          getCallDetailsFromCallIds={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Download' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'More actions' }));
    const items = screen.getAllByRole('menuitem').map((item) => item.textContent);
    expect(items).toContain('Copy link to this meeting');
    expect(items).not.toContain('Delete meeting');
  });

  it("offers the meeting's owner Copy link and Delete meeting under More actions, and copies the link", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    renderMode(false);
    fireEvent.click(screen.getByRole('button', { name: 'More actions' }));
    expect(screen.getAllByRole('menuitem').map((item) => item.textContent)).toEqual([
      'Copy link to this meeting',
      'Delete meeting',
    ]);
    fireEvent.click(screen.getByRole('menuitem', { name: 'Copy link to this meeting' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(writeText.mock.calls[0][0]).toMatch(new RegExp(`#/calls/${encodeURIComponent(OWNED.callId)}$`));
    expect(await screen.findByText('Link copied')).toBeTruthy();
  });

  it('opens an ended meeting on its summary on a Participant page too', () => {
    renderMode(true);
    expect(selectedTab().textContent).toBe('Summary');
  });

  it("renders the page without the owner's controls, with Translate, reading only the chat attachments", async () => {
    renderMode(true);
    expect(tabLabels()).toEqual(['Summary', 'Transcript', 'Details']);
    expect(screen.getByText('Hello everyone.')).toBeTruthy();
    expect(screen.getByRole('switch', { name: 'Auto-scroll' })).toBeTruthy();
    ['Share', 'Download', 'More actions', 'Name speakers'].forEach((name) =>
      expect(screen.queryByRole('button', { name })).toBeNull(),
    );
    // Translation is the viewer's own, with their identity pool credentials.
    expect(screen.getByRole('switch', { name: 'Translate' })).toBeTruthy();
    expect(screen.queryByTestId('meeting-cost-chip')).toBeNull();
    expect(screen.queryByTestId('meeting-context-panel')).toBeNull();
    expect(screen.queryByTestId('checklist-panel')).toBeNull();
    expect(screen.queryByText('project=website-relaunch')).toBeNull();
    expect(screen.queryByText('Live guidance')).toBeNull();
    // The summary and agenda are read-only.
    expect(screen.queryByRole('button', { name: /^Edit/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /^Regenerate/ })).toBeNull();
    // The speaker is a name, not a rename control.
    expect(screen.queryByRole('button', { name: 'Sarah Lee' })).toBeNull();
    fireEvent.click(screen.getByRole('tab', { name: 'Details' }));
    expect(screen.getByText('Pat')).toBeTruthy();
    expect(screen.queryByText('Meeting attributes')).toBeNull();
    expect(screen.queryByText('Capture and processing')).toBeNull();
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 50);
      });
    });
    // The attachments of a meeting shared with them, read-only; nothing else.
    expect(responses.requests.length).toBeGreaterThan(0);
    expect(responses.requests.every((query) => query.includes('getChatAttachments'))).toBe(true);
  });

  it('shows a Participant the stored attachments of a chat line, with their AI title, to download', async () => {
    responses.attachments = [
      {
        CallId: OWNED.callId,
        AttachmentId: '0000028000-aa',
        SegmentId: 'chat-file',
        FileName: 'plan.pdf',
        Status: 'STORED',
        Title: 'Q3 plan',
        Summary: 'The plan for the quarter.',
        DownloadUrl: 'https://signed.example/plan.pdf',
      },
    ];
    const transcript = {
      [OWNED.callId]: {
        ...TRANSCRIPT[OWNED.callId],
        MEETING_CHAT: {
          segments: [
            {
              segmentId: 'chat-file',
              createdAt: '2026-11-03T14:05:28.000Z',
              channel: 'MEETING_CHAT',
              speaker: 'Bo Chen',
              transcript: '(attachment: plan.pdf)',
              startTime: 28,
              endTime: 28,
              isPartial: false,
            },
          ],
        },
      },
    };
    render(
      <MemoryRouter initialEntries={['/calls/m?tab=transcript']}>
        <CallPanel
          item={OWNED}
          callTranscriptPerCallId={transcript}
          setToolsOpen={vi.fn()}
          getCallDetailsFromCallIds={vi.fn()}
          tabInUrl
          participantMode
          participantMeeting={PARTICIPANT_MEETING}
        />
      </MemoryRouter>,
    );
    const card = await screen.findByTestId('chat-attachment');
    expect(card.textContent).toContain('plan.pdf');
    expect(card.textContent).toContain('Q3 plan');
    expect(within(card).getByRole('button', { name: 'Download plan.pdf' })).toBeTruthy();
    expect(responses.requests.some((query) => query.includes('getChatAttachments'))).toBe(true);
  });
});

describe('the Live panel', () => {
  const LIVE = {
    ...ITEM,
    recordingStatusLabel: IN_PROGRESS_STATUS,
    recordingStatusIcon: 'in-progress',
    guidanceEnabled: true,
    playbook: {
      SkillId: 'sprint-planning',
      Name: 'sprint-planning',
      DisplayName: 'Sprint planning',
      QuickActions: [
        { Label: 'Scope vs capacity', Prompt: 'Compare the scope with the capacity.' },
        { Label: 'Sprint summary', Prompt: 'Summarize the sprint plan.' },
      ],
    },
  };
  const now = new Date().toISOString();
  const guidance = notificationFixture('g1', {
    CallId: LIVE.callId,
    Title: 'Ask who owns the launch',
    CreatedAt: now,
    UpdatedAt: now,
  });
  const summaryReady = notificationFixture('s1', {
    CallId: LIVE.callId,
    Category: 'meeting',
    Type: 'summary_ready',
    Title: 'The summary is ready',
  });
  let pageWidth;

  beforeEach(() => {
    vi.stubEnv('VITE_ENABLE_AGENT_ASSIST', 'true');
    window.localStorage.clear();
    callsContext.value = { calls: [] };
    pageWidth = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(1200);
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    pageWidth.mockRestore();
  });

  it("shows the meeting's guidance above the chat with the status line, and no quick-action row of its own", () => {
    renderPage({ item: LIVE, notifications: notificationsOf([guidance, summaryReady]) });
    const panel = screen.getByTestId('live-panel');
    expect(within(panel).getByText('Live panel')).toBeTruthy();
    const cards = within(panel).getAllByTestId('live-guidance-card');
    expect(cards.map((card) => within(card).getByRole('heading').textContent)).toEqual(['Ask who owns the launch']);
    // The summary-ready notification is the drawer's, not the panel's.
    expect(within(panel).queryByText('The summary is ready')).toBeNull();
    const status = within(panel).getByTestId('live-status');
    expect(status.textContent).toContain('Sprint planning');
    expect(status.textContent).toContain('Guidance on');
    // The quick actions are in the chat frame's one row of buttons, not a row of the panel's own.
    expect(within(panel).queryByTestId('live-quick-actions')).toBeNull();
    expect(within(panel).queryByRole('button', { name: 'Scope vs capacity' })).toBeNull();
  });

  it('gives guidance most of the panel until the chat is used, then 40%', () => {
    renderPage({ item: LIVE, notifications: notificationsOf([guidance]) });
    const feed = () => document.querySelector('.live-panel-feed');
    expect(feed().style.maxHeight).toBe('70%');
    act(() => bridge.options.onQuestion());
    expect(feed().style.maxHeight).toBe('40%');
  });

  it('leaves the panel open on Escape while the Guidance menu is open, which closes the menu', () => {
    renderPage({ item: LIVE, notifications: notificationsOf([guidance]) });
    const menu = screen.getByRole('button', { name: 'Guidance options' });
    fireEvent.click(menu);
    expect(menu.getAttribute('aria-expanded')).toBe('true');
    fireEvent.keyDown(menu, { key: 'Escape' });
    expect(document.getElementById('meeting-assistant-panel').hidden).toBe(false);
  });

  it('closes on Escape from the Guidance menu button while its menu is closed', () => {
    renderPage({ item: LIVE, notifications: notificationsOf([guidance]) });
    const menu = screen.getByRole('button', { name: 'Guidance options' });
    menu.focus();
    fireEvent.keyDown(menu, { key: 'Escape' });
    expect(document.getElementById('meeting-assistant-panel').hidden).toBe(true);
  });

  it("gives the chat frame the key of this user's conversation about this meeting when it loads", () => {
    renderPage({ item: LIVE, notifications: notificationsOf([]) });
    const chat = document.querySelector('iframe[src*="strands-chat.html"]');
    const post = vi.spyOn(chat.contentWindow, 'postMessage');
    fireEvent.load(chat);
    expect(post).toHaveBeenCalledWith(
      expect.objectContaining({
        type: 'STRANDS_HOST_FEATURES',
        conversationKey: `lma-chat-conversation:alice:${LIVE.callId}`,
        // The paperclip is offered on the page of the people running the meeting.
        attachFiles: true,
      }),
      window.location.origin,
    );
  });

  it("gives the chat frame the playbook's quick actions for its row of buttons when it loads", () => {
    renderPage({ item: LIVE, notifications: notificationsOf([]) });
    const chat = document.querySelector('iframe[src*="strands-chat.html"]');
    const post = vi.spyOn(chat.contentWindow, 'postMessage');
    fireEvent.load(chat);
    const sent = post.mock.calls.filter(([message]) => message?.type === 'STRANDS_QUICK_ACTIONS');
    expect(sent).toHaveLength(1);
    expect(sent[0][1]).toBe(window.location.origin);
    expect(sent[0][0].label).toBe('Sprint planning');
    expect(sent[0][0].actions.map((action) => action.label)).toEqual(['Scope vs capacity', 'Sprint summary']);
    expect(sent[0][0].actions[0].prompt).toBe('Compare the scope with the capacity.');
  });

  it('turns live guidance off from the status line in place, without leaving the tab', async () => {
    const send = vi.fn(async () => ({ ok: true }));
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: send };
    renderPage({ item: LIVE, notifications: notificationsOf([]) });
    expect(selectedTab().textContent).toBe('Transcript');
    // The Live tab's panel is the one copy: none on the Transcript tab.
    expect(screen.getAllByTestId('live-guidance-panel')).toHaveLength(1);
    const part = within(screen.getByTestId('live-status')).getByRole('button', { name: /Guidance on/ });
    fireEvent.click(part);
    expect(part.getAttribute('aria-expanded')).toBe('true');
    const popover = screen.getByTestId('live-status-popover-guidance');
    fireEvent.click(within(popover).getByRole('switch', { name: /On for this meeting/ }));
    await waitFor(() => expect(send).toHaveBeenCalledWith(LIVE.callId, 'guidance', { GuidanceEnabled: false }));
    expect(selectedTab().textContent).toBe('Transcript');
    // Muting is the user's own, and the rest is a link to the Live tab.
    expect(within(popover).getByRole('checkbox', { name: 'Mute it for me on this meeting' })).toBeTruthy();
    fireEvent.click(within(popover).getByRole('button', { name: 'Digest, checks and settings on the Live tab' }));
    expect(selectedTab().textContent).toBe('Live');
    expect(screen.queryByTestId('live-status-popover-guidance')).toBeNull();
  });

  it('closes a status part on Escape, gives the focus back to it, and leaves the panel open', () => {
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: vi.fn() };
    renderPage({ item: LIVE, notifications: notificationsOf([]) });
    const part = within(screen.getByTestId('live-status')).getByRole('button', { name: /Sprint planning/ });
    fireEvent.click(part);
    const popover = screen.getByRole('dialog', { name: 'Playbook: Sprint planning' });
    // The focus is in the popover, on its first control.
    expect(popover.contains(document.activeElement)).toBe(true);
    fireEvent.keyDown(document.activeElement, { key: 'Escape' });
    expect(screen.queryByRole('dialog', { name: 'Playbook: Sprint planning' })).toBeNull();
    expect(document.activeElement).toBe(part);
    expect(document.getElementById('meeting-assistant-panel').hidden).toBe(false);
  });

  it('lets the owner change or remove the playbook from the status line', () => {
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: vi.fn() };
    renderPage({ item: LIVE, notifications: notificationsOf([]) });
    fireEvent.click(within(screen.getByTestId('live-status')).getByRole('button', { name: /Sprint planning/ }));
    const popover = screen.getByTestId('live-status-popover-playbook');
    expect(within(popover).getByRole('button', { name: 'Change' })).toBeTruthy();
    fireEvent.click(within(popover).getByRole('button', { name: 'Remove' }));
    // The same dialog as the Live tab's, with its version check; the popover makes way for it.
    expect(screen.queryByTestId('live-status-popover-playbook')).toBeNull();
    expect(screen.getByRole('dialog', { name: 'Remove the meeting playbook' })).toBeTruthy();
  });

  it('offers the owner a playbook from the status line when the meeting runs none', () => {
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: vi.fn() };
    renderPage({ item: { ...LIVE, playbook: null }, notifications: notificationsOf([]) });
    fireEvent.click(within(screen.getByTestId('live-status')).getByRole('button', { name: 'No playbook' }));
    const popover = screen.getByTestId('live-status-popover-playbook');
    expect(within(popover).getByRole('button', { name: 'Choose a playbook' })).toBeTruthy();
  });

  it('shows a shared user which playbook runs from the status line, without the controls', () => {
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: vi.fn() };
    renderPage({ item: { ...LIVE, owner: 'bob', sharedWith: '[alice]' }, notifications: notificationsOf([]) });
    fireEvent.click(within(screen.getByTestId('live-status')).getByRole('button', { name: /Sprint planning/ }));
    const popover = screen.getByTestId('live-status-popover-playbook');
    expect(within(popover).getByTestId('playbook-chosen-by')).toBeTruthy();
    expect(within(popover).queryByRole('button', { name: 'Change' })).toBeNull();
    expect(within(popover).queryByRole('button', { name: 'Remove' })).toBeNull();
    // A shared user still turns live guidance on and off.
    fireEvent.click(within(screen.getByTestId('live-status')).getByRole('button', { name: /Guidance on/ }));
    expect(
      within(screen.getByTestId('live-status-popover-guidance')).getByRole('switch', { name: /On for this meeting/ })
        .disabled,
    ).toBe(false);
  });

  it('does not offer a playbook from the status line to a shared user when the meeting runs none', () => {
    callsContext.value = { calls: [], sendUpdateMeetingPreparation: vi.fn() };
    renderPage({
      item: { ...LIVE, playbook: null, owner: 'bob', sharedWith: '[alice]' },
      notifications: notificationsOf([]),
    });
    expect(within(screen.getByTestId('live-status')).queryByRole('button', { name: 'No playbook' })).toBeNull();
  });

  it("marks the Live tab while the assistant keeps the meeting's whiteboards up to date", () => {
    renderPage({ item: { ...LIVE, whiteboardsEnabled: true }, notifications: notificationsOf([]) });
    // No whiteboard yet, so nothing is being updated.
    expect(screen.queryByTestId('live-tab-live')).toBeNull();
  });

  it('marks the Live tab once the meeting has a whiteboard the assistant updates', async () => {
    responses.whiteboards = [{ WhiteboardId: 'w1', Title: 'Retro', Template: 'retrospective', Panels: [] }];
    try {
      renderPage({ item: { ...LIVE, whiteboardsEnabled: true }, notifications: notificationsOf([]) });
      expect(await screen.findByTestId('live-tab-live')).toBeTruthy();
      expect(within(screen.getByTestId('live-status')).getByText('1 whiteboard, assistant on')).toBeTruthy();
    } finally {
      responses.whiteboards = null;
    }
  });

  it('shows the other categories above the tabs where the page has no drawer, and no guidance there', () => {
    renderPage({ item: LIVE, notifications: notificationsOf([guidance, summaryReady]), notificationsInline: true });
    const inline = screen.getByTestId('meeting-notifications-inline');
    expect(within(inline).getByText('The summary is ready')).toBeTruthy();
    expect(within(inline).queryByText('Ask who owns the launch')).toBeNull();
  });

  it('marks the Live panel button when guidance arrives while the panel is closed', () => {
    window.localStorage.setItem('lma-meeting-assistant-seen-live:alice', JSON.stringify([LIVE.callId]));
    window.localStorage.setItem('lma-meeting-assistant-open:alice', 'false');
    const { rerender } = renderPage({ item: LIVE, notifications: notificationsOf([]) });
    const arrived = { ...notificationsOf([guidance]), liveArrivals: 1, arrivalsByCategory: { guidance: 1 } };
    rerender(
      <MeetingNotificationsContext.Provider value={{ callId: LIVE.callId, notifications: arrived }}>
        <MemoryRouter initialEntries={['/calls/m']}>
          <CallPanel
            item={LIVE}
            callTranscriptPerCallId={TRANSCRIPT}
            setToolsOpen={vi.fn()}
            getCallDetailsFromCallIds={vi.fn()}
            tabInUrl
          />
        </MemoryRouter>
      </MeetingNotificationsContext.Provider>,
    );
    expect(screen.getByRole('button', { name: /^Live panel/ }).textContent).toContain('new guidance');
  });
});

describe('the Live tab', () => {
  const LIVE = {
    ...ITEM,
    recordingStatusLabel: IN_PROGRESS_STATUS,
    recordingStatusIcon: 'in-progress',
    guidanceEnabled: true,
    whiteboardsEnabled: false,
    playbook: {
      SkillId: 'sprint-planning',
      Name: 'sprint-planning',
      DisplayName: 'Sprint planning',
      Origin: 'chosen',
      Guidance: { Checks: ['risk_probe', 'time_check'] },
    },
  };
  const tabPanel = (name) =>
    document.getElementById(screen.getByRole('tab', { name: new RegExp(`^${name}`) }).getAttribute('aria-controls'));

  beforeEach(() => {
    vi.stubEnv('VITE_ENABLE_AGENT_ASSIST', 'true');
    window.localStorage.clear();
    callsContext.value = {
      calls: [],
      sendUpdateMeetingPreparation: vi.fn(async () => ({ ok: true })),
      sendRequestMeetingDigest: vi.fn(),
    };
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    responses.whiteboards = null;
    responses.whiteboardsEnabled = undefined;
    responses.whiteboardsAvailable = false;
  });

  it('holds the playbook, live guidance and the whiteboards, in that order, and the Summary tab none of them', () => {
    renderPage({ item: LIVE, url: '/calls/m?tab=live', notifications: notificationsOf([]) });
    expect(selectedTab().textContent).toBe('Live');
    const live = tabPanel('Live');
    const playbook = within(live).getByTestId('meeting-playbook-panel');
    const guidance = within(live).getByTestId('live-guidance-panel');
    const boards = within(live).getByRole('heading', { name: /^Whiteboards/ });
    // eslint-disable-next-line no-bitwise
    expect(playbook.compareDocumentPosition(guidance) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // eslint-disable-next-line no-bitwise
    expect(guidance.compareDocumentPosition(boards) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // Live guidance names the checks the playbook turned on, and mutes it for the user.
    expect(within(guidance).getByTestId('live-guidance-checks').textContent).toMatch(
      /^Checks from the Sprint planning/,
    );
    expect(within(guidance).getByRole('checkbox', { name: 'Mute it for me on every meeting' })).toBeTruthy();
    // The deployment's settings are an Admin's, and this user is not one.
    expect(within(guidance).queryByTestId('live-guidance-settings-link')).toBeNull();
    const summary = tabPanel('Summary');
    expect(within(summary).queryByTestId('meeting-playbook-panel')).toBeNull();
    expect(within(summary).queryByTestId('live-guidance-panel')).toBeNull();
  });

  it('opens for a link saved when it was the Whiteboards tab', () => {
    renderPage({ item: LIVE, url: '/calls/m?tab=whiteboards', notifications: notificationsOf([]) });
    expect(selectedTab().textContent).toBe('Live');
  });

  it('is not on a Participant page, where a link to it opens the transcript', () => {
    render(
      <MemoryRouter initialEntries={['/calls/m?tab=live']}>
        <CallPanel
          item={LIVE}
          callTranscriptPerCallId={TRANSCRIPT}
          setToolsOpen={vi.fn()}
          getCallDetailsFromCallIds={vi.fn()}
          tabInUrl
          participantMode
          participantMeeting={{ consent: null, participantNames: [], signRecording: vi.fn() }}
        />
      </MemoryRouter>,
    );
    expect(screen.getAllByRole('tab').map((tab) => tab.textContent)).toEqual(['Summary', 'Transcript', 'Details']);
    expect(selectedTab().textContent).toBe('Transcript');
  });

  it("names a Participant's panel Assistant, as its header button is", () => {
    render(
      <MemoryRouter initialEntries={['/calls/m']}>
        <CallPanel
          item={LIVE}
          callTranscriptPerCallId={TRANSCRIPT}
          setToolsOpen={vi.fn()}
          getCallDetailsFromCallIds={vi.fn()}
          participantMode
          participantMeeting={{ consent: null, participantNames: [], signRecording: vi.fn() }}
        />
      </MemoryRouter>,
    );
    expect(screen.getByRole('button', { name: 'Assistant' })).toBeTruthy();
    expect(screen.getByTestId('live-panel').getAttribute('aria-label')).toBe('Assistant');
  });

  it("turns the whiteboards' assistant on from the status line, and the Live tab's switch follows", async () => {
    responses.whiteboards = [];
    responses.whiteboardsEnabled = false;
    responses.whiteboardsAvailable = true;
    renderPage({ item: LIVE, notifications: notificationsOf([]) });
    const status = screen.getByTestId('live-status');
    fireEvent.click(await within(status).findByRole('button', { name: 'Whiteboards off' }));
    const popover = screen.getByTestId('live-status-popover-whiteboards');
    expect(within(popover).getByText('No whiteboards yet.')).toBeTruthy();
    fireEvent.click(within(popover).getByRole('switch', { name: /Assistant keeps whiteboards updated/ }));
    await waitFor(() => expect(within(status).getByRole('button', { name: 'Whiteboards on' })).toBeTruthy());
    expect(responses.requests.some((query) => query.includes('updateCallWhiteboards'))).toBe(true);
    const tabSwitch = within(tabPanel('Live')).getByRole('switch', { name: /Assistant keeps whiteboards updated/ });
    expect(tabSwitch.checked).toBe(true);
  });
});

describe('the row of tabs while the Live panel lies over them', () => {
  const rowWith = (className) => {
    const container = document.createElement('div');
    const row = document.createElement('div');
    row.className = className;
    const list = document.createElement('ul');
    list.setAttribute('role', 'tablist');
    row.appendChild(list);
    container.appendChild(row);
    return { container, row, list };
  };

  it('makes the tab header row sticky while overlaying, and plain again after', () => {
    const { row, list } = rowWith('awsui_tabs-header_14rmt_1gg42_52');
    expect(stickyTabRow(list, true)).toBe(row);
    expect(row.classList.contains(STICKY_TABS_CLASS)).toBe(true);
    expect(stickyTabRow(list, false)).toBeNull();
    expect(row.classList.contains(STICKY_TABS_CLASS)).toBe(false);
    expect(stickyTabRow(null, true)).toBeNull();
  });

  it('falls back to the tab list’s parent when the row’s class is not found', () => {
    const { row, list } = rowWith('something-else');
    expect(stickyTabRow(list, true)).toBe(row);
  });

  it('measures the row’s bottom from its scrolling container, not where it is stuck', () => {
    const { container, row, list } = rowWith('awsui_tabs-header_x');
    // Scrolled 400 px: the container is above the window, the stuck row is not.
    container.getBoundingClientRect = () => ({ top: -330, bottom: 900 });
    row.getBoundingClientRect = () => ({ top: 56, bottom: 104, height: 48 });
    list.getBoundingClientRect = () => ({ top: 56, bottom: 104 });
    expect(tabRowBottom(list, row, 48)).toBe(-282);
    // Not sticky: the list's own bottom.
    expect(tabRowBottom(list, null, 0)).toBe(104);
  });
});

describe("the transcript's height", () => {
  it('reaches from where the transcript starts on the page to the foot of the window', () => {
    expect(fillWindowHeight(400, 800)).toBe(384);
    expect(fillWindowHeight(500.4, 1080)).toBe(564);
  });

  it('is never less than its least height, however low the transcript starts', () => {
    expect(fillWindowHeight(700, 768)).toBe(MIN_TRANSCRIPT_HEIGHT_PX);
  });
});

describe("the header's line of attributes", () => {
  it('keeps room for the consent setting while it is read, and for the cost from the first render', () => {
    consentState.value = { consent: null, loading: true };
    renderPage();
    expect(document.querySelector('.meeting-header-slot-consent')).toBeTruthy();
    expect(screen.queryByTestId('meeting-consent-indicator')).toBeNull();
    expect(screen.getByTestId('meeting-cost-chip').closest('.meeting-header-slot-cost')).toBeTruthy();
  });
});

describe("the Participants section's requests to be added", () => {
  const request = notificationFixture('r1', {
    CallId: ITEM.callId,
    Category: 'meeting',
    Type: 'participant_list_request',
    Title: 'Asked to be added to the participant list',
    Actions: [{ Label: 'Copy name and address', Kind: 'COPY', Payload: '{"text":"Bea Ruiz <bea@example.com>"}' }],
  });

  it("shows the owner a request from the meeting's notifications", () => {
    renderPage({
      item: { ...ITEM, participants: [{ name: 'Ana Lima', email: 'ana@example.com' }] },
      url: '/calls/m?tab=details',
      notifications: notificationsOf([request]),
    });
    const section = screen.getByTestId('meeting-participants');
    expect(within(section).getByText('Asked to be added')).toBeTruthy();
    expect(section.textContent).toContain('Bea Ruiz <bea@example.com>');
  });

  it('shows no request once the person is on the list', () => {
    renderPage({
      item: { ...ITEM, participants: [{ name: 'Bea Ruiz', email: 'Bea@example.com' }] },
      url: '/calls/m?tab=details',
      notifications: notificationsOf([request]),
    });
    expect(within(screen.getByTestId('meeting-participants')).queryByText('Asked to be added')).toBeNull();
  });
});
