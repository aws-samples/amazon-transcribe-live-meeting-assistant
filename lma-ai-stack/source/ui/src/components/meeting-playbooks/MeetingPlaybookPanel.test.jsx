/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The meeting page's playbook panel: a suggestion is shown and never applied by
 * itself; choosing one sends the playbook change (applyMeetingPlaybook) with its
 * skill id; the applied playbook says what it turned on; removing it can delete
 * the whiteboards only the assistant wrote on; and someone who may not choose sees which
 * one runs, without the controls. See docs/meeting-playbooks.md.
 */
import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';

import MeetingPlaybookPanel, { appliedNotice } from './MeetingPlaybookPanel';
import { PREPARATION_MUTATIONS } from '../../hooks/use-calls-graphql-api';

vi.mock('../../api/client-shim', () => ({ generateClient: () => ({ graphql: vi.fn() }) }));

const SPRINT = {
  SkillId: 'sprint-planning',
  Name: 'sprint-planning',
  DisplayName: 'Sprint planning',
  Description: 'Playbook for sprint planning.',
  Whiteboards: [
    { template: 'user_stories', templateLabel: 'User stories', title: 'Sprint backlog', assistantUpdates: true },
  ],
  Guidance: {
    checks: [
      { check: 'action_missing_owner', label: 'Actions without an owner', available: true },
      { check: 'fact_check', label: 'Fact checks', available: false },
    ],
    assertiveness: 'balanced',
  },
  QuickActions: [{ label: 'Scope vs capacity', prompt: 'Add up the estimates.' }],
  Estimate: { lines: [{}], perHourAtMost: 0.06, perMeetingAtMost: 0.17, unpriced: [] },
  Notes: [],
};
const RETRO = { ...SPRINT, SkillId: 'retrospective', Name: 'retrospective', DisplayName: 'Retrospective' };

const clientWith = (options) => ({
  graphql: vi.fn(async () => ({ data: { meetingPlaybookOptions: JSON.stringify(options) } })),
});

const OPTIONS = {
  Playbooks: [SPRINT, RETRO],
  Suggestions: [{ SkillId: 'sprint-planning', DisplayName: 'Sprint planning', Reason: 'The title mentions it.' }],
  ProfileDefault: null,
  Current: null,
};

const ITEM = { callId: 'Sprint 42 planning - 2026', playbook: null };

describe('MeetingPlaybookPanel', () => {
  it('shows a suggestion and applies nothing until the owner applies it', async () => {
    const onApply = vi.fn(async () => ({ ok: true }));
    const client = clientWith(OPTIONS);
    render(<MeetingPlaybookPanel item={ITEM} canChoose isLive onApply={onApply} client={client} />);
    expect(await screen.findByText('Suggested: Sprint planning')).toBeInTheDocument();
    expect(onApply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    const dialog = await screen.findByRole('dialog', { name: 'Choose a meeting playbook' });
    // What it does and costs, and the check this deployment has off.
    expect(within(dialog).getByText('Sprint backlog')).toBeInTheDocument();
    expect(within(dialog).getByText(/Fact checks is turned off for this deployment/)).toBeInTheDocument();
    expect(within(dialog).getByText(/up to about \$0.06 per meeting-hour/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByTestId('apply-playbook'));
    await waitFor(() =>
      expect(onApply).toHaveBeenCalledWith({
        SkillId: 'sprint-planning',
        DeleteWhiteboards: false,
        ExpectedPlaybookUpdatedAt: '',
      }),
    );
    expect(PREPARATION_MUTATIONS.playbook[0]).toBe('applyMeetingPlaybook');
  });

  it('says what the applied playbook turned on, and removes it with its untouched whiteboards', async () => {
    const onApply = vi.fn(async () => ({ ok: true }));
    const item = {
      ...ITEM,
      playbook: {
        SkillId: 'sprint-planning',
        DisplayName: 'Sprint planning',
        Origin: 'virtual-participant',
        Whiteboards: [{ WhiteboardId: 'w1', Title: 'Sprint backlog', Template: 'user_stories' }],
        Guidance: { Checks: ['action_missing_owner'] },
        QuickActions: [{ Label: 'Scope', Prompt: 'Add up.' }],
        Notes: ['Fact checks are turned off for this deployment, so they do not run.'],
      },
    };
    render(<MeetingPlaybookPanel item={item} canChoose isLive onApply={onApply} client={clientWith(OPTIONS)} />);
    expect(screen.getByText(/chosen when the Virtual Participant was set up/)).toBeInTheDocument();
    expect(
      screen.getByText(/1 whiteboard \(Sprint backlog\); live guidance: Actions without an owner/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Fact checks are turned off/)).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('remove-playbook'));
    fireEvent.click(await screen.findByRole('checkbox', { name: /delete the whiteboards it made/i }));
    fireEvent.click(screen.getByTestId('confirm-remove-playbook'));
    await waitFor(() =>
      expect(onApply).toHaveBeenCalledWith({ SkillId: null, DeleteWhiteboards: true, ExpectedPlaybookUpdatedAt: '' }),
    );
  });

  it('shows someone who may not choose which playbook runs, without the controls', () => {
    const item = { ...ITEM, playbook: { SkillId: 'retrospective', DisplayName: 'Retrospective', Origin: 'chosen' } };
    render(<MeetingPlaybookPanel item={item} onApply={vi.fn()} client={clientWith(OPTIONS)} />);
    expect(screen.getByText('Retrospective')).toBeInTheDocument();
    expect(screen.queryByTestId('choose-playbook')).toBeNull();
    expect(screen.queryByTestId('remove-playbook')).toBeNull();
  });

  it('tells someone who may not choose that the meeting runs none, and who chooses', () => {
    render(<MeetingPlaybookPanel item={ITEM} onApply={vi.fn()} client={clientWith(OPTIONS)} />);
    expect(screen.getByText(/No playbook/)).toBeInTheDocument();
    expect(screen.getByTestId('playbook-chosen-by')).toHaveTextContent('owner or an Admin chooses');
    expect(screen.queryByTestId('choose-playbook')).toBeNull();
  });

  it('says why a playbook chosen for the meeting was not applied', () => {
    const item = {
      ...ITEM,
      playbook: { Requested: 'gone', Notes: ['The playbook “gone” chosen for this meeting no longer exists.'] },
    };
    render(<MeetingPlaybookPanel item={item} canChoose isLive onApply={vi.fn()} client={clientWith(OPTIONS)} />);
    expect(screen.getByText(/no longer exists/)).toBeInTheDocument();
    expect(screen.getByText(/No playbook/)).toBeInTheDocument();
  });

  it('offers no new playbook once the meeting has ended', async () => {
    render(
      <MeetingPlaybookPanel item={ITEM} canChoose isLive={false} onApply={vi.fn()} client={clientWith(OPTIONS)} />,
    );
    expect(screen.getByTestId('choose-playbook')).toBeDisabled();
    expect(screen.getByText('A playbook applies to a meeting in progress.')).toBeInTheDocument();
  });

  it('says a playbook was applied partly, and what of it the meeting did not get', async () => {
    const stored = {
      Playbook: { SkillId: 'sprint-planning', Shortfalls: ['the whiteboard “Sprint plan” was not made'] },
    };
    const onApply = vi.fn(async () => ({ ok: true, stored }));
    render(<MeetingPlaybookPanel item={ITEM} canChoose isLive onApply={onApply} client={clientWith(OPTIONS)} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Review' }));
    const dialog = await screen.findByRole('dialog', { name: 'Choose a meeting playbook' });
    fireEvent.click(within(dialog).getByTestId('apply-playbook'));
    expect(await screen.findByText('Applied partly — The whiteboard “Sprint plan” was not made.')).toBeInTheDocument();
    expect(screen.queryByText(/^Playbook applied/)).toBeNull();
  });

  it('says a playbook applied in full was applied', () => {
    expect(appliedNotice({ Playbook: { Shortfalls: [] } })).toEqual({
      type: 'success',
      text: 'Playbook applied. Its whiteboards are on the Live tab.',
    });
    expect(appliedNotice(null).type).toBe('success');
  });

  it('sends the version the page shows, and shows the refusal of a change made meanwhile', async () => {
    const message =
      'The meeting’s playbook was changed by admin@example.com at 2026-11-29 10:15 UTC — review and apply again.';
    const onApply = vi.fn(async () => ({ ok: false, message }));
    const item = {
      ...ITEM,
      playbookUpdatedAt: '2026-11-29T10:00:00.000Z',
      playbook: { SkillId: 'sprint-planning', DisplayName: 'Sprint planning', Origin: 'chosen' },
    };
    render(<MeetingPlaybookPanel item={item} canChoose isLive onApply={onApply} client={clientWith(OPTIONS)} />);
    fireEvent.click(screen.getByTestId('choose-playbook'));
    const dialog = await screen.findByRole('dialog', { name: 'Change the meeting playbook' });
    await waitFor(() => expect(within(dialog).getByTestId('apply-playbook')).not.toBeDisabled());
    fireEvent.click(within(dialog).getByTestId('apply-playbook'));
    await waitFor(() =>
      expect(onApply).toHaveBeenCalledWith({
        SkillId: 'retrospective',
        // On a switch the whiteboards only the assistant wrote on go, unless unticked.
        DeleteWhiteboards: true,
        ExpectedPlaybookUpdatedAt: '2026-11-29T10:00:00.000Z',
      }),
    );
    expect(await within(dialog).findByText(message)).toBeInTheDocument();
  });

  it('keeps the previous playbook’s whiteboards on a switch when that is unticked', async () => {
    const onApply = vi.fn(async () => ({ ok: true }));
    const item = {
      ...ITEM,
      playbook: { SkillId: 'sprint-planning', DisplayName: 'Sprint planning', Origin: 'chosen' },
    };
    render(<MeetingPlaybookPanel item={item} canChoose isLive onApply={onApply} client={clientWith(OPTIONS)} />);
    fireEvent.click(screen.getByTestId('choose-playbook'));
    const dialog = await screen.findByRole('dialog', { name: 'Change the meeting playbook' });
    const keep = await within(dialog).findByRole('checkbox', { name: /Delete the whiteboards Sprint planning made/ });
    expect(keep).toBeChecked();
    fireEvent.click(keep);
    fireEvent.click(within(dialog).getByTestId('apply-playbook'));
    await waitFor(() => expect(onApply.mock.calls[0][0].DeleteWhiteboards).toBe(false));
  });
});

describe('MeetingPlaybookPanel while someone else changes the playbook', () => {
  const RUNNING = {
    ...ITEM,
    playbookUpdatedAt: '2026-11-29T04:26:00.000Z',
    playbook: { SkillId: 'sprint-planning', DisplayName: 'Sprint planning', Origin: 'chosen' },
  };
  const SWITCHED = {
    ...RUNNING,
    playbookUpdatedAt: '2026-11-29T04:27:00.000Z',
    playbook: { SkillId: 'retrospective', DisplayName: 'Retrospective', Origin: 'chosen' },
  };
  const CHANGED_OPTIONS = { ...OPTIONS, LastChange: { At: SWITCHED.playbookUpdatedAt, By: 'Dana Admin' } };

  it('keeps the version it was opened on, names who changed it, and applies only after a review', async () => {
    const onApply = vi.fn(async () => ({ ok: true }));
    const client = clientWith(CHANGED_OPTIONS);
    const { rerender } = render(
      <MeetingPlaybookPanel item={RUNNING} canChoose isLive onApply={onApply} client={client} />,
    );
    fireEvent.click(screen.getByTestId('choose-playbook'));
    const dialog = await screen.findByRole('dialog', { name: 'Change the meeting playbook' });
    await within(dialog).findByText('Retrospective');
    fireEvent.click(within(dialog).getByText('Retrospective'));

    rerender(<MeetingPlaybookPanel item={SWITCHED} canChoose isLive onApply={onApply} client={client} />);
    const changed = await within(dialog).findByTestId('playbook-changed-while-open');
    await waitFor(() => expect(changed).toHaveTextContent('Changed by Dana Admin at'));
    expect(changed).toHaveTextContent('It now runs Retrospective.');
    // Still the dialog it was opened as: Sprint planning is the current one.
    expect(within(dialog).getByText(/Delete the whiteboards Sprint planning made/)).toBeInTheDocument();
    expect(within(dialog).getByTestId('apply-playbook')).toBeDisabled();
    expect(onApply).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByTestId('review-playbook-change'));
    expect(within(dialog).queryByTestId('playbook-changed-while-open')).toBeNull();
    // Retrospective is now the current one, so another must be chosen deliberately.
    expect(within(dialog).getByTestId('apply-playbook')).toBeDisabled();
    fireEvent.click(within(dialog).getByText('Sprint planning'));
    fireEvent.click(within(dialog).getByTestId('apply-playbook'));
    await waitFor(() =>
      expect(onApply).toHaveBeenCalledWith({
        SkillId: 'sprint-planning',
        DeleteWhiteboards: true,
        ExpectedPlaybookUpdatedAt: SWITCHED.playbookUpdatedAt,
      }),
    );
  });

  it('sends the version it was opened on when the change reaches the server first', async () => {
    const onApply = vi.fn(async () => ({ ok: false, message: 'changed by Dana Admin' }));
    render(<MeetingPlaybookPanel item={RUNNING} canChoose isLive onApply={onApply} client={clientWith(OPTIONS)} />);
    fireEvent.click(screen.getByTestId('choose-playbook'));
    const dialog = await screen.findByRole('dialog', { name: 'Change the meeting playbook' });
    await within(dialog).findByText('Retrospective');
    fireEvent.click(within(dialog).getByText('Retrospective'));
    fireEvent.click(within(dialog).getByTestId('apply-playbook'));
    await waitFor(() =>
      expect(onApply).toHaveBeenCalledWith(
        expect.objectContaining({ ExpectedPlaybookUpdatedAt: RUNNING.playbookUpdatedAt }),
      ),
    );
    expect(await within(dialog).findByText('changed by Dana Admin')).toBeInTheDocument();
  });

  it('holds a removal until a change made while its dialog was open is reviewed', async () => {
    const onApply = vi.fn(async () => ({ ok: true }));
    const client = clientWith(CHANGED_OPTIONS);
    const { rerender } = render(
      <MeetingPlaybookPanel item={RUNNING} canChoose isLive onApply={onApply} client={client} />,
    );
    fireEvent.click(screen.getByTestId('remove-playbook'));
    rerender(<MeetingPlaybookPanel item={SWITCHED} canChoose isLive onApply={onApply} client={client} />);
    expect(await screen.findByTestId('playbook-changed-while-open')).toHaveTextContent('It now runs Retrospective.');
    expect(screen.getByTestId('confirm-remove-playbook')).toBeDisabled();
    fireEvent.click(screen.getByTestId('review-playbook-change'));
    fireEvent.click(screen.getByTestId('confirm-remove-playbook'));
    await waitFor(() =>
      expect(onApply).toHaveBeenCalledWith({
        SkillId: null,
        DeleteWhiteboards: false,
        ExpectedPlaybookUpdatedAt: SWITCHED.playbookUpdatedAt,
      }),
    );
  });

  it('names the whiteboards an apply would not make for the limit, before Apply', async () => {
    const options = {
      ...OPTIONS,
      Deployment: { maxWhiteboards: 5 },
      Playbooks: [
        SPRINT,
        { ...RETRO, WhiteboardsNotMade: ['Retrospective', 'Themes'], WhiteboardsNotMadeOnSwitch: ['Themes'] },
      ],
    };
    render(<MeetingPlaybookPanel item={RUNNING} canChoose isLive onApply={vi.fn()} client={clientWith(options)} />);
    fireEvent.click(screen.getByTestId('choose-playbook'));
    const dialog = await screen.findByRole('dialog', { name: 'Change the meeting playbook' });
    await within(dialog).findByText('Retrospective');
    fireEvent.click(within(dialog).getByText('Retrospective'));
    // Switching deletes Sprint planning's untouched boards by default: one still does not fit.
    expect(within(dialog).getByTestId('playbook-whiteboard-limit')).toHaveTextContent(
      'This meeting can have at most 5 whiteboards, so applying it would not make “Themes”.',
    );
    fireEvent.click(within(dialog).getByRole('checkbox', { name: /Delete the whiteboards Sprint planning made/ }));
    expect(within(dialog).getByTestId('playbook-whiteboard-limit')).toHaveTextContent(
      'would not make “Retrospective”, “Themes”.',
    );
    fireEvent.click(within(dialog).getByText('Sprint planning'));
    expect(within(dialog).queryByTestId('playbook-whiteboard-limit')).toBeNull();
  });

  it("names the assistant's default whiteboard an apply deletes, before Apply", async () => {
    const options = {
      ...OPTIONS,
      Playbooks: [{ ...SPRINT, WhiteboardsReplaced: ['Decisions and open questions'] }, RETRO],
    };
    render(<MeetingPlaybookPanel item={ITEM} canChoose isLive onApply={vi.fn()} client={clientWith(options)} />);
    fireEvent.click(await screen.findByTestId('choose-playbook'));
    const dialog = await screen.findByRole('dialog', { name: 'Choose a meeting playbook' });
    await within(dialog).findAllByText('Sprint planning');
    expect(within(dialog).getByTestId('playbook-replaces-default')).toHaveTextContent(
      'Applying it deletes “Decisions and open questions”',
    );
    fireEvent.click(within(dialog).getByText('Retrospective'));
    expect(within(dialog).queryByTestId('playbook-replaces-default')).toBeNull();
  });
});

describe('MeetingPlaybookPanel reads the options again', () => {
  it('each time a dialog opens, so the whiteboard limit warning is current', async () => {
    const client = clientWith(OPTIONS);
    render(<MeetingPlaybookPanel item={ITEM} canChoose isLive onApply={vi.fn()} client={client} />);
    await waitFor(() => expect(client.graphql).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByTestId('choose-playbook'));
    await waitFor(() => expect(client.graphql).toHaveBeenCalledTimes(2));
  });
});

describe('MeetingPlaybookPanel during its own apply', () => {
  it('does not take the version its own apply brings for someone else’s change', async () => {
    let finish;
    const onApply = vi.fn(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const before = { ...ITEM, playbookUpdatedAt: '2026-11-29T04:26:00.000Z', playbook: null };
    const after = {
      ...before,
      playbookUpdatedAt: '2026-11-29T04:27:00.000Z',
      playbook: { SkillId: 'retrospective', DisplayName: 'Retrospective', Origin: 'chosen' },
    };
    const client = clientWith(OPTIONS);
    const { rerender } = render(
      <MeetingPlaybookPanel item={before} canChoose isLive onApply={onApply} client={client} />,
    );
    fireEvent.click(screen.getByTestId('choose-playbook'));
    const dialog = await screen.findByRole('dialog', { name: 'Choose a meeting playbook' });
    await within(dialog).findByText('Retrospective');
    fireEvent.click(within(dialog).getByText('Retrospective'));
    fireEvent.click(within(dialog).getByTestId('apply-playbook'));
    // The meeting's update arrives before the apply's answer.
    rerender(<MeetingPlaybookPanel item={after} canChoose isLive onApply={onApply} client={client} />);
    expect(within(dialog).queryByTestId('playbook-changed-while-open')).toBeNull();
    finish({ ok: true, stored: {} });
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Choose a meeting playbook' })).toBeNull());
  });
});
