/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Answers the meeting assistant chat frame (public/strands-chat.html). The frame
 * has no GraphQL client of its own: it asks the page that hosts it, by
 * postMessage, for the signed-in user's context, the chat buttons, a chat answer
 * (sendChatMessage) and the answer's streamed tokens (onAddChatToken), and the
 * page runs each request with its own signed-in client and posts the result
 * back. Every page that hosts the frame uses this hook: the meeting page
 * (CallPanel) and the embeddable chat panel (EmbedCallDetails).
 *
 * STRANDS_ATTACH_FILE uploads a file the user attached to their assistant
 * conversation (the paperclip, shown where the page sends `attachFiles`):
 * createAssistantAttachmentUpload signs an upload for the signed-in user, this
 * meeting and conversation, and the file is PUT to it as it is; the reply,
 * STRANDS_ATTACH_FILE_RESPONSE, carries the attachment's id, which the frame
 * then sends with each question of the conversation (STRANDS_CHAT_REQUEST's
 * conversationId and attachments). A Participant is refused without a request,
 * as the API would refuse them. See components/call-panel/assistant-attachments.js.
 *
 * Only messages from the page's own origin are answered, and each reply goes to
 * the frame that asked.
 */
import { useEffect, useRef } from 'react';
import { ConsoleLogger } from 'aws-amplify/utils';
import { generateClient } from '../api/client-shim';

import useAppContext from '../contexts/app';
import useUserGroups from './use-user-groups';
import { PARTICIPANT } from '../components/common/roles';
import {
  MAX_ATTACHMENTS,
  MAX_FILE_NAME_CHARS,
  attachmentRefusal,
  attachmentType,
} from '../components/call-panel/assistant-attachments';
import { readChatButtonConfigs } from '../graphql/queries/chatButtonConfig';

const logger = new ConsoleLogger('useStrandsChatBridge');

export const CHAT_FRAME_SELECTOR = 'iframe[src*="strands-chat.html"]';

const UPDATE_CHAT_BUTTON_CONFIG = `
  mutation UpdateChatButtonConfig($input: UpdateChatButtonConfigInput!) {
    updateChatButtonConfig(input: $input) {
      ChatButtonConfigId
      Success
    }
  }
`;

// Requester is selected so that the message reaches onSendChatMessage, which
// delivers it to the person who asked only: AppSync filters a published
// message on the fields the mutation selected.
export const SEND_CHAT_MESSAGE = `
  mutation SendChatMessage($input: SendChatMessageInput!) {
    sendChatMessage(input: $input) {
      MessageId
      Status
      CallId
      Response
      Requester
    }
  }
`;

export const ON_ADD_CHAT_TOKEN = `
  subscription OnAddChatToken($callId: ID!, $messageId: ID!) {
    onAddChatToken(CallId: $callId, MessageId: $messageId) {
      CallId
      MessageId
      Token
      IsComplete
      Sequence
      Timestamp
      ThinkingStep {
        Type
        Content
        ToolName
        ToolInput
        ToolResult
        Success
      }
    }
  }
`;

export const CREATE_ASSISTANT_ATTACHMENT_UPLOAD = `
  mutation CreateAssistantAttachmentUpload($input: CreateAssistantAttachmentUploadInput!) {
    createAssistantAttachmentUpload(input: $input) {
      AttachmentId
      ConversationId
      UploadUrl
      ContentType
      Size
      ExpiresAt
    }
  }
`;

/**
 * An answer whose stream has sent nothing for ANSWER_QUIET_MS before its
 * completion marker arrived has the meeting's journal read for it
 * (the subscription's catchUp, through changesSince), at most ANSWER_CATCH_UPS
 * times. The completion marker carries the whole answer and is journaled, so
 * an answer whose later chunks and marker were not delivered live is still
 * shown whole. An answer still being worked on (a tool call) only costs one
 * small read per period.
 */
export const ANSWER_QUIET_MS = 8000;
export const ANSWER_CATCH_UPS = 15;

const errorText = (error, fallback) => error?.message || error?.errors?.[0]?.message || fallback;

/**
 * The sizes sendChatMessage accepts (strands_chat_interface holds the same, and
 * refuses a question over any of them): the longest question, the most earlier
 * messages, the longest earlier message, and the most characters all earlier
 * messages may hold. use-strands-chat-bridge.limits.test.jsx holds the copies equal.
 */
export const CHAT_LIMITS = Object.freeze({
  MAX_MESSAGE_CHARS: 16000,
  MAX_HISTORY_ENTRIES: 20,
  MAX_HISTORY_ENTRY_CHARS: 16000,
  MAX_HISTORY_CHARS: 64000,
});

/**
 * The conversation history to send, within CHAT_LIMITS: the most recent
 * messages, each cut to the longest an earlier message may be, and as many of
 * them as fit in the total, dropping the oldest first.
 */
export const fittedHistory = (history) => {
  if (!Array.isArray(history)) return [];
  const kept = [];
  let total = 0;
  for (let i = history.length - 1; i >= 0 && kept.length < CHAT_LIMITS.MAX_HISTORY_ENTRIES; i -= 1) {
    const entry = history[i];
    if (entry && typeof entry.content === 'string' && typeof entry.role === 'string') {
      let content = entry.content.slice(0, CHAT_LIMITS.MAX_HISTORY_ENTRY_CHARS);
      // A cut through a character outside the Basic Multilingual Plane leaves
      // its first half (a high surrogate) at the end: drop it.
      if (content.length < entry.content.length && /[\uD800-\uDBFF]$/.test(content)) content = content.slice(0, -1);
      if (total + content.length > CHAT_LIMITS.MAX_HISTORY_CHARS) break;
      total += content.length;
      kept.unshift(content === entry.content ? entry : { ...entry, content });
    }
  }
  return kept;
};

/** The refusal for a question longer than sendChatMessage accepts, or null. */
export const questionRefusal = (message) =>
  typeof message === 'string' && message.length > CHAT_LIMITS.MAX_MESSAGE_CHARS
    ? `The question is longer than ${CHAT_LIMITS.MAX_MESSAGE_CHARS.toLocaleString('en-US')} characters; shorten it`
    : null;

/**
 * The sendChatMessage input for a question: the conversation history fitted to
 * CHAT_LIMITS; the conversation's id when the chat panel names it (a
 * conversation that has had files attached); and its attached files, by id and
 * name, only when it has any (at most MAX_ATTACHMENTS).
 */
export const chatMessageInput = (data) => {
  const input = {
    CallId: data.callId,
    Message: data.message,
    ConversationHistory: fittedHistory(data.conversationHistory),
  };
  const attachments = Array.isArray(data.attachments)
    ? data.attachments.filter((a) => a && typeof a.attachmentId === 'string' && a.attachmentId)
    : [];
  if (typeof data.conversationId === 'string' && data.conversationId) {
    input.ConversationId = data.conversationId;
  }
  if (attachments.length && input.ConversationId) {
    input.Attachments = attachments.slice(0, MAX_ATTACHMENTS).map((a) => ({
      AttachmentId: a.attachmentId,
      FileName: String(a.fileName || '').slice(0, MAX_FILE_NAME_CHARS),
    }));
  }
  return input;
};

/**
 * Uploads one attached file: an upload signed for the signed-in user, then the
 * file PUT to it with the type it was signed for. Returns the attachment's id.
 */
export const uploadAssistantAttachment = async (gql, { callId, conversationId, fileName, file }) => {
  const size = file?.size;
  const refusal = attachmentRefusal(fileName, size);
  if (refusal) throw new Error(refusal);
  if (typeof conversationId !== 'string' || !conversationId) throw new Error('the conversation has no id');
  const result = await gql.graphql({
    query: CREATE_ASSISTANT_ATTACHMENT_UPLOAD,
    variables: {
      input: { CallId: callId, ConversationId: conversationId, ContentType: attachmentType(fileName), Size: size },
    },
  });
  const upload = result?.data?.createAssistantAttachmentUpload;
  if (!upload?.UploadUrl || !upload?.AttachmentId) throw new Error('the upload could not be prepared');
  const response = await fetch(upload.UploadUrl, {
    method: 'PUT',
    headers: { 'Content-Type': upload.ContentType },
    body: file,
  });
  if (!response.ok) throw new Error(`the upload was refused (HTTP ${response.status})`);
  return upload.AttachmentId;
};

/** The chat buttons in force: the custom set when it has any button, else the defaults. */
export const mergeChatButtons = (result) => {
  const parse = (value) => (value ? JSON.parse(value) : {});
  const buttonPattern = /^\d+#/; // N#LABEL
  const filterButtons = (config) =>
    Object.fromEntries(Object.entries(config).filter(([key]) => buttonPattern.test(key)));
  const defaultButtons = filterButtons(parse(result?.data?.default?.ChatButtonConfigId));
  const customButtons = filterButtons(parse(result?.data?.custom?.ChatButtonConfigId));
  return Object.keys(customButtons).length > 0 ? { ...customButtons } : { ...defaultButtons };
};

/**
 * The chat buttons a Participant's frame shows, in the stored form ("N#LABEL":
 * prompt). A Participant's questions are answered with the Participant use
 * tools, which always include the current meeting's transcript and agenda and
 * nothing else unless an Admin offers more (docs/meeting-assistant.md#participant-use).
 * So these are the shipped buttons that need only those: the ones that ask
 * about past meetings, documents or the web, or ask the assistant to act in
 * the meeting, are left out. The deployment's own button set is read by Admins
 * and Users only, so a Participant always sees these.
 */
export const PARTICIPANT_CHAT_BUTTONS = Object.freeze({
  '1#SUMMARIZE': 'Summarize this meeting',
  '2#ACTIONS': 'What were the action items?',
  '3#TOPICS': 'What topics were discussed?',
  '4#AGENDA CHECK':
    'How are we doing against the agenda? For each agenda item, say whether it is covered, in progress or ' +
    'remaining, with the transcript times where it came up.',
  '5#CLARITY CHECK':
    'Which important points in this meeting so far are unclear, ambiguous or unresolved and should be revisited ' +
    'before the meeting ends? For each, say why it is unclear, with the transcript time where it came up.',
  '6#MISSING ACTION OWNER or ETA':
    'List the follow-up actions agreed in this meeting so far that have no clear owner or no due date. For each, ' +
    'say what is missing, with the transcript time where it came up.',
});

const userContextMessage = ({ user, userGroups, isAdmin }) => ({
  type: 'STRANDS_USER_CONTEXT',
  userGroups,
  isAdmin,
  email: user?.attributes?.email || user?.username || '',
});

/**
 * @param {string} callId the meeting the chat is about; the frame's first
 *   push of the user context is repeated when it changes.
 * @param {{ client?: object, onAnswerComplete?: Function, onQuestion?: Function }} [options] the
 *   GraphQL client, for tests; a function called each time an answer has
 *   finished streaming (its last token has been passed to the frame), which
 *   the meeting page uses to mark the Live panel button while the panel is
 *   closed; and one called as each question is sent, which the Live panel
 *   uses to give the chat its room once it is used. A meeting playbook's quick actions are the Live panel's own, above
 *   the chat, not among the frame's buttons.
 */
const useStrandsChatBridge = (callId, { client, onAnswerComplete, onQuestion } = {}) => {
  const { user } = useAppContext();
  const { userGroups, isAdmin, role } = useUserGroups();

  // Read when a request arrives, so an answer carries the groups as they are
  // now rather than as they were when the listener was added.
  const contextRef = useRef({ user, userGroups, isAdmin, role });
  contextRef.current = { user, userGroups, isAdmin, role };
  const clientRef = useRef(client);
  if (!clientRef.current) clientRef.current = generateClient();
  const onAnswerCompleteRef = useRef(onAnswerComplete);
  onAnswerCompleteRef.current = onAnswerComplete;
  const onQuestionRef = useRef(onQuestion);
  onQuestionRef.current = onQuestion;
  // Send the user context to the frame once it has had time to load.
  useEffect(() => {
    const timer = setTimeout(() => {
      const iframe = document.querySelector(CHAT_FRAME_SELECTOR);
      if (iframe && iframe.contentWindow && user) {
        iframe.contentWindow.postMessage(userContextMessage(contextRef.current), new URL(iframe.src).origin);
      }
    }, 500);
    return () => clearTimeout(timer);
  }, [user, userGroups, isAdmin, callId]);

  useEffect(() => {
    const gql = clientRef.current;
    // The answers still streaming, each with the function that closes it;
    // closed when the host goes away.
    const answers = new Map();

    const handleMessage = async (event) => {
      if (event.origin !== window.location.origin) return;
      const data = event.data || {};
      const reply = (message) => event.source?.postMessage(message, event.origin);

      if (data.type === 'STRANDS_REQUEST_USER_CONTEXT') {
        reply(userContextMessage(contextRef.current));
      } else if (data.type === 'STRANDS_BUTTON_CONFIG_REQUEST' && contextRef.current.role === PARTICIPANT) {
        // The chat buttons are read by Admins and Users only; a Participant's
        // frame shows the Participant set, without a request the API would refuse.
        reply({
          type: 'STRANDS_BUTTON_CONFIG_RESPONSE',
          requestId: data.requestId,
          success: true,
          config: { ...PARTICIPANT_CHAT_BUTTONS },
        });
      } else if (data.type === 'STRANDS_BUTTON_CONFIG_REQUEST') {
        try {
          const result = await readChatButtonConfigs(gql);
          reply({
            type: 'STRANDS_BUTTON_CONFIG_RESPONSE',
            requestId: data.requestId,
            success: true,
            config: mergeChatButtons(result),
          });
        } catch (error) {
          logger.error('getChatButtonConfig call failed', error);
          reply({
            type: 'STRANDS_BUTTON_CONFIG_RESPONSE',
            requestId: data.requestId,
            success: false,
            error: errorText(error, 'getChatButtonConfig call failed'),
          });
        }
      } else if (data.type === 'STRANDS_UPDATE_BUTTON_CONFIG_REQUEST') {
        // Nothing in LMA sends this message: strands-chat.html only reads its
        // buttons (STRANDS_BUTTON_CONFIG_REQUEST), and they are edited from the
        // Edit Chat Buttons dialog, which sends the version it loaded. This path
        // sends none, so its save is conditional on the record as the resolver
        // reads it at save time but not on what the sender was looking at; a
        // sender that wants that check has to supply the version itself.
        try {
          const result = await gql.graphql({
            query: UPDATE_CHAT_BUTTON_CONFIG,
            variables: { input: { ChatButtonConfigId: 'CustomChatButtonConfig', ButtonConfig: data.buttonConfig } },
          });
          reply({ type: 'STRANDS_UPDATE_BUTTON_CONFIG_RESPONSE', requestId: data.requestId, success: true, result });
        } catch (error) {
          logger.error('updateChatButtonConfig call failed', error);
          reply({
            type: 'STRANDS_UPDATE_BUTTON_CONFIG_RESPONSE',
            requestId: data.requestId,
            success: false,
            error: errorText(error, 'updateChatButtonConfig call failed'),
          });
        }
      } else if (data.type === 'STRANDS_CHAT_REQUEST') {
        const refusal = questionRefusal(data.message);
        if (refusal) {
          reply({ type: 'STRANDS_CHAT_RESPONSE', messageId: data.messageId, success: false, error: refusal });
          return;
        }
        onQuestionRef.current?.();
        try {
          const result = await gql.graphql({
            query: SEND_CHAT_MESSAGE,
            variables: { input: chatMessageInput(data) },
          });
          reply({ type: 'STRANDS_CHAT_RESPONSE', messageId: data.messageId, success: true, result });
        } catch (error) {
          logger.error('sendChatMessage call failed', error);
          reply({
            type: 'STRANDS_CHAT_RESPONSE',
            messageId: data.messageId,
            success: false,
            error: errorText(error, 'sendChatMessage call failed'),
          });
        }
      } else if (data.type === 'STRANDS_ATTACH_FILE') {
        const respond = (outcome) =>
          reply({ type: 'STRANDS_ATTACH_FILE_RESPONSE', requestId: data.requestId, ...outcome });
        if (contextRef.current.role === PARTICIPANT) {
          respond({ success: false, error: 'Files cannot be attached from this page' });
          return;
        }
        try {
          const attachmentId = await uploadAssistantAttachment(gql, data);
          respond({ success: true, attachmentId });
        } catch (error) {
          logger.error('Attaching a file failed', error);
          respond({ success: false, error: errorText(error, 'the file could not be attached') });
        }
      } else if (data.type === 'STRANDS_SETUP_TOKEN_SUBSCRIPTION') {
        try {
          let subscription = null;
          let finished = false;
          let quietTimer = null;
          let catchUps = 0;
          const close = () => {
            finished = true;
            clearTimeout(quietTimer);
            if (!subscription) return;
            subscription.unsubscribe?.();
            answers.delete(subscription);
          };
          // Read again from the journal while the answer is quiet (see ANSWER_QUIET_MS).
          const armQuietTimer = () => {
            clearTimeout(quietTimer);
            if (finished || catchUps >= ANSWER_CATCH_UPS) return;
            quietTimer = setTimeout(() => {
              if (finished || !subscription?.catchUp) return;
              catchUps += 1;
              logger.info(`no chunk of answer ${data.messageId} for ${ANSWER_QUIET_MS} ms; reading the journal`);
              const failed = (error) => logger.warn('Reading the answer from the journal failed', error);
              try {
                Promise.resolve(subscription.catchUp()).catch(failed);
              } catch (error) {
                failed(error);
              }
              armQuietTimer();
            }, ANSWER_QUIET_MS);
          };
          subscription = gql
            .graphql({ query: ON_ADD_CHAT_TOKEN, variables: { callId: data.callId, messageId: data.messageId } })
            .subscribe({
              next: (message) => {
                const token = message?.data?.onAddChatToken;
                if (!token || finished) return;
                reply({ type: 'STRANDS_TOKEN_MESSAGE', token });
                // One subscription per answer: close it once the answer is complete.
                if (token.IsComplete) {
                  close();
                  onAnswerCompleteRef.current?.();
                } else {
                  armQuietTimer();
                }
              },
              error: (error) => logger.error('Token subscription error', error),
            });
          if (finished) {
            // The final token arrived before subscribe() returned.
            subscription.unsubscribe?.();
          } else {
            answers.set(subscription, close);
            armQuietTimer();
          }
        } catch (error) {
          logger.error('Failed to set up token subscription', error);
        }
      }
    };

    window.addEventListener('message', handleMessage);
    return () => {
      window.removeEventListener('message', handleMessage);
      [...answers.values()].forEach((closeAnswer) => closeAnswer());
    };
  }, []);
};

export default useStrandsChatBridge;
