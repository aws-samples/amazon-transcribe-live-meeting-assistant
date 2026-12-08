/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting page header's Download menu: every file the meeting has, in
 * groups (downloadMenuItems in meeting-downloads.js), and beside the menu what
 * the last action came to -- a copy to the clipboard, or an archive being
 * prepared on the server ("Preparing download…") and then its link.
 *
 * Every file is fetched through a time-limited signed link, after the same
 * access check as the meeting: a recording's link comes from
 * getMeetingRecordingLinks, as the Details tab's Open file's does; a chat attachment is read
 * again through getChatAttachments for a fresh link, which saves the file
 * rather than showing it; an archive's link comes from getMeetingArchive.
 * An archive's link is taken off the page shortly before it lapses (an hour
 * after it was signed; ten minutes for the meeting export), and the page says
 * to choose the download again for a new link.
 *
 * Whiteboards (PDF), Meeting pack… and Summary › Email participants… build
 * their PDF files in the browser (meeting-pack.js, use-meeting-pack.js): the
 * first saves the Whiteboards PDF, the other two open MeetingPackModal. What
 * has been built is kept while the page is open, for either dialog.
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import PropTypes from 'prop-types';
import { Box, ButtonDropdown, Link, StatusIndicator } from '@cloudscape-design/components';

import { meetingRecordingLinks } from '../common/recording-links';
import { DONE_STATUS, IN_PROGRESS_STATUS } from '../common/get-recording-status';
import { parseSummaryState, summaryStatusText } from '../common/summary-state';
import { loadEveryKeyframe, openDeckTab, printDeck } from '../common/slide-deck';
import { meetingTitle } from '../common/meeting-header';
import { loadKeyframePage } from '../../hooks/use-chat-keyframe-links';
import { loadChatAttachments } from '../../hooks/use-chat-attachments';
import { prepareAndWaitForArchive } from '../../hooks/use-meeting-archive';
import { saveBlob } from '../common/download-func';
import MeetingPackModal from './MeetingPackModal';
import useMeetingPack from './use-meeting-pack';
import { PART_WHITEBOARDS, WHITEBOARDS_DELETED, defaultBuilders } from './meeting-pack';
import {
  downloadMenuItems,
  openSignedFile,
  parseMenuId,
  recordingSessions,
  runSummaryAction,
  runTranscriptDownload,
} from './meeting-downloads';

/** How long the outcome of a copy to the clipboard stays beside the menu. */
const COPIED_VISIBLE_MS = 4000;
/** How often the attachment list is read again while the meeting is going on. */
const ATTACHMENTS_REFRESH_MS = 60_000;
/**
 * How long an archive's link stays on the page: the server signs it for an
 * hour (the meeting export for ten minutes), less a minute's margin for the
 * time it took to reach the page. Kept in step by hand with LINK_SECONDS and
 * EXPORT_LINK_SECONDS in lambda_functions/meeting_archive/index.py.
 */
export const ARCHIVE_LINK_VISIBLE_MS = 59 * 60 * 1000;
export const EXPORT_LINK_VISIBLE_MS = 9 * 60 * 1000;

const ARCHIVE_LABELS = {
  EVERYTHING: 'Everything',
  KEY_FRAMES: 'Key frames',
  CHAT_ATTACHMENTS: 'Chat attachments',
  EXPORT: 'Meeting export',
};

const MeetingDownloadMenu = ({
  item,
  consent = null,
  speakers = [],
  callTranscriptPerCallId,
  keyframeCount = 0,
  chapters = [],
  loadAttachments = loadChatAttachments,
  prepareArchive = prepareAndWaitForArchive,
  sign = undefined,
  openFile = openSignedFile,
  printSlides = undefined,
  whiteboards = [],
  whiteboardsWritable = true,
  packBuilders = defaultBuilders,
  saveFile = saveBlob,
}) => {
  const { callId } = item;
  // The page's own reader of the meeting's recording links when it passes one.
  const signRecording = useMemo(() => sign || meetingRecordingLinks(callId).sign, [sign, callId]);

  // The meeting pack's PDF files, built in the browser and kept while the page is open.
  const participantNames = speakers.map((speaker) => speaker.label);
  const pack = useMeetingPack(
    {
      item,
      participants: participantNames,
      whiteboards,
      keyframeCount,
      chapters,
      loadFrames: loadKeyframePage,
    },
    { builders: packBuilders },
  );
  const [packDialog, setPackDialog] = useState(null);
  const currentCallId = useRef(callId);
  currentCallId.current = callId;
  const whiteboardsReason = !whiteboards.length && !whiteboardsWritable ? WHITEBOARDS_DELETED : null;

  // The stored attachments, for an entry each; read when the page opens, and
  // again every minute while the meeting is going on.
  const [attachments, setAttachments] = useState([]);
  const live = item.recordingStatusLabel === IN_PROGRESS_STATUS;
  useEffect(() => {
    let current = true;
    const read = () =>
      loadAttachments(callId)
        .then((found) => {
          if (current) setAttachments(found || []);
        })
        .catch(() => {
          if (current) setAttachments([]);
        });
    read();
    const timer = live ? setInterval(read, ATTACHMENTS_REFRESH_MS) : null;
    return () => {
      current = false;
      if (timer) clearInterval(timer);
    };
  }, [callId, live, loadAttachments]);

  const [notice, setNotice] = useState(null);
  useEffect(() => {
    if (!notice?.fades) return undefined;
    const timer = setTimeout(() => setNotice(null), COPIED_VISIBLE_MS);
    return () => clearTimeout(timer);
  }, [notice]);

  // The archive being prepared; a newer request, or leaving the meeting, stops the wait for an older one.
  const [archive, setArchive] = useState(null);
  const archiveRun = useRef(0);
  // Another meeting starts with nothing beside the menu: an archive, its link
  // or a notice belongs to the meeting it was asked for, and an archive still
  // being waited for stops being waited for.
  useEffect(() => {
    setArchive(null);
    setNotice(null);
    setPackDialog(null);
    return () => {
      archiveRun.current += 1;
    };
  }, [callId]);

  // A ready archive's link is replaced, before it lapses, by a note to choose the download again.
  useEffect(() => {
    if (archive?.Status !== 'READY' || !archive.DownloadUrl) return undefined;
    const shown = archive;
    const visibleMs = shown.contents === 'EXPORT' ? EXPORT_LINK_VISIBLE_MS : ARCHIVE_LINK_VISIBLE_MS;
    const shownAt = Date.now();
    const lapse = () =>
      setArchive((current) =>
        current === shown ? { label: shown.label, FileName: shown.FileName, Status: 'LAPSED' } : current,
      );
    const timer = setTimeout(lapse, visibleMs);
    // A timer can fire late after the computer sleeps or the tab is in the
    // background, so the time is read again when the page is shown.
    const onVisible = () => {
      if (document.visibilityState === 'visible' && Date.now() - shownAt >= visibleMs) lapse();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [archive]);

  const hasSummary = Boolean(item.callSummaryText);
  const canDownloadTranscript = item.recordingStatusLabel === DONE_STATUS && !item.transcriptDeletedAt;
  let transcriptReason;
  if (item.transcriptDeletedAt) transcriptReason = 'The transcript was deleted.';
  else if (!canDownloadTranscript) transcriptReason = 'Available once the meeting has ended.';
  const audioUrls = recordingSessions(item.recordingUrl, item.recordingUrls, item.recordingUrlSessions);
  const videoUrls = recordingSessions(item.videoRecordingUrl, item.videoRecordingUrls, item.videoRecordingUrlSessions);

  const items = downloadMenuItems({
    hasSummary,
    summaryReason: summaryStatusText(parseSummaryState(item.callSummaryState)) || 'This meeting has no summary yet.',
    canDownloadTranscript,
    transcriptReason,
    audioUrls,
    videoUrls,
    keyframeCount,
    attachments,
    whiteboardCount: whiteboards.length,
    whiteboardsReason,
  });

  const saveWhiteboardsPdf = async () => {
    setNotice({ type: 'loading', text: 'Preparing the whiteboards PDF…' });
    const askedFor = callId;
    const built = await pack.ensure(PART_WHITEBOARDS);
    // Another meeting opened meanwhile: this one's file is not saved on its page.
    if (currentCallId.current !== askedFor) return;
    if (built?.status === 'ready') {
      saveFile(built.blob, built.filename);
      setNotice({ type: 'success', text: `Saved ${built.filename}`, fades: true });
    } else {
      setNotice({ type: 'error', text: built?.message || 'The whiteboards PDF could not be prepared.' });
    }
  };

  const startArchive = async (contents) => {
    archiveRun.current += 1;
    const run = archiveRun.current;
    const label = ARCHIVE_LABELS[contents];
    setArchive({ label, contents, Status: 'PREPARING' });
    let result;
    try {
      result = await prepareArchive(callId, contents, {
        isCancelled: () => run !== archiveRun.current,
        onUpdate: (update) => {
          if (run === archiveRun.current) setArchive({ label, contents, ...update });
        },
      });
    } catch (error) {
      result = { Status: 'FAILED', Message: 'The archive could not be prepared.' };
    }
    if (result && run === archiveRun.current) setArchive({ label, contents, ...result });
  };

  const printTheSlides = async () => {
    if (printSlides) {
      await printSlides();
      return;
    }
    const tab = openDeckTab();
    if (!tab) {
      setNotice({ type: 'error', text: 'The browser blocked the new tab. Allow pop-ups for this site.' });
      return;
    }
    try {
      const frames = await loadEveryKeyframe(callId, loadKeyframePage);
      await printDeck(tab, { title: meetingTitle(callId), frames, chapters });
    } catch (error) {
      tab.close();
      setNotice({ type: 'error', text: 'The slides could not be prepared.' });
    }
  };

  const onItemClick = async ({ detail }) => {
    const [kind, rest] = parseMenuId(detail.id);
    if (kind === 'summary' && rest === 'email') {
      setPackDialog('email');
    } else if (kind === 'pack') {
      if (rest === 'whiteboards') await saveWhiteboardsPdf();
      else setPackDialog('pack');
    } else if (kind === 'summary' || kind === 'transcript') {
      const done =
        kind === 'summary'
          ? await runSummaryAction(rest, item, consent, { participants: speakers.map((speaker) => speaker.label) })
          : await runTranscriptDownload(rest, callTranscriptPerCallId, item, consent);
      if (rest === 'copy') {
        const what = kind === 'summary' ? 'Summary' : 'Transcript';
        setNotice(
          done
            ? { type: 'success', text: `${what} copied as Markdown`, fades: true }
            : { type: 'error', text: `${what} could not be copied`, fades: true },
        );
      }
    } else if (kind === 'recording') {
      const [type, index] = rest.split(':');
      const url = (type === 'video' ? videoUrls : audioUrls)[Number(index)]?.url;
      if (url && !(await openFile(() => signRecording(url)))) {
        setNotice({ type: 'error', text: 'The recording could not be opened.' });
      }
    } else if (kind === 'attachment') {
      const reached = await openFile(async () => {
        const [fresh] = await loadAttachments(callId, rest);
        return fresh?.DownloadUrl || null;
      });
      if (!reached) setNotice({ type: 'error', text: 'The attachment could not be downloaded.' });
    } else if (kind === 'slides') {
      await printTheSlides();
    } else if (kind === 'archive' && ARCHIVE_LABELS[rest]) {
      await startArchive(rest);
    }
  };

  return (
    <>
      {notice && (
        <Box nativeAttributes={{ role: 'status', 'aria-live': 'polite' }}>
          <StatusIndicator type={notice.type}>{notice.text}</StatusIndicator>
        </Box>
      )}
      {archive && (
        <Box nativeAttributes={{ role: 'status', 'aria-live': 'polite' }} data-testid="meeting-archive-status">
          {archive.Status === 'PREPARING' && (
            <StatusIndicator type="loading">Preparing download… ({archive.label})</StatusIndicator>
          )}
          {archive.Status === 'READY' && archive.DownloadUrl && (
            <StatusIndicator type="success">
              <Link
                href={archive.DownloadUrl}
                external
                externalIconAriaLabel={
                  archive.contents === 'EXPORT' ? '(link valid for ten minutes)' : '(link valid for an hour)'
                }
              >
                Download {archive.FileName || `${archive.label}.zip`}
              </Link>
            </StatusIndicator>
          )}
          {archive.Status === 'LAPSED' && (
            <StatusIndicator type="info">
              The link to {archive.FileName || `${archive.label}.zip`} has lapsed. Choose it from Download again for a
              new link.
            </StatusIndicator>
          )}
          {archive.Status === 'FAILED' && (
            <StatusIndicator type="error">{archive.Message || 'The archive could not be prepared.'}</StatusIndicator>
          )}
        </Box>
      )}
      <ButtonDropdown items={items} onItemClick={onItemClick} expandableGroups>
        Download
      </ButtonDropdown>
      {packDialog && (
        <MeetingPackModal
          mode={packDialog}
          visible
          onDismiss={() => setPackDialog(null)}
          item={item}
          pack={pack}
          participants={participantNames}
          whiteboardCount={whiteboards.length}
          whiteboardsDeleted={!whiteboardsWritable}
          keyframeCount={keyframeCount}
          save={saveFile}
        />
      )}
    </>
  );
};

MeetingDownloadMenu.propTypes = {
  // eslint-disable-next-line react/forbid-prop-types
  item: PropTypes.object.isRequired,
  // eslint-disable-next-line react/forbid-prop-types
  consent: PropTypes.object,
  speakers: PropTypes.arrayOf(PropTypes.shape({ key: PropTypes.string, label: PropTypes.string })),
  // eslint-disable-next-line react/forbid-prop-types
  callTranscriptPerCallId: PropTypes.object.isRequired,
  keyframeCount: PropTypes.number,
  // eslint-disable-next-line react/forbid-prop-types
  chapters: PropTypes.array,
  loadAttachments: PropTypes.func,
  prepareArchive: PropTypes.func,
  // Gives a playable link for a stored recording link; by default, through getMeetingRecordingLinks.
  sign: PropTypes.func,
  openFile: PropTypes.func,
  printSlides: PropTypes.func,
  // eslint-disable-next-line react/forbid-prop-types
  whiteboards: PropTypes.array,
  whiteboardsWritable: PropTypes.bool,
  // eslint-disable-next-line react/forbid-prop-types
  packBuilders: PropTypes.object,
  saveFile: PropTypes.func,
};

export default MeetingDownloadMenu;
