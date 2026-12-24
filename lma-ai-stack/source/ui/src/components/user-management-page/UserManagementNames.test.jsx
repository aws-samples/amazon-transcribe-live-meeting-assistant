/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The names a user goes by in meetings, on User Management: set when the user
 * is created, shown in the list with the ones not yet confirmed, changed for
 * one selected user, and confirmed as they are. createUser is sent the names
 * only when some are typed.
 */
import React from 'react';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import UserManagementPage from './UserManagementPage';

const { graphqlMock } = vi.hoisted(() => ({ graphqlMock: vi.fn() }));
vi.mock('../../api/client-shim', () => ({ generateClient: () => ({ graphql: graphqlMock }) }));

const USERS = [
  {
    username: 'ana@example.com',
    email: 'ana@example.com',
    role: 'Participant',
    status: 'CONFIRMED',
    enabled: true,
    createdAt: '2026-11-02T03:04:05.000Z',
    accountName: null,
    displayName: 'Ana Silva',
    shortNames: ['Ana'],
    unconfirmedNames: ['Ana Silva', 'Ana'],
  },
  {
    username: 'bo@example.com',
    email: 'bo@example.com',
    role: 'User',
    status: 'CONFIRMED',
    enabled: true,
    createdAt: '2026-11-01T03:04:05.000Z',
    accountName: 'Bo Chen',
    displayName: null,
    shortNames: [],
    unconfirmedNames: [],
  },
];

const calls = (name) => graphqlMock.mock.calls.map(([c]) => c).filter((c) => c.query.includes(name));

beforeEach(() => {
  graphqlMock.mockReset();
  graphqlMock.mockImplementation(({ query }) => {
    if (query.includes('query ListUsers')) {
      return Promise.resolve({ data: { listUsers: { users: USERS, lastSignInAvailable: true } } });
    }
    if (query.includes('query ListInvitableVirtualParticipants')) {
      return Promise.resolve({ data: { listVirtualParticipants: [] } });
    }
    if (query.includes('query ListInvitableCalls')) {
      return Promise.resolve({ data: { listCallsDateRange: { Calls: [] } } });
    }
    return Promise.resolve({ data: {} });
  });
});

describe('User Management: names in meetings', () => {
  it('shows each user’s display name and short names, or the account’s own name', async () => {
    render(<UserManagementPage />);
    expect(await screen.findByText('Ana Silva (Ana)')).toBeTruthy();
    expect(screen.getByText('Bo Chen')).toBeTruthy();
    expect(screen.getByText('Names in meetings')).toBeTruthy();
  });

  it('sends the names typed in Create user with the new user', async () => {
    render(<UserManagementPage />);
    fireEvent.click(await screen.findByText('Create user', { selector: 'button *' }));
    const dialog = await screen.findByRole('dialog', { name: 'Create user' });
    fireEvent.change(within(dialog).getByPlaceholderText('user@example.com'), { target: { value: 'cy@example.com' } });
    fireEvent.change(within(dialog).getByLabelText('Display name in meetings'), { target: { value: ' Cy  Diaz ' } });
    fireEvent.change(within(dialog).getByLabelText('Short names'), { target: { value: 'Cy, cy' } });
    fireEvent.click(within(dialog).getByText('Create', { selector: 'button *' }));
    await waitFor(() => expect(calls('mutation CreateUser')).toHaveLength(1));
    expect(calls('mutation CreateUser')[0].variables).toEqual({
      input: { email: 'cy@example.com', role: 'User', displayName: 'Cy Diaz', shortNames: ['Cy'] },
    });
  });

  it('refuses names the server would refuse before anything is sent', async () => {
    render(<UserManagementPage />);
    fireEvent.click(await screen.findByText('Create user', { selector: 'button *' }));
    const dialog = await screen.findByRole('dialog', { name: 'Create user' });
    fireEvent.change(within(dialog).getByPlaceholderText('user@example.com'), { target: { value: 'cy@example.com' } });
    fireEvent.change(within(dialog).getByLabelText('Short names'), { target: { value: 'a, b, c, d, e, f' } });
    fireEvent.click(within(dialog).getByText('Create', { selector: 'button *' }));
    expect((await within(dialog).findAllByText('At most 5 short names.')).length).toBeGreaterThan(0);
    expect(calls('mutation CreateUser')).toHaveLength(0);
  });

  it('changes the names of the one user selected', async () => {
    render(<UserManagementPage />);
    const row = (await screen.findByText('Ana Silva (Ana)')).closest('tr');
    fireEvent.click(within(row).getByRole('checkbox'));
    fireEvent.click(screen.getByText('Edit names', { selector: 'button *' }));
    const dialog = await screen.findByRole('dialog', { name: 'Edit names in meetings' });
    const display = within(dialog).getByLabelText('Display name in meetings');
    expect(display.value).toBe('Ana Silva');
    fireEvent.change(display, { target: { value: 'Ana Souza' } });
    fireEvent.click(within(dialog).getByText('Save', { selector: 'button *' }));
    await waitFor(() => expect(calls('mutation SetUserAccountNames')).toHaveLength(1));
    expect(calls('mutation SetUserAccountNames')[0].variables).toEqual({
      input: {
        username: 'ana@example.com',
        displayName: 'Ana Souza',
        shortNames: ['Ana'],
        phoneNumbers: [],
        accountName: null,
      },
    });
  });

  it('shows and saves the phone numbers of the one user selected', async () => {
    const withNumber = [{ ...USERS[0], phoneNumbers: ['12025550123'], unconfirmedPhoneNumbers: ['12025550123'] }];
    graphqlMock.mockImplementation(({ query }) => {
      if (query.includes('query ListUsers')) {
        return Promise.resolve({ data: { listUsers: { users: withNumber, lastSignInAvailable: true } } });
      }
      return Promise.resolve({ data: {} });
    });
    render(<UserManagementPage />);
    expect(await screen.findByText('Ana Silva (Ana); +12025550123')).toBeTruthy();
    expect(screen.getByText('Not confirmed: Ana Silva, Ana, +12025550123')).toBeTruthy();
    const row = screen.getByText('Ana Silva (Ana); +12025550123').closest('tr');
    fireEvent.click(within(row).getByRole('checkbox'));
    fireEvent.click(screen.getByText('Confirm names', { selector: 'button *' }));
    await waitFor(() => expect(calls('mutation SetUserAccountNames')).toHaveLength(1));
    expect(calls('mutation SetUserAccountNames')[0].variables.input.phoneNumbers).toEqual(['+12025550123']);
    fireEvent.click(screen.getByText('Edit names', { selector: 'button *' }));
    const dialog = await screen.findByRole('dialog', { name: 'Edit names in meetings' });
    const numbers = within(dialog).getByLabelText('Phone numbers');
    expect(numbers.value).toBe('+12025550123');
    fireEvent.change(numbers, { target: { value: '+1 202 555 0143' } });
    fireEvent.click(within(dialog).getByText('Save', { selector: 'button *' }));
    await waitFor(() => expect(calls('mutation SetUserAccountNames')).toHaveLength(2));
    expect(calls('mutation SetUserAccountNames')[1].variables.input.phoneNumbers).toEqual(['+1 202 555 0143']);
  });
});

describe('User Management: confirming names', () => {
  it('shows which names are not confirmed yet', async () => {
    render(<UserManagementPage />);
    expect(await screen.findByText('Not confirmed: Ana Silva, Ana')).toBeTruthy();
    expect(screen.queryByText(/Not confirmed: Bo/)).toBeNull();
  });

  it('confirms the names of the one user selected as they are', async () => {
    render(<UserManagementPage />);
    const row = (await screen.findByText('Ana Silva (Ana)')).closest('tr');
    fireEvent.click(within(row).getByRole('checkbox'));
    fireEvent.click(screen.getByText('Confirm names', { selector: 'button *' }));
    await waitFor(() => expect(calls('mutation SetUserAccountNames')).toHaveLength(1));
    expect(calls('mutation SetUserAccountNames')[0].variables).toEqual({
      input: {
        username: 'ana@example.com',
        displayName: 'Ana Silva',
        shortNames: ['Ana'],
        phoneNumbers: [],
        accountName: null,
        confirmOnly: true,
      },
    });
    await waitFor(() => expect(document.body.textContent).toMatch(/are confirmed/));
  });

  it('offers nothing to confirm for a user whose names are all confirmed', async () => {
    render(<UserManagementPage />);
    const row = (await screen.findByText('Bo Chen')).closest('tr');
    fireEvent.click(within(row).getByRole('checkbox'));
    const button = screen.getByText('Confirm names', { selector: 'button *' }).closest('button');
    expect(button.disabled || button.getAttribute('aria-disabled') === 'true').toBe(true);
  });
});

describe('User Management: confirming names after a refresh', () => {
  it('sends the names the list shows now, not the ones shown when the row was selected', async () => {
    let listed = USERS;
    graphqlMock.mockImplementation(({ query }) => {
      if (query.includes('query ListUsers')) {
        return Promise.resolve({ data: { listUsers: { users: listed, lastSignInAvailable: true } } });
      }
      if (query.includes('query ListInvitableVirtualParticipants')) {
        return Promise.resolve({ data: { listVirtualParticipants: [] } });
      }
      if (query.includes('query ListInvitableCalls')) {
        return Promise.resolve({ data: { listCallsDateRange: { Calls: [] } } });
      }
      return Promise.resolve({ data: {} });
    });
    render(<UserManagementPage />);
    const row = (await screen.findByText('Ana Silva (Ana)')).closest('tr');
    fireEvent.click(within(row).getByRole('checkbox'));
    listed = [{ ...USERS[0], shortNames: ['Ani'], unconfirmedNames: ['Ani'] }, USERS[1]];
    fireEvent.click(screen.getByText('Refresh', { selector: 'button *' }));
    await screen.findByText('Ana Silva (Ani)');
    fireEvent.click(screen.getByText('Confirm names', { selector: 'button *' }));
    await waitFor(() => expect(calls('mutation SetUserAccountNames')).toHaveLength(1));
    expect(calls('mutation SetUserAccountNames')[0].variables.input.shortNames).toEqual(['Ani']);
  });

  it('offers nothing to confirm once the refreshed list has every name confirmed', async () => {
    let listed = USERS;
    graphqlMock.mockImplementation(({ query }) => {
      if (query.includes('query ListUsers')) {
        return Promise.resolve({ data: { listUsers: { users: listed, lastSignInAvailable: true } } });
      }
      return Promise.resolve({ data: {} });
    });
    render(<UserManagementPage />);
    const row = (await screen.findByText('Ana Silva (Ana)')).closest('tr');
    fireEvent.click(within(row).getByRole('checkbox'));
    listed = [{ ...USERS[0], unconfirmedNames: [] }, USERS[1]];
    fireEvent.click(screen.getByText('Refresh', { selector: 'button *' }));
    await waitFor(() => expect(screen.queryByText(/Not confirmed: Ana Silva/)).toBeNull());
    const button = screen.getByText('Confirm names', { selector: 'button *' }).closest('button');
    expect(button.disabled || button.getAttribute('aria-disabled') === 'true').toBe(true);
  });
});
