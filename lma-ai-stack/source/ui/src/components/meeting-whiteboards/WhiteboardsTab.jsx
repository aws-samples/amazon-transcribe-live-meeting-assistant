/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/* eslint-disable react/prop-types */
import React, { useEffect, useRef, useState } from 'react';
import {
  Alert,
  Badge,
  Box,
  Button,
  ButtonDropdown,
  Container,
  FormField,
  Header,
  Input,
  Modal,
  Select,
  SegmentedControl,
  SpaceBetween,
  Textarea,
  Toggle,
} from '@cloudscape-design/components';

import WhiteboardPanel from './WhiteboardPanel';
import WhiteboardVersions from './WhiteboardVersions';
import './WhiteboardsTab.css';
import {
  DEFAULT_TEMPLATE,
  KIND_MARKDOWN,
  KIND_MERMAID,
  LIMITS,
  TEMPLATES,
  withPanelAdded,
  withPanelEdited,
  withPanelHandedBack,
  withPanelMoved,
  withPanelRemoved,
} from './whiteboard-model';

const INSTRUCTIONS_HINT =
  'What the assistant should keep on this whiteboard, for example: track the pricing options discussed.';
const TAB_DESCRIPTION =
  'Named panels the assistant keeps up to date during the meeting, and anyone who can change the meeting can ' +
  'edit. Shown in LMA only.';
/** What the tab says under the switch once the meeting has ended, by the switch's position. */
export const endedHint = (enabled) =>
  enabled
    ? 'This meeting has ended, so the assistant no longer updates its whiteboards by itself. ' +
      'Update now updates them from the whole transcript.'
    : 'This meeting has ended, so the assistant no longer updates its whiteboards by itself. ' +
      'Turn the switch on to update them once from the whole transcript with Update now.';

/** What the tab says when the meeting has no whiteboard, for what the viewer can do. */
export const emptyText = ({ canChange, assistantAvailable, enabled, meetingEnded }) => {
  if (!canChange) return 'No whiteboards yet.';
  if (!assistantAvailable) return 'No whiteboards yet. Make one with New whiteboard.';
  if (enabled && !meetingEnded) {
    return 'No whiteboards yet. The assistant makes one once enough has been said, or make one with New whiteboard.';
  }
  if (enabled) return 'No whiteboards yet. Make one with New whiteboard, or use Update now.';
  if (meetingEnded)
    return 'No whiteboards yet. Make one with New whiteboard, or turn on the switch above and use Update now.';
  return 'No whiteboards yet. Make one with New whiteboard, or turn on the switch above and the assistant makes one.';
};

const templateOption = (template) => ({
  value: template.name,
  label: template.label,
  description: template.description,
});

/** The modal that makes a whiteboard. */
const NewWhiteboardModal = ({ visible, onDismiss, onCreate, assistantAvailable }) => {
  const [title, setTitle] = useState('');
  const [template, setTemplate] = useState(templateOption(TEMPLATES[0]));
  const [instructions, setInstructions] = useState('');
  const [assistant, setAssistant] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!visible) return;
    setTitle('');
    setTemplate(templateOption(TEMPLATES.find((t) => t.name === DEFAULT_TEMPLATE)));
    setInstructions('');
    setAssistant(true);
    setError(null);
  }, [visible]);

  const create = async () => {
    if (title.length > LIMITS.title) {
      setError(`A title is at most ${LIMITS.title} characters.`);
      return;
    }
    if (instructions.length > LIMITS.instructions) {
      setError(`Instructions are at most ${LIMITS.instructions} characters.`);
      return;
    }
    setSaving(true);
    const result = await onCreate({
      Title: title.trim(),
      Template: template.value,
      Instructions: instructions.trim(),
      AssistantUpdates: assistant,
    });
    setSaving(false);
    if (result?.error) setError(result.error);
    else onDismiss(result?.board);
  };

  return (
    <Modal
      visible={visible}
      onDismiss={() => onDismiss()}
      header="New whiteboard"
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={() => onDismiss()} disabled={saving}>
              Cancel
            </Button>
            <Button variant="primary" onClick={create} loading={saving}>
              Create
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        <FormField label="Title" description="Left empty, the template's name is used.">
          <Input value={title} onChange={({ detail }) => setTitle(detail.value)} ariaLabel="Whiteboard title" />
        </FormField>
        <FormField label="Template">
          <Select
            selectedOption={template}
            onChange={({ detail }) => setTemplate(detail.selectedOption)}
            options={TEMPLATES.map(templateOption)}
            ariaLabel="Template"
          />
        </FormField>
        <FormField
          label="Instructions for the assistant (optional)"
          description={INSTRUCTIONS_HINT}
          constraintText={`At most ${LIMITS.instructions} characters.`}
        >
          <Textarea value={instructions} rows={3} onChange={({ detail }) => setInstructions(detail.value)} />
        </FormField>
        <Toggle checked={assistant} onChange={({ detail }) => setAssistant(detail.checked)}>
          Assistant keeps this whiteboard updated
        </Toggle>
        {!assistantAvailable && (
          <Box variant="small" color="text-status-inactive">
            The assistant&apos;s updates are turned off for this deployment, so the whiteboard is edited by hand.
          </Box>
        )}
        {error && <Alert type="error">{error}</Alert>}
      </SpaceBetween>
    </Modal>
  );
};

/** A modal that asks for one text: a title, instructions or a new panel's title. */
const TextModal = ({ visible, header, label, initial, limit, multiline, confirmText, onDismiss, onConfirm }) => {
  const [value, setValue] = useState(initial || '');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  useEffect(() => {
    if (visible) {
      setValue(initial || '');
      setError(null);
    }
  }, [visible, initial]);
  const confirm = async () => {
    if (value.length > limit) {
      setError(`At most ${limit} characters.`);
      return;
    }
    setSaving(true);
    const result = await onConfirm(value.trim());
    setSaving(false);
    if (result?.error) setError(result.error);
    else onDismiss();
  };
  const Field = multiline ? Textarea : Input;
  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      header={header}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss} disabled={saving}>
              Cancel
            </Button>
            <Button variant="primary" onClick={confirm} loading={saving}>
              {confirmText || 'Save'}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="s">
        <FormField label={label} constraintText={`At most ${limit} characters.`}>
          <Field value={value} onChange={({ detail }) => setValue(detail.value)} ariaLabel={label} />
        </FormField>
        {error && <Alert type="error">{error}</Alert>}
      </SpaceBetween>
    </Modal>
  );
};

/** One whiteboard: its header and menu, and its panels in two columns. */
const WhiteboardView = ({ board, readOnly, whiteboards, onAskAboutPanel = undefined, highlightPanelId = null }) => {
  const [dialog, setDialog] = useState(null);
  const [error, setError] = useState(null);
  const [conflict, setConflict] = useState(false);
  const latestRead = useRef(null);
  const panels = board.Panels || [];
  const assistantOn = board.AssistantUpdates !== false;

  const apply = async (change) => {
    const result = await whiteboards.update(board, change);
    setError(result.error);
    setConflict(result.conflict);
    return result;
  };
  const reload = async () => {
    const message = await whiteboards.reloadBoard(board.WhiteboardId);
    setError(message);
    setConflict(false);
  };

  // One panel's edit, made against the panel as it was when editing began
  // (`opened`). A change to another panel meanwhile is kept: the edit is
  // applied to the newest whiteboard, read again after a conflict. A change to
  // this panel is never written over without asking: `changedPanel` is
  // returned instead, for the editor to show.
  const savePanel = async (panelId, change, { opened } = {}) => {
    const held = whiteboards.items.find((b) => b.WhiteboardId === board.WhiteboardId) || board;
    // The newest copy: the page's, or one this editor read again after a conflict.
    let current = latestRead.current && latestRead.current.Version > held.Version ? latestRead.current : held;
    for (let attempt = 0; attempt < 3; attempt += 1) {
      const now = (current.Panels || []).find((p) => p.PanelId === panelId);
      if (!now) return { error: 'This panel was removed while you were editing it.' };
      if (opened && (now.Title !== opened.Title || (now.Content || '') !== (opened.Content || ''))) {
        return { changedPanel: now };
      }
      // eslint-disable-next-line no-await-in-loop
      const result = await whiteboards.update(current, { Panels: withPanelEdited(current.Panels, panelId, change) });
      if (!result.conflict) {
        setError(result.error);
        setConflict(false);
        return result;
      }
      let fresh;
      try {
        // eslint-disable-next-line no-await-in-loop
        fresh = await whiteboards.readVersion(board.WhiteboardId);
      } catch (err) {
        return { error: 'The panel could not be saved. Try again.' };
      }
      if (!fresh) return { error: 'This whiteboard no longer exists.' };
      // Kept, so the page shows it at once, and the next save starts from it.
      latestRead.current = fresh;
      whiteboards.remember?.(fresh);
      current = fresh;
    }
    return { error: 'Someone kept changing this whiteboard. Try saving again in a moment.' };
  };

  const onMenu = ({ detail }) => {
    if (detail.id === 'assistant') {
      apply({ AssistantUpdates: !assistantOn });
      return;
    }
    setDialog(detail.id);
  };

  const close = () => setDialog(null);
  const panelLimitReached = panels.length >= LIMITS.panels;

  return (
    <Container
      header={
        <Header
          variant="h2"
          description={
            <SpaceBetween direction="horizontal" size="xs">
              <span>Version {board.Version}</span>
              {board.UpdatedAt && <span>updated {new Date(board.UpdatedAt).toLocaleString()}</span>}
              {board.UpdatedBy && <span>by {board.UpdatedBy}</span>}
              {!assistantOn && <Badge color="grey">Assistant updates off</Badge>}
            </SpaceBetween>
          }
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button onClick={() => setDialog('versions')}>Versions</Button>
              {!readOnly && (
                <ButtonDropdown
                  onItemClick={onMenu}
                  expandToViewport
                  items={[
                    { id: 'addMarkdown', text: 'Add a Markdown panel', disabled: panelLimitReached },
                    { id: 'addDiagram', text: 'Add a diagram panel', disabled: panelLimitReached },
                    { id: 'rename', text: 'Rename' },
                    { id: 'instructions', text: 'Instructions for the assistant' },
                    {
                      id: 'assistant',
                      text: assistantOn ? 'Stop the assistant updating it' : 'Let the assistant update it',
                    },
                    { id: 'delete', text: 'Delete whiteboard' },
                  ]}
                >
                  Actions
                </ButtonDropdown>
              )}
            </SpaceBetween>
          }
        >
          {board.Title}
        </Header>
      }
    >
      <SpaceBetween size="m">
        {board.Instructions && (
          <Box variant="small" color="text-status-inactive">
            Instructions: {board.Instructions}
          </Box>
        )}
        {error && (
          <Alert
            type={conflict ? 'warning' : 'error'}
            action={conflict ? <Button onClick={reload}>Reload</Button> : null}
            dismissible
            onDismiss={() => setError(null)}
          >
            {error}
          </Alert>
        )}
        {panels.length === 0 ? (
          <Box color="text-status-inactive">This whiteboard has no panels.</Box>
        ) : (
          <div className="whiteboard-panels">
            {panels.map((panel, index) => (
              <WhiteboardPanel
                key={panel.PanelId}
                panel={panel}
                isFirst={index === 0}
                isLast={index === panels.length - 1}
                readOnly={readOnly}
                assistantOn={assistantOn}
                onSave={(change, options) => savePanel(panel.PanelId, change, options)}
                onHandBack={() => apply({ Panels: withPanelHandedBack(panels, panel.PanelId) })}
                onMove={(delta) => apply({ Panels: withPanelMoved(panels, panel.PanelId, delta) })}
                onRemove={() => apply({ Panels: withPanelRemoved(panels, panel.PanelId) })}
                onAsk={onAskAboutPanel ? () => onAskAboutPanel(board, panel) : undefined}
                highlighted={highlightPanelId === panel.PanelId}
              />
            ))}
          </div>
        )}
      </SpaceBetween>

      {dialog === 'rename' && (
        <TextModal
          visible
          header="Rename whiteboard"
          label="Title"
          initial={board.Title}
          limit={LIMITS.title}
          onDismiss={close}
          onConfirm={(value) => apply({ Title: value })}
        />
      )}
      {dialog === 'instructions' && (
        <TextModal
          visible
          header="Instructions for the assistant"
          label="What the assistant should keep on this whiteboard"
          initial={board.Instructions}
          limit={LIMITS.instructions}
          multiline
          onDismiss={close}
          onConfirm={(value) => apply({ Instructions: value })}
        />
      )}
      {['addMarkdown', 'addDiagram']
        .filter((id) => dialog === id)
        .map((id) => (
          <TextModal
            key={id}
            visible
            header={id === 'addDiagram' ? 'Add a diagram panel' : 'Add a Markdown panel'}
            label="Panel title"
            initial=""
            limit={LIMITS.panelTitle}
            confirmText="Add"
            onDismiss={close}
            onConfirm={(value) =>
              value
                ? apply({
                    Panels: withPanelAdded(panels, {
                      Title: value,
                      Kind: id === 'addDiagram' ? KIND_MERMAID : KIND_MARKDOWN,
                    }),
                  })
                : { error: 'A panel needs a title.' }
            }
          />
        ))}
      {dialog === 'delete' && (
        <Modal
          visible
          onDismiss={close}
          header="Delete whiteboard"
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={close}>Cancel</Button>
                <Button
                  variant="primary"
                  onClick={async () => {
                    const result = await whiteboards.remove(board);
                    setError(result.error);
                    close();
                  }}
                >
                  Delete
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          Delete &quot;{board.Title}&quot; and every earlier version of it, for everyone who can see this meeting? This
          cannot be undone.
        </Modal>
      )}
      {dialog === 'versions' && (
        <WhiteboardVersions
          board={board}
          visible
          readOnly={readOnly}
          onDismiss={close}
          listVersions={whiteboards.listVersions}
          readVersion={whiteboards.readVersion}
          onRestore={(version) => apply({ RestoreVersion: version })}
        />
      )}
    </Container>
  );
};

/**
 * The meeting's whiteboards, on the meeting page's Live tab. `whiteboards` is use-meeting-whiteboards'
 * state, held by the page so the Live panel's status line can count them; `readOnly` is the
 * page's own rule for who may change the meeting, which the server enforces.
 * `assistantEnabled` is the meeting's switch as the page last read it; a change
 * made here is shown from the moment it is stored, and the page's copy is
 * followed again once it moves; given `onToggleAssistant` (the page's own
 * switch, shared with the Live panel's status line, which resolves to an error
 * message or null), `assistantEnabled` is shown as it is and the switch is
 * changed through it. `meetingEnded` says the meeting has ended.
 * `onSelect` is told which whiteboard is shown, so the page can offer it first
 * when something is added to a whiteboard: the one chosen here, or, while the
 * tab is the one in view (`visible`), the one it shows without a choice.
 */
const WhiteboardsTab = ({
  whiteboards,
  readOnly = false,
  assistantEnabled = undefined,
  onToggleAssistant = undefined,
  meetingEnded = false,
  selectRequest = null,
  onAskAboutPanel = undefined,
  onSelect = undefined,
  visible = false,
}) => {
  const [selectedId, setSelectedId] = useState(null);
  // A whiteboard the page asked to show (a pinned answer, the assistant's
  // change): selected, and its panel picked out for a few seconds.
  const [highlight, setHighlight] = useState(null);
  useEffect(() => {
    if (!selectRequest?.whiteboardId) return undefined;
    setSelectedId(selectRequest.whiteboardId);
    setHighlight(selectRequest.panelId || null);
    const timer = setTimeout(() => setHighlight(null), 4000);
    return () => clearTimeout(timer);
  }, [selectRequest]);
  useEffect(() => {
    if (!highlight) return;
    const element = [...document.querySelectorAll('.whiteboard-panel[data-panel-id]')].find(
      (panel) => panel.dataset.panelId === highlight,
    );
    element?.scrollIntoView?.({ behavior: 'smooth', block: 'nearest' });
  }, [highlight, selectedId]);
  const [creating, setCreating] = useState(false);
  const [updating, setUpdating] = useState(false);
  const [notice, setNotice] = useState(null);
  const [chosen, setChosen] = useState(undefined);
  useEffect(() => setChosen(undefined), [assistantEnabled]);
  const { items, writable, assistantAvailable, maxWhiteboards } = whiteboards;
  const enabled = (onToggleAssistant ? undefined : chosen) ?? assistantEnabled ?? whiteboards.whiteboardsEnabled;
  const canChange = !readOnly && writable;
  const selected = items.find((b) => b.WhiteboardId === selectedId) || items[0] || null;
  const shownId = selected?.WhiteboardId || null;
  useEffect(() => {
    if (shownId && (selectedId || visible)) onSelect?.(shownId);
  }, [shownId, selectedId, visible]);

  const toggle = async (checked) => {
    const message = await (onToggleAssistant || whiteboards.setAssistantEnabled)(checked);
    if (!message) setChosen(checked);
    setNotice(message ? { type: 'error', text: message } : null);
  };
  const updateNow = async () => {
    setUpdating(true);
    const result = await whiteboards.requestUpdate();
    setUpdating(false);
    let shown = { type: 'success', text: result.message || 'The whiteboards were updated.' };
    if (result.error) shown = { type: 'error', text: result.error };
    else if (result.pending) shown = { type: 'info', text: result.message };
    setNotice(shown);
  };

  return (
    <SpaceBetween size="m">
      <Header
        variant="h2"
        counter={items.length ? `(${items.length})` : undefined}
        description={TAB_DESCRIPTION}
        actions={
          canChange && (
            <SpaceBetween direction="horizontal" size="xs">
              {assistantAvailable && enabled && (
                <Button onClick={updateNow} loading={updating}>
                  Update now
                </Button>
              )}
              <Button variant="primary" onClick={() => setCreating(true)} disabled={items.length >= maxWhiteboards}>
                New whiteboard
              </Button>
            </SpaceBetween>
          )
        }
      >
        Whiteboards
      </Header>
      {!writable && (
        <Alert type="info">
          This meeting&apos;s transcript has been deleted. Whiteboards are drawn from the transcript, so they were
          deleted with it.
        </Alert>
      )}
      {canChange && assistantAvailable && (
        <Toggle checked={Boolean(enabled)} onChange={({ detail }) => toggle(detail.checked)}>
          Assistant keeps whiteboards updated (each update is a model call billed to the meeting)
        </Toggle>
      )}
      {canChange && assistantAvailable && meetingEnded && (
        <Box variant="small" color="text-status-inactive">
          {endedHint(Boolean(enabled))}
        </Box>
      )}
      {notice && (
        <Alert type={notice.type} dismissible onDismiss={() => setNotice(null)}>
          {notice.text}
        </Alert>
      )}
      {whiteboards.error && <Alert type="error">{whiteboards.error}</Alert>}
      {items.length === 0 && writable && !whiteboards.loading && (
        <Box color="text-status-inactive" textAlign="center" padding="l">
          {emptyText({ canChange, assistantAvailable, enabled: Boolean(enabled), meetingEnded })}
        </Box>
      )}
      {items.length > 1 && (
        <SegmentedControl
          selectedId={selected?.WhiteboardId}
          onChange={({ detail }) => setSelectedId(detail.selectedId)}
          label="Whiteboard"
          options={items.map((b) => ({ id: b.WhiteboardId, text: b.Title }))}
        />
      )}
      {selected && (
        <WhiteboardView
          key={selected.WhiteboardId}
          board={selected}
          readOnly={!canChange}
          whiteboards={whiteboards}
          onAskAboutPanel={onAskAboutPanel}
          highlightPanelId={highlight}
        />
      )}
      {creating && (
        <NewWhiteboardModal
          visible
          assistantAvailable={assistantAvailable}
          onCreate={whiteboards.create}
          onDismiss={(board) => {
            setCreating(false);
            if (board?.WhiteboardId) setSelectedId(board.WhiteboardId);
          }}
        />
      )}
    </SpaceBetween>
  );
};

export default WhiteboardsTab;
