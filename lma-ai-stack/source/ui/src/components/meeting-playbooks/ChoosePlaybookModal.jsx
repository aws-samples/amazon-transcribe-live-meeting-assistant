/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * Choosing a meeting playbook: every playbook, the suggested ones marked with
 * why, what the selected one does and costs, and, when the meeting already runs
 * one, whether to delete the whiteboards it made that only the assistant has
 * written on (yes unless unticked: a whiteboard someone wrote on is kept either
 * way). Nothing is applied until Apply. See docs/meeting-playbooks.md.
 *
 * The dialog keeps the playbook the meeting ran when it was opened. When
 * someone changes the meeting's playbook while it is open, it says who and
 * when (``changed``), and Apply waits until the change has been reviewed
 * (``onReview``), so a change is never made over one its author has not seen.
 * Before Apply it also names any of the chosen playbook's whiteboards the
 * meeting would not get under the deployment's whiteboards-per-meeting limit,
 * and the assistant's default whiteboard the apply deletes (WhiteboardsReplaced).
 */
import React, { useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Badge,
  Box,
  Button,
  Checkbox,
  Modal,
  SpaceBetween,
  Spinner,
  Tiles,
} from '@cloudscape-design/components';
import PlaybookSummary from './PlaybookSummary';
import { TAKES_EFFECT } from './playbook-model';

/* eslint-disable react/prop-types */

/** A tile's second line: what the playbook sets up, in a few words. */
export const outline = (playbook) => {
  const parts = [];
  const boards = (playbook?.Whiteboards || []).length;
  const checks = (playbook?.Guidance?.checks || []).length;
  const actions = (playbook?.QuickActions || []).length;
  if (boards) parts.push(`${boards} whiteboard${boards === 1 ? '' : 's'}`);
  if (checks) parts.push(`${checks} guidance check${checks === 1 ? '' : 's'}`);
  if (actions) parts.push(`${actions} quick action${actions === 1 ? '' : 's'}`);
  return parts.join(' · ') || undefined;
};

/** The switch's choice to delete what the current playbook made. */
export const deleteLabel = (name) =>
  `Delete the whiteboards ${name || 'the current playbook'} made that only the assistant has written on ` +
  '(what it wrote on them is lost)';

/** Which of the chosen playbook's whiteboards an apply now would not make, for the limit. */
export const boardsNotMade = (playbook, { switching = false, deleteBoards = false } = {}) =>
  (switching && deleteBoards ? playbook?.WhiteboardsNotMadeOnSwitch : playbook?.WhiteboardsNotMade) || [];

/** The warning shown before Apply when some of a playbook's whiteboards would not be made. */
export const limitWarning = (titles, max) => {
  if (!titles.length) return '';
  const named = titles.map((t) => `“${t}”`).join(', ');
  const limit = Number.isFinite(max) ? `at most ${max} whiteboards` : 'no more whiteboards';
  return (
    `This meeting can have ${limit}, so applying it would not make ${named}. ` +
    'Delete a whiteboard first to make room, or apply it without them.'
  );
};

/**
 * What an apply deletes first: the assistant's default whiteboard, which the
 * playbook's whiteboards replace while nobody has written on it.
 */
export const replacedNote = (titles) => {
  if (!titles?.length) return '';
  const named = titles.map((t) => `“${t}”`).join(', ');
  return (
    `Applying it deletes ${named}, the assistant's own whiteboard, which nobody has written on: ` +
    "the playbook's whiteboards take its place, and what the assistant wrote on it is lost."
  );
};

/** "Changed by Dana at 10:15 — review" and what the meeting runs now. */
export const changedNotice = (changed) => {
  if (!changed) return '';
  const when = changed.at ? ` at ${changed.at}` : '';
  const now = changed.nowName ? `It now runs ${changed.nowName}.` : 'It now runs no playbook.';
  // Who, once the options read after the change name them.
  return `Changed${changed.by ? ` by ${changed.by}` : ''}${when} — review. ${now}`;
};

const ChoosePlaybookModal = ({
  visible,
  options,
  loading = false,
  error = '',
  currentSkillId = '',
  initialSkillId = '',
  changed = null,
  onReview,
  onApply,
  onDismiss,
}) => {
  const playbooks = options?.Playbooks || [];
  const suggestions = useMemo(
    () => Object.fromEntries((options?.Suggestions || []).map((s) => [s.SkillId, s])),
    [options],
  );
  const firstChoice =
    initialSkillId ||
    (options?.Suggestions || []).find((s) => s.SkillId !== currentSkillId)?.SkillId ||
    playbooks.find((p) => p.SkillId !== currentSkillId)?.SkillId ||
    '';
  const [selected, setSelected] = useState(firstChoice);
  const [deleteBoards, setDeleteBoards] = useState(true);
  const [saving, setSaving] = useState(false);
  const [failure, setFailure] = useState('');

  useEffect(() => {
    if (visible) {
      setSelected(firstChoice);
      setDeleteBoards(true);
      setFailure('');
    }
    // Reset each time the dialog opens, not on every new options object.
  }, [visible]);
  useEffect(() => {
    if (visible && !selected && firstChoice) setSelected(firstChoice);
  }, [visible, selected, firstChoice]);

  // The suggested ones first, best first, then the rest as listed.
  const ordered = [
    ...(options?.Suggestions || []).map((s) => playbooks.find((p) => p.SkillId === s.SkillId)).filter(Boolean),
    ...playbooks.filter((p) => !suggestions[p.SkillId]),
  ];
  const chosen = playbooks.find((p) => p.SkillId === selected);
  const current = playbooks.find((p) => p.SkillId === currentSkillId);
  const switching = Boolean(currentSkillId) && selected !== currentSkillId;
  const missing = boardsNotMade(chosen, { switching, deleteBoards });

  const apply = async () => {
    setSaving(true);
    setFailure('');
    try {
      const result = await onApply(selected, { deleteWhiteboards: switching && deleteBoards });
      if (result?.ok) onDismiss();
      else setFailure(result?.message || 'The playbook could not be applied.');
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      size="large"
      header={currentSkillId ? 'Change the meeting playbook' : 'Choose a meeting playbook'}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onDismiss}>
              Cancel
            </Button>
            <Button
              variant="primary"
              onClick={apply}
              loading={saving}
              disabled={!chosen || selected === currentSkillId || Boolean(changed)}
              data-testid="apply-playbook"
            >
              {chosen ? `Apply ${chosen.DisplayName}` : 'Apply'}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        {changed && (
          <Alert
            type="warning"
            data-testid="playbook-changed-while-open"
            action={
              <Button onClick={onReview} data-testid="review-playbook-change">
                Review the change
              </Button>
            }
          >
            {changedNotice(changed)} Apply is available again once you have reviewed it.
          </Alert>
        )}
        {loading && <Spinner />}
        {error && <Alert type="error">{error}</Alert>}
        {!loading && !error && playbooks.length === 0 && (
          <Alert type="info">
            There are no playbooks yet. An Admin makes one on the Skills page, as a skill with a playbook section.
          </Alert>
        )}
        {playbooks.length > 0 && (
          <Tiles
            ariaLabel="Playbooks"
            columns={3}
            value={selected}
            onChange={({ detail }) => setSelected(detail.value)}
            items={ordered.map((p) => ({
              value: p.SkillId,
              label: (
                <SpaceBetween direction="horizontal" size="xxs">
                  <span>{p.DisplayName}</span>
                  {p.SkillId === currentSkillId && <Badge>Current</Badge>}
                  {suggestions[p.SkillId] && p.SkillId !== currentSkillId && <Badge color="blue">Suggested</Badge>}
                </SpaceBetween>
              ),
              description: suggestions[p.SkillId]?.Reason || outline(p),
            }))}
          />
        )}
        {chosen && (
          <Box padding={{ top: 'xs' }}>
            <PlaybookSummary playbook={chosen} />
          </Box>
        )}
        {chosen && selected !== currentSkillId && (
          <Box variant="small" color="text-body-secondary">
            {TAKES_EFFECT} Applying it turns on only what it names; removing it later puts back what was on before.
          </Box>
        )}
        {switching && (
          <Checkbox
            checked={deleteBoards}
            onChange={({ detail }) => setDeleteBoards(detail.checked)}
            description="Whiteboards someone has written on are kept. Untick to keep them all."
          >
            {deleteLabel(current?.DisplayName)}
          </Checkbox>
        )}
        {chosen && selected !== currentSkillId && (chosen.WhiteboardsReplaced || []).length > 0 && (
          <Alert type="info" data-testid="playbook-replaces-default">
            {replacedNote(chosen.WhiteboardsReplaced)}
          </Alert>
        )}
        {chosen && selected !== currentSkillId && missing.length > 0 && (
          <Alert type="warning" data-testid="playbook-whiteboard-limit">
            {limitWarning(missing, options?.Deployment?.maxWhiteboards)}
          </Alert>
        )}
        {failure && <Alert type="error">{failure}</Alert>}
      </SpaceBetween>
    </Modal>
  );
};

export default ChoosePlaybookModal;
