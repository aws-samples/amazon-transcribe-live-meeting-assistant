/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The share dialog saves on condition of the sharing list it read: it sends
 * each meeting's list as ExpectedSharedWith, and when shareMeetings answers
 * that the list changed meanwhile it says so and shows the list as it is now.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const api = vi.hoisted(() => ({ calls: [], answer: null }));

vi.mock('../../api/client-shim', () => ({
  generateClient: () => ({
    graphql: (options) => {
      api.calls.push(options);
      return api.answer(options);
    },
  }),
}));

// eslint-disable-next-line import/first
import {
  callsWithKeys,
  shareModal,
  SHARE_ACCESS_TEXT,
  SHARING_LIST_CHANGED_MESSAGE,
  sharingListChangedMessage,
} from './meeting-controls';

const CALL = {
  CallId: 'm1',
  ListPK: 'cls#2026-11-24#s#04',
  ListSK: 'ts#2026-11-24T17:05:00.000Z#id#m1',
  CreatedAt: '2026-11-24T17:05:00.000Z',
};

const Harness = (props) => shareModal(props);

// What the Amplify client rejects with when the response carries GraphQL errors.
const graphqlError = (error) => Object.assign(new Error(error.message), { errors: [error] });

const renderDialog = (getCallDetailsFromCallIds, extra = {}) =>
  render(
    <MemoryRouter>
      <Harness
        calls={[CALL]}
        selectedItems={[{ callId: 'm1' }]}
        getCallDetailsFromCallIds={getCallDetailsFromCallIds}
        // eslint-disable-next-line react/jsx-props-no-spreading
        {...extra}
      />
    </MemoryRouter>,
  );

const addAndSubmit = async (address) => {
  fireEvent.click(screen.getByRole('button', { name: 'Share' }));
  await screen.findByText('ana@example.com');
  const input = screen.getByPlaceholderText('Enter email addresses');
  fireEvent.change(input, { target: { value: address } });
  fireEvent.click(screen.getByRole('button', { name: 'Add' }));
  await screen.findByText(address);
  fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
};

beforeEach(() => {
  api.calls = [];
});

describe('adding users in the share dialog', () => {
  it('stops the form submission, so adding an address does not reload the page', async () => {
    const details = vi.fn().mockResolvedValue([{ CallId: 'm1', SharedWith: '[ana@example.com]' }]);
    renderDialog(details);
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));
    await screen.findByText('ana@example.com');
    fireEvent.change(screen.getByPlaceholderText('Enter email addresses'), { target: { value: 'ben@example.com' } });
    const form = screen.getByPlaceholderText('Enter email addresses').closest('form');
    const submitted = fireEvent.submit(form);
    // fireEvent returns false when a handler called preventDefault.
    expect(submitted).toBe(false);
    expect(await screen.findByText('ben@example.com')).toBeTruthy();
  });
});

describe('adding users while the dialog reads the current list', () => {
  it('keeps Submit available for addresses added before the list has been read', async () => {
    let finish;
    const details = vi.fn(
      () =>
        new Promise((resolve) => {
          finish = () => resolve([{ CallId: 'm1', SharedWith: '[ana@example.com]' }]);
        }),
    );
    renderDialog(details);
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));
    fireEvent.change(screen.getByPlaceholderText('Enter email addresses'), { target: { value: 'ben@example.com' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add' }));
    await screen.findByText('ben@example.com');
    finish();
    await screen.findByText('ana@example.com');
    expect(screen.getByRole('button', { name: 'Submit' }).disabled).toBe(false);
  });
});

describe('the share dialog saves on condition of the list it read', () => {
  it('sends each meeting the list it read as ExpectedSharedWith', async () => {
    api.answer = () => Promise.resolve({ data: { shareMeetings: { Result: 'Meetings shared successfully' } } });
    const details = vi.fn().mockResolvedValue([{ CallId: 'm1', SharedWith: '[ana@example.com]' }]);
    renderDialog(details);
    await addAndSubmit('ben@example.com');
    await screen.findByText('Meetings shared successfully');
    const { input } = api.calls[0].variables;
    expect(input.MeetingRecipients).toBe('ana@example.com,ben@example.com');
    expect(input.Calls).toEqual([
      { CallId: 'm1', ListPK: CALL.ListPK, ListSK: CALL.ListSK, ExpectedSharedWith: ['ana@example.com'] },
    ]);
  });

  it('says the list changed, and shows the current list, when shareMeetings refuses', async () => {
    api.answer = () =>
      Promise.reject(
        graphqlError({
          errorType: 'SharingListChanged',
          message: 'The sharing list changed; reopen to see the current list',
        }),
      );
    const details = vi
      .fn()
      .mockResolvedValueOnce([{ CallId: 'm1', SharedWith: '[ana@example.com]' }])
      .mockResolvedValue([{ CallId: 'm1', SharedWith: '[ana@example.com, carl@example.com]' }]);
    renderDialog(details);
    await addAndSubmit('ben@example.com');

    await screen.findByText(SHARING_LIST_CHANGED_MESSAGE);
    // Read again: the share made meanwhile is shown, and the user being added is kept.
    await screen.findByText('carl@example.com');
    expect(details).toHaveBeenCalledTimes(2);
    expect(screen.getByText('ben@example.com')).toBeTruthy();
    expect(screen.queryByText('Meetings shared successfully')).toBeNull();
    // Submitting again sends the list read the second time.
    await waitFor(() => expect(screen.getByRole('button', { name: 'Submit' }).disabled).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    await waitFor(() => expect(api.calls).toHaveLength(2));
    expect(api.calls[1].variables.input.Calls[0].ExpectedSharedWith).toEqual(['ana@example.com', 'carl@example.com']);
  });

  it('shows any other failure instead of leaving the dialog waiting', async () => {
    api.answer = () => Promise.reject(graphqlError({ message: 'Request failed' }));
    const details = vi.fn().mockResolvedValue([{ CallId: 'm1', SharedWith: '[ana@example.com]' }]);
    renderDialog(details);
    await addAndSubmit('ben@example.com');
    await screen.findByText('Request failed');
    expect(screen.queryByText(SHARING_LIST_CHANGED_MESSAGE)).toBeNull();
  });
});

describe('the message for a changed sharing list', () => {
  it('says nothing was saved, or how many meetings were shared before the change was found', () => {
    const changed = (message) => ({ errors: [{ errorType: 'SharingListChanged', message }] });
    const base = 'The sharing list changed; reopen to see the current list';
    expect(sharingListChangedMessage(changed(base))).toBe(SHARING_LIST_CHANGED_MESSAGE);
    expect(sharingListChangedMessage(changed(`${base} (50 of 60 meetings were shared before it)`))).toContain(
      '50 of the 60 meetings were shared and the rest were not',
    );
  });
});

describe('typing addresses in the share dialog', () => {
  const field = () => screen.getByRole('textbox', { name: 'Email addresses to share with' });
  const open = async (extra) => {
    api.answer = () => Promise.resolve({ data: { shareMeetings: { Result: 'Meetings shared successfully' } } });
    const details = vi.fn().mockResolvedValue([{ CallId: 'm1', SharedWith: '[ana@example.com]' }]);
    renderDialog(details, extra);
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));
    await screen.findByText('ana@example.com');
  };

  it('says what the users it is shared with can do', async () => {
    await open();
    expect(screen.getByText(SHARE_ACCESS_TEXT)).toBeTruthy();
  });

  it('adds the addresses typed on Enter, once each', async () => {
    await open();
    fireEvent.change(field(), { target: { value: 'ben@example.com, carl@example.com ben@example.com' } });
    fireEvent.keyDown(field(), { key: 'Enter', keyCode: 13 });
    expect(await screen.findByText('ben@example.com')).toBeTruthy();
    expect(screen.getAllByText('carl@example.com')).toHaveLength(1);
    expect(field().value).toBe('');
    expect(api.calls).toHaveLength(0);
  });

  it('shares with an address still typed in the field on Submit', async () => {
    await open();
    fireEvent.change(field(), { target: { value: 'ben@example.com' } });
    fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    await waitFor(() => expect(api.calls).toHaveLength(1));
    expect(api.calls[0].variables.input.MeetingRecipients).toBe('ana@example.com,ben@example.com');
  });

  it('shares a meeting shared with nobody yet with an address only typed in the field', async () => {
    api.answer = () => Promise.resolve({ data: { shareMeetings: { Result: 'Meetings shared successfully' } } });
    renderDialog(vi.fn().mockResolvedValue([{ CallId: 'm1', SharedWith: '' }]));
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));
    await screen.findByText('None');
    fireEvent.change(field(), { target: { value: 'ben@example.com' } });
    const submit = screen.getByRole('button', { name: 'Submit' });
    expect(submit.disabled).toBe(false);
    fireEvent.click(submit);
    await waitFor(() => expect(api.calls).toHaveLength(1));
    expect(api.calls[0].variables.input.MeetingRecipients).toBe('ben@example.com');
  });

  it('names an address that is not one and shares nothing, keeping it in the field to correct', async () => {
    await open();
    fireEvent.change(field(), { target: { value: 'ben@example.com, carl.example.com' } });
    fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    expect(await screen.findByText(/^Not an email address: carl\.example\.com\./)).toBeTruthy();
    expect(api.calls).toHaveLength(0);
    fireEvent.click(screen.getByRole('button', { name: 'Add' }));
    expect(await screen.findByText('ben@example.com')).toBeTruthy();
    expect(field().value).toBe('carl.example.com');
  });

  it('closes on success and tells the page what the share did, where the page says it', async () => {
    const onShared = vi.fn();
    await open({ onShared });
    fireEvent.change(field(), { target: { value: 'ben@example.com' } });
    fireEvent.click(screen.getByRole('button', { name: 'Submit' }));
    await waitFor(() => expect(onShared).toHaveBeenCalledWith('Meetings shared successfully'));
    // Cloudscape keeps a closed modal in the page, marked hidden.
    await waitFor(() =>
      expect(screen.getByText(SHARE_ACCESS_TEXT).closest('[role="dialog"]').className).toMatch(/awsui_hidden/),
    );
  });
});

describe('sharing a meeting the meeting list does not hold', () => {
  it('reads the meeting and names its list entry from its CreatedAt', async () => {
    api.answer = () => Promise.resolve({ data: { shareMeetings: { Result: 'Meetings shared successfully' } } });
    // getCall's copy: the meeting record, which carries no ListPK/ListSK.
    const details = vi
      .fn()
      .mockResolvedValue([{ CallId: 'm1', CreatedAt: '2026-11-30T21:12:34.567Z', SharedWith: '[ana@example.com]' }]);
    renderDialog(details, { calls: [] });
    await addAndSubmit('ben@example.com');
    await screen.findByText('Meetings shared successfully');
    expect(api.calls[0].variables.input.Calls).toEqual([
      {
        CallId: 'm1',
        ListPK: 'cls#2026-11-30#s#05',
        ListSK: 'ts#2026-11-30T21:12:34.567Z#id#m1',
        ExpectedSharedWith: ['ana@example.com'],
      },
    ]);
  });
});

describe('callsWithKeys', () => {
  it("takes the list's keys for a meeting it holds, without reading the meeting", async () => {
    const read = vi.fn();
    const keys = await callsWithKeys({
      calls: [CALL],
      selectedItems: [{ callId: 'm1' }],
      getCallDetailsFromCallIds: read,
    });
    expect(keys).toEqual([{ CallId: 'm1', ListPK: CALL.ListPK, ListSK: CALL.ListSK }]);
    expect(read).not.toHaveBeenCalled();
  });

  it('says the meeting could not be read when getCall returns nothing for it', async () => {
    await expect(
      callsWithKeys({ calls: [], selectedItems: [{ callId: 'm2' }], getCallDetailsFromCallIds: async () => [] }),
    ).rejects.toThrow('The meeting m2 could not be read');
  });
});
