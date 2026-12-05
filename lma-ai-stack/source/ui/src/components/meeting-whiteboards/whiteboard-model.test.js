/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, it, expect } from 'vitest';

import {
  compareVersions,
  errorMessage,
  errorType,
  hasTable,
  isConflict,
  lineDiff,
  mergeWhiteboard,
  mermaidProblem,
  MERMAID_TYPES,
  TEMPLATES,
  panelInputs,
  panelProblem,
  withPanelAdded,
  withPanelEdited,
  withPanelHandedBack,
  withPanelMoved,
  withPanelRemoved,
} from './whiteboard-model';

const panels = [
  { PanelId: 'a', Title: 'Decisions', Kind: 'markdown', Content: 'one', Source: 'assistant', UpdatedBy: 'x' },
  { PanelId: 'b', Title: 'Notes', Kind: 'markdown', Content: '', Source: 'user', UpdatedBy: 'bob' },
];
const board = (overrides = {}) => ({
  WhiteboardId: 'wb1',
  Version: 2,
  CreatedAt: '2026-11-20T10:00:00Z',
  Panels: panels,
  ...overrides,
});

describe('a refusal as AppSync reports it', () => {
  const lambdaError = (message) => ({ errors: [{ errorType: 'Lambda:Unhandled', message }] });

  it('reads a conflict the function raised from its words', () => {
    const error = lambdaError('The whiteboard has changed since version 5; it is at version 6');
    expect(errorType(error)).toBe('WhiteboardConflict');
    expect(isConflict(error)).toBe(true);
    expect(errorMessage(error)).toMatch(/Someone else changed this whiteboard/);
    expect(isConflict(lambdaError('The whiteboard changed while this change was made'))).toBe(true);
    expect(errorType(lambdaError('There is no such whiteboard on this meeting'))).toBe('WhiteboardNotFound');
  });

  it('keeps a type AppSync names, and an unknown one as it came', () => {
    expect(errorType({ errors: [{ errorType: 'WhiteboardLimit', message: 'x' }] })).toBe('WhiteboardLimit');
    expect(errorType(lambdaError('Something else'))).toBe('Lambda:Unhandled');
  });
});

describe('a panel that holds a table', () => {
  it('is told from its Markdown', () => {
    expect(hasTable('| A | B |\n|---|---|\n| 1 | 2 |')).toBe(true);
    expect(hasTable('Intro\n\nA | B\n--- | ---\n1 | 2')).toBe(true);
    expect(hasTable('- a list\n- with | a bar')).toBe(false);
    expect(hasTable('')).toBe(false);
  });
});

describe('the whiteboard list', () => {
  it('adds a new whiteboard in the order they were made', () => {
    const later = board({ WhiteboardId: 'wb2', CreatedAt: '2026-11-20T11:00:00Z' });
    const earlier = board({ WhiteboardId: 'wb0', CreatedAt: '2026-11-20T09:00:00Z' });
    const list = mergeWhiteboard(mergeWhiteboard([board()], later), earlier);
    expect(list.map((b) => b.WhiteboardId)).toEqual(['wb0', 'wb1', 'wb2']);
  });

  it('keeps the higher version, so a late message never undoes a newer one', () => {
    const list = [board({ Version: 5, Title: 'new' })];
    expect(mergeWhiteboard(list, board({ Version: 4, Title: 'old' }))[0].Title).toBe('new');
    expect(mergeWhiteboard(list, board({ Version: 6, Title: 'newer' }))[0].Title).toBe('newer');
  });

  it('drops a deleted whiteboard and the subscription-only fields', () => {
    expect(mergeWhiteboard([board()], { WhiteboardId: 'wb1', Version: 3, Deleted: true })).toEqual([]);
    const [kept] = mergeWhiteboard([], board({ Owner: 'o', SharedWith: '[s]', Deleted: false }));
    expect(kept).not.toHaveProperty('Owner');
    expect(kept).not.toHaveProperty('SharedWith');
  });
});

describe('the panel list a change sends', () => {
  it('leaves Source out of panels the change does not alter', () => {
    expect(panelInputs(panels).every((p) => !('Source' in p))).toBe(true);
    const edited = withPanelEdited(panels, 'b', { Content: 'mine' });
    expect(edited[1]).toEqual({ PanelId: 'b', Title: 'Notes', Kind: 'markdown', Content: 'mine' });
    expect(edited[0]).not.toHaveProperty('Source');
  });

  it('hands one panel to the assistant and no other', () => {
    const sent = withPanelHandedBack(panels, 'b');
    expect(sent[1].Source).toBe('assistant');
    expect(sent[0]).not.toHaveProperty('Source');
  });

  it('removes, moves and adds panels', () => {
    expect(withPanelRemoved(panels, 'a').map((p) => p.PanelId)).toEqual(['b']);
    expect(withPanelMoved(panels, 'b', -1).map((p) => p.PanelId)).toEqual(['b', 'a']);
    expect(withPanelMoved(panels, 'a', -1).map((p) => p.PanelId)).toEqual(['a', 'b']);
    const added = withPanelAdded(panels, { Title: 'Flow', Kind: 'mermaid' });
    expect(added[2]).toEqual({ Title: 'Flow', Kind: 'mermaid', Content: '' });
  });
});

describe('checks before sending', () => {
  it('accepts diagrams in the subset and refuses the rest, as the server does', () => {
    expect(mermaidProblem('flowchart TD\n  a <-- b')).toBeNull();
    expect(mermaidProblem('')).toBeNull();
    expect(mermaidProblem('pie\n "a": 1')).toMatch(/must start/);
    expect(mermaidProblem('%%{init: {}}%%\nflowchart TD\n a-->b')).toMatch(/directives/);
    expect(mermaidProblem('flowchart TD\n click a call x()')).toMatch(/click/);
    expect(mermaidProblem('flowchart TD\n a["<b>x</b>"]')).toMatch(/HTML/);
    expect(
      mermaidProblem(
        'gantt\n  dateFormat YYYY-MM-DD\n  section Build\n  API (Priya) :api, 2026-12-01, 5d\n  Tests :after api, 2d',
      ),
    ).toBeNull();
    expect(mermaidProblem('gantt\n  Task :t1, 2026-12-01, 1d\n  click t1 href "https://example.com"')).toMatch(/click/);
    expect(mermaidProblem('flowchart TD\n a-->b\n style a fill:url(https://example.com/x.svg)')).toMatch(/fetch/);
  });

  // The same forms as test_rules.METADATA_FORMS.
  it.each([
    'flowchart TD\n  A@{ img: "https://example.com/a.png", label: "A" }',
    'flowchart TD\n  A@{ shape: image, img: "https://example.com/a.png?q=1" }',
    'flowchart TD\n  A@{ icon: "fa:user", form: "square" }',
    'flowchart TD\n  A@{shape:rect}',
    'flowchart TD\n  A @ { shape: rect }',
    'flowchart TD\n  A@\t{ shape: rect }',
    "graph LR\n  a --> b\n  b@{ img: 'https://example.com/b.png' }",
    'flowchart LR\n  a e1@--> b\n  e1@{ animate: true }',
    'flowchart LR\n  a --> b; c@{ img: x }',
    'flowchart LR\n  a["x"]@{ img: "y" }',
    'sequenceDiagram\n  participant Alice@{ "type": "boundary" }\n  Alice->>Bob: Hi',
    'mindmap\n  root((Plan))\n    child@{ img: x }',
    'timeline\n  2026 : a@{ img: x }',
    'gantt\n  Task :t1, 2026-12-01, 1d\n  x@{ img: y }',
    '%% a comment\nflowchart TD\n  A@{ img: x }',
  ])('refuses the node and edge metadata block in %j', (text) => {
    expect(mermaidProblem(text)).toMatch(/metadata/);
  });

  it.each([
    'sequenceDiagram\n  Alice->>Bob: Hi\n  properties Alice: {"icon": "https://example.com/a.png"}',
    'sequenceDiagram\n  Alice->>Bob: Hi; properties Alice: {"class": "x"}',
    'sequenceDiagram\n  PROPERTIES Bob: {}',
  ])('refuses the sequence diagram actor properties in %j', (text) => {
    expect(mermaidProblem(text)).toMatch(/actor properties/);
  });

  it('lets a flowchart node be called properties', () => {
    expect(mermaidProblem('flowchart TD\n  properties --> b')).toBeNull();
  });

  it('lets a label name a URL or an import; only a style statement may not fetch one', () => {
    expect(mermaidProblem('flowchart LR\n  api["Orders URL (v2)"] --> imp["@import job"]')).toBeNull();
    expect(mermaidProblem('gantt\n  Update URL (staging) :t1, 2026-12-01, 2d')).toBeNull();
    expect(mermaidProblem('flowchart TD\n a-->b\n linkStyle 0 stroke:url(#g)')).toMatch(/linkStyle 0/);
    expect(mermaidProblem('flowchart TD\n  a-->b; style a fill:url(x)')).toMatch(/fetch/);
    expect(mermaidProblem('flowchart TD\n  a-->b; click a call go()')).toMatch(/click/);
    expect(mermaidProblem('flowchart TD\n  a["Fix; link checker"] --> b[Retry; click again]')).toBeNull();
    expect(mermaidProblem('flowchart TD\n  a["🚀 launch"] --> b; style b fill:url(x)')).toMatch(/style b fill/);
    expect(mermaidProblem('sequenceDiagram\n  Alice->>Bob: "x; click Bob call go()"')).toMatch(/click/);
    expect(mermaidProblem('timeline\n  2026 : (a; style x fill:url(y))')).toMatch(/fetch/);
  });

  // The server's rules (lma_whiteboards/rules.py) are the source of these lists.
  const RULES = readFileSync(
    resolve(__dirname, '../../../../lambda_layers/configuration_layer/lma_whiteboards/rules.py'),
    'utf8',
  );

  it('offers the templates the server has, in its order', () => {
    const block = RULES.slice(RULES.indexOf('TEMPLATES: Dict'), RULES.indexOf('DEFAULT_TEMPLATE ='));
    const names = [...block.matchAll(/^ {4}"([a-z_]+)": \{$/gm)].map((match) => match[1]);
    expect(names.length).toBeGreaterThan(10);
    expect(TEMPLATES.map((t) => t.name)).toEqual(names);
  });

  it('holds style statements to the rules the server does', () => {
    const listed = RULES.match(/^STYLE_STATEMENTS = \(([^)]*)\)/m)[1].match(/"([a-z]+)"/g);
    listed.forEach((word) => {
      expect(mermaidProblem(`flowchart TD\n  a-->b\n  ${word.slice(1, -1)} a fill:url(x)`)).toMatch(/fetch/);
    });
  });

  it('accepts the diagram types the server does', () => {
    const types = RULES.match(/^MERMAID_TYPES = \(([^)]*)\)/m)[1]
      .match(/"([A-Za-z]+)"/g)
      .map((t) => t.slice(1, -1));
    expect(MERMAID_TYPES).toEqual(types);
    types.forEach((type) => expect(mermaidProblem(`${type}\n  a`)).toBeNull());
  });

  it('checks titles and lengths', () => {
    expect(panelProblem({ Title: ' ', Kind: 'markdown' })).toMatch(/title/);
    expect(panelProblem({ Title: 'x'.repeat(81), Kind: 'markdown' })).toMatch(/80/);
    expect(panelProblem({ Title: 'T', Kind: 'markdown', Content: 'x'.repeat(8001) })).toMatch(/8000/);
    expect(panelProblem({ Title: 'T', Kind: 'mermaid', Content: `graph TD\n${'x'.repeat(6000)}` })).toMatch(/6000/);
    expect(panelProblem({ Title: 'T', Kind: 'markdown', Content: 'fine' })).toBeNull();
  });
});

describe('the history', () => {
  it('diffs lines', () => {
    expect(lineDiff('a\nb\nc', 'a\nc\nd')).toEqual([
      { type: 'same', text: 'a' },
      { type: 'removed', text: 'b' },
      { type: 'same', text: 'c' },
      { type: 'added', text: 'd' },
    ]);
  });

  it('compares each panel of an earlier version with the current whiteboard', () => {
    const earlier = { Panels: [panels[0], { PanelId: 'z', Title: 'Gone', Content: 'x' }] };
    const current = { Panels: [{ ...panels[0], Content: 'two' }, panels[1]] };
    const rows = compareVersions(earlier, current);
    expect(rows.map((r) => [r.panelId, r.status])).toEqual([
      ['a', 'changed since'],
      ['z', 'removed since'],
      ['b', 'added since'],
    ]);
  });
});

describe('refusals', () => {
  it('reads the error type from errorType, or from the message', () => {
    expect(errorType({ errors: [{ errorType: 'WhiteboardConflict', message: 'x' }] })).toBe('WhiteboardConflict');
    expect(errorType({ errors: [{ message: 'WhiteboardLimit: at most 5' }] })).toBe('WhiteboardLimit');
    expect(errorType({ errors: [{ message: 'Unauthorized: you may not' }] })).toBe('Unauthorized');
    expect(isConflict({ errors: [{ errorType: 'WhiteboardConflict' }] })).toBe(true);
  });

  it('says what happened in words, and passes on the message of an invalid change', () => {
    expect(errorMessage({ errors: [{ errorType: 'WhiteboardConflict' }] })).toMatch(/Reload/);
    expect(errorMessage({ errors: [{ errorType: 'WhiteboardInvalid', message: 'A panel needs a title' }] })).toBe(
      'A panel needs a title',
    );
    expect(errorMessage({ errors: [{ message: 'Unauthorized: x' }] })).toMatch(/permission/);
  });

  it('says the whiteboards are kept when only the transcript itself was deleted', () => {
    const kept = {
      errors: [
        {
          errorType: 'WhiteboardTranscriptDeleted',
          message: "The meeting's transcript is deleted. Its whiteboards are kept, and only people change them.",
        },
      ],
    };
    expect(errorMessage(kept)).toMatch(/whiteboards are kept and you can still edit them/);
    const gone = {
      errors: [{ errorType: 'WhiteboardTranscriptDeleted', message: 'deleted, and its whiteboards with it' }],
    };
    expect(errorMessage(gone)).toMatch(/and its whiteboards with it, so they can no longer be changed/);
  });
});
