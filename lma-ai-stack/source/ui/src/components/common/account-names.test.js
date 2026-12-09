/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { describe, it, expect } from 'vitest';

import {
  namesInput,
  namesProblem,
  namesSummary,
  parsePhoneNumbers,
  parseShortNames,
  phoneNumbersProblem,
  phoneNumbersText,
  samePhoneNumbers,
  shortNamesText,
} from './account-names';

describe('phone numbers', () => {
  it('are typed separated by commas and shown with a +', () => {
    expect(parsePhoneNumbers(' +1 202 555 0123 ,, +44 20 7946 0018 ')).toEqual(['+1 202 555 0123', '+44 20 7946 0018']);
    expect(phoneNumbersText(['12025550123'])).toBe('+12025550123');
  });

  it('refuses what the server refuses', () => {
    expect(phoneNumbersProblem(['+1 (202) 555-0123', '0044 20 7946 0018'])).toBe('');
    expect(phoneNumbersProblem(['202 555 0123'])).toMatch(/country code, starting with \+/);
    expect(phoneNumbersProblem(['+1 202 CALL'])).toMatch(/only digits/);
    expect(phoneNumbersProblem(['+12345'])).toMatch(/7 to 15 digits/);
    expect(phoneNumbersProblem(['+0 202 555 0123'])).toMatch(/does not start with 0/);
    expect(phoneNumbersProblem(['+12025550101', '+12025550102', '+12025550103', '+12025550104'])).toMatch(/At most 3/);
    // The same number written twice is one number.
    expect(phoneNumbersProblem(['+12025550101', '+1 202 555 0101', '+12025550102', '+12025550103'])).toBe('');
  });

  it('are unchanged when each typed number is a kept one', () => {
    expect(samePhoneNumbers(['12025550123'], ['+1 202 555 0123'])).toBe(true);
    expect(samePhoneNumbers(['12025550123'], [])).toBe(false);
    expect(samePhoneNumbers([], [])).toBe(true);
  });
});

describe('short names', () => {
  it('are typed separated by commas and each kept once, ignoring case and spacing', () => {
    expect(parseShortNames(' Bob ,bob, Bobby  C ,, ')).toEqual(['Bob', 'Bobby C']);
    expect(shortNamesText(['Bob', 'Bobby'])).toBe('Bob, Bobby');
  });
});

describe('namesProblem', () => {
  it('accepts names within the limits', () => {
    expect(namesProblem('Robert Chen', ['Bob', 'Robert Chen'])).toBe('');
    expect(namesProblem('', [])).toBe('');
  });

  it('refuses what the server refuses', () => {
    expect(namesProblem('x'.repeat(101), [])).toMatch(/at most 100/);
    expect(namesProblem('', ['y'.repeat(51)])).toMatch(/at most 50/);
    expect(namesProblem('', ['a', 'b', 'c', 'd', 'e', 'f'])).toMatch(/At most 5/);
    expect(namesProblem('Bob <bob@example.com>', [])).toMatch(/< or >/);
  });
});

describe('namesInput and namesSummary', () => {
  it('sends the names trimmed', () => {
    expect(namesInput('  Robert  Chen ', 'Bob, bob')).toEqual({ displayName: 'Robert Chen', shortNames: ['Bob'] });
  });

  it('shows the display name with the short names, or the account name when there is none', () => {
    expect(namesSummary('Robert Chen', ['Bob'])).toBe('Robert Chen (Bob)');
    expect(namesSummary('', [], 'R. Chen')).toBe('R. Chen');
    expect(namesSummary(null, [])).toBe('-');
  });
});
