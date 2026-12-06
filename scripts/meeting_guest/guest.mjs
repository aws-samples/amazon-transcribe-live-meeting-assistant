// Copyright (c) 2025 Amazon.com
// This file is licensed under the MIT-0 License.
// See the LICENSE file in the project root for full license information.
//
// A scripted guest in a Google Meet meeting, for demo recordings, simulated
// meetings and the scheduled end-to-end test. It runs as a one-off ECS task from
// the Virtual Participant's own container image (see meeting_guest.py), so it
// joins from AWS with the same CloakBrowser the VP uses, and it has no AWS
// credentials: everything it reads or writes goes through presigned URLs.
//
// Environment:
//   MEET_URL     the meeting link
//   GUEST_NAME   the name typed on the pre-join screen
//   AUDIO_URL    presigned GET of a WAV file, played once as the microphone
//   START_AUDIO  on-join (default): play the WAV as soon as the guest is in the
//                call; on-command: wait for a `playat` command
//   CMDS_URL     presigned GET of the commands file, polled every few seconds
//   SHOT_URL     presigned PUT for the latest screenshot (optional)
//
// Each line of the commands file runs once, in order:
//   chat <text>               send <text> in the meeting chat
//   present [<title: a, b>]   share one slide made from the text, or with no
//                             text the demo deck (a slide every 45 s)
//   unpresent                 stop sharing
//   playat <epoch_ms>         play the WAV from that absolute time
//   shot                      upload a screenshot to SHOT_URL
//   probe                     log the controls that could carry the participant count
//   tiles                     log the participant tiles and anything marked as a
//                             presentation
//   leave                     leave the meeting and exit
//
// Media come from the page, not from Chrome's fake capture device: that device
// also stands in for every screen or tab capture (a green test pattern), so a
// guest using it could never share a readable screen. The microphone is a Web
// Audio stream, the camera a blank canvas (it is turned off), and a screen share
// a canvas of the slide, whose track describes itself as a shared browser tab:
// Meet presents only a track that does.
//
// The log lines "IN CALL" and "GAVE UP" are read by meeting_guest.py, and
// "PLAY scheduled {...}" by run_takes.py. "CALL ENDED" (exit code 3), when Meet
// ends the call, is for a person reading the task log.
import { launchPersistentContext } from 'cloakbrowser';

const log = (...a) => console.log(new Date().toISOString().slice(11, 19), '[guest]', ...a);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const MEET_URL = process.env.MEET_URL.includes('?') ? process.env.MEET_URL : `${process.env.MEET_URL}?hl=en`;
const NAME = process.env.GUEST_NAME || 'Conference Room 4';
const START_AUDIO = process.env.START_AUDIO || 'on-join';
const AUDIO = '/tmp/guest-audio.wav';
const MAX_MINUTES = Number(process.env.MAX_MINUTES || 90);

// The demo deck `present` shares when given no text.
const DECK = [
  { title: 'Mobile app launch plan', items: ['Target launch: March 20', 'Payments screen: done', 'Offline sync: about 2 weeks left', 'App store submission by March 10'] },
  { title: 'Beta feedback', items: ['About 400 beta testers', 'Top issue: slow sign-in', 'Fix: optional verification for returning users'] },
  { title: 'Support hiring', items: ['Two support engineers wanted', 'Role 1: open this week', 'Role 2: pending budget approval'] },
];

async function download(url, path) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`download failed: HTTP ${r.status}`);
  const { writeFile } = await import('node:fs/promises');
  await writeFile(path, Buffer.from(await r.arrayBuffer()));
}

async function clickFirst(page, locators, timeout = 4000) {
  for (const l of locators) {
    try {
      await l.first().click({ timeout });
      return true;
    } catch {
      /* try the next one */
    }
  }
  return false;
}

async function shot(page) {
  if (!process.env.SHOT_URL) return log('no SHOT_URL');
  const body = await page.screenshot();
  const r = await fetch(process.env.SHOT_URL, { method: 'PUT', body, headers: { 'content-type': 'image/png' } });
  log('shot', r.status);
}

// Meet mutes a guest who joins a call that already has several people in it.
// Turn the microphone on, and say what the control read.
async function ensureUnmuted(page) {
  const on = page.locator('[aria-label^="Turn on microphone" i]');
  if (await on.count().catch(() => 0)) {
    await on.first().click({ timeout: 3000 }).catch(() => undefined);
    await sleep(800);
    const still = await on.count().catch(() => 0);
    log(still ? 'MIC still muted' : 'MIC unmuted');
    return !still;
  }
  log('MIC on');
  return true;
}

async function playAt(page, epochMs) {
  await ensureUnmuted(page).catch((e) => log('MIC check failed:', e.message));
  const r = await page.evaluate((ms) => window.__lmaPlayAt(ms), epochMs);
  log('PLAY scheduled', JSON.stringify(r));
}

await download(process.env.AUDIO_URL, AUDIO);
const context = await launchPersistentContext({
  headless: false,
  humanize: true,
  humanPreset: 'default',
  userDataDir: `/tmp/guest-profile-${process.pid}`,
  viewport: { width: 1280, height: 800 },
  args: [
    `--fingerprint=${Math.floor(Math.random() * 2 ** 31)}`,
    '--fingerprint-screen-width=1280',
    '--fingerprint-screen-height=800',
    '--window-size=1280,800',
    '--window-position=0,0',
    '--use-fake-ui-for-media-stream',
    '--enable-usermedia-screen-capturing',
    '--auto-accept-this-tab-capture',
    '--autoplay-policy=no-user-gesture-required',
    '--disable-blink-features=AutomationControlled',
    '--disable-notifications',
    '--disable-dev-shm-usage',
    '--no-first-run',
    '--no-default-browser-check',
    '--password-store=basic',
    '--use-mock-keychain',
  ],
  launchOptions: { ignoreDefaultArgs: ['--mute-audio', '--enable-automation'] },
});
const page = context.pages()[0] || (await context.newPage());
// On the context, not the page: a page-level route did not answer the
// in-page fetch of the WAV, and the guest played silence.
await context.addInitScript(() => {
  const md = navigator.mediaDevices;
  if (!md || !md.getUserMedia) return;
  let ctx;
  let dest;
  const ensure = () => {
    if (!ctx) {
      ctx = new AudioContext({ sampleRate: 48000 });
      dest = ctx.createMediaStreamDestination();
    }
  };
  let blank;
  md.getUserMedia = async (c) => {
    const s = new MediaStream();
    if (c && c.audio) {
      ensure();
      s.addTrack(dest.stream.getAudioTracks()[0].clone());
    }
    if (c && c.video) {
      if (!blank) {
        const canvas = document.createElement('canvas');
        canvas.width = 640;
        canvas.height = 360;
        const g = canvas.getContext('2d');
        g.fillStyle = '#202124';
        g.fillRect(0, 0, 640, 360);
        blank = canvas.captureStream(5);
        setInterval(() => g.fillRect(0, 0, 1, 1), 1000);
      }
      s.addTrack(blank.getVideoTracks()[0].clone());
    }
    return s;
  };
  md.enumerateDevices = async () => [
    { deviceId: 'lma-mic', kind: 'audioinput', label: 'LMA microphone', groupId: 'lma' },
    { deviceId: 'lma-cam', kind: 'videoinput', label: 'LMA camera', groupId: 'lma' },
    { deviceId: 'lma-out', kind: 'audiooutput', label: 'LMA speaker', groupId: 'lma' },
  ];
  // Screen share: a canvas of window.__lmaSlide ({title, items}, or a list of
  // them shown 45 s each), large and dark on white so key-frame OCR reads it.
  window.__lmaSlide = { title: 'Slides', items: [] };
  window.__lmaShare = null;
  if (md.getDisplayMedia) {
    md.getDisplayMedia = async () => {
      const canvas = document.createElement('canvas');
      canvas.width = 1280;
      canvas.height = 720;
      const g = canvas.getContext('2d');
      const t0 = Date.now();
      const current = () => {
        const s = window.__lmaSlide;
        return Array.isArray(s) ? s[Math.floor((Date.now() - t0) / 45000) % s.length] : s;
      };
      const draw = () => {
        const { title, items } = current();
        g.fillStyle = '#ffffff';
        g.fillRect(0, 0, 1280, 720);
        g.fillStyle = '#232f3e';
        g.fillRect(0, 0, 1280, 130);
        g.fillStyle = '#ffffff';
        g.font = 'bold 56px Arial, Helvetica, sans-serif';
        g.fillText(title, 50, 88, 1180);
        g.fillStyle = '#232f3e';
        g.font = '40px Arial, Helvetica, sans-serif';
        items.forEach((item, i) => g.fillText(`\u2022 ${item}`, 70, 220 + i * 70, 1150));
        g.fillStyle = `rgb(255,255,${254 + (Date.now() % 2)})`;
        g.fillRect(1279, 719, 1, 1); // a changing pixel keeps frames flowing
      };
      draw();
      const timer = setInterval(draw, 200);
      const stream = canvas.captureStream(15);
      const track = stream.getVideoTracks()[0];
      // Without these settings Meet takes the stream but never presents it.
      const settings = { displaySurface: 'browser', width: 1280, height: 720, frameRate: 15, logicalSurface: true, cursor: 'never', deviceId: 'lma-slides', groupId: 'lma' };
      const realSettings = track.getSettings.bind(track);
      track.getSettings = () => ({ ...realSettings(), ...settings });
      const realCaps = track.getCapabilities ? track.getCapabilities.bind(track) : () => ({});
      track.getCapabilities = () => ({ ...realCaps(), displaySurface: 'browser', logicalSurface: true, cursor: ['never'] });
      Object.defineProperty(track, 'label', { value: current().title || 'Slides', configurable: true });
      try {
        track.contentHint = 'detail';
      } catch {
        /* not settable */
      }
      track.addEventListener('ended', () => clearInterval(timer));
      window.__lmaShare = { stream, timer };
      return stream;
    };
  }
  window.__lmaStopShare = () => {
    const share = window.__lmaShare;
    if (!share) return false;
    clearInterval(share.timer);
    for (const t of share.stream.getTracks()) {
      t.stop();
      t.dispatchEvent(new Event('ended'));
    }
    window.__lmaShare = null;
    return true;
  };
  // Plays the WAV into the microphone from an absolute time, so several guests
  // speak on one timeline whenever each of them joined.
  window.__lmaPlayAt = async (whenMs) => {
    ensure();
    if (ctx.state !== 'running') await ctx.resume();
    const data = await (await fetch('/__lma_guest_audio.wav')).arrayBuffer();
    const buf = await ctx.decodeAudioData(data);
    const delay = (whenMs - Date.now()) / 1000;
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(dest);
    src.start(ctx.currentTime + Math.max(0, delay));
    return { delay, seconds: buf.duration, ctxState: ctx.state };
  };
});
await context.route('**/__lma_guest_audio.wav', (route) => route.fulfill({ path: AUDIO, contentType: 'audio/wav' }));

// A short warm-up, as the VP does for a fresh profile.
try {
  await page.goto('https://www.google.com/', { waitUntil: 'domcontentloaded', timeout: 30000 });
  await sleep(3000);
} catch (e) {
  log('warm-up failed (continuing):', e.message);
}

// Meet sometimes turns an anonymous guest away at first. Retry with backoff,
// clearing google.com cookies from the second retry on, as the VP does.
const refused = () => page.getByText(/can.t join this video call/i).isVisible().catch(() => false);
// Attempts at typing one chat message before the command is reported as failed.
const CHAT_ATTEMPTS = 3;
const BACKOFF = [5000, 10000, 20000, 20000, 20000];
let inCall = false;
for (let attempt = 0; attempt < 6 && !inCall; attempt += 1) {
  if (attempt) {
    log(`retry ${attempt} in ${BACKOFF[attempt - 1] / 1000}s`);
    await sleep(BACKOFF[attempt - 1]);
    if (attempt >= 2) await context.clearCookies({ domain: /(^|\.)google\.com$/ }).catch(() => undefined);
  }
  await page.goto(MEET_URL, { waitUntil: 'domcontentloaded' }).catch(() => undefined);
  await page.waitForLoadState('networkidle', { timeout: 15000 }).catch(() => undefined);
  await sleep(3000);
  if (await refused()) {
    log('refused on load');
    continue;
  }
  await clickFirst(page, [page.getByRole('button', { name: /use microphone and camera/i })], 5000);
  await sleep(1500);
  // Meet may first offer to sign in or continue as a guest; the name field
  // comes after the guest choice (the wordings seen live; a subset of the
  // VP's MEET_GUEST_CHOICE_TEXT in google-meet-page.ts).
  if (
    await clickFirst(
      page,
      [page.getByRole('button', { name: /^(?:continue|join) as (?:a )?guest\b|^continue without signing in\b/i })],
      3000,
    )
  ) {
    log('continued as guest');
    await sleep(2000);
  }
  const nameBox = page.getByRole('textbox', { name: /name/i });
  if (!(await nameBox.count())) {
    log('no name field');
    continue;
  }
  await nameBox.first().fill(NAME);
  await clickFirst(page, [page.locator('[aria-label^="Turn off camera" i]')], 3000);
  await sleep(1000);
  const joined = await clickFirst(page, [
    page.getByRole('button', { name: /^Join now$/i }),
    page.getByRole('button', { name: /^Ask to join$/i }),
  ]);
  log(joined ? 'join clicked' : 'no join button');
  for (let i = 0; i < 40; i += 1) {
    await sleep(1500);
    if (await refused()) break;
    if (await page.locator('[aria-label^="Leave call" i]').count()) {
      inCall = true;
      break;
    }
  }
  if (!inCall) log('not admitted');
}
if (inCall) {
  // In the call: unmute and, by default, start the WAV, then say so, so that
  // whoever reads IN CALL knows the audio has started.
  if (START_AUDIO === 'on-command') {
    await ensureUnmuted(page).catch((e) => log('MIC check failed:', e.message));
  } else {
    await playAt(page, Date.now()).catch((e) => log('PLAY failed:', e.message));
  }
  log('IN CALL');
}
await shot(page).catch(() => undefined);
if (!inCall) {
  log('GAVE UP');
  await context.close();
  process.exit(2);
}

// The screens Meet shows once the call is over for this guest, as the VP's
// handler reads them (google-meet-page.ts MEET_SCREEN_PHRASES ended/removed).
const CALL_OVER = [
  'the call has ended', 'this call has ended', 'the meeting has ended', 'this meeting has ended',
  'ended the call for everyone', 'ended the meeting for everyone', 'call ended for everyone',
  "you've been removed from the meeting", 'you have been removed from the meeting',
  "you've been removed from the call", 'removed you from the meeting', 'removed you from the call',
];
async function callOver() {
  // Still in the call while its Leave call button is there, whatever the chat says.
  if (await page.getByRole('button', { name: /leave call/i }).count().catch(() => 0)) return null;
  // Normalised as the VP's normalizeMeetText does: Meet writes "you’ve" with a typographic apostrophe.
  const text = ((await page.locator('body').innerText().catch(() => '')) || '')
    .replace(/[\u2018\u2019\u02bc]/g, "'")
    .replace(/\s+/g, ' ')
    .toLowerCase();
  return CALL_OVER.find((phrase) => text.includes(phrase)) || null;
}

async function present(arg) {
  // `present <title: item, item>`: one slide; `present`: the demo deck.
  let slide = DECK;
  if (arg) {
    const [title, ...rest] = arg.split(/:\s+/);
    slide = { title, items: rest.join(': ').split(/,\s+/).filter(Boolean) };
  }
  await page.evaluate((s) => {
    window.__lmaSlide = s;
  }, slide);
  await page.bringToFront();
  const ok = await clickFirst(page, [
    page.locator('[aria-label^="Share screen" i]'),
    page.locator('[aria-label^="Present now" i]'),
  ]);
  await sleep(2500);
  await clickFirst(page, [
    page.getByRole('menuitem', { name: /a tab|chrome tab|your entire screen|a window/i }),
    page.getByRole('button', { name: /^share$/i }),
  ], 1500);
  await sleep(5000);
  const sharing = await page.evaluate(() => !!window.__lmaShare);
  const presenting = await page.getByText(/you are presenting|you're presenting|stop presenting/i).count().catch(() => 0);
  log('present', ok ? 'clicked' : 'button not found', sharing ? 'stream handed over' : 'no stream', presenting ? 'PRESENTING' : 'Meet shows no presenting bar');
}

async function unpresent() {
  await page.bringToFront();
  const stopped = await clickFirst(page, [
    page.getByRole('button', { name: /stop presenting/i }),
    page.locator('[aria-label^="Stop presenting" i]'),
    page.getByRole('button', { name: /^stop sharing$/i }),
  ], 4000);
  const ended = await page.evaluate(() => window.__lmaStopShare && window.__lmaStopShare()).catch(() => false);
  log('unpresent', stopped ? 'stopped' : 'stop button not found', ended ? '(share track ended)' : '');
}

// Every participant tile, the People count and anything labelled as a
// presentation, for checking how Meet marks a shared screen (a tile whose
// controls name "<name>'s presentation").
const tiles = () => page.evaluate(() => {
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim();
  return {
    tiles: Array.from(document.querySelectorAll('[data-participant-id]')).map((el) => ({
      id: el.getAttribute('data-participant-id'),
      visible: vis(el),
      text: clean(el.textContent).slice(0, 120),
      labels: Array.from(el.querySelectorAll('[aria-label]')).map((n) => n.getAttribute('aria-label')).filter(Boolean).slice(0, 12),
    })),
    marked: Array.from(document.querySelectorAll('[aria-label],[data-tooltip]'))
      .map((el) => ({ label: el.getAttribute('aria-label') || el.getAttribute('data-tooltip'), visible: vis(el), inTile: !!el.closest('[data-participant-id]') }))
      .filter((x) => /present|screen|shar/i.test(x.label || ''))
      .slice(0, 30),
    people: Array.from(document.querySelectorAll('[role="button"]')).map((el) => clean(el.textContent)).filter((t) => /^people\s*\d+|\d+\s*people/i.test(t)).slice(0, 3),
  };
});

// Logs the controls that could carry the participant count, for checking the
// Virtual Participant's Meet selectors against the current page.
const probe = () => page.evaluate(() =>
  [...document.querySelectorAll('button, [role="button"], [aria-label], [data-tooltip]')]
    .map((el) => ({
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role'),
      label: el.getAttribute('aria-label'),
      tooltip: el.getAttribute('data-tooltip'),
      text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80),
      visible: el.getBoundingClientRect().width > 0,
    }))
    .filter((e) => /people|participant|everyone|contributor|\b\d{1,3}\b/i.test(`${e.label} ${e.tooltip} ${e.text}`))
    .slice(0, 60),
);

let done = 0;
const deadline = Date.now() + MAX_MINUTES * 60 * 1000;
while (Date.now() < deadline) {
  // A meeting ended for everyone leaves the guest on an end screen, where its
  // audio plays to nobody: say so and stop, rather than run out the clock.
  const over = await callOver();
  if (over) {
    log('CALL ENDED:', over);
    await context.close();
    process.exit(3);
  }
  let lines = [];
  try {
    const r = await fetch(process.env.CMDS_URL);
    if (r.ok) lines = (await r.text()).split('\n').filter(Boolean);
  } catch {
    /* poll again */
  }
  for (; done < lines.length; done += 1) {
    const [cmd, ...rest] = lines[done].split(' ');
    const arg = rest.join(' ');
    try {
      if (cmd === 'chat') {
        // A Meet pop-up can cover the chat box, or the chat button can close the
        // panel it was meant to open: dismiss, open the panel, and try again.
        const box = page.getByRole('textbox', { name: /send a message/i });
        for (let attempt = 1; ; attempt += 1) {
          try {
            if (!(await box.count()) || !(await box.first().isVisible())) {
              await page.keyboard.press('Escape').catch(() => undefined);
              await clickFirst(page, [
                page.getByRole('button', { name: /chat with everyone/i }),
                page.getByRole('button', { name: /chat/i }),
              ]);
              await box.first().waitFor({ state: 'visible', timeout: 5000 });
            }
            await box.first().fill(arg, { timeout: 10000 });
            await box.first().press('Enter');
            break;
          } catch (e) {
            if (attempt >= CHAT_ATTEMPTS) throw e;
            log(`chat attempt ${attempt} failed (${e.message.split('\n')[0]}); trying again`);
            await page.keyboard.press('Escape').catch(() => undefined);
            await sleep(1500);
          }
        }
        log('chat sent:', arg);
      } else if (cmd === 'present') {
        await present(arg);
      } else if (cmd === 'unpresent') {
        await unpresent();
      } else if (cmd === 'playat') {
        await playAt(page, Number(arg));
      } else if (cmd === 'tiles') {
        log('TILES', JSON.stringify(await tiles()));
      } else if (cmd === 'shot') {
        await shot(page);
      } else if (cmd === 'probe') {
        for (const e of await probe()) log('probe', JSON.stringify(e));
      } else if (cmd === 'leave') {
        await clickFirst(page, [page.getByRole('button', { name: /leave call/i })]);
        log('left');
        await context.close();
        process.exit(0);
      } else {
        log('unknown command:', cmd);
      }
    } catch (e) {
      log('command failed:', lines[done], e.message.split('\n')[0]);
    }
  }
  await sleep(4000);
}
log('time limit reached; leaving');
await context.close();
process.exit(0);
