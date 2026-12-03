import Foundation

/// The opt-in "stop recording after N minutes of silence" timer (issue #757).
///
/// Pure and Foundation-only, so it is tested by `--selftest`
/// (SilenceAutoStopSelfTest.swift) and also builds where the rest of the app
/// does not. The Windows client's Engine/SilenceAutoStop.cs is the same logic
/// and its self-test checks the same cases.
///
/// The controller feeds it, once a second, the level of what each capture
/// source delivered that second (StereoMixer.onMeter; see `reading`).
/// "Silence" means BOTH channels stayed below `rmsThreshold` for the whole
/// timeout; one reading at or above it on either channel starts the window
/// again. A source that delivered nothing is silent (Windows loopback delivers
/// nothing while nothing plays). Only a second in which NEITHER source
/// delivered anything holds the timer, since nothing was heard to judge.
/// Paused time does not count: while paused the timer is held at zero, so a
/// resumed recording gets a full window. `warningLead` seconds before the
/// deadline it starts a warning, which ends on sound, on pause, or on
/// `keepRecording()`. At the deadline it reports `.timedOut` once; the caller
/// then performs the normal Stop.
///
/// Time comes from an injected monotonic clock (seconds). The step between two
/// readings is capped at `maxStep`, so a gap in the readings (the machine
/// slept, the mixer stalled) can never count as minutes of silence at once.
struct SilenceAutoStop {
    /// RMS level, in linear full-scale units over the mixer's ~1 s window, below
    /// which a channel counts as silent: 0.01, about -40 dBFS.
    ///
    /// Why this value. The panel's level bars draw RMS x 3, so 0.01 fills 3% of
    /// the bar, which reads as empty; the CLI's 10-cell meter lights its first
    /// cell only at 0.033. Speech over a one-second window, from a laptop mic or
    /// played by a meeting app, is typically -30 to -15 dBFS (0.03 to 0.18), so
    /// even quiet talk is well above it, and a single loud second resets the
    /// timer. The comfort noise Zoom, Teams and Meet play while nobody talks,
    /// and the self-noise of a quiet room through a laptop mic, are typically
    /// -60 to -50 dBFS (0.001 to 0.003); a fan or air conditioning picked up
    /// with automatic gain is around -45 dBFS (0.006). All of those are below
    /// it. These are typical published levels, not measurements of this app. A
    /// room louder than the threshold simply never times out, which is the
    /// behaviour without this feature. A muted channel reports 0.
    static let rmsThreshold: Float = 0.01
    /// The timeouts the Settings pickers offer, in minutes.
    static let timeoutChoices = [5, 10, 15, 30]
    /// The timeout a newly enabled setting starts with.
    static let defaultMinutes = 10
    /// Longest accepted timeout; larger values are clamped to it.
    static let maxMinutes = 240
    /// How long before the deadline the warning starts (at most; see warningLead).
    static let maxWarningLead: TimeInterval = 60
    /// Longest step between two readings that is counted.
    static let maxStep: TimeInterval = 5

    enum Event: Equatable {
        case none
        /// The warning begins: the recording stops in `secondsLeft` unless sound
        /// returns or the user keeps it going.
        case warningStarted(secondsLeft: Int)
        /// The warning continues, with the time left.
        case countdown(secondsLeft: Int)
        /// The warning ended (sound returned, paused, or Keep recording).
        case warningCleared
        /// The whole timeout was silent: stop the recording. Reported once.
        case timedOut
    }

    /// One second of captured audio: each channel's RMS (0 for a channel whose
    /// source delivered nothing) and whether either source delivered anything.
    struct Reading: Equatable {
        var meetingRMS: Float
        var micRMS: Float
        var hasAudio: Bool
    }

    /// The reading for one second from the sum of squares and the sample count
    /// each source delivered.
    static func reading(meetingSumSq: Double, meetingFrames: Int, micSumSq: Double, micFrames: Int) -> Reading {
        func rms(_ sumSq: Double, _ frames: Int) -> Float {
            frames > 0 ? Float((sumSq / Double(frames)).squareRoot()) : 0
        }
        return Reading(meetingRMS: rms(meetingSumSq, meetingFrames), micRMS: rms(micSumSq, micFrames),
                       hasAudio: meetingFrames > 0 || micFrames > 0)
    }

    /// The timeout in minutes (0 = off).
    let minutes: Int
    let timeout: TimeInterval
    /// One minute, or half the timeout when that is shorter.
    let warningLead: TimeInterval
    private let clock: () -> TimeInterval

    /// Silent, unpaused seconds counted so far.
    private(set) var silentSeconds: TimeInterval = 0
    private(set) var isWarning = false
    private(set) var hasFired = false
    private var lastReading: TimeInterval?

    init(minutes: Int, clock: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) {
        self.minutes = Self.normalizedMinutes(minutes)
        timeout = TimeInterval(self.minutes * 60)
        warningLead = min(Self.maxWarningLead, timeout / 2)
        self.clock = clock
    }

    var isEnabled: Bool { timeout > 0 }

    /// Whole seconds until the recording stops, rounded up.
    var secondsLeft: Int { max(0, Int((timeout - silentSeconds).rounded(.up))) }

    /// Below the threshold. A NaN level is not silent, so bad data never stops
    /// a recording.
    static func isSilent(_ rms: Float) -> Bool { rms < rmsThreshold }

    static func normalizedMinutes(_ minutes: Int) -> Int { minutes <= 0 ? 0 : min(minutes, maxMinutes) }

    /// A launch value (--auto-stop-silence / LMA_AUTO_STOP_SILENCE): whole
    /// minutes, "0" or "off" for off. nil for an empty or invalid value.
    static func parseMinutes(_ text: String) -> Int? {
        let t = text.trimmingCharacters(in: .whitespaces).lowercased()
        if t == "off" { return 0 }
        guard let m = Int(t) else { return nil }
        return normalizedMinutes(m)
    }

    /// "1 minute" / "10 minutes".
    static func describe(minutes: Int) -> String { minutes == 1 ? "1 minute" : "\(minutes) minutes" }

    /// The reason shown and logged when the timer stops a recording.
    static func stopReason(minutes: Int) -> String {
        "Stopped automatically after \(describe(minutes: minutes)) of silence."
    }

    /// The countdown text the panels show during the warning.
    static func warningText(secondsLeft: Int) -> String {
        "No audio detected. Recording stops in \(secondsLeft) s."
    }

    /// One second's reading (see `reading`).
    mutating func observe(_ r: Reading, paused: Bool) -> Event {
        observe(meetingRMS: r.meetingRMS, micRMS: r.micRMS, paused: paused, hasAudio: r.hasAudio)
    }

    /// One level reading. `paused` holds the timer at zero. `hasAudio` false
    /// means neither source delivered any audio, so there was nothing to judge:
    /// that time is neither counted nor resets the window.
    mutating func observe(meetingRMS: Float, micRMS: Float, paused: Bool, hasAudio: Bool = true) -> Event {
        guard isEnabled, !hasFired else { return .none }
        let now = clock()
        let step = lastReading.map { min(max(0, now - $0), Self.maxStep) } ?? 0
        lastReading = now
        if paused { return restart() }
        guard hasAudio else { return .none }
        guard Self.isSilent(meetingRMS), Self.isSilent(micRMS) else {
            return restart()
        }
        silentSeconds += step
        if silentSeconds >= timeout {
            hasFired = true
            isWarning = false
            return .timedOut
        }
        guard silentSeconds >= timeout - warningLead else { return .none }
        if isWarning { return .countdown(secondsLeft: secondsLeft) }
        isWarning = true
        return .warningStarted(secondsLeft: secondsLeft)
    }

    /// The user chose Keep recording: a full window starts again.
    mutating func keepRecording() -> Event {
        guard isEnabled, !hasFired else { return .none }
        return restart()
    }

    private mutating func restart() -> Event {
        silentSeconds = 0
        guard isWarning else { return .none }
        isWarning = false
        return .warningCleared
    }
}
