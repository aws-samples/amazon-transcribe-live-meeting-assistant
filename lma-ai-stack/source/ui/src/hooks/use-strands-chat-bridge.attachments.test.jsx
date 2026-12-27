/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Files attached to the meeting assistant conversation, as the page that hosts
 * the chat frame handles them: an upload signed for the signed-in user and then
 * the file PUT to it with the type it was signed for, refused to a Participant
 * without any request, and the attached files' ids sent with a question only
 * when the conversation has any.
 */
import { renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest';

const groups = vi.hoisted(() => ({ current: { userGroups: ['User'], isAdmin: false, role: 'User' } }));

vi.mock('../contexts/app', () => ({
  default: () => ({ user: { username: 'owner@example.com', attributes: { email: 'owner@example.com' } } }),
}));
vi.mock('./use-user-groups', () => ({ default: () => groups.current }));

// eslint-disable-next-line import/first
import useStrandsChatBridge, {
  CREATE_ASSISTANT_ATTACHMENT_UPLOAD,
  SEND_CHAT_MESSAGE,
  chatMessageInput,
} from './use-strands-chat-bridge';

const ask = (source, data) =>
  window.dispatchEvent(new MessageEvent('message', { origin: window.location.origin, source, data }));

const PDF_TYPE = 'application/pdf';
const UPLOAD = {
  AttachmentId: 'att_1',
  ConversationId: 'conv-1234',
  UploadUrl: 'https://bucket.s3.us-east-1.amazonaws.com/k?X-Amz-Signature=s',
  ContentType: PDF_TYPE,
  Size: 4,
  ExpiresAt: '2026-12-03T06:00:00Z',
};

const attachRequest = (file, extra = {}) => ({
  type: 'STRANDS_ATTACH_FILE',
  requestId: 'r-1',
  callId: 'Weekly sync',
  conversationId: 'conv-1234',
  fileName: file.name,
  contentType: PDF_TYPE,
  file,
  ...extra,
});

const reply = (source) => source.postMessage.mock.calls[0][0];

describe('attaching a file to the conversation', () => {
  let hook;
  beforeEach(() => {
    groups.current = { userGroups: ['User'], isAdmin: false, role: 'User' };
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({ ok: true, status: 200 })),
    );
  });
  afterEach(() => {
    hook?.unmount();
    vi.unstubAllGlobals();
  });

  it('signs an upload for the meeting and conversation, then PUTs the file with the signed type', async () => {
    const client = { graphql: vi.fn(async () => ({ data: { createAssistantAttachmentUpload: UPLOAD } })) };
    const source = { postMessage: vi.fn() };
    hook = renderHook(() => useStrandsChatBridge('Weekly sync', { client }));
    const file = new File(['%PDF'], 'Plan.PDF', { type: '' });
    ask(source, attachRequest(file));
    await waitFor(() => expect(source.postMessage).toHaveBeenCalled());
    expect(client.graphql).toHaveBeenCalledWith({
      query: CREATE_ASSISTANT_ATTACHMENT_UPLOAD,
      variables: {
        input: { CallId: 'Weekly sync', ConversationId: 'conv-1234', ContentType: PDF_TYPE, Size: 4 },
      },
    });
    expect(fetch).toHaveBeenCalledWith(UPLOAD.UploadUrl, {
      method: 'PUT',
      headers: { 'Content-Type': PDF_TYPE },
      body: file,
    });
    expect(reply(source)).toEqual({
      type: 'STRANDS_ATTACH_FILE_RESPONSE',
      requestId: 'r-1',
      success: true,
      attachmentId: 'att_1',
    });
  });

  it('refuses a Participant without any request', async () => {
    groups.current = { userGroups: ['Participant'], isAdmin: false, role: 'Participant' };
    const client = { graphql: vi.fn() };
    const source = { postMessage: vi.fn() };
    hook = renderHook(() => useStrandsChatBridge('Weekly sync', { client }));
    ask(source, attachRequest(new File(['%PDF'], 'plan.pdf')));
    await waitFor(() => expect(source.postMessage).toHaveBeenCalled());
    expect(client.graphql).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
    expect(reply(source)).toMatchObject({ type: 'STRANDS_ATTACH_FILE_RESPONSE', requestId: 'r-1', success: false });
  });

  it.each([
    ['a PowerPoint file', new File(['x'], 'deck.pptx'), /PowerPoint/],
    ['an empty file', new File([], 'notes.txt'), /empty/],
    ['another type', new File(['x'], 'run.exe'), /only images/],
  ])('refuses %s before asking for an upload', async (_label, file, message) => {
    const client = { graphql: vi.fn() };
    const source = { postMessage: vi.fn() };
    hook = renderHook(() => useStrandsChatBridge('Weekly sync', { client }));
    ask(source, attachRequest(file));
    await waitFor(() => expect(source.postMessage).toHaveBeenCalled());
    expect(client.graphql).not.toHaveBeenCalled();
    expect(reply(source).success).toBe(false);
    expect(reply(source).error).toMatch(message);
  });

  it('refuses an image larger than the model reads', async () => {
    const client = { graphql: vi.fn() };
    const source = { postMessage: vi.fn() };
    hook = renderHook(() => useStrandsChatBridge('Weekly sync', { client }));
    const big = new File(['x'], 'photo.png');
    Object.defineProperty(big, 'size', { value: 3750001 });
    ask(source, attachRequest(big));
    await waitFor(() => expect(source.postMessage).toHaveBeenCalled());
    expect(client.graphql).not.toHaveBeenCalled();
    expect(reply(source)).toMatchObject({ success: false, error: 'images can be at most 3.75 MB' });
  });

  it('reports a refused upload signature to the frame', async () => {
    const client = {
      graphql: vi.fn(async () => {
        throw new Error('Unauthorized');
      }),
    };
    const source = { postMessage: vi.fn() };
    hook = renderHook(() => useStrandsChatBridge('Weekly sync', { client }));
    ask(source, attachRequest(new File(['%PDF'], 'plan.pdf')));
    await waitFor(() => expect(source.postMessage).toHaveBeenCalled());
    expect(fetch).not.toHaveBeenCalled();
    expect(reply(source)).toMatchObject({ success: false, error: 'Unauthorized' });
  });

  it('reports a PUT that S3 refused', async () => {
    fetch.mockResolvedValue({ ok: false, status: 403 });
    const client = { graphql: vi.fn(async () => ({ data: { createAssistantAttachmentUpload: UPLOAD } })) };
    const source = { postMessage: vi.fn() };
    hook = renderHook(() => useStrandsChatBridge('Weekly sync', { client }));
    ask(source, attachRequest(new File(['%PDF'], 'plan.pdf')));
    await waitFor(() => expect(source.postMessage).toHaveBeenCalled());
    expect(reply(source)).toMatchObject({ success: false, error: 'the upload was refused (HTTP 403)' });
  });

  it("sends the conversation's attached files with a question", async () => {
    const client = { graphql: vi.fn(async () => ({ data: { sendChatMessage: { MessageId: 'm' } } })) };
    const source = { postMessage: vi.fn() };
    hook = renderHook(() => useStrandsChatBridge('Weekly sync', { client }));
    ask(source, {
      type: 'STRANDS_CHAT_REQUEST',
      callId: 'Weekly sync',
      message: 'Compare the plan with the discussion',
      messageId: 'msg-1',
      conversationId: 'conv-1234',
      attachments: [{ attachmentId: 'att_1', fileName: 'plan.pdf' }],
    });
    await waitFor(() => expect(source.postMessage).toHaveBeenCalled());
    expect(client.graphql).toHaveBeenCalledWith({
      query: SEND_CHAT_MESSAGE,
      variables: {
        input: {
          CallId: 'Weekly sync',
          Message: 'Compare the plan with the discussion',
          ConversationHistory: [],
          ConversationId: 'conv-1234',
          Attachments: [{ AttachmentId: 'att_1', FileName: 'plan.pdf' }],
        },
      },
    });
  });
});

describe('chatMessageInput', () => {
  it('sends no conversation or attachments for a question of a conversation without files', () => {
    expect(chatMessageInput({ callId: 'c', message: 'hi', attachments: [] })).toEqual({
      CallId: 'c',
      Message: 'hi',
      ConversationHistory: [],
    });
  });

  it('names the conversation, without files, when the chat panel names it', () => {
    // A later question of a conversation that had files: its answer is kept for the asker.
    expect(chatMessageInput({ callId: 'c', message: 'hi', conversationId: 'conv-1234', attachments: [] })).toEqual({
      CallId: 'c',
      Message: 'hi',
      ConversationHistory: [],
      ConversationId: 'conv-1234',
    });
  });

  it('sends at most five files, each name at most 200 characters', () => {
    const attachments = Array.from({ length: 7 }, (_, i) => ({ attachmentId: `a${i}`, fileName: 'n'.repeat(300) }));
    const input = chatMessageInput({ callId: 'c', message: 'hi', conversationId: 'conv-1234', attachments });
    expect(input.Attachments).toHaveLength(5);
    expect(input.Attachments[0]).toEqual({ AttachmentId: 'a0', FileName: 'n'.repeat(200) });
  });
});
