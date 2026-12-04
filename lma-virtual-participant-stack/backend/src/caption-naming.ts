/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Naming a voice label from the meeting platform's own live captions.
 *
 * Google Meet and Microsoft Teams put a speaker's name on every caption line,
 * and they know it from which participant's audio the line came from, not from
 * a speaking indicator that lags and flickers. So a caption line whose words
 * match a final transcript row is evidence of who spoke that row, and through
 * the row, of who its engine voice label (`spk_N`) is.
 *
 * Each final row with a voice label is kept for a while and compared with the
 * caption lines shown around it (CaptionLog): the two texts are normalised and
 * compared by their word pairs, and a caption line within `windowSeconds` of the
 * row on the transcription audio clock that shares enough of them is the row's
 * match. Each row matches at most one line; a line long enough to cover several
 * rows (Google Meet keeps one block per speaker turn) can match each of them.
 * Every match is one vote, for the line's speaker, on the row's label.
 *
 * A label is named from the captions once at least `minMatches` of its rows
 * have matched a line and at least `agreeShare` of those matches name one
 * person. That is checked again after every new match, so a label that turns
 * out to carry two voices -- the engine giving two people one label -- loses its
 * caption name as soon as the second person's lines bring the share down, and
 * its rows go back to the naming in speaker-fusion.ts. Nothing is renamed
 * wholesale: rows already written keep their names, and the label's later rows
 * follow whatever the evidence says when each is written.
 *
 * Three things are never overridden:
 *  - a label that is not an engine voice id (an enrolled person's name);
 *  - a stored speaker somebody named on the meeting page (SpeakerIdentities):
 *    the label keeps being written under that speaker, so the person's name
 *    goes on applying to its new rows;
 *  - a row already written: a re-sent final gets the name it was given first.
 *
 * Caption text is evidence only. It is never written into the transcript, never
 * logged, and kept in memory only for as long as it can still be matched.
 */
import type { Attribution, FusionSource } from './speaker-fusion.js';
import { createLogger } from './logger.js';

const log = createLogger('caption-naming');

// ─── The setting ─────────────────────────────────────────────────────────────

/** The environment variable stack-settings.ts sets from `virtual_participant.captionSpeakerNames`. */
export const CAPTION_SPEAKER_NAMES_VARIABLE = 'CAPTION_SPEAKER_NAMES';
/** The shipped default, used when the configuration cannot be read. */
export const CAPTION_SPEAKER_NAMES_DEFAULT = true;

/** Whether the Virtual Participant reads the platform's captions to name voices. */
export function captionSpeakerNamesSetting(env: Record<string, string | undefined> = process.env): boolean {
    const raw = (env[CAPTION_SPEAKER_NAMES_VARIABLE] ?? '').trim().toLowerCase();
    if (raw === 'true') return true;
    if (raw === 'false') return false;
    return CAPTION_SPEAKER_NAMES_DEFAULT;
}

// ─── How a row was named ─────────────────────────────────────────────────────

/** speaker-fusion.ts's sources, plus the captions. */
export type NamingSource = FusionSource | 'caption';

/** A row's speaker, as speaker-fusion.ts gives it, from any source. */
export type RowAttribution = Omit<Attribution, 'source'> & { source: NamingSource };

// ─── Thresholds ──────────────────────────────────────────────────────────────

export type CaptionThresholds = {
    /** Seconds between a row's span and a caption line's span for the two to be compared. */
    windowSeconds: number;
    /** Matched rows a label needs before the captions name it. */
    minMatches: number;
    /** Share of a label's matched rows that must name one person. */
    agreeShare: number;
    /** Words both texts need before they are compared; shorter ones match too easily. */
    minWords: number;
    /** Share of the shorter text's word pairs the other must contain. */
    matchScore: number;
    /** Seconds a caption line, or an unmatched row, is kept after it was last seen. */
    keepSeconds: number;
};

/**
 * `minMatches` and `agreeShare` are the owner's requirement for this feature.
 * The rest are chosen so that a match is specific: three or more word pairs in
 * common, most of the shorter text, and within the window a caption line can
 * trail its speech by (captions are shown within a second or two of the audio;
 * a Transcribe final can arrive up to about thirty seconds after its first word).
 * None of these has been measured in a live meeting.
 */
export const DEFAULT_CAPTION_THRESHOLDS: CaptionThresholds = {
    windowSeconds: 20,
    minMatches: 2,
    agreeShare: 0.75,
    minWords: 4,
    matchScore: 0.6,
    keepSeconds: 90,
};

// ─── Text comparison ─────────────────────────────────────────────────────────

/** A text's words, lower-cased, without accents or punctuation. */
export function captionWords(text: string | null | undefined): string[] {
    return (text ?? '')
        .normalize('NFKD')
        .replace(/\p{M}+/gu, '')
        .toLowerCase()
        .replace(/['’]/g, '')
        .split(/[^\p{L}\p{N}]+/u)
        .filter((word) => word.length > 0);
}

const pairsOf = (words: readonly string[]): Map<string, number> => {
    const pairs = new Map<string, number>();
    for (let i = 0; i + 1 < words.length; i += 1) {
        const pair = `${words[i]} ${words[i + 1]}`;
        pairs.set(pair, (pairs.get(pair) ?? 0) + 1);
    }
    return pairs;
};

/**
 * How much of the shorter text the longer one contains, from 0 to 1, counted in
 * word pairs. 0 when either has fewer than `minWords` words.
 *
 * Containment rather than overlap, because the two sides are cut differently: a
 * Google Meet caption block holds a whole turn while a transcript row is part of
 * one, and a Teams caption line is one utterance while an Amazon Transcribe row
 * can hold several. Pairs rather than single words, so that two people using the
 * same common words do not match.
 */
export function textMatchScore(
    a: readonly string[],
    b: readonly string[],
    minWords = DEFAULT_CAPTION_THRESHOLDS.minWords,
): number {
    if (a.length < minWords || b.length < minWords) return 0;
    const [shorter, longer] = a.length <= b.length ? [a, b] : [b, a];
    const want = pairsOf(shorter);
    const have = pairsOf(longer);
    let total = 0;
    let shared = 0;
    for (const [pair, count] of want) {
        total += count;
        shared += Math.min(count, have.get(pair) ?? 0);
    }
    return total === 0 ? 0 : shared / total;
}

// ─── Caption lines ───────────────────────────────────────────────────────────

/** A caption line, on the transcription audio clock. */
export type CaptionLogLine = {
    /** The reader's key for the line; an update to a line keeps its key. */
    key: string;
    speaker: string;
    words: string[];
    /** When the line was first shown, and when its text last changed. */
    firstSec: number;
    lastSec: number;
};

/**
 * The caption lines of the last `keepSeconds`, for matching. A line's text grows
 * while its speaker talks, so a line is updated in place under its key.
 */
export class CaptionLog {
    private readonly lines = new Map<string, CaptionLogLine>();

    constructor(private readonly keepSeconds = DEFAULT_CAPTION_THRESHOLDS.keepSeconds) {}

    /** A caption line was shown, or its text changed, at `atSec`. */
    note(key: string, speaker: string, text: string, atSec: number): void {
        const name = speaker.trim();
        if (!key || !name || !Number.isFinite(atSec)) return;
        const words = captionWords(text);
        const line = this.lines.get(key);
        if (line === undefined) {
            this.lines.set(key, { key, speaker: name, words, firstSec: atSec, lastSec: atSec });
        } else {
            line.speaker = name;
            line.words = words;
            line.lastSec = Math.max(line.lastSec, atSec);
        }
        this.prune(atSec);
    }

    /** The lines whose span is within `windowSeconds` of a span. */
    near(startSec: number, endSec: number, windowSeconds: number): CaptionLogLine[] {
        this.prune(endSec);
        const found: CaptionLogLine[] = [];
        for (const line of this.lines.values()) {
            if (line.firstSec <= endSec + windowSeconds && line.lastSec >= startSec - windowSeconds) {
                found.push(line);
            }
        }
        return found;
    }

    get size(): number {
        return this.lines.size;
    }

    /** Forgets every line: when the meeting stops accepting captions (paused, ended). */
    clear(): void {
        this.lines.clear();
    }

    /** Forgets the lines last seen more than `keepSeconds` before `nowSec`. */
    prune(nowSec: number): void {
        if (!Number.isFinite(nowSec)) return;
        for (const [key, line] of this.lines) {
            if (line.lastSec < nowSec - this.keepSeconds) this.lines.delete(key);
        }
    }
}

/** The meeting's caption lines; a Virtual Participant serves one meeting per process. */
export const meetingCaptions = new CaptionLog();

// ─── Names somebody set on the meeting page ─────────────────────────────────

/** The channel names the meeting page keys a remote speaker under (current, then older ones). */
const REMOTE_KEY_PREFIXES = ['REMOTE#', 'CALLER#', 'CUSTOMER#'];

/**
 * The stored speakers on the remote channel that somebody has settled on the
 * meeting page, from the meeting record's SpeakerIdentities JSON: named (other
 * than an unconfirmed suggestion), locked, or merged into another voice. See
 * lma-ai-stack/source/ui/src/components/common/speaker-identities.js for the
 * shape. Anything unreadable settles nothing.
 */
export function settledStoredSpeakers(raw: string | null | undefined): Set<string> {
    const settled = new Set<string>();
    if (!raw) return settled;
    let map: any;
    try {
        map = JSON.parse(raw);
    } catch {
        return settled;
    }
    if (!map || typeof map !== 'object') return settled;
    const add = (key: unknown): void => {
        if (typeof key !== 'string') return;
        const prefix = REMOTE_KEY_PREFIXES.find((p) => key.startsWith(p));
        if (!prefix) return;
        const speaker = key.slice(prefix.length).trim();
        if (speaker) settled.add(speaker);
    };
    const identities = map.identities && typeof map.identities === 'object' ? map.identities : {};
    for (const [key, entry] of Object.entries<any>(identities)) {
        if (!entry || typeof entry !== 'object') continue;
        const named = typeof entry.name === 'string' && entry.name.trim() !== '' && entry.status !== 'proposed';
        if (named || entry.locked === true) add(key);
    }
    const merges = map.merges && typeof map.merges === 'object' ? map.merges : {};
    for (const [key, target] of Object.entries<any>(merges)) {
        if (typeof target === 'string' && target) add(key);
    }
    return settled;
}

let settledSpeakers = new Set<string>();

/** The meeting record's SpeakerIdentities, as last read (caption-runtime.ts refreshes it). */
export function noteSpeakerIdentities(raw: string | null | undefined): void {
    settledSpeakers = settledStoredSpeakers(raw);
}

/** Whether somebody settled this stored speaker on the meeting page. */
export function isSettledSpeaker(storedSpeaker: string): boolean {
    return settledSpeakers.has(storedSpeaker.trim());
}

// ─── Matching caption names to the roster ────────────────────────────────────

/** What a platform appends to a name in one place and not another. */
const NAME_DECORATION = /\s*\((?:guest|external|unverified|you|host|co-host|presenter|organizer|organiser)\)\s*$/i;

const foldName = (name: string): string =>
    name
        .normalize('NFKD')
        .replace(/\p{M}+/gu, '')
        .replace(NAME_DECORATION, '')
        .replace(/\s+/g, ' ')
        .trim()
        .toLowerCase();

/**
 * The roster's spelling of a caption's speaker name, so a voice named from the
 * captions reads exactly as the rows the page named do. A caption name the
 * roster has not shown is kept as the captions give it.
 */
export function alignCaptionName(captionName: string, rosterNames: Iterable<string>): string {
    const name = captionName.replace(/\s+/g, ' ').trim();
    const folded = foldName(name);
    let match: string | undefined;
    for (const roster of rosterNames) {
        if (roster === name) return roster;
        if (match === undefined && foldName(roster) === folded) match = roster;
    }
    return match ?? name;
}

// ─── Naming labels ───────────────────────────────────────────────────────────

const BARE_VOICE_INDEX = /^\d+$/;
const VOICE_ID = /^spk_\d+$/;
const VOICE_SUFFIX = /\s*\(spk_\d+\)$/;

const normaliseLabel = (raw: string | null | undefined): string | undefined => {
    const trimmed = (raw ?? '').trim();
    if (trimmed.length === 0) return undefined;
    return BARE_VOICE_INDEX.test(trimmed) ? `spk_${trimmed}` : trimmed;
};

/** A final row with a voice label, as evidence. */
export type CaptionRow = {
    label: string | null | undefined;
    text: string;
    startSec: number;
    endSec: number;
    /** A final's id, so a re-sent final is named as before and counted once. */
    rowId?: string;
};

type PendingRow = { label: string; words: string[]; startSec: number; endSec: number };

type LabelTally = {
    votes: Map<string, number>;
    matches: number;
    /** The name the captions give the label now, if the evidence holds. */
    named: string | undefined;
};

/** What the evidence for a label is, for the log and the tests. */
export type LabelEvidence = { matches: number; leader: string | undefined; agreeing: number; named: string | undefined };

const ROWS_REMEMBERED = 512;

/**
 * One engine session's caption evidence. Labels are renumbered by every engine
 * session, so the caller starts a new instance with each new SpeakerFusion.
 */
export class CaptionNaming {
    private readonly pending: PendingRow[] = [];
    private readonly tallies = new Map<string, LabelTally>();
    /** The speaker each label was last written under from the captions. */
    private readonly written = new Map<string, string>();
    private readonly named = new Map<string, RowAttribution>();

    constructor(
        private readonly captions: CaptionLog = meetingCaptions,
        private readonly settled: (storedSpeaker: string) => boolean = isSettledSpeaker,
        private readonly thresholds: CaptionThresholds = DEFAULT_CAPTION_THRESHOLDS,
    ) {}

    /** A final row: kept as evidence, matched against the captions, then named. */
    nameFinal(row: CaptionRow, fused: RowAttribution): RowAttribution {
        const label = normaliseLabel(row.label);
        if (label === undefined || !VOICE_ID.test(label)) return fused;
        if (row.rowId !== undefined) {
            const earlier = this.named.get(row.rowId);
            if (earlier !== undefined) return earlier;
        }
        const words = captionWords(row.text);
        if (words.length >= this.thresholds.minWords && Number.isFinite(row.startSec) && Number.isFinite(row.endSec)) {
            this.pending.push({ label, words, startSec: row.startSec, endSec: Math.max(row.endSec, row.startSec) });
        }
        this.match(row.endSec);
        const attribution = this.decide(label, fused);
        if (row.rowId !== undefined) {
            this.named.set(row.rowId, attribution);
            if (this.named.size > ROWS_REMEMBERED) this.named.delete(this.named.keys().next().value as string);
        }
        return attribution;
    }

    /** A partial: named from the evidence so far, adding none. */
    namePartial(rawLabel: string | null | undefined, fused: RowAttribution): RowAttribution {
        const label = normaliseLabel(rawLabel);
        if (label === undefined || !VOICE_ID.test(label)) return fused;
        return this.decide(label, fused);
    }

    /** The name the captions give a label now, if any. */
    nameOf(rawLabel: string): string | undefined {
        const label = normaliseLabel(rawLabel);
        return label === undefined ? undefined : this.tallies.get(label)?.named;
    }

    /** The evidence for a label. */
    evidenceFor(rawLabel: string): LabelEvidence {
        const label = normaliseLabel(rawLabel) ?? '';
        const tally = this.tallies.get(label);
        const leader = tally === undefined ? undefined : leaderOf(tally.votes);
        return {
            matches: tally?.matches ?? 0,
            leader: leader?.[0],
            agreeing: leader?.[1] ?? 0,
            named: tally?.named,
        };
    }

    /**
     * Compare the rows not yet matched with the caption lines near them. Lines
     * arrive while their speech is spoken and grow until it ends, so a row that
     * found no line when it arrived is tried again with every later row until it
     * is too old to match.
     */
    private match(nowSec: number): void {
        const t = this.thresholds;
        for (let i = this.pending.length - 1; i >= 0; i -= 1) {
            const row = this.pending[i];
            if (Number.isFinite(nowSec) && row.endSec < nowSec - t.keepSeconds) {
                this.pending.splice(i, 1);
                continue;
            }
            let best: { speaker: string; score: number; at: number } | undefined;
            for (const line of this.captions.near(row.startSec, row.endSec, t.windowSeconds)) {
                const score = textMatchScore(row.words, line.words, t.minWords);
                if (score < t.matchScore) continue;
                if (best === undefined || score > best.score || (score === best.score && line.lastSec > best.at)) {
                    best = { speaker: line.speaker, score, at: line.lastSec };
                }
            }
            if (best === undefined) continue;
            this.pending.splice(i, 1);
            this.vote(row.label, best.speaker);
        }
    }

    private vote(label: string, speaker: string): void {
        let tally = this.tallies.get(label);
        if (tally === undefined) {
            tally = { votes: new Map(), matches: 0, named: undefined };
            this.tallies.set(label, tally);
        }
        tally.votes.set(speaker, (tally.votes.get(speaker) ?? 0) + 1);
        tally.matches += 1;
        const before = tally.named;
        const leader = leaderOf(tally.votes);
        const holds =
            leader !== undefined &&
            tally.matches >= this.thresholds.minMatches &&
            leader[1] / tally.matches >= this.thresholds.agreeShare;
        tally.named = holds ? leader[0] : undefined;
        if (tally.named !== before) {
            const agreeing = leader?.[1] ?? 0;
            if (tally.named !== undefined && before === undefined) {
                log.info(`[captions] voice ${label} is named from the captions (${agreeing} of ${tally.matches} matched lines agree)`);
            } else if (tally.named === undefined) {
                log.info(`[captions] voice ${label} is no longer named from the captions (${agreeing} of ${tally.matches} matched lines agree)`);
            } else {
                log.info(`[captions] voice ${label} is named after another person from the captions (${agreeing} of ${tally.matches} matched lines agree)`);
            }
            log.debug(`[captions] voice ${label}: ${before ?? '-'} -> ${tally.named ?? '-'}`);
        }
    }

    private decide(label: string, fused: RowAttribution): RowAttribution {
        // Somebody named the speaker the captions last wrote this label under:
        // keep writing it there, so that name goes on applying.
        const previous = this.written.get(label);
        if (previous !== undefined && this.settled(previous)) {
            return { speaker: previous, name: previous.replace(VOICE_SUFFIX, ''), source: 'caption' };
        }
        const name = this.tallies.get(label)?.named;
        if (name === undefined) return fused;
        const speaker = `${name} (${label})`;
        // Or named the speaker this row would otherwise be written under.
        if (speaker !== fused.speaker && this.settled(fused.speaker)) return fused;
        this.written.set(label, speaker);
        return { speaker, name, source: 'caption' };
    }
}

/** The leading entry of a vote; the earliest-recorded name wins a tie. */
const leaderOf = (votes: Map<string, number>): [string, number] | undefined => {
    let best: [string, number] | undefined;
    for (const entry of votes) {
        if (best === undefined || entry[1] > best[1]) best = entry;
    }
    return best;
};
