/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Says, above a meeting's transcript, that the deployment's Retention settings
 * delete it after the summary: when it is due to be deleted, or when it was.
 * The transcript deletion function writes both times onto the meeting record
 * (TranscriptDeletionScheduledFor, TranscriptDeletedAt); a meeting with
 * neither shows nothing. Once deleted, it says what was kept: the deletion
 * records what it removed (TranscriptDeletionScope), and "raw_content" keeps
 * the whiteboards, the files shared in the meeting and the links shared in its
 * chat. See docs/transcript-deletion.md.
 */
import React from 'react';
import { Alert } from '@cloudscape-design/components';

/* eslint-disable react/prop-types */

const formatTime = (iso) => {
  const when = new Date(iso);
  return Number.isNaN(when.getTime()) ? iso : when.toLocaleString();
};

/** The scope of a deletion that removed the transcript alone (lma_config.transcript_deletion). */
export const RAW_CONTENT_SCOPE = 'raw_content';

/** What a deletion kept, in words, by the scope it recorded. */
export const keptSentence = (scope) =>
  scope === RAW_CONTENT_SCOPE
    ? 'The summary, the whiteboards, the files shared in the meeting and the links shared in its chat are kept.'
    : 'The summary is kept.';

const TranscriptDeletionNotice = ({ deletedAt, scheduledFor, scope }) => {
  if (deletedAt) {
    return (
      <Alert type="info" header="Transcript deleted">
        {`This meeting's transcript was deleted on ${formatTime(deletedAt)}, as this deployment's ` +
          `Retention settings require once a meeting is summarized. ${keptSentence(scope)}`}
      </Alert>
    );
  }
  if (scheduledFor) {
    return (
      <Alert type="warning" header="Transcript to be deleted">
        {`This meeting's transcript will be deleted at ${formatTime(scheduledFor)}, as this ` +
          "deployment's Retention settings require. Download it before then if you need a copy. " +
          'The summary is kept.'}
      </Alert>
    );
  }
  return null;
};

export default TranscriptDeletionNotice;
