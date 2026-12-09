/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The summary shows a `keyframe:` picture as that meeting's frame, read through
 * the frame lookup -- every frame the summary names in one read -- and as its
 * alt text when the frame cannot be read. The rest of the summary is sanitized
 * as every other summary surface is, and the `keyframe:` scheme is accepted
 * only as an image source.
 */
import React from 'react';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';

import SummaryMarkdown, { attachmentIdOf, frameIdsIn } from './SummaryMarkdown';

const frame = (id) => ({
  FrameId: id,
  ImageSignedUrl: `https://signed.example/${id}.jpg`,
  ThumbnailSignedUrl: `https://signed.example/${id}_t.jpg`,
});

const SLIDES = '**[00:30] Budget**\n\n![Slide at 00:30](keyframe:0000030000-ab12cd)\n\nBob covered Q3.';
const THREE_SLIDES =
  '![Slide at 00:30](keyframe:0000030000-ab12cd)\n\n![Slide at 01:00](keyframe:0000060000-ab12cd)\n\n' +
  '![Slide at 01:30](keyframe:0000090000-ab12cd)\n\n![Slide at 00:30 again](keyframe:0000030000-ab12cd)';

// A titled image: SummaryImage shows it, and the summary's read does not find it.
const TITLED = '![Slide at 00:30](keyframe:0000030000-ab12cd "The budget slide")';

/** A batch loader answering the ids it is given, less those in `missing`. */
const framesLoader = (missing = []) =>
  vi.fn(async (_callId, ids) =>
    Object.fromEntries(ids.filter((id) => !missing.includes(id)).map((id) => [id, frame(id)])),
  );

describe('SummaryMarkdown', () => {
  it("shows a slide as the meeting's own frame, opening the full-size image", async () => {
    const loadFrames = framesLoader();
    const loadFrame = vi.fn();
    render(
      <SummaryMarkdown callId="m-1" loadFrames={loadFrames} loadFrame={loadFrame}>
        {SLIDES}
      </SummaryMarkdown>,
    );
    const img = await screen.findByRole('img', { name: 'Slide at 00:30' });
    expect(img.getAttribute('src')).toBe('https://signed.example/0000030000-ab12cd_t.jpg');
    expect(img.closest('a').getAttribute('href')).toBe('https://signed.example/0000030000-ab12cd.jpg');
    expect(img.closest('a').getAttribute('target')).toBe('_blank');
    expect(loadFrames).toHaveBeenCalledWith('m-1', ['0000030000-ab12cd']);
    expect(loadFrame).not.toHaveBeenCalled();
    expect(screen.getByText('Bob covered Q3.')).toBeTruthy();
  });

  it('reads every slide of the summary in one request, each frame once', async () => {
    const loadFrames = framesLoader();
    const loadFrame = vi.fn();
    render(
      <SummaryMarkdown callId="m-1" loadFrames={loadFrames} loadFrame={loadFrame}>
        {THREE_SLIDES}
      </SummaryMarkdown>,
    );
    expect(await screen.findAllByRole('img')).toHaveLength(4);
    expect(loadFrames).toHaveBeenCalledTimes(1);
    expect(loadFrames).toHaveBeenCalledWith('m-1', ['0000030000-ab12cd', '0000060000-ab12cd', '0000090000-ab12cd']);
    expect(loadFrame).not.toHaveBeenCalled();
  });

  it('finds the frames a summary refers to, each once, in order', () => {
    expect(frameIdsIn(THREE_SLIDES)).toEqual(['0000030000-ab12cd', '0000060000-ab12cd', '0000090000-ab12cd']);
    expect(frameIdsIn('no pictures here')).toEqual([]);
    expect(frameIdsIn(undefined)).toEqual([]);
  });

  it('reads only what is shown as a picture', () => {
    expect(frameIdsIn('[a link](keyframe:f-1) and keyframe:f-2 in text')).toEqual([]);
    expect(frameIdsIn('<img alt="x" src="keyframe:f-3"> ![y](keyframe:f-4)')).toEqual(['f-3', 'f-4']);
    // An id longer than a frame id is not cut down to one.
    expect(frameIdsIn(`![z](keyframe:${'a'.repeat(65)})`)).toEqual([]);
  });

  it('reads a picture by itself when it is in a form the summary read does not find', async () => {
    const loadFrames = framesLoader();
    const loadFrame = vi.fn(async (_callId, id) => frame(id));
    render(
      <SummaryMarkdown callId="m-1" loadFrames={loadFrames} loadFrame={loadFrame}>
        {TITLED}
      </SummaryMarkdown>,
    );
    const img = await screen.findByRole('img', { name: 'Slide at 00:30' });
    expect(img.getAttribute('src')).toBe('https://signed.example/0000030000-ab12cd_t.jpg');
    expect(loadFrame).toHaveBeenCalledWith('m-1', '0000030000-ab12cd');
    expect(loadFrames).not.toHaveBeenCalled();
  });

  it('keeps the slides it shows while a changed summary reads the frames it now names', async () => {
    let answerSecond;
    const loadFrames = vi
      .fn()
      .mockImplementationOnce(async (_callId, ids) => Object.fromEntries(ids.map((id) => [id, frame(id)])))
      .mockImplementationOnce(
        (_callId, ids) =>
          new Promise((resolve) => {
            answerSecond = () => resolve(Object.fromEntries(ids.map((id) => [id, frame(id)])));
          }),
      );
    const { rerender } = render(
      <SummaryMarkdown callId="m-1" loadFrames={loadFrames} loadFrame={vi.fn()}>
        {SLIDES}
      </SummaryMarkdown>,
    );
    await screen.findByRole('img', { name: 'Slide at 00:30' });
    rerender(
      <SummaryMarkdown callId="m-1" loadFrames={loadFrames} loadFrame={vi.fn()}>
        {THREE_SLIDES}
      </SummaryMarkdown>,
    );
    await waitFor(() => expect(loadFrames).toHaveBeenCalledTimes(2));
    // Still shown while the second read is outstanding.
    expect(screen.getByRole('img', { name: 'Slide at 00:30' })).toBeTruthy();
    answerSecond();
    expect(await screen.findByRole('img', { name: 'Slide at 01:30' })).toBeTruthy();
  });

  it('shows the alt text for a frame that cannot be read', async () => {
    const loadFrames = framesLoader(['0000030000-ab12cd']);
    const { container } = render(
      <SummaryMarkdown callId="m-1" loadFrames={loadFrames} loadFrame={vi.fn()}>
        {SLIDES}
      </SummaryMarkdown>,
    );
    await waitFor(() => expect(loadFrames).toHaveBeenCalled());
    expect(screen.getByText('Slide at 00:30')).toBeTruthy();
    expect(container.querySelector('img')).toBeNull();
  });

  it('shows the alt text for every slide when the read fails', async () => {
    const loadFrames = vi.fn(async () => {
      throw new Error('Unauthorized');
    });
    const { container } = render(
      <SummaryMarkdown callId="m-1" loadFrames={loadFrames} loadFrame={vi.fn()}>
        {THREE_SLIDES}
      </SummaryMarkdown>,
    );
    await waitFor(() => expect(loadFrames).toHaveBeenCalled());
    expect(screen.getByText('Slide at 01:00')).toBeTruthy();
    expect(container.querySelector('img')).toBeNull();
  });

  it('reads the frame again by itself once when its link stops working, then shows the alt text', async () => {
    const loadFrames = framesLoader();
    const loadFrame = vi.fn(async (_callId, id) => frame(id));
    const { container } = render(
      <SummaryMarkdown callId="m-1" loadFrames={loadFrames} loadFrame={loadFrame}>
        {SLIDES}
      </SummaryMarkdown>,
    );
    fireEvent.error(await screen.findByRole('img'));
    await waitFor(() => expect(loadFrame).toHaveBeenCalledTimes(1));
    expect(loadFrame).toHaveBeenCalledWith('m-1', '0000030000-ab12cd');
    fireEvent.error(await screen.findByRole('img'));
    await waitFor(() => expect(container.querySelector('img')).toBeNull());
    expect(screen.getByText('Slide at 00:30')).toBeTruthy();
    expect(loadFrames).toHaveBeenCalledTimes(1);
  });

  it('accepts the keyframe scheme only as an image source, and still sanitizes the rest', async () => {
    const loadFrame = vi.fn();
    const { container } = render(
      <SummaryMarkdown callId="m-1" loadFrame={loadFrame} loadFrames={framesLoader()}>
        {'[a link](keyframe:f1) ![bad](keyframe:not%20an%20id) <img src="x" onerror="alert(1)"> <script>x()</script>'}
      </SummaryMarkdown>,
    );
    const link = screen.getByText('a link');
    expect(link.getAttribute('href') || '').not.toContain('keyframe:');
    expect(container.querySelector('script')).toBeNull();
    expect(container.innerHTML).not.toContain('onerror');
    expect(loadFrame).not.toHaveBeenCalled();
  });

  it('shows every other image as its alt text, in any form, and fetches nothing', () => {
    const loadFrames = vi.fn();
    const { container } = render(
      <SummaryMarkdown callId="m-1" loadFrames={loadFrames}>
        {[
          '![chart](https://example.com/c.png)',
          '![relative](/images/c.png)',
          '![no scheme](//example.com/c.png)',
          '<img alt="raw" src="https://example.com/r.png">',
          '<picture><source srcset="https://example.com/s.png"><img alt="pictured" src="https://example.com/p.png"></picture>',
        ].join('\n\n')}
      </SummaryMarkdown>,
    );
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('source')).toBeNull();
    expect(container.innerHTML).not.toContain('example.com');
    ['chart', 'relative', 'no scheme', 'raw', 'pictured'].forEach((alt) => expect(screen.getByText(alt)).toBeTruthy());
    // A summary with no key frames reads none.
    expect(loadFrames).not.toHaveBeenCalled();
  });
});

describe('SummaryMarkdown shown as links or as text', () => {
  it('shows a slide as a link to the Screen share tab, reading no frame', () => {
    const loadFrames = framesLoader();
    const loadFrame = vi.fn();
    const onKeyframeSelect = vi.fn();
    render(
      <SummaryMarkdown
        callId="m-1"
        loadFrames={loadFrames}
        loadFrame={loadFrame}
        keyframes="link"
        onKeyframeSelect={onKeyframeSelect}
      >
        {SLIDES}
      </SummaryMarkdown>,
    );
    expect(screen.queryByRole('img')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /Slide at 00:30/ }));
    expect(onKeyframeSelect).toHaveBeenCalledWith('0000030000-ab12cd');
    expect(loadFrames).not.toHaveBeenCalled();
    expect(loadFrame).not.toHaveBeenCalled();
    expect(screen.getByText('Bob covered Q3.')).toBeTruthy();
  });

  it('shows a slide as its alt text when the meeting has no frames to open', () => {
    const loadFrames = framesLoader();
    render(
      <SummaryMarkdown callId="m-1" loadFrames={loadFrames} keyframes="text">
        {SLIDES}
      </SummaryMarkdown>,
    );
    expect(screen.queryByRole('img')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
    expect(screen.getByText('Slide at 00:30')).toBeTruthy();
    expect(loadFrames).not.toHaveBeenCalled();
  });
});

describe("the files the summary's chat section lists", () => {
  const FILES =
    '**Files shared**\n\n' +
    '- [00:20] Alice: [deck\\_v2.pdf](attachment:0000020000-aa): Q3 plan\n' +
    '- [00:40] Bob: [other](https://example.com/doc)';

  it('opens each file of this meeting from a download button, as its chip does', async () => {
    const openAttachment = vi.fn(async () => true);
    render(
      <SummaryMarkdown callId="m-1" loadFrames={framesLoader()} openAttachment={openAttachment}>
        {FILES}
      </SummaryMarkdown>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'deck_v2.pdf' }));
    await waitFor(() => expect(openAttachment).toHaveBeenCalledWith('m-1', '0000020000-aa'));
    expect(screen.getByText(/Q3 plan/)).toBeTruthy();
    // No address is made of the attachment link; an ordinary link stays a link.
    expect(document.querySelector('a[href^="attachment:"]')).toBeNull();
    expect(screen.getByRole('link', { name: 'other' }).getAttribute('href')).toBe('https://example.com/doc');
  });

  it('shows the file name alone without a meeting to open it from', () => {
    const openAttachment = vi.fn();
    render(<SummaryMarkdown openAttachment={openAttachment}>{FILES}</SummaryMarkdown>);
    expect(screen.queryByRole('button', { name: 'deck_v2.pdf' })).toBeNull();
    expect(screen.getByText('deck_v2.pdf')).toBeTruthy();
  });

  it('opens nothing for a link whose id is not an attachment id', () => {
    const openAttachment = vi.fn();
    const links = '[x](attachment:../../etc) and [y](attachment:javascript:alert(1))';
    render(
      <SummaryMarkdown callId="m-1" openAttachment={openAttachment}>
        {links}
      </SummaryMarkdown>,
    );
    expect(screen.queryByRole('button')).toBeNull();
    expect(document.querySelector('a[href^="attachment:"]')).toBeNull();
    expect(document.querySelector('a[href^="javascript:"]')).toBeNull();
  });

  it('reads attachment ids only from attachment links', () => {
    expect(attachmentIdOf('attachment:0000020000-aa')).toBe('0000020000-aa');
    expect(attachmentIdOf('attachment:../x')).toBeNull();
    expect(attachmentIdOf('https://example.com')).toBeNull();
    expect(attachmentIdOf(undefined)).toBeNull();
  });
});

describe('an ordinary link in a summary', () => {
  it('keeps the attributes the sanitizer keeps', () => {
    render(
      <SummaryMarkdown callId="m-1">
        {'<a href="https://example.com/x" title="The doc" aria-label="Open the doc">doc</a>'}
      </SummaryMarkdown>,
    );
    const link = screen.getByRole('link', { name: 'Open the doc' });
    expect(link.getAttribute('href')).toBe('https://example.com/x');
    expect(link.getAttribute('title')).toBe('The doc');
  });
});
