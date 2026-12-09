/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Whiteboards PDF: a panel drawn by its kind (a diagram, or Markdown
 * through the page's renderer), a diagram that cannot be drawn written as its
 * source, and the document's cover, contents and sections.
 */
import { describe, it, expect, vi } from 'vitest';
import { jsPDF } from 'jspdf';

import {
  BACK_TO_PORTRAIT,
  DIAGRAM_NOT_DRAWN,
  buildWhiteboardsPdf,
  drawDiagram,
  isWideDiagram,
  markdownPdfBlocks,
  panelBlocks,
  svgSize,
  whiteboardsPdfBlocks,
} from './whiteboard-pdf';

const text = (block) => (block.runs || []).map((run) => run.text).join('');
const PICTURE = { data: new Uint8Array([1, 2]), width: 400, height: 300, format: 'PNG' };

describe('markdownPdfBlocks', () => {
  it('lays out headings, paragraphs with emphasis, lists and task lists', () => {
    const blocks = markdownPdfBlocks(
      '## Plan\n\nWe **agreed** the *scope*, see [the guide](https://example.com/g).\n\n- One\n  - Nested\n- [x] Done\n- [ ] Open\n\n1. First\n2. Second',
    );
    expect(blocks[0]).toMatchObject({ kind: 'heading', level: 3, size: 12 });
    expect(text(blocks[0])).toBe('Plan');
    expect(blocks[1].runs).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ text: 'agreed', bold: true }),
        expect.objectContaining({ text: 'scope', italic: true }),
        expect.objectContaining({ text: ' (https://example.com/g)' }),
      ]),
    );
    const bullets = blocks.filter((block) => block.kind === 'bullet');
    expect(bullets.map((b) => [text(b), b.level])).toEqual([
      ['One', 0],
      ['Nested', 1],
      ['Done', 0],
      ['Open', 0],
      ['First', 0],
      ['Second', 0],
    ]);
    expect(bullets[2].marker).toEqual({ task: true, checked: true });
    expect(bullets[3].marker).toEqual({ task: true, checked: false });
    expect(bullets[5].marker).toBe('2.');
  });

  it('reads a table with its header, its rows and each column alignment', () => {
    const [table] = markdownPdfBlocks('| Risk | Impact |\n|---|:---:|\n| Slip | **High** |\n| Late | Low |');
    expect(table.kind).toBe('table');
    expect(table.header.map((cell) => cell.map((run) => run.text).join(''))).toEqual(['Risk', 'Impact']);
    expect(table.rows).toHaveLength(2);
    expect(table.rows[0][1]).toEqual([expect.objectContaining({ text: 'High', bold: true })]);
    expect(table.align).toEqual(['left', 'center']);
  });

  it('keeps code as it was written, and a quote as a quote', () => {
    const blocks = markdownPdfBlocks('```\nif x:\n    y()\n```\n\n> Moves if review slips.');
    expect(blocks[0]).toEqual({ kind: 'code', text: 'if x:\n    y()' });
    expect(blocks[1]).toMatchObject({ kind: 'quote' });
    expect(text(blocks[1])).toBe('Moves if review slips.');
  });

  it('writes HTML in the text as the text it is, and no picture', () => {
    const blocks = markdownPdfBlocks('<b>bold?</b> and ![x](https://example.com/p.png)');
    expect(text(blocks[0])).toContain('<b>bold?</b>');
    expect(JSON.stringify(blocks)).not.toContain('p.png');
  });
});

describe('panelBlocks', () => {
  it('draws a diagram panel, and centres the picture', async () => {
    const draw = vi.fn(async () => PICTURE);
    const blocks = await panelBlocks({ Kind: 'mermaid', Content: 'flowchart LR\n a --> b' }, { draw });
    expect(draw).toHaveBeenCalledWith('flowchart LR\n a --> b');
    expect(blocks).toEqual([{ kind: 'image', image: PICTURE, center: true, landscapeIfWide: true }]);
  });

  it('writes a diagram that cannot be drawn as its source, under the note the page shows', async () => {
    const failing = async () => {
      throw new Error('Parse error');
    };
    const blocks = await panelBlocks({ Kind: 'mermaid', Content: 'flowchart TD\n a -->' }, { draw: failing });
    expect(text(blocks[0])).toBe(DIAGRAM_NOT_DRAWN);
    expect(blocks[1]).toEqual({ kind: 'code', text: 'flowchart TD\n a -->' });
  });

  it('does not draw a diagram outside the subset a panel may hold, and says why', async () => {
    const draw = vi.fn();
    const blocks = await panelBlocks({ Kind: 'mermaid', Content: 'pie\n "a" : 1' }, { draw });
    expect(draw).not.toHaveBeenCalled();
    expect(text(blocks[0])).toMatch(/must start with one of/);
    expect(blocks[1].kind).toBe('code');
  });

  it('lays out a panel of any other kind as Markdown, and an empty one as the page says it', async () => {
    expect(text((await panelBlocks({ Kind: 'something-new', Content: 'Hello' }))[0])).toBe('Hello');
    expect(text((await panelBlocks({ Kind: 'markdown', Content: '  ' }))[0])).toBe('Nothing here yet.');
    expect(text((await panelBlocks({ Kind: 'mermaid', Content: '' }))[0])).toBe('No diagram yet.');
  });
});

describe('the document', () => {
  const BOARDS = [
    {
      WhiteboardId: 'w1',
      Title: 'Risks',
      Template: 'decisions',
      Version: 3,
      UpdatedBy: 'ana@example.com',
      Panels: [
        { PanelId: 'p1', Title: 'Diagram', Kind: 'mermaid', Content: 'flowchart LR\n a --> b', Source: 'assistant' },
        { PanelId: 'p2', Title: 'Notes', Kind: 'markdown', Content: 'Keep **this**.', UpdatedBy: 'bo@example.com' },
      ],
    },
    { WhiteboardId: 'w2', Title: 'Empty', Panels: [] },
  ];
  const meeting = { title: 'Weekly sync', facts: [{ label: 'Owner', value: 'ana@example.com' }], whiteboards: BOARDS };

  it('opens with a cover listing each whiteboard, then gives each its own section, panels in order', async () => {
    const onProgress = vi.fn();
    const blocks = await whiteboardsPdfBlocks(meeting, { draw: async () => PICTURE, onProgress });
    const toc = blocks.find((block) => block.kind === 'toc');
    expect(toc.entries).toEqual([
      { text: 'Risks', anchor: 'wb-0' },
      { text: 'Empty', anchor: 'wb-1' },
    ]);
    const headings = blocks.filter((block) => block.kind === 'heading').map((block) => [block.level, text(block)]);
    expect(headings).toEqual([
      [0, 'Weekly sync'],
      [2, 'Contents'],
      [1, 'Risks'],
      [2, 'Diagram'],
      [2, 'Notes'],
      [1, 'Empty'],
    ]);
    expect(blocks.filter((block) => block.kind === 'pageBreak')).toHaveLength(2);
    const notes = blocks.map(text);
    expect(notes).toContain('Assistant');
    expect(notes).toContain('Edited by bo@example.com');
    expect(notes).toContain('This whiteboard has no panels.');
    expect(notes.some((line) => line.startsWith('Template: Decisions and open questions'))).toBe(true);
    expect(onProgress).toHaveBeenLastCalledWith(2, 2);
  });

  it('puts a wide diagram on a landscape page with its title, the whiteboard too when it opens with one', async () => {
    const wide = { ...PICTURE, width: 1600, height: 500 };
    expect(isWideDiagram(wide)).toBe(true);
    expect(isWideDiagram(PICTURE)).toBe(false);
    const draw = async () => wide;
    const at = (blocks, title) => blocks.findIndex((block) => block.kind === 'heading' && text(block) === title);
    const first = await whiteboardsPdfBlocks(meeting, { draw });
    expect(first[at(first, 'Risks') - 1]).toEqual({ kind: 'pageBreak', orientation: 'landscape' });
    expect(first[at(first, 'Diagram') - 1].kind).not.toBe('pageBreak');
    const [board] = BOARDS;
    const later = { ...meeting, whiteboards: [{ ...board, Panels: [...board.Panels].reverse() }] };
    const second = await whiteboardsPdfBlocks(later, { draw });
    expect(second[at(second, 'Risks') - 1]).toEqual({ kind: 'pageBreak' });
    expect(second[at(second, 'Diagram') - 1]).toEqual({ kind: 'pageBreak', orientation: 'landscape' });
  });

  it('puts a panel with a table of seven or more columns on a landscape page with its title', async () => {
    const columns = Array.from({ length: 7 }, (_, i) => `C${i}`);
    const table = `| ${columns.join(' | ')} |\n|${'---|'.repeat(7)}\n| ${columns.map(() => 'x').join(' | ')} |`;
    const wideBoard = {
      WhiteboardId: 'w3',
      Title: 'RACI',
      Panels: [
        { PanelId: 'a', Title: 'Notes', Kind: 'markdown', Content: 'Short.' },
        { PanelId: 'b', Title: 'Matrix', Kind: 'markdown', Content: `Who does what.\n\n${table}` },
      ],
    };
    const blocks = await whiteboardsPdfBlocks({ ...meeting, whiteboards: [wideBoard] }, { draw: async () => PICTURE });
    const at = (title) => blocks.findIndex((block) => block.kind === 'heading' && text(block) === title);
    expect(blocks[at('RACI') - 1]).toEqual({ kind: 'pageBreak' });
    expect(blocks[at('Matrix') - 1]).toEqual({ kind: 'pageBreak', orientation: 'landscape' });
  });

  it('turns back to portrait, softly, before each narrow panel after a wide one, and not before one', async () => {
    const wideBoard = {
      WhiteboardId: 'w4',
      Title: 'Plan',
      Panels: [
        { PanelId: 'a', Title: 'Intro', Kind: 'markdown', Content: 'Short.' },
        { PanelId: 'b', Title: 'Timeline', Kind: 'mermaid', Content: 'gantt\n title T' },
        { PanelId: 'c', Title: 'Owners', Kind: 'markdown', Content: 'Ana.' },
        { PanelId: 'd', Title: 'Dates', Kind: 'markdown', Content: 'Friday.' },
      ],
    };
    const draw = async () => ({ ...PICTURE, width: 1600, height: 500 });
    const blocks = await whiteboardsPdfBlocks({ ...meeting, whiteboards: [wideBoard] }, { draw });
    const at = (title) => blocks.findIndex((block) => block.kind === 'heading' && text(block) === title);
    expect(blocks[at('Intro') - 1].kind).not.toBe('pageBreak');
    expect(blocks[at('Timeline') - 1]).toEqual({ kind: 'pageBreak', orientation: 'landscape' });
    expect(blocks[at('Owners') - 1]).toBe(BACK_TO_PORTRAIT);
    expect(blocks[at('Dates') - 1]).toBe(BACK_TO_PORTRAIT);
    expect(BACK_TO_PORTRAIT).toEqual({ kind: 'pageBreak', orientation: 'portrait', stayIfFree: 0.5 });
  });

  it('prints the narrow panels after a wide diagram on portrait pages, with no empty page', async () => {
    const addImage = vi.spyOn(jsPDF.API, 'addImage').mockImplementation(function addImage() {
      return this;
    });
    const long = Array.from({ length: 30 }, (_, i) => `Line ${i} of the notes.`).join('\n\n');
    const board = {
      WhiteboardId: 'w5',
      Title: 'Plan',
      Panels: [
        { PanelId: 'a', Title: 'Timeline', Kind: 'mermaid', Content: 'gantt\n title T' },
        { PanelId: 'b', Title: 'Owners', Kind: 'markdown', Content: long },
        { PanelId: 'c', Title: 'Dates', Kind: 'markdown', Content: long },
      ],
    };
    const doc = await buildWhiteboardsPdf(
      { ...meeting, whiteboards: [board] },
      { jsPDF, compress: false, draw: async () => ({ ...PICTURE, width: 1600, height: 900 }) },
    );
    const pages = Array.from({ length: doc.getNumberOfPages() }, (_, i) => i + 1);
    const strings = (page) => [...doc.internal.pages[page].join('\n').matchAll(/\(((?:\\.|[^\\)])*)\) Tj/g)];
    const orientation = (page) => {
      doc.setPage(page);
      return doc.internal.pageSize.getWidth() > doc.internal.pageSize.getHeight() ? 'landscape' : 'portrait';
    };
    expect(pages.length).toBeGreaterThan(2);
    // Page 1 the cover; page 2 the whiteboard and its diagram, landscape; the notes after it portrait.
    expect(pages.map(orientation)).toEqual(['portrait', 'landscape', ...pages.slice(2).map(() => 'portrait')]);
    // Every page has more on it than its footer.
    pages.forEach((page) => expect(strings(page).length).toBeGreaterThan(1));
    addImage.mockRestore();
  });

  it('builds a PDF whose text can be selected, with the contents page numbers', async () => {
    const addImage = vi.spyOn(jsPDF.API, 'addImage').mockImplementation(function addImage() {
      return this;
    });
    const doc = await buildWhiteboardsPdf(meeting, { jsPDF, compress: false, draw: async () => PICTURE });
    const strings = [...doc.output().matchAll(/\(((?:\\.|[^\\)])*)\) Tj/g)].map((m) => m[1]);
    expect(strings).toEqual(
      expect.arrayContaining(['WHITEBOARDS', 'Weekly sync', 'Risks', 'Notes', 'Keep ', 'this', '2', '3']),
    );
    expect(strings).toContain(`Page 1 of ${doc.getNumberOfPages()}`);
    expect(addImage).toHaveBeenCalledTimes(1);
    addImage.mockRestore();
  });
});

describe('drawDiagram', () => {
  // Mermaid draws in an element it adds to the page, and leaves its error picture there on a failure.
  const mermaidLike = (fails) => async () => ({
    render: async (id) => {
      const holder = document.createElement('div');
      holder.id = `d${id}`;
      holder.innerHTML = `<svg id="${id}"><text>Syntax error in text</text></svg>`;
      document.body.appendChild(holder);
      if (fails) throw new Error('Parse error');
      return '<svg viewBox="0 0 10 10"></svg>';
    },
  });

  it.each([
    ['a diagram that cannot be drawn', true],
    ['a diagram that is drawn', false],
  ])('leaves nothing on the page after %s', async (_name, fails) => {
    const drawing = drawDiagram('flowchart LR\n a --> b', {
      renderer: mermaidLike(fails),
      rasterize: async () => PICTURE,
    });
    if (fails) await expect(drawing).rejects.toThrow('Parse error');
    else await expect(drawing).resolves.toBe(PICTURE);
    expect(document.body.textContent).not.toContain('Syntax error');
    expect(document.querySelector('[id^="dwb-pdf-diagram-"]')).toBeNull();
  });
});

describe('drawDiagram of a flowchart that fails as written', () => {
  it('draws it with its node labels quoted, and leaves the panel as it is', async () => {
    const drawn = [];
    const renderer = async () => ({
      render: async (id, source) => {
        drawn.push(source);
        if (source.includes('[Registry (draft)]')) throw new Error('Parse error');
        return '<svg viewBox="0 0 10 10"></svg>';
      },
    });
    const panel = { Kind: 'mermaid', Content: 'flowchart LR\n  A[Registry (draft)] --> B' };
    const blocks = await panelBlocks(panel, {
      draw: (source) => drawDiagram(source, { renderer, rasterize: async () => PICTURE }),
    });
    expect(blocks[0]).toMatchObject({ kind: 'image', image: PICTURE });
    expect(drawn).toEqual(['flowchart LR\n  A[Registry (draft)] --> B', 'flowchart LR\n  A["Registry (draft)"] --> B']);
    expect(panel.Content).toBe('flowchart LR\n  A[Registry (draft)] --> B');
  });
});

describe('svgSize', () => {
  const svg = (attrs) =>
    new DOMParser().parseFromString(`<svg xmlns="http://www.w3.org/2000/svg" ${attrs}/>`, 'image/svg+xml')
      .documentElement;

  it("reads a drawing's size from its viewBox, else its width and height", () => {
    expect(svgSize(svg('viewBox="-8 -8 640.5 300" width="100%"'))).toEqual({ width: 640.5, height: 300 });
    expect(svgSize(svg('width="200" height="100"'))).toEqual({ width: 200, height: 100 });
    expect(svgSize(svg('width="100%"'))).toBeNull();
  });
});
