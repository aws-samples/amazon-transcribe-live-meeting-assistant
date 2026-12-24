/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The custom vocabulary suggestions panel of the Amazon Transcribe section. What
 * is asserted: nothing is read until it is opened; the pending suggestions are
 * listed with how each was heard; the selected ones are accepted with the
 * Admin's edits into the configured custom vocabulary, or rejected; each
 * suggestion that was not applied says why; and the panel says when
 * suggestions are off and when there is no vocabulary to add to.
 */
import React from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import VocabularySuggestions from './VocabularySuggestions';
import { acceptInput } from './vocabulary-suggestions-api';

const { graphqlMock } = vi.hoisted(() => ({ graphqlMock: vi.fn() }));
vi.mock('../../api/client-shim', () => ({ generateClient: () => ({ graphql: graphqlMock }) }));

const KUBE = {
  SuggestionId: 'en-US#aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  LanguageCode: 'en-US',
  Term: 'Kubernetes',
  Phrase: 'Kubernetes',
  DisplayAs: null,
  HeardAs: ['cube and eighties', 'cuban eighties'],
  Reason: 'container platform',
  SuggestedCount: 3,
  Meetings: ['m-1'],
  LastSuggestedAt: '2026-12-04T10:00:00.000Z',
};
const AWS = {
  ...KUBE,
  SuggestionId: 'en-US#bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
  Term: 'AWS',
  Phrase: 'A.W.S.',
  DisplayAs: 'AWS',
  HeardAs: ['a w s'],
};

const listing = (overrides = {}) => ({
  data: {
    listVocabularySuggestions: {
      Enabled: true,
      LanguageCode: 'en-US',
      ConfiguredVocabulary: 'lma-terms',
      Problem: null,
      Vocabulary: { Name: 'lma-terms', LanguageCode: 'en-US', State: 'READY' },
      Suggestions: [KUBE, AWS],
      ...overrides,
    },
  },
});

const callsOf = (operation) => graphqlMock.mock.calls.filter(([request]) => request.query.includes(operation));

const open = async () => {
  fireEvent.click(screen.getByText('Custom vocabulary suggestions'));
  await screen.findByText('cube and eighties · cuban eighties');
};

describe('VocabularySuggestions', () => {
  beforeEach(() => {
    graphqlMock.mockReset();
    graphqlMock.mockImplementation(async (request) => {
      if (request.query.includes('mutation AcceptVocabularySuggestions')) {
        return {
          data: {
            acceptVocabularySuggestions: {
              Success: false,
              Message: 'Added 1 phrase to lma-terms; Amazon Transcribe is updating it, which takes a few minutes.',
              VocabularyName: 'lma-terms',
              VocabularyState: 'PENDING',
              Outcomes: [
                { SuggestionId: KUBE.SuggestionId, Applied: true, Message: 'added to lma-terms' },
                { SuggestionId: AWS.SuggestionId, Applied: false, Message: 'the phrase may not contain spaces' },
              ],
            },
          },
        };
      }
      if (request.query.includes('mutation RejectVocabularySuggestions')) {
        return {
          data: {
            rejectVocabularySuggestions: {
              Success: true,
              Message: 'Rejected 1 suggestion.',
              Outcomes: [{ SuggestionId: KUBE.SuggestionId, Applied: true, Message: 'rejected' }],
            },
          },
        };
      }
      return listing();
    });
  });

  it('reads nothing until it is opened, then lists the pending suggestions', async () => {
    render(<VocabularySuggestions />);
    expect(graphqlMock).not.toHaveBeenCalled();
    await open();
    expect(callsOf('query ListVocabularySuggestions')).toHaveLength(1);
    expect(screen.getByText('Kubernetes')).toBeTruthy();
    expect(screen.getByLabelText('Phrase for AWS').value).toBe('A.W.S.');
    expect(screen.getByLabelText('Display form for AWS').value).toBe('AWS');
    expect(screen.getByText('READY (en-US)')).toBeTruthy();
  });

  it('accepts the selected suggestions with the edits made, and says why one was not added', async () => {
    render(<VocabularySuggestions />);
    await open();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Select Kubernetes' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Select AWS' }));
    fireEvent.change(screen.getByLabelText('Display form for Kubernetes'), { target: { value: 'K8s' } });
    fireEvent.click(screen.getByRole('button', { name: 'Accept into lma-terms' }));
    await waitFor(() => expect(callsOf('mutation AcceptVocabularySuggestions')).toHaveLength(1));
    expect(callsOf('mutation AcceptVocabularySuggestions')[0][0].variables.input).toEqual({
      Items: [{ SuggestionId: KUBE.SuggestionId, DisplayAs: 'K8s' }, { SuggestionId: AWS.SuggestionId }],
    });
    expect(await screen.findByText(/Added 1 phrase to lma-terms/)).toBeTruthy();
    expect(screen.getByText('AWS: the phrase may not contain spaces')).toBeTruthy();
    // The list is read again afterwards.
    await waitFor(() => expect(callsOf('query ListVocabularySuggestions')).toHaveLength(2));
  });

  it('says before an accept that a meeting starting during the update may not use the vocabulary', async () => {
    render(<VocabularySuggestions />);
    await open();
    expect(graphqlMock.mock.calls.filter(([request]) => request.query.includes('mutation'))).toHaveLength(0);
    expect(screen.getByText(/Amazon Transcribe takes a few minutes to update the vocabulary/)).toBeTruthy();
    expect(screen.getByText(/a meeting that starts meanwhile may not be able to use it/)).toBeTruthy();
  });

  it('rejects the selected suggestions', async () => {
    render(<VocabularySuggestions />);
    await open();
    expect(screen.getByRole('button', { name: 'Reject' }).disabled).toBe(true);
    fireEvent.click(screen.getByRole('checkbox', { name: 'Select Kubernetes' }));
    fireEvent.click(screen.getByRole('button', { name: 'Reject' }));
    await waitFor(() => expect(callsOf('mutation RejectVocabularySuggestions')).toHaveLength(1));
    expect(callsOf('mutation RejectVocabularySuggestions')[0][0].variables.input).toEqual({
      SuggestionIds: [KUBE.SuggestionId],
    });
    expect(await screen.findByText('Rejected 1 suggestion.')).toBeTruthy();
  });

  it('says when suggestions are off and when there is no vocabulary to add to', async () => {
    graphqlMock.mockResolvedValue(
      listing({
        Enabled: false,
        ConfiguredVocabulary: null,
        Vocabulary: null,
        Problem: 'No custom vocabulary is configured. Create one in Amazon Transcribe for the meeting language.',
      }),
    );
    render(<VocabularySuggestions />);
    await open();
    expect(screen.getByText(/Suggestions are off/)).toBeTruthy();
    expect(screen.getByText(/No custom vocabulary is configured/)).toBeTruthy();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Select Kubernetes' }));
    expect(screen.getByRole('button', { name: 'Accept' }).disabled).toBe(true);
    // Nothing to accept into, so no note about the update.
    expect(screen.queryByText(/takes a few minutes to update/)).toBeNull();
  });

  it('shows an error the backend gives for a list it could not read', async () => {
    graphqlMock.mockRejectedValue({ errors: [{ message: 'only an Admin may review custom vocabulary suggestions' }] });
    render(<VocabularySuggestions />);
    fireEvent.click(screen.getByText('Custom vocabulary suggestions'));
    const alert = await screen.findByText('The suggestions could not be read');
    expect(within(alert.closest('[class]').parentElement).getByText(/only an Admin/)).toBeTruthy();
  });
});

describe('acceptInput', () => {
  it('sends only the edits that change something, and never names a vocabulary', () => {
    expect(acceptInput([KUBE], {})).toEqual({ Items: [{ SuggestionId: KUBE.SuggestionId }] });
    expect(acceptInput([AWS], { [AWS.SuggestionId]: { Phrase: ' A.W.S. ', DisplayAs: '' } })).toEqual({
      Items: [{ SuggestionId: AWS.SuggestionId, Phrase: 'A.W.S.', DisplayAs: '' }],
    });
  });
});
