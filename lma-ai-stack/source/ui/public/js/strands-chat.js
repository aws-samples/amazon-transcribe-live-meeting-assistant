/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/*
 * The chat frame's own script (strands-chat.html). A classic script loaded
 * at the end of <body>, after js/render-markdown.js, so its top-level
 * declarations are page globals as they were when the code sat inline.
 * Kept in a file served from this origin so the page runs under a
 * Content-Security-Policy whose script-src is 'self'.
 */
const urlParams = new URLSearchParams(window.location.search);
const callId = urlParams.get("callId");

const chatMessages = document.getElementById('chatMessages');
const messageInput = document.getElementById('messageInput');
const sendButton = document.getElementById('sendButton');

// Conversation history tracking
const conversationHistory = [];
const MAX_HISTORY_MESSAGES = 10; // 5 pairs (user + assistant)

// Thinking steps tracking
const thinkingSteps = new Map();

// The conversation as shown, kept in this browser tab's sessionStorage under
// the key the page gives (STRANDS_HOST_FEATURES `conversationKey`: one per
// signed-in user and meeting), so a reload of the meeting page shows it again
// and the assistant still has its history. The page removes these keys when
// its user signs out. Each entry is { role, text, about, boards }.
const shownConversation = [];
const MAX_SAVED_ENTRIES = 40;
let conversationKey = null;
let conversationRestored = false;

function saveConversation() {
    if (!conversationKey) return;
    try {
        const record = {
            entries: shownConversation.slice(-MAX_SAVED_ENTRIES),
            history: conversationHistory,
        };
        // The files attached to the conversation, by id and name only (never
        // their content), with the conversation they were attached to.
        if (conversationId) record.conversationId = conversationId;
        if (conversationUsedFiles) record.usedFiles = true;
        const kept = attachedFiles.filter((file) => file.state === 'attached');
        if (kept.length) {
            record.attachments = kept.map(({ attachmentId, fileName, attachedAt }) => ({
                attachmentId, fileName, attachedAt,
            }));
        }
        window.sessionStorage.setItem(conversationKey, JSON.stringify(record));
    } catch (error) {
        // Storage full or unavailable: the conversation lasts for this page only.
    }
}

function remember(entry) {
    shownConversation.push(entry);
    if (shownConversation.length > MAX_SAVED_ENTRIES) shownConversation.shift();
    saveConversation();
}

// Files attached to this conversation (STRANDS_ATTACH_FILE), for the
// assistant to read when a question needs them. Offered only when the page
// says it can upload them (STRANDS_HOST_FEATURES `attachFiles`: the meeting
// page, for Admins and Users). The page uploads each file for the signed-in
// user and this conversation, and the assistant is given the attached files'
// ids and names with each question; only the person who attached a file can
// have it read, and only for ATTACHMENT_LIFETIME_MS after it was attached.
// The types and limits are those the assistant reads chat attachments with,
// copied from src/components/call-panel/assistant-attachments.js, which
// assistant-attachments.test.js holds this copy equal to.
const ATTACHMENT_TYPES = {
    png: 'image/png',
    jpg: 'image/jpeg',
    jpeg: 'image/jpeg',
    gif: 'image/gif',
    webp: 'image/webp',
    pdf: 'application/pdf',
    docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    doc: 'application/msword',
    xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    xls: 'application/vnd.ms-excel',
    txt: 'text/plain',
    csv: 'text/csv',
    md: 'text/markdown',
    markdown: 'text/markdown',
};
const MAX_IMAGE_BYTES = 3750000;
const MAX_DOCUMENT_BYTES = 4500000;
const MAX_ATTACHMENTS = 5;
const ATTACHMENT_LIFETIME_MS = 24 * 60 * 60 * 1000;
const MAX_FILE_NAME_CHARS = 200;
// How long the page has to upload one file.
const ATTACH_TIMEOUT_MS = 120000;
const ATTACHMENT_ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;
const CONVERSATION_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;

// The conversation's id, made when it is first needed and kept with it.
let conversationId = null;
// Each { localId, attachmentId, fileName, attachedAt, state, error }; state is
// 'uploading', 'attached' or 'failed'.
let attachedFiles = [];
let nextLocalId = 1;
// Whether a question of this conversation was sent with files. Its later
// questions then name the conversation, so their answers, which may draw on
// what earlier answers quoted from a file, are kept for this user too.
let conversationUsedFiles = false;

const attachButton = document.getElementById('attachButton');
const attachInput = document.getElementById('attachInput');
const attachedFilesBox = document.getElementById('attachedFiles');
const attachedFilesList = document.getElementById('attachedFilesList');

function currentConversationId() {
    if (!conversationId) {
        conversationId = window.crypto && typeof window.crypto.randomUUID === 'function'
            ? window.crypto.randomUUID()
            : `c${Date.now().toString(36)}${Math.random().toString(36).slice(2, 12)}`;
    }
    return conversationId;
}

/** The stored type for a file name, or null when it is not accepted. */
function attachmentType(fileName) {
    const match = /\.([A-Za-z0-9]+)$/.exec(String(fileName || ''));
    return (match && ATTACHMENT_TYPES[match[1].toLowerCase()]) || null;
}

/** Why a file cannot be attached, or null when it can. */
function attachmentRefusal(fileName, size) {
    const type = attachmentType(fileName);
    if (!type) {
        return /\.pptx?$/i.test(String(fileName || ''))
            ? 'PowerPoint files cannot be read by the assistant'
            : 'only images, PDF, Word, Excel, text, CSV and Markdown files can be attached';
    }
    if (!Number.isInteger(size) || size <= 0) return 'the file is empty';
    const limit = type.startsWith('image/') ? MAX_IMAGE_BYTES : MAX_DOCUMENT_BYTES;
    if (size > limit) {
        return `${type.startsWith('image/') ? 'images' : 'documents'} can be at most ${limit / 1000000} MB`;
    }
    return null;
}

/** Drops the attached files whose time is up; true when any was dropped. */
function dropExpiredAttachments(now = Date.now()) {
    const before = attachedFiles.length;
    attachedFiles = attachedFiles.filter((file) => file.state !== 'attached'
        || now - file.attachedAt < ATTACHMENT_LIFETIME_MS);
    return attachedFiles.length !== before;
}

/** The files the next question is sent with: attached, and still in their time. */
function liveAttachments() {
    if (dropExpiredAttachments()) {
        renderAttachedFiles();
        saveConversation();
    }
    return attachedFiles.filter((file) => file.state === 'attached');
}

function removeAttachment(localId) {
    attachedFiles = attachedFiles.filter((file) => file.localId !== localId);
    renderAttachedFiles();
    saveConversation();
}

const ATTACHMENT_STATES = { uploading: 'attaching...', attached: 'attached' };

function renderAttachedFiles() {
    if (!attachedFilesBox) return;
    attachedFilesList.replaceChildren();
    attachedFiles.forEach((file) => {
        const chip = document.createElement('li');
        chip.className = `attached-file ${file.state}`;
        const name = document.createElement('span');
        name.className = 'attached-file-name';
        name.textContent = file.fileName;
        name.title = file.fileName;
        const state = document.createElement('span');
        state.className = 'attached-file-state';
        state.textContent = file.state === 'failed'
            ? `could not attach: ${file.error || 'try again'}`
            : ATTACHMENT_STATES[file.state];
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'attached-file-remove';
        remove.setAttribute('aria-label', `Remove ${file.fileName}`);
        remove.textContent = '×';
        remove.addEventListener('click', () => removeAttachment(file.localId));
        chip.append(name, state, remove);
        attachedFilesList.appendChild(chip);
    });
    attachedFilesBox.hidden = attachedFiles.length === 0;
}

/** Asks the page to upload one file for this conversation. */
function requestUpload(file, contentType) {
    return new Promise((resolve, reject) => {
        const requestId = `attach-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        let timer = null;
        const handler = (event) => {
            if (!isFromParent(event)) return;
            if (event.data?.type !== 'STRANDS_ATTACH_FILE_RESPONSE' || event.data.requestId !== requestId) return;
            window.removeEventListener('message', handler);
            clearTimeout(timer);
            const { success, attachmentId, error } = event.data;
            if (success && typeof attachmentId === 'string' && ATTACHMENT_ID_PATTERN.test(attachmentId)) {
                resolve(attachmentId);
            } else {
                reject(new Error(typeof error === 'string' && error ? error : 'the file could not be uploaded'));
            }
        };
        window.addEventListener('message', handler);
        timer = setTimeout(() => {
            window.removeEventListener('message', handler);
            reject(new Error('the upload took too long'));
        }, ATTACH_TIMEOUT_MS);
        window.parent.postMessage({
            type: 'STRANDS_ATTACH_FILE',
            requestId,
            callId,
            conversationId: currentConversationId(),
            fileName: String(file.name || 'file').slice(0, MAX_FILE_NAME_CHARS),
            contentType,
            file,
        }, PARENT_ORIGIN);
    });
}

/** Attaches one file chosen with the paperclip; a refusal is shown on its chip. */
async function attachFile(file) {
    if (!file) return;
    dropExpiredAttachments();
    const fileName = String(file.name || 'file').slice(0, MAX_FILE_NAME_CHARS);
    const entry = { localId: nextLocalId++, attachmentId: null, fileName, attachedAt: 0, state: 'uploading', error: '' };
    const counted = attachedFiles.filter((f) => f.state !== 'failed').length;
    const refusal = counted >= MAX_ATTACHMENTS
        ? `at most ${MAX_ATTACHMENTS} files can be attached to a conversation`
        : attachmentRefusal(file.name, file.size);
    attachedFiles.push(entry);
    if (refusal) {
        entry.state = 'failed';
        entry.error = refusal;
        renderAttachedFiles();
        return;
    }
    renderAttachedFiles();
    try {
        entry.attachmentId = await requestUpload(file, attachmentType(file.name));
        entry.attachedAt = Date.now();
        entry.state = 'attached';
    } catch (error) {
        entry.state = 'failed';
        entry.error = error.message;
    }
    // Removed while it was uploading: not shown again.
    if (!attachedFiles.includes(entry)) return;
    renderAttachedFiles();
    saveConversation();
}

attachButton?.addEventListener('click', () => attachInput.click());
attachInput?.addEventListener('change', () => {
    const files = [...(attachInput.files || [])];
    attachInput.value = '';
    files.forEach((file) => attachFile(file));
    messageInput.focus();
});

/** The attached files kept with the conversation, read back once on a reload. */
function restoreAttachments(saved) {
    if (saved.usedFiles === true) conversationUsedFiles = true;
    if (attachedFiles.length) return;
    if (typeof saved.conversationId === 'string' && CONVERSATION_ID_PATTERN.test(saved.conversationId)) {
        conversationId = saved.conversationId;
    }
    if (!conversationId || !Array.isArray(saved.attachments)) return;
    saved.attachments
        .filter((file) => file && typeof file.attachmentId === 'string'
            && ATTACHMENT_ID_PATTERN.test(file.attachmentId)
            && typeof file.fileName === 'string' && Number.isFinite(file.attachedAt))
        .slice(0, MAX_ATTACHMENTS)
        .forEach((file) => attachedFiles.push({
            localId: nextLocalId++,
            attachmentId: file.attachmentId,
            fileName: file.fileName.slice(0, MAX_FILE_NAME_CHARS),
            attachedAt: file.attachedAt,
            state: 'attached',
            error: '',
        }));
    dropExpiredAttachments();
    renderAttachedFiles();
}

// Filled by loadButtonConfiguration, which runs at the end of this script.
let buttonConfig = null;

// This page is always served from the same origin as the LMA app that
// frames it, so the postMessage channel is pinned to that origin in both
// directions: outbound messages target PARENT_ORIGIN instead of '*', and
// inbound messages are only acted on when they came from it.
const PARENT_ORIGIN = window.location.origin;

const isFromParent = (event) => event.origin === PARENT_ORIGIN;

// Frames of the shared screen in answers. The assistant shows one as
// ![alt](keyframe:<FrameId>) (see get_meeting_frames);
// withKeyframePlaceholders (js/render-markdown.js) turns each into a
// placeholder image carrying the id, and the page signs a link for it
// (STRANDS_RESOLVE_KEYFRAMES) through the meeting's access check.
// Signed links last an hour; one fetched more than this long ago is
// fetched again rather than shown.
const KEYFRAME_LINK_MS = 50 * 60 * 1000;
const keyframeLinks = new Map();
const freshLink = (frameId) => {
    const link = keyframeLinks.get(frameId);
    return link && Date.now() - link.fetchedAt < KEYFRAME_LINK_MS ? link : null;
};

function renderAssistantMarkdown(text) {
    return renderMarkdownSafe(withKeyframePlaceholders(text));
}

// What the page hosting this frame can do with a frame of the shared
// screen, from its STRANDS_HOST_FEATURES message. The meeting page can
// show the moment in its transcript; the embeddable chat panel cannot,
// and never sends the message.
const hostFeatures = { showInTranscript: false, pinToWhiteboard: false, openWhiteboard: false };

// What the next question is about, when the page asked about something on it
// (STRANDS_ASK_WITH_CONTEXT: a guidance card, a whiteboard panel): shown above
// the composer, and sent with the question as quoted context.
const askContext = document.getElementById('askContext');
const askContextLabel = document.getElementById('askContextLabel');
const askContextExcerpt = document.getElementById('askContextExcerpt');
// The page holds the same limit (MAX_ACTION_TEXT in src/components/common/meeting-actions.js).
const MAX_CONTEXT_CHARS = 6000;
const DEFAULT_PLACEHOLDER = messageInput.placeholder;
let pendingContext = null;

function setAskContext(context) {
    pendingContext = context;
    if (!askContext) return;
    if (!context) {
        askContext.hidden = true;
        messageInput.placeholder = DEFAULT_PLACEHOLDER;
        return;
    }
    askContextLabel.textContent = context.label;
    // The excerpt leaves out the first line when the label already says it.
    const [firstLine, ...rest] = context.text.split('\n');
    const labelText = context.label.includes(': ') ? context.label.split(': ').slice(1).join(': ') : context.label;
    askContextExcerpt.textContent = (firstLine.trim() === labelText.trim() ? rest.join(' ') : context.text).trim();
    askContext.hidden = false;
    messageInput.placeholder = context.question
        ? 'Send to ask, or type a question'
        : 'Ask about this...';
    messageInput.focus();
}

document.getElementById('askContextRemove')?.addEventListener('click', () => setAskContext(null));

/** The message sent for a question asked about something on the page. */
function withContext(question, context) {
    // The label and the text come from the meeting (a card's title, a panel's),
    // so both go inside the quoting. Every < and > in them is replaced with a
    // look-alike (‹ ›), so they hold no tag at all and cannot close the block:
    // the assistant's fixed instructions treat a <quoted> block of the request
    // as quoted data.
    const inert = (value) => value.replace(/</g, '‹').replace(/>/g, '›');
    return `${question}\n\nMy question is about this, from the meeting page:\n`
        + `<quoted>\n${inert(context.label)}\n\n${inert(context.text)}\n</quoted>`;
}

// The whiteboards an answer made or changed, from its tool results.
const WHITEBOARD_CHANGE_TOOLS = ['create_meeting_whiteboard', 'update_meeting_whiteboard'];
const boardsByMessage = new Map();

function noteWhiteboardChange(messageId, step) {
    if (step?.Type !== 'tool_result' || step.Success === false) return;
    if (!WHITEBOARD_CHANGE_TOOLS.includes(step.ToolName) || !step.ToolInput) return;
    let changed = null;
    try {
        changed = JSON.parse(step.ToolInput);
    } catch (error) {
        return;
    }
    if (!changed || typeof changed.whiteboardId !== 'string') return;
    const boards = boardsByMessage.get(messageId) || new Map();
    boards.set(changed.whiteboardId, typeof changed.whiteboardTitle === 'string' ? changed.whiteboardTitle : '');
    boardsByMessage.set(messageId, boards);
}

/** The buttons under a finished answer: open the whiteboards it changed, pin it to a whiteboard. */
function appendAnswerActions(messageId, answerText, afterElement) {
    const boards = boardsByMessage.get(messageId);
    const offerPin = hostFeatures.pinToWhiteboard && Boolean(answerText && answerText.trim());
    const offerOpen = hostFeatures.openWhiteboard && Boolean(boards && boards.size > 0);
    if (!offerPin && !offerOpen) return;
    const row = document.createElement('div');
    row.className = 'answer-actions';
    if (offerOpen) {
        boards.forEach((title, whiteboardId) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'answer-action';
            button.textContent = title ? `Open "${title}"` : 'Open the whiteboard';
            button.addEventListener('click', () => {
                window.parent.postMessage({ type: 'STRANDS_OPEN_WHITEBOARD', whiteboardId }, PARENT_ORIGIN);
            });
            row.appendChild(button);
        });
    }
    if (offerPin) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'answer-action';
        button.textContent = 'Pin to whiteboard';
        button.title = "Add this answer to one of the meeting's whiteboards";
        button.addEventListener('click', () => {
            window.parent.postMessage(
                {
                    type: 'STRANDS_PIN_TO_WHITEBOARD',
                    text: answerText,
                },
                PARENT_ORIGIN,
            );
        });
        row.appendChild(button);
    }
    if (afterElement && afterElement.parentNode === chatMessages) {
        afterElement.after(row);
    } else {
        chatMessages.appendChild(row);
    }
}

// The full-size picture is shown in this frame: the page frames it with
// a sandbox that allows no popups, so window.open would be dropped.
function openKeyframeOverlay(url, alt, frameId) {
    const overlay = document.createElement('div');
    overlay.className = 'lma-keyframe-overlay';
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-label', alt || 'Shared screen');
    const big = document.createElement('img');
    big.src = url;
    big.alt = alt || '';
    overlay.appendChild(big);
    const close = () => {
        overlay.remove();
        document.removeEventListener('keydown', onKey);
    };
    const onKey = (event) => {
        if (event.key === 'Escape') close();
    };
    if (hostFeatures.showInTranscript && frameId) {
        overlay.classList.add('with-actions');
        const show = document.createElement('button');
        show.type = 'button';
        show.textContent = 'Show in transcript';
        show.addEventListener('click', (event) => {
            event.stopPropagation();
            close();
            window.parent.postMessage({ type: 'STRANDS_SHOW_IN_TRANSCRIPT', frameId }, PARENT_ORIGIN);
        });
        overlay.appendChild(show);
    }
    overlay.addEventListener('click', close);
    document.addEventListener('keydown', onKey);
    document.body.appendChild(overlay);
}

function showKeyframe(img, link) {
    const url = link && (link.image || link.thumbnail);
    if (!url || !url.startsWith('https://')) return;
    img.src = url;
    img.title = 'Show full size';
    // An expired or failed link is fetched again, once.
    img.onerror = () => {
        if (img.dataset.lmaRetried) return;
        img.dataset.lmaRetried = '1';
        keyframeLinks.delete(img.dataset.lmaKeyframe);
        img.removeAttribute('src');
        resolveKeyframes(img.parentElement);
    };
    img.onclick = () => {
        const current = freshLink(img.dataset.lmaKeyframe);
        if (current) openKeyframeOverlay(current.image || current.thumbnail, img.alt, img.dataset.lmaKeyframe);
        else resolveKeyframes(img.parentElement);
    };
}

function resolveKeyframes(root) {
    if (!root) return;
    const missing = new Set();
    root.querySelectorAll('img[data-lma-keyframe]').forEach((img) => {
        const link = freshLink(img.dataset.lmaKeyframe);
        if (link) showKeyframe(img, link);
        else missing.add(img.dataset.lmaKeyframe);
    });
    if (!missing.size) return;
    const requestId = `kf-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    // A page that does not answer leaves the placeholders with their
    // text, and no listener behind.
    const giveUp = setTimeout(() => window.removeEventListener('message', onFrames), 30000);
    const onFrames = (event) => {
        if (!isFromParent(event) || event.data?.type !== 'STRANDS_KEYFRAMES' || event.data.requestId !== requestId) return;
        clearTimeout(giveUp);
        window.removeEventListener('message', onFrames);
        const fetchedAt = Date.now();
        Object.entries(event.data.frames || {}).forEach(([frameId, link]) =>
            keyframeLinks.set(frameId, { ...link, fetchedAt }));
        root.querySelectorAll('img[data-lma-keyframe]').forEach((img) => {
            const link = freshLink(img.dataset.lmaKeyframe);
            if (link) showKeyframe(img, link);
        });
    };
    window.addEventListener('message', onFrames);
    window.parent.postMessage(
        { type: 'STRANDS_RESOLVE_KEYFRAMES', requestId, callId, frameIds: [...missing].slice(0, 10) },
        PARENT_ORIGIN,
    );
}

// Messages from the page that hosts this frame.
window.addEventListener('message', (event) => {
    if (!isFromParent(event)) return;
    if (event.data?.type === 'STRANDS_RELOAD_BUTTONS') {
        // Reload button configuration when admin saves changes
        loadButtonConfiguration();
    } else if (event.data?.type === 'STRANDS_FOCUS_INPUT') {
        // The meeting page's assistant panel was opened.
        messageInput.focus();
    } else if (event.data?.type === 'STRANDS_HOST_FEATURES') {
        hostFeatures.showInTranscript = event.data.showInTranscript === true;
        hostFeatures.pinToWhiteboard = event.data.pinToWhiteboard === true;
        hostFeatures.openWhiteboard = event.data.openWhiteboard === true;
        // The paperclip, where the page can upload a file for this user.
        if (attachButton) attachButton.hidden = event.data.attachFiles !== true;
        if (typeof event.data.conversationKey === 'string' && event.data.conversationKey) {
            conversationKey = event.data.conversationKey.slice(0, 500);
            restoreConversation();
        }
    } else if (event.data?.type === 'STRANDS_ASK_WITH_CONTEXT') {
        const { label, text, question } = event.data;
        if (typeof label !== 'string' || typeof text !== 'string' || !text.trim()) return;
        setAskContext({
            label: label.slice(0, 200),
            text: text.slice(0, MAX_CONTEXT_CHARS),
            question: typeof question === 'string' ? question.slice(0, 500) : '',
        });
    } else if (event.data?.type === 'STRANDS_THEME') {
        // The page's light or dark mode, which this frame follows.
        document.documentElement.classList.toggle('dark', event.data.dark === true);
    } else if (event.data?.type === 'STRANDS_QUICK_ACTIONS') {
        // The meeting playbook's quick actions, first in the row at the composer.
        playbookActions = playbookActionsFrom(event.data);
        renderButtonRow();
    }
});

// Escape in this frame closes the meeting page's assistant panel. Keys
// pressed in a frame do not reach the page that hosts it, so it is told.
// A picture open full size takes Escape for itself (openKeyframeOverlay).
document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || event.defaultPrevented) return;
    if (document.querySelector('.lma-keyframe-overlay')) return;
    // So does the row's More menu while it is open.
    if (!moreMenu.hidden) {
        closeMoreMenu({ returnFocus: true });
        return;
    }
    window.parent.postMessage({ type: 'STRANDS_ESCAPE' }, PARENT_ORIGIN);
});

// Where an answer is shown: the box follows it down as it grows, but never
// past its start, so the start of the newest answer stays in view however long
// it is; what is above it is a scroll up.
function followAnswer(element) {
    const start = element.getBoundingClientRect().top - chatMessages.getBoundingClientRect().top
        + chatMessages.scrollTop - 8;
    const bottom = chatMessages.scrollHeight - chatMessages.clientHeight;
    chatMessages.scrollTop = Math.max(0, Math.min(start, bottom));
}

function scrollToEnd() {
    chatMessages.scrollTop = chatMessages.scrollHeight;
}

/**
 * A question as it is shown, what it is about when the page attached something,
 * and the names of the files attached to the conversation when it was asked.
 */
function renderQuestion(question, about, files) {
    const messageDiv = document.createElement('div');
    messageDiv.className = 'message user';
    messageDiv.textContent = question;
    if (about) {
        const aboutSpan = document.createElement('span');
        aboutSpan.className = 'message-context';
        aboutSpan.textContent = 'About: ' + about;
        messageDiv.appendChild(aboutSpan);
    }
    if (Array.isArray(files) && files.length) {
        const filesSpan = document.createElement('span');
        filesSpan.className = 'message-context message-files';
        filesSpan.textContent = 'Files: ' + files.join(', ');
        messageDiv.appendChild(filesSpan);
    }
    chatMessages.appendChild(messageDiv);
    return messageDiv;
}

/** An answer as it is shown: rendered from Markdown, or as text. */
function renderAnswer(text, messageDiv = document.createElement('div')) {
    messageDiv.className = 'message assistant';
    const rendered = renderAssistantMarkdown(text);
    if (rendered !== null) {
        messageDiv.innerHTML = rendered;
        resolveKeyframes(messageDiv);
    } else {
        messageDiv.textContent = text;
    }
    if (!messageDiv.parentNode) chatMessages.appendChild(messageDiv);
    return messageDiv;
}

/** The conversation kept for this tab, shown again once, below the welcome. */
function restoreConversation() {
    if (conversationRestored || !conversationKey) return;
    conversationRestored = true;
    let saved = null;
    try {
        saved = JSON.parse(window.sessionStorage.getItem(conversationKey) || 'null');
    } catch (error) {
        saved = null;
    }
    if (!saved || !Array.isArray(saved.entries)) return;
    let lastAnswer = null;
    saved.entries.forEach((entry, index) => {
        if (!entry || typeof entry.text !== 'string') return;
        shownConversation.push(entry);
        if (entry.role === 'user') {
            const files = Array.isArray(entry.files) ? entry.files.filter((name) => typeof name === 'string') : [];
            renderQuestion(entry.text, typeof entry.about === 'string' ? entry.about : '', files);
        } else if (entry.role === 'assistant') {
            const messageId = 'restored-' + index;
            if (Array.isArray(entry.boards) && entry.boards.length) {
                boardsByMessage.set(messageId, new Map(entry.boards
                    .filter((board) => Array.isArray(board) && typeof board[0] === 'string')
                    .map(([id, title]) => [id, typeof title === 'string' ? title : ''])));
            }
            lastAnswer = renderAnswer(entry.text);
            appendAnswerActions(messageId, entry.text, lastAnswer);
        } else {
            const errorDiv = document.createElement('div');
            errorDiv.className = 'message error';
            errorDiv.textContent = entry.text;
            chatMessages.appendChild(errorDiv);
        }
    });
    if (Array.isArray(saved.history)) {
        saved.history
            .filter((item) => item && typeof item.content === 'string' && ['user', 'assistant'].includes(item.role))
            .slice(-MAX_HISTORY_MESSAGES)
            .forEach((item) => conversationHistory.push(item));
    }
    restoreAttachments(saved);
    if (lastAnswer) followAnswer(lastAnswer);
    else scrollToEnd();
}

// Thinking process functions
function createThinkingContainer(messageId) {
    const container = document.createElement('div');
    container.className = 'thinking-container';
    container.id = `thinking-${messageId}`;

    const header = document.createElement('div');
    header.className = 'thinking-header';

    // Built with DOM nodes rather than an HTML string because messageId
    // comes from the backend response.
    const currentStep = document.createElement('div');
    currentStep.className = 'thinking-current-step';

    const spinnerWrapper = document.createElement('div');
    spinnerWrapper.style.width = '12px';
    const spinner = document.createElement('span');
    spinner.className = 'thinking-spinner';
    spinnerWrapper.appendChild(spinner);

    const currentStepLabel = document.createElement('span');
    currentStepLabel.id = `current-step-text-${messageId}`;
    currentStepLabel.textContent = 'Analyzing request...';

    currentStep.appendChild(spinnerWrapper);
    currentStep.appendChild(document.createTextNode(' '));
    currentStep.appendChild(currentStepLabel);

    const toggle = document.createElement('div');
    toggle.className = 'thinking-toggle';
    toggle.textContent = '▼';

    header.appendChild(currentStep);
    header.appendChild(toggle);

    const details = document.createElement('div');
    details.className = 'thinking-details';
    details.id = `thinking-details-${messageId}`;

    container.appendChild(header);
    container.appendChild(details);

    // Toggle expand/collapse
    header.addEventListener('click', () => {
        details.classList.toggle('expanded');
        toggle.textContent = details.classList.contains('expanded')
            ? '▲'
            : '▼';
    });

    chatMessages.appendChild(container);
    chatMessages.scrollTop = chatMessages.scrollHeight;
    return container;
}

function addThinkingStep(messageId, step) {
    if (!thinkingSteps.has(messageId)) {
        thinkingSteps.set(messageId, []);
    }

    const steps = thinkingSteps.get(messageId);
    steps.push(step);

    // Update current step display
    updateCurrentStepDisplay(messageId, step);

    // Add to detailed view
    addStepToDetailedView(messageId, step);
}

function updateCurrentStepDisplay(messageId, step) {
    const currentStepText = document.getElementById(`current-step-text-${messageId}`);
    if (!currentStepText) {
        console.warn('[STRANDS] current-step-text element not found for:', messageId);
        return;
    }

    let displayText = '';
    let icon = '';

    switch(step.Type) {
        case 'reasoning':
            icon = '🧠';
            displayText = step.Content || 'Thinking...';
            if (displayText.length > 60) {
                displayText = displayText.substring(0, 60) + '...';
            }
            break;
        case 'tool_use':
            icon = '🔧';
            displayText = `Using ${formatToolName(step.ToolName)}...`;
            break;
        case 'tool_result':
            icon = step.Success ? '✅' : '❌';
            displayText = step.Success
                ? `Completed ${formatToolName(step.ToolName)}`
                : `Error in ${formatToolName(step.ToolName)}`;
            break;
        case 'status':
            icon = '⚙️';
            displayText = step.Content || 'Processing...';
            break;
    }

    // step.Content is model output and the label needs no markup, so it
    // is written as text.
    currentStepText.textContent = `${icon} ${displayText}`;
}

function addStepToDetailedView(messageId, step) {
    const details = document.getElementById(`thinking-details-${messageId}`);
    if (!details) {
        console.warn('[STRANDS] thinking-details element not found for:', messageId);
        return;
    }

    const stepDiv = document.createElement('div');
    let stepClass = 'thinking-step ' + step.Type.replace('_', '-');
    if (step.Type === 'tool_result' && !step.Success) {
        stepClass += ' error';
    }
    stepDiv.className = stepClass;

    const header = document.createElement('div');
    header.className = 'thinking-step-header';

    let icon = '';
    let title = '';

    switch(step.Type) {
        case 'reasoning':
            icon = '🧠';
            title = 'Reasoning';
            break;
        case 'tool_use':
            icon = '🔧';
            title = `Tool: ${formatToolName(step.ToolName)}`;
            break;
        case 'tool_result':
            icon = step.Success ? '✅' : '❌';
            title = step.Success ? 'Result' : 'Error';
            break;
        case 'status':
            icon = '⚙️';
            title = 'Status';
            break;
    }

    // `title` embeds step.ToolName from the agent, so the two spans are
    // created as nodes and filled with text.
    const iconSpan = document.createElement('span');
    iconSpan.textContent = icon;
    const titleSpan = document.createElement('span');
    titleSpan.textContent = title;
    header.appendChild(iconSpan);
    header.appendChild(titleSpan);
    stepDiv.appendChild(header);

    if (step.Content) {
        const content = document.createElement('div');
        content.className = 'thinking-step-content';
        content.textContent = step.Content;
        stepDiv.appendChild(content);
    }

    if (step.ToolInput) {
        const params = document.createElement('div');
        params.className = 'tool-params';
        try {
            const parsed = JSON.parse(step.ToolInput);
            params.textContent = `Parameters: ${JSON.stringify(parsed, null, 2)}`;
        } catch (e) {
            params.textContent = `Parameters: ${step.ToolInput}`;
        }
        stepDiv.appendChild(params);
    }

    if (step.ToolResult) {
        const result = document.createElement('div');
        result.className = 'thinking-step-content';
        result.textContent = truncateText(step.ToolResult, 200);
        stepDiv.appendChild(result);
    }

    const timestamp = document.createElement('div');
    timestamp.className = 'thinking-step-timestamp';
    timestamp.textContent = formatTimestamp(step.Timestamp);
    stepDiv.appendChild(timestamp);

    details.appendChild(stepDiv);

    if (details.classList.contains('expanded')) {
        details.scrollTop = details.scrollHeight;
    }
}

function formatToolName(toolName) {
    if (!toolName) return 'tool';
    return toolName.replace(/_/g, ' ').replace(/\b\w/g, l => l.toUpperCase());
}

function formatTimestamp(timestamp) {
    if (!timestamp) return '';

    try {
        // Handle ISO 8601 format timestamps
        const date = new Date(timestamp);

        // Check if date is valid
        if (isNaN(date.getTime())) {
            return '';
        }

        // Format as HH:MM:SS
        return date.toLocaleTimeString('en-US', {
            hour: '2-digit',
            minute: '2-digit',
            second: '2-digit',
            hour12: false
        });
    } catch (e) {
        console.error('Error formatting timestamp:', e);
        return '';
    }
}

function truncateText(text, maxLength) {
    if (!text) return '';
    if (text.length <= maxLength) return text;
    return text.substring(0, maxLength) + '...';
}

function finalizeThinkingContainer(messageId) {
    const currentStepText = document.getElementById(`current-step-text-${messageId}`);
    if (currentStepText) {
        currentStepText.textContent = '✓ Complete';
    }

    const container = document.getElementById(`thinking-${messageId}`);
    if (container) {
        const spinner = container.querySelector('.thinking-spinner');
        if (spinner) {
            spinner.remove();
        }
    }
}

function addMessage(text, type = 'assistant', files = []) {
    // Markdown for the assistant's answers, plain text for questions and errors.
    let messageDiv;
    if (type === 'assistant') {
        messageDiv = renderAnswer(text);
        followAnswer(messageDiv);
    } else if (type === 'user' && files.length) {
        renderQuestion(text, '', files);
        scrollToEnd();
    } else {
        messageDiv = document.createElement('div');
        messageDiv.className = 'message ' + type;
        messageDiv.textContent = text;
        chatMessages.appendChild(messageDiv);
        scrollToEnd();
    }

    // Store in conversation history (skip error messages)
    if (type !== 'error') {
        conversationHistory.push({
            role: type === 'user' ? 'user' : 'assistant',
            content: text,
            timestamp: new Date().toISOString()
        });

        // Keep only last N messages
        if (conversationHistory.length > MAX_HISTORY_MESSAGES) {
            conversationHistory.shift(); // Remove oldest
        }
    }
    // Saved last, so what is kept holds this message in the history too.
    remember(files.length ? { role: type, text, files } : { role: type, text });
}

/** A question asked about something on the page: the question, and what it is about. */
function addContextQuestion(question, context, message, files = []) {
    renderQuestion(question, context.label, files);
    scrollToEnd();
    conversationHistory.push({ role: 'user', content: message, timestamp: new Date().toISOString() });
    if (conversationHistory.length > MAX_HISTORY_MESSAGES) {
        conversationHistory.shift();
    }
    remember(files.length
        ? { role: 'user', text: question, about: context.label, files }
        : { role: 'user', text: question, about: context.label });
}

function addLoadingMessage() {
    const messageDiv = document.createElement('div');
    messageDiv.className = 'message assistant loading';
    messageDiv.textContent = 'Thinking...';
    messageDiv.id = 'loadingMessage';
    chatMessages.appendChild(messageDiv);
    chatMessages.scrollTop = chatMessages.scrollHeight;
    return messageDiv;
}

function removeLoadingMessage() {
    const loadingMsg = document.getElementById('loadingMessage');
    if (loadingMsg) {
        loadingMsg.remove();
    }
}

// The questions whose answers are still coming: from the moment one is sent
// until its answer is complete (or has failed). While any is, the row of
// buttons at the composer is marked unavailable (setRowAnswering), so a button
// pressed then says why rather than doing nothing.
// Only the row waits: a question typed in the composer can still be sent
// while an answer streams.
let answersInProgress = 0;
// An answer that has sent nothing for this long is taken to have ended, so a
// stream that never completes does not leave the buttons unavailable for good.
function answerIdleLimitMs() {
    return 120000;
}

function answerStarted() {
    answersInProgress += 1;
    setRowAnswering(true);
    let ended = false;
    let idleTimer = null;
    const end = () => {
        if (ended) return;
        ended = true;
        clearTimeout(idleTimer);
        answersInProgress = Math.max(0, answersInProgress - 1);
        if (answersInProgress === 0) setRowAnswering(false);
    };
    const touch = () => {
        if (ended) return;
        clearTimeout(idleTimer);
        idleTimer = setTimeout(end, answerIdleLimitMs());
    };
    touch();
    return { end, touch };
}

// The question typed in the composer, or, with nothing typed, the question of
// what the page asked about (Ask).
function sendMessage() {
    const typed = messageInput.value.trim();
    const context = pendingContext;
    const question = typed || (context && context.question) || '';
    if (!question) return undefined;
    // Refused here, before anything is cleared, so the question can be shortened.
    if (questionTooLong(context ? withContext(question, context) : question)) return undefined;
    if (context) setAskContext(null);
    messageInput.value = '';
    return askQuestion(question, context);
}

// The longest question sendChatMessage's Lambda (strands_chat_interface) accepts
// (CHAT_LIMITS.MAX_MESSAGE_CHARS in src/hooks/use-strands-chat-bridge.js, which
// use-strands-chat-bridge.limits.test.jsx holds equal to this copy).
const MAX_QUESTION_CHARS = 16000;
const QUESTION_TOO_LONG = `The question is longer than ${MAX_QUESTION_CHARS.toLocaleString('en-US')} characters; shorten it`;

// Whether a question is too long to send; if so, says so in the chat. A
// refused question is not added to the conversation, so it is never sent
// later as history either.
function questionTooLong(message) {
    if (message.length <= MAX_QUESTION_CHARS) return false;
    addMessage(QUESTION_TOO_LONG, 'error');
    return true;
}

async function askQuestion(question, context) {
    const message = context ? withContext(question, context) : question;
    if (questionTooLong(message)) return;
    // The files attached to the conversation, sent with every question of it.
    const attachments = liveAttachments().map(({ attachmentId, fileName }) => ({ attachmentId, fileName }));
    const fileNames = attachments.map((file) => file.fileName);
    if (attachments.length && !conversationUsedFiles) {
        conversationUsedFiles = true;
        saveConversation();
    }

    if (context) {
        addContextQuestion(question, context, message, fileNames);
    } else {
        addMessage(message, 'user', fileNames);
    }
    sendButton.disabled = true;
    const progress = answerStarted();

    try {
        const response = await callSendChatMessageAPI(message, callId, attachments);

        if (response?.data?.sendChatMessage) {
            const messageId = response.data.sendChatMessage.MessageId;

            // Create thinking container (replaces old loading message)
            createThinkingContainer(messageId);

            // Subscribe to token stream (thinking steps come through here too)
            subscribeToTokenStream(messageId, progress);

            // Fallback for non-streaming responses
            if (response.data.sendChatMessage.Response) {
                finalizeThinkingContainer(messageId);
                addMessage(response.data.sendChatMessage.Response, 'assistant');
                appendAnswerActions(messageId, response.data.sendChatMessage.Response, null);
                progress.end();
            }
        } else {
            addMessage('Unexpected response format', 'error');
            progress.end();
        }
    } catch (error) {
        addMessage(`Error: ${error.message}`, 'error');
        progress.end();
    }

    sendButton.disabled = false;
}

async function callSendChatMessageAPI(message, callId, attachments = []) {
    return new Promise((resolve, reject) => {
        const messageId = `strands-chat-${Date.now()}`;

        const messageHandler = (event) => {
            if (!isFromParent(event)) return;
            if (event.data?.type === 'STRANDS_CHAT_RESPONSE' && event.data.messageId === messageId) {
                window.removeEventListener('message', messageHandler);
                event.data.success ? resolve(event.data.result) : reject(new Error(event.data.error));
            }
        };

        window.addEventListener('message', messageHandler);

        if (window.parent && window.parent !== window) {
            const request = {
                type: 'STRANDS_CHAT_REQUEST',
                messageId,
                callId,
                message,
                conversationHistory: conversationHistory
            };
            if (attachments.length || conversationUsedFiles) {
                request.conversationId = currentConversationId();
            }
            if (attachments.length) {
                request.attachments = attachments;
            }
            window.parent.postMessage(request, PARENT_ORIGIN);

            setTimeout(() => {
                window.removeEventListener('message', messageHandler);
                reject(new Error('Request timeout'));
            }, 30000);
        } else {
            reject(new Error('No parent window available'));
        }
    });
}

// Assembles a streamed answer from its chunks. AppSync does not
// guarantee that a subscriber receives the chunks in the order they were
// published, so each is placed by its Sequence (the producer numbers an
// answer's chunks 0, 1, 2, ...) and a chunk received twice is kept once.
// A chunk without a Sequence is placed after every numbered one, in the
// order received. add() returns false for a chunk already held.
function createAnswerAssembler() {
    const numbered = new Map();
    const unnumbered = [];
    return {
        add(token) {
            const sequence = token.Sequence;
            if (Number.isInteger(sequence)) {
                if (numbered.has(sequence)) return false;
                numbered.set(sequence, token.Token);
            } else {
                unnumbered.push(token.Token);
            }
            return true;
        },
        text() {
            const ordered = [...numbered.keys()].sort((a, b) => a - b).map((key) => numbered.get(key));
            return ordered.concat(unnumbered).join('');
        },
    };
}

// `progress` (answerStarted) is told of each token and of the answer's end.
function subscribeToTokenStream(messageId, progress) {
    const streamingMessageDiv = document.createElement('div');
    streamingMessageDiv.className = 'message assistant';
    streamingMessageDiv.id = `streaming-message-${messageId}`;
    streamingMessageDiv.textContent = '';
    chatMessages.appendChild(streamingMessageDiv);
    scrollToEnd();

    // The answer's chunks, put back in the order they were published.
    const answer = createAnswerAssembler();
    let accumulatedText = '';

    window.parent.postMessage({
        type: 'STRANDS_SETUP_TOKEN_SUBSCRIPTION',
        callId,
        messageId
    }, PARENT_ORIGIN);

    const tokenHandler = (event) => {
        if (!isFromParent(event)) return;
        if (event.data?.type === 'STRANDS_TOKEN_MESSAGE') {
            const token = event.data.token;

            if (token.MessageId === messageId) {
                progress?.touch();
                // Check if this token contains a thinking step
                if (token.ThinkingStep) {
                    addThinkingStep(messageId, token.ThinkingStep);
                    noteWhiteboardChange(messageId, token.ThinkingStep);
                }

                if (token.IsComplete) {
                    finalizeThinkingContainer(messageId);

                    // The completion marker carries the whole answer as
                    // generated; it replaces the chunks received. A marker
                    // without it keeps the text assembled from the chunks.
                    if (token.Token) {
                        accumulatedText = token.Token;
                    }

                    // Final render with markdown
                    if (accumulatedText) {
                        const finalHtml = renderAssistantMarkdown(accumulatedText);
                        if (finalHtml !== null) {
                            streamingMessageDiv.innerHTML = finalHtml;
                            resolveKeyframes(streamingMessageDiv);
                        } else {
                            streamingMessageDiv.textContent = accumulatedText;
                        }
                    }

                    // Add completed response to conversation history
                    if (accumulatedText) {
                        conversationHistory.push({
                            role: 'assistant',
                            content: accumulatedText,
                            timestamp: new Date().toISOString()
                        });

                        // Keep only last N messages
                        if (conversationHistory.length > MAX_HISTORY_MESSAGES) {
                            conversationHistory.shift(); // Remove oldest
                        }
                    }

                    appendAnswerActions(messageId, accumulatedText, streamingMessageDiv);
                    if (accumulatedText) {
                        const boards = boardsByMessage.get(messageId);
                        remember({
                            role: 'assistant',
                            text: accumulatedText,
                            boards: boards ? [...boards.entries()] : undefined,
                        });
                    }
                    // The start of the answer, however long it is.
                    followAnswer(streamingMessageDiv);

                    window.removeEventListener('message', tokenHandler);
                    progress?.end();
                } else if (token.Token && !token.ThinkingStep) {
                    // Only accumulate if there's actual token text (not just thinking steps)
                    if (!answer.add(token)) return;
                    accumulatedText = answer.text();

                    // Render markdown incrementally during streaming
                    const partialHtml = renderAssistantMarkdown(accumulatedText);
                    if (partialHtml !== null) {
                        streamingMessageDiv.innerHTML = partialHtml;
                        // Frames already resolved keep their picture while the answer streams.
                        streamingMessageDiv.querySelectorAll('img[data-lma-keyframe]').forEach((img) => {
                            const link = freshLink(img.dataset.lmaKeyframe);
                            if (link) showKeyframe(img, link);
                        });
                    } else {
                        streamingMessageDiv.textContent = accumulatedText;
                    }

                    followAnswer(streamingMessageDiv);
                }
            }
        }
    };

    window.addEventListener('message', tokenHandler);
}

// Load button configuration from DynamoDB
async function loadButtonConfiguration() {
    try {
        const config = await fetchButtonConfiguration();
        if (config) {
            buttonConfig = config;
            renderSuggestionButtons(config);
        } else {
            // Fallback to default hardcoded buttons if config fetch fails
            renderDefaultButtons();
        }
    } catch (error) {
        console.error('Error loading button configuration:', error);
        renderDefaultButtons();
    }
}

async function fetchButtonConfiguration() {
    return new Promise((resolve, reject) => {
        const requestId = `button-config-${Date.now()}`;

        const configHandler = (event) => {
            if (!isFromParent(event)) return;
            if (event.data?.type === 'STRANDS_BUTTON_CONFIG_RESPONSE' && event.data.requestId === requestId) {
                window.removeEventListener('message', configHandler);
                event.data.success ? resolve(event.data.config) : reject(new Error(event.data.error));
            }
        };

        window.addEventListener('message', configHandler);

        if (window.parent && window.parent !== window) {
            window.parent.postMessage({
                type: 'STRANDS_BUTTON_CONFIG_REQUEST',
                requestId
            }, PARENT_ORIGIN);

            setTimeout(() => {
                window.removeEventListener('message', configHandler);
                reject(new Error('Button config request timeout'));
            }, 5000);
        } else {
            reject(new Error('No parent window available'));
        }
    });
}

// The row of buttons at the composer: the meeting playbook's quick actions
// first (STRANDS_QUICK_ACTIONS from the page), then the chat buttons from the
// configuration. It is one line: whatever does not fit the panel's width is
// listed, in the same order, in the More menu at the end of the row.
const suggestionsContainer = document.getElementById('suggestionsContainer');
const moreMenu = document.getElementById('moreMenu');
let chatButtons = [];
let playbookActions = { label: '', actions: [] };
let laidOutWidth = -1;

// An "N#LABEL" key is a button, ordered by N; a prompt that is empty or
// "NONE" hides it.
function chatButtonsFromConfig(config) {
    return Object.entries(config || {})
        // As above: a button is an "N#LABEL" key, so this renderer states
        // that for itself rather than trusting what it was handed.
        .filter(([key]) => /^\d+#/.test(key))
        .sort((a, b) => parseInt(a[0], 10) - parseInt(b[0], 10))
        .filter(([, prompt]) => typeof prompt === 'string' && prompt.trim() !== '' && prompt.toUpperCase() !== 'NONE')
        .map(([key, prompt]) => ({ label: key.replace(/^\d+#/, ''), prompt }));
}

// The quick actions the page sent: `{ label, prompt }` strings, at most 20.
function playbookActionsFrom(data) {
    const actions = (Array.isArray(data?.actions) ? data.actions : [])
        .filter((action) => typeof action?.label === 'string' && action.label.trim()
            && typeof action.prompt === 'string' && action.prompt.trim())
        .slice(0, 20)
        .map((action) => ({ label: action.label.slice(0, 100), prompt: action.prompt.slice(0, 4000) }));
    return { label: typeof data?.label === 'string' ? data.label.slice(0, 200) : '', actions };
}

// A button asks its own question only: what is typed in the composer, and
// anything attached with Ask, stay there for the user's own question.
function askButtonPrompt(prompt) {
    closeMoreMenu();
    if (answersInProgress > 0) return;
    askQuestion(prompt, null);
}

const ROW_ANSWERING_HINT = 'Available when the current answer has finished';

// A button of the row, or an item of its More menu, while an answer is coming:
// marked unavailable (aria-disabled, so it keeps its place for the keyboard)
// with the reason as its tooltip; and as it was once the answer has finished.
function markAnswering(button, answering) {
    if (button.dataset.title === undefined) button.dataset.title = button.title;
    if (answering) {
        button.setAttribute('aria-disabled', 'true');
        button.title = ROW_ANSWERING_HINT;
    } else {
        button.removeAttribute('aria-disabled');
        button.title = button.dataset.title;
    }
}

function setRowAnswering(answering) {
    [...suggestionsContainer.querySelectorAll('.suggestion-button'), ...moreMenu.querySelectorAll('.more-menu-item')]
        .forEach((button) => markAnswering(button, answering));
}

function rowButton(entry, quickAction) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = quickAction ? 'suggestion-button quick-action' : 'suggestion-button';
    button.setAttribute('data-prompt', entry.prompt);
    button.textContent = entry.label;
    button.title = quickAction && playbookActions.label ? `${playbookActions.label}: ${entry.prompt}` : entry.prompt;
    markAnswering(button, answersInProgress > 0);
    button.addEventListener('click', () => askButtonPrompt(entry.prompt));
    return button;
}

function renderButtonRow() {
    closeMoreMenu();
    suggestionsContainer.replaceChildren();
    const quick = playbookActions.actions.map((entry) => rowButton(entry, true));
    const chat = chatButtons.map((entry) => rowButton(entry, false));
    if (!quick.length && !chat.length) return;
    quick.forEach((button) => suggestionsContainer.appendChild(button));
    if (quick.length && chat.length) {
        // Between the playbook's quick actions and the chat buttons.
        const separator = document.createElement('span');
        separator.className = 'row-separator';
        separator.setAttribute('aria-hidden', 'true');
        suggestionsContainer.appendChild(separator);
    }
    chat.forEach((button) => suggestionsContainer.appendChild(button));
    const more = document.createElement('button');
    more.type = 'button';
    more.className = 'more-button';
    more.id = 'moreButton';
    more.textContent = 'More';
    more.setAttribute('aria-haspopup', 'menu');
    more.setAttribute('aria-expanded', 'false');
    more.setAttribute('aria-controls', 'moreMenu');
    more.hidden = true;
    more.addEventListener('click', () => (moreMenu.hidden ? openMoreMenu() : closeMoreMenu()));
    more.addEventListener('keydown', (event) => {
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            openMoreMenu(event.key === 'ArrowUp' ? 'last' : 'first');
        }
    });
    suggestionsContainer.appendChild(more);
    layoutButtonRow();
}

// Every button in the row while it fits; otherwise the More button and as
// many buttons from the start as fit beside it, so the playbook's quick
// actions are the last to move into the menu.
function layoutButtonRow() {
    const more = document.getElementById('moreButton');
    laidOutWidth = suggestionsContainer.clientWidth;
    if (!more) return;
    closeMoreMenu();
    const buttons = [...suggestionsContainer.querySelectorAll('.suggestion-button')];
    const separator = suggestionsContainer.querySelector('.row-separator');
    buttons.forEach((button) => { button.hidden = false; });
    if (separator) separator.hidden = false;
    more.hidden = true;
    const overflows = () => suggestionsContainer.scrollWidth > suggestionsContainer.clientWidth + 1;
    if (laidOutWidth > 0 && overflows()) {
        more.hidden = false;
        for (let i = buttons.length - 1; i >= 0 && overflows(); i -= 1) {
            buttons[i].hidden = true;
            // Without chat buttons shown, the separator goes too, and the room it took.
            if (separator && !buttons[i].classList.contains('quick-action')
                && buttons.every((b) => b.hidden || b.classList.contains('quick-action'))) {
                separator.hidden = true;
            }
        }
    }
    if (separator) {
        const firstChat = buttons.find((button) => !button.classList.contains('quick-action'));
        const quick = buttons.filter((button) => button.classList.contains('quick-action'));
        const lastQuick = quick[quick.length - 1];
        separator.hidden = !firstChat || firstChat.hidden || !lastQuick || lastQuick.hidden;
    }
}

function moreMenuItems() {
    return [...moreMenu.querySelectorAll('[role="menuitem"]')];
}

function openMoreMenu(focus = 'first') {
    const more = document.getElementById('moreButton');
    const hidden = [...suggestionsContainer.querySelectorAll('.suggestion-button')].filter((b) => b.hidden);
    if (!more || !hidden.length) return;
    moreMenu.replaceChildren();
    let group = null;
    hidden.forEach((button) => {
        const quickAction = button.classList.contains('quick-action');
        const groupName = quickAction ? 'quick' : 'chat';
        if (group !== groupName) {
            if (group !== null) {
                const rule = document.createElement('div');
                rule.className = 'more-menu-separator';
                rule.setAttribute('role', 'separator');
                moreMenu.appendChild(rule);
            }
            if (quickAction && playbookActions.label) {
                const heading = document.createElement('div');
                heading.className = 'more-menu-heading';
                heading.setAttribute('role', 'presentation');
                heading.textContent = playbookActions.label;
                moreMenu.appendChild(heading);
            }
            group = groupName;
        }
        const item = document.createElement('button');
        item.type = 'button';
        item.className = quickAction ? 'more-menu-item quick-action' : 'more-menu-item';
        item.setAttribute('role', 'menuitem');
        item.tabIndex = -1;
        item.textContent = button.textContent;
        item.title = button.dataset.title ?? button.title;
        markAnswering(item, answersInProgress > 0);
        const prompt = button.getAttribute('data-prompt');
        item.addEventListener('click', () => askButtonPrompt(prompt));
        moreMenu.appendChild(item);
    });
    // Just above the row, inside the frame.
    const container = moreMenu.parentElement;
    const offset = container.getBoundingClientRect().bottom - suggestionsContainer.getBoundingClientRect().top;
    moreMenu.style.bottom = `${Math.max(0, offset)}px`;
    moreMenu.hidden = false;
    more.setAttribute('aria-expanded', 'true');
    const items = moreMenuItems();
    (focus === 'last' ? items[items.length - 1] : items[0])?.focus();
}

function closeMoreMenu({ returnFocus = false } = {}) {
    if (moreMenu.hidden) return;
    moreMenu.hidden = true;
    moreMenu.replaceChildren();
    const more = document.getElementById('moreButton');
    if (more) {
        more.setAttribute('aria-expanded', 'false');
        if (returnFocus) more.focus();
    }
}

moreMenu.addEventListener('keydown', (event) => {
    const items = moreMenuItems();
    const at = items.indexOf(document.activeElement);
    if (event.key === 'Escape') {
        // The menu takes Escape for itself: the panel stays open.
        event.preventDefault();
        closeMoreMenu({ returnFocus: true });
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        const step = event.key === 'ArrowDown' ? 1 : -1;
        items[(at + step + items.length) % items.length]?.focus();
    } else if (event.key === 'Home' || event.key === 'End') {
        event.preventDefault();
        (event.key === 'Home' ? items[0] : items[items.length - 1])?.focus();
    } else if (event.key === 'Tab') {
        closeMoreMenu();
    }
});
// A click anywhere else closes the menu.
document.addEventListener('click', (event) => {
    if (moreMenu.hidden) return;
    if (moreMenu.contains(event.target) || event.target?.id === 'moreButton') return;
    closeMoreMenu();
});
// The panel's width changes (its edge dragged, the window resized): the row is laid out again.
if (typeof ResizeObserver === 'function') {
    new ResizeObserver(() => {
        if (suggestionsContainer.clientWidth !== laidOutWidth) layoutButtonRow();
    }).observe(suggestionsContainer);
}
window.addEventListener('resize', () => {
    // A change of height alone (the divider above the chat dragged) leaves the row, and an open menu, as they are.
    if (suggestionsContainer.clientWidth !== laidOutWidth) layoutButtonRow();
});

function renderSuggestionButtons(config) {
    chatButtons = chatButtonsFromConfig(config);
    renderButtonRow();
}

// No configuration could be read: no chat buttons, and the playbook's quick actions still.
function renderDefaultButtons() {
    chatButtons = [];
    renderButtonRow();
}

sendButton.addEventListener('click', sendMessage);
messageInput.addEventListener('keypress', (e) => {
    if (e.key === 'Enter') sendMessage();
});

// Last, so every declaration it reaches (PARENT_ORIGIN, isFromParent and
// the render helpers) is initialised before the request is posted.
loadButtonConfiguration();
