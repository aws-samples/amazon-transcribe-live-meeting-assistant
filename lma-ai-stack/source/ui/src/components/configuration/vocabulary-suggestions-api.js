/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

// The GraphQL documents behind the custom vocabulary suggestions panel of the
// Amazon Transcribe section, and the rules for what the panel sends.

const VOCABULARY_FIELDS = `
        Name
        LanguageCode
        State
        FailureReason
        LastModifiedTime
`;

export const listVocabularySuggestionsQuery = `
  query ListVocabularySuggestions {
    listVocabularySuggestions {
      Enabled
      LanguageCode
      ConfiguredVocabulary
      Problem
      Vocabulary {${VOCABULARY_FIELDS}}
      Suggestions {
        SuggestionId
        LanguageCode
        Term
        Phrase
        DisplayAs
        HeardAs
        Reason
        SuggestedCount
        Meetings
        FirstSuggestedAt
        LastSuggestedAt
      }
    }
  }
`;

const DECISION_FIELDS = `
      Success
      Message
      VocabularyName
      VocabularyState
      Outcomes {
        SuggestionId
        Applied
        Message
      }
`;

export const acceptVocabularySuggestionsMutation = `
  mutation AcceptVocabularySuggestions($input: AcceptVocabularySuggestionsInput!) {
    acceptVocabularySuggestions(input: $input) {${DECISION_FIELDS}}
  }
`;

export const rejectVocabularySuggestionsMutation = `
  mutation RejectVocabularySuggestions($input: RejectVocabularySuggestionsInput!) {
    rejectVocabularySuggestions(input: $input) {${DECISION_FIELDS}}
  }
`;

/**
 * The accept request for the selected suggestions: each with the Admin's edits
 * of its phrase and display form, where there are any. The vocabulary is not
 * named: the backend adds to the configured one only.
 */
export const acceptInput = (selected, edits) => ({
  Items: selected.map((suggestion) => {
    const edit = edits[suggestion.SuggestionId] || {};
    const item = { SuggestionId: suggestion.SuggestionId };
    if (edit.Phrase !== undefined && edit.Phrase !== suggestion.Phrase) item.Phrase = edit.Phrase.trim();
    if (edit.DisplayAs !== undefined && edit.DisplayAs !== (suggestion.DisplayAs || '')) {
      item.DisplayAs = edit.DisplayAs.trim();
    }
    return item;
  }),
});
