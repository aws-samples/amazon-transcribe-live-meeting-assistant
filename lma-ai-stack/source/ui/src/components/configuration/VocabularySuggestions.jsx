/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Custom vocabulary suggestions, inside the Configuration page's Amazon
 * Transcribe section.
 *
 * Lists the terms finished meetings suggested adding to the Amazon Transcribe
 * custom vocabulary (heard as -> term, with the phrase and display form that
 * would be added), and lets an Admin accept the selected ones into the
 * section's Custom vocabulary, as the profile in force names it, or reject
 * them, so the same pairs are not suggested again. A phrase and a display form
 * can be edited before accepting; the backend checks both against Amazon
 * Transcribe's rules and reports each suggestion's outcome.
 *
 * This acts on Amazon Transcribe and on the suggestions, not on the profile the
 * page shows, so it works whichever profile is open and is never part of a
 * save. It reads nothing until it is opened.
 */
import React, { useState } from 'react';
import PropTypes from 'prop-types';
import { ConsoleLogger } from 'aws-amplify/utils';
import {
  Alert,
  Box,
  Button,
  ExpandableSection,
  FormField,
  Input,
  SpaceBetween,
  StatusIndicator,
  Table,
} from '@cloudscape-design/components';
import { generateClient } from '../../api/client-shim';

import {
  acceptInput,
  acceptVocabularySuggestionsMutation,
  listVocabularySuggestionsQuery,
  rejectVocabularySuggestionsMutation,
} from './vocabulary-suggestions-api';

const logger = new ConsoleLogger('VocabularySuggestions');
const client = generateClient();

const errorMessage = (error) => error?.errors?.[0]?.message || error?.message || 'The request failed.';

// Shown beside the Accept button, before an accept rather than only after one.
const ACCEPT_TIMING_NOTE =
  'Accept between meetings: Amazon Transcribe takes a few minutes to update the vocabulary, ' +
  'and a meeting that starts meanwhile may not be able to use it.';

const STATE_INDICATOR = { READY: 'success', PENDING: 'in-progress', FAILED: 'error' };

const VocabularyState = ({ vocabulary = null }) => {
  if (!vocabulary) return null;
  const text = vocabulary.FailureReason
    ? `${vocabulary.State}: ${vocabulary.FailureReason}`
    : `${vocabulary.State} (${vocabulary.LanguageCode})`;
  return <StatusIndicator type={STATE_INDICATOR[vocabulary.State] || 'info'}>{text}</StatusIndicator>;
};

VocabularyState.propTypes = {
  vocabulary: PropTypes.shape({
    State: PropTypes.string,
    LanguageCode: PropTypes.string,
    FailureReason: PropTypes.string,
  }),
};

// An editable cell: the Admin's edit when there is one, else the suggestion's own.
const renderEditable = (item, field, label, { edited, edit }, placeholder) => (
  <Input
    value={edited(item, field)}
    ariaLabel={`${label} for ${item.Term}`}
    placeholder={placeholder}
    onChange={({ detail }) => edit(item, field, detail.value)}
  />
);

const suggestionColumns = (handlers) => [
  { id: 'term', header: 'Suggested term', cell: (item) => item.Term },
  { id: 'heard', header: 'Heard as', cell: (item) => (item.HeardAs || []).join(' · ') },
  { id: 'phrase', header: 'Phrase', cell: (item) => renderEditable(item, 'Phrase', 'Phrase', handlers) },
  {
    id: 'display',
    header: 'Display as',
    cell: (item) => renderEditable(item, 'DisplayAs', 'Display form', handlers, 'As the phrase'),
  },
  { id: 'language', header: 'Language', cell: (item) => item.LanguageCode },
  { id: 'count', header: 'Times suggested', cell: (item) => item.SuggestedCount },
  { id: 'reason', header: 'Why', cell: (item) => item.Reason || '' },
  { id: 'last', header: 'Last suggested', cell: (item) => (item.LastSuggestedAt || '').slice(0, 10) },
];

const VocabularySuggestions = () => {
  const [status, setStatus] = useState('idle');
  const [data, setData] = useState(null);
  const [loadError, setLoadError] = useState('');
  const [selected, setSelected] = useState([]);
  const [edits, setEdits] = useState({});
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);

  const load = async () => {
    setStatus('loading');
    setLoadError('');
    try {
      const response = await client.graphql({ query: listVocabularySuggestionsQuery });
      const list = response?.data?.listVocabularySuggestions || {};
      setData(list);
      setSelected([]);
      setEdits({});
      setStatus('loaded');
    } catch (error) {
      logger.error('Could not list the vocabulary suggestions', error);
      setLoadError(errorMessage(error));
      setStatus('error');
    }
  };

  const decide = async (query, field, input) => {
    setBusy(true);
    setResult(null);
    try {
      const response = await client.graphql({ query, variables: { input } });
      const decision = response?.data?.[field];
      setResult({ type: decision?.Success ? 'success' : 'warning', decision });
      await load();
    } catch (error) {
      logger.error(`${field} failed`, error);
      setResult({ type: 'error', decision: { Message: errorMessage(error), Outcomes: [] } });
    } finally {
      setBusy(false);
    }
  };

  const accept = () =>
    decide(acceptVocabularySuggestionsMutation, 'acceptVocabularySuggestions', acceptInput(selected, edits));
  const reject = () =>
    decide(rejectVocabularySuggestionsMutation, 'rejectVocabularySuggestions', {
      SuggestionIds: selected.map((suggestion) => suggestion.SuggestionId),
    });

  const edit = (suggestion, field, value) =>
    setEdits((previous) => ({
      ...previous,
      [suggestion.SuggestionId]: { ...previous[suggestion.SuggestionId], [field]: value },
    }));
  const edited = (suggestion, field) => {
    const value = edits[suggestion.SuggestionId]?.[field];
    return value === undefined ? suggestion[field] || '' : value;
  };

  const suggestions = data?.Suggestions || [];
  const vocabulary = data?.ConfiguredVocabulary || '';
  const columns = suggestionColumns({ edited, edit });

  return (
    <ExpandableSection
      headerText="Custom vocabulary suggestions"
      headerDescription="Terms finished meetings suggest adding to the Amazon Transcribe custom vocabulary."
      onChange={({ detail }) => {
        if (detail.expanded && status === 'idle') load();
      }}
    >
      <SpaceBetween size="m">
        {status === 'loading' && !data && <StatusIndicator type="loading">Loading suggestions</StatusIndicator>}
        {status === 'error' && (
          <Alert type="error" header="The suggestions could not be read">
            {loadError}
          </Alert>
        )}
        {data && !data.Enabled && (
          <Alert type="info">
            Suggestions are off. Turn on Suggest custom vocabulary terms after each meeting in this section and save to
            have each finished meeting read once for terms Amazon Transcribe probably misheard. Each pass is one model
            call, shown on the meeting&apos;s cost estimate.
          </Alert>
        )}
        {data?.Problem && <Alert type="warning">{data.Problem}</Alert>}
        {data && (
          <SpaceBetween direction="horizontal" size="l">
            <FormField
              label="Accepted terms are added to"
              description="The Custom vocabulary above, as the profile in force names it."
            >
              {vocabulary || 'No vocabulary is configured'}
            </FormField>
            {data.Vocabulary && (
              <FormField label="State">
                <VocabularyState vocabulary={data.Vocabulary} />
              </FormField>
            )}
          </SpaceBetween>
        )}
        {result && (
          <Alert type={result.type} dismissible onDismiss={() => setResult(null)}>
            <SpaceBetween size="xxs">
              <span>{result.decision?.Message}</span>
              {(result.decision?.Outcomes || [])
                .filter((outcome) => !outcome.Applied)
                .map((outcome) => (
                  <span key={outcome.SuggestionId}>
                    {`${suggestions.find((s) => s.SuggestionId === outcome.SuggestionId)?.Term || 'A suggestion'}: ${
                      outcome.Message
                    }`}
                  </span>
                ))}
            </SpaceBetween>
          </Alert>
        )}
        {data && (
          <Table
            items={suggestions}
            columnDefinitions={columns}
            trackBy="SuggestionId"
            selectionType="multi"
            selectedItems={selected}
            onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
            ariaLabels={{
              selectionGroupLabel: 'Suggestions',
              allItemsSelectionLabel: () => 'Select every suggestion',
              itemSelectionLabel: (_selection, item) => `Select ${item.Term}`,
            }}
            variant="embedded"
            wrapLines
            header={
              <Box float="right">
                <SpaceBetween direction="horizontal" size="xs" alignItems="center">
                  {vocabulary && (
                    <Box variant="small" color="text-body-secondary">
                      {ACCEPT_TIMING_NOTE}
                    </Box>
                  )}
                  <Button iconName="refresh" ariaLabel="Refresh suggestions" onClick={load} disabled={busy} />
                  <Button onClick={reject} disabled={busy || selected.length === 0}>
                    Reject
                  </Button>
                  <Button
                    variant="primary"
                    onClick={accept}
                    loading={busy}
                    disabled={busy || selected.length === 0 || !vocabulary}
                  >
                    {vocabulary ? `Accept into ${vocabulary}` : 'Accept'}
                  </Button>
                </SpaceBetween>
              </Box>
            }
            empty={<Box textAlign="center">No suggestions are waiting.</Box>}
          />
        )}
      </SpaceBetween>
    </ExpandableSection>
  );
};

export default VocabularySuggestions;
