/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React, { useEffect, useState } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import {
  Alert,
  Button,
  Header,
  Modal,
  TokenGroup,
  Container,
  SpaceBetween,
  FormField,
  Input,
  Form,
  Box,
  ColumnLayout,
} from '@cloudscape-design/components';
import { generateClient } from '../../api/client-shim';
import shareMeetings from '../../graphql/queries/shareMeetings';
import deleteMeetings from '../../graphql/queries/deleteMeetings';
import { sharedWithEntries } from './shared-with';

const client = generateClient();
const getListKeys = (callId, createdAt) => {
  const SHARDS_IN_DAY = 6;
  const SHARD_DIVIDER = 24 / SHARDS_IN_DAY;

  const now = new Date(createdAt);
  const date = now.toISOString().substring(0, 10);
  const hour = now.getUTCHours();

  const hourShard = Math.floor(hour / SHARD_DIVIDER);
  const shardPad = hourShard.toString().padStart(2, '0');

  const listPK = `cls#${date}#s#${shardPad}`;
  const listSK = `ts#${createdAt}#id#${callId}`;

  return { listPK, listSK };
};

/**
 * The selected meetings as shareMeetings and deleteMeetings name them: each
 * with the key of its row in the meetings list (ListPK/ListSK) and its CallId.
 *
 * The keys are taken from the meeting list's copy when it has them, and are
 * otherwise derived from the meeting's CreatedAt as createCall derives them. A
 * meeting the list does not hold -- one opened on its own page that is outside
 * the list's window, or that the list has not caught up with -- is read with
 * getCall for its CreatedAt.
 */
export const callsWithKeys = async ({ calls, selectedItems, getCallDetailsFromCallIds }) => {
  const known = new Map((calls || []).filter((c) => c?.CallId).map((c) => [c.CallId, c]));
  const missing = selectedItems.map(({ callId }) => callId).filter((callId) => !known.has(callId));
  if (missing.length && getCallDetailsFromCallIds) {
    const read = await getCallDetailsFromCallIds(missing);
    (read || []).filter((c) => c?.CallId).forEach((c) => known.set(c.CallId, c));
  }
  return selectedItems.map(({ callId }) => {
    const call = known.get(callId);
    if (!call) throw new Error(`The meeting ${callId} could not be read. Reload the page and try again.`);

    let listPK = call.ListPK;
    let listSK = call.ListSK;

    if (!listPK || !listSK) {
      const result = getListKeys(call.CallId, call.CreatedAt);
      listPK = result.listPK;
      listSK = result.listSK;
    }
    return {
      ListPK: listPK,
      ListSK: listSK,
      CallId: call.CallId,
    };
  });
};

// The errorType shareMeetings fails with when a meeting's sharing list is no
// longer the one the dialog read.
export const SHARING_LIST_CHANGED = 'SharingListChanged';
export const SHARING_LIST_CHANGED_MESSAGE =
  'The sharing list changed while this dialog was open, so nothing was saved. ' +
  'The current list is shown: make your change again and submit.';

export const isSharingListChanged = (err) =>
  Array.isArray(err?.errors) && err.errors.some((e) => e?.errorType === SHARING_LIST_CHANGED);

// The message the dialog shows for that error. More than 50 meetings are saved
// 50 at a time, so the server may say that some were shared before the change
// was found; the dialog then says so instead of "nothing was saved".
export const sharingListChangedMessage = (err) => {
  const server = (err?.errors || []).find((e) => e?.errorType === SHARING_LIST_CHANGED)?.message || '';
  const partial = server.match(/\((\d+) of (\d+) meetings were shared before it\)/);
  if (!partial) return SHARING_LIST_CHANGED_MESSAGE;
  return (
    `The sharing list changed while this dialog was open: ${partial[1]} of the ${partial[2]} meetings ` +
    'were shared and the rest were not. The current list is shown: make your change again and submit.'
  );
};

// readSharedWith: each meeting's sharing list as the dialog read it, by CallId. A
// meeting with one is shared only if its list is still that one.
const invokeShareMeetings = async (props, currentRecipients, readSharedWith = {}) => {
  const callsKeys = (await callsWithKeys(props)).map((call) =>
    readSharedWith[call.CallId] ? { ...call, ExpectedSharedWith: readSharedWith[call.CallId] } : call,
  );
  const response = await client.graphql({
    query: shareMeetings,
    variables: {
      input: { Calls: callsKeys, MeetingRecipients: currentRecipients },
    },
  });

  const result = response.data.shareMeetings.Result;
  return result;
};

const invokeDeleteMeetings = async (props) => {
  const callsKeys = await callsWithKeys(props);
  const response = await client.graphql({
    query: deleteMeetings,
    variables: {
      input: { Calls: callsKeys },
    },
  });

  const result = response.data.deleteMeetings.Result;
  return result;
};

const EMAIL_ADDRESS = /^[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+$/;

/** What sharing a meeting gives the people it is shared with. */
export const SHARE_ACCESS_TEXT =
  'The users you share with can open the meeting, follow it live and use its Live panel, and change its summary, ' +
  'agenda, speaker names and preparation. Only its owner and Admins can share it further or delete it.';

const ADD_USERS_DESCRIPTION =
  'Enter one or more email addresses, separated by commas, and press Enter or choose Add. Submit shares the ' +
  'meeting with them, and with any address still in the field.';

const notAnAddressMessage = (invalid) =>
  `Not an email address: ${invalid.join(', ')}. Correct it, or remove it from the field.`;

export const shareModal = (props) => {
  const [share, setShare] = useState(false);
  const [currentRecipients, setCurrentRecipients] = useState([]);
  const [newRecipients, setNewRecipients] = useState([]);
  const [addRecipients, setAddRecipients] = useState('');
  const [changed, setChanged] = useState(false);
  const [originalCount, setOriginalCount] = useState(0);
  const [submit, setSubmit] = useState(false);
  const [shareResult, setShareResult] = useState(null);
  const [shareError, setShareError] = useState(null);
  const [readSharedWith, setReadSharedWith] = useState({});
  const [isLoading, setIsLoading] = useState(false);
  const modalContent =
    props.selectedItems.length === 1 ? `"${props.selectedItems[0].callId}"` : `${props.selectedItems.length} meetings`;

  const currentRecipientsDescription =
    props.selectedItems.length === 1
      ? `The following users have access to "${props.selectedItems[0].callId}". Remove users who no longer need access.`
      : `The following users have access to one or more of the selected meetings. If you share the meetings, all users in this list will have access to ${props.selectedItems.length} meetings. If you remove users, they will lose access to ${props.selectedItems.length} meetings.`;

  const { getCallDetailsFromCallIds } = props;

  const openShareSettings = async () => {
    setShare(true);
    setIsLoading(true);
    // Reset as the dialog opens, not once the list has been read: addresses
    // added while it is being read are a change, and keep Submit available.
    setChanged(false);
    const callDetails = await getCallDetailsFromCallIds(props.selectedItems.map((c) => c.callId));

    const recipients = new Set();
    const read = {};
    callDetails.forEach((call) => {
      if (!call) return;
      const sharedWithArray = sharedWithEntries(call.SharedWith);
      sharedWithArray.forEach((email) => recipients.add(email));
      if (call.CallId) read[call.CallId] = sharedWithArray;
    });
    setReadSharedWith(read);

    const recipientList = Array.from(recipients).map((email) => email);
    setCurrentRecipients(recipientList);
    setIsLoading(false);
    setOriginalCount(recipientList.length);
  };

  const closeShareSettings = () => {
    setShare(false);
    setCurrentRecipients([]);
    setAddRecipients('');
    setShareResult(null);
    setShareError(null);
  };

  // The addresses typed in the Add Users field: those to add, and any that are
  // not an email address, which are kept in the field and named.
  const typedRecipients = () => {
    const typed = addRecipients
      .split(/[,;\s]+/)
      .map((email) => email.trim())
      .filter(Boolean);
    const valid = typed.filter((email) => EMAIL_ADDRESS.test(email));
    const invalid = typed.filter((email) => !EMAIL_ADDRESS.test(email));
    const added = valid.filter(
      (email, index) =>
        !currentRecipients.includes(email) && !newRecipients.includes(email) && valid.indexOf(email) === index,
    );
    return { added, invalid };
  };

  // Called as the Add Users form is submitted (the Add button, or Enter in the
  // field): the submission is stopped, so the page is not reloaded.
  const handleAddRecipients = (event) => {
    event?.preventDefault?.();
    if (!addRecipients.trim()) return;
    const { added, invalid } = typedRecipients();
    setNewRecipients((previous) => [...new Set([...previous, ...added])]);
    setAddRecipients(invalid.join(', '));
    setShareError(invalid.length ? notAnAddressMessage(invalid) : null);
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setShareResult(null);
    setShareError(null);
    // What is still typed in the field is added too, rather than dropped.
    const { added, invalid } = typedRecipients();
    if (invalid.length) {
      setShareError(notAnAddressMessage(invalid));
      return;
    }
    const adding = [...newRecipients, ...added];
    setSubmit(true);
    // merge current and new recipients
    const allRecipients = [...new Set([...currentRecipients, ...adding])];
    try {
      const result = await invokeShareMeetings(props, allRecipients.join(','), readSharedWith);
      setCurrentRecipients([]);
      setNewRecipients([]);
      setAddRecipients('');
      setSubmit(false);
      if (props.onShared) {
        // The page says what the share did: the dialog closes.
        props.onShared(result);
        closeShareSettings();
        return;
      }
      setShareResult(result);
      await openShareSettings();
    } catch (err) {
      setSubmit(false);
      if (isSharingListChanged(err)) {
        // Saved by someone else, or by Meeting Sharing, since the dialog opened:
        // show the list as it is now. The users being added are kept.
        setShareError(sharingListChangedMessage(err));
        setNewRecipients(adding);
        await openShareSettings();
        setChanged(adding.length > 0);
      } else {
        console.error('Share meeting failed', err);
        setShareError(err?.errors?.[0]?.message || err?.message || 'The meeting could not be shared.');
      }
    }
  };

  const showCurrentRecipients = () => {
    if (currentRecipients.length === 0) {
      const placeholder = originalCount === 0 ? 'None' : 'You have removed all current users';
      return (
        <FormField>
          <div>{placeholder}</div>
        </FormField>
      );
    }

    return (
      <FormField>
        <TokenGroup
          items={currentRecipients.map((r) => ({ label: r, value: r }))}
          onDismiss={({ detail: { itemIndex } }) => {
            const updatedRecipients = currentRecipients.filter((_, index) => index !== itemIndex);
            setCurrentRecipients(updatedRecipients);
            setChanged(currentRecipients.length !== 0);
            setShareResult(null);
            setShareError(null);
          }}
          alignment="horizontal"
        />
      </FormField>
    );
  };

  const showNewRecipients = () => {
    return (
      <TokenGroup
        items={newRecipients.map((r) => ({ label: r, value: r }))}
        onDismiss={({ detail: { itemIndex } }) => {
          const updatedRecipients = newRecipients.filter((_, index) => index !== itemIndex);
          setNewRecipients(updatedRecipients);
        }}
        alignment="horizontal"
      />
    );
  };

  return (
    <SpaceBetween size="xxs" direction="horizontal">
      {/* The meeting page's header labels the button; the meeting list keeps the icon. */}
      <Button
        iconName="share"
        variant="normal"
        loading={props.loading}
        disabled={props.selectedItems.length === 0}
        onClick={openShareSettings}
        ariaLabel={props.triggerText ? undefined : 'Share'}
      >
        {props.triggerText}
      </Button>
      <Modal
        onDismiss={closeShareSettings}
        visible={share}
        size="large"
        footer={
          <Form
            actions={
              <SpaceBetween direction="horizontal" size="xxs">
                <Button formAction="none" loading={isLoading} onClick={closeShareSettings}>
                  Close
                </Button>
                <Button
                  variant="primary"
                  loading={isLoading}
                  disabled={
                    submit ||
                    !changed ||
                    (currentRecipients.length === 0 &&
                      originalCount === 0 &&
                      newRecipients.length === 0 &&
                      !addRecipients.trim())
                  }
                  onClick={handleSubmit}
                >
                  Submit
                </Button>
              </SpaceBetween>
            }
          >
            <Alert type="success" visible={shareResult}>
              {shareResult}
            </Alert>
            <Alert type="error" visible={!!shareError}>
              {shareError}
            </Alert>
          </Form>
        }
        header={<h3>Share {modalContent}</h3>}
      >
        <SpaceBetween size="s">
          <Container header={<Header description={currentRecipientsDescription}>Existing Users</Header>}>
            {showCurrentRecipients()}
          </Container>
          <Container header={<Header description={ADD_USERS_DESCRIPTION}>Add Users</Header>}>
            <Box variant="p" color="text-body-secondary" margin={{ bottom: 's' }}>
              {SHARE_ACCESS_TEXT}
            </Box>
            <form onSubmit={handleAddRecipients}>
              <FormField>
                <SpaceBetween direction="horizontal" size="xs">
                  <Input
                    value={addRecipients}
                    onChange={(event) => {
                      setChanged(true);
                      setAddRecipients(event.detail.value);
                      setShareResult(null);
                      setShareError(null);
                    }}
                    onKeyDown={(event) => {
                      if (event.detail.key !== 'Enter') return;
                      // Handled here, so the form is not submitted a second time.
                      event.preventDefault();
                      handleAddRecipients();
                    }}
                    ariaLabel="Email addresses to share with"
                    placeholder="Enter email addresses"
                  />
                  <Button onClick={handleAddRecipients}>Add</Button>
                </SpaceBetween>
              </FormField>
            </form>
            {showNewRecipients()}
          </Container>
        </SpaceBetween>
      </Modal>
    </SpaceBetween>
  );
};

export const deleteModal = (props) => {
  const [visible, setVisible] = useState(false);
  const [deleteDisabled, setDeleteDisabled] = useState(false);
  const [deleteResult, setDeleteResult] = useState(null);
  const [deleteError, setDeleteError] = useState(null);
  const [deletedCallIds, setDeletedCallIds] = useState([]);

  const navigate = useNavigate();
  const { callId } = useParams();
  const deleteConsentText = 'confirm';

  const modalContent =
    props.selectedItems.length === 1 ? `"${props.selectedItems[0].callId}"` : `${props.selectedItems.length} meetings`;

  const [deleteInputText, setDeleteInputText] = useState('');
  const inputMatchesConsentText = deleteInputText.toLowerCase() === deleteConsentText;
  useEffect(() => {
    setDeleteInputText('');
  }, [visible]);

  const openDeleteSettings = async () => {
    setVisible(true);
    setDeleteResult(null);
    setDeleteError(null);
    setDeletedCallIds([]);
  };

  // Opened from somewhere other than its own button -- the meeting page's
  // actions menu, which hides the button (`hideTrigger`) and changes
  // `openRequest` each time Delete is chosen.
  useEffect(() => {
    if (props.openRequest) openDeleteSettings();
  }, [props.openRequest]);

  const closeDeleteSettings = () => {
    setDeleteDisabled(false);
    setVisible(false);
    setDeleteResult(null);
    setDeleteError(null);
    setDeletedCallIds([]);
    if (callId) {
      navigate(-1);
    }
  };

  // Extract a human-readable message from an AppSync/GraphQL error so the modal
  // surfaces failures instead of hanging silently (e.g. when the server rejects
  // the delete due to an invalid payload or permission error).
  const extractErrorMessage = (err) => {
    if (!err) return 'Unknown error';
    if (typeof err === 'string') return err;
    if (Array.isArray(err?.errors) && err.errors.length > 0) {
      return err.errors.map((e) => e.message || String(e)).join('; ');
    }
    if (err?.message) return err.message;
    try {
      return JSON.stringify(err);
    } catch (_) {
      return String(err);
    }
  };

  const handleDelete = async (e) => {
    e.preventDefault();
    setDeleteDisabled(true);
    setDeleteError(null);
    setDeletedCallIds(props.selectedItems.map((c) => c.callId));
    try {
      const result = await invokeDeleteMeetings(props);
      setDeleteResult(result);
    } catch (err) {
      console.error('Delete meeting failed', err);
      setDeleteError(extractErrorMessage(err));
      // Re-enable the Delete button so the user can close the modal or retry.
      setDeleteDisabled(false);
    }
  };

  const handleDeleteSubmit = (event) => {
    event.preventDefault();
    if (inputMatchesConsentText) {
      handleDelete(event);
    }
  };

  return (
    <SpaceBetween size="xxs" direction="horizontal">
      {!props.hideTrigger && (
        <Button
          iconName="remove"
          variant="normal"
          loading={props.loading}
          disabled={props.selectedItems.length === 0}
          onClick={openDeleteSettings}
          ariaLabel="Delete"
        />
      )}
      {props.selectedItems.length > 0 ? (
        <Modal
          visible={visible}
          onDismiss={closeDeleteSettings}
          header={<h3>Delete {modalContent}</h3>}
          closeAriaLabel="Close dialog"
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button variant="link" onClick={closeDeleteSettings}>
                  Close
                </Button>
                <Button
                  variant="primary"
                  onClick={handleDelete}
                  disabled={!inputMatchesConsentText || deleteDisabled}
                  data-testid="submit"
                >
                  Delete
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            {props.selectedItems.length > 1 ? (
              <Box variant="span">
                Permanently delete{' '}
                <Box variant="span" fontWeight="bold">
                  {props.selectedItems.length} meetings
                </Box>
                ? You can’t undo this action.
              </Box>
            ) : (
              <Box variant="span">
                Permanently delete meeting{' '}
                <Box variant="span" fontWeight="bold">
                  {props.selectedItems[0].callId}
                </Box>
                ? You can’t undo this action.
              </Box>
            )}

            <Alert type="warning" statusIconAriaLabel="Warning">
              Proceeding with this action will delete the
              {props.selectedItems.length > 1
                ? ' meetings with all their content. '
                : ' meeting with all its content.'}{' '}
            </Alert>

            <Box>To avoid accidental deletions, we ask you to provide additional written consent.</Box>

            <form onSubmit={handleDeleteSubmit}>
              <FormField label={`To confirm this deletion, type "${deleteConsentText}".`}>
                <ColumnLayout columns={1}>
                  <Input
                    placeholder={deleteConsentText}
                    onChange={(event) => setDeleteInputText(event.detail.value)}
                    value={deleteInputText}
                    ariaRequired
                  />
                  <Alert type="success" visible={deleteResult}>
                    {deleteResult}
                  </Alert>
                  <Alert type="error" visible={!!deleteError} header="Delete failed">
                    {deleteError}
                  </Alert>
                </ColumnLayout>
              </FormField>
            </form>
          </SpaceBetween>
        </Modal>
      ) : (
        <Modal
          visible={visible}
          onDismiss={closeDeleteSettings}
          header={
            <h3>
              Delete {deletedCallIds.length === 1 ? `"${deletedCallIds[0]}"` : `${deletedCallIds.length} meetings`}
            </h3>
          }
          closeAriaLabel="Close dialog"
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button variant="link" onClick={closeDeleteSettings}>
                  Close
                </Button>
                <Button
                  variant="primary"
                  onClick={handleDelete}
                  disabled={!inputMatchesConsentText || deleteDisabled}
                  data-testid="submit"
                >
                  Delete
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="s">
            <Alert type="success" visible={deleteResult}>
              {deleteResult}
            </Alert>
            <Alert type="error" visible={!!deleteError} header="Delete failed">
              {deleteError}
            </Alert>
          </SpaceBetween>
        </Modal>
      )}
    </SpaceBetween>
  );
};
