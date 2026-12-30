/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Regression tests for the Teams meeting-end watchdog, pinning all three
 * directions it has failed in.
 *
 * GitHub #540 — a Teams VP kept running after the user ended the meeting: 135
 * video segments (~630 MB) uploaded to S3 after everyone had left, a live Nova
 * Sonic session, and a MicroVM that would have run to its 8-hour ceiling. It
 * logged "attendee badge missing/empty — treating as unknown (not leaving)"
 * every 20 seconds, forever, because the missing-badge path returned
 * unconditionally. Teams removes the roster badge when the meeting ends, so the
 * badge is absent in exactly the case the watchdog exists to detect.
 *
 * GitHub #317/#318 — the opposite failure: a single transient misread of a
 * PRESENT badge ended live meetings mid-sentence.
 *
 * GitHub #660 — the same early-leave symptom via the *missing*-badge counter
 * once it was bounded, because both counters shared one ~40s bound. Teams also
 * drops the roster button (and its badge) during content share and toolbar
 * collapse, which routinely exceeds 40s, so the two bounds are now separate and
 * the missing-badge one is minutes wide.
 *
 * Every "ends" test therefore has a matching "does not end too early" test.
 */
import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import {
    DEFAULT_ATTENDEE_WATCHDOG_CONFIG,
    decideAttendeeAction,
    resolveAttendeeWatchdogConfig,
    type AttendeeReading,
    type AttendeeWatchdogState,
} from './teams.js';

const fresh = (): AttendeeWatchdogState => ({
    consecutiveLonely: 0,
    consecutiveMissing: 0,
    suppressedMissing: 0,
    unreadableRun: 0,
});
const MISSING: AttendeeReading = { state: 'BADGE_MISSING' };
const MISSING_IN_MEETING: AttendeeReading = { state: 'BADGE_MISSING_IN_MEETING' };
const busy: AttendeeReading = { state: 'OK', count: 3 };
const alone: AttendeeReading = { state: 'OK', count: 1 };

const ALONE_BOUND = DEFAULT_ATTENDEE_WATCHDOG_CONFIG.pollsBeforeEnd;
const MISSING_BOUND = DEFAULT_ATTENDEE_WATCHDOG_CONFIG.pollsBeforeEndMissing;

test('a sustained missing badge ends the meeting — the #540 fix', () => {
    const state = fresh();
    for (let i = 1; i < MISSING_BOUND; i += 1) {
        assert.equal(
            decideAttendeeAction(MISSING, state).action,
            'continue',
            `poll ${i} must not end the meeting yet`,
        );
    }
    const decision = decideAttendeeAction(MISSING, state);
    assert.equal(decision.action, 'end');
    assert.equal(decision.action === 'end' && decision.reason, 'removed-from-meeting');
    assert.equal(decision.action === 'end' && decision.trigger, 'attendee-badge-missing');
});

test('the missing-badge path is BOUNDED — it cannot loop forever', () => {
    // The literal #540 defect: the old code returned unconditionally, so this
    // loop would have produced 'continue' forever.
    const state = fresh();
    const actions = new Set<string>();
    for (let i = 0; i < MISSING_BOUND * 4; i += 1) {
        actions.add(decideAttendeeAction(MISSING, state).action);
    }
    assert.ok(actions.has('end'), 'a missing badge must eventually end the meeting');
});

test('ONE transient missing badge does not end a live meeting (#317/#318)', () => {
    // The badge legitimately disappears on a collapsed roster, content share or
    // re-layout. Reacting to a single misread is what ended live meetings
    // mid-sentence, so this must stay non-fatal.
    const state = fresh();
    assert.equal(decideAttendeeAction(MISSING, state).action, 'continue');
});

test('the missing-badge bound survives a multi-minute content share (#660)', () => {
    // The reported failure: a Teams content share collapsed the toolbar, the
    // badge vanished, and the VP left a live meeting ~40s later while people
    // were still speaking. The bound must absorb a share of several minutes.
    const { pollMs, pollsBeforeEndMissing } = DEFAULT_ATTENDEE_WATCHDOG_CONFIG;
    assert.ok(
        (pollsBeforeEndMissing * pollMs) / 1000 >= 240,
        'a missing badge must be tolerated for at least four minutes',
    );

    const state = fresh();
    const pollsInFourMinutes = Math.floor((4 * 60 * 1000) / pollMs);
    for (let i = 0; i < pollsInFourMinutes; i += 1) {
        assert.equal(
            decideAttendeeAction(MISSING, state).action,
            'continue',
            `a missing badge at poll ${i} must not end a live meeting`,
        );
    }
});

test('the two bounds are decoupled — the missing bound is much wider (#660)', () => {
    // Sharing one bound is what re-introduced early-leave. A genuine "<=1" read
    // is a direct measurement and stays tight; an absent badge measures nothing.
    assert.ok(
        MISSING_BOUND > ALONE_BOUND,
        'an absent badge must be tolerated for longer than a genuine empty roster',
    );

    // At the alone bound, a run of missing readings must still be harmless.
    const state = fresh();
    for (let i = 0; i < ALONE_BOUND; i += 1) {
        assert.equal(decideAttendeeAction(MISSING, state).action, 'continue');
    }
});

test('a recovered badge resets the missing counter', () => {
    // Flapping must not accumulate toward an exit: content-share toggling on and
    // off should never end a meeting that still has people in it.
    const state = fresh();
    for (let cycle = 0; cycle < 10; cycle += 1) {
        for (let i = 0; i < MISSING_BOUND - 1; i += 1) {
            assert.equal(decideAttendeeAction(MISSING, state).action, 'continue');
        }
        assert.equal(decideAttendeeAction(busy, state).action, 'continue');
        assert.equal(state.consecutiveMissing, 0, 'a good reading must reset the counter');
    }
});

test('sustained alone still ends the meeting, unchanged', () => {
    const state = fresh();
    for (let i = 1; i < ALONE_BOUND; i += 1) {
        assert.equal(decideAttendeeAction(alone, state).action, 'continue');
    }
    const decision = decideAttendeeAction(alone, state);
    assert.equal(decision.action, 'end');
    assert.equal(decision.action === 'end' && decision.reason, 'alone-in-meeting');
    assert.equal(decision.action === 'end' && decision.trigger, 'attendees-left');
});

test('a count of 0 is treated as alone, not as unknown', () => {
    // parseInt failures map to 0 upstream; 0 attendees means the VP is by itself.
    const state = fresh();
    for (let i = 1; i < ALONE_BOUND; i += 1) {
        decideAttendeeAction({ state: 'OK', count: 0 }, state);
    }
    assert.equal(decideAttendeeAction({ state: 'OK', count: 0 }, state).action, 'end');
});

test('others present resets the lonely counter', () => {
    const state = fresh();
    for (let i = 0; i < ALONE_BOUND - 1; i += 1) decideAttendeeAction(alone, state);
    decideAttendeeAction(busy, state);
    assert.equal(state.consecutiveLonely, 0);
    // ...and the next lone reading starts counting from scratch.
    assert.equal(decideAttendeeAction(alone, state).action, 'continue');
});

test('the two counters do not contaminate each other', () => {
    // A reading is either a genuine count or a miss, never both. Interleaving
    // them must never reach an exit, or a flapping badge on a busy meeting would
    // eject the VP.
    const state = fresh();
    for (let i = 0; i < MISSING_BOUND * 4; i += 1) {
        const reading: AttendeeReading = i % 2 === 0 ? MISSING : busy;
        assert.equal(
            decideAttendeeAction(reading, state).action,
            'continue',
            `alternating readings must not end the meeting (poll ${i})`,
        );
    }
});

test('in-meeting chrome protects a long content share (#660)', () => {
    // The mechanism the wide bound alone does not cover: nothing in the VP moves
    // the pointer, so a toolbar that auto-hides during a share stays hidden for
    // the whole share, which outlasts any bound worth setting. While the
    // in-meeting controls are still there, a missing badge must not count.
    const state = fresh();
    const { pollMs, maxSuppressedPolls } = DEFAULT_ATTENDEE_WATCHDOG_CONFIG;
    assert.ok(
        (maxSuppressedPolls * pollMs) / 1000 >= 25 * 60,
        'a share of at least 25 minutes must be survivable',
    );
    for (let i = 0; i < maxSuppressedPolls; i += 1) {
        assert.equal(
            decideAttendeeAction(MISSING_IN_MEETING, state).action,
            'continue',
            `a corroborated miss at poll ${i} must not end the meeting`,
        );
    }
    assert.equal(state.suppressedMissing, maxSuppressedPolls, 'vetoes must be counted');
    assert.equal(state.consecutiveMissing, 0);
});

test('a permanently in-meeting reading still ends the meeting (the #540 guard)', () => {
    // Teams does not reliably remove its in-meeting controls when a meeting ends:
    // in the #540 incident the hang-up button was still present and visible
    // afterwards, which is why the HANGUP_BUTTON_HIDDEN watch never fired. So
    // "chrome is present" cannot hold a VP in a meeting indefinitely, or that
    // incident recurs — a VP recording video and holding a voice session until the
    // four-hour meeting timeout.
    const state = fresh();
    const { maxSuppressedPolls, pollsBeforeEndMissing } = DEFAULT_ATTENDEE_WATCHDOG_CONFIG;
    let ended = -1;
    for (let i = 0; i < maxSuppressedPolls + pollsBeforeEndMissing + 10; i += 1) {
        if (decideAttendeeAction(MISSING_IN_MEETING, state).action === 'end') {
            ended = i;
            break;
        }
    }
    assert.notEqual(ended, -1, 'a permanent in-meeting reading must still end the meeting');
    assert.ok(ended >= maxSuppressedPolls, `ended at poll ${ended}, before the allowance was spent`);
});

/** Drive the state machine until it ends, returning the 1-based poll index. */
const pollsUntilEnd = (
    nextReading: (poll: number) => AttendeeReading,
    limit = 5000,
): number | null => {
    const state = fresh();
    for (let i = 0; i < limit; i += 1) {
        if (decideAttendeeAction(nextReading(i), state).action === 'end') return i + 1;
    }
    return null;
};

test('no interleaving of unreadable readings can outlast the additive ceiling', () => {
    // This is measured against the state machine rather than multiplied out of the
    // constants, and the difference matters: a veto resets the miss counter, so an
    // alternating sequence used to multiply the two bounds instead of adding them.
    // "14 misses then 1 veto" reached 1365 polls — 7.5 hours at the default cadence,
    // which is the #540 outcome by another route.
    const { pollMs, maxSuppressedPolls, pollsBeforeEndMissing } = DEFAULT_ATTENDEE_WATCHDOG_CONFIG;
    const ceiling = maxSuppressedPolls + pollsBeforeEndMissing;
    const patterns: Array<[string, (poll: number) => AttendeeReading]> = [
        ['every poll corroborated', () => MISSING_IN_MEETING],
        ['every poll a bare miss', () => MISSING],
        ['alternating miss / corroborated', (i) => (i % 2 ? MISSING : MISSING_IN_MEETING)],
        ['one veto every other poll', (i) => (i % 2 ? MISSING_IN_MEETING : MISSING)],
        [
            'a veto just before each bound would fire',
            (i) => (i % pollsBeforeEndMissing === pollsBeforeEndMissing - 1 ? MISSING_IN_MEETING : MISSING),
        ],
        [
            'a miss just before the allowance is spent',
            (i) => (i % maxSuppressedPolls === maxSuppressedPolls - 1 ? MISSING : MISSING_IN_MEETING),
        ],
    ];
    for (const [label, pattern] of patterns) {
        const ended = pollsUntilEnd(pattern);
        assert.ok(ended !== null, `"${label}" never ended the meeting`);
        assert.ok(
            ended <= ceiling,
            `"${label}" ended at poll ${ended} (${((ended * pollMs) / 60000).toFixed(1)} min), ` +
                `past the ${ceiling}-poll ceiling`,
        );
    }
});

test('the worst case stays under 40 minutes at the default cadence', () => {
    const { pollMs, maxSuppressedPolls, pollsBeforeEndMissing } = DEFAULT_ATTENDEE_WATCHDOG_CONFIG;
    const worstCaseMinutes = ((maxSuppressedPolls + pollsBeforeEndMissing) * pollMs) / 60000;
    assert.ok(worstCaseMinutes <= 40, `worst case was ${worstCaseMinutes} minutes`);
});

test('the additive ceiling holds at every cadence, not just the default', () => {
    // The two windows are each capped at 30 minutes, so their sum can reach an hour
    // at the slowest cadence. That is the true ceiling to state in the docs — 35
    // minutes is the DEFAULT-cadence figure, not the guarantee.
    // 1003, 7000 and 81819 deliberately do not divide either window bound: with
    // Math.round instead of directional rounding, those are the cadences where a
    // stated bound is breached, and a loop of exact divisors cannot see it.
    for (const cadence of ['1000', '1003', '5000', '7000', '20000', '60000', '81819', '120000']) {
        const config = resolveAttendeeWatchdogConfig({ VP_ATTENDEE_POLL_MS: cadence });
        const ceilingMs = (config.maxSuppressedPolls + config.pollsBeforeEndMissing) * config.pollMs;
        assert.ok(
            ceilingMs <= 60 * 60 * 1000,
            `cadence ${cadence} allows ${(ceilingMs / 60000).toFixed(1)} minutes`,
        );
    }
});

test('a readable badge between shares still restores the full allowance', () => {
    // The run ceiling must not turn a long meeting with several shares into a leave:
    // it is UNREADABLE polls in a row that are bounded, not shares in a meeting.
    const { maxSuppressedPolls } = DEFAULT_ATTENDEE_WATCHDOG_CONFIG;
    const cycle = maxSuppressedPolls - 1;
    const ended = pollsUntilEnd((i) => (i % cycle === cycle - 1 ? busy : MISSING_IN_MEETING), 3000);
    assert.equal(ended, null, `a periodically readable badge must never end the meeting (ended at ${ended})`);
});

test('a readable badge restores the veto allowance', () => {
    // A meeting with several shares in it should get a fresh allowance for each;
    // it is an unbroken run of vetoes that has to stay bounded, not their total.
    const state = fresh();
    for (let i = 0; i < DEFAULT_ATTENDEE_WATCHDOG_CONFIG.maxSuppressedPolls; i += 1) {
        decideAttendeeAction(MISSING_IN_MEETING, state);
    }
    assert.equal(decideAttendeeAction(busy, state).action, 'continue');
    assert.equal(state.suppressedMissing, 0, 'a readable badge must reset the allowance');
    assert.equal(decideAttendeeAction(MISSING_IN_MEETING, state).action, 'continue');
});

test('in-meeting chrome resets a run of uncorroborated misses', () => {
    // A share that starts part-way through a run of bare misses must not inherit
    // the strikes accrued before the chrome was seen.
    const state = fresh();
    for (let i = 0; i < MISSING_BOUND - 1; i += 1) decideAttendeeAction(MISSING, state);
    assert.equal(decideAttendeeAction(MISSING_IN_MEETING, state).action, 'continue');
    assert.equal(state.consecutiveMissing, 0);
    // ...and the next bare miss starts counting from scratch.
    for (let i = 0; i < MISSING_BOUND - 1; i += 1) {
        assert.equal(decideAttendeeAction(MISSING, state).action, 'continue');
    }
});

test('a corroborated miss does not accrue toward the lonely exit either', () => {
    // No count was read, so there is no evidence about being alone. Letting these
    // polls feed the lonely counter would eject the VP from a busy meeting whose
    // roster is merely hidden.
    const state = fresh();
    for (let i = 0; i < ALONE_BOUND - 1; i += 1) decideAttendeeAction(alone, state);
    decideAttendeeAction(MISSING_IN_MEETING, state);
    assert.equal(state.consecutiveLonely, 0);
    assert.equal(decideAttendeeAction(alone, state).action, 'continue');
});

test('an UNcorroborated miss is still bounded — the #540 guard survives', () => {
    // With no badge and no in-meeting chrome, the meeting really has gone. This
    // is the path that must remain finite, or a VP holds a voice session and
    // uploads video to the 8-hour ceiling.
    const state = fresh();
    const actions = new Set<string>();
    for (let i = 0; i < MISSING_BOUND * 4; i += 1) actions.add(decideAttendeeAction(MISSING, state).action);
    assert.ok(actions.has('end'));
});

test('the missing-badge tolerance is bounded ABOVE as well as below', () => {
    // The file's own promise is a test in both directions. Without this, raising
    // the default to 100000 would leave every other test green while restoring
    // the #540 failure.
    const { pollMs, pollsBeforeEndMissing } = DEFAULT_ATTENDEE_WATCHDOG_CONFIG;
    assert.ok(
        (pollsBeforeEndMissing * pollMs) / 1000 <= 600,
        'an ended meeting must not be tolerated for more than ten minutes',
    );
});

test('the alone grace period is long enough to absorb a re-render, short enough to bill', () => {
    // A range rather than an exact equality: the point is the property, not the
    // specific number, so a deliberate cadence change should not fail this.
    const { pollMs, pollsBeforeEnd } = DEFAULT_ATTENDEE_WATCHDOG_CONFIG;
    const seconds = (pollsBeforeEnd * pollMs) / 1000;
    assert.ok(seconds >= 30 && seconds <= 180, `alone grace was ${seconds}s`);
});

test('a caller can shorten either bound for testing without touching prod', () => {
    assert.equal(
        decideAttendeeAction(MISSING, fresh(), {
            ...DEFAULT_ATTENDEE_WATCHDOG_CONFIG,
            pollsBeforeEndMissing: 1,
        }).action,
        'end',
    );
    assert.equal(
        decideAttendeeAction(alone, fresh(), {
            ...DEFAULT_ATTENDEE_WATCHDOG_CONFIG,
            pollsBeforeEnd: 1,
        }).action,
        'end',
    );
});

test('an unset environment yields the defaults', () => {
    assert.deepEqual(resolveAttendeeWatchdogConfig({}), DEFAULT_ATTENDEE_WATCHDOG_CONFIG);
});

test('an operator can widen the bounds from the environment', () => {
    // The whole point of reading these from the task definition: a deployment
    // hitting an unusual Teams layout can be mitigated without rebuilding the
    // container image.
    assert.deepEqual(
        resolveAttendeeWatchdogConfig({
            VP_ATTENDEE_POLL_MS: '30000',
            VP_POLLS_BEFORE_END: '4',
            VP_POLLS_BEFORE_END_MISSING: '40',
        }),
        { pollMs: 30000, pollsBeforeEnd: 4, pollsBeforeEndMissing: 40, maxSuppressedPolls: 60 },
    );
});

test('a bad override falls back to the default rather than disabling the watchdog', () => {
    // An unbounded or zero-length watchdog is the #540 failure mode, so a
    // nonsense value must never be honoured.
    for (const bad of ['', '   ', '0', '-1', 'abc', '1.5', 'NaN', 'Infinity', '3 4', '0x10', '2e4']) {
        assert.deepEqual(
            resolveAttendeeWatchdogConfig({
                VP_ATTENDEE_POLL_MS: bad,
                VP_POLLS_BEFORE_END: bad,
                VP_POLLS_BEFORE_END_MISSING: bad,
            }),
            DEFAULT_ATTENDEE_WATCHDOG_CONFIG,
            `"${bad}" must be ignored`,
        );
    }
});

test('the empty-roster tolerance has a floor as well as a ceiling', () => {
    // VP_POLLS_BEFORE_END=1 at the minimum cadence was a one-second debounce on a
    // badge that reads <=1 — the #317/#318 shape, reachable from the parameters
    // page, where a single transient re-render ended a live meeting.
    for (const cadence of ['1000', '1003', '5000', '7000', '20000']) {
        const { pollMs, pollsBeforeEnd } = resolveAttendeeWatchdogConfig({
            VP_ATTENDEE_POLL_MS: cadence,
            VP_POLLS_BEFORE_END: '1',
        });
        const toleranceMs = pollMs * pollsBeforeEnd;
        assert.ok(
            toleranceMs >= 30_000,
            `cadence ${cadence} with 1 poll gave a ${toleranceMs}ms debounce`,
        );
    }
    // ...and the ceiling still holds from the other side.
    const capped = resolveAttendeeWatchdogConfig({
        VP_ATTENDEE_POLL_MS: '120000',
        VP_POLLS_BEFORE_END: '90',
    });
    assert.ok(capped.pollMs * capped.pollsBeforeEnd <= 10 * 60 * 1000);
});

test('an over-large poll count is rejected, not honoured', () => {
    // One extra zero is the likeliest typo of all, and honouring it would mean a
    // VP that outlives its meeting by most of an hour — the #540 shape again.
    const { pollsBeforeEndMissing, pollsBeforeEnd } = resolveAttendeeWatchdogConfig({
        VP_POLLS_BEFORE_END_MISSING: '150',
        VP_POLLS_BEFORE_END: '300',
    });
    assert.equal(pollsBeforeEndMissing, DEFAULT_ATTENDEE_WATCHDOG_CONFIG.pollsBeforeEndMissing);
    assert.equal(pollsBeforeEnd, DEFAULT_ATTENDEE_WATCHDOG_CONFIG.pollsBeforeEnd);
});

test('the total missing-badge tolerance is capped however the values combine', () => {
    // Both values can be individually in range while their product is not; what
    // decides how long a VP outlives its meeting is the product.
    const { pollMs, pollsBeforeEndMissing } = resolveAttendeeWatchdogConfig({
        VP_ATTENDEE_POLL_MS: '120000',
        VP_POLLS_BEFORE_END_MISSING: '90',
    });
    assert.equal(pollMs, 120000);
    assert.ok(pollMs * pollsBeforeEndMissing <= 30 * 60 * 1000, 'tolerance must cap at 30 minutes');
    assert.ok(pollsBeforeEndMissing >= 1, 'the cap must never reach zero polls');
});

test('an over-large poll interval cannot become a 1ms hot loop', () => {
    // Node clamps a setInterval delay above 2^31-1 to 1ms, so an accidentally
    // huge cadence would spin on page.evaluate and burn the whole missing bound
    // in milliseconds — the opposite of what the operator asked for.
    for (const huge of ['2147483648', '20000000000', '99999999999999999999']) {
        assert.equal(
            resolveAttendeeWatchdogConfig({ VP_ATTENDEE_POLL_MS: huge }).pollMs,
            DEFAULT_ATTENDEE_WATCHDOG_CONFIG.pollMs,
            `"${huge}" must be ignored`,
        );
    }
    // Whatever is accepted must stay inside the signed 32-bit timer range.
    assert.ok(resolveAttendeeWatchdogConfig({ VP_ATTENDEE_POLL_MS: '120000' }).pollMs < 2 ** 31 - 1);
});

test('lowering the cadence cannot narrow the tolerance below the floor', () => {
    // 1000 is the DOCUMENTED minimum, not a typo: an operator investigating an
    // early leave might reasonably lower the cadence for more frequent logging.
    // Before the floor existed that produced a 15-second tolerance — twenty times
    // tighter than the ~40s that caused #660 in the first place.
    const { pollMs, pollsBeforeEndMissing } = resolveAttendeeWatchdogConfig({
        VP_ATTENDEE_POLL_MS: '1000',
    });
    assert.equal(pollMs, 1000);
    const toleranceMs = pollMs * pollsBeforeEndMissing;
    assert.ok(
        toleranceMs >= 4 * 60 * 1000,
        `tolerance was ${toleranceMs}ms, below the four-minute floor`,
    );
});

test('the floor holds at every cadence in range, for any requested count', () => {
    for (const cadence of ['1000', '5000', '20000', '60000', '120000']) {
        for (const requested of ['1', '3', '15', '90']) {
            const config = resolveAttendeeWatchdogConfig({
                VP_ATTENDEE_POLL_MS: cadence,
                VP_POLLS_BEFORE_END_MISSING: requested,
            });
            const toleranceMs = config.pollMs * config.pollsBeforeEndMissing;
            assert.ok(
                toleranceMs >= 4 * 60 * 1000,
                `cadence ${cadence} with ${requested} polls gave ${toleranceMs}ms`,
            );
            assert.ok(
                toleranceMs <= 30 * 60 * 1000,
                `cadence ${cadence} with ${requested} polls gave ${toleranceMs}ms`,
            );
            assert.ok(config.maxSuppressedPolls >= 1);
        }
    }
});

test('the empty-roster bound is capped by wall clock too', () => {
    // 90 polls is half an hour at the default cadence and three hours at the
    // slowest, which is not a "grace period" by any reading.
    const { pollMs, pollsBeforeEnd } = resolveAttendeeWatchdogConfig({
        VP_ATTENDEE_POLL_MS: '120000',
        VP_POLLS_BEFORE_END: '90',
    });
    assert.ok(pollMs * pollsBeforeEnd <= 10 * 60 * 1000, 'alone tolerance must cap at ten minutes');
    assert.ok(pollsBeforeEnd >= 1);
});

test('a sub-second poll interval is rejected', () => {
    // Polling faster than a second would hammer page.evaluate for no benefit and
    // could starve the audio pipeline.
    assert.equal(
        resolveAttendeeWatchdogConfig({ VP_ATTENDEE_POLL_MS: '100' }).pollMs,
        DEFAULT_ATTENDEE_WATCHDOG_CONFIG.pollMs,
    );
    assert.equal(resolveAttendeeWatchdogConfig({ VP_ATTENDEE_POLL_MS: '1000' }).pollMs, 1000);
});

// ─── participants speaking keep an unreadable meeting live (#1148) ─────────

test('an unreadable count never ends a meeting while participants are speaking', () => {
    // The Teams light-meetings client has no attendee badge at all, so every poll
    // is unreadable; before #1148 that ended every such meeting after
    // maxSuppressedPolls + pollsBeforeEndMissing polls (~35 min) however live it was.
    const state = fresh();
    const { maxSuppressedPolls, pollsBeforeEndMissing } = DEFAULT_ATTENDEE_WATCHDOG_CONFIG;
    const fourHours = (4 * 60 * 60 * 1000) / DEFAULT_ATTENDEE_WATCHDOG_CONFIG.pollMs;
    assert.ok(fourHours > maxSuppressedPolls + pollsBeforeEndMissing);
    for (let i = 0; i < fourHours; i += 1) {
        const reading: AttendeeReading = i % 2 === 0 ? MISSING_IN_MEETING : MISSING;
        assert.equal(
            decideAttendeeAction(reading, state, DEFAULT_ATTENDEE_WATCHDOG_CONFIG, true).action,
            'continue',
            `poll ${i}: participants are speaking, so the meeting is live`,
        );
    }
    assert.equal(state.unreadableRun, 0);
});

test('once participants fall silent, an unreadable meeting ends on the usual bounds (the #540 guard still holds)', () => {
    const state = fresh();
    for (let i = 0; i < 200; i += 1) decideAttendeeAction(MISSING_IN_MEETING, state, DEFAULT_ATTENDEE_WATCHDOG_CONFIG, true);
    const { maxSuppressedPolls, pollsBeforeEndMissing } = DEFAULT_ATTENDEE_WATCHDOG_CONFIG;
    let ended = -1;
    for (let i = 1; i <= maxSuppressedPolls + pollsBeforeEndMissing + 5; i += 1) {
        if (decideAttendeeAction(MISSING_IN_MEETING, state, DEFAULT_ATTENDEE_WATCHDOG_CONFIG, false).action === 'end') {
            ended = i;
            break;
        }
    }
    assert.equal(ended, maxSuppressedPolls + pollsBeforeEndMissing, 'the silent run is counted from when the speaking stopped');
});

test('with an uncorroborated miss, silence ends the meeting after the missing bound, as before', () => {
    const state = fresh();
    decideAttendeeAction(MISSING, state, DEFAULT_ATTENDEE_WATCHDOG_CONFIG, true);
    let ended = -1;
    for (let i = 1; i <= MISSING_BOUND + 1; i += 1) {
        if (decideAttendeeAction(MISSING, state, DEFAULT_ATTENDEE_WATCHDOG_CONFIG, false).action === 'end') {
            ended = i;
            break;
        }
    }
    assert.equal(ended, MISSING_BOUND);
});

test('participants speaking do not stop the VP leaving when it is alone by a readable count', () => {
    // A readable count is decided as before: the people who spoke may have left.
    const state = fresh();
    let decision = decideAttendeeAction(alone, state, DEFAULT_ATTENDEE_WATCHDOG_CONFIG, true);
    for (let i = 1; i < ALONE_BOUND; i += 1) {
        assert.equal(decision.action, 'continue');
        decision = decideAttendeeAction(alone, state, DEFAULT_ATTENDEE_WATCHDOG_CONFIG, true);
    }
    assert.equal(decision.action, 'end');
    assert.equal((decision as { reason: string }).reason, 'alone-in-meeting');
    assert.equal(decideAttendeeAction(busy, fresh(), DEFAULT_ATTENDEE_WATCHDOG_CONFIG, true).action, 'continue');
});

// ─── the People pane's count on light-meetings (#1148) ─────────────────────

test('a fresh People count showing others is used as it is; a count of one is read again first', async () => {
    const { PEOPLE_COUNT_FRESH_MS, peopleCountStep, peopleCountAfterRead } = await import('./teams.js');
    const now = 1_000_000;
    assert.deepEqual(peopleCountStep({ count: 5, at: now - 1000 }, now, false), { action: 'use', count: 5 });
    // Read before anybody else was admitted: the VP must not leave alone on it.
    assert.deepEqual(peopleCountStep({ count: 1, at: now - 1000 }, now, false), { action: 'read' });
    // No fresh count: read only in a silent meeting.
    assert.deepEqual(peopleCountStep({ count: 5, at: now - PEOPLE_COUNT_FRESH_MS - 1 }, now, false), { action: 'none' });
    assert.deepEqual(peopleCountStep(null, now, true), { action: 'read' });
    assert.deepEqual(peopleCountStep(null, now, false), { action: 'none' });

    // After asking for a read: a reading of one not yet counted counts once,
    // whoever read it (#1126), and is held on the polls after that.
    assert.equal(peopleCountAfterRead({ count: 1, at: now }, null, now + 10), 1);
    assert.equal(peopleCountAfterRead({ count: 1, at: now - 1000 }, null, now + 10), 1);
    assert.equal(peopleCountAfterRead({ count: 1, at: now - 1000 }, now - 1000, now + 10), 'hold');
    assert.equal(peopleCountAfterRead({ count: 1, at: now }, now - 70_000, now + 10), 1);
    // A reading of one older than a read interval (plus slack) is no count at all.
    assert.equal(peopleCountAfterRead({ count: 1, at: now - 10 * 60_000 }, null, now + 10), null);
    assert.equal(peopleCountAfterRead({ count: 4, at: now - 1000 }, now - 1000, now + 10), 4);
    assert.equal(peopleCountAfterRead({ count: 4, at: now - PEOPLE_COUNT_FRESH_MS - 1 }, null, now), null);
    assert.equal(peopleCountAfterRead(null, null, now + 10), null);
});

test('the watchdog counts each People pane reading of one once, whoever read it', async () => {
    const { WatchdogPeopleCount } = await import('./teams.js');
    const counter = new WatchdogPeopleCount();
    const first = { count: 1, at: 1_000 };
    assert.equal(counter.take(first, 2_000), 1);
    assert.equal(counter.take(first, 22_000), 'hold');
    assert.equal(counter.take(first, 42_000), 'hold');
    const second = { count: 1, at: 71_000 };
    assert.equal(counter.take(second, 82_000), 1);
    assert.equal(counter.take(second, 102_000), 'hold');
    // A count showing others is used on every poll and does not mark anything counted.
    assert.equal(counter.take({ count: 3, at: 140_000 }, 142_000), 3);
    assert.equal(counter.take({ count: 3, at: 140_000 }, 162_000), 3);
});

/**
 * The Teams watchdog's poll on light-meetings, at the real cadence (20 s polls,
 * pane reads at most once a minute): the badge, then the People pane through
 * peopleCountStep and peopleCountAfterRead, then decideAttendeeAction. The
 * in-meeting chrome stays on screen throughout, as it did in #540 and #1126.
 * `badge(now)` and `pane(now)` give null for no badge and for a pane that
 * gives no count (no People button, or PeoplePaneGuard disabled);
 * `lastSpeechAt(now)` is when a participant last spoke, or null.
 */
type SimulatedEnd = { poll: number; at: number; reason: string; trigger: string; paneReads: number };
const simulateLightMeetings = async (opts: {
    badge?: (now: number) => number | null;
    pane: (now: number) => number | null;
    lastSpeechAt?: (now: number) => number | null;
    maxPolls: number;
    /**
     * The consent flow's participant list, which reads the pane through the
     * same rate limit (readPeopleRoster) every 10 s. Its ticks are `consentPhaseMs`
     * after each 10 s mark and run before a watchdog poll in the same
     * millisecond. Omitted: the watchdog is the pane's only reader.
     */
    consentPhaseMs?: number;
}): Promise<SimulatedEnd | { poll: null; paneReads: number }> => {
    const { PEOPLE_PANE_QUIET_MS, peopleCountStep, WatchdogPeopleCount } = await import('./teams.js');
    const { PEOPLE_READ_INTERVAL_MS } = await import('./teams-people-pane.js');
    const { PARTICIPANT_ACTIVITY_WINDOW_MS } = await import('./meeting-liveness.js');
    const pollMs = DEFAULT_ATTENDEE_WATCHDOG_CONFIG.pollMs;
    const consentMs = 10_000;
    const state = fresh();
    const counter = new WatchdogPeopleCount();
    let last: { count: number; at: number } | null = null;
    let lastRealRead = -Infinity;
    let paneReads = 0;
    let badgeReadLastPoll = false;
    // readPeopleRoster: a real read at most once a read interval; otherwise the last list answers.
    const readRoster = (now: number): void => {
        if (now - lastRealRead < PEOPLE_READ_INTERVAL_MS) return;
        lastRealRead = now;
        paneReads += 1;
        const read = opts.pane(now);
        if (read !== null) last = { count: read, at: now };
    };
    for (let now = 0; now < opts.maxPolls * pollMs; now += 1000) {
        if (opts.consentPhaseMs !== undefined && now % consentMs === opts.consentPhaseMs) readRoster(now);
        if (now % pollMs !== 0) continue;
        const poll = now / pollMs;
        const spoke = opts.lastSpeechAt?.(now) ?? null;
        const spokeWithin = (ms: number) => spoke !== null && now - spoke <= ms;
        const participantsActive = spokeWithin(PARTICIPANT_ACTIVITY_WINDOW_MS);
        const badge = opts.badge?.(now) ?? null;
        const badgeWasRead = badgeReadLastPoll;
        badgeReadLastPoll = badge !== null;
        let count: number | 'hold' | null = badge;
        if (badge === null) {
            const step = peopleCountStep(last, now, !spokeWithin(PEOPLE_PANE_QUIET_MS), badgeWasRead);
            if (step.action === 'use') count = step.count;
            else if (step.action === 'none') count = null;
            else {
                readRoster(now);
                count = counter.take(last, now);
            }
        }
        if (count === 'hold') continue;
        const reading: AttendeeReading = count === null ? MISSING_IN_MEETING : { state: 'OK', count };
        const decision = decideAttendeeAction(reading, state, DEFAULT_ATTENDEE_WATCHDOG_CONFIG, participantsActive);
        if (decision.action === 'end') return { poll, at: now, reason: decision.reason, trigger: decision.trigger, paneReads };
    }
    return { poll: null, paneReads };
};

const ended = (result: SimulatedEnd | { poll: null; paneReads: number }): SimulatedEnd => {
    assert.notEqual(result.poll, null, 'the VP left');
    return result as SimulatedEnd;
};

const MINUTE = 60_000;

test('on light-meetings a VP left alone leaves, deciding "alone" on consecutive pane reads (20 s polls, 60 s reads)', async () => {
    const { PEOPLE_READ_INTERVAL_MS } = await import('./teams-people-pane.js');

    // Alone from the start, silent: leaves as alone after pollsBeforeEnd pane reads (~2 min), not ~35 min.
    const alone = ended(await simulateLightMeetings({ pane: () => 1, maxPolls: 200 }));
    assert.equal(alone.reason, 'alone-in-meeting');
    assert.ok(alone.at <= (ALONE_BOUND + 1) * PEOPLE_READ_INTERVAL_MS, `left after ${alone.at} ms`);

    // Others present the whole time and silent: never leaves.
    assert.equal((await simulateLightMeetings({ pane: () => 4, maxPolls: 4 * 180 })).poll, null);

    // Others leave after 10 minutes of a silent meeting: leaves as alone within a few minutes of that.
    const left = ended(await simulateLightMeetings({ pane: (now) => (now < 10 * MINUTE ? 4 : 1), maxPolls: 200 }));
    assert.equal(left.reason, 'alone-in-meeting');
    assert.ok(left.at < 10 * MINUTE + (ALONE_BOUND + 1) * PEOPLE_READ_INTERVAL_MS);
});

// ─── a VP left alone after a conversation (#1126) ───────────────────────────

test('a VP left alone right after a conversation leaves a few minutes after the last speech, not after the activity window', async () => {
    // The others talk until they leave at 20 min; the badge is missing all meeting.
    const leaveAt = 20 * MINUTE;
    const result = ended(
        await simulateLightMeetings({
            pane: (now) => (now < leaveAt ? 3 : 1),
            lastSpeechAt: (now) => Math.min(now, leaveAt - 5_000),
            maxPolls: 400,
        }),
    );
    assert.equal(result.reason, 'alone-in-meeting');
    // Two quiet minutes, then pollsBeforeEnd pane reads about a minute apart.
    assert.ok(result.at - leaveAt <= 5 * MINUTE, `left ${(result.at - leaveAt) / 1000} s after the others`);
    assert.ok(result.at - leaveAt >= 2 * MINUTE, 'not before two quiet minutes and the reads after them');
});

test('when the badge goes as the others leave, the People pane is read at once and the VP leaves within about three minutes (#1126)', async () => {
    // The badge shows the others until they leave at 20 min, then is gone; the
    // last speech is a goodbye just before.
    const leaveAt = 20 * MINUTE;
    const result = ended(
        await simulateLightMeetings({
            badge: (now) => (now < leaveAt ? 2 : null),
            pane: (now) => (now < leaveAt ? 2 : 1),
            lastSpeechAt: (now) => Math.min(now, leaveAt - 5_000),
            maxPolls: 400,
        }),
    );
    assert.equal(result.reason, 'alone-in-meeting');
    // Read when the badge went, then pollsBeforeEnd - 1 more reads about a minute apart.
    assert.ok(result.at - leaveAt <= 3 * MINUTE, `left ${(result.at - leaveAt) / 1000} s after the others`);
    // While the badge was readable the pane stayed closed.
    assert.ok(result.paneReads <= ALONE_BOUND + 1, `${result.paneReads} pane reads`);
});

test('a badge that goes while the others stay keeps the VP in the meeting', async () => {
    // A content share hides the badge at 20 min; the others stay, and talk with pauses.
    const result = await simulateLightMeetings({
        badge: (now) => (now < 20 * MINUTE ? 3 : null),
        pane: () => 3,
        lastSpeechAt: (now) => now - (now % (5 * MINUTE)),
        maxPolls: 4 * 180,
    });
    assert.equal(result.poll, null);
});

test('in a conversation with pauses the VP stays, and the pane is read at most once every three minutes', async () => {
    // Somebody speaks every 4 minutes for four hours.
    const result = await simulateLightMeetings({
        pane: () => 5,
        lastSpeechAt: (now) => now - (now % (4 * MINUTE)),
        maxPolls: 4 * 180,
    });
    assert.equal(result.poll, null);
    assert.ok(result.paneReads <= 240 / 3 + 1, `${result.paneReads} pane reads in 240 minutes`);
});

test('with no People count at all, the VP still leaves a silent meeting on the unreadable bounds (the #540 guard)', async () => {
    const { PARTICIPANT_ACTIVITY_WINDOW_MS } = await import('./meeting-liveness.js');
    const { maxSuppressedPolls, pollsBeforeEndMissing, pollMs } = DEFAULT_ATTENDEE_WATCHDOG_CONFIG;
    const lastSpeech = 20 * MINUTE;
    const result = ended(
        await simulateLightMeetings({
            pane: () => null,
            lastSpeechAt: (now) => Math.min(now, lastSpeech),
            maxPolls: 1000,
        }),
    );
    assert.equal(result.trigger, 'attendee-badge-missing');
    const bound = lastSpeech + PARTICIPANT_ACTIVITY_WINDOW_MS + (maxSuppressedPolls + pollsBeforeEndMissing) * pollMs;
    assert.ok(Math.abs(result.at - bound) <= pollMs, `left at ${result.at} ms, bound ${bound} ms`);
});

// ─── the consent flow reads the People pane too (#1126, 2026-12-30) ─────────

test('a VP left alone leaves within a few minutes when the consent flow takes the pane reads', async () => {
    // Measured on light-meetings: the badge is missing all meeting, the consent
    // flow reads the People pane every ~70 s and its tick lands just before the
    // watchdog's, so every read is the consent flow's. The others leave at 10 min.
    const leaveAt = 10 * MINUTE;
    for (const consentPhaseMs of [0, 1000, 5000, 9000]) {
        const result = ended(
            await simulateLightMeetings({
                pane: (now) => (now < leaveAt ? 2 : 1),
                lastSpeechAt: (now) => Math.min(now, leaveAt - 30_000),
                consentPhaseMs,
                maxPolls: 4 * 180,
            }),
        );
        assert.equal(result.reason, 'alone-in-meeting');
        assert.ok(result.at - leaveAt <= 5 * MINUTE, `phase ${consentPhaseMs}: left ${(result.at - leaveAt) / 1000} s after the others`);
    }
});

test('with the consent flow reading the pane, a VP with others present stays', async () => {
    for (const consentPhaseMs of [0, 5000]) {
        const result = await simulateLightMeetings({ pane: () => 2, consentPhaseMs, maxPolls: 4 * 180 });
        assert.equal(result.poll, null);
    }
});

test('one People pane reading of one does not end the meeting while others are back on the next', async () => {
    // A single reading of one (a re-render between two attendees' seats), then others again.
    let reads = 0;
    const result = await simulateLightMeetings({
        pane: () => {
            reads += 1;
            return reads === 3 ? 1 : 3;
        },
        consentPhaseMs: 0,
        maxPolls: 4 * 180,
    });
    assert.equal(result.poll, null);
});

// ─── post-meeting screens ───────────────────────────────────────────────────

test('Teams post-meeting screens are recognised from their text or URL', async () => {
    const { postMeetingScreenMatch } = await import('./teams.js');
    const inMeeting = 'https://teams.microsoft.com/light-meetings/launch?lightExperience=true';
    for (const text of [
        'You left the meeting\nRejoin',
        "You've left the meeting",
        'The meeting has ended',
        'This meeting has ended.',
        'The organizer has ended the meeting',
        'Strahan, Bob ended the meeting for everyone',
        'Meeting ended\nHow was the call quality?',
        'Call ended',
        "You've been removed from this meeting",
        'Someone removed you from the meeting',
        'Your call has ended',
        'Youve been removed from this meeting',
    ]) {
        assert.ok(postMeetingScreenMatch(inMeeting, text), text);
    }
    assert.match(postMeetingScreenMatch('https://teams.microsoft.com/v2/postmeeting?x=1', '') ?? '', /^url:/);
});

test('ordinary in-meeting text is not taken for a post-meeting screen', async () => {
    const { postMeetingScreenMatch } = await import('./teams.js');
    const inMeeting = 'https://teams.microsoft.com/light-meetings/launch?lightExperience=true';
    for (const text of [
        'Chat\nPeople\nRaise\nView\nMore\nCamera\nMic\nLeave',
        'In this meeting (2)\nStrahan, Bob\nOrganizer',
        'Leave the meeting?',
        'The meeting ended up running long last week, see the notes',
        'Waiting for others to join',
    ]) {
        assert.equal(postMeetingScreenMatch(inMeeting, text), null, text);
    }
});

test('the post-meeting check leaves the chat, the People pane and the captions out of the text it reads', async () => {
    const { TEAMS_END_SCREEN_EXCLUDED_SELECTORS, TEAMS_END_SCREEN_MAX_CHARS } = await import('./teams.js');
    const { TEAMS_PEOPLE_TREE_SELECTOR } = await import('./teams-people-pane.js');
    const { TEAMS_CAPTIONS } = await import('./caption-platforms.js');
    for (const selector of ['#chat-pane-list', '[data-tid="ckeditor"]', TEAMS_PEOPLE_TREE_SELECTOR, ...TEAMS_CAPTIONS.rootSelectors]) {
        assert.ok(TEAMS_END_SCREEN_EXCLUDED_SELECTORS.includes(selector), selector);
    }
    // Not just the first few thousand characters: an open chat used to push a notice out of the read.
    assert.ok(TEAMS_END_SCREEN_MAX_CHARS >= 50_000);
});

test('the post-meeting text read leaves out the chat and the captions, and reads past a long chat', async () => {
    const { teamsEndScreenTextInPage, postMeetingScreenMatch, TEAMS_END_SCREEN_EXCLUDED_SELECTORS, TEAMS_END_SCREEN_MAX_CHARS,
        TEAMS_END_SCREEN_PHRASE_MAX_CHARS, TEAMS_END_SCREEN_MAX_TEXT_NODES } = await import('./teams.js');
    // A stand-in for the page: body.innerText is the whole visible text, and
    // each excluded area's innerText is a part of it.
    const chat = Array.from({ length: 60 }, (_, i) => `LMA - Bob: consent notice line ${i} for this meeting`).join('\n') +
        '\nStrahan, Bob: I think the meeting has ended for the others';
    const captions = 'Strahan, Bob: the call has ended, thanks everyone';
    const areas: Record<string, string> = { '#chat-pane-list': chat, '[data-tid="closed-caption-v2-window-wrapper"]': captions };
    // The areas' own innerText is given edges unlike the body's (a leading and
    // trailing line break, and a run of blank lines between the chat's lines),
    // so taking it out as one string would leave it in place.
    areas['#chat-pane-list'] = `\n${chat.split('\n').join('\n\n')}\n`;
    areas['[data-tid="closed-caption-v2-window-wrapper"]'] = `  ${captions}\n\n`;
    const run = (banner: string) => {
        const body = `Chat\nPeople\nLeave\n${chat}\n${captions}\n${banner}`;
        const g = globalThis as unknown as Record<string, unknown>;
        g.document = {
            body: { innerText: body },
            querySelectorAll: (selector: string) => (areas[selector] ? [{ innerText: areas[selector] }] : []),
        };
        g.window = { location: { href: 'https://teams.microsoft.com/light-meetings/launch?lightExperience=true' } };
        try {
            const screen = teamsEndScreenTextInPage({
                excluded: TEAMS_END_SCREEN_EXCLUDED_SELECTORS,
                maxChars: TEAMS_END_SCREEN_MAX_CHARS,
                maxNodeChars: TEAMS_END_SCREEN_PHRASE_MAX_CHARS,
                maxNodes: TEAMS_END_SCREEN_MAX_TEXT_NODES,
            });
            return postMeetingScreenMatch(screen.url, screen.text);
        } finally {
            delete g.document;
            delete g.window;
        }
    };
    assert.ok(chat.length > 3000);
    // Participants saying it in the chat or the captions does not end the session.
    assert.equal(run(''), null);
    // Teams' own notice after a long chat does.
    assert.equal(run('The organizer has ended the meeting'), 'text:The organizer has ended the meeting');
});

test('a meeting title or a notification that only contains an end-of-meeting phrase is not a post-meeting screen', async () => {
    const { postMeetingScreenMatch } = await import('./teams.js');
    const inMeeting = 'https://teams.microsoft.com/light-meetings/launch?lightExperience=true';
    for (const line of [
        'Retro: the call has ended - what next?',
        'Postmortem - the meeting has ended early',
        'Weekly sync (Meeting ended notes)',
        'Alex: you left the meeting notes open',
        'Reminder: The meeting has ended for the day, the next one is at 3',
        'Strahan, Bob has ended the meeting recording',
    ]) {
        // Neither as a line of the page nor as a text node of its own.
        assert.equal(postMeetingScreenMatch(inMeeting, `Chat\nPeople\n${line}\nLeave`), null, line);
        assert.equal(postMeetingScreenMatch(inMeeting, 'Chat', [line]), null, line);
    }
});

test('an end-of-meeting phrase on a line or text node of its own is recognised', async () => {
    const { postMeetingScreenMatch } = await import('./teams.js');
    const inMeeting = 'https://teams.microsoft.com/light-meetings/launch?lightExperience=true';
    assert.equal(postMeetingScreenMatch(inMeeting, 'Rejoin\n  The meeting has ended.  \nDismiss'), 'text:The meeting has ended.');
    // innerText runs an inline heading into its button; the text node is still whole.
    assert.equal(postMeetingScreenMatch(inMeeting, 'The meeting has endedRejoin'), null);
    assert.equal(postMeetingScreenMatch(inMeeting, 'The meeting has endedRejoin', ['The meeting has ended', 'Rejoin']), 'text:The meeting has ended');
});

test('end-of-meeting text ends the session only when two consecutive polls see it; a post-meeting URL ends it at once', async () => {
    const { PostMeetingScreenConfirmation } = await import('./teams.js');
    // A notification that is nothing but the words, seen on one poll, then gone.
    const toast = new PostMeetingScreenConfirmation();
    assert.equal(toast.observe(null), null);
    assert.equal(toast.observe('text:The call has ended'), 'confirming');
    assert.equal(toast.observe(null), null);
    assert.equal(toast.observe('text:The call has ended'), 'confirming');
    assert.equal(toast.observe(null), null);
    // Teams' end screen stays: the second poll ends the session.
    const screen = new PostMeetingScreenConfirmation();
    assert.equal(screen.observe('text:The meeting has ended'), 'confirming');
    assert.equal(screen.observe('text:The meeting has ended'), 'end');
    // The URL is unambiguous.
    assert.equal(new PostMeetingScreenConfirmation().observe('url:https://teams.microsoft.com/v2/postmeeting'), 'end');
});

test("Teams' end screen ends the session within two polls; a notification of one poll does not", async () => {
    const { teamsEndScreenTextInPage, postMeetingScreenMatch, PostMeetingScreenConfirmation, TEAMS_END_SCREEN_EXCLUDED_SELECTORS,
        TEAMS_END_SCREEN_MAX_CHARS, TEAMS_END_SCREEN_PHRASE_MAX_CHARS, TEAMS_END_SCREEN_MAX_TEXT_NODES } = await import('./teams.js');
    const inMeetingUrl = 'https://teams.microsoft.com/light-meetings/launch?lightExperience=true';
    const inMeeting = { url: inMeetingUrl, nodes: ['Weekly sync: the call has ended?', 'Chat', 'People', 'Leave'] };
    const withToast = { url: inMeetingUrl, nodes: [...inMeeting.nodes, 'The call has ended'] };
    // The end screen as the light-meetings client renders it: the heading inline beside its buttons.
    const endScreen = { url: inMeetingUrl, nodes: ['The meeting has ended', 'Rejoin', 'Dismiss'] };
    // One poll's read of a stand-in page: text nodes, and body.innerText with each run of nodes on one line.
    const poll = (page: { url: string; nodes: string[] }) => {
        const g = globalThis as unknown as Record<string, unknown>;
        const textNodes = page.nodes.map((value) => ({ nodeValue: value, parentElement: { getClientRects: () => [{}], closest: () => null } }));
        g.NodeFilter = { SHOW_TEXT: 4 };
        g.document = {
            body: { innerText: page.nodes.join('') },
            querySelectorAll: () => [],
            createTreeWalker: () => {
                let i = 0;
                return { nextNode: () => textNodes[i++] ?? null };
            },
        };
        g.window = { location: { href: page.url } };
        try {
            const screen = teamsEndScreenTextInPage({
                excluded: TEAMS_END_SCREEN_EXCLUDED_SELECTORS,
                maxChars: TEAMS_END_SCREEN_MAX_CHARS,
                maxNodeChars: TEAMS_END_SCREEN_PHRASE_MAX_CHARS,
                maxNodes: TEAMS_END_SCREEN_MAX_TEXT_NODES,
            });
            return postMeetingScreenMatch(screen.url, screen.text, screen.nodes);
        } finally {
            delete g.document;
            delete g.window;
            delete g.NodeFilter;
        }
    };
    const watchdog = new PostMeetingScreenConfirmation();
    const actions = [inMeeting, withToast, inMeeting, inMeeting, endScreen, endScreen].map((page) => watchdog.observe(poll(page)));
    assert.deepEqual(actions, [null, 'confirming', null, null, 'confirming', 'end']);
    // A hidden or excluded node is not read.
    const g = globalThis as unknown as Record<string, unknown>;
    g.NodeFilter = { SHOW_TEXT: 4 };
    g.document = {
        body: { innerText: '' },
        querySelectorAll: () => [],
        createTreeWalker: () => {
            const nodes = [
                { nodeValue: 'The meeting has ended', parentElement: { getClientRects: () => [], closest: () => null } },
                { nodeValue: 'The call has ended', parentElement: { getClientRects: () => [{}], closest: () => ({}) } },
                // Rendered, but visibility: hidden or fully transparent.
                {
                    nodeValue: 'Call ended',
                    parentElement: { getClientRects: () => [{}], closest: () => null, checkVisibility: () => false },
                },
            ];
            let i = 0;
            return { nextNode: () => nodes[i++] ?? null };
        },
    };
    g.window = { location: { href: inMeetingUrl } };
    try {
        const screen = teamsEndScreenTextInPage({
            excluded: TEAMS_END_SCREEN_EXCLUDED_SELECTORS,
            maxChars: TEAMS_END_SCREEN_MAX_CHARS,
            maxNodeChars: TEAMS_END_SCREEN_PHRASE_MAX_CHARS,
            maxNodes: TEAMS_END_SCREEN_MAX_TEXT_NODES,
        });
        assert.deepEqual(screen.nodes, []);
    } finally {
        delete g.document;
        delete g.window;
        delete g.NodeFilter;
    }
});
