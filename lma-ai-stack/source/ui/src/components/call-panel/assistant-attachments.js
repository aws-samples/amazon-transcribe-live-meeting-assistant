/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The files a person may attach to their meeting assistant conversation: the
 * types and sizes the assistant reads chat attachments with (an image as an
 * image, every other type as a document), and how many and for how long. The
 * chat frame (public/js/strands-chat.js) is a plain script and keeps its own
 * copy, which assistant-attachments.test.js holds equal to this one; the
 * chat attachments resolver checks the same limits again before it signs an
 * upload. See docs/meeting-assistant.md.
 */

/** The stored type of each extension accepted, decided from the name alone. */
export const ATTACHMENT_TYPES = Object.freeze({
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
});

/** The largest image, in bytes (what the model accepts). */
export const MAX_IMAGE_BYTES = 3750000;
/** The largest document, in bytes. */
export const MAX_DOCUMENT_BYTES = 4500000;
/** Files attached to one conversation. */
export const MAX_ATTACHMENTS = 5;
/** How long after its upload a file can be used, in milliseconds. */
export const ATTACHMENT_LIFETIME_MS = 24 * 60 * 60 * 1000;
/** The longest file name sent with a question. */
export const MAX_FILE_NAME_CHARS = 200;

/** The stored type for a file name, or null when the type is not accepted. */
export const attachmentType = (fileName) => {
  const match = /\.([A-Za-z0-9]+)$/.exec(String(fileName || ''));
  return (match && ATTACHMENT_TYPES[match[1].toLowerCase()]) || null;
};

/**
 * Why a file cannot be attached, or null when it can.
 * @param {string} fileName the file's name
 * @param {number} size its size in bytes
 */
export const attachmentRefusal = (fileName, size) => {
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
};
