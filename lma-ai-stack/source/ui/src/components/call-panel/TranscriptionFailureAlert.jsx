/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Says, above the meeting's tabs, that an uploaded meeting could not be
 * transcribed, and why. Read from Call.FailureReason, which the upload pipeline
 * writes with the meeting's ENDED status when Amazon Transcribe could not start
 * the transcription job or the job failed: one short sentence chosen by
 * lma_upload_failures in the configuration layer, never the service's own text.
 * Shown whenever the meeting has one, which no other meeting does; it is not
 * dismissible, because the meeting stays without a transcript. See
 * docs/upload-audio.md#troubleshooting.
 */
import React from 'react';
import PropTypes from 'prop-types';
import { Alert } from '@cloudscape-design/components';

export const FAILURE_HEADER = 'This meeting could not be transcribed';

const TranscriptionFailureAlert = ({ failureReason = undefined }) => {
  const reason = typeof failureReason === 'string' ? failureReason.trim() : '';
  if (!reason) return null;
  return (
    <Alert type="error" header={FAILURE_HEADER}>
      {`${reason} The meeting has no transcript of the uploaded file.`}
    </Alert>
  );
};

TranscriptionFailureAlert.propTypes = {
  // Call.FailureReason as stored: one sentence, or absent.
  failureReason: PropTypes.string,
};

export default TranscriptionFailureAlert;
