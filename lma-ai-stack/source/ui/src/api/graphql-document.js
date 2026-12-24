/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The one root field of a GraphQL operation, read without a GraphQL library.
 *
 * The LMA REST API serves one root field per request (`POST <api>/op/<field>`
 * with `{"arguments": {...}}`) and answers with the field's value, holding every
 * field of its return type. The web UI keeps its `graphql({ query, variables })`
 * call shape, so it needs three things from each document, and this module
 * gives them:
 *
 * - the operation type and the root field's name;
 * - the field's arguments, with the operation's variables (and their defaults)
 *   put in, as GraphQL resolves them: a variable that was not given and has no
 *   default leaves its argument (or input object field) out, an explicit `null`
 *   passes `null`, and an enum literal is its name;
 * - the selection set, so the value can be reduced to the fields the document
 *   selected, under their aliases (`select`), as AppSync answered.
 *
 * It is a port of `lma_api_client/document.py` (the backends' reader). Only
 * what an operation document can hold is read: one operation, with variable
 * definitions, directives (read and ignored) and inline fragments in nested
 * selections (merged). A document selecting more than one root field, aliasing
 * it or spreading a fragment at the root is refused, as
 * `scripts/api/graphql_documents.py` holds every document in the repository to
 * that rule.
 */

/* eslint-disable max-classes-per-file */
export class DocumentError extends Error {
  constructor(message) {
    super(message);
    this.name = 'DocumentError';
  }
}

// ── lexer ──────────────────────────────────────────────────────────────────

const TOKEN =
  // eslint-disable-next-line max-len
  /([\s,\ufeff]+|#[^\n\r]*)|(\.\.\.)|("""(?:\\"""|[^"]|"(?!""))*""")|("(?:\\.|[^"\\\n\r])*")|(-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)|([_A-Za-z][_0-9A-Za-z]*)|([!$&():=@[\]{|}])/y;
const KINDS = [null, 'ignored', 'spread', 'block', 'string', 'number', 'name', 'punct'];

const ESCAPES = { '"': '"', '\\': '\\', '/': '/', b: '\b', f: '\f', n: '\n', r: '\r', t: '\t' };

const stringValue = (raw) => {
  let out = '';
  let i = 1;
  const end = raw.length - 1;
  while (i < end) {
    const ch = raw[i];
    if (ch !== '\\') {
      out += ch;
      i += 1;
    } else {
      const next = raw[i + 1];
      if (next === 'u') {
        out += String.fromCharCode(parseInt(raw.slice(i + 2, i + 6), 16));
        i += 6;
      } else if (Object.prototype.hasOwnProperty.call(ESCAPES, next)) {
        out += ESCAPES[next];
        i += 2;
      } else {
        throw new DocumentError(`Invalid escape \\${next} in a string`);
      }
    }
  }
  return out;
};

const blockStringValue = (raw) => {
  let lines = raw
    .slice(3, -3)
    .replace(/\\"""/g, '"""')
    .split(/\r\n|\n|\r/);
  let indent = null;
  lines.slice(1).forEach((line) => {
    const stripped = line.replace(/^[ \t]+/, '');
    if (stripped) {
      const width = line.length - stripped.length;
      indent = indent === null ? width : Math.min(indent, width);
    }
  });
  if (indent) lines = [lines[0], ...lines.slice(1).map((line) => line.slice(indent))];
  while (lines.length && !lines[0].trim()) lines.shift();
  while (lines.length && !lines[lines.length - 1].trim()) lines.pop();
  return lines.join('\n');
};

const tokenize = (text) => {
  const tokens = [];
  let pos = 0;
  while (pos < text.length) {
    TOKEN.lastIndex = pos;
    const match = TOKEN.exec(text);
    if (!match) throw new DocumentError(`Unexpected character ${JSON.stringify(text[pos])} at offset ${pos}`);
    pos = TOKEN.lastIndex;
    const group = match.findIndex((value, index) => index > 0 && value !== undefined);
    const kind = KINDS[group];
    if (kind !== 'ignored') tokens.push([kind, match[group]]);
  }
  tokens.push(['eof', '']);
  return tokens;
};

// ── parser ─────────────────────────────────────────────────────────────────

const UNSET = Symbol('unset');

// Unresolved argument values: a variable, a list and an input object.
const VARIABLE = Symbol('variable');
const LIST = Symbol('list');
const OBJECT = Symbol('object');
const variable = (name) => ({ [VARIABLE]: true, name });
const listValue = (items) => ({ [LIST]: true, items });
const objectValue = (fields) => ({ [OBJECT]: true, fields });
const isTagged = (value, tag) => value !== null && typeof value === 'object' && value[tag] === true;

/** One selected field: `{ name, alias, selections }`; `key` is the alias or the name. */
const field = (name, alias = null, selections = []) => ({ name, alias, selections, key: alias || name });

const merge = (found) => {
  const merged = new Map();
  found.forEach(([item]) => {
    if (merged.has(item.key)) {
      const earlier = merged.get(item.key);
      merged.set(
        item.key,
        field(earlier.name, earlier.alias, merge([...earlier.selections, ...item.selections].map((s) => [s, []]))),
      );
    } else {
      merged.set(item.key, item);
    }
  });
  return [...merged.values()];
};

class Parser {
  constructor(text) {
    this.tokens = tokenize(text);
    this.pos = 0;
  }

  peek() {
    return this.tokens[Math.min(this.pos, this.tokens.length - 1)];
  }

  take() {
    const token = this.tokens[this.pos];
    this.pos += 1;
    return token;
  }

  at(kind, value) {
    const [tkind, tvalue] = this.peek();
    return tkind === kind && (value === undefined || tvalue === value);
  }

  expect(kind, value) {
    const [tkind, tvalue] = this.take();
    if (tkind !== kind || (value !== undefined && tvalue !== value)) {
      throw new DocumentError(`Expected ${JSON.stringify(value || kind)}, found ${JSON.stringify(tvalue || tkind)}`);
    }
    return tvalue;
  }

  skip(kind, value) {
    if (this.at(kind, value)) {
      this.pos += 1;
      return true;
    }
    return false;
  }

  document() {
    let operation = 'query';
    let variables = [];
    if (!this.at('punct', '{')) {
      operation = this.expect('name');
      if (!['query', 'mutation', 'subscription'].includes(operation)) {
        throw new DocumentError(`Expected an operation, found ${JSON.stringify(operation)}`);
      }
      if (this.at('name')) this.take();
      if (this.at('punct', '(')) variables = this.variableDefinitions();
      this.directives();
    }
    const selections = this.selectionSet(true);
    if (!this.at('eof')) {
      throw new DocumentError('The document holds more than one definition; send one operation per request');
    }
    return { operation, variables, selections };
  }

  variableDefinitions() {
    this.expect('punct', '(');
    const found = [];
    while (!this.skip('punct', ')')) {
      this.expect('punct', '$');
      const name = this.expect('name');
      this.expect('punct', ':');
      this.typeReference();
      const fallback = this.skip('punct', '=') ? this.value(true) : UNSET;
      this.directives();
      found.push([name, fallback]);
    }
    return found;
  }

  typeReference() {
    if (this.skip('punct', '[')) {
      this.typeReference();
      this.expect('punct', ']');
    } else {
      this.expect('name');
    }
    this.skip('punct', '!');
  }

  directives() {
    while (this.skip('punct', '@')) {
      this.expect('name');
      if (this.at('punct', '(')) this.arguments();
    }
  }

  selectionSet(root = false) {
    this.expect('punct', '{');
    const found = [];
    while (!this.skip('punct', '}')) {
      if (this.skip('spread')) {
        if (this.at('name') && this.peek()[1] !== 'on') throw new DocumentError('Fragment spreads are not supported');
        if (this.skip('name', 'on')) this.expect('name');
        this.directives();
        if (root) throw new DocumentError('A fragment is spread at the root');
        this.selectionSet().forEach((item) => found.push([item, []]));
      } else {
        const first = this.expect('name');
        let alias = null;
        let name = first;
        if (this.skip('punct', ':')) {
          alias = first;
          name = this.expect('name');
        }
        const args = this.at('punct', '(') ? this.arguments() : [];
        this.directives();
        const sub = this.at('punct', '{') ? this.selectionSet() : [];
        found.push([field(name, alias, sub), args]);
      }
    }
    return root ? found : merge(found);
  }

  arguments() {
    this.expect('punct', '(');
    const found = [];
    while (!this.skip('punct', ')')) {
      const name = this.expect('name');
      this.expect('punct', ':');
      found.push([name, this.value(false)]);
    }
    return found;
  }

  value(constant) {
    const [kind, raw] = this.take();
    if (kind === 'punct' && raw === '$') {
      if (constant) throw new DocumentError('A variable cannot appear in a default value');
      return variable(this.expect('name'));
    }
    if (kind === 'number') return Number(raw);
    if (kind === 'string') return stringValue(raw);
    if (kind === 'block') return blockStringValue(raw);
    if (kind === 'name') {
      if (raw === 'true') return true;
      if (raw === 'false') return false;
      if (raw === 'null') return null;
      return raw; // an enum value is its name
    }
    if (kind === 'punct' && raw === '[') {
      const items = [];
      while (!this.skip('punct', ']')) items.push(this.value(constant));
      return listValue(items);
    }
    if (kind === 'punct' && raw === '{') {
      const fields = [];
      while (!this.skip('punct', '}')) {
        const name = this.expect('name');
        this.expect('punct', ':');
        fields.push([name, this.value(constant)]);
      }
      return objectValue(fields);
    }
    throw new DocumentError(`Unexpected ${JSON.stringify(raw || kind)} where a value was expected`);
  }
}

const resolve = (value, variables) => {
  if (isTagged(value, VARIABLE)) {
    return Object.prototype.hasOwnProperty.call(variables, value.name) && variables[value.name] !== undefined
      ? variables[value.name]
      : UNSET;
  }
  if (isTagged(value, LIST)) {
    return value.items.map((item) => {
      const resolved = resolve(item, variables);
      return resolved === UNSET ? null : resolved;
    });
  }
  if (isTagged(value, OBJECT)) {
    const out = {};
    value.fields.forEach(([name, item]) => {
      const resolved = resolve(item, variables);
      if (resolved !== UNSET) out[name] = resolved;
    });
    return out;
  }
  return value;
};

const parsed = new Map();

const parseDocument = (query) => {
  if (typeof query !== 'string' || !query.trim()) throw new DocumentError('The query is empty');
  if (parsed.has(query)) return parsed.get(query);
  const document = new Parser(query).document();
  if (document.selections.length !== 1) {
    throw new DocumentError(
      `The document selects ${document.selections.length} root fields; the API serves one per request`,
    );
  }
  const [root] = document.selections[0];
  if (root.alias && root.alias !== root.name) {
    throw new DocumentError('The root field is aliased; the API answers it under its own name');
  }
  if (parsed.size > 500) parsed.clear();
  parsed.set(query, document);
  return document;
};

/**
 * The operation's root field: `{ operation, name, arguments, selections }`,
 * its arguments resolved against `variables`. Throws `DocumentError` for a
 * document that is not one operation selecting one unaliased root field.
 * A variable given as `undefined` counts as not given, as Amplify sent it.
 */
export const parseRootField = (query, variables = {}) => {
  const document = parseDocument(query);
  const [root, rawArguments] = document.selections[0];
  const given = variables || {};
  const values = {};
  document.variables.forEach(([name, fallback]) => {
    if (Object.prototype.hasOwnProperty.call(given, name) && given[name] !== undefined) {
      values[name] = given[name];
    } else if (fallback !== UNSET) {
      values[name] = resolve(fallback, {});
    }
  });
  const args = {};
  rawArguments.forEach(([name, raw]) => {
    const resolved = resolve(raw, values);
    if (resolved !== UNSET) args[name] = resolved;
  });
  return { operation: document.operation, name: root.name, arguments: args, selections: root.selections };
};

/**
 * `value` reduced to the fields `selections` names, under their aliases. A
 * selected field the value lacks is `null`, as GraphQL answers a nullable
 * field it has no value for; `__typename` is kept when the value carries it.
 */
export const select = (value, selections) => {
  if (value === null || value === undefined || !selections || selections.length === 0) return value;
  if (Array.isArray(value)) return value.map((item) => select(item, selections));
  if (typeof value !== 'object') return value;
  const out = {};
  selections.forEach((item) => {
    if (item.name === '__typename') {
      if ('__typename' in value) out[item.key] = value['__typename']; // eslint-disable-line dot-notation
      return;
    }
    const inner = value[item.name];
    out[item.key] = select(inner === undefined ? null : inner, item.selections);
  });
  return out;
};
