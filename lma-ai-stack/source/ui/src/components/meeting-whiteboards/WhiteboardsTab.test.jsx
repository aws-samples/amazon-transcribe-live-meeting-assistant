/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The whiteboards (on the Live tab) show each panel with who it belongs to, send every
 * change from the version it shows with the whole panel list (Source only on
 * a panel handed to the assistant), and say plainly when the whiteboard has
 * moved on, with a way to reload it.
 */
import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';

import WhiteboardsTab, { emptyText, endedHint } from './WhiteboardsTab';

vi.mock('./MermaidDiagram', () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ text }) => <pre data-testid="diagram">{text}</pre>,
}));

const BOARD = {
  CallId: 'call-1',
  WhiteboardId: 'wb1',
  Title: 'Launch plan',
  Template: 'decisions',
  Instructions: '',
  AssistantUpdates: true,
  Version: 4,
  CreatedAt: '2026-11-20T10:00:00Z',
  UpdatedAt: '2026-11-20T10:05:00Z',
  UpdatedBy: 'LMA assistant',
  Panels: [
    {
      PanelId: 'decisions',
      Title: 'Decisions',
      Kind: 'markdown',
      Content: '- Ship in **March**',
      Source: 'assistant',
      UpdatedBy: 'LMA assistant',
      UpdatedAt: '2026-11-20T10:05:00Z',
    },
    {
      PanelId: 'notes',
      Title: 'Notes',
      Kind: 'markdown',
      Content: 'My notes',
      Source: 'user',
      UpdatedBy: 'bob@example.com',
      UpdatedAt: '2026-11-20T10:04:00Z',
    },
    {
      PanelId: 'flow',
      Title: 'Flow',
      Kind: 'mermaid',
      Content: 'flowchart TD\n  a-->b',
      Source: 'assistant',
      UpdatedAt: '2026-11-20T10:05:00Z',
    },
  ],
};

const stateWith = (overrides = {}) => ({
  items: [BOARD],
  whiteboardsEnabled: true,
  assistantAvailable: true,
  maxWhiteboards: 5,
  writable: true,
  loading: false,
  error: null,
  create: vi.fn().mockResolvedValue({ error: null, conflict: false, board: { WhiteboardId: 'wb2' } }),
  update: vi.fn().mockResolvedValue({ error: null, conflict: false }),
  remove: vi.fn().mockResolvedValue({ error: null, conflict: false }),
  reloadBoard: vi.fn().mockResolvedValue(null),
  remember: vi.fn(),
  readVersion: vi.fn(),
  listVersions: vi.fn().mockResolvedValue({ items: [], nextToken: null }),
  setAssistantEnabled: vi.fn().mockResolvedValue(null),
  requestUpdate: vi.fn().mockResolvedValue({ error: null, message: 'Updated 1 whiteboard.' }),
  ...overrides,
});

describe('WhiteboardsTab', () => {
  it('shows each panel with who it belongs to, Markdown rendered and diagrams drawn', () => {
    render(<WhiteboardsTab whiteboards={stateWith()} />);
    expect(screen.getByText('Launch plan')).toBeTruthy();
    expect(screen.getByText('March').tagName).toBe('STRONG');
    expect(screen.getAllByText('Assistant').length).toBe(2);
    expect(screen.getByText('Edited by bob@example.com')).toBeTruthy();
    expect(screen.getByTestId('diagram').textContent).toContain('flowchart TD');
  });

  it('saves an edit from the version shown, with the whole panel list and no Source', async () => {
    const state = stateWith();
    render(<WhiteboardsTab whiteboards={state} />);
    fireEvent.click(screen.getByRole('button', { name: 'Edit Decisions' }));
    const content = screen.getByLabelText('Panel content');
    fireEvent.change(content.querySelector('textarea') || content, { target: { value: '- Ship in April' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(state.update).toHaveBeenCalledTimes(1));
    const [board, change] = state.update.mock.calls[0];
    expect(board.Version).toBe(4);
    expect(change.Panels.map((p) => p.PanelId)).toEqual(['decisions', 'notes', 'flow']);
    expect(change.Panels[0]).toEqual({
      PanelId: 'decisions',
      Title: 'Decisions',
      Kind: 'markdown',
      Content: '- Ship in April',
    });
    expect(change.Panels.some((p) => 'Source' in p)).toBe(false);
  });

  it('hands one panel back to the assistant', async () => {
    const state = stateWith();
    render(<WhiteboardsTab whiteboards={state} />);
    fireEvent.click(screen.getByRole('button', { name: 'More actions for Notes' }));
    fireEvent.click(screen.getByText('Let the assistant update this panel'));
    await waitFor(() => expect(state.update).toHaveBeenCalledTimes(1));
    const panels = state.update.mock.calls[0][1].Panels;
    expect(panels.find((p) => p.PanelId === 'notes').Source).toBe('assistant');
    expect(panels.filter((p) => 'Source' in p).length).toBe(1);
  });

  it('says when the whiteboard moved on, and reloads it', async () => {
    const state = stateWith({
      update: vi.fn().mockResolvedValue({
        error: 'Someone else changed this whiteboard after you opened it. Reload it to see their change.',
        conflict: true,
      }),
    });
    render(<WhiteboardsTab whiteboards={state} />);
    fireEvent.click(screen.getByRole('button', { name: 'More actions for Notes' }));
    fireEvent.click(screen.getByText('Move up'));
    expect(await screen.findAllByText(/Someone else changed this whiteboard/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
    await waitFor(() => expect(state.reloadBoard).toHaveBeenCalledWith('wb1'));
  });

  const editNotes = (text) => {
    fireEvent.click(screen.getByRole('button', { name: 'Edit Notes' }));
    const content = screen.getByLabelText('Panel content');
    fireEvent.change(content.querySelector('textarea') || content, { target: { value: text } });
  };
  // The whiteboard as another editor left it: their version of one panel, one version on.
  const changed = (panelId, content, by = 'ana@example.com') => ({
    ...BOARD,
    Version: 5,
    Panels: BOARD.Panels.map((p) =>
      p.PanelId === panelId ? { ...p, Content: content, Source: 'user', UpdatedBy: by } : p,
    ),
  });

  it('never saves over a change another editor made to the same panel, and shows both', async () => {
    const state = stateWith();
    const { rerender } = render(<WhiteboardsTab whiteboards={state} />);
    editNotes('My notes, and mine');
    // Their save reaches the page while this editor is open.
    rerender(<WhiteboardsTab whiteboards={{ ...state, items: [changed('notes', 'Their notes')] }} />);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    const conflict = await screen.findByTestId('whiteboard-panel-conflict');
    expect(state.update).not.toHaveBeenCalled();
    expect(conflict.textContent).toContain('Their notes');
    expect(conflict.textContent).toContain('My notes, and mine');
    expect(conflict.textContent).toContain('ana@example.com saved');
  });

  it('keeps their version when asked, saving nothing', async () => {
    const state = stateWith();
    const { rerender } = render(<WhiteboardsTab whiteboards={state} />);
    editNotes('Mine');
    const theirs = { ...state, items: [changed('notes', 'Their notes')] };
    rerender(<WhiteboardsTab whiteboards={theirs} />);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Keep theirs' }));
    expect(state.update).not.toHaveBeenCalled();
    expect(screen.queryByLabelText('Panel content')).toBeNull();
    expect(screen.getByText('Their notes')).toBeTruthy();
  });

  it('re-applies this edit over theirs, from their version, when asked', async () => {
    const state = stateWith();
    const { rerender } = render(<WhiteboardsTab whiteboards={state} />);
    editNotes('Mine');
    const theirs = { ...state, items: [changed('notes', 'Their notes')] };
    rerender(<WhiteboardsTab whiteboards={theirs} />);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Reload and re-apply mine' }));
    await waitFor(() => expect(state.update).toHaveBeenCalledTimes(1));
    const [sent, change] = state.update.mock.calls[0];
    expect(sent.Version).toBe(5);
    expect(change.Panels.find((p) => p.PanelId === 'notes').Content).toBe('Mine');
  });

  it('saves without asking when only another panel changed, keeping that change', async () => {
    const state = stateWith();
    const { rerender } = render(<WhiteboardsTab whiteboards={state} />);
    editNotes('Mine');
    rerender(<WhiteboardsTab whiteboards={{ ...state, items: [changed('decisions', '- Ship in May')] }} />);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(state.update).toHaveBeenCalledTimes(1));
    const [sent, change] = state.update.mock.calls[0];
    expect(sent.Version).toBe(5);
    expect(change.Panels.find((p) => p.PanelId === 'decisions').Content).toBe('- Ship in May');
    expect(change.Panels.find((p) => p.PanelId === 'notes').Content).toBe('Mine');
    expect(screen.queryByTestId('whiteboard-panel-conflict')).toBeNull();
  });

  it('says the save failed, and frees the editor, when the whiteboard cannot be read again', async () => {
    const state = stateWith({
      update: vi.fn().mockResolvedValue({ error: 'changed', conflict: true }),
      readVersion: vi.fn().mockRejectedValue(new Error('network')),
    });
    render(<WhiteboardsTab whiteboards={state} />);
    editNotes('Mine');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText('The panel could not be saved. Try again.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Cancel' }).disabled).toBe(false);
  });

  it('reads the whiteboard again when a save races another, and asks if the panel changed', async () => {
    const state = stateWith({
      update: vi.fn().mockResolvedValue({ error: 'changed', conflict: true }),
      readVersion: vi.fn(async () => changed('notes', 'Saved a moment before')),
    });
    render(<WhiteboardsTab whiteboards={state} />);
    editNotes('Mine');
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    const conflict = await screen.findByTestId('whiteboard-panel-conflict');
    expect(state.readVersion).toHaveBeenCalledWith('wb1');
    expect(conflict.textContent).toContain('Saved a moment before');
    expect(state.update).toHaveBeenCalledTimes(1);
    // The copy read again is the page's now, and a re-apply starts from it.
    expect(state.remember).toHaveBeenCalledWith(expect.objectContaining({ Version: 5 }));
    state.update.mockResolvedValue({ error: null, conflict: false });
    fireEvent.click(screen.getByRole('button', { name: 'Reload and re-apply mine' }));
    await waitFor(() => expect(state.update).toHaveBeenCalledTimes(2));
    const [sent, change] = state.update.mock.calls[1];
    expect(sent.Version).toBe(5);
    expect(change.Panels.find((p) => p.PanelId === 'notes').Content).toBe('Mine');
  });

  it('offers no changes to someone who cannot change the meeting', () => {
    render(<WhiteboardsTab whiteboards={stateWith()} readOnly />);
    expect(screen.queryByRole('button', { name: 'Edit Decisions' })).toBeNull();
    expect(screen.queryByText('New whiteboard')).toBeNull();
    expect(screen.queryByText(/Assistant keeps whiteboards updated/)).toBeNull();
  });

  it('turns the assistant on for the meeting and updates on request', async () => {
    const state = stateWith({ whiteboardsEnabled: false });
    render(<WhiteboardsTab whiteboards={state} />);
    expect(screen.queryByRole('button', { name: 'Update now' })).toBeNull();
    fireEvent.click(screen.getByText(/Assistant keeps whiteboards updated/));
    await waitFor(() => expect(state.setAssistantEnabled).toHaveBeenCalledWith(true));
    fireEvent.click(await screen.findByRole('button', { name: 'Update now' }));
    expect(await screen.findByText('Updated 1 whiteboard.')).toBeTruthy();
  });

  it('shows the switch as stored even while the page still holds the earlier value', async () => {
    const state = stateWith({ whiteboardsEnabled: false });
    const { rerender } = render(<WhiteboardsTab whiteboards={state} assistantEnabled={false} meetingEnded />);
    const toggle = () => screen.getByRole('checkbox', { name: /Assistant keeps whiteboards updated/ });
    expect(toggle().checked).toBe(false);
    expect(toggle().disabled).toBe(false);
    fireEvent.click(toggle());
    await waitFor(() => expect(state.setAssistantEnabled).toHaveBeenCalledWith(true));
    // The page's copy of the meeting has not moved yet.
    rerender(
      <WhiteboardsTab whiteboards={{ ...state, whiteboardsEnabled: true }} assistantEnabled={false} meetingEnded />,
    );
    await waitFor(() => expect(toggle().checked).toBe(true));
    expect(screen.getByRole('button', { name: 'Update now' })).toBeTruthy();
    // Then another page turns it off, and this page's copy follows.
    rerender(<WhiteboardsTab whiteboards={{ ...state, whiteboardsEnabled: true }} assistantEnabled meetingEnded />);
    rerender(
      <WhiteboardsTab whiteboards={{ ...state, whiteboardsEnabled: true }} assistantEnabled={false} meetingEnded />,
    );
    await waitFor(() => expect(toggle().checked).toBe(false));
  });

  it('keeps the switch as it was when the change is refused', async () => {
    const state = stateWith({ setAssistantEnabled: vi.fn().mockResolvedValue('Not allowed.') });
    render(<WhiteboardsTab whiteboards={state} assistantEnabled={false} />);
    fireEvent.click(screen.getByRole('checkbox', { name: /Assistant keeps whiteboards updated/ }));
    expect(await screen.findByText('Not allowed.')).toBeTruthy();
    expect(screen.getByRole('checkbox', { name: /Assistant keeps whiteboards updated/ }).checked).toBe(false);
  });

  it('says what the switch does once the meeting has ended', () => {
    const { rerender } = render(<WhiteboardsTab whiteboards={stateWith()} />);
    expect(screen.queryByText(/no longer updates its whiteboards by itself/)).toBeNull();
    rerender(<WhiteboardsTab whiteboards={stateWith()} meetingEnded />);
    expect(screen.getByText(/no longer updates its whiteboards by itself/)).toBeTruthy();
  });

  it('says an update that outlasts the request is still on its way, not that it failed', async () => {
    const pending = 'The update is taking longer than usual. Its changes appear here as soon as it finishes.';
    const state = stateWith({
      requestUpdate: vi.fn().mockResolvedValue({ error: null, pending: true, message: pending }),
    });
    render(<WhiteboardsTab whiteboards={state} />);
    fireEvent.click(screen.getByRole('button', { name: 'Update now' }));
    expect(await screen.findByText(pending)).toBeTruthy();
  });

  it('hides the switch when the deployment turned the assistant off', () => {
    render(<WhiteboardsTab whiteboards={stateWith({ assistantAvailable: false })} />);
    expect(screen.queryByText(/Assistant keeps whiteboards updated/)).toBeNull();
    expect(screen.getByRole('button', { name: 'New whiteboard' })).toBeTruthy();
  });

  it('says the whiteboards went with the transcript, and offers nothing to change', () => {
    render(<WhiteboardsTab whiteboards={stateWith({ items: [], writable: false })} />);
    expect(screen.getByText(/transcript has been deleted/)).toBeTruthy();
    expect(screen.queryByText('New whiteboard')).toBeNull();
  });

  it('makes a whiteboard from a template', async () => {
    const state = stateWith({ items: [] });
    render(<WhiteboardsTab whiteboards={state} />);
    fireEvent.click(screen.getByRole('button', { name: 'New whiteboard' }));
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(state.create).toHaveBeenCalledTimes(1));
    expect(state.create.mock.calls[0][0]).toEqual({
      Title: '',
      Template: 'decisions',
      Instructions: '',
      AssistantUpdates: true,
    });
  });
});

describe('what the whiteboards say when there is nothing to show', () => {
  it('says what to do, for the switch as it is', () => {
    const base = { canChange: true, assistantAvailable: true, meetingEnded: false };
    expect(emptyText({ ...base, enabled: true })).toMatch(/The assistant makes one once enough has been said/);
    expect(emptyText({ ...base, enabled: false })).toMatch(/turn on the switch above/);
    expect(emptyText({ ...base, enabled: true, meetingEnded: true })).toMatch(/or use Update now/);
    expect(emptyText({ ...base, enabled: false, meetingEnded: true })).toMatch(
      /turn on the switch above and use Update now/,
    );
    expect(emptyText({ ...base, assistantAvailable: false, enabled: false })).toBe(
      'No whiteboards yet. Make one with New whiteboard.',
    );
    expect(emptyText({ ...base, canChange: false, enabled: true })).toBe('No whiteboards yet.');
  });

  it('names Update now after the meeting only while the switch is on', () => {
    expect(endedHint(true)).toMatch(/Update now updates them from the whole transcript/);
    expect(endedHint(false)).toMatch(/Turn the switch on.*whole transcript/);
  });
});

describe('WhiteboardsTab tells the page which whiteboard is shown', () => {
  const two = () => stateWith({ items: [BOARD, { ...BOARD, WhiteboardId: 'wb2', Title: 'Risks' }] });

  it('reports the whiteboard it shows without a choice while it is the tab in view', () => {
    const onSelect = vi.fn();
    render(<WhiteboardsTab whiteboards={two()} onSelect={onSelect} visible />);
    expect(onSelect).toHaveBeenCalledWith('wb1');
  });

  it('reports nothing while hidden until a whiteboard is chosen', () => {
    const onSelect = vi.fn();
    const { rerender } = render(<WhiteboardsTab whiteboards={two()} onSelect={onSelect} />);
    expect(onSelect).not.toHaveBeenCalled();
    rerender(<WhiteboardsTab whiteboards={two()} onSelect={onSelect} visible />);
    expect(onSelect).toHaveBeenCalledWith('wb1');
  });
});
