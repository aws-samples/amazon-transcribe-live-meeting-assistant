/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The quoting of a flowchart's node and edge labels and subgraph titles for
 * drawing: what it changes, what it leaves alone, and, with Mermaid's own
 * parser, that a diagram which fails as written parses once quoted.
 */
import { describe, expect, it } from 'vitest';
import mermaid from 'mermaid';

import { quoteFlowchartLabels } from './mermaid-labels';
import { mermaidProblem } from './whiteboard-model';

const parses = async (source) => {
  try {
    await mermaid.parse(source);
    return true;
  } catch (error) {
    return false;
  }
};

// A made-up architecture diagram with punctuation in its labels.
const ARCHITECTURE = [
  'flowchart LR',
  '  USER[Field engineer (mobile)]',
  '  subgraph cloud[Cloud account (shared)]',
  '    API[Jobs API [Service: Python]]',
  '    CAT[Parts catalogue (planned)]',
  '    DB[(Jobs store {DynamoDB})]',
  '  end',
  '  USER -->|HTTPS| API',
  '  API -- reads --> CAT',
  '  API --> DB',
].join('\n');

describe('quoteFlowchartLabels', () => {
  it('quotes unquoted node labels, edge labels and a bracketed subgraph title, and nothing else', () => {
    expect(quoteFlowchartLabels(ARCHITECTURE)).toBe(
      [
        'flowchart LR',
        '  USER["Field engineer (mobile)"]',
        '  subgraph cloud["Cloud account (shared)"]',
        '    API["Jobs API [Service: Python]"]',
        '    CAT["Parts catalogue (planned)"]',
        '    DB[("Jobs store {DynamoDB}")]',
        '  end',
        '  USER -->|"HTTPS"| API',
        '  API -- "reads" --> CAT',
        '  API --> DB',
      ].join('\n'),
    );
  });

  it.each([
    ['A[Registry (draft)]', 'A["Registry (draft)"]'],
    ['A[Notes [v2]]', 'A["Notes [v2]"]'],
    ['A[Owner {team}]', 'A["Owner {team}"]'],
    ['A[Step 1: collect]', 'A["Step 1: collect"]'],
    ['A[a; b] --> B[c]', 'A["a; b"] --> B["c"]'],
    ['A[He said "yes"]', 'A["He said #quot;yes#quot;"]'],
    ['A([Start (now)])', 'A(["Start (now)"])'],
    ['A[[Sub [x]]]', 'A[["Sub [x]"]]'],
    ['A[(Store (main))]', 'A[("Store (main)")]'],
    ['A((Hub: core))', 'A(("Hub: core"))'],
    ['A(Rounded {x})', 'A("Rounded {x}")'],
    ['A{Ready?}', 'A{"Ready?"}'],
    ['A{{Prepare (x)}}', 'A{{"Prepare (x)"}}'],
    ['api-gw[Gateway (edge)] --> b', 'api-gw["Gateway (edge)"] --> b'],
    ['A[x]:::warn --> B[y]', 'A["x"]:::warn --> B["y"]'],
    ['A[x] & B[y] --> C[z]', 'A["x"] & B["y"] --> C["z"]'],
    ['A[x]-->B[y]', 'A["x"]-->B["y"]'],
    ['accTitle-x[Foo (x)] --> B', 'accTitle-x["Foo (x)"] --> B'],
    [
      'acct[Account (prod)] --> accessLogs[Access logs (S3)]',
      'acct["Account (prod)"] --> accessLogs["Access logs (S3)"]',
    ],
    ['A[x] -.-> B[y] ==> C[z] --- D[w]', 'A["x"] -.-> B["y"] ==> C["z"] --- D["w"]'],
    ['A -->|calls (x)| B', 'A -->|"calls (x)"| B'],
    ['A -.->|a {b}| B ==>|c [d]| C', 'A -.->|"a {b}"| B ==>|"c [d]"| C'],
    ['A ---|a: b; c| B', 'A ---|"a: b; c"| B'],
    ['A -->|say "hi"| B', 'A -->|"say #quot;hi#quot;"| B'],
    ['A -- calls (x) --> B', 'A -- "calls (x)" --> B'],
    ['A -- calls [x] --- B', 'A -- "calls [x]" --- B'],
    ['A -. calls [x] .-> B', 'A -. "calls [x]" .-> B'],
    ['A == calls {x} ==> B', 'A == "calls {x}" ==> B'],
    ['A[a (b)] -- uses --> B[c (d)]', 'A["a (b)"] -- "uses" --> B["c (d)"]'],
  ])('writes %j as %j', (line, expected) => {
    expect(quoteFlowchartLabels(`flowchart TD\n  ${line}`)).toBe(`flowchart TD\n  ${expected}`);
  });

  it.each([
    ['an already quoted label', 'A["Registry (draft)"] --> B("x")'],
    ['a quoted edge label between bars', 'A -->|"calls (x)"| B'],
    ['a quoted edge label inside a link', 'A -- "calls [x]" --> B'],
    ['an empty edge label', 'A -->|| B'],
    ['an edge label with a stray quote', 'A -->|"calls (x)| B'],
    ['an unclosed edge label', 'A -->|calls (x) B'],
    ['a subgraph title without brackets', 'subgraph Payments (EU)'],
    ['a subgraph quoted title', 'subgraph pay ["Payments (EU)"]'],
    ['an end line', 'end'],
    ['a style line', 'style A fill:#f9f,stroke:#333'],
    ['a classDef line', 'classDef warn fill:#fee'],
    ['a class line', 'class A,B warn'],
    ['a comment', '%% A[comment (x)]'],
    ['an accessibility title', 'accTitle: Jobs (draft) [v2]'],
    ['an accessibility description', 'accDescr: How jobs (x) flow'],
    ['an accessibility description block', 'accDescr { How jobs (x) flow }'],
    ['an accessibility title with a semicolon', 'accTitle: Jobs; A[Gateway (draft)] --> B'],
    ['an accessibility description with a semicolon', 'accDescr: Draft; B -->|calls (v2)| C'],
    ['a trapezoid', 'A[/Upload (x)/]'],
    ['a bare node', 'A --> B'],
    ['an empty label', 'A[] --> B'],
    ['an unbalanced label', 'A[a ( b] --> B'],
  ])('leaves %s as it is', (what, line) => {
    const source = `flowchart TD\n  ${line}`;
    expect(quoteFlowchartLabels(source)).toBe(source);
  });

  it('keeps an accessibility statement to the end of its line, after the statements before it', () => {
    // Mermaid reads accTitle: and accDescr: to the end of the line, ; included.
    expect(quoteFlowchartLabels('flowchart LR\n  A[a (b)]; accTitle: Jobs; B[c (d)]')).toBe(
      'flowchart LR\n  A["a (b)"]; accTitle: Jobs; B[c (d)]',
    );
    expect(quoteFlowchartLabels('flowchart LR; accDescr: Jobs; A[a (b)]\n  C[e (f)]')).toBe(
      'flowchart LR; accDescr: Jobs; A[a (b)]\n  C["e (f)"]',
    );
  });

  it('keeps the lines of a multi-line accessibility description', () => {
    const source = 'flowchart LR\n  accDescr {\n    The API[v2] handles jobs\n  }\n  A[a (b)] --> B';
    expect(quoteFlowchartLabels(source)).toBe(
      'flowchart LR\n  accDescr {\n    The API[v2] handles jobs\n  }\n  A["a (b)"] --> B',
    );
  });

  it('keeps the ids of nodes and subgraphs', () => {
    const repaired = quoteFlowchartLabels('graph LR\n  subgraph edge_1 [Edge (public)]\n  n1[a (b)]\n  end');
    expect(repaired).toBe('graph LR\n  subgraph edge_1 ["Edge (public)"]\n  n1["a (b)"]\n  end');
  });

  it.each([
    'sequenceDiagram\n  A->>B: hello (x) [y]',
    'mindmap\n  root((Plan (draft)))\n    A[Item (x)]',
    'timeline\n  2026 : Launch (beta)',
    'gantt\n  dateFormat YYYY-MM-DD\n  Task (x) :t1, 2026-12-01, 3d',
    '',
  ])('leaves a diagram that is not a flowchart as it is: %j', (source) => {
    expect(quoteFlowchartLabels(source)).toBe(source);
  });

  it('adds only quotes: the repaired diagram is still in the subset', () => {
    const repaired = quoteFlowchartLabels(ARCHITECTURE);
    expect(mermaidProblem(ARCHITECTURE)).toBeNull();
    expect(mermaidProblem(repaired)).toBeNull();
    // Removing the added quotes gives back the source.
    expect(repaired.replace(/"/g, '')).toBe(ARCHITECTURE.replace(/"/g, ''));
  });
});

describe('a repaired flowchart, with Mermaid’s own parser', () => {
  it('fails as written and parses once its labels are quoted', async () => {
    expect(await parses(ARCHITECTURE)).toBe(false);
    expect(await parses(quoteFlowchartLabels(ARCHITECTURE))).toBe(true);
  });

  it('keeps an accessibility title that runs past a ; as Mermaid reads it', async () => {
    const source = 'flowchart LR\n  accTitle: Jobs; A[Gateway (draft)] --> B\n  C[e (f)] --> D';
    const repaired = quoteFlowchartLabels(source);
    expect(repaired).toBe('flowchart LR\n  accTitle: Jobs; A[Gateway (draft)] --> B\n  C["e (f)"] --> D');
    const diagram = await mermaid.mermaidAPI.getDiagramFromText(repaired);
    expect(diagram.db.getAccTitle()).toBe('Jobs; A[Gateway (draft)] --> B');
  });

  it('repairs the statements after a one-line accessibility description block, which ends at its }', async () => {
    const source = 'flowchart LR\n  accDescr { Jobs; draft }; A[Gateway (draft)] --> B';
    expect(await parses(source)).toBe(false);
    const repaired = quoteFlowchartLabels(source);
    expect(repaired).toBe('flowchart LR\n  accDescr { Jobs; draft }; A["Gateway (draft)"] --> B');
    expect(await parses(repaired)).toBe(true);
    const diagram = await mermaid.mermaidAPI.getDiagramFromText(repaired);
    expect(diagram.db.getAccDescription()).toBe('Jobs; draft');
  });

  it('parses the diagram the integration test stores (integ-tests/test_whiteboard_diagram_subset.py)', async () => {
    const stored = [
      'flowchart LR',
      '  subgraph zone[Edge (public)]',
      '    gw[Gateway (draft)]',
      '  end',
      '  gw -->|HTTPS| api[Jobs API [Service: Python]]',
      '  api --> q{Ready: yes; no?}',
    ].join('\n');
    expect(await parses(stored)).toBe(false);
    expect(await parses(quoteFlowchartLabels(stored))).toBe(true);
  });

  it('parses a diagram whose edge label has brackets once its labels are quoted', async () => {
    // Only the edge label stops this one: its node labels are plain.
    const unquoted = 'flowchart LR\n  app[Mobile app] -->|sync (v2) [batch]| api[Jobs API]\n  api --> db[Store]';
    expect(await parses(unquoted)).toBe(false);
    expect(quoteFlowchartLabels(unquoted)).toBe(
      'flowchart LR\n  app["Mobile app"] -->|"sync (v2) [batch]"| api["Jobs API"]\n  api --> db["Store"]',
    );
    expect(await parses(quoteFlowchartLabels(unquoted))).toBe(true);
  });

  it.each([
    'A -->|calls (v2)| B',
    'A -.->|a {b}| B ==>|c: d; e| C ---|f [g]| D',
    'A -->|say "hi"| B',
    'A -- calls (v2) --> B',
    'A -- calls [v2] --- B',
    'A -- calls [v2] --x B',
    'A -. calls (v2) .-> B',
    'A == calls {v2} ==> B',
    'A == calls [v2] === B',
    'A -- say "hi" --> B',
  ])('parses the edge label of %j once quoted', async (line) => {
    const source = `flowchart LR\n  ${line}`;
    expect(quoteFlowchartLabels(source)).not.toBe(source);
    expect(await parses(quoteFlowchartLabels(source))).toBe(true);
  });

  it.each([
    'A[Registry (proposed)] --> B[Owner: platform; review]',
    'A[Orders API [Service: Python]] --> B{Approved (yes/no)?}',
    'A([Start (now)]) --> B[[Sub [x]]] --> C[(Store {main})] --> D((Hub: core))',
    'A[He said "yes"] --> B{{Prepare (x)}}',
  ])('parses %j once quoted', async (line) => {
    const source = `flowchart LR\n  ${line}`;
    expect(await parses(quoteFlowchartLabels(source))).toBe(true);
  });
});
