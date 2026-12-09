import Foundation

/// Combines two independent mono float sources (meeting audio + mic) that arrive
/// on separate threads at their own cadence, and emits interleaved 16-bit LE PCM
/// chunks matching the LMA transcriber wire format:
///
///   [ch0_s0][ch1_s0][ch0_s1][ch1_s1]...   (ch0 = meeting, ch1 = mic)
///
/// Both inputs MUST already be resampled to the same target sample rate (done by
/// the capture layer via AVAudioConverter). This class just buffers each channel
/// and, on a fixed cadence, drains the number of frames both channels can supply.
///
/// A source can stop delivering samples altogether (on Windows, WASAPI loopback
/// sends no packets while nothing is rendering to the playback device; the same
/// logic guards the system-audio source here). Short delivery jitter is held
/// back so the channels stay aligned, but once one channel's buffer is more than
/// `stallSeconds` ahead of the other's, the lagging channel is treated as idle
/// and padded with silence up to the leading one. It keeps being padded on every
/// drain until it delivers samples again, so the live channel streams at the
/// normal cadence. When the idle channel resumes, its first samples are
/// front-padded to line up with the other channel's newest ones, so neither
/// channel lags the other by the idle period. A source that is late by more than the threshold
/// and then delivers its backlog at once is handled the same way: its late audio
/// is paired with silence rather than with the other channel's audio of the
/// same moment, and the other channel is then padded too, so alignment is
/// restored at the cost of inserted silence. Each buffer is also capped at `maxBufferSeconds`
/// (oldest samples dropped), so memory stays bounded even if draining stops.
///
/// NOTE: unlike the browser worklet (recording-processor.js) we start the
/// interleave at index 0 — the browser version starts at index 1 and drops the
/// first mic sample. Do not replicate that bug.
final class StereoMixer {
    private let lock = NSLock()
    private var meeting: [Float] = []   // ch0
    private var mic: [Float] = []       // ch1
    private let onChunk: (Data) -> Void
    private var timer: DispatchSourceTimer?
    private let sampleRate: Int
    private let queue = DispatchQueue(label: "lma.mixer")

    /// How far one channel may run ahead of the other before the lagging one is padded with silence.
    static let stallSeconds = 0.3
    /// Hard cap on each channel's buffer; the oldest samples are dropped beyond it.
    static let maxBufferSeconds = 5.0
    private let stallFrames: Int
    private let maxBufferFrames: Int
    /// ch0 / ch1 is being padded with silence until it delivers samples again.
    private var meetingIdle = false
    private var micIdle = false
    /// The buffer-cap message is printed once per channel.
    private var meetingCapLogged = false
    private var micCapLogged = false
    /// Silence frames padded into ch0 / ch1 since the last meter line.
    private var meterMeetingPadded = 0
    private var meterMicPadded = 0

    /// Optional debug tee: the exact interleaved PCM we stream is also written
    /// here so we can verify offline that ch0/Left = system audio and ch1/Right
    /// = mic (not swapped/skewed/garbled) by measuring per-channel RMS.
    var tee: WavTee?
    /// When true, ch1 (mic) is zeroed before interleaving. Toggle via setMicMuted.
    private var micMuted = false
    /// When true, ch0 (system/meeting audio) is zeroed. Toggle via setMeetingMuted.
    private var meetingMuted = false
    /// When true, drain() consumes+discards buffered audio and sends nothing, so
    /// the WS stays open but no PCM flows (pause). Toggle via setPaused.
    private var paused = false
    /// Live WS connection state (for the meter line). While false, produced PCM
    /// is buffered by the socket, not actually sent.
    private var connected = false

    /// Optional per-second level callback for a UI (RMS+peak in [0,1] per channel,
    /// plus link/mute/pause state). Fired on the mixer queue; hop to main in the UI.
    var onLevels: ((_ meetingRMS: Float, _ micRMS: Float, _ connected: Bool, _ paused: Bool) -> Void)?
    /// Once a second, the level of what each SOURCE captured that second, measured
    /// as samples arrive rather than as they are drained (drained frames include
    /// the silence padded into an idle channel, and a short gap is held back, so
    /// they do not show what each source captured). Fired on the mixer queue. Feeds the auto-stop timer (SilenceAutoStop).
    var onMeter: ((SilenceAutoStop.Reading) -> Void)?
    // Captured-audio accumulators for onMeter (a muted channel adds frames, not energy).
    private var capMeetingSumSq: Double = 0
    private var capMeetingFrames = 0
    private var capMicSumSq: Double = 0
    private var capMicFrames = 0

    // --- Level metering (verifies both channels are actually live) ----------
    // Accumulated per drain; summarized ~1×/sec to stdout as a VU-style bar.
    private var meterMeetingPeak: Float = 0
    private var meterMicPeak: Float = 0
    private var meterMeetingSumSq: Double = 0
    private var meterMicSumSq: Double = 0
    private var meterFrames: Int = 0
    private var bytesSent: Int = 0
    private var meterTick = 0
    /// Total interleaved frames emitted (each = one ch0+ch1 sample pair).
    private(set) var framesEmitted: Int = 0

    init(sampleRate: Int, onChunk: @escaping (Data) -> Void) {
        self.sampleRate = sampleRate
        self.onChunk = onChunk
        self.stallFrames = Int(Double(sampleRate) * Self.stallSeconds)
        self.maxBufferFrames = Int(Double(sampleRate) * Self.maxBufferSeconds)
    }

    func appendMeeting(_ samples: [Float]) {
        let sumSq = Self.sumOfSquares(samples)
        lock.lock()
        // Captured-audio accumulators (onMeter / SilenceAutoStop) count what the
        // source delivered; the buffer cap below trims only the buffer.
        capMeetingFrames += samples.count
        if !meetingMuted { capMeetingSumSq += sumSq }
        meeting.append(contentsOf: samples)
        let firstCap = trimToCap(&meeting, logged: &meetingCapLogged)
        lock.unlock()
        if firstCap { logCap("system audio (ch0)") }
    }

    func appendMic(_ samples: [Float]) {
        let sumSq = Self.sumOfSquares(samples)
        lock.lock()
        capMicFrames += samples.count
        if !micMuted { capMicSumSq += sumSq }
        mic.append(contentsOf: samples)
        let firstCap = trimToCap(&mic, logged: &micCapLogged)
        lock.unlock()
        if firstCap { logCap("mic (ch1)") }
    }

    private static func sumOfSquares(_ samples: [Float]) -> Double {
        var s: Double = 0
        for x in samples { s += Double(x) * Double(x) }
        return s
    }

    /// Keep the newest `maxBufferSeconds` of `buffer`. Call with `lock` held.
    /// Returns true the first time the cap trips for that channel.
    private func trimToCap(_ buffer: inout [Float], logged: inout Bool) -> Bool {
        let excess = buffer.count - maxBufferFrames
        guard excess > 0 else { return false }
        buffer.removeFirst(excess)
        let first = !logged
        logged = true
        return first
    }

    private func logCap(_ channel: String) {
        print("⚠️  \(channel) buffer reached its \(Int(Self.maxBufferSeconds))s cap; dropping the oldest audio (logged once)")
    }

    /// Frames currently buffered per channel (self-test seam).
    var bufferedFrames: (meeting: Int, mic: Int) {
        lock.lock(); defer { lock.unlock() }
        return (meeting.count, mic.count)
    }

    /// Mute/unmute the mic channel (ch1). When muted we still consume mic frames
    /// (so the channels stay time-aligned) but zero them before interleaving.
    func setMicMuted(_ muted: Bool) {
        lock.lock(); micMuted = muted; lock.unlock()
        print(muted ? "🔇 mic muted (ch1 will stream silence)" : "🎙️  mic unmuted")
    }

    /// Mute/unmute the meeting/system channel (ch0). Same approach as mic mute:
    /// frames are still consumed to keep alignment, but zeroed before interleave.
    func setMeetingMuted(_ muted: Bool) {
        lock.lock(); meetingMuted = muted; lock.unlock()
        print(muted ? "🔇 system audio muted (ch0 will stream silence)" : "🔊 system audio unmuted")
    }

    /// Pause/resume streaming. While paused we keep the WS open but drop buffered
    /// audio instead of sending it, so the server sees a gap rather than a stop.
    func setPaused(_ p: Bool) {
        lock.lock(); paused = p; lock.unlock()
        print(p ? "⏸  paused (no audio sent)" : "▶️  resumed")
    }

    var isMicMuted: Bool { lock.lock(); defer { lock.unlock() }; return micMuted }
    var isMeetingMuted: Bool { lock.lock(); defer { lock.unlock() }; return meetingMuted }
    var isPaused: Bool { lock.lock(); defer { lock.unlock() }; return paused }

    /// Update live WS connection state shown in the meter line.
    func setConnected(_ c: Bool) {
        lock.lock(); connected = c; lock.unlock()
    }

    /// Flush interleaved PCM every ~100 ms (matches the server's BlockStream size).
    func start() {
        let t = DispatchSource.makeTimerSource(queue: queue)
        t.schedule(deadline: .now() + .milliseconds(100), repeating: .milliseconds(100))
        var ticks = 0
        t.setEventHandler { [weak self] in
            guard let self = self else { return }
            self.drain()
            ticks += 1
            if ticks % 10 == 0 { self.logMeter() } // ~1×/sec
        }
        t.resume()
        timer = t
    }

    func stop() {
        timer?.cancel()
        timer = nil
        drain(final: true) // flush remainder, padding the shorter channel with silence
    }

    /// One drain pass; the timer calls this every 100 ms (internal so the
    /// self-tests can drive it). `final` pads any gap, however short, so the
    /// last buffered audio is sent rather than discarded.
    func drain(final: Bool = false) {
        lock.lock()
        // A channel that has delivered samples since the last drain is live again.
        let meetingResumed = meetingIdle && !meeting.isEmpty
        let micResumed = micIdle && !mic.isEmpty
        if !meeting.isEmpty { meetingIdle = false }
        if !mic.isEmpty { micIdle = false }

        var gap = mic.count - meeting.count
        // A source resuming after idle delivers its newest audio, part way
        // through the drain interval: pad its front, so that audio lines up
        // with the other channel's newest samples rather than older ones.
        if meetingResumed && gap > 0 {
            meeting.insert(contentsOf: [Float](repeating: 0, count: gap), at: 0)
            meterMeetingPadded += gap
            gap = 0
        } else if micResumed && gap < 0 {
            mic.insert(contentsOf: [Float](repeating: 0, count: -gap), at: 0)
            meterMicPadded += -gap
            gap = 0
        }

        // Hold back short gaps so the channels stay aligned. A gap beyond the
        // stall threshold means the lagging source is idle (e.g. WASAPI loopback
        // with nothing playing), so pad it with silence up to the leading
        // channel, and keep padding it until it delivers again. Only a channel
        // that delivered nothing is marked idle: one that is merely behind (a
        // late burst on the other side) is padded once and then held back as
        // jitter again.
        if gap > 0 && (final || meetingIdle || gap > stallFrames) {
            meetingIdle = !final && meeting.isEmpty
            meeting.append(contentsOf: [Float](repeating: 0, count: gap))
            meterMeetingPadded += gap
        } else if gap < 0 && (final || micIdle || -gap > stallFrames) {
            micIdle = !final && mic.isEmpty
            mic.append(contentsOf: [Float](repeating: 0, count: -gap))
            meterMicPadded += -gap
        }

        let n = min(meeting.count, mic.count)
        guard n > 0 else { lock.unlock(); return }
        let m = Array(meeting.prefix(n))
        let k = Array(mic.prefix(n))
        meeting.removeFirst(n)
        mic.removeFirst(n)
        let micIsMuted = micMuted
        let meetingIsMuted = meetingMuted
        let isPaused = paused
        lock.unlock()

        // Paused: consume the buffered audio (already removed above, padding
        // included) but send nothing, so buffers don't grow unbounded and the
        // server sees silence.
        if isPaused {
            onLevels?(0, 0, connected, true)
            return
        }

        var out = Data(capacity: n * 4) // 2 channels * 2 bytes
        var buf = [Int16](repeating: 0, count: n * 2)
        var mPeak: Float = 0, kPeak: Float = 0
        var mSum: Double = 0, kSum: Double = 0
        for i in 0..<n {
            let ms = meetingIsMuted ? 0 : m[i]  // system-mute: zero ch0, keep alignment
            let ks = micIsMuted ? 0 : k[i]      // mic-mute: zero ch1, keep alignment
            buf[i * 2]     = Self.floatToInt16(ms) // ch0 meeting
            buf[i * 2 + 1] = Self.floatToInt16(ks) // ch1 mic
            let ma = abs(ms), ka = abs(ks)
            if ma > mPeak { mPeak = ma }
            if ka > kPeak { kPeak = ka }
            mSum += Double(ms * ms); kSum += Double(ks * ks)
        }
        buf.withUnsafeBytes { raw in out.append(contentsOf: raw) }
        tee?.append(out)   // debug: mirror exact streamed PCM to local WAV

        // Fold this chunk into the metering accumulators (protected by lock so
        // the summary read is consistent).
        lock.lock()
        if mPeak > meterMeetingPeak { meterMeetingPeak = mPeak }
        if kPeak > meterMicPeak { meterMicPeak = kPeak }
        meterMeetingSumSq += mSum
        meterMicSumSq += kSum
        meterFrames += n
        bytesSent += out.count
        framesEmitted += n
        lock.unlock()

        onChunk(out)
    }

    /// Print a one-line VU meter for both channels ~1×/sec. Lets you confirm at
    /// a glance that ch0 (meeting/system) and ch1 (mic) are BOTH live and not
    /// swapped. A silent channel means its source delivered only silence, or
    /// nothing at all, in which case a follow-up line says how much silence was
    /// padded into it (e.g. system audio while nothing is playing).
    private func logMeter() {
        lock.lock()
        let frames = meterFrames
        let mPeak = meterMeetingPeak, kPeak = meterMicPeak
        let mRms = frames > 0 ? (meterMeetingSumSq / Double(frames)).squareRoot() : 0
        let kRms = frames > 0 ? (meterMicSumSq / Double(frames)).squareRoot() : 0
        let sent = bytesSent
        let isConnected = connected
        let muted = micMuted
        let isPaused = paused
        let meetingPadded = meterMeetingPadded, micPadded = meterMicPadded
        meterMeetingPadded = 0; meterMicPadded = 0
        meterMeetingPeak = 0; meterMicPeak = 0
        meterMeetingSumSq = 0; meterMicSumSq = 0; meterFrames = 0
        meterTick += 1
        let tick = meterTick
        let captured = SilenceAutoStop.reading(meetingSumSq: capMeetingSumSq, meetingFrames: capMeetingFrames,
                                               micSumSq: capMicSumSq, micFrames: capMicFrames)
        capMeetingSumSq = 0; capMeetingFrames = 0; capMicSumSq = 0; capMicFrames = 0
        lock.unlock()

        // Seconds of audio drained this interval (should be ~1.0 when healthy).
        let secs = Double(frames) / Double(sampleRate)
        let kb = Double(sent) / 1024.0
        let link = isConnected ? "● live" : "○ buffering(WS down)"
        let micTag = muted ? " [MUTED]" : ""
        // Feed a UI (menu-bar meters) if attached. Values already reflect mute
        // (muted channels contribute zero energy).
        onLevels?(Float(mRms), Float(kRms), isConnected, false)
        onMeter?(captured)
        print(String(format: "[meter %3ds] %@ | ch0 meeting %@ rms %.3f peak %.3f | ch1 mic%@ %@ rms %.3f peak %.3f | %.2fs, %.0f KB",
                     tick, link,
                     Self.bar(mRms), mRms, mPeak,
                     micTag, Self.bar(kRms), kRms, kPeak,
                     secs, kb))
        if isPaused {
            // Paused drains discard everything; nothing to diagnose.
        } else if frames == 0 {
            print("           ⚠️  no audio drained this second — neither the mic nor system audio delivered samples (check mic + system-audio permissions)")
        } else if meetingPadded > 0 || micPadded > 0 {
            var parts: [String] = []
            if meetingPadded > 0 {
                parts.append("system audio (ch0) \(String(format: "%.2f", Double(meetingPadded) / Double(sampleRate)))s")
            }
            if micPadded > 0 {
                parts.append("mic (ch1) \(String(format: "%.2f", Double(micPadded) / Double(sampleRate)))s")
            }
            print("           ℹ️  padded with silence to keep streaming: \(parts.joined(separator: ", "))")
        }
    }

    /// Tiny 10-cell ASCII VU bar from an RMS level in [0,1].
    private static func bar(_ rms: Double) -> String {
        let cells = 10
        let lit = max(0, min(cells, Int((rms * 3.0) * Double(cells)))) // ×3 gain for visibility
        return "[" + String(repeating: "#", count: lit) + String(repeating: "-", count: cells - lit) + "]"
    }

    /// Match the browser's clamping (floatTo16BitPCM): [-1,1] → Int16.
    @inline(__always)
    static func floatToInt16(_ s: Float) -> Int16 {
        let clamped = max(-1.0, min(1.0, s))
        return Int16(clamped < 0 ? clamped * 32768.0 : clamped * 32767.0)
    }
}
