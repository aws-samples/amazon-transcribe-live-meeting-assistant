/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/* eslint-disable react/prop-types */
import React, { useState } from 'react';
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
  SpaceBetween,
  Textarea,
  Toggle,
} from '@cloudscape-design/components';

import MermaidDiagram from './MermaidDiagram';
import WhiteboardMarkdown from './WhiteboardMarkdown';
import { KIND_MERMAID, LIMITS, MERMAID_TYPES, SOURCE_ASSISTANT, hasTable, panelProblem } from './whiteboard-model';

const DIAGRAM_TYPES = `${MERMAID_TYPES.slice(0, -1).join(', ')} or ${MERMAID_TYPES.at(-1)}`;

const formatTime = (iso) => {
  if (!iso) return '';
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString();
};

/** A panel's content, drawn for its kind. */
export const PanelContent = ({ panel }) => {
  if (panel.Kind === KIND_MERMAID) return <MermaidDiagram text={panel.Content} />;
  if (!(panel.Content || '').trim()) return <Box color="text-status-inactive">Nothing here yet.</Box>;
  return <WhiteboardMarkdown>{panel.Content}</WhiteboardMarkdown>;
};

/** Who a panel belongs to: the assistant, or the person who last wrote it. */
export const OwnerBadge = ({ panel }) =>
  panel.Source === SOURCE_ASSISTANT ? (
    <Badge color="blue">Assistant</Badge>
  ) : (
    <Badge color="grey">{panel.UpdatedBy ? `Edited by ${panel.UpdatedBy}` : 'Edited by a user'}</Badge>
  );

/**
 * One panel of a whiteboard: its title, who it belongs to, when it changed and
 * its content, with editing in place for those who can change the meeting.
 * Every action resolves to { error, conflict } (see use-meeting-whiteboards).
 *
 * An edit is saved against the panel as it was when editing began. When
 * someone (a person or the assistant) changed this panel meanwhile, nothing is
 * saved: `onSave` answers `{ changedPanel }`, and the editor shows their
 * version beside the one being saved, to keep theirs or to save this one over
 * it. A change to another panel of the whiteboard is not a reason to ask.
 */
const WhiteboardPanel = ({
  panel,
  isFirst,
  isLast,
  readOnly,
  assistantOn,
  onSave,
  onHandBack,
  onMove,
  onRemove,
  onAsk = undefined,
  highlighted = false,
}) => {
  const [editing, setEditing] = useState(false);
  const [title, setTitle] = useState(panel.Title);
  const [content, setContent] = useState(panel.Content || '');
  const [preview, setPreview] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  // The panel as it was when editing began, which a save is made against.
  const [opened, setOpened] = useState(null);
  // Someone else's version of the panel, saved while this one was being edited.
  const [theirs, setTheirs] = useState(null);
  const isDiagram = panel.Kind === KIND_MERMAID;

  const startEditing = () => {
    setTitle(panel.Title);
    setContent(panel.Content || '');
    setOpened({ Title: panel.Title, Content: panel.Content || '' });
    setTheirs(null);
    setPreview(false);
    setError(null);
    setEditing(true);
  };

  const save = async (against = opened) => {
    const problem = panelProblem({ Title: title, Kind: panel.Kind, Content: content });
    if (problem) {
      setError(problem);
      return;
    }
    setSaving(true);
    setError(null);
    const result = await onSave({ Title: title.trim(), Content: content }, { opened: against });
    setSaving(false);
    if (result?.changedPanel) {
      setTheirs(result.changedPanel);
      return;
    }
    if (result?.error) setError(result.error);
    else {
      setTheirs(null);
      setEditing(false);
    }
  };

  // Keep theirs: this edit is dropped and their version shown.
  const keepTheirs = () => {
    setTheirs(null);
    setEditing(false);
  };
  // Save this one over theirs, now that it has been seen.
  const saveMine = () => {
    const seen = { Title: theirs.Title, Content: theirs.Content || '' };
    setOpened(seen);
    setTheirs(null);
    save(seen);
  };

  const onMenu = async ({ detail }) => {
    const actions = {
      edit: startEditing,
      handBack: onHandBack,
      up: () => onMove(-1),
      down: () => onMove(1),
      remove: onRemove,
    };
    await actions[detail.id]?.();
  };

  // Asking about a panel changes nothing, so it is offered to readers too.
  const askButton = onAsk ? (
    <Button
      variant="inline-icon"
      iconName="contact"
      ariaLabel={`Ask the assistant about ${panel.Title}`}
      onClick={onAsk}
    />
  ) : null;
  const menu = readOnly ? (
    askButton
  ) : (
    <SpaceBetween direction="horizontal" size="xs">
      {askButton}
      <Button variant="inline-icon" iconName="edit" ariaLabel={`Edit ${panel.Title}`} onClick={startEditing} />
      <ButtonDropdown
        variant="icon"
        ariaLabel={`More actions for ${panel.Title}`}
        expandToViewport
        onItemClick={onMenu}
        items={[
          {
            id: 'handBack',
            text: 'Let the assistant update this panel',
            disabled: panel.Source === SOURCE_ASSISTANT || !assistantOn,
            disabledReason:
              panel.Source === SOURCE_ASSISTANT
                ? 'The assistant already updates this panel.'
                : 'The assistant does not update this whiteboard.',
          },
          { id: 'up', text: 'Move up', disabled: isFirst },
          { id: 'down', text: 'Move down', disabled: isLast },
          { id: 'remove', text: 'Remove panel' },
        ]}
      />
    </SpaceBetween>
  );

  return (
    <div
      className={`whiteboard-panel${isDiagram || hasTable(panel.Content) ? ' whiteboard-panel-wide' : ''}${
        highlighted ? ' whiteboard-panel-highlighted' : ''
      }`}
      data-panel-id={panel.PanelId}
    >
      <Container
        header={
          <Header
            variant="h3"
            actions={editing ? null : menu}
            description={
              <SpaceBetween direction="horizontal" size="xs">
                <OwnerBadge panel={panel} />
                <span>{formatTime(panel.UpdatedAt)}</span>
              </SpaceBetween>
            }
          >
            {panel.Title}
          </Header>
        }
      >
        {editing ? (
          <SpaceBetween size="s">
            <FormField label="Title" constraintText={`At most ${LIMITS.panelTitle} characters.`}>
              <Input value={title} onChange={({ detail }) => setTitle(detail.value)} ariaLabel="Panel title" />
            </FormField>
            <FormField
              label={isDiagram ? 'Diagram (Mermaid)' : 'Content (Markdown)'}
              constraintText={
                isDiagram
                  ? `At most ${LIMITS.mermaid} characters. Starts with ${DIAGRAM_TYPES}.`
                  : `At most ${LIMITS.markdown} characters.`
              }
            >
              <Textarea
                value={content}
                rows={isDiagram ? 10 : 8}
                onChange={({ detail }) => setContent(detail.value)}
                ariaLabel="Panel content"
              />
            </FormField>
            <Toggle checked={preview} onChange={({ detail }) => setPreview(detail.checked)}>
              Preview
            </Toggle>
            {preview && <PanelContent panel={{ ...panel, Content: content }} />}
            {panel.Source === SOURCE_ASSISTANT && (
              <Box variant="small" color="text-status-inactive">
                Once you save a change, this panel is yours and the assistant no longer changes it.
              </Box>
            )}
            {error && <Alert type="error">{error}</Alert>}
            {theirs ? (
              <Alert
                type="warning"
                header="This panel changed while you were editing it"
                data-testid="whiteboard-panel-conflict"
              >
                <SpaceBetween size="s">
                  <span>
                    {theirs.UpdatedBy ? `${theirs.UpdatedBy} saved` : 'Someone saved'} a new version of this panel.
                    Nothing of yours has been saved yet.
                  </span>
                  <div className="whiteboard-conflict">
                    <div>
                      <Box variant="awsui-key-label">Their version</Box>
                      {theirs.Title !== opened?.Title && <Box variant="small">Title: {theirs.Title}</Box>}
                      <pre className="whiteboard-conflict-text">{theirs.Content || ''}</pre>
                    </div>
                    <div>
                      <Box variant="awsui-key-label">Yours</Box>
                      {theirs.Title !== opened?.Title && <Box variant="small">Title: {title}</Box>}
                      <pre className="whiteboard-conflict-text">{content}</pre>
                    </div>
                  </div>
                  <SpaceBetween direction="horizontal" size="xs">
                    <Button onClick={keepTheirs} disabled={saving}>
                      Keep theirs
                    </Button>
                    <Button variant="primary" onClick={saveMine} loading={saving}>
                      Reload and re-apply mine
                    </Button>
                  </SpaceBetween>
                </SpaceBetween>
              </Alert>
            ) : (
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setEditing(false)} disabled={saving}>
                  Cancel
                </Button>
                <Button variant="primary" onClick={() => save()} loading={saving}>
                  Save
                </Button>
              </SpaceBetween>
            )}
          </SpaceBetween>
        ) : (
          <PanelContent panel={panel} />
        )}
      </Container>
    </div>
  );
};

export default WhiteboardPanel;
