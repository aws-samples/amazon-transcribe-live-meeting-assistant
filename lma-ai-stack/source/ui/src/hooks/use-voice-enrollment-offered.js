/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { useEffect, useState } from 'react';
import { ConsoleLogger } from 'aws-amplify/utils';
import { generateClient } from '../api/client-shim';

const logger = new ConsoleLogger('useVoiceEnrollmentOffered');

// Only whether the field answers; the page reads the rest itself.
const voiceEnrollmentOffered = /* GraphQL */ `
  query VoiceEnrollmentOffered {
    voiceEnrollmentTerms {
      Success
    }
  }
`;

// One read per page load, shared by every page that asks. A failed read is
// not kept, so the next page to ask reads again.
let answer = null;

/** For tests: forget the answer read. */
export const resetVoiceEnrollmentOffered = () => {
  answer = null;
};

const read = () => {
  if (!answer) {
    answer = generateClient()
      .graphql({ query: voiceEnrollmentOffered })
      .then((response) => Boolean(response?.data?.voiceEnrollmentTerms))
      .catch((error) => {
        logger.debug('whether voice enrollment is offered was not read', error);
        answer = null;
        return false;
      });
  }
  return answer;
};

/**
 * Whether this deployment offers voice enrollment, for the pages of a
 * Participant, which do not read the deployment settings that the other roles'
 * navigation reads it from (VoiceEnrollmentAvailable). With voice enrollment
 * off the stack has no resolver for voiceEnrollmentTerms, so the field
 * answers null. False until it is known to be offered, and when it cannot be
 * read.
 */
const useVoiceEnrollmentOffered = () => {
  const [offered, setOffered] = useState(false);
  useEffect(() => {
    let cancelled = false;
    read().then((value) => {
      if (!cancelled) setOffered(value);
    });
    return () => {
      cancelled = true;
    };
  }, []);
  return offered;
};

export default useVoiceEnrollmentOffered;
