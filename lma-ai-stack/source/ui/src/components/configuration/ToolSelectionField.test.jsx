/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Meeting Assistant › Tool selection on the Configuration page, against the
 * section schema as the configuration layer ships it. What is asserted: each
 * installed server and each skill is listed with its three flags; a change
 * stores only the flag that differs from the default, and an item left with
 * none is removed; an item the profile names that this deployment does not have
 * is shown so it can be removed; and a read-only profile offers no change.
 */
import React from 'react';
import { readFileSync } from 'fs';
import { join } from 'path';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, expect, it, vi } from 'vitest';

import { SchemaNode, SectionProvider } from './fields';
import ToolSelectionField, { IN_MEETING_OPTIONS, withFlag } from './ToolSelectionField';

vi.mock('../../api/client-shim', () => ({ generateClient: () => ({ graphql: vi.fn() }) }));

const SCHEMA = JSON.parse(
  readFileSync(
    join(import.meta.dirname, '../../../../lambda_layers/configuration_layer/lma_config/schemas/meeting_assist.json'),
    'utf8',
  ),
);
const TOOL_SCHEMA = SCHEMA.properties.toolSelection;
const DEFAULTS = { toolSelection: { mcpServers: {}, skills: {} } };
const SERVERS = [
  { ServerId: 'alpha', Name: 'Alpha', Status: 'ACTIVE' },
  { ServerId: 'beta', Name: 'Beta', Status: 'ACTIVE', CredentialsRequired: true },
];

const SKILLS = [
  { SkillId: 'launch-review', Name: 'launch-review', DisplayName: 'Launch review' },
  { SkillId: 'incident-notes', Name: 'incident-notes' },
];

const renderField = ({ values = DEFAULTS, readOnly = false, servers = SERVERS, skills = SKILLS } = {}) => {
  const onChange = vi.fn();
  const loadServers = vi.fn(() => Promise.resolve(servers));
  const loadSkills = vi.fn(() => Promise.resolve(skills));
  // eslint-disable-next-line react/prop-types
  const Field = ({ schema, path, label }) => (
    <ToolSelectionField schema={schema} path={path} label={label} loadServers={loadServers} loadSkills={loadSkills} />
  );
  render(
    <SectionProvider
      values={values}
      defaults={DEFAULTS}
      problems={[]}
      readOnly={readOnly}
      widgets={{ toolSelection: Field }}
      onChange={onChange}
    >
      <SchemaNode schema={TOOL_SCHEMA} path={['toolSelection']} label="Tool selection" />
    </SectionProvider>,
  );
  return { onChange, loadServers, loadSkills };
};

const stored = (onChange, kind = 'mcpServers') => onChange.mock.calls.at(-1)[0].toolSelection[kind];

describe('Tool selection', () => {
  it('is the control the schema names for the field', () => {
    expect(TOOL_SCHEMA.widget).toBe('toolSelection');
    expect(Object.keys(TOOL_SCHEMA.properties)).toEqual(['mcpServers', 'skills']);
    expect(Object.keys(TOOL_SCHEMA.properties.mcpServers.additionalProperties.properties)).toEqual([
      'enabled',
      'inMeetingRequests',
      'alwaysOn',
    ]);
  });

  it('lists every installed server with its flags at their defaults', async () => {
    renderField();
    expect(await screen.findByText('Alpha')).toBeTruthy();
    expect(screen.getByText('Needs credentials')).toBeTruthy();
    expect(screen.getByLabelText('Owner use: Alpha').checked).toBe(true);
    expect(screen.getByLabelText('Always on: Alpha').checked).toBe(false);
  });

  it('turning a server off stores only enabled false for it', async () => {
    const { onChange } = renderField();
    fireEvent.click(await screen.findByLabelText('Owner use: Beta'));
    expect(stored(onChange)).toEqual({ beta: { enabled: false } });
  });

  it('turning a server back on removes its entry, so it behaves as an unlisted one', async () => {
    const { onChange } = renderField({
      values: { toolSelection: { mcpServers: { alpha: { enabled: false } }, skills: {} } },
    });
    fireEvent.click(await screen.findByLabelText('Owner use: Alpha'));
    expect(stored(onChange)).toEqual({});
  });

  it('a server the profile names that is not installed is listed and can be removed', async () => {
    const { onChange } = renderField({
      values: { toolSelection: { mcpServers: { gone: { inMeetingRequests: true } }, skills: {} } },
    });
    expect(await screen.findByText('Not installed')).toBeTruthy();
    fireEvent.click(screen.getByLabelText('Remove gone'));
    expect(stored(onChange)).toEqual({});
  });

  it('names the Participant use choices plainly, keeping the stored values', () => {
    expect(IN_MEETING_OPTIONS).toEqual([
      { value: 'default', label: 'Follow the Participant use setting' },
      { value: 'true', label: 'Allowed for participants' },
      { value: 'false', label: 'Not allowed for participants' },
    ]);
  });

  it('opens Participant use over the page, so the table does not clip its options', async () => {
    const { onChange } = renderField();
    await screen.findByText('Alpha');
    const select = createWrapper(screen.getByLabelText('Participant use: Alpha').closest('td')).findSelect();
    expect(select.findTrigger().getElement().textContent).toBe('Follow the Participant use setting');
    select.openDropdown();
    // With expandToViewport the options render in a portal outside the table.
    const labels = select
      .findDropdown({ expandToViewport: true })
      .findOptions()
      .map((option) => option.getElement().textContent);
    expect(labels).toEqual(IN_MEETING_OPTIONS.map((option) => option.label));
    select.selectOptionByValue('false', { expandToViewport: true });
    expect(stored(onChange)).toEqual({ alpha: { inMeetingRequests: false } });
  });

  it('says a shipped skill is not allowed for participants until it is allowed here', async () => {
    const { onChange } = renderField({
      skills: [...SKILLS, { SkillId: 'follow-up-email', Name: 'follow-up-email', SourceFormat: 'shipped' }],
    });
    await screen.findByText('follow-up-email');
    const shipped = createWrapper(screen.getByLabelText('Participant use: follow-up-email').closest('td')).findSelect();
    expect(shipped.findTrigger().getElement().textContent).toBe('Not allowed until allowed here (shipped skill)');
    const other = createWrapper(screen.getByLabelText('Participant use: incident-notes').closest('td')).findSelect();
    expect(other.findTrigger().getElement().textContent).toBe('Follow the Participant use setting');
    shipped.openDropdown();
    shipped.selectOptionByValue('true', { expandToViewport: true });
    expect(stored(onChange, 'skills')).toEqual({ 'follow-up-email': { inMeetingRequests: true } });
  });

  it('a read-only profile offers no change', async () => {
    renderField({ readOnly: true });
    await screen.findByText('Alpha');
    expect(screen.getByLabelText('Owner use: Alpha').disabled).toBe(true);
  });

  it('says so when no server is installed', async () => {
    renderField({ servers: [] });
    await waitFor(() => expect(screen.getByText(/No MCP servers are installed/)).toBeTruthy());
  });
});

describe('Tool selection for skills', () => {
  it('the skills member is shown, with the same three flags as the servers', () => {
    const { skills } = TOOL_SCHEMA.properties;
    expect(skills.hidden).toBeUndefined();
    expect(Object.keys(skills.additionalProperties.properties)).toEqual(['enabled', 'inMeetingRequests', 'alwaysOn']);
  });

  it('lists every skill by its display name and name', async () => {
    renderField();
    expect(await screen.findByText('Launch review (launch-review)')).toBeTruthy();
    expect(screen.getByText('incident-notes')).toBeTruthy();
    expect(screen.getByLabelText('Owner use: incident-notes').checked).toBe(true);
  });

  it('turning a skill off stores only enabled false for it, by skill id', async () => {
    const { onChange } = renderField();
    fireEvent.click(await screen.findByLabelText('Owner use: incident-notes'));
    expect(stored(onChange, 'skills')).toEqual({ 'incident-notes': { enabled: false } });
  });

  it('the always-on flag is stored for a skill and cleared again', async () => {
    const { onChange } = renderField({
      values: { toolSelection: { mcpServers: {}, skills: { 'launch-review': { alwaysOn: true } } } },
    });
    fireEvent.click(await screen.findByLabelText('Always on: Launch review (launch-review)'));
    expect(stored(onChange, 'skills')).toEqual({});
  });

  it('a skill the profile names that this deployment does not have can be removed', async () => {
    const { onChange } = renderField({
      values: { toolSelection: { mcpServers: {}, skills: { gone: { inMeetingRequests: false } } } },
    });
    expect(await screen.findByText('No such skill')).toBeTruthy();
    fireEvent.click(screen.getByLabelText('Remove gone'));
    expect(stored(onChange, 'skills')).toEqual({});
  });

  it('says so when no skill is defined, and a read-only profile offers no change', async () => {
    renderField({ skills: [], readOnly: true });
    await waitFor(() => expect(screen.getByText(/No skills are defined/)).toBeTruthy());
    expect((await screen.findByLabelText('Owner use: Alpha')).disabled).toBe(true);
  });
});

describe('withFlag', () => {
  it('sets, clears, and drops a server left with no flag', () => {
    expect(withFlag({}, 'a', 'inMeetingRequests', false)).toEqual({ a: { inMeetingRequests: false } });
    expect(withFlag({ a: { inMeetingRequests: false, alwaysOn: true } }, 'a', 'alwaysOn', undefined)).toEqual({
      a: { inMeetingRequests: false },
    });
    expect(withFlag({ a: { enabled: false } }, 'a', 'enabled', undefined)).toEqual({});
  });
});
