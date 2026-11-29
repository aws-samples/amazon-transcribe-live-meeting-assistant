/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The meeting's playbook on the meeting page: which one it runs and what that
 * turned on, a suggestion from the meeting's name and agenda when it runs none
 * (shown, never applied by itself), and, for the meeting's owner and Admins,
 * choosing, switching and removing one. Not shown to Participants. See
 * docs/meeting-playbooks.md.
 *
 * useMeetingPlaybook holds the choosing: its state, the options it reads and
 * the choose and remove dialogs. The meeting page makes one and gives it to
 * both places that show the playbook, the panel at the top of the Live tab and
 * the Live panel's status line, so the two show the same notice and open the
 * same dialogs; rendered without one, the panel makes its own.
 *
 * Each change names the PlaybookUpdatedAt the page last read, so a change made
 * on a view another person has since changed is refused rather than applied
 * over theirs; the refusal says who changed it and when. The choose and remove
 * dialogs keep the version they were opened on: when the meeting's playbook
 * changes while one is open, it says so and waits for the change to be reviewed
 * before it can apply.
 */
import React, { useRef, useState } from 'react';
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

export const PLAYBOOK_DESCRIPTION =
  'Sets the meeting up: whiteboards, live guidance checks and quick actions in the assistant chat.';
export const CHOSEN_BY_TEXT = "The meeting's owner or an Admin chooses its playbook.";
export const NO_PLAYBOOK_TEXT = "No playbook. The meeting runs with the deployment's settings.";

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
  return { type: 'success', text: 'Playbook applied. Its whiteboards are on the Live tab.' };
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

/**
 * The meeting's playbook choosing, for every place that shows it. `onApplied`
 * is told, after a change is made, which place opened its dialog (the `from`
 * given to `open` or `openRemove`).
 */
export const useMeetingPlaybook = ({ item, canChoose = false, isLive = false, onApply, onApplied, client }) => {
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
  // Which place opened the dialog that is open.
  const from = useRef(null);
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
      onApplied?.(from.current);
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
  const open = (skillId = '', { from: origin = null } = {}) => {
    from.current = origin;
    setOpened((n) => n + 1);
    setOpenedOn(snapshot());
    setInitial(skillId);
    setChoosing(true);
  };
  const openRemove = ({ from: origin = null } = {}) => {
    from.current = origin;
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

  const dialogs = canChoose ? (
    <>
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
    </>
  ) : null;

  return { record, applied, canChoose, ended, suggestion, notice, setNotice, open, openRemove, dialogs };
};

/**
 * Which playbook the meeting runs and what it turned on, its notes, a
 * suggestion, and the latest change's notice: what the Live tab's panel and
 * the status line's popover both say. `from` names the place, for `open`;
 * `onBeforeOpen` is called before a dialog opens.
 */
export const PlaybookState = ({ control, from = null, onBeforeOpen = undefined }) => {
  const { record, applied, canChoose, ended, suggestion, notice, setNotice, open } = control;
  return (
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
        <Box color="text-body-secondary">{NO_PLAYBOOK_TEXT}</Box>
      )}
      {(record?.Notes || []).length > 0 && <Alert type={applied ? 'info' : 'warning'}>{record.Notes.join(' ')}</Alert>}
      {suggestion && !ended && (
        <Alert
          type="info"
          header={`Suggested: ${suggestion.DisplayName}`}
          action={
            <Button
              onClick={() => {
                onBeforeOpen?.();
                open(suggestion.SkillId, { from });
              }}
            >
              Review
            </Button>
          }
        >
          {suggestion.Reason} Nothing changes until you apply it.
        </Alert>
      )}
      {!canChoose && (
        <Box variant="small" color="text-body-secondary" data-testid="playbook-chosen-by">
          {CHOSEN_BY_TEXT}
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
  );
};

/** The choose (or change) and remove buttons, for the meeting's owner and Admins. */
export const PlaybookActions = ({ control, from = null, onBeforeOpen = undefined }) => {
  const { applied, canChoose, ended, open, openRemove } = control;
  if (!canChoose) return null;
  return (
    <SpaceBetween direction="horizontal" size="xs">
      {applied && (
        <Button
          onClick={() => {
            onBeforeOpen?.();
            openRemove({ from });
          }}
          data-testid="remove-playbook"
        >
          Remove
        </Button>
      )}
      <Button
        onClick={() => {
          onBeforeOpen?.();
          open('', { from });
        }}
        disabled={ended}
        data-testid="choose-playbook"
      >
        {applied ? 'Change' : 'Choose a playbook'}
      </Button>
    </SpaceBetween>
  );
};

const PlaybookPanelView = ({ control }) => (
  <Container
    data-testid="meeting-playbook-panel"
    header={
      <Header variant="h2" description={PLAYBOOK_DESCRIPTION} actions={<PlaybookActions control={control} />}>
        Meeting playbook
      </Header>
    }
  >
    <PlaybookState control={control} />
  </Container>
);

const StandalonePlaybookPanel = (props) => {
  // eslint-disable-next-line react/jsx-props-no-spreading
  const control = useMeetingPlaybook(props);
  return (
    <>
      <PlaybookPanelView control={control} />
      {control.dialogs}
    </>
  );
};

/**
 * The panel. Given `control` (useMeetingPlaybook's), it shows that one, whose
 * dialogs its owner renders; given the meeting's props instead, it makes its own.
 */
const MeetingPlaybookPanel = ({ control = null, ...props }) =>
  // eslint-disable-next-line react/jsx-props-no-spreading
  control ? <PlaybookPanelView control={control} /> : <StandalonePlaybookPanel {...props} />;

export default MeetingPlaybookPanel;
