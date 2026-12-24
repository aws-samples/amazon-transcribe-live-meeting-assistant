/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The portal's consent flow.
 *
 * These are not ordinary UI tests. Each one pins a claim the stored consent
 * record attests to -- that the person read the terms, that they took an
 * explicit affirmative action, and that no audio was captured before they did.
 * If the page stops behaving this way, the record stops meaning what it says.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/react';

/* eslint-disable react/prop-types */

const { graphql } = vi.hoisted(() => ({ graphql: vi.fn() }));

vi.mock('../../api/client-shim', () => ({ generateClient: () => ({ graphql }) }));
vi.mock('aws-amplify/utils', () => ({
  ConsoleLogger: class {
    /* eslint-disable class-methods-use-this */
    debug() {}

    info() {}

    warn() {}

    error() {}
    /* eslint-enable class-methods-use-this */
  },
}));

// eslint-disable-next-line import/first
import VoiceEnrollmentPage from './VoiceEnrollmentPage';
// eslint-disable-next-line import/first
import { FakeMediaRecorder, audioContextStub } from './recording-stubs';

const TERMS = [
  'You are being asked to let this deployment recognise your voice.',
  'What is stored. A voiceprint: a set of numbers derived from your voice.',
  'Withdrawing. You can withdraw at any time, from this page.',
].join('\n\n');

const getUserMedia = vi.fn();

/** How long each stubbed recording decodes to. Reset per test. */
let clipSeconds = 4;

const state = (overrides = {}) => ({
  Success: true,
  Status: 'none',
  DisplayName: '',
  ConsentExpiresAt: '',
  NeedsReconsent: false,
  TermsVersion: '1',
  Terms: TERMS,
  ...overrides,
});

const respond = (payload) => ({ data: payload });

beforeEach(() => {
  vi.clearAllMocks();
  getUserMedia.mockResolvedValue({ getTracks: () => [{ stop: vi.fn() }] });
  Object.defineProperty(window.navigator, 'mediaDevices', {
    value: { getUserMedia },
    configurable: true,
  });
  window.MediaRecorder = FakeMediaRecorder;
  clipSeconds = 4;
  window.AudioContext = audioContextStub(() => clipSeconds);
});

const renderWith = (initial, ...rest) => {
  graphql.mockResolvedValueOnce(respond({ voiceEnrollmentTerms: initial }));
  rest.forEach((r) => graphql.mockResolvedValueOnce(r));
  render(<VoiceEnrollmentPage />);
};

describe('the page header', () => {
  it('marks the Enroll My Voice page Beta', async () => {
    renderWith(state());
    await waitFor(() => expect(screen.getByText('Your voice')).toBeTruthy());
    // Scoped to the page heading, so other text on the page reading "Beta" cannot match.
    expect(within(screen.getByRole('heading', { level: 1 })).getByText('Beta')).toBeTruthy();
  });

  it('says enrollment needs the on-demand speech engine', async () => {
    renderWith(state());
    await waitFor(() => expect(screen.getByText(/on-demand \(MicroVM\) speech engine/)).toBeTruthy());
  });
});

describe('when this deployment cannot compute a voiceprint', () => {
  const REASON =
    'Voice enrollment needs an ASR model bundle with a speaker model; the active bundle ' +
    'parakeet-tdt-v3-live-nemotron35-sortformer has none.';
  const unavailable = (overrides = {}) =>
    state({ EnrollmentAvailable: false, EnrollmentUnavailableReason: REASON, ...overrides });

  it('says why, before anything is recorded', async () => {
    renderWith(unavailable());
    await waitFor(() => expect(screen.getByText(REASON)).toBeTruthy());
    expect(screen.getByText('Voice enrollment is not available')).toBeTruthy();
  });

  it('does not let somebody record clips that would be refused', async () => {
    renderWith(unavailable({ Status: 'pending' }));
    await waitFor(() => expect(screen.getByText('Record a line')).toBeTruthy());
    const record = screen.getByText('Record a line').closest('button');
    expect(record.disabled).toBe(true);
    fireEvent.click(record);
    expect(getUserMedia).not.toHaveBeenCalled();
    expect(screen.getByText('Enroll my voice').closest('button').disabled).toBe(true);
    expect(screen.getByText(REASON)).toBeTruthy();
  });

  it('shows the terms but does not take a consent that could never be used', async () => {
    renderWith(unavailable());
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeTruthy());
    expect(screen.getByText(/recognise your voice/)).toBeTruthy();
    fireEvent.click(screen.getByRole('checkbox'));
    const agree = screen.getByText('I agree').closest('button');
    expect(agree.disabled).toBe(true);
    fireEvent.click(agree);
    // Only the initial load: no grantVoiceConsent call was made.
    expect(graphql).toHaveBeenCalledTimes(1);
  });

  it('still lets an enrolled person delete their voiceprint', async () => {
    renderWith(unavailable({ Status: 'active', DisplayName: 'Sarah Lee', ConsentExpiresAt: '2099-01-01T00:00:00Z' }));
    await waitFor(() => expect(screen.getByText('Delete my voiceprint')).toBeTruthy());
    expect(screen.getByText('Delete my voiceprint').closest('button').disabled).toBe(false);
  });

  it('offers recording as before when enrollment is available', async () => {
    renderWith(state({ Status: 'pending', EnrollmentAvailable: true, EnrollmentUnavailableReason: '' }));
    await waitFor(() => expect(screen.getByText('Record a line')).toBeTruthy());
    expect(screen.getByText('Record a line').closest('button').disabled).toBe(false);
    expect(screen.queryByText('Voice enrollment is not available')).toBeNull();
  });

  it('treats a backend that does not report availability as available', async () => {
    // A missing value fails open to the ordinary flow; the backend still
    // refuses with the reason, so the page need not guess.
    renderWith(state({ Status: 'pending' }));
    await waitFor(() => expect(screen.getByText('Record a line')).toBeTruthy());
    expect(screen.getByText('Record a line').closest('button').disabled).toBe(false);
  });
});

describe('before anybody has agreed', () => {
  it('shows the terms in full, as given', async () => {
    // Rendered as supplied rather than summarised: a summary is not what the
    // stored record attests to, and the hash is of the text the backend sent.
    renderWith(state());
    await waitFor(() => expect(screen.getByText(/recognise your voice/)).toBeTruthy());
    expect(screen.getByText(/A voiceprint: a set of numbers/)).toBeTruthy();
    expect(screen.getByText(/withdraw at any time/)).toBeTruthy();
  });

  it('starts with the agreement box unticked', async () => {
    // No pre-ticked box, and no consent implied by arriving on the page.
    renderWith(state());
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeTruthy());
    expect(screen.getByRole('checkbox').checked).toBe(false);
  });

  it('will not accept an agreement until the box is ticked', async () => {
    renderWith(state());
    await waitFor(() => expect(screen.getByText('I agree')).toBeTruthy());
    expect(screen.getByText('I agree').closest('button').disabled).toBe(true);
  });

  it('needs two separate acts: tick the box, then press the button', async () => {
    renderWith(state(), respond({ grantVoiceConsent: { Success: true, Status: 'pending' } }));
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeTruthy());

    fireEvent.click(screen.getByRole('checkbox'));
    // Ticking alone must not record anything.
    expect(graphql).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByText('I agree').closest('button'));
    await waitFor(() => expect(graphql).toHaveBeenCalledTimes(3));
  });

  it('offers no way to record audio', async () => {
    // The ordering is the point: consent is on record before any audio exists.
    renderWith(state());
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeTruthy());
    expect(screen.queryByText('Record a line')).toBeNull();
  });

  it('never touches the microphone', async () => {
    renderWith(state());
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeTruthy());
    fireEvent.click(screen.getByRole('checkbox'));
    expect(getUserMedia).not.toHaveBeenCalled();
  });

  it('offers declining as an ordinary outcome', async () => {
    renderWith(state());
    await waitFor(() => expect(screen.getByText('No thanks')).toBeTruthy());
  });
});

describe('after agreeing, before recording', () => {
  it('offers the recording step and a phonetically varied script', async () => {
    renderWith(state({ Status: 'pending' }));
    await waitFor(() => expect(screen.getByText('Record a line')).toBeTruthy());
    expect(screen.getByText(/quick brown fox/)).toBeTruthy();
    expect(screen.getByText(/Seventeen, forty-two/)).toBeTruthy();
  });

  it('will not enroll without enough speech', async () => {
    renderWith(state({ Status: 'pending' }));
    await waitFor(() => expect(screen.getByText('Enroll my voice')).toBeTruthy());
    expect(screen.getByText('Enroll my voice').closest('button').disabled).toBe(true);
  });

  it('says the recordings are not kept', async () => {
    // The terms promise it, so the page that takes them should repeat it.
    renderWith(state({ Status: 'pending' }));
    await waitFor(() => expect(screen.getByText(/are then discarded/)).toBeTruthy());
  });

  it('asks for the name to label transcripts with', async () => {
    renderWith(state({ Status: 'pending' }));
    await waitFor(() => expect(screen.getByPlaceholderText('e.g. Sarah Lee')).toBeTruthy());
  });
});

describe('once enrolled', () => {
  const enrolled = state({ Status: 'active', DisplayName: 'Sarah Lee', ConsentExpiresAt: '2027-10-18T00:00:00Z' });

  it('says who meetings will call them, and until when', async () => {
    renderWith(enrolled);
    await waitFor(() => expect(screen.getByText('Sarah Lee')).toBeTruthy());
    expect(screen.getByText(/2027-10-18/)).toBeTruthy();
  });

  it('offers withdrawal as plainly as it offered enrolling', async () => {
    // Withdrawal needs nobody's permission, so it is a button on this page and
    // not a request to somebody else.
    renderWith(enrolled);
    await waitFor(() => expect(screen.getByText('Delete my voiceprint')).toBeTruthy());
  });

  it('withdraws without asking anything further', async () => {
    renderWith(
      enrolled,
      respond({ revokeVoiceConsent: { Success: true, Status: 'revoked' } }),
      respond({ voiceEnrollmentTerms: state({ Status: 'revoked' }) }),
    );
    await waitFor(() => expect(screen.getByText('Delete my voiceprint')).toBeTruthy());
    fireEvent.click(screen.getByText('Delete my voiceprint').closest('button'));
    await waitFor(() => expect(screen.getByText(/has been deleted/)).toBeTruthy());
  });

  it('does not offer the terms again while consent stands', async () => {
    renderWith(enrolled);
    await waitFor(() => expect(screen.getByText('Sarah Lee')).toBeTruthy());
    expect(screen.queryByRole('checkbox')).toBeNull();
  });
});

describe('when the terms have changed', () => {
  const stale = state({ Status: 'active', DisplayName: 'Sarah Lee', NeedsReconsent: true });

  it('says so, and says the voiceprint is not being used', async () => {
    renderWith(stale);
    await waitFor(() => expect(screen.getByText('The terms have changed')).toBeTruthy());
    expect(screen.getByText(/not being used/)).toBeTruthy();
  });

  it('asks for a fresh agreement rather than assuming the old one', async () => {
    renderWith(stale);
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeTruthy());
    expect(screen.getByRole('checkbox').checked).toBe(false);
  });
});

describe('when something fails', () => {
  it('says so rather than failing silently', async () => {
    graphql.mockRejectedValueOnce(new Error('nope'));
    render(<VoiceEnrollmentPage />);
    await waitFor(() => expect(screen.getByText(/Could not load this page/)).toBeTruthy());
  });

  it('reports a refused consent without claiming success', async () => {
    renderWith(state(), respond({ grantVoiceConsent: { Success: false, Message: 'not permitted' } }));
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeTruthy());
    fireEvent.click(screen.getByRole('checkbox'));
    fireEvent.click(screen.getByText('I agree').closest('button'));
    await waitFor(() => expect(screen.getByText('not permitted')).toBeTruthy());
  });
});

describe('after withdrawing, or after a consent lapses', () => {
  // Both leave the record with status 'revoked': the row survives so the fact
  // of the consent is not lost when the voiceprint is destroyed. The terms
  // promise withdrawal is reversible, and the retention pass puts everybody
  // here eventually, so the way back has to be open.

  it('offers the terms again so somebody can enroll a second time', async () => {
    renderWith(state({ Status: 'revoked', DisplayName: 'Sarah Lee' }));
    await waitFor(() => expect(screen.getByText(/recognise your voice/)).toBeTruthy());
    expect(screen.getByRole('checkbox')).toBeTruthy();
    expect(screen.getByRole('button', { name: /I agree/ })).toBeTruthy();
  });

  it('says the voiceprint is gone, next to the terms it points at', async () => {
    renderWith(state({ Status: 'revoked' }));
    await waitFor(() => expect(screen.getByText(/voiceprint was deleted/)).toBeTruthy());
    // The notice says "by agreeing to the terms above", so they have to be there.
    expect(screen.getByText(/A voiceprint: a set of numbers/)).toBeTruthy();
  });

  it('does not offer the recorder before consent is given again', async () => {
    // Recording is gated on a standing consent, not on having had one once.
    renderWith(state({ Status: 'revoked' }));
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeTruthy());
    expect(screen.queryByText(/Read each line aloud/)).toBeNull();
  });

  it('agreeing again moves on to recording', async () => {
    renderWith(
      state({ Status: 'revoked' }),
      respond({ grantVoiceConsent: { Success: true, Status: 'pending' } }),
      respond({ voiceEnrollmentTerms: state({ Status: 'pending' }) }),
    );
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeTruthy());
    fireEvent.click(screen.getByRole('checkbox'));
    fireEvent.click(screen.getByRole('button', { name: /I agree/ }));
    await waitFor(() => expect(screen.getByText(/Read each line aloud/)).toBeTruthy());
  });
});

describe('an active enrollment', () => {
  it('does not show the terms again', async () => {
    // Somebody who has already agreed and recorded should see their record,
    // not be asked to agree a second time.
    renderWith(state({ Status: 'active', DisplayName: 'Sarah Lee' }));
    await waitFor(() => expect(screen.queryByRole('checkbox')).toBeNull());
    expect(screen.queryByText(/Read each line aloud/)).toBeNull();
  });
});

describe('having enough speech to enroll', () => {
  // The backend refuses under MIN_SECONDS, so somebody who has read every line
  // and is still short has done what was asked and is being told it is not
  // enough. Reading pace varies more than any fixed script can allow for.

  it('gives the reader more lines than the minimum strictly needs', async () => {
    // Four lines at a brisk pace measured 18.7s against a 20s minimum, which
    // left a fast reader with every line ticked and nothing left to read.
    renderWith(state({ Status: 'pending' }));
    await waitFor(() => expect(screen.getByText(/Read each line aloud/)).toBeTruthy());
    const lines = screen.getAllByRole('listitem');
    expect(lines.length).toBeGreaterThan(4);
  });

  it('does not nag about the script before anything is recorded', async () => {
    renderWith(state({ Status: 'pending' }));
    await waitFor(() => expect(screen.getByText(/Read each line aloud/)).toBeTruthy());
    expect(screen.queryByText(/That is every line/)).toBeNull();
  });
});

describe('when the terms cannot be shown', () => {
  // A consent recorded against terms the person was never shown is the one
  // outcome this page exists to prevent, so a response that resolves without
  // them must not produce an actionable consent form. Two reachable cases:
  // the backend's generic failure reply carries a Message and no Terms, and on
  // a deployment with enrollment off the field resolves to null because the
  // schema advertises it while the resolver does not exist.

  it('offers no consent when the backend replies without terms', async () => {
    renderWith({ Success: false, Message: 'could not complete that just now' });
    await waitFor(() => expect(screen.getByText(/could not complete/)).toBeTruthy());
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(screen.queryByRole('button', { name: /I agree/ })).toBeNull();
  });

  it('offers no consent when the field resolves to null', async () => {
    renderWith(null);
    await waitFor(() => expect(screen.getByText(/Could not load the consent terms/)).toBeTruthy());
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(screen.queryByRole('button', { name: /I agree/ })).toBeNull();
  });

  it('offers no consent when the terms come back empty', async () => {
    renderWith(state({ Terms: '' }));
    await waitFor(() => expect(screen.getByText(/Could not load the consent terms/)).toBeTruthy());
    expect(screen.queryByRole('checkbox')).toBeNull();
  });

  it('still shows the terms normally when they are present', async () => {
    // The guard must not swallow the ordinary case.
    renderWith(state());
    await waitFor(() => expect(screen.getByRole('checkbox')).toBeTruthy());
    expect(screen.queryByText(/Could not load the consent terms/)).toBeNull();
  });
});

describe('bounds on what can be recorded', () => {
  // Mirrored from the backend so somebody is stopped before uploading rather
  // than refused after waiting for it. The clips go in one mutation.

  it('stops offering to record once the maximum is reached', async () => {
    renderWith(state({ Status: 'pending' }));
    await waitFor(() => expect(screen.getByText(/Read each line aloud/)).toBeTruthy());
    const record = () => screen.getByRole('button', { name: /Record a line/ });
    expect(record().getAttribute('disabled')).toBeNull();

    // Eight very short clips: the maximum number of recordings, and still well
    // under the minimum seconds -- which is the only state the warning is for.
    clipSeconds = 1;
    for (let i = 0; i < 8; i += 1) {
      fireEvent.click(record());
      // eslint-disable-next-line no-await-in-loop
      await waitFor(() => expect(screen.getByRole('button', { name: /Stop/ })).toBeTruthy());
      fireEvent.click(screen.getByRole('button', { name: /Stop/ }));
      // eslint-disable-next-line no-await-in-loop
      await waitFor(() => expect(screen.getByRole('button', { name: /Record a line/ })).toBeTruthy());
    }
    expect(record().getAttribute('disabled')).not.toBeNull();
    expect(screen.getByText(/as many recordings as can be sent at once/)).toBeTruthy();
  });

  it('releases the microphone when the page goes away mid-recording', async () => {
    // A page about consent must not keep a microphone open behind itself.
    const stop = vi.fn();
    getUserMedia.mockResolvedValue({ getTracks: () => [{ stop }] });
    renderWith(state({ Status: 'pending' }));
    await waitFor(() => expect(screen.getByText(/Read each line aloud/)).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: /Record a line/ }));
    await waitFor(() => expect(screen.getByRole('button', { name: /Stop/ })).toBeTruthy());
    cleanup();
    expect(stop).toHaveBeenCalled();
  });
});

describe('why somebody is being asked to consent again', () => {
  // Two different situations raise NeedsReconsent, and they need different
  // words: telling somebody their terms changed when their consent simply ran
  // out is telling them something untrue about why they are back here.

  it('says the consent expired when the expiry has passed', async () => {
    renderWith(
      state({
        Status: 'active',
        NeedsReconsent: true,
        ConsentExpiresAt: '2000-01-01T00:00:00Z',
        DisplayName: 'Sarah Lee',
      }),
    );
    await waitFor(() => expect(screen.getByText(/Your consent has expired/)).toBeTruthy());
    expect(screen.getByText(/run out/)).toBeTruthy();
    expect(screen.queryByText(/The terms have changed/)).toBeNull();
    // And the way forward is on the page.
    expect(screen.getByRole('checkbox')).toBeTruthy();
  });

  it('says the terms changed when the consent is still in date', async () => {
    renderWith(
      state({
        Status: 'active',
        NeedsReconsent: true,
        ConsentExpiresAt: '2099-01-01T00:00:00Z',
        DisplayName: 'Sarah Lee',
      }),
    );
    await waitFor(() => expect(screen.getByText(/The terms have changed/)).toBeTruthy());
    expect(screen.queryByText(/Your consent has expired/)).toBeNull();
  });

  it('says the terms changed for a pending record, which has no expiry', async () => {
    // Nothing is stored yet, so nothing can have expired.
    renderWith(state({ Status: 'pending', NeedsReconsent: true, ConsentExpiresAt: '' }));
    await waitFor(() => expect(screen.getByText(/The terms have changed/)).toBeTruthy());
    expect(screen.queryByText(/Your consent has expired/)).toBeNull();
  });
});
