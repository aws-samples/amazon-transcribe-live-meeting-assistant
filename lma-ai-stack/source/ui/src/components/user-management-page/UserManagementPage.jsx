/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import PropTypes from 'prop-types';
import { ConsoleLogger } from 'aws-amplify/utils';
import { generateClient } from 'aws-amplify/api';
import {
  Alert,
  Autosuggest,
  Badge,
  Box,
  Button,
  Checkbox,
  Container,
  FormField,
  Header,
  Input,
  Modal,
  Select,
  SpaceBetween,
  StatusIndicator,
  Table,
  TextFilter,
} from '@cloudscape-design/components';

import {
  listUsers,
  createUser,
  deleteUser,
  setUserRole,
  setUserAccountNames,
  listInvitableMeetings,
} from '../../graphql/queries/userManagementQueries';
import {
  displayNameProblem,
  namesInput,
  namesProblem,
  namesSummary,
  parsePhoneNumbers,
  parseShortNames,
  phoneNumberText,
  phoneNumbersProblem,
  phoneNumbersText,
  shortNamesProblem,
  shortNamesText,
} from '../common/account-names';
import { MAX_PARTICIPANT_EMAIL_CHARS } from '../common/participant-list';
import useAppContext from '../../contexts/app';
import { INVITABLE_MEETING_DAYS, invitableMeetingOptions, meetingRefFromText } from './invite-meeting';

const client = generateClient();
const logger = new ConsoleLogger('UserManagementPage');

// The three roles (docs/user-based-access-control.md#roles).
export const ROLE_OPTIONS = [
  {
    label: 'User',
    value: 'User',
    description: 'Their own meetings and those shared with them, and every meeting source',
  },
  { label: 'Admin', value: 'Admin', description: 'Every meeting, the configuration and user management' },
  { label: 'Participant', value: 'Participant', description: 'Signs in to a home page only' },
];

const ROLE_BADGE_COLORS = { Admin: 'red', User: 'blue', Participant: 'grey' };

const EMAIL_REGEX = /^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$/;

/**
 * What is wrong with an address typed for a new user, or null. Held to the
 * participant list's limit (the longest address a mailbox can have), so a user
 * created here can be put on a meeting's participant list.
 */
export const newUserEmailProblem = (text) => {
  const email = (text || '').trim();
  if (email.length > MAX_PARTICIPANT_EMAIL_CHARS) {
    return `The email address is ${email.length} characters long; it can be at most ${MAX_PARTICIPANT_EMAIL_CHARS}.`;
  }
  if (!EMAIL_REGEX.test(email)) return 'Enter a valid email address.';
  return null;
};

const formatError = (err) => {
  if (!err) return 'Unknown error';
  if (err.errors && err.errors.length) return err.errors.map((e) => e.message).join('; ');
  if (err.message) return err.message;
  return String(err);
};

const RoleBadge = ({ role = 'User' }) => <Badge color={ROLE_BADGE_COLORS[role] || 'blue'}>{role}</Badge>;
RoleBadge.propTypes = { role: PropTypes.string };

// What the Last sign-in and Last active columns show for a user with nothing
// recorded, and for every user when the times could not be read.
export const NOT_RECORDED_TEXT = 'Not recorded';
export const UNAVAILABLE_TEXT = 'Unavailable';

export const lastSignInText = (item, lastSignInAvailable) => {
  if (!lastSignInAvailable) return UNAVAILABLE_TEXT;
  return item.lastSignInAt ? new Date(item.lastSignInAt).toLocaleString() : NOT_RECORDED_TEXT;
};

// The latest sign-in, token renewal or MCP API key use, recorded to within 15 minutes.
export const lastActiveText = (item, lastSignInAvailable) => {
  if (!lastSignInAvailable) return UNAVAILABLE_TEXT;
  return item.lastActiveAt ? new Date(item.lastActiveAt).toLocaleString() : NOT_RECORDED_TEXT;
};

/**
 * The display name and short names fields, shared by Create user and Edit
 * names: the names an account goes by in meetings, by which a meeting's
 * attendees are matched to its participant list for their consent given in
 * advance. Edit names also shows the phone numbers (``onPhoneNumbers``).
 */
export const NamesFields = ({
  displayName,
  shortNames,
  onDisplayName,
  onShortNames,
  accountName = '',
  phoneNumbers = '',
  onPhoneNumbers = null,
}) => {
  const shortProblem = shortNamesProblem(displayName, parseShortNames(shortNames));
  const numbersProblem = phoneNumbersProblem(parsePhoneNumbers(phoneNumbers));
  return (
    <>
      <FormField
        label={
          <span>
            Display name in meetings <i>- optional</i>
          </span>
        }
        description="The name the person usually shows in meetings. LMA matches attendees to participant lists by it."
        constraintText={
          accountName && !displayName.trim()
            ? `Without one, the account's name applies: ${accountName}`
            : 'At most 100 characters.'
        }
        errorText={displayNameProblem(displayName) || undefined}
      >
        <Input
          value={displayName}
          onChange={({ detail }) => onDisplayName(detail.value)}
          placeholder={accountName || 'For example, Ana Silva'}
          ariaLabel="Display name in meetings"
        />
      </FormField>
      <FormField
        label={
          <span>
            Short names <i>- optional</i>
          </span>
        }
        description="Other names the person shows in meetings, separated by commas."
        constraintText="At most 5, each at most 50 characters."
        errorText={shortProblem || undefined}
      >
        <Input
          value={shortNames}
          onChange={({ detail }) => onShortNames(detail.value)}
          placeholder="For example, Ana, A. Silva"
          ariaLabel="Short names"
        />
      </FormField>
      {onPhoneNumbers && (
        <FormField
          label={
            <span>
              Phone numbers <i>- optional</i>
            </span>
          }
          description={
            'The numbers the person joins meetings from by phone, separated by commas. A meeting may show a caller ' +
            'by their number, partly hidden (1202****123), instead of a name.'
          }
          constraintText="At most 3, each with its country code, starting with +."
          errorText={numbersProblem || undefined}
        >
          <Input
            value={phoneNumbers}
            onChange={({ detail }) => onPhoneNumbers(detail.value)}
            placeholder="For example, +1 202 555 0123"
            ariaLabel="Phone numbers"
            inputMode="tel"
          />
        </FormField>
      )}
    </>
  );
};

NamesFields.propTypes = {
  displayName: PropTypes.string.isRequired,
  shortNames: PropTypes.string.isRequired,
  onDisplayName: PropTypes.func.isRequired,
  onShortNames: PropTypes.func.isRequired,
  accountName: PropTypes.string,
  phoneNumbers: PropTypes.string,
  onPhoneNumbers: PropTypes.func,
};

/** A user's names and phone numbers no Admin has confirmed yet, as shown. */
const unconfirmedOf = (item) => [
  ...(item?.unconfirmedNames || []),
  ...(item?.unconfirmedPhoneNumbers || []).map(phoneNumberText),
];

/** Whether some of a user's names in meetings (or phone numbers) wait for an Admin to confirm them. */
export const hasUnconfirmedNames = (item) => unconfirmedOf(item).length > 0;

// The notice above the table when names wait for an administrator to confirm them.
export const unconfirmedNamesNotice = (count) =>
  `${count} ${count === 1 ? 'user has' : 'users have'} names waiting for confirmation. Names a user sets ` +
  'count toward recognising them against consent given in advance only after an administrator confirms them.';

/** The Names in meetings cell: the names, and whether some are not confirmed yet. */
export const NamesCell = ({ item }) => {
  const names = namesSummary(item.displayName, item.shortNames, item.accountName);
  const numbers = phoneNumbersText(item.phoneNumbers);
  const text = numbers ? `${names === '-' ? '' : `${names}; `}${numbers}` : names;
  if (!hasUnconfirmedNames(item)) return text;
  return (
    <SpaceBetween direction="horizontal" size="xs">
      <span>{text}</span>
      <StatusIndicator type="pending">Not confirmed: {unconfirmedOf(item).join(', ')}</StatusIndicator>
    </SpaceBetween>
  );
};

NamesCell.propTypes = {
  item: PropTypes.shape({
    displayName: PropTypes.string,
    shortNames: PropTypes.arrayOf(PropTypes.string),
    accountName: PropTypes.string,
    unconfirmedNames: PropTypes.arrayOf(PropTypes.string),
    phoneNumbers: PropTypes.arrayOf(PropTypes.string),
    unconfirmedPhoneNumbers: PropTypes.arrayOf(PropTypes.string),
  }).isRequired,
};

const columnDefinitions = (lastSignInAvailable) => [
  {
    id: 'email',
    header: 'Email',
    cell: (item) => item.email || item.username,
    sortingField: 'email',
    isRowHeader: true,
  },
  {
    id: 'names',
    header: 'Names in meetings',
    cell: (item) => <NamesCell item={item} />,
  },
  {
    id: 'role',
    header: 'Role',
    cell: (item) => <RoleBadge role={item.role} />,
    sortingField: 'role',
  },
  {
    id: 'status',
    header: 'Status',
    cell: (item) => item.status || '-',
    sortingField: 'status',
  },
  {
    id: 'enabled',
    header: 'Enabled',
    cell: (item) => (item.enabled === false ? 'No' : 'Yes'),
  },
  {
    id: 'createdAt',
    header: 'Created',
    cell: (item) => (item.createdAt ? new Date(item.createdAt).toLocaleString() : '-'),
    sortingField: 'createdAt',
  },
  {
    id: 'lastSignInAt',
    header: 'Last sign-in',
    cell: (item) => lastSignInText(item, lastSignInAvailable),
    sortingField: 'lastSignInAt',
  },
  {
    id: 'lastActiveAt',
    header: 'Last active',
    cell: (item) => lastActiveText(item, lastSignInAvailable),
    sortingField: 'lastActiveAt',
  },
];

export const OWN_ROLE_REASON = "You can't change your own role";
export const LAST_ADMIN_REASON = 'At least one Admin is required';

// Why Change role is unavailable for this user, or null when it is available.
// The setUserRole resolver applies the same two rules; this only keeps the UI
// from offering a change it would refuse.
export const changeRoleBlockedReason = (target, users, signedInUsername) => {
  if (!target) return null;
  const own = (signedInUsername || '').toLowerCase();
  if (own && (target.username || '').toLowerCase() === own) return OWN_ROLE_REASON;
  if (target.role === 'Admin' && users.filter((u) => u.role === 'Admin').length <= 1) return LAST_ADMIN_REASON;
  return null;
};

const UserManagementPage = () => {
  const { user: signedInUser } = useAppContext() || {};
  const [users, setUsers] = useState([]);
  const [lastSignInAvailable, setLastSignInAvailable] = useState(true);
  const [loading, setLoading] = useState(false);
  const [filterText, setFilterText] = useState('');
  const [onlyUnconfirmed, setOnlyUnconfirmed] = useState(false);
  const [selected, setSelected] = useState([]);
  const [error, setError] = useState(null);
  const [success, setSuccess] = useState(null);

  const [createOpen, setCreateOpen] = useState(false);
  const [newEmail, setNewEmail] = useState('');
  // The address is checked once Create is chosen, and at once when it is too long.
  const [emailChecked, setEmailChecked] = useState(false);
  const [newRole, setNewRole] = useState(ROLE_OPTIONS[0]);
  const [createBusy, setCreateBusy] = useState(false);
  const [createErr, setCreateErr] = useState(null);
  // "Meeting to invite them to": what was chosen, typed or pasted.
  const [inviteMeeting, setInviteMeeting] = useState('');
  const [meetingOptions, setMeetingOptions] = useState([]);
  const [meetingOptionsStatus, setMeetingOptionsStatus] = useState('pending');

  const [roleOpen, setRoleOpen] = useState(false);
  const [roleChoice, setRoleChoice] = useState(ROLE_OPTIONS[0]);
  const [roleBusy, setRoleBusy] = useState(false);
  const [roleErr, setRoleErr] = useState(null);

  const [newDisplayName, setNewDisplayName] = useState('');
  const [newShortNames, setNewShortNames] = useState('');

  const [namesOpen, setNamesOpen] = useState(false);
  const [namesDisplay, setNamesDisplay] = useState('');
  const [namesShort, setNamesShort] = useState('');
  const [namesPhones, setNamesPhones] = useState('');
  const [namesBusy, setNamesBusy] = useState(false);
  const [namesErr, setNamesErr] = useState(null);

  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleteConsents, setDeleteConsents] = useState(false);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteErr, setDeleteErr] = useState(null);

  const fetchUsers = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await client.graphql({ query: listUsers });
      const list = result?.data?.listUsers?.users || [];
      setUsers(list);
      // Only an explicit true shows the times; anything else shows Unavailable.
      setLastSignInAvailable(result?.data?.listUsers?.lastSignInAvailable === true);
    } catch (err) {
      logger.error('listUsers failed', err);
      setError(formatError(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchUsers();
  }, [fetchUsers]);

  const tableColumns = useMemo(() => columnDefinitions(lastSignInAvailable), [lastSignInAvailable]);

  const unconfirmedCount = useMemo(() => users.filter(hasUnconfirmedNames).length, [users]);
  // Once no user has names waiting, the notice goes and the table shows everyone again.
  const showingUnconfirmed = onlyUnconfirmed && unconfirmedCount > 0;

  const filteredUsers = useMemo(() => {
    const shown = showingUnconfirmed ? users.filter(hasUnconfirmedNames) : users;
    if (!filterText) return shown;
    const q = filterText.toLowerCase();
    return shown.filter(
      (u) =>
        (u.email || '').toLowerCase().includes(q) ||
        (u.username || '').toLowerCase().includes(q) ||
        (u.role || '').toLowerCase().includes(q) ||
        (u.status || '').toLowerCase().includes(q) ||
        namesSummary(u.displayName, u.shortNames, u.accountName).toLowerCase().includes(q),
    );
  }, [users, filterText, showingUnconfirmed]);

  // The meetings the form offers, read when it opens; a paste works without them.
  const loadInvitableMeetings = async () => {
    setMeetingOptionsStatus('loading');
    try {
      const end = new Date();
      const start = new Date(end.getTime() - INVITABLE_MEETING_DAYS * 86400000);
      const result = await client.graphql({
        query: listInvitableMeetings,
        variables: { startDateTime: start.toISOString(), endDateTime: end.toISOString() },
      });
      setMeetingOptions(
        invitableMeetingOptions(result?.data?.listVirtualParticipants, result?.data?.listCallsDateRange?.Calls),
      );
      setMeetingOptionsStatus('finished');
    } catch (err) {
      logger.error('listing the meetings to invite to failed', err);
      setMeetingOptionsStatus('error');
    }
  };

  const handleOpenCreate = () => {
    setNewEmail('');
    setEmailChecked(false);
    setNewRole(ROLE_OPTIONS[0]);
    setNewDisplayName('');
    setNewShortNames('');
    setInviteMeeting('');
    setCreateErr(null);
    setCreateOpen(true);
    loadInvitableMeetings();
  };

  const meetingRef = meetingRefFromText(inviteMeeting);
  const chosenMeeting = meetingRef
    ? meetingOptions.flatMap((group) => group.options).find((option) => option.value === meetingRef)
    : null;

  const handleCreate = async () => {
    setCreateErr(null);
    const email = (newEmail || '').trim();
    const emailProblem = newUserEmailProblem(email);
    if (emailProblem) {
      setEmailChecked(true);
      return;
    }
    const names = namesInput(newDisplayName, newShortNames);
    const problem = namesProblem(names.displayName, names.shortNames);
    if (problem) {
      setCreateErr(problem);
      return;
    }
    const hasNames = Boolean(names.displayName || names.shortNames.length);
    setCreateBusy(true);
    try {
      await client.graphql({
        query: createUser,
        variables: {
          input: {
            email,
            role: newRole.value,
            ...(meetingRef ? { inviteToMeeting: meetingRef } : {}),
            ...(hasNames ? names : {}),
          },
        },
      });
      setSuccess(
        meetingRef
          ? `User ${email} created. An invitation email with a temporary password and the meeting's consent link ` +
              "has been sent, and the address is on the meeting's participant list."
          : `User ${email} created. An invitation email with a temporary password has been sent.`,
      );
      setCreateOpen(false);
      await fetchUsers();
    } catch (err) {
      logger.error('createUser failed', err);
      setCreateErr(formatError(err));
    } finally {
      setCreateBusy(false);
    }
  };

  const roleTarget = selected.length === 1 ? selected[0] : null;
  const roleBlockedReason = changeRoleBlockedReason(roleTarget, users, signedInUser?.username);

  const handleOpenRole = () => {
    if (!roleTarget || roleBlockedReason) return;
    setRoleChoice(ROLE_OPTIONS.find((option) => option.value === roleTarget.role) || ROLE_OPTIONS[0]);
    setRoleErr(null);
    setRoleOpen(true);
  };

  const handleChangeRole = async () => {
    if (!roleTarget) return;
    setRoleBusy(true);
    setRoleErr(null);
    try {
      await client.graphql({
        query: setUserRole,
        variables: { input: { username: roleTarget.username, role: roleChoice.value } },
      });
      setSuccess(
        `${roleTarget.email || roleTarget.username} is now ${roleChoice.value === 'Admin' ? 'an' : 'a'} ` +
          `${roleChoice.value}. The change applies at their next sign-in or within an hour.`,
      );
      setRoleOpen(false);
      setSelected([]);
      await fetchUsers();
    } catch (err) {
      logger.error('setUserRole failed', err);
      setRoleErr(formatError(err));
    } finally {
      setRoleBusy(false);
    }
  };

  // The selected user as last listed, so Refresh shows and sends their current names.
  const namesTarget =
    selected.length === 1 ? users.find((u) => u.username === selected[0].username) || selected[0] : null;

  const handleOpenNames = () => {
    if (!namesTarget) return;
    setNamesDisplay(namesTarget.displayName || '');
    setNamesShort(shortNamesText(namesTarget.shortNames));
    setNamesPhones(phoneNumbersText(namesTarget.phoneNumbers));
    setNamesErr(null);
    setNamesOpen(true);
  };

  const handleSaveNames = async () => {
    if (!namesTarget) return;
    const names = namesInput(namesDisplay, namesShort);
    setNamesBusy(true);
    setNamesErr(null);
    try {
      await client.graphql({
        query: setUserAccountNames,
        variables: {
          input: {
            username: namesTarget.username,
            ...names,
            phoneNumbers: parsePhoneNumbers(namesPhones),
            accountName: namesTarget.accountName || null,
          },
        },
      });
      setSuccess(`The names in meetings of ${namesTarget.email || namesTarget.username} are saved.`);
      setNamesOpen(false);
      await fetchUsers();
    } catch (err) {
      logger.error('setUserAccountNames failed', err);
      setNamesErr(formatError(err));
    } finally {
      setNamesBusy(false);
    }
  };

  // Confirms the names the list shows; the server refuses if they changed since.
  const handleConfirmNames = async () => {
    if (!namesTarget) return;
    setNamesBusy(true);
    setError(null);
    try {
      await client.graphql({
        query: setUserAccountNames,
        variables: {
          input: {
            username: namesTarget.username,
            displayName: namesTarget.displayName || '',
            shortNames: namesTarget.shortNames || [],
            phoneNumbers: (namesTarget.phoneNumbers || []).map(phoneNumberText),
            accountName: namesTarget.accountName || null,
            confirmOnly: true,
          },
        },
      });
      setSuccess(
        `The names in meetings of ${namesTarget.email || namesTarget.username} are confirmed. ` +
          'They are used to recognise the person in meetings from now on.',
      );
      await fetchUsers();
    } catch (err) {
      logger.error('confirming the names failed', err);
      setError(formatError(err));
    } finally {
      setNamesBusy(false);
    }
  };

  const handleOpenDelete = () => {
    setDeleteErr(null);
    setDeleteConsents(false);
    setDeleteOpen(true);
  };

  const handleDelete = async () => {
    if (selected.length === 0) return;
    setDeleteBusy(true);
    setDeleteErr(null);
    let erased = 0;
    const results = await Promise.all(
      selected.map(async (user) => {
        try {
          const response = await client.graphql({
            query: deleteUser,
            variables: {
              input: { username: user.username, ...(deleteConsents ? { deleteConsentRecords: true } : {}) },
            },
          });
          erased += response?.data?.deleteUser?.consentRecordsDeleted || 0;
          return null;
        } catch (err) {
          logger.error(`deleteUser failed for ${user.username}`, err);
          return `${user.email || user.username}: ${formatError(err)}`;
        }
      }),
    );
    const failures = results.filter(Boolean);
    setDeleteBusy(false);
    if (failures.length === 0) {
      setSuccess(
        `Deleted ${selected.length} user${selected.length > 1 ? 's' : ''}.${
          deleteConsents ? ` Deleted ${erased} consent record${erased === 1 ? '' : 's'}.` : ''
        }`,
      );
      setSelected([]);
      setDeleteOpen(false);
      await fetchUsers();
    } else {
      setDeleteErr(failures.join('\n'));
      await fetchUsers();
    }
  };

  return (
    <SpaceBetween size="l">
      {error && (
        <Alert type="error" dismissible onDismiss={() => setError(null)} header="Error">
          {error}
        </Alert>
      )}
      {success && (
        <Alert type="success" dismissible onDismiss={() => setSuccess(null)}>
          {success}
        </Alert>
      )}

      {unconfirmedCount > 0 && (
        <Alert
          type="info"
          action={
            <Button onClick={() => setOnlyUnconfirmed(!showingUnconfirmed)}>
              {showingUnconfirmed ? 'Show all users' : 'Show only these'}
            </Button>
          }
        >
          {unconfirmedNamesNotice(unconfirmedCount)}
        </Alert>
      )}

      <Container
        header={
          <Header
            variant="h1"
            description="Create and delete users and choose their roles (Admin only). New users get an invitation."
            counter={`(${users.length})`}
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button iconName="refresh" onClick={fetchUsers} loading={loading}>
                  Refresh
                </Button>
                <Button
                  disabled={!roleTarget || Boolean(roleBlockedReason)}
                  disabledReason={roleBlockedReason || undefined}
                  onClick={handleOpenRole}
                >
                  Change role
                </Button>
                <Button
                  disabled={!namesTarget}
                  disabledReason={selected.length > 1 ? 'Select one user' : 'Select a user'}
                  onClick={handleOpenNames}
                >
                  Edit names
                </Button>
                <Button
                  disabled={!namesTarget || !hasUnconfirmedNames(namesTarget)}
                  disabledReason={
                    namesTarget ? 'Every name of this user is confirmed' : 'Select one user with names to confirm'
                  }
                  onClick={handleConfirmNames}
                  loading={namesBusy && !namesOpen}
                >
                  Confirm names
                </Button>
                <Button disabled={selected.length === 0} onClick={handleOpenDelete}>
                  Delete
                </Button>
                <Button variant="primary" onClick={handleOpenCreate}>
                  Create user
                </Button>
              </SpaceBetween>
            }
          >
            Users
          </Header>
        }
      >
        <Table
          columnDefinitions={tableColumns}
          items={filteredUsers}
          loading={loading}
          loadingText="Loading users"
          selectionType="multi"
          selectedItems={selected}
          onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
          trackBy="username"
          variant="embedded"
          empty={
            <Box textAlign="center" color="inherit">
              <b>No users</b>
              <Box padding={{ bottom: 's' }} variant="p" color="inherit">
                No users found in the Cognito user pool.
              </Box>
            </Box>
          }
          filter={
            <TextFilter
              filteringText={filterText}
              filteringPlaceholder="Find user"
              filteringAriaLabel="Filter users"
              onChange={({ detail }) => setFilterText(detail.filteringText)}
            />
          }
        />
      </Container>

      {/* Create User Modal */}
      <Modal
        visible={createOpen}
        onDismiss={() => setCreateOpen(false)}
        header="Create user"
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="link" onClick={() => setCreateOpen(false)} disabled={createBusy}>
                Cancel
              </Button>
              <Button variant="primary" onClick={handleCreate} loading={createBusy}>
                Create
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="m">
          {createErr && <Alert type="error">{createErr}</Alert>}
          <FormField
            label="Email"
            description="Used as the Cognito username. An invitation email will be sent."
            errorText={
              (emailChecked || (newEmail || '').trim().length > MAX_PARTICIPANT_EMAIL_CHARS
                ? newUserEmailProblem(newEmail)
                : null) || undefined
            }
          >
            <Input
              value={newEmail}
              onChange={({ detail }) => setNewEmail(detail.value)}
              placeholder="user@example.com"
              autoFocus
              type="email"
            />
          </FormField>
          <FormField label="Role">
            <Select
              selectedOption={newRole}
              options={ROLE_OPTIONS}
              onChange={({ detail }) => setNewRole(detail.selectedOption)}
            />
          </FormField>
          <NamesFields
            displayName={newDisplayName}
            shortNames={newShortNames}
            onDisplayName={setNewDisplayName}
            onShortNames={setNewShortNames}
          />
          <FormField
            label={
              <span>
                Meeting to invite them to <i>- optional</i>
              </span>
            }
            description={
              'The invitation then names the meeting and links to its consent page, and the address is added to ' +
              "the meeting's participant list. Choose a Virtual Participant or a recent meeting, or paste a meeting " +
              'or Virtual Participant id or link.'
            }
            constraintText={chosenMeeting ? `Invites them to ${chosenMeeting.label}` : undefined}
          >
            <Autosuggest
              value={inviteMeeting}
              onChange={({ detail }) => setInviteMeeting(detail.value)}
              options={meetingOptions}
              statusType={meetingOptionsStatus}
              loadingText="Loading meetings"
              errorText="The meetings could not be listed; paste an id instead."
              empty="No meetings to choose from; paste an id instead."
              enteredTextLabel={(value) => `Use: "${meetingRefFromText(value)}"`}
              placeholder="No meeting"
              ariaLabel="Meeting to invite them to"
              filteringType="auto"
            />
          </FormField>
        </SpaceBetween>
      </Modal>

      {/* Change Role Modal */}
      <Modal
        visible={roleOpen}
        onDismiss={() => setRoleOpen(false)}
        header="Change role"
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="link" onClick={() => setRoleOpen(false)} disabled={roleBusy}>
                Cancel
              </Button>
              <Button
                variant="primary"
                onClick={handleChangeRole}
                loading={roleBusy}
                disabled={!roleTarget || roleChoice.value === roleTarget.role}
              >
                Change role
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="m">
          {roleErr && <Alert type="error">{roleErr}</Alert>}
          <Box variant="p">
            Choose the role of <strong>{roleTarget?.email || roleTarget?.username}</strong>. The change applies at their
            next sign-in or token refresh, within an hour.
          </Box>
          <FormField label="Role">
            <Select
              selectedOption={roleChoice}
              options={ROLE_OPTIONS}
              onChange={({ detail }) => setRoleChoice(detail.selectedOption)}
            />
          </FormField>
        </SpaceBetween>
      </Modal>

      {/* Edit Names Modal */}
      <Modal
        visible={namesOpen}
        onDismiss={() => setNamesOpen(false)}
        header="Edit names in meetings"
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="link" onClick={() => setNamesOpen(false)} disabled={namesBusy}>
                Cancel
              </Button>
              <Button
                variant="primary"
                onClick={handleSaveNames}
                loading={namesBusy}
                disabled={Boolean(
                  namesProblem(namesDisplay, parseShortNames(namesShort)) ||
                    phoneNumbersProblem(parsePhoneNumbers(namesPhones)),
                )}
              >
                Save
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="m">
          {namesErr && <Alert type="error">{namesErr}</Alert>}
          <Box variant="p">
            The names <strong>{namesTarget?.email || namesTarget?.username}</strong> goes by in meetings. LMA matches a
            meeting&apos;s attendees to its participant list by them, for consent given in advance. Names you save here
            are confirmed and used for that at once. The person can also change them on their My consents page; a name
            they add or change waits for an administrator to confirm it.
          </Box>
          <NamesFields
            displayName={namesDisplay}
            shortNames={namesShort}
            onDisplayName={setNamesDisplay}
            onShortNames={setNamesShort}
            accountName={namesTarget?.accountName || ''}
            phoneNumbers={namesPhones}
            onPhoneNumbers={setNamesPhones}
          />
        </SpaceBetween>
      </Modal>

      {/* Delete User Modal */}
      <Modal
        visible={deleteOpen}
        onDismiss={() => setDeleteOpen(false)}
        header={selected.length > 1 ? `Delete ${selected.length} users` : 'Delete user'}
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="link" onClick={() => setDeleteOpen(false)} disabled={deleteBusy}>
                Cancel
              </Button>
              <Button variant="primary" onClick={handleDelete} loading={deleteBusy}>
                Delete
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="m">
          {deleteErr && (
            <Alert type="error">
              <Box variant="pre">{deleteErr}</Box>
            </Alert>
          )}
          <Box variant="p">
            Are you sure you want to permanently delete the following user
            {selected.length > 1 ? 's' : ''}? This cannot be undone.
          </Box>
          <ul>
            {selected.map((u) => (
              <li key={u.username}>
                <strong>{u.email || u.username}</strong> ({u.role})
              </li>
            ))}
          </ul>
          <Checkbox
            checked={deleteConsents}
            onChange={({ detail }) => setDeleteConsents(detail.checked)}
            description={
              'Otherwise their consents given in advance are withdrawn and kept for the meeting record retention ' +
              "period. Each meeting's own consent record and evidence are never deleted here."
            }
          >
            Also permanently delete their consent records
          </Checkbox>
        </SpaceBetween>
      </Modal>
    </SpaceBetween>
  );
};

export default UserManagementPage;
