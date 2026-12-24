/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { describe, expect, it } from 'vitest';
import { DocumentError, parseRootField, select } from './graphql-document';

describe('parseRootField', () => {
  it('reads the operation, the root field and its variables by argument name', () => {
    const root = parseRootField('query GetCall($callId: ID!) { getCall(CallId: $callId) { CallId Owner } }', {
      callId: 'c-1',
    });
    expect(root.operation).toBe('query');
    expect(root.name).toBe('getCall');
    expect(root.arguments).toEqual({ CallId: 'c-1' });
    expect(root.selections.map((s) => s.name)).toEqual(['CallId', 'Owner']);
  });

  it('reads literal arguments: strings, numbers, booleans, null, enums, lists and objects', () => {
    const root = parseRootField(
      `mutation {
        updateThing(
          name: "a \\"quoted\\" \\u00e9 name"
          limit: 50
          ratio: 1.5e2
          on: true
          off: false
          none: null
          kind: ADMIN
          tags: ["x", 2]
          input: { a: { b: [1, { c: "d" }] } }
        ) { id }
      }`,
    );
    expect(root.operation).toBe('mutation');
    expect(root.arguments).toEqual({
      name: 'a "quoted" é name',
      limit: 50,
      ratio: 150,
      on: true,
      off: false,
      none: null,
      kind: 'ADMIN',
      tags: ['x', 2],
      input: { a: { b: [1, { c: 'd' }] } },
    });
  });

  it('puts in defaults and leaves out arguments whose variable was not given', () => {
    const query = `query L($start: AWSDateTime!, $limit: Int = 25, $next: String, $f: String = "x") {
      listCallsDateRange(startDateTime: $start, limit: $limit, nextToken: $next, input: { filter: $f, other: $next }) {
        Calls { CallId }
      }
    }`;
    expect(parseRootField(query, { start: 's', next: undefined }).arguments).toEqual({
      startDateTime: 's',
      limit: 25,
      input: { filter: 'x' },
    });
    expect(parseRootField(query, { start: 's', limit: 5, next: null }).arguments).toEqual({
      startDateTime: 's',
      limit: 5,
      nextToken: null,
      input: { filter: 'x', other: null },
    });
  });

  it('reads a list of variables, with a missing one as null', () => {
    const root = parseRootField('query Q($a: ID, $b: ID) { many(ids: [$a, $b]) { id } }', { a: '1' });
    expect(root.arguments).toEqual({ ids: ['1', null] });
  });

  it('reads block strings, comments and directives', () => {
    const root = parseRootField(
      `
      # a comment
      query Q($x: ID!) @deprecated {
        getThing(text: """
          two
            lines
        """, id: $x) @include(if: true) { id }
      }`,
      { x: 'k' },
    );
    expect(root.arguments).toEqual({ text: 'two\n  lines', id: 'k' });
  });

  it('reads a subscription and an anonymous query', () => {
    expect(parseRootField('subscription S { onCreateCall { CallId } }').operation).toBe('subscription');
    expect(parseRootField('{ listUsers { users { username } } }').name).toBe('listUsers');
  });

  it('refuses what one REST request cannot carry', () => {
    expect(() => parseRootField('query Q { a { x } b { y } }')).toThrow(/2 root fields/);
    expect(() => parseRootField('query Q { first: a { x } }')).toThrow(/aliased/);
    expect(() => parseRootField('query Q { ...F } fragment F on Query { a }')).toThrow(DocumentError);
    expect(() => parseRootField('query A { a } query B { b }')).toThrow(/more than one definition/);
    expect(() => parseRootField('')).toThrow(/empty/);
    expect(() => parseRootField('query Q { a(x: $v) { y } } %')).toThrow(DocumentError);
  });

  it('merges inline fragments in nested selections', () => {
    const root = parseRootField('query Q { getCall(CallId: "c") { CallId ... on Call { Owner CallId } } }');
    expect(root.selections.map((s) => s.name)).toEqual(['CallId', 'Owner']);
  });
});

describe('select', () => {
  const { selections } = parseRootField(
    'query Q { getCall(CallId: "c") { CallId owner: Owner Labels { Key } Missing __typename } }',
  );

  it('keeps the selected fields under their aliases, and answers absent ones with null', () => {
    const value = { CallId: 'c', Owner: 'o', Labels: [{ Key: 'k', Value: 'v' }], Extra: 1 };
    expect(select(value, selections)).toEqual({ CallId: 'c', owner: 'o', Labels: [{ Key: 'k' }], Missing: null });
  });

  it('keeps __typename only when the value has it, and passes null and lists through', () => {
    // eslint-disable-next-line no-underscore-dangle
    expect(select({ CallId: 'c', __typename: 'Call' }, selections).__typename).toBe('Call');
    expect(select(null, selections)).toBeNull();
    expect(select([{ CallId: 'a' }], selections)[0].CallId).toBe('a');
  });
});
