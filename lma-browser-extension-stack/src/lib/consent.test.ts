/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import {
  ConsentSettings,
  captureStopped,
  consentPayload,
  consentRequired,
  describeConsentState,
  emptyStep,
  noticePosted,
  noticeShared,
  fetchConsentSettings,
  parseServerFrame,
  renderNotice,
  startBlockedReason,
  withoutConsent,
} from './consent';
import { TokenProtocolSupport, transcriberUrl } from './transcriber-connection';
import { DEFAULT_VIDEO_NOTICE_TEXT, noticeWithVideo } from './screen-video';

const OPT_IN: ConsentSettings = {
  event: 'CONSENT_SETTINGS',
  available: true,
  mode: 'opt_in',
  rule: 'owner_attests',
  supported: true,
  noticeTemplate: '{LMA_USER} would like to record {meeting}. Reply "{consent_phrase}" or "{objection_phrase}".',
  consentPhrase: 'I consent',
  objectionPhrase: 'I object',
};
const NOTIFY: ConsentSettings = { ...OPT_IN, mode: 'notify', rule: null, noticeTemplate: 'Recorded.' };

describe('the consent step', () => {
  test('fills the notice as the transcriber does', () => {
    expect(renderNotice(OPT_IN.noticeTemplate, { lmaUser: 'Ana', meeting: 'Weekly', consentPhrase: 'I consent', objectionPhrase: 'I object' }))
      .toBe('Ana would like to record Weekly. Reply "I consent" or "I object".');
    expect(renderNotice('{LMA_USER} / {meeting}', {})).toBe('The meeting organizer / this meeting');
    expect(renderNotice('x'.repeat(3000), {})).toHaveLength(2000);
  });

  it('fills {retention} with the sentences the transcriber gave, or with nothing', () => {
    const sentences = 'The transcript is deleted 15 minutes after the summary is written.';
    expect(renderNotice('{LMA_USER} records. {retention} Nothing yet.', { lmaUser: 'Ana', retention: sentences }))
      .toBe(`Ana records. ${sentences} Nothing yet.`);
    expect(renderNotice('{LMA_USER} records. {retention} Nothing yet.', { lmaUser: 'Ana' }))
      .toBe('Ana records. Nothing yet.');
    expect(renderNotice('{LMA_USER}: {retention}', { lmaUser: '{retention}' })).toBe('{retention}:');
  });

  test('applies only when the transcriber answered with notify or opt-in', () => {
    expect(consentRequired(null)).toBe(false);
    expect(consentRequired({ ...OPT_IN, mode: 'off' })).toBe(false);
    expect(consentRequired({ event: 'CONSENT_SETTINGS', available: false })).toBe(false);
    expect(consentRequired(NOTIFY)).toBe(true);
  });

  test('holds an opt-in start until it is confirmed with a method', () => {
    expect(startBlockedReason(OPT_IN, emptyStep())).toMatch(/Confirm that everyone agreed/);
    expect(startBlockedReason(OPT_IN, { ...emptyStep(), confirmed: true })).toMatch(/Choose how everyone agreed/);
    expect(startBlockedReason(OPT_IN, { ...emptyStep(), confirmed: true, method: 'verbal' })).toBe('');
    expect(startBlockedReason({ ...OPT_IN, supported: false, reason: 'Use a Virtual Participant.' }, emptyStep()))
      .toBe('Use a Virtual Participant.');
  });

  test('fixes what the notice says once it is posted in the chat', () => {
    expect(noticePosted(emptyStep())).toBe(false);
    expect(noticePosted({ ...emptyStep(), chatPost: 'sent' })).toBe(true);
    expect(noticePosted({ ...emptyStep(), chatPost: 'confirmed' })).toBe(true);
    expect(noticePosted({ ...emptyStep(), chatPost: 'failed' })).toBe(false);
  });

  test('fixes what the notice says once it is copied, posted or confirmed as given', () => {
    expect(noticeShared(emptyStep())).toBe(false);
    expect(noticeShared({ ...emptyStep(), chatPost: 'failed' })).toBe(false);
    expect(noticeShared({ ...emptyStep(), noticeCopied: true })).toBe(true);
    expect(noticeShared({ ...emptyStep(), chatPost: 'sent' })).toBe(true);
    expect(noticeShared({ ...emptyStep(), confirmed: true })).toBe(true);
  });

  test('holds the start while the settings are still being read', () => {
    expect(startBlockedReason(null, emptyStep(), true)).toMatch(/Reading the meeting consent settings/);
    expect(startBlockedReason(null, emptyStep(), false)).toBe('');
  });

  test('lets a notify meeting start unconfirmed', () => {
    expect(startBlockedReason(NOTIFY, emptyStep())).toBe('');
    expect(startBlockedReason(null, emptyStep())).toBe('');
  });

  test('counts a notice posted in the chat only once the user has seen it appear', () => {
    expect(startBlockedReason(NOTIFY, { ...emptyStep(), chatPost: 'sent' })).toMatch(/appeared in the meeting chat/);
    expect(startBlockedReason(NOTIFY, { ...emptyStep(), chatPost: 'confirmed' })).toBe('');
    expect(startBlockedReason(NOTIFY, { ...emptyStep(), chatPost: 'failed' })).toBe('');
  });

  test('sends the step with START, and mode off when the settings are not known', () => {
    const step = { confirmed: true, method: 'chat' as const, statement: '  We all agreed. ', chatPost: 'confirmed' as const };
    expect(consentPayload(OPT_IN, step, { lmaUser: 'Ana', meetingName: 'Weekly', noticeText: 'N' })).toEqual({
      mode: 'opt_in',
      confirmed: true,
      method: 'chat',
      noticeText: 'N',
      lmaUser: 'Ana',
      meetingName: 'Weekly',
      statement: 'We all agreed.',
      client: 'Browser extension',
    });
    expect(consentPayload(null, step, { lmaUser: 'Ana', meetingName: 'Weekly', noticeText: '' }))
      .toEqual({ mode: 'off', confirmed: false, client: 'Browser extension' });
  });

  test('reads the transcriber frames', () => {
    expect(parseServerFrame('{"event":"CONSENT_STATE","captureAllowed":false}')).toEqual({ event: 'CONSENT_STATE', captureAllowed: false });
    expect(parseServerFrame('not json')).toBeNull();
    expect(parseServerFrame(new ArrayBuffer(2))).toBeNull();
    expect(captureStopped({ event: 'CONSENT_STATE', captureAllowed: false })).toBe(true);
    expect(captureStopped({ event: 'CONSENT_STATE', captureAllowed: true })).toBe(false);
    expect(describeConsentState({ event: 'CONSENT_STATE', status: 'granted', captureAllowed: true })?.type).toBe('success');
    expect(describeConsentState({ event: 'CONSENT_STATE', status: 'objected', captureAllowed: false })?.text).toMatch(/objected/);
    expect(describeConsentState({ event: 'CONSENT_STATE', captureAllowed: false, message: 'Refused.' })).toEqual({ type: 'error', text: 'Refused.' });
  });

  test('leaves the consent step out of the frames after START', () => {
    const start = { callEvent: 'START', callId: 'c', consent: { mode: 'notify' } };
    expect(withoutConsent({ ...start, callEvent: 'END' })).toEqual({ callEvent: 'END', callId: 'c' });
    const speaker: { callEvent: string, callId: string, consent?: unknown } = { callEvent: 'SPEAKER_CHANGE', callId: 'c' };
    expect(withoutConsent(speaker)).toEqual({ callEvent: 'SPEAKER_CHANGE', callId: 'c' });
  });

});

describe('fetchConsentSettings', () => {
  const TOKENS = { access_token: 'acc.ess.tok', id_token: 'id.tok.en', refresh_token: 'ref.resh' };
  class FakeSocket {
    static all: FakeSocket[] = [];
    static get last() { return FakeSocket.all[FakeSocket.all.length - 1]; }
    sent: string[] = [];
    closed = false;
    onopen: (() => void) | null = null;
    onmessage: ((event: { data: string }) => void) | null = null;
    onerror: (() => void) | null = null;
    onclose: (() => void) | null = null;
    constructor(public url: string, public protocols?: string[]) { FakeSocket.all.push(this); }
    send(data: string) { this.sent.push(data); }
    close() { this.closed = true; }
  }
  const supported = async (): Promise<TokenProtocolSupport> => 'supported';
  const options = { WebSocketClass: FakeSocket as unknown as typeof WebSocket, checkSupport: supported };
  // The capability check is asynchronous: the socket is created after it.
  const created = async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    return FakeSocket.last;
  };

  beforeEach(() => {
    FakeSocket.all = [];
  });

  test('asks for the settings naming this client, and closes the connection', async () => {
    const answer = fetchConsentSettings('wss://x', TOKENS, options);
    const socket = await created();
    socket.onopen?.();
    expect(JSON.parse(socket.sent[0])).toEqual({ callEvent: 'CONSENT_SETTINGS', clientType: 'BROWSER_EXTENSION' });
    socket.onmessage?.({ data: JSON.stringify({ ...NOTIFY, videoAllowed: true }) });
    await expect(answer).resolves.toMatchObject({ mode: 'notify', videoAllowed: true });
    expect(socket.closed).toBe(true);
  });

  test('offers the tokens as subprotocols, with none in the URL', async () => {
    fetchConsentSettings('wss://x', TOKENS, options);
    await created();
    expect(FakeSocket.all).toHaveLength(1);
    expect(FakeSocket.last.url).toBe('wss://x');
    expect(FakeSocket.last.protocols).toEqual([
      'lma-transcriber',
      'lma-transcriber.access-token.acc.ess.tok',
      'lma-transcriber.id-token.id.tok.en',
      'lma-transcriber.refresh-token.ref.resh',
    ]);
  });

  test('gives null, without a second connection, when the connection fails before opening', async () => {
    // A transcriber that reads subprotocols can refuse a connection too (an
    // expired token, a rate limit, a dropped network): the tokens are not
    // then sent in the URL.
    const answer = fetchConsentSettings('wss://x', TOKENS, options);
    const refused = await created();
    refused.onerror?.();
    refused.onclose?.();
    await expect(answer).resolves.toBeNull();
    expect(FakeSocket.all).toHaveLength(1);
    expect(FakeSocket.all[0].url).toBe('wss://x');
  });

  test('a capability check that got no answer still offers the subprotocols', async () => {
    fetchConsentSettings('wss://x', TOKENS, { ...options, checkSupport: async () => 'unknown' });
    const socket = await created();
    expect(socket.url).toBe('wss://x');
    expect(socket.protocols?.[0]).toBe('lma-transcriber');
  });

  test('uses the query string for a transcriber that answered that it does not read subprotocols', async () => {
    const answer = fetchConsentSettings('wss://x', TOKENS, { ...options, checkSupport: async () => 'unsupported' });
    const socket = await created();
    expect(socket.protocols).toBeUndefined();
    expect(socket.url).toBe(transcriberUrl('wss://x', TOKENS));
    socket.onopen?.();
    socket.onmessage?.({ data: JSON.stringify(NOTIFY) });
    await expect(answer).resolves.toMatchObject({ mode: 'notify' });
  });

  test('gives null when the transcriber does not answer', async () => {
    vi.useFakeTimers();
    const answer = fetchConsentSettings('wss://x', TOKENS, { ...options, timeoutMs: 50 });
    vi.advanceTimersByTime(60);
    await expect(answer).resolves.toBeNull();
    vi.useRealTimers();
  });
});

describe('the video sentence', () => {
  test("ends the notice while screen video is on: the deployment's, or the shipped one", () => {
    const settings: ConsentSettings = { event: 'CONSENT_SETTINGS', available: true, mode: 'notify', videoNoticeText: 'Video too.' };
    expect(noticeWithVideo('Recorded.', settings, true)).toBe('Recorded. Video too.');
    expect(noticeWithVideo('Recorded.', settings, false)).toBe('Recorded.');
    expect(noticeWithVideo('Recorded.', { ...settings, videoNoticeText: undefined }, true))
      .toBe(`Recorded. ${DEFAULT_VIDEO_NOTICE_TEXT}`);
  });
});
