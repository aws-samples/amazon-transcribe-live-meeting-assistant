import Foundation

/// `--selftest` cases for the auto-stop-after-silence timer (SilenceAutoStop.swift),
/// as (name, got, want). Foundation-only, like ConsentSelfTest. The Windows
/// client's SilenceAutoStop.SelfTestCases() checks the same behaviour.
enum SilenceAutoStopSelfTest {
    private final class FakeClock {
        var now: TimeInterval = 1000
    }

    static func cases() -> [(String, String, String)] {
        var out: [(String, String, String)] = []
        func check(_ name: String, _ got: String, _ want: String) { out.append((name, got, want)) }

        func describe(_ e: SilenceAutoStop.Event) -> String {
            switch e {
            case .none: return "none"
            case .warningStarted(let s): return "warn:\(s)"
            case .countdown(let s): return "countdown:\(s)"
            case .warningCleared: return "cleared"
            case .timedOut: return "timedOut"
            }
        }

        /// Feeds `seconds` one-second readings and returns the non-`none` events.
        func feed(_ timer: inout SilenceAutoStop, _ clock: FakeClock, seconds: Int,
                  meeting: Float = 0, mic: Float = 0, paused: Bool = false) -> [String] {
            var events: [String] = []
            for _ in 0..<seconds {
                clock.now += 1
                let e = timer.observe(meetingRMS: meeting, micRMS: mic, paused: paused)
                if e != .none { events.append(describe(e)) }
            }
            return events
        }

        func make(_ minutes: Int) -> (SilenceAutoStop, FakeClock) {
            let clock = FakeClock()
            var timer = SilenceAutoStop(minutes: minutes, clock: { clock.now })
            _ = timer.observe(meetingRMS: 0, micRMS: 0, paused: false)   // first reading: the baseline
            return (timer, clock)
        }

        // Off by default: 0 minutes never warns or stops.
        do {
            var (t, c) = make(0)
            check("off: never warns or stops", feed(&t, c, seconds: 4000).joined(separator: ","), "")
            check("off: not enabled", "\(t.isEnabled)", "false")
        }

        // A 5-minute timeout: warning 60 s before, stop at 300 s of silence.
        do {
            var (t, c) = make(5)
            check("5 min: nothing before the warning", feed(&t, c, seconds: 239).joined(separator: ","), "")
            check("5 min: warning starts 60 s before", feed(&t, c, seconds: 1).joined(separator: ","), "warn:60")
            check("5 min: countdown follows", feed(&t, c, seconds: 2).joined(separator: ","),
                  "countdown:59,countdown:58")
            let last = feed(&t, c, seconds: 58)
            check("5 min: times out at 300 s", last.last ?? "", "timedOut")
            check("5 min: times out once", feed(&t, c, seconds: 30).joined(separator: ","), "")
        }

        // Sound on either channel restarts the window.
        do {
            var (t, c) = make(5)
            _ = feed(&t, c, seconds: 200)
            _ = feed(&t, c, seconds: 1, mic: 0.05)
            check("mic sound restarts the window", "\(t.silentSeconds)", "0.0")
            _ = feed(&t, c, seconds: 200)
            _ = feed(&t, c, seconds: 1, meeting: 0.02)
            check("meeting sound restarts the window", "\(t.silentSeconds)", "0.0")
            check("no stop while sound keeps returning", "\(t.hasFired)", "false")
        }

        // Below-threshold levels (comfort noise, a quiet room) still count as silence.
        do {
            var (t, c) = make(5)
            let events = feed(&t, c, seconds: 300, meeting: 0.003, mic: 0.006)
            check("comfort noise below the threshold counts as silence", events.last ?? "", "timedOut")
            check("threshold is 0.01 RMS", "\(SilenceAutoStop.rmsThreshold)", "0.01")
            check("exactly the threshold is sound", "\(SilenceAutoStop.isSilent(0.01))", "false")
            check("NaN level is not silence", "\(SilenceAutoStop.isSilent(Float.nan))", "false")
        }

        // Sound during the warning clears it.
        do {
            var (t, c) = make(5)
            _ = feed(&t, c, seconds: 250)
            check("sound during the warning clears it",
                  feed(&t, c, seconds: 1, meeting: 0.2).joined(separator: ","), "cleared")
            check("after clearing, a full window again", feed(&t, c, seconds: 239).joined(separator: ","), "")
        }

        // Keep recording resets the timer.
        do {
            var (t, c) = make(5)
            _ = feed(&t, c, seconds: 270)
            check("keep recording clears the warning", describe(t.keepRecording()), "cleared")
            check("keep recording restarts the window", "\(t.secondsLeft)", "300")
            check("after keep recording, warning again 240 s on",
                  feed(&t, c, seconds: 240).joined(separator: ","), "warn:60")
        }
        do {
            var (t, c) = make(5)
            _ = feed(&t, c, seconds: 100)
            check("keep recording with no warning: no event", describe(t.keepRecording()), "none")
            check("keep recording with no warning still restarts", "\(t.secondsLeft)", "300")
        }

        // Paused time does not count, and pausing clears a warning.
        do {
            var (t, c) = make(5)
            _ = feed(&t, c, seconds: 200)
            check("paused time does not count",
                  feed(&t, c, seconds: 3600, paused: true).joined(separator: ","), "")
            check("resume starts a full window", "\(t.secondsLeft)", "300")
            _ = feed(&t, c, seconds: 250)
            check("pausing during the warning clears it",
                  feed(&t, c, seconds: 1, paused: true).joined(separator: ","), "cleared")
        }

        // Readings from captured audio: a source that delivered nothing is a
        // silent channel; only both delivering nothing means "no audio".
        do {
            let micOnly = SilenceAutoStop.reading(meetingSumSq: 0, meetingFrames: 0,
                                                  micSumSq: 0.0001 * 48000, micFrames: 48000)
            check("reading: no loopback frames, mic frames → has audio", "\(micOnly.hasAudio)", "true")
            check("reading: missing channel reads 0", "\(micOnly.meetingRMS)", "0.0")
            check("reading: RMS from sum of squares", String(format: "%.3f", micOnly.micRMS), "0.010")
            let none = SilenceAutoStop.reading(meetingSumSq: 0, meetingFrames: 0, micSumSq: 0, micFrames: 0)
            check("reading: neither source delivered → no audio", "\(none.hasAudio)", "false")
            // Mic delivering quiet frames while loopback delivers none (the meeting
            // app closed its call) times out.
            var (t, c) = make(5)
            let quietMic = SilenceAutoStop.reading(meetingSumSq: 0, meetingFrames: 0,
                                                   micSumSq: 0.003 * 0.003 * 48000, micFrames: 48000)
            var last = ""
            for _ in 0..<300 {
                c.now += 1
                let e = t.observe(quietMic, paused: false)
                if e != .none { last = describe(e) }
            }
            check("mic frames, no loopback frames: counts and times out", last, "timedOut")
        }

        // A second in which neither source delivered anything holds the timer,
        // neither counting nor resetting.
        do {
            var (t, c) = make(5)
            _ = feed(&t, c, seconds: 200)
            var events: [String] = []
            for _ in 0..<600 {
                c.now += 1
                let e = t.observe(meetingRMS: 0, micRMS: 0, paused: false, hasAudio: false)
                if e != .none { events.append(describe(e)) }
            }
            check("no audio drained: no warning or stop", events.joined(separator: ","), "")
            check("no audio drained: the timer holds", "\(t.silentSeconds)", "200.0")
            check("audio again: counting resumes", feed(&t, c, seconds: 40).joined(separator: ","), "warn:60")
        }

        // A gap in the readings (sleep, a stalled mixer) counts at most maxStep.
        do {
            var (t, c) = make(5)
            c.now += 3600
            _ = t.observe(meetingRMS: 0, micRMS: 0, paused: false)
            check("an hour-long gap counts as 5 s", "\(t.silentSeconds)", "5.0")
            c.now -= 10   // a clock that steps back counts nothing
            _ = t.observe(meetingRMS: 0, micRMS: 0, paused: false)
            check("a backwards clock step counts nothing", "\(t.silentSeconds)", "5.0")
        }

        // A 1-minute timeout (launch option for testing): warning at half time.
        do {
            var (t, c) = make(1)
            check("1 min: warning lead is half the timeout", "\(t.warningLead)", "30.0")
            check("1 min: warns at 30 s", feed(&t, c, seconds: 30).last ?? "", "warn:30")
            check("1 min: stops at 60 s", feed(&t, c, seconds: 30).last ?? "", "timedOut")
        }

        // Launch values and the texts.
        check("parse: 10", "\(SilenceAutoStop.parseMinutes("10").map { "\($0)" } ?? "nil")", "10")
        check("parse: off", "\(SilenceAutoStop.parseMinutes("off").map { "\($0)" } ?? "nil")", "0")
        check("parse: 0", "\(SilenceAutoStop.parseMinutes("0").map { "\($0)" } ?? "nil")", "0")
        check("parse: negative is off", "\(SilenceAutoStop.parseMinutes("-5").map { "\($0)" } ?? "nil")", "0")
        check("parse: clamped to 240", "\(SilenceAutoStop.parseMinutes("9999").map { "\($0)" } ?? "nil")", "240")
        check("parse: invalid", "\(SilenceAutoStop.parseMinutes("ten").map { "\($0)" } ?? "nil")", "nil")
        check("parse: empty", "\(SilenceAutoStop.parseMinutes("").map { "\($0)" } ?? "nil")", "nil")
        check("stop reason", SilenceAutoStop.stopReason(minutes: 10),
              "Stopped automatically after 10 minutes of silence.")
        check("stop reason, 1 minute", SilenceAutoStop.stopReason(minutes: 1),
              "Stopped automatically after 1 minute of silence.")
        check("warning text", SilenceAutoStop.warningText(secondsLeft: 42),
              "No audio detected. Recording stops in 42 s.")
        return out
    }
}
