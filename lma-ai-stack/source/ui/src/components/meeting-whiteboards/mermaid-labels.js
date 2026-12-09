/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * A flowchart's node and edge labels in double quotes, so that Mermaid reads
 * the punctuation in them as text: in an unquoted label such as
 * `A[Registry (draft)]` or `A -->|calls (v2)| B`, the `(` starts a node shape
 * and the whole diagram fails to parse. Used only to draw a diagram that failed
 * as written (MermaidDiagram, whiteboard-pdf); the stored panel is never changed.
 *
 * The repair adds quotes around label text, trims the spaces at a node label's
 * ends, and writes a `"` inside a label as `#quot;`; nothing else changes.
 * Edge labels are quoted both between bars (`-->|text|`) and inside a link
 * (`-- text -->`, `-. text .->`, `== text ==>`). It leaves alone:
 * - a diagram that is not a flowchart (`flowchart` or `graph`);
 * - a label that is already quoted, and an empty one;
 * - node and subgraph ids, and a subgraph title written without brackets;
 * - comments and style, class, click, direction and accessibility lines;
 * - the shapes `[/…/]`, `[\…\]` and `>…]`, whose ends are slashes;
 * - any line it cannot read with confidence, which is kept as written.
 */

/** A node's shape openers and their closers, longest first, so `((` is not read as `(`. */
const SHAPES = [
  ['(((', ')))'],
  ['([', '])'],
  ['[[', ']]'],
  ['[(', ')]'],
  ['((', '))'],
  ['{{', '}}'],
  ['[', ']'],
  ['(', ')'],
  ['{', '}'],
];

const OPEN = '([{';
const CLOSE = ')]}';

/** A node id: letters, digits and `_`, with single hyphens between them (`api-gw`). */
const NODE_ID = /^[\p{L}\p{N}_]+(?:-[\p{L}\p{N}_]+)*/u;
const ID_CHAR = /[\p{L}\p{N}_]/u;

/** A whole link with no text in it: `-->`, `---`, `==>`, `-.->`, `<-->`, `--x`, `~~~`. */
const LINK = /^<?(?:(?:-{2,}|={2,})(?:>|[xo](?![\p{L}\p{N}_]))|-{3,}|={3,}|-\.+-[>xo]?|~{3,})/u;
/** The start of a link written with its text inside it (`-- text -->`), and what ends each. */
const TEXT_LINK_ENDS = [
  ['--', /-{2,}[>xo]|-{3,}/],
  ['==', /={2,}[>xo]|={3,}/],
  ['-.', /\.-+[>xo]?/],
];

/** Statements kept as written, by their first word, lowered. */
const KEPT_STATEMENTS = new Set(['style', 'classdef', 'class', 'linkstyle', 'click', 'direction', 'end']);

/** An accessibility statement: `accTitle: …`, `accDescr: …` or `accDescr { … }`. */
const ACCESSIBILITY = /^acc(?:title|descr)\s*[:{]/i;
/** A single-line `accTitle: …` or `accDescr: …`, which runs to the end of its line, `;` included. */
const ACCESSIBILITY_TO_LINE_END = /^acc(?:title|descr)\s*:/i;
/** The opening line of a multi-line `accDescr { … }` block, whose lines up to `}` are kept. */
const ACCESSIBILITY_BLOCK = /^accdescr\s*\{[^}]*$/i;

class Unreadable extends Error {}

/**
 * The end (index after the closer) of a label that starts at `start`, in `text`:
 * the first `closer` at bracket depth 0. Throws Unreadable when there is none.
 */
const labelEnd = (text, start, closer) => {
  let depth = 0;
  for (let index = start; index < text.length; index += 1) {
    if (depth === 0 && text.startsWith(closer, index)) return index;
    const character = text[index];
    if (OPEN.includes(character)) depth += 1;
    else if (CLOSE.includes(character)) {
      depth -= 1;
      if (depth < 0) throw new Unreadable('unbalanced label');
    }
  }
  throw new Unreadable('unclosed label');
};

/** The index after the closing quote of the quoted text that starts at `start`. */
const quotedEnd = (text, start) => {
  const end = text.indexOf('"', start + 1);
  if (end < 0) throw new Unreadable('unclosed quote');
  return end + 1;
};

/**
 * A node's shape at `start` (just after its id), as [repaired text, index after it],
 * or null when there is no shape there.
 */
const repairShape = (line, start) => {
  const shape = SHAPES.find(([opener]) => line.startsWith(opener, start));
  if (!shape) return null;
  const [opener, closer] = shape;
  const textStart = start + opener.length;
  // A trapezoid or parallelogram ends with a slash: kept as written.
  if (opener === '[' && (line[textStart] === '/' || line[textStart] === '\\')) {
    const end = labelEnd(line, textStart, closer) + closer.length;
    return [line.slice(start, end), end];
  }
  const leading = /^\s*/.exec(line.slice(textStart))[0];
  if (line[textStart + leading.length] === '"') {
    // Already quoted: the label is kept, and ends after its quote.
    const afterQuote = quotedEnd(line, textStart + leading.length);
    const end = labelEnd(line, afterQuote, closer) + closer.length;
    return [line.slice(start, end), end];
  }
  const textEnd = labelEnd(line, textStart, closer);
  const label = line.slice(textStart, textEnd).trim().replace(/"/g, '#quot;');
  const end = textEnd + closer.length;
  // An empty label is kept: Mermaid refuses an empty quoted one.
  if (!label) return [line.slice(start, end), end];
  return [`${opener}"${label}"${closer}`, end];
};

/**
 * An edge's text, between its bars or inside its link, in double quotes with the
 * spaces around it kept: as it is when it is empty (Mermaid refuses an empty
 * quoted label) or already quoted. Throws Unreadable for text that opens a quote
 * it does not close as its last character.
 */
const quoteEdgeText = (text) => {
  const label = text.trim();
  if (!label) return text;
  if (label.startsWith('"')) {
    if (label.length < 2 || !label.endsWith('"') || label.slice(1, -1).includes('"')) {
      throw new Unreadable('edge text with stray quotes');
    }
    return text;
  }
  const [leading] = /^\s*/.exec(text);
  const [trailing] = /\s*$/.exec(text);
  return `${leading}"${label.replace(/"/g, '#quot;')}"${trailing}`;
};

/** One statement of a flowchart with its unquoted node and edge labels quoted. Throws Unreadable. */
const repairStatement = (statement) => {
  const firstWord = (statement.trim().split(/\s+/)[0] || '').toLowerCase();
  if (KEPT_STATEMENTS.has(firstWord) || ACCESSIBILITY.test(statement.trim()) || firstWord.startsWith('%%')) {
    return statement;
  }
  let out = '';
  let index = 0;
  if (firstWord === 'subgraph') {
    // `subgraph id[title]` or `subgraph id [title]`: the id is kept and the title
    // quoted. A title without brackets is kept as written.
    const head = /^(\s*subgraph\s+)([\p{L}\p{N}_-]+)(\s*)/u.exec(statement);
    if (!head) return statement;
    const after = head[0].length;
    if (statement[after] !== '[') return statement;
    const [shape, end] = repairShape(statement, after);
    if (statement.slice(end).trim()) return statement;
    return `${head[1]}${head[2]}${head[3]}${shape}`;
  }
  while (index < statement.length) {
    const rest = statement.slice(index);
    const character = statement[index];
    const previous = index > 0 ? statement[index - 1] : ' ';
    if (character === '"') {
      // Quoted text outside a node (a link's text): kept.
      const end = quotedEnd(statement, index);
      out += statement.slice(index, end);
      index = end;
    } else if (character === '|') {
      // An edge label, -->|text|: quoted, unless it is quoted or empty already.
      const end = statement.indexOf('|', index + 1);
      if (end < 0) throw new Unreadable('unclosed edge label');
      out += `|${quoteEdgeText(statement.slice(index + 1, end))}|`;
      index = end + 1;
    } else if (rest.startsWith(':::')) {
      // A class applied to a node, A:::name: kept.
      const name = /^:::[\p{L}\p{N}_-]*/u.exec(rest)[0];
      out += name;
      index += name.length;
    } else if (LINK.test(rest)) {
      const link = LINK.exec(rest)[0];
      out += link;
      index += link.length;
    } else if (TEXT_LINK_ENDS.some(([start]) => rest.startsWith(start))) {
      // A link with its text inside it, A -- text --> B: its text quoted, unless
      // it is quoted already.
      const [start, ends] = TEXT_LINK_ENDS.find(([open]) => rest.startsWith(open));
      const match = ends.exec(rest.slice(start.length));
      if (!match) throw new Unreadable('unclosed link text');
      const textEnd = start.length + match.index;
      const end = textEnd + match[0].length;
      out += `${start}${quoteEdgeText(rest.slice(start.length, textEnd))}${match[0]}`;
      index += end;
    } else if (ID_CHAR.test(character) && !ID_CHAR.test(previous)) {
      const id = NODE_ID.exec(rest)[0];
      out += id;
      index += id.length;
      const shape = repairShape(statement, index);
      if (shape) {
        out += shape[0];
        [, index] = shape;
      }
    } else if (OPEN.includes(character) || CLOSE.includes(character)) {
      // A bracket that is not a node's shape: the line cannot be read with confidence.
      throw new Unreadable('stray bracket');
    } else {
      out += character;
      index += 1;
    }
  }
  return out;
};

/**
 * A line's statements (splitStatements), each repaired, joined again at their
 * `;`. A single-line `accTitle: …` or `accDescr: …` runs to the end of its
 * line, `;` included, so it and everything after it are kept as written. A
 * one-line `accDescr { … }` ends at its `}`: it is kept (repairStatement), and
 * the statements after it are repaired. Throws Unreadable.
 */
const repairStatements = (parts) => {
  const accessibility = parts.findIndex((part) => ACCESSIBILITY_TO_LINE_END.test(part.trim()));
  if (accessibility < 0) return parts.map(repairStatement).join(';');
  return [...parts.slice(0, accessibility).map(repairStatement), parts.slice(accessibility).join(';')].join(';');
};

/** The statements of a line, split at each `;` outside quotes, brackets and edge labels. */
const splitStatements = (line) => {
  const parts = [];
  let start = 0;
  let depth = 0;
  let quoted = false;
  let piped = false;
  for (let index = 0; index < line.length; index += 1) {
    const character = line[index];
    if (character === '"') quoted = !quoted;
    else if (!quoted && character === '|') piped = !piped;
    else if (!quoted && !piped && OPEN.includes(character)) depth += 1;
    else if (!quoted && !piped && CLOSE.includes(character)) depth = Math.max(0, depth - 1);
    else if (!quoted && !piped && depth === 0 && character === ';') {
      parts.push(line.slice(start, index));
      start = index + 1;
    }
  }
  parts.push(line.slice(start));
  return parts;
};

/** The first meaningful line's first word: the diagram's type. */
const diagramType = (lines) => {
  const first = lines.map((line) => line.trim()).find((line) => line && !line.startsWith('%%'));
  return first ? first.split(/\s+/)[0] : '';
};

/**
 * A flowchart's source with each unquoted node label, edge label and bracketed
 * subgraph title in double quotes (`A[Registry (draft)]` becomes
 * `A["Registry (draft)"]`, `A -->|calls (v2)| B` becomes `A -->|"calls (v2)"| B`),
 * or the source as it is: for another kind of diagram, for one with nothing to
 * quote, and line by line for a line that cannot be read with confidence.
 */
export const quoteFlowchartLabels = (source) => {
  const text = String(source ?? '');
  const lines = text.split('\n');
  if (!['flowchart', 'graph'].includes(diagramType(lines))) return text;
  let seenHeader = false;
  let inDescription = false;
  return lines
    .map((line) => {
      const trimmed = line.trim();
      if (inDescription) {
        if (trimmed.includes('}')) inDescription = false;
        return line;
      }
      if (!trimmed || trimmed.startsWith('%%')) return line;
      if (seenHeader && ACCESSIBILITY_BLOCK.test(trimmed)) {
        inDescription = true;
        return line;
      }
      if (!seenHeader) {
        seenHeader = true;
        // The header line: `flowchart LR`, possibly followed by `; A[...]`.
        const [header, ...rest] = splitStatements(line);
        if (!rest.length) return line;
        try {
          return [header, repairStatements(rest)].join(';');
        } catch (error) {
          if (error instanceof Unreadable) return line;
          throw error;
        }
      }
      try {
        return repairStatements(splitStatements(line));
      } catch (error) {
        if (error instanceof Unreadable) return line;
        throw error;
      }
    })
    .join('\n');
};

export default quoteFlowchartLabels;
