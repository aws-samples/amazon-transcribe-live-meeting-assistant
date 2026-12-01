/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Download › Whiteboards (PDF), Meeting pack… and Summary › Email
 * participants…, through the Download menu: what is ticked, what is disabled
 * and why, progress and sizes, the size warning, the .eml draft, and the
 * mailto fallback.
 */
import React from 'react';
import { afterEach, describe, it, expect, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';

import MeetingDownloadMenu from './MeetingDownloadMenu';
import { NO_DECK_FRAMES, PartUnavailable } from './meeting-pack';
import { NOTHING_TO_SEND } from './MeetingPackModal';
import { DONE_STATUS, IN_PROGRESS_STATUS } from '../common/get-recording-status';

const ITEM = {
  callId: 'Weekly sync-2026-11-03-14-05-09-123',
  callSummaryText: '{"SUMMARY":"Agreed the plan."}',
  recordingStatusLabel: DONE_STATUS,
  participants: [
    { name: 'Ana Lima', email: 'ana@example.com' },
    { name: 'Bo', email: 'bo@example.org' },
  ],
};
const BOARDS = [{ WhiteboardId: 'w1', Title: 'Risks', Version: 1, Panels: [] }];
const MB = 1024 * 1024;

const pdf = (bytes) => new Blob([new Uint8Array(bytes)], { type: 'application/pdf' });
const builders = (sizes = {}) => ({
  summary: vi.fn(async () => pdf(sizes.summary ?? 1000)),
  slides: vi.fn(async (_ctx, { onProgress }) => {
    onProgress(1, 2);
    return pdf(sizes.slides ?? 2000);
  }),
  whiteboards: vi.fn(async () => pdf(sizes.whiteboards ?? 3000)),
});

const renderMenu = (props = {}) =>
  render(
    <MeetingDownloadMenu
      item={ITEM}
      callTranscriptPerCallId={{}}
      keyframeCount={2}
      whiteboards={BOARDS}
      loadAttachments={vi.fn(async () => [])}
      packBuilders={builders()}
      saveFile={vi.fn()}
      // eslint-disable-next-line react/jsx-props-no-spreading -- each test's own dependencies
      {...props}
    />,
  );

const openMenu = () => fireEvent.click(screen.getByRole('button', { name: 'Download' }));
const expandGroup = (name) => {
  [...document.body.children].forEach((child) => {
    // eslint-disable-next-line no-param-reassign -- the test's own render container
    child.style.overflow = 'hidden';
  });
  fireEvent.click(screen.getByRole('menuitem', { name }));
};
const choose = (name) => fireEvent.click(screen.getByRole('menuitem', { name }));
const dialog = () => screen.getByRole('dialog');
const part = (id) => screen.getByTestId(`pack-part-${id}`);
const checkbox = (id) => within(part(id)).getByRole('checkbox');

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('Meeting pack', () => {
  it('ticks every part the meeting has, builds each, and shows its size', async () => {
    renderMenu();
    openMenu();
    choose('Meeting pack (PDF files)…');
    expect(within(dialog()).getByText('Meeting pack')).toBeTruthy();
    ['summary', 'slides', 'whiteboards'].forEach((id) => expect(checkbox(id).checked).toBe(true));
    await waitFor(() => expect(within(part('whiteboards')).getByText('3 KB')).toBeTruthy());
    expect(within(part('summary')).getByText('1000 B')).toBeTruthy();
    expect(screen.getByTestId('pack-total').textContent).toBe('Total: 6 KB');
  });

  it('cannot tick what the meeting does not have, and says why', async () => {
    renderMenu({ keyframeCount: 0, whiteboards: [], whiteboardsWritable: false });
    openMenu();
    choose('Meeting pack (PDF files)…');
    expect(checkbox('slides').checked).toBe(false);
    expect(checkbox('slides').disabled).toBe(true);
    expect(within(part('slides')).getByText('Nothing was shared on screen in this meeting.')).toBeTruthy();
    expect(within(part('whiteboards')).getByText(/transcript was deleted, and its whiteboards with it/)).toBeTruthy();
    expect(checkbox('summary').checked).toBe(true);
  });

  it('saves the chosen parts as one .zip, or as separate files', async () => {
    const saveFile = vi.fn();
    renderMenu({ saveFile });
    openMenu();
    choose('Meeting pack (PDF files)…');
    fireEvent.click(checkbox('slides'));
    const download = within(dialog()).getByRole('button', { name: 'Download' });
    await waitFor(() => expect(download.disabled).toBe(false));
    fireEvent.click(download);
    await waitFor(() => expect(saveFile).toHaveBeenCalledTimes(1));
    expect(saveFile.mock.calls[0][1]).toMatch(/^Meeting-pack-Weekly sync-.*\.zip$/);
    fireEvent.click(screen.getByLabelText('Separate files'));
    fireEvent.click(download);
    await waitFor(() => expect(saveFile).toHaveBeenCalledTimes(3), { timeout: 3000 });
    expect(saveFile.mock.calls.slice(1).map((call) => call[1].split('-')[0])).toEqual(['Summary', 'Whiteboards']);
  });

  it('says the files are a snapshot while the meeting is going on', () => {
    renderMenu({ item: { ...ITEM, recordingStatusLabel: IN_PROGRESS_STATUS } });
    openMenu();
    choose('Meeting pack (PDF files)…');
    expect(within(dialog()).getByText(/still going on: the files are a snapshot/)).toBeTruthy();
  });

  it('offers a part that could not be built again, and holds the download until then', async () => {
    const failing = builders();
    failing.slides.mockRejectedValueOnce(new Error('network'));
    vi.spyOn(console, 'error').mockImplementation(() => {});
    renderMenu({ packBuilders: failing });
    openMenu();
    choose('Meeting pack (PDF files)…');
    await waitFor(() => expect(within(part('slides')).getByText('This file could not be prepared.')).toBeTruthy());
    expect(within(dialog()).getByRole('button', { name: 'Download' }).disabled).toBe(true);
    fireEvent.click(within(part('slides')).getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(within(part('slides')).getByText('2 KB')).toBeTruthy());
    expect(failing.slides).toHaveBeenCalledTimes(2);
  });
});

describe('a part found empty, and a part that changes', () => {
  it('leaves out, with the reason, slides found to be all camera frames, and does not hold the download', async () => {
    const cameraOnly = builders();
    cameraOnly.slides.mockRejectedValueOnce(new PartUnavailable(NO_DECK_FRAMES));
    renderMenu({ packBuilders: cameraOnly });
    openMenu();
    choose('Meeting pack (PDF files)…');
    await waitFor(() => expect(within(part('slides')).getByText(NO_DECK_FRAMES)).toBeTruthy());
    expect(checkbox('slides').checked).toBe(false);
    expect(checkbox('slides').disabled).toBe(true);
    const download = within(dialog()).getByRole('button', { name: 'Download' });
    await waitFor(() => expect(download.disabled).toBe(false));
    expect(within(dialog()).queryByText(/or try again/)).toBeNull();
  });

  it('builds the whiteboards again when one changes while the dialog is open', async () => {
    const live = builders();
    const { rerender } = renderMenu({ packBuilders: live });
    openMenu();
    choose('Meeting pack (PDF files)…');
    await waitFor(() => expect(within(part('whiteboards')).getByText('3 KB')).toBeTruthy());
    expect(live.whiteboards).toHaveBeenCalledTimes(1);
    rerender(
      <MeetingDownloadMenu
        item={ITEM}
        callTranscriptPerCallId={{}}
        keyframeCount={2}
        whiteboards={[{ ...BOARDS[0], Version: 2 }]}
        loadAttachments={vi.fn(async () => [])}
        packBuilders={live}
        saveFile={vi.fn()}
      />,
    );
    await waitFor(() => expect(live.whiteboards).toHaveBeenCalledTimes(2));
  });

  it('builds the summary again when a speaker is renamed while the dialog is open', async () => {
    const live = builders();
    const props = {
      item: ITEM,
      callTranscriptPerCallId: {},
      keyframeCount: 2,
      whiteboards: BOARDS,
      loadAttachments: vi.fn(async () => []),
      packBuilders: live,
      saveFile: vi.fn(),
    };
    // eslint-disable-next-line react/jsx-props-no-spreading -- the same menu, rendered again with a new name
    const { rerender } = render(<MeetingDownloadMenu {...props} speakers={[{ key: 's1', label: 'Speaker 1' }]} />);
    openMenu();
    choose('Meeting pack (PDF files)…');
    await waitFor(() => expect(within(part('summary')).getByText('1000 B')).toBeTruthy());
    expect(live.summary).toHaveBeenCalledTimes(1);
    // eslint-disable-next-line react/jsx-props-no-spreading -- as above
    rerender(<MeetingDownloadMenu {...props} speakers={[{ key: 's1', label: 'Ana Lima' }]} />);
    await waitFor(() => expect(live.summary).toHaveBeenCalledTimes(2));
    expect(live.summary.mock.calls[1][0].participants).toEqual(['Ana Lima']);
  });
});

describe('Whiteboards (PDF)', () => {
  it('saves the whiteboards PDF, built in one step', async () => {
    const saveFile = vi.fn();
    renderMenu({ saveFile });
    openMenu();
    choose('Whiteboards (PDF)');
    await waitFor(() => expect(saveFile).toHaveBeenCalledTimes(1));
    expect(saveFile.mock.calls[0][1]).toBe('Whiteboards-Weekly sync-2026-11-03-14-05-09-123.pdf');
  });

  it('is disabled, with the reason, for a meeting without whiteboards', () => {
    renderMenu({ whiteboards: [] });
    openMenu();
    expect(screen.getByRole('menuitem', { name: /Whiteboards \(PDF\)/ }).getAttribute('aria-disabled')).toBe('true');
  });
});

describe('Email participants', () => {
  const openEmail = (props) => {
    renderMenu(props);
    openMenu();
    expandGroup('Summary');
    choose('Summary: Email participants…');
  };

  it("lists the meeting's participants and ticks every file to attach", async () => {
    openEmail();
    expect(within(dialog()).getByText('Ana Lima')).toBeTruthy();
    expect(within(dialog()).getByText('bo@example.org')).toBeTruthy();
    ['summary', 'slides', 'whiteboards'].forEach((id) => expect(checkbox(id).checked).toBe(true));
    await waitFor(() =>
      expect(screen.getByTestId('pack-total').textContent).toMatch(/^Total: 6 KB \(about 8 KB as an email\)$/),
    );
    expect(within(dialog()).queryByText('The email may be too large to send')).toBeNull();
  });

  it('warns when the email would be too large, and the warning goes once the slides are unticked', async () => {
    openEmail({ packBuilders: builders({ slides: 18 * MB }) });
    await waitFor(() => expect(within(dialog()).getByText('The email may be too large to send')).toBeTruthy());
    fireEvent.click(checkbox('slides'));
    await waitFor(() => expect(within(dialog()).queryByText('The email may be too large to send')).toBeNull());
  });

  it('saves an .eml draft addressed to the participants, with the chosen files attached', async () => {
    const saveFile = vi.fn();
    openEmail({ saveFile });
    fireEvent.click(checkbox('slides'));
    const create = within(dialog()).getByRole('button', { name: 'Create email draft (.eml)' });
    await waitFor(() => expect(create.getAttribute('aria-disabled') ?? (create.disabled ? 'true' : null)).toBeNull());
    fireEvent.click(create);
    await waitFor(() => expect(saveFile).toHaveBeenCalledTimes(1));
    const [blob, name] = saveFile.mock.calls[0];
    expect(name).toMatch(/^Email-Weekly sync-.*\.eml$/);
    expect(blob.type).toBe('message/rfc822');
    const message = await blob.text();
    expect(message).toContain('X-Unsent: 1');
    expect(message).toContain('To: "Ana Lima" <ana@example.com>, "Bo" <bo@example.org>');
    expect(message).toContain('Subject: Weekly sync summary');
    expect(message.match(/Content-Type: application\/pdf/g)).toHaveLength(2);
    expect(message).not.toContain('Slides-');
    expect(await screen.findByText(/Open it in your mail app, then send it as described/)).toBeTruthy();
    expect(within(dialog()).queryByText(/Outlook opens it as a draft, with the files attached/)).toBeNull();
  });

  it('says how each mail app opens the file, and promises a draft only for Outlook for Windows', () => {
    openEmail();
    const steps = within(screen.getByTestId('mail-app-steps'))
      .getAllByRole('listitem')
      .map((li) => li.textContent);
    expect(steps).toEqual([
      'Outlook for Windows opens it as a draft to edit and send.',
      'Apple Mail opens it as a message received: choose Message › Send Again (⇧⌘D) for a draft ' +
        'with the recipients and files.',
      'Outlook for Mac opens it as a message received: choose Forward, which keeps the files, ' +
        'then paste the recipients.',
    ]);
    expect(within(dialog()).getByText(/Nothing is sent from LMA/)).toBeTruthy();
  });

  it('copies the chosen recipients as a comma-separated list of addresses', async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    openEmail({ item: { ...ITEM, sharedWith: ['carl@example.com'] } });
    fireEvent.click(within(dialog()).getByLabelText('carl@example.com'));
    fireEvent.click(within(dialog()).getAllByRole('button', { name: /Remove/ })[0]);
    fireEvent.click(within(dialog()).getByRole('button', { name: 'Copy recipients' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('bo@example.org, carl@example.com'));
    expect(await within(dialog()).findByText('Recipients copied')).toBeTruthy();
  });

  it('offers no recipients to copy when there are none', () => {
    openEmail({ item: { ...ITEM, participants: [] } });
    expect(within(dialog()).queryByRole('button', { name: 'Copy recipients' })).toBeNull();
    expect(screen.queryByTestId('copy-recipients')).toBeNull();
  });

  it('leaves out a recipient taken off the list', async () => {
    const saveFile = vi.fn();
    openEmail({ saveFile });
    fireEvent.click(within(dialog()).getAllByRole('button', { name: /Remove/ })[0]);
    expect(within(dialog()).queryByText('Ana Lima')).toBeNull();
    await waitFor(() => expect(within(part('whiteboards')).getByText('3 KB')).toBeTruthy());
    fireEvent.click(within(dialog()).getByRole('button', { name: 'Create email draft (.eml)' }));
    await waitFor(() => expect(saveFile).toHaveBeenCalledTimes(1));
    expect(await saveFile.mock.calls[0][0].text()).toContain('To: "Bo" <bo@example.org>\r\n');
  });

  it('offers the users it is shared with who are not participants, unticked, and adds those ticked', async () => {
    const saveFile = vi.fn();
    openEmail({
      saveFile,
      item: { ...ITEM, sharedWith: ['carl@example.com', 'ANA@example.com', 'not-an-address', 'carl@example.com'] },
    });
    const shared = within(dialog()).getByLabelText('carl@example.com');
    expect(shared.checked).toBe(false);
    // Ana is a participant already; the entry that is not an address is left out.
    expect(within(dialog()).getAllByText(/^ana@example.com$/i)).toHaveLength(1);
    expect(within(dialog()).queryByText('not-an-address')).toBeNull();
    await waitFor(() => expect(within(part('whiteboards')).getByText('3 KB')).toBeTruthy());
    fireEvent.click(within(dialog()).getByRole('button', { name: 'Create email draft (.eml)' }));
    await waitFor(() => expect(saveFile).toHaveBeenCalledTimes(1));
    expect(await saveFile.mock.calls[0][0].text()).toContain(
      'To: "Ana Lima" <ana@example.com>, "Bo" <bo@example.org>\r\n',
    );
    fireEvent.click(shared);
    fireEvent.click(within(dialog()).getByRole('button', { name: 'Create email draft (.eml)' }));
    await waitFor(() => expect(saveFile).toHaveBeenCalledTimes(2));
    expect(await saveFile.mock.calls[1][0].text()).toContain('<bo@example.org>, carl@example.com');
  });

  it('holds the draft, and says why, with no file ticked and no summary to send', async () => {
    const saveFile = vi.fn();
    // A stored summary with no section in it: the draft's text would say only "Not available".
    openEmail({ item: { ...ITEM, callSummaryText: '{}' }, saveFile });
    const create = within(dialog()).getByRole('button', { name: 'Create email draft (.eml)' });
    // Nor is there a summary for a message the mail app opens.
    expect(within(dialog()).getByRole('button', { name: 'Open in mail app (no attachments)' }).disabled).toBe(true);
    expect(screen.queryByTestId('nothing-to-send')).toBeNull();
    fireEvent.click(checkbox('summary'));
    fireEvent.click(checkbox('slides'));
    fireEvent.click(checkbox('whiteboards'));
    expect(screen.getByTestId('nothing-to-send').textContent).toBe(NOTHING_TO_SEND);
    // A disabledReason keeps the button focusable, so it is aria-disabled.
    expect(create.getAttribute('aria-disabled')).toBe('true');
    fireEvent.click(create);
    expect(saveFile).not.toHaveBeenCalled();
    fireEvent.click(checkbox('whiteboards'));
    expect(screen.queryByTestId('nothing-to-send')).toBeNull();
    await waitFor(() => expect(create.getAttribute('aria-disabled') ?? (create.disabled ? 'true' : null)).toBeNull());
  });

  it('offers a draft with no file ticked when the summary is its text', async () => {
    openEmail();
    ['summary', 'slides', 'whiteboards'].forEach((id) => fireEvent.click(checkbox(id)));
    expect(screen.queryByTestId('nothing-to-send')).toBeNull();
    const create = within(dialog()).getByRole('button', { name: 'Create email draft (.eml)' });
    expect(create.getAttribute('aria-disabled') ?? (create.disabled ? 'true' : null)).toBeNull();
  });

  it('says so when no participant has an address', () => {
    openEmail({ item: { ...ITEM, participants: [{ name: 'No address', email: '' }] } });
    expect(within(dialog()).getByText(/no recipients/)).toBeTruthy();
  });

  it('opens the mail app with the summary and no attachments, and offers the files to attach by hand', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);
    const saveFile = vi.fn();
    openEmail({ saveFile });
    fireEvent.click(within(dialog()).getByRole('button', { name: 'Open in mail app (no attachments)' }));
    expect(open.mock.calls[0][0]).toMatch(
      /^mailto:ana@example.com,bo@example.org\?subject=Weekly%20sync%20summary&body=/,
    );
    expect(within(dialog()).getByText(/cannot carry attachments/)).toBeTruthy();
    await waitFor(() => expect(within(part('whiteboards')).getByText('3 KB')).toBeTruthy());
    fireEvent.click(within(dialog()).getByRole('button', { name: 'Download the files' }));
    await waitFor(() => expect(saveFile).toHaveBeenCalledTimes(3), { timeout: 3000 });
  });
});
