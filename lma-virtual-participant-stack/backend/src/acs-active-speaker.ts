/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Who is talking in a Teams meeting joined through Azure Communication
 * Services (ACS), from the two signals the calling SDK gives: each remote
 * participant's `isSpeaking` flag (with its `isSpeakingChanged` event) and the
 * call's dominant-speakers list.
 *
 * Bundled into the ACS page (teams-sdk-page.ts) and kept free of DOM and SDK
 * imports so it can be unit tested in Node.
 *
 * The rules, in order:
 *
 *  1. The dominant-speakers list, when the call provides one. Its first remote
 *     participant is named when the list has just changed, when nobody is
 *     flagged as speaking, or when that person is among those speaking.
 *  2. Otherwise, the participants flagged as speaking. One is named directly.
 *     With several, the person already named keeps the name while they are
 *     still speaking, so a cough or an "mm-hmm" from a listener does not take
 *     it; failing that, whoever has been speaking longest.
 *  3. Nobody speaking: somebody whose whole turn fell between two picks (it
 *     started and ended in between) is named; otherwise the last person named
 *     keeps the name through the pause.
 *
 * Both the start and the end of speech are recorded. Keeping only the most
 * recent start, and sampling it every few seconds, let any short sound from a
 * listener take the name from somebody who was still talking.
 */

/** A remote participant as the page reads it from the call state. */
export type AcsParticipantView = {
    /** The participant's flattened ACS identifier (the call state's key). */
    id: string;
    displayName: string;
    isSpeaking: boolean;
};

/** Which rule named the speaker; logged, so a live meeting shows which signal worked. */
export type SpeakerBasis =
    | 'dominant'
    | 'only-speaker'
    | 'still-speaking'
    | 'longest-speaking'
    | 'short-turn'
    | 'last-heard';

export type SpeakerPick = { id: string; name: string; basis: SpeakerBasis };

/** The dominant-speakers list as flattened ids, most dominant first, with its timestamp. */
export type DominantSpeakers = { ids: string[]; timestamp: number } | null;

/**
 * How long a "started speaking" event counts while the call state's flag still
 * says otherwise. The state is updated from the same event, so this only
 * covers the two being read a moment apart.
 */
const STATE_CATCH_UP_MS = 1000;

export class AcsActiveSpeakerTracker {
    /** Start time of the current stretch of speech, for those an event says are speaking. */
    private readonly speakingSince = new Map<string, number>();
    /** When an event last said each participant started speaking. */
    private readonly eventStartAt = new Map<string, number>();
    /** Those who started speaking since the last pick, whether or not they still are. */
    private readonly startedSincePick = new Map<string, number>();
    private named: { id: string; name: string } | null = null;
    private lastDominantTimestamp: number | null = null;

    /** Record an `isSpeakingChanged` event for the participant with flattened id `id`. */
    noteSpeaking(id: string, isSpeaking: boolean, now: number): void {
        if (!id) return;
        if (isSpeaking) {
            if (!this.speakingSince.has(id)) this.speakingSince.set(id, now);
            this.eventStartAt.set(id, now);
            if (!this.startedSincePick.has(id)) this.startedSincePick.set(id, now);
        } else {
            this.speakingSince.delete(id);
            this.eventStartAt.delete(id);
        }
    }

    /**
     * The speaker to report now, or null when nobody has been named yet.
     * `participants` are the remote participants (never the VP itself).
     */
    pick(participants: AcsParticipantView[], dominant: DominantSpeakers, now: number): SpeakerPick | null {
        const byId = new Map<string, AcsParticipantView>();
        for (const p of participants) {
            if (p && p.id && p.displayName && p.displayName.trim()) byId.set(p.id, p);
        }

        // The call state's flag is the record of who is speaking; an event
        // that the state has not caught up with yet counts for a short while.
        // A participant who left is forgotten.
        for (const id of [...this.speakingSince.keys()]) {
            const p = byId.get(id);
            const eventAt = this.eventStartAt.get(id);
            const unconfirmed = eventAt === undefined || now - eventAt > STATE_CATCH_UP_MS;
            if (!p || (!p.isSpeaking && unconfirmed)) {
                this.speakingSince.delete(id);
                this.eventStartAt.delete(id);
            }
        }
        for (const p of byId.values()) {
            if (p.isSpeaking && !this.speakingSince.has(p.id)) this.speakingSince.set(p.id, now);
        }
        const speaking = [...this.speakingSince.keys()].filter((id) => byId.has(id));

        const started = [...this.startedSincePick.entries()].filter(([id]) => byId.has(id));
        this.startedSincePick.clear();

        const choose = (id: string, basis: SpeakerBasis): SpeakerPick => {
            const name = byId.get(id)!.displayName.trim();
            this.named = { id, name };
            return { id, name, basis };
        };

        // 1. The dominant-speakers list.
        if (dominant && dominant.ids.length > 0) {
            const top = dominant.ids.find((id) => byId.has(id));
            const fresh = this.lastDominantTimestamp === null || dominant.timestamp > this.lastDominantTimestamp;
            this.lastDominantTimestamp = dominant.timestamp;
            if (top !== undefined && (fresh || speaking.length === 0 || speaking.includes(top))) {
                return choose(top, 'dominant');
            }
        }

        // 2. Those speaking now.
        if (speaking.length === 1) return choose(speaking[0], 'only-speaker');
        if (speaking.length > 1) {
            if (this.named && speaking.includes(this.named.id)) return choose(this.named.id, 'still-speaking');
            const longest = speaking.reduce((a, b) =>
                (this.speakingSince.get(a) ?? now) <= (this.speakingSince.get(b) ?? now) ? a : b,
            );
            return choose(longest, 'longest-speaking');
        }

        // 3. Nobody speaking.
        const shortTurn = started
            .filter(([id]) => !this.named || id !== this.named.id)
            .sort((a, b) => b[1] - a[1])[0];
        if (shortTurn) return choose(shortTurn[0], 'short-turn');
        if (this.named && byId.has(this.named.id)) {
            // The name as the call shows it now, in case it changed.
            return choose(this.named.id, 'last-heard');
        }
        return this.named ? { ...this.named, basis: 'last-heard' } : null;
    }
}

/**
 * The flattened id of the participant an event's identifier names: the id
 * itself when the call state holds it, else the participant whose identifier
 * has the same raw id (the two flattenings of one Teams user can differ), else ''.
 */
export function matchParticipantId(
    flatId: string,
    rawId: string | undefined,
    participants: Array<{ id: string; rawId?: string }>,
): string {
    if (flatId && participants.some((p) => p.id === flatId)) return flatId;
    if (rawId) {
        const found = participants.find((p) => p.rawId && p.rawId === rawId);
        if (found) return found.id;
    }
    return '';
}
