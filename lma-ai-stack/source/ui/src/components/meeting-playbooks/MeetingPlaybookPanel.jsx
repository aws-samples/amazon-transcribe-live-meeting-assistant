/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The meeting's playbook on the meeting page: which one it runs and what that
 * turned on, a suggestion from the meeting's name and agenda when it runs none
 * (shown, never applied by itself), and, for the meeting's owner and Admins,
 * choosing, switching and removing one. Not shown to Participants. A component
 * of its own so the Live panel can place it. See docs/meeting-playbooks.md.
 *
 * Each change names the PlaybookUpdatedAt the page last read, so a change made
 * on a view another person has since changed is refused rather than applied
 * over theirs; the refusal says who changed it and when. The choose and remove
 * dialogs keep the version they were opened on: when the meeting's playbook
 * changes while one is open, it says so and waits for the change to be reviewed
 * before it can apply.
 */
import React, { useState } from 'react';
import { Alert, Box, Button, Checkbox, Container, Header, Modal, SpaceBetween } from '@cloudscape-design/components';
import ChoosePlaybookModal, { changedNotice } from './ChoosePlaybookModal';
import { usePlaybookOptions } from './playbook-api';
import { checkLabel, meetingPlaybook } from './playbook-model';

/* eslint-disable react/prop-types */

const ORIGINS = {
  chosen: 'chosen for this meeting',
  'virtual-participant': 'chosen when the Virtual Participant was set up',
  'profile-default': "the configuration profile's default",
};

const REMOVE_BOARDS_LABEL =
  'Also delete the whiteboards it made that only the assistant has written on (what it wrote on them is lost)';

const DESCRIPTION = 'Sets the meeting up: whiteboards, live guidance checks and quick actions in the assistant chat.';

const timeOf = (value) => {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
};

/**
 * What to say once a playbook is applied: in full, or partly with what of it
 * the meeting did not get (the server's Shortfalls).
 */
export const appliedNotice = (stored) => {
  const shortfalls = stored?.Playbook?.Shortfalls || [];
  if (shortfalls.length) {
    const text = shortfalls.join('; ');
    return { type: 'warning', text: `Applied partly — ${text.charAt(0).toUpperCase()}${text.slice(1)}.` };
  }
  return { type: 'success', text: 'Playbook applied. Its whiteboards are on the Whiteboards tab.' };
};

/** One line saying what the applied playbook turned on. */
export const appliedSummary = (record) => {
  const parts = [];
  const boards = record?.Whiteboards || [];
  if (boards.length)
    parts.push(
      `${boards.length} whiteboard${boards.length === 1 ? '' : 's'} (${boards.map((b) => b.Title).join(', ')})`,
    );
  const checks = record?.Guidance?.Checks || [];
  if (checks.length) parts.push(`live guidance: ${checks.map(checkLabel).join(', ')}`);
  const actions = record?.QuickActions || [];
  if (actions.length)
    parts.push(`${actions.length} quick action${actions.length === 1 ? '' : 's'} in the assistant chat`);
  return parts.length ? `Turned on ${parts.join('; ')}.` : 'It turns nothing on.';
};

const MeetingPlaybookPanel = ({ item, canChoose = false, isLive = false, onApply, client }) => {
  const record = meetingPlaybook(item);
  const applied = record?.SkillId ? record : null;
  const [choosing, setChoosing] = useState(false);
  const [initial, setInitial] = useState('');
  const [removing, setRemoving] = useState(false);
  const [deleteBoards, setDeleteBoards] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState(null);
  // What the meeting ran when a dialog was opened: the dialog shows and changes that.
  const [openedOn, setOpenedOn] = useState(null);
  const [applying, setApplying] = useState(false);
  // Counts the dialogs opened, so each reads the options (and the whiteboards they count) again.
  const [opened, setOpened] = useState(0);
  const ended = !isLive;
  const version = item?.playbookUpdatedAt || '';
  const { loading, error, options } = usePlaybookOptions({
    callId: item?.callId,
    enabled: Boolean(item?.callId) && canChoose,
    refreshKey: `${item?.playbookUpdatedAt || ''}|${opened}`,
    client,
  });

  const apply = async (skillId, { deleteWhiteboards = false } = {}) => {
    // While this page's own change is being made, the new version it brings is
    // not someone else's change.
    setApplying(true);
    let result;
    try {
      result = await onApply({
        SkillId: skillId || null,
        DeleteWhiteboards: deleteWhiteboards,
        // The version the dialog was opened on; "" when the meeting had no playbook change.
        ExpectedPlaybookUpdatedAt: openedOn ? openedOn.version : version,
      });
    } finally {
      setApplying(false);
    }
    if (result?.ok) {
      setNotice(
        skillId
          ? appliedNotice(result.stored)
          : { type: 'success', text: 'Playbook removed; what was on before it is back.' },
      );
    }
    return result;
  };

  const close = () => {
    setChoosing(false);
    setRemoving(false);
    setOpenedOn(null);
  };

  const remove = async () => {
    setBusy(true);
    try {
      const result = await apply(null, { deleteWhiteboards: deleteBoards });
      if (!result?.ok) setNotice({ type: 'error', text: result?.message || 'The playbook could not be removed.' });
      close();
    } finally {
      setBusy(false);
    }
  };

  const suggestion = !applied && canChoose ? (options.Suggestions || [])[0] : null;
  const snapshot = () => ({
    version,
    skillId: applied?.SkillId || '',
    name: applied ? applied.DisplayName || applied.Name : '',
  });
  const open = (skillId = '') => {
    setOpened((n) => n + 1);
    setOpenedOn(snapshot());
    setInitial(skillId);
    setChoosing(true);
  };
  const openRemove = () => {
    setOpened((n) => n + 1);
    setOpenedOn(snapshot());
    setRemoving(true);
  };
  // Changed by someone (or another tab) while a dialog was open.
  const lastChange = options.LastChange;
  const changed =
    openedOn && !applying && openedOn.version !== version
      ? {
          by: lastChange && lastChange.At === version ? lastChange.By : '',
          at: timeOf(version),
          nowName: applied ? applied.DisplayName || applied.Name : '',
        }
      : null;

  return (
    <Container
      data-testid="meeting-playbook-panel"
      header={
        <Header
          variant="h2"
          description={DESCRIPTION}
          actions={
            canChoose ? (
              <SpaceBetween direction="horizontal" size="xs">
                {applied && (
                  <Button onClick={openRemove} data-testid="remove-playbook">
                    Remove
                  </Button>
                )}
                <Button onClick={() => open()} disabled={ended} data-testid="choose-playbook">
                  {applied ? 'Change' : 'Choose a playbook'}
                </Button>
              </SpaceBetween>
            ) : undefined
          }
        >
          Meeting playbook
        </Header>
      }
    >
      <SpaceBetween size="s">
        {applied ? (
          <div>
            <Box variant="p">
              <strong>{applied.DisplayName || applied.Name}</strong>, {ORIGINS[applied.Origin] || 'applied'}
              {applied.AppliedAt ? ` at ${timeOf(applied.AppliedAt)}` : ''}.
            </Box>
            <Box variant="small" color="text-body-secondary">
              {appliedSummary(applied)}
            </Box>
          </div>
        ) : (
          <Box color="text-body-secondary">No playbook. The meeting runs with the deployment&apos;s settings.</Box>
        )}
        {(record?.Notes || []).length > 0 && (
          <Alert type={applied ? 'info' : 'warning'}>{record.Notes.join(' ')}</Alert>
        )}
        {suggestion && !ended && (
          <Alert
            type="info"
            header={`Suggested: ${suggestion.DisplayName}`}
            action={<Button onClick={() => open(suggestion.SkillId)}>Review</Button>}
          >
            {suggestion.Reason} Nothing changes until you apply it.
          </Alert>
        )}
        {!canChoose && (
          <Box variant="small" color="text-body-secondary" data-testid="playbook-chosen-by">
            The meeting&apos;s owner or an Admin chooses its playbook.
          </Box>
        )}
        {canChoose && ended && !applied && (
          <Box variant="small" color="text-body-secondary">
            A playbook applies to a meeting in progress.
          </Box>
        )}
        {notice && (
          <Alert type={notice.type} dismissible onDismiss={() => setNotice(null)}>
            {notice.text}
          </Alert>
        )}
      </SpaceBetween>
      {canChoose && (
        <ChoosePlaybookModal
          visible={choosing}
          options={options}
          loading={loading}
          error={error}
          currentSkillId={openedOn ? openedOn.skillId : applied?.SkillId || ''}
          initialSkillId={initial}
          changed={choosing ? changed : null}
          onReview={() => setOpenedOn(snapshot())}
          onApply={apply}
          onDismiss={close}
        />
      )}
      <Modal
        visible={removing}
        onDismiss={close}
        header="Remove the meeting playbook"
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="link" onClick={close}>
                Cancel
              </Button>
              <Button
                variant="primary"
                onClick={remove}
                loading={busy}
                disabled={Boolean(changed) || !applied}
                data-testid="confirm-remove-playbook"
              >
                Remove
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="s">
          {removing && changed && (
            <Alert
              type="warning"
              data-testid="playbook-changed-while-open"
              action={
                <Button onClick={() => setOpenedOn(snapshot())} data-testid="review-playbook-change">
                  Review the change
                </Button>
              }
            >
              {changedNotice(changed)} Remove is available again once you have reviewed it.
            </Alert>
          )}
          <Box>
            Live guidance and the whiteboard updates go back to how they were before the playbook, and its quick actions
            leave the assistant chat. Its whiteboards are kept unless you choose otherwise.
          </Box>
          <Checkbox checked={deleteBoards} onChange={({ detail }) => setDeleteBoards(detail.checked)}>
            {REMOVE_BOARDS_LABEL}
          </Checkbox>
        </SpaceBetween>
      </Modal>
    </Container>
  );
};

export default MeetingPlaybookPanel;
