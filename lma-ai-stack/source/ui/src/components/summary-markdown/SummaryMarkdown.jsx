/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting summary as markdown, with its pictures of the shared screen.
 *
 * The screen share summary section (SCREEN SHARE SUMMARY, or SLIDES PRESENTED
 * in a summary written before it was renamed) refers to each key frame as
 * `![Slide at 12:30](keyframe:<FrameId>)`; nothing here depends on the section's
 * title, so a picture in any section, or a summary of either age, is shown the
 * same way. That reference is not a link anyone
 * can fetch: it is resolved here, for this meeting only, through
 * getVideoKeyframes -- the same access check as the meeting page's strip -- and
 * shown as the frame's thumbnail, which opens the full-size image. Every frame
 * the summary names is read in one request (`loadFrames`), not one request per
 * slide; a frame whose link has lapsed is read again by itself (`loadFrame`).
 * A frame that cannot be read (expired with the meeting's retention, or never
 * stored) shows as its alt text. See docs/meeting-video.md.
 *
 * The pictures can be asked for differently (`keyframes`): as a link that
 * opens the frame on the meeting page's Screen share tab ('link'), or as their
 * alt text alone ('text'). Neither reads any frame. The meeting page's Summary
 * tab shows them as pictures, in sections that are read only once opened, and
 * with `onKeyframeSelect` a click on one shows it on the Screen share tab.
 *
 * The chat section lists the files shared in the chat as
 * `[<file name>](attachment:<AttachmentId>)`, a link no browser can follow
 * either: it is shown as a download button that reads that attachment of this
 * meeting through getChatAttachments, for a fresh signed link, and follows it,
 * as the attachment's chip under its chat line does (use-chat-attachments.js).
 * Without a meeting it is the file name alone.
 *
 * Everything else renders as every other summary surface does, through the
 * shared rehype chain, with one difference: the only picture a summary shows is
 * a `keyframe:` one. Any other image, in any section, is shown as its alt text,
 * so a summary never makes the browser fetch from an address its text names.
 */
import React, { createContext, useContext, useEffect, useMemo, useState } from 'react';
import PropTypes from 'prop-types';
import ReactMarkdown, { defaultUrlTransform } from 'react-markdown';
import rehypeRaw from 'rehype-raw';
import rehypeSanitize, { defaultSchema } from 'rehype-sanitize';
import { ConsoleLogger } from 'aws-amplify/utils';
import { Button } from '@cloudscape-design/components';

import { FRAME_ID, loadKeyframe, loadKeyframes } from '../../hooks/use-chat-keyframe-links';
import { ATTACHMENT_ID, openChatAttachment } from '../../hooks/use-chat-attachments';
import './SummaryMarkdown.css';

const logger = new ConsoleLogger('SummaryMarkdown');

const KEYFRAME_SCHEME = 'keyframe:';
const ATTACHMENT_SCHEME = 'attachment:';

/** The AttachmentId an `attachment:` link names, or null. */
export const attachmentIdOf = (href) => {
  if (typeof href !== 'string' || !href.startsWith(ATTACHMENT_SCHEME)) return null;
  const id = href.slice(ATTACHMENT_SCHEME.length);
  return ATTACHMENT_ID.test(id) ? id : null;
};

// A picture whose source is a frame, in the two forms the summary prompt and
// the shared chain produce: markdown image syntax and an <img> tag. A picture in
// any other form SummaryImage renders is not found here, and reads its own frame.
const FRAME_REFERENCE =
  /!\[[^\]]*\]\(keyframe:([A-Za-z0-9_-]{1,64})\)|<img\b[^>]*\bsrc=["']keyframe:([A-Za-z0-9_-]{1,64})["']/g;

/** The frame ids a summary's pictures refer to, each once, in the order they first appear. */
export const frameIdsIn = (markdown) =>
  typeof markdown === 'string'
    ? [...new Set([...markdown.matchAll(FRAME_REFERENCE)].map((match) => match[1] || match[2]))]
    : [];

/**
 * The summary's read of its frames: `requested`, the ids it asks for, and
 * `frames`, what it has read, by id. A picture whose id was not requested reads
 * its own frame. Absent when a KeyframeImage is used on its own, which then
 * reads its own frame too.
 */
const SummaryFrames = createContext(null);

/**
 * The shared chain's schema, with `keyframe:` as the only image source. A
 * source with no scheme at all passes a protocol check, so SummaryImage and
 * summaryUrlTransform refuse it as well; <picture> and <source> are left out
 * because a srcset is not checked for a protocol. A link may also name an
 * attachment of the meeting (`attachment:`), which SummaryLink shows as a
 * button and never as an address.
 */
export const summarySchema = {
  ...defaultSchema,
  tagNames: (defaultSchema.tagNames || []).filter((name) => name !== 'picture' && name !== 'source'),
  protocols: {
    ...defaultSchema.protocols,
    href: [...(defaultSchema.protocols?.href || []), 'attachment'],
    src: ['keyframe'],
  },
};

export const summaryRehypePlugins = [rehypeRaw, [rehypeSanitize, summarySchema]];

/**
 * Keeps a `keyframe:` image source as it is and drops every other one, keeps
 * an `attachment:` link that names an attachment id, and treats other URLs as
 * react-markdown does.
 */
export const summaryUrlTransform = (url, key, node) => {
  if (key === 'src' && node?.tagName === 'img') {
    const isFrame = typeof url === 'string' && url.startsWith(KEYFRAME_SCHEME);
    return isFrame && FRAME_ID.test(url.slice(KEYFRAME_SCHEME.length)) ? url : '';
  }
  if (key === 'href' && attachmentIdOf(url)) return url;
  return defaultUrlTransform(url);
};

const hasLink = (frame) => Boolean(frame?.ThumbnailSignedUrl || frame?.ImageSignedUrl);

export const KeyframeImage = ({ callId, frameId, alt = '', loadFrame = loadKeyframe, onSelect = undefined }) => {
  const batch = useContext(SummaryFrames);
  const inBatch = Boolean(batch?.requested.has(frameId));
  // A frame read by itself: on its own, or again after its link stopped working.
  const [ownFrame, setOwnFrame] = useState(null);
  const [failed, setFailed] = useState(false);
  // One fresh read when the shown link stops working (a signed link lasts an hour).
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    // Inside a summary, the first read of a frame it asked for is the summary's,
    // of every frame at once.
    if (inBatch && attempt === 0) return undefined;
    let current = true;
    setFailed(false);
    loadFrame(callId, frameId)
      .then((loaded) => {
        if (!current) return;
        if (hasLink(loaded)) setOwnFrame(loaded);
        else setFailed(true);
      })
      .catch((error) => {
        logger.debug('could not read a key frame for the summary', error);
        if (current) setFailed(true);
      });
    return () => {
      current = false;
    };
  }, [inBatch, callId, frameId, attempt, loadFrame]);

  const batchFrame = inBatch && attempt === 0 ? batch.frames[frameId] : undefined;
  const frame = ownFrame || (hasLink(batchFrame) ? batchFrame : null);
  if (failed || !frame) {
    return (
      <span className="summary-keyframe-text" data-keyframe-id={frameId}>
        {alt || 'Shared screen'}
      </span>
    );
  }
  return (
    <a
      className="summary-keyframe"
      href={frame.ImageSignedUrl || frame.ThumbnailSignedUrl}
      target="_blank"
      rel="noopener noreferrer"
      title={onSelect ? 'Show on the Screen share tab' : 'Open full size'}
      onClick={(event) => {
        // A plain click shows the frame on the page; a modified one (a new
        // tab, a new window) still opens the full-size image.
        if (!onSelect || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        onSelect(frameId);
      }}
    >
      <img
        src={frame.ThumbnailSignedUrl || frame.ImageSignedUrl}
        alt={alt || 'Shared screen'}
        loading="lazy"
        onError={() => {
          if (attempt === 0) setAttempt(1);
          else setFailed(true);
        }}
      />
    </a>
  );
};

KeyframeImage.propTypes = {
  callId: PropTypes.string.isRequired,
  frameId: PropTypes.string.isRequired,
  alt: PropTypes.string,
  loadFrame: PropTypes.func,
  // Called with the FrameId on a plain click, instead of opening the full-size image.
  onSelect: PropTypes.func,
};

/**
 * react-markdown's components for one meeting. Built once per meeting (see the
 * useMemo below), so a re-render keeps each picture's component; the frames
 * themselves are held by the summary's read (SummaryFrames), and a re-read after
 * a lapsed link by the picture.
 */
const componentsFor = (callId, loadFrame, keyframes, onKeyframeSelect, openAttachment) => {
  // react-markdown's own props: its hast `node`, which is not a DOM attribute, and
  // the element's attributes.
  /* eslint-disable react/prop-types */
  // eslint-disable-next-line no-unused-vars
  const SummaryImage = ({ node, src, alt }) => {
    if (typeof src === 'string' && src.startsWith(KEYFRAME_SCHEME)) {
      const frameId = src.slice(KEYFRAME_SCHEME.length);
      if (!callId || !FRAME_ID.test(frameId) || keyframes === 'text') {
        return <span className="summary-keyframe-text">{alt}</span>;
      }
      if (keyframes === 'link') {
        return (
          <span className="summary-keyframe-link" data-keyframe-id={frameId}>
            <Button
              variant="inline-link"
              iconName="file-open"
              ariaLabel={`${alt || 'Shared screen'}: show it on the Screen share tab`}
              onClick={() => onKeyframeSelect?.(frameId)}
            >
              {alt || 'Shared screen'}
            </Button>
          </span>
        );
      }
      return (
        <KeyframeImage callId={callId} frameId={frameId} alt={alt} loadFrame={loadFrame} onSelect={onKeyframeSelect} />
      );
    }
    // Not a frame of this meeting: never fetched, whatever its address.
    return alt ? <span>{alt}</span> : null;
  };
  // A file the chat section lists opens as its chip does; any other link is
  // the <a> react-markdown would render, with every attribute the schema kept.
  // eslint-disable-next-line no-unused-vars
  const SummaryLink = ({ node, href, children, ...attributes }) => {
    const attachmentId = attachmentIdOf(href);
    if (attachmentId === null) {
      return (
        // eslint-disable-next-line react/jsx-props-no-spreading
        <a href={href} {...attributes}>
          {children}
        </a>
      );
    }
    if (!callId) return <span className="summary-attachment-text">{children}</span>;
    return (
      <span className="summary-attachment-link" data-attachment-id={attachmentId}>
        <Button
          variant="inline-link"
          iconName="download"
          onClick={() =>
            Promise.resolve(openAttachment(callId, attachmentId)).catch((error) =>
              logger.error('could not open the chat attachment', error),
            )
          }
        >
          {children}
        </Button>
      </span>
    );
  };
  /* eslint-enable react/prop-types */
  return { img: SummaryImage, a: SummaryLink };
};

const SummaryMarkdown = ({
  callId = '',
  children = '',
  loadFrame = loadKeyframe,
  loadFrames = loadKeyframes,
  keyframes = 'image',
  onKeyframeSelect = undefined,
  openAttachment = openChatAttachment,
}) => {
  const components = useMemo(
    () => componentsFor(callId, loadFrame, keyframes, onKeyframeSelect, openAttachment),
    [callId, loadFrame, keyframes, onKeyframeSelect, openAttachment],
  );
  // Only pictures are read; a link or a caption needs no frame.
  const frameIds = useMemo(
    () => (keyframes === 'image' ? frameIdsIn(children).filter((id) => FRAME_ID.test(id)) : []),
    [children, keyframes],
  );
  const frameKey = frameIds.join(' ');
  const [frames, setFrames] = useState({});

  // Another meeting's frames are never shown for this one.
  useEffect(() => {
    setFrames({});
  }, [callId]);

  // A changed summary (regenerated or edited) keeps showing the frames already
  // read while the ones it now names are read, and the answer is added to them.
  useEffect(() => {
    let current = true;
    if (!callId || frameIds.length === 0) return undefined;
    loadFrames(callId, frameIds)
      .then((loaded) => {
        if (current) setFrames((previous) => ({ ...previous, ...(loaded || {}) }));
      })
      .catch((error) => {
        logger.debug('could not read the key frames for the summary', error);
      });
    return () => {
      current = false;
    };
    // frameKey stands for frameIds, so a re-render of the same summary reads nothing again.
  }, [callId, frameKey, loadFrames]);

  const batch = useMemo(() => ({ requested: new Set(frameIds), frames }), [frameKey, frames]);

  return (
    <SummaryFrames.Provider value={batch}>
      <ReactMarkdown rehypePlugins={summaryRehypePlugins} urlTransform={summaryUrlTransform} components={components}>
        {children}
      </ReactMarkdown>
    </SummaryFrames.Provider>
  );
};

SummaryMarkdown.propTypes = {
  callId: PropTypes.string,
  children: PropTypes.string,
  loadFrame: PropTypes.func,
  loadFrames: PropTypes.func,
  // How a key frame is shown: as the picture, as a link to the Screen share tab, or as its alt text.
  keyframes: PropTypes.oneOf(['image', 'link', 'text']),
  // Called with the FrameId when a 'link' is followed, or a picture clicked.
  onKeyframeSelect: PropTypes.func,
  // Opens a file the chat section lists: (callId, attachmentId).
  openAttachment: PropTypes.func,
};

export default SummaryMarkdown;
