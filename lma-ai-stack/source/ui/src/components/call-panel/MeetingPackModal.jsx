/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The two dialogs of the Download menu that put a meeting's PDF files
 * together (meeting-pack.js):
 *
 * - Meeting pack (`mode` 'pack'): the Summary, Slides and Whiteboards PDFs,
 *   each ticked when the meeting has it, built in the browser as soon as the
 *   dialog opens, with each one's progress and size; saved as one .zip or as
 *   separate files.
 * - Email participants (`mode` 'email'): the meeting's participants as the
 *   recipients, the same files to attach, the total size with a warning when
 *   it is more than mail services commonly take, the recipients to copy, and
 *   two ways to send: an email file (.eml) with the files attached, with how
 *   each common mail app opens it (Outlook for Windows as a draft; Apple Mail
 *   and Outlook for Mac as a message received, made into one to send by Send
 *   Again or Forward), or the mail app opened with the summary and no
 *   attachments.
 *
 * A part the meeting does not have is not ticked and cannot be, and says why.
 * Nothing is sent from LMA; every file is saved to the viewer's computer.
 */
import React, { useEffect, useMemo, useState } from 'react';
import PropTypes from 'prop-types';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CopyToClipboard,
  FormField,
  Modal,
  RadioGroup,
  SpaceBetween,
  StatusIndicator,
  TokenGroup,
} from '@cloudscape-design/components';

import { saveBlob } from '../common/download-func';
import { emlBlob, encodedSize } from '../common/eml';
import {
  LIVE_NOTE,
  buildEmailDraft,
  defaultSelection,
  draftHasSummary,
  emailRecipients,
  emailTooLarge,
  sharedUserRecipients,
  emlFileName,
  formatBytes,
  isLive,
  mailtoUrl,
  packPartStates,
  savePack,
} from './meeting-pack';

/** What a part's line says under its name: why it is not there, how far it has got, or its size. */
export const partStatus = (part, state) => {
  if (!part.available) return { type: 'stopped', text: part.reason };
  if (!state || state.status === 'building') {
    const progress = state?.total ? ` (${state.done} of ${state.total})` : '';
    return { type: 'loading', text: `Preparing…${progress}` };
  }
  if (state.status === 'ready') return { type: 'success', text: formatBytes(state.size) };
  if (state.status === 'unavailable') return { type: 'stopped', text: state.message };
  return { type: 'error', text: state.message || 'This file could not be prepared.' };
};

const NO_PARTICIPANT_ADDRESS =
  'No participant of this meeting has an email address, so the draft has no recipients. Add them in your mail app.';
const NO_PARTICIPANT_ADDRESS_SHARED =
  'No participant of this meeting has an email address. Choose users it is shared with below, or add ' +
  'recipients in your mail app.';

/** Why Create email draft (.eml) is unavailable with no file ticked and no summary to put in the message. */
export const NOTHING_TO_SEND =
  'Tick a file to attach. The meeting has no summary, so a draft without files would have nothing in it.';

/** The recipients as a list of addresses to paste into a mail app's To field. */
export const recipientList = (recipients) => recipients.map(({ email }) => email).join(', ');

/** How each common mail app opens the saved .eml file, and how to send it from there. */
export const MAIL_APP_STEPS = [
  { app: 'Outlook for Windows', step: 'opens it as a draft to edit and send.' },
  {
    app: 'Apple Mail',
    step:
      'opens it as a message received: choose Message › Send Again (⇧⌘D) for a draft with the ' +
      'recipients and files.',
  },
  {
    app: 'Outlook for Mac',
    step: 'opens it as a message received: choose Forward, which keeps the files, then paste the recipients.',
  },
];

const MeetingPackModal = ({
  mode,
  visible,
  onDismiss,
  item,
  pack,
  participants = [],
  whiteboardCount = 0,
  whiteboardsDeleted = false,
  keyframeCount = 0,
  save = saveBlob,
  openMail = (url) => window.open(url),
}) => {
  const hasSummary = Boolean(item.callSummaryText);
  const { ensure, parts } = pack;
  const meetingStates = useMemo(
    () => packPartStates({ hasSummary, keyframeCount, whiteboardCount, whiteboardsDeleted }),
    [hasSummary, keyframeCount, whiteboardCount, whiteboardsDeleted],
  );
  // A part found to have nothing in it once built (key frames all of the
  // camera, say) is left out as one the meeting does not have, with the reason.
  const states = meetingStates.map((part) =>
    parts[part.id]?.status === 'unavailable' ? { ...part, available: false, reason: parts[part.id].message } : part,
  );
  const [selected, setSelected] = useState(() => defaultSelection(states));
  const [asZip, setAsZip] = useState('zip');
  const [recipients, setRecipients] = useState(() => emailRecipients(item.participants));
  // The users the meeting is shared with, offered beside the participants: none ticked until chosen.
  const sharedUsers = useMemo(
    () => sharedUserRecipients(item.sharedWith, emailRecipients(item.participants)),
    [item.sharedWith, item.participants],
  );
  const [chosenShared, setChosenShared] = useState([]);
  const [outcome, setOutcome] = useState(null);
  const [working, setWorking] = useState(false);
  const allRecipients = [...recipients, ...chosenShared.map((email) => ({ name: '', email }))];

  // Each time the dialog opens: every part the meeting has is ticked, the
  // recipients are the meeting's participants, and nothing has been saved yet.
  useEffect(() => {
    if (!visible) return;
    setSelected(defaultSelection(meetingStates));
    setRecipients(emailRecipients(item.participants));
    setChosenShared([]);
    setOutcome(null);
  }, [visible]);

  // A ticked part that is not built, or no longer current, is built: the
  // hook's currency key changes exactly when some part's inputs do.
  useEffect(() => {
    if (!visible) return;
    meetingStates.forEach((part) => {
      if (part.available && selected[part.id]) ensure(part.id);
    });
  }, [visible, meetingStates, selected, ensure, pack.key]);

  const chosen = states.filter((part) => part.available && selected[part.id]);
  const chosenStates = chosen.map((part) => parts[part.id]);
  const ready = chosenStates.every((state) => state?.status === 'ready');
  const failed = chosen.filter((part) => parts[part.id]?.status === 'failed');
  const files = ready ? chosenStates.map((state) => ({ filename: state.filename, blob: state.blob })) : [];
  const total = chosenStates.reduce((sum, state) => sum + (state?.status === 'ready' ? state.size : 0), 0);
  const tooLarge = mode === 'email' && emailTooLarge(total);

  // Saves the chosen files; `forMail` keeps the note about attaching them by hand.
  const downloadPack = async ({ zip = asZip === 'zip', forMail = false } = {}) => {
    setWorking(true);
    try {
      await savePack(files, { callId: item.callId, asZip: zip, save });
      if (!forMail)
        setOutcome({ type: 'success', text: zip ? 'The meeting pack was saved.' : 'The files were saved.' });
    } catch (error) {
      setOutcome({ type: 'error', text: 'The files could not be saved.' });
    } finally {
      setWorking(false);
    }
  };

  const createDraft = async () => {
    setWorking(true);
    try {
      const message = await buildEmailDraft({ item, recipients: allRecipients, participants, files });
      const name = emlFileName(item.callId);
      save(emlBlob(message), name);
      setOutcome({
        type: 'success',
        text: `Saved ${name}. Open it in your mail app, then send it as described under "How the file opens".`,
      });
    } catch (error) {
      setOutcome({ type: 'error', text: 'The email draft could not be prepared.' });
    } finally {
      setWorking(false);
    }
  };

  const openInMailApp = () => {
    openMail(mailtoUrl(item, allRecipients));
    setOutcome({ type: 'mailto', text: 'Your mail app was asked to open a message with the summary.' });
  };

  const partList = (
    <FormField label={mode === 'email' ? 'Attach' : 'Files'}>
      <SpaceBetween size="xs">
        {states.map((part) => {
          const status = partStatus(part, parts[part.id]);
          const ticked = part.available && Boolean(selected[part.id]);
          return (
            <div key={part.id} data-testid={`pack-part-${part.id}`}>
              <Checkbox
                checked={ticked}
                disabled={!part.available}
                onChange={({ detail }) => setSelected((previous) => ({ ...previous, [part.id]: detail.checked }))}
                description={
                  ticked || !part.available ? (
                    <StatusIndicator type={status.type}>{status.text}</StatusIndicator>
                  ) : (
                    'Not included.'
                  )
                }
              >
                {part.label}
              </Checkbox>
              {ticked && parts[part.id]?.status === 'failed' && (
                <Button variant="inline-link" onClick={() => ensure(part.id, { force: true })}>
                  Try again
                </Button>
              )}
            </div>
          );
        })}
      </SpaceBetween>
    </FormField>
  );

  const sizeLine = chosen.length ? (
    <Box variant="small" data-testid="pack-total">
      {ready
        ? `Total: ${formatBytes(total)}${
            mode === 'email' ? ` (about ${formatBytes(encodedSize(total))} as an email)` : ''
          }`
        : `Total so far: ${formatBytes(total)}`}
    </Box>
  ) : (
    <Box variant="small">Nothing chosen.</Box>
  );

  const waiting = chosen.length > 0 && !ready && !failed.length;
  const blocked = failed.length > 0;
  const blockedText = blocked ? `Untick ${failed.map((part) => part.label).join(' and ')}, or try again.` : '';
  // A draft needs something in it: a file attached, or the summary as its text.
  const nothingToSend = mode === 'email' && !chosen.length && !draftHasSummary(item);

  const footer =
    mode === 'email' ? (
      <Box float="right">
        <SpaceBetween direction="horizontal" size="xs">
          <Button onClick={onDismiss}>Close</Button>
          <Button onClick={openInMailApp} disabled={!draftHasSummary(item)}>
            Open in mail app (no attachments)
          </Button>
          <Button
            variant="primary"
            onClick={createDraft}
            loading={working || waiting}
            disabled={blocked || nothingToSend}
            disabledReason={nothingToSend ? NOTHING_TO_SEND : undefined}
          >
            Create email draft (.eml)
          </Button>
        </SpaceBetween>
      </Box>
    ) : (
      <Box float="right">
        <SpaceBetween direction="horizontal" size="xs">
          <Button onClick={onDismiss}>Close</Button>
          <Button
            variant="primary"
            onClick={() => downloadPack()}
            loading={working || waiting}
            disabled={!chosen.length || blocked}
          >
            Download
          </Button>
        </SpaceBetween>
      </Box>
    );

  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      header={mode === 'email' ? 'Email participants' : 'Meeting pack'}
      footer={footer}
      size="medium"
    >
      <SpaceBetween size="m">
        {mode === 'email' ? (
          <FormField
            label="To"
            description="The meeting's participants with an email address. Change them here or in your mail app."
          >
            {recipients.length ? (
              <TokenGroup
                items={recipients.map(({ name, email }) => ({
                  label: name || email,
                  description: name ? email : undefined,
                  dismissLabel: `Remove ${email}`,
                }))}
                onDismiss={({ detail }) =>
                  setRecipients((previous) => previous.filter((_, index) => index !== detail.itemIndex))
                }
                limit={8}
                i18nStrings={{ limitShowMore: 'Show all', limitShowFewer: 'Show fewer' }}
              />
            ) : (
              <Box color="text-status-inactive">
                {sharedUsers.length ? NO_PARTICIPANT_ADDRESS_SHARED : NO_PARTICIPANT_ADDRESS}
              </Box>
            )}
          </FormField>
        ) : (
          <Box variant="p">The meeting&apos;s PDF files, built in your browser. Choose which to include.</Box>
        )}
        {mode === 'email' && sharedUsers.length > 0 && (
          <FormField
            label="Also send to the users it is shared with"
            description="The users this meeting is shared with who are not participants."
          >
            <SpaceBetween size="xxs">
              {sharedUsers.map((email) => (
                <Checkbox
                  key={email}
                  checked={chosenShared.includes(email)}
                  onChange={({ detail }) =>
                    setChosenShared((previous) =>
                      detail.checked ? [...previous, email] : previous.filter((ticked) => ticked !== email),
                    )
                  }
                >
                  {email}
                </Checkbox>
              ))}
            </SpaceBetween>
          </FormField>
        )}
        {mode === 'email' && allRecipients.length > 0 && (
          <Box data-testid="copy-recipients">
            <CopyToClipboard
              variant="button"
              textToCopy={recipientList(allRecipients)}
              copyButtonText="Copy recipients"
              copySuccessText="Recipients copied"
              copyErrorText="The recipients could not be copied"
            />
          </Box>
        )}
        {isLive(item) && <Alert type="info">{LIVE_NOTE}</Alert>}
        {partList}
        {sizeLine}
        {blocked && <Box color="text-status-error">{blockedText}</Box>}
        {nothingToSend && (
          <Box color="text-status-inactive" data-testid="nothing-to-send">
            {NOTHING_TO_SEND}
          </Box>
        )}
        {tooLarge && (
          <Alert type="warning" header="The email may be too large to send">
            Many mail services refuse a message above 20 to 25 MB, and attaching files adds about a third to their size.
            Untick Slides (PDF) to make it smaller, and share the slides another way.
          </Alert>
        )}
        {mode === 'pack' && (
          <RadioGroup
            value={asZip}
            onChange={({ detail }) => setAsZip(detail.value)}
            items={[
              { value: 'zip', label: 'One .zip file' },
              {
                value: 'separate',
                label: 'Separate files',
                description: 'Your browser may ask to allow several downloads.',
              },
            ]}
            ariaLabel="Save as"
          />
        )}
        {mode === 'email' && (
          <FormField
            label="How the file opens"
            description="The email is a .eml file saved to your computer. Nothing is sent from LMA."
          >
            <ul data-testid="mail-app-steps" style={{ margin: 0, paddingInlineStart: '1.25em' }}>
              {MAIL_APP_STEPS.map(({ app, step }) => (
                <li key={app}>
                  <Box variant="small">
                    <b>{app}</b> {step}
                  </Box>
                </li>
              ))}
            </ul>
          </FormField>
        )}
        {outcome && outcome.type !== 'mailto' && (
          <Alert type={outcome.type} statusIconAriaLabel={outcome.type}>
            {outcome.text}
          </Alert>
        )}
        {outcome?.type === 'mailto' && (
          <Alert
            type="info"
            action={
              <Button onClick={() => downloadPack({ zip: false, forMail: true })} disabled={!ready || !files.length}>
                Download the files
              </Button>
            }
          >
            {outcome.text} A message opened this way cannot carry attachments: download the files and attach them by
            hand.
          </Alert>
        )}
      </SpaceBetween>
    </Modal>
  );
};

MeetingPackModal.propTypes = {
  mode: PropTypes.oneOf(['pack', 'email']).isRequired,
  visible: PropTypes.bool.isRequired,
  onDismiss: PropTypes.func.isRequired,
  // eslint-disable-next-line react/forbid-prop-types
  item: PropTypes.object.isRequired,
  pack: PropTypes.shape({
    parts: PropTypes.objectOf(PropTypes.shape({})),
    ensure: PropTypes.func,
    key: PropTypes.string,
  }).isRequired,
  participants: PropTypes.arrayOf(PropTypes.string),
  whiteboardCount: PropTypes.number,
  whiteboardsDeleted: PropTypes.bool,
  keyframeCount: PropTypes.number,
  save: PropTypes.func,
  openMail: PropTypes.func,
};

export default MeetingPackModal;
