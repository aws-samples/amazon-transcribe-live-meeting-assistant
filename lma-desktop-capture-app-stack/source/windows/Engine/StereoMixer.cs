using System.Diagnostics;

namespace LMA;

/// <summary>
/// Combines two independent mono float sources (meeting audio + mic) that arrive
/// on separate threads at their own cadence, and emits interleaved 16-bit LE PCM
/// chunks matching the LMA transcriber wire format:
///
///   [ch0_s0][ch1_s0][ch0_s1][ch1_s1]...   (ch0 = meeting, ch1 = mic)
///
/// Both inputs MUST already be resampled to the same target sample rate (done by
/// the capture layer). This class just buffers each channel and, on a fixed
/// cadence, drains the number of frames both channels can supply.
///
/// A source can stop delivering samples altogether: WASAPI loopback sends no
/// packets while nothing is rendering to the playback device. Short delivery
/// jitter is held back so the channels stay aligned, but once one channel's
/// buffer is more than <see cref="StallSeconds"/> ahead of the other's, the
/// lagging channel is treated as idle and padded with silence up to the leading
/// one. It keeps being padded on every drain until it delivers samples again, so
/// the live channel streams at the normal cadence. When the idle channel
/// resumes, its first samples are front-padded to line up with the other
/// channel's newest ones, so neither channel lags the other by the idle period. A source that is
/// late by more than the threshold and then delivers its backlog at once is
/// handled the same way: its late audio is paired with silence rather than with
/// the other channel's audio of the same moment, and the other channel is then
/// padded too, so alignment is restored at the cost of inserted silence. Each buffer is
/// also capped at <see cref="MaxBufferSeconds"/> (oldest samples dropped), so
/// memory stays bounded even if draining stops.
///
/// NOTE: unlike the browser worklet (recording-processor.js) we start the
/// interleave at index 0 — the browser version starts at index 1 and drops the
/// first mic sample. Do not replicate that bug.
///
/// Ported verbatim from macOS StereoMixer.swift (pure, platform-agnostic).
/// </summary>
public sealed class StereoMixer
{
    private readonly object _lock = new();
    private readonly List<float> _meeting = new();   // ch0
    private readonly List<float> _mic = new();        // ch1
    private readonly Action<byte[]> _onChunk;
    private readonly int _sampleRate;
    private System.Threading.Timer? _timer;
    private int _ticks;

    /// <summary>How far one channel may run ahead of the other before the lagging one is padded with silence.</summary>
    internal const double StallSeconds = 0.3;
    /// <summary>Hard cap on each channel's buffer; the oldest samples are dropped beyond it.</summary>
    internal const double MaxBufferSeconds = 5.0;
    private readonly int _stallFrames;
    private readonly int _maxBufferFrames;
    private bool _meetingIdle;   // ch0 is being padded with silence until it delivers again
    private bool _micIdle;       // ch1 likewise
    private bool _meetingCapLogged; // the buffer-cap message is printed once per channel
    private bool _micCapLogged;
    private int _meterMeetingPadded; // silence frames padded into ch0 since the last meter line
    private int _meterMicPadded;     // ... into ch1

    /// <summary>
    /// Optional debug tee: the exact interleaved PCM we stream is also written
    /// here so we can verify offline that ch0/Left = system audio and ch1/Right
    /// = mic (not swapped/skewed/garbled) by measuring per-channel RMS.
    /// </summary>
    public WavTee? Tee;

    private bool _micMuted;      // when true, ch1 (mic) is zeroed before interleaving
    private bool _meetingMuted;  // when true, ch0 (system/meeting) is zeroed
    private bool _paused;        // when true, drain() consumes+discards and sends nothing
    private bool _connected;     // live WS connection state (for the meter line)

    /// <summary>
    /// Optional per-second level callback for a UI (RMS+peak in [0,1] per channel,
    /// plus link/pause state). Fired on the timer thread; hop to UI thread in the UI.
    /// </summary>
    public Action<float, float, bool, bool>? OnLevels; // (meetingRMS, micRMS, connected, paused)
    /// <summary>
    /// Once a second, the level of what each SOURCE captured that second, measured
    /// as samples arrive rather than as they are drained (drained frames include
    /// the silence padded into an idle channel, and a short gap is held back, so
    /// they do not show what each source captured). Fired on the timer thread. Feeds the auto-stop timer (SilenceAutoStop).
    /// </summary>
    public Action<SilenceAutoStop.Reading>? OnMeter;
    // Captured-audio accumulators for OnMeter (a muted channel adds frames, not energy).
    private double _capMeetingSumSq;
    private int _capMeetingFrames;
    private double _capMicSumSq;
    private int _capMicFrames;

    // --- Level metering (verifies both channels are actually live) ----------
    private float _meterMeetingPeak;
    private float _meterMicPeak;
    private double _meterMeetingSumSq;
    private double _meterMicSumSq;
    private int _meterFrames;
    private long _bytesSent;
    private int _meterTick;
    /// <summary>Total interleaved frames emitted (each = one ch0+ch1 sample pair).</summary>
    public long FramesEmitted { get; private set; }

    public StereoMixer(int sampleRate, Action<byte[]> onChunk)
    {
        _sampleRate = sampleRate;
        _onChunk = onChunk;
        _stallFrames = (int)(sampleRate * StallSeconds);
        _maxBufferFrames = (int)(sampleRate * MaxBufferSeconds);
    }

    public void AppendMeeting(float[] samples) => Append(meetingChannel: true, samples);

    public void AppendMic(float[] samples) => Append(meetingChannel: false, samples);

    private void Append(bool meetingChannel, float[] samples)
    {
        var sumSq = SumOfSquares(samples);
        bool firstCap = false;
        lock (_lock)
        {
            // Captured-audio accumulators (OnMeter / SilenceAutoStop) count what
            // the source delivered; the buffer cap below trims only the buffer.
            if (meetingChannel)
            {
                _capMeetingFrames += samples.Length;
                if (!_meetingMuted) _capMeetingSumSq += sumSq;
            }
            else
            {
                _capMicFrames += samples.Length;
                if (!_micMuted) _capMicSumSq += sumSq;
            }
            var buffer = meetingChannel ? _meeting : _mic;
            buffer.AddRange(samples);
            int excess = buffer.Count - _maxBufferFrames;
            if (excess > 0)
            {
                buffer.RemoveRange(0, excess); // keep the newest MaxBufferSeconds
                ref bool logged = ref (meetingChannel ? ref _meetingCapLogged : ref _micCapLogged);
                firstCap = !logged;
                logged = true;
            }
        }
        if (firstCap)
        {
            string channel = meetingChannel ? "system audio (ch0)" : "mic (ch1)";
            Console.WriteLine($"⚠️  {channel} buffer reached its {MaxBufferSeconds:F0}s cap; dropping the oldest " +
                              "audio (logged once)");
        }
    }

    /// <summary>Frames currently buffered per channel (self-test seam).</summary>
    internal (int Meeting, int Mic) BufferedFrames
    {
        get { lock (_lock) { return (_meeting.Count, _mic.Count); } }
    }

    private static double SumOfSquares(float[] samples)
    {
        double s = 0;
        foreach (var x in samples) s += (double)x * x;
        return s;
    }

    /// <summary>
    /// Mute/unmute the mic channel (ch1). When muted we still consume mic frames
    /// (so the channels stay time-aligned) but zero them before interleaving.
    /// </summary>
    public void SetMicMuted(bool muted)
    {
        lock (_lock) { _micMuted = muted; }
        Console.WriteLine(muted ? "🔇 mic muted (ch1 will stream silence)" : "🎙️  mic unmuted");
    }

    /// <summary>
    /// Mute/unmute the meeting/system channel (ch0). Same approach as mic mute:
    /// frames are still consumed to keep alignment, but zeroed before interleave.
    /// </summary>
    public void SetMeetingMuted(bool muted)
    {
        lock (_lock) { _meetingMuted = muted; }
        Console.WriteLine(muted ? "🔇 system audio muted (ch0 will stream silence)" : "🔊 system audio unmuted");
    }

    /// <summary>
    /// Pause/resume streaming. While paused we keep the WS open but drop buffered
    /// audio instead of sending it, so the server sees a gap rather than a stop.
    /// </summary>
    public void SetPaused(bool p)
    {
        lock (_lock) { _paused = p; }
        Console.WriteLine(p ? "⏸  paused (no audio sent)" : "▶️  resumed");
    }

    public bool IsMicMuted { get { lock (_lock) { return _micMuted; } } }
    public bool IsMeetingMuted { get { lock (_lock) { return _meetingMuted; } } }
    public bool IsPaused { get { lock (_lock) { return _paused; } } }

    /// <summary>Update live WS connection state shown in the meter line.</summary>
    public void SetConnected(bool c)
    {
        lock (_lock) { _connected = c; }
    }

    /// <summary>Flush interleaved PCM every ~100 ms (matches the server's BlockStream size).</summary>
    public void Start()
    {
        _ticks = 0;
        _timer = new System.Threading.Timer(_ =>
        {
            Drain();
            _ticks++;
            if (_ticks % 10 == 0) LogMeter(); // ~1×/sec
        }, null, TimeSpan.FromMilliseconds(100), TimeSpan.FromMilliseconds(100));
    }

    public void Stop()
    {
        _timer?.Dispose();
        _timer = null;
        Drain(final: true); // flush remainder, padding the shorter channel with silence
    }

    /// <summary>
    /// One drain pass; the timer calls this every 100 ms (internal so the
    /// self-tests can drive it). <paramref name="final"/> pads any gap, however
    /// short, so the last buffered audio is sent rather than discarded.
    /// </summary>
    internal void Drain(bool final = false)
    {
        float[] m, k;
        bool micIsMuted, meetingIsMuted, isPaused;
        lock (_lock)
        {
            // A channel that has delivered samples since the last drain is live again.
            bool meetingResumed = _meetingIdle && _meeting.Count > 0;
            bool micResumed = _micIdle && _mic.Count > 0;
            if (_meeting.Count > 0) _meetingIdle = false;
            if (_mic.Count > 0) _micIdle = false;

            int gap = _mic.Count - _meeting.Count;
            // A source resuming after idle delivers its newest audio, part way
            // through the drain interval: pad its front, so that audio lines up
            // with the other channel's newest samples rather than older ones.
            if (meetingResumed && gap > 0)
            {
                _meeting.InsertRange(0, new float[gap]);
                _meterMeetingPadded += gap;
                gap = 0;
            }
            else if (micResumed && gap < 0)
            {
                _mic.InsertRange(0, new float[-gap]);
                _meterMicPadded += -gap;
                gap = 0;
            }

            // Hold back short gaps so the channels stay aligned. A gap beyond the
            // stall threshold means the lagging source is idle (e.g. WASAPI
            // loopback with nothing playing), so pad it with silence up to the
            // leading channel, and keep padding it until it delivers again. Only
            // a channel that delivered nothing is marked idle: one that is merely
            // behind (a late burst on the other side) is padded once and then
            // held back as jitter again.
            if (gap > 0 && (final || _meetingIdle || gap > _stallFrames))
            {
                _meetingIdle = !final && _meeting.Count == 0;
                _meeting.AddRange(new float[gap]);
                _meterMeetingPadded += gap;
            }
            else if (gap < 0 && (final || _micIdle || -gap > _stallFrames))
            {
                _micIdle = !final && _mic.Count == 0;
                _mic.AddRange(new float[-gap]);
                _meterMicPadded += -gap;
            }

            int n = Math.Min(_meeting.Count, _mic.Count);
            if (n <= 0) return;
            m = new float[n];
            k = new float[n];
            _meeting.CopyTo(0, m, 0, n);
            _mic.CopyTo(0, k, 0, n);
            _meeting.RemoveRange(0, n);
            _mic.RemoveRange(0, n);
            micIsMuted = _micMuted;
            meetingIsMuted = _meetingMuted;
            isPaused = _paused;
        }

        int count = m.Length;

        // Paused: consume the buffered audio (already removed above, padding
        // included) but send nothing, so buffers don't grow unbounded and the
        // server sees silence.
        if (isPaused)
        {
            OnLevels?.Invoke(0, 0, _connected, true);
            return;
        }

        var outBytes = new byte[count * 4]; // 2 channels * 2 bytes
        float mPeak = 0, kPeak = 0;
        double mSum = 0, kSum = 0;
        for (int i = 0; i < count; i++)
        {
            float ms = meetingIsMuted ? 0 : m[i];  // system-mute: zero ch0, keep alignment
            float ks = micIsMuted ? 0 : k[i];       // mic-mute: zero ch1, keep alignment
            short s0 = FloatToInt16(ms); // ch0 meeting
            short s1 = FloatToInt16(ks); // ch1 mic
            int off = i * 4;
            outBytes[off] = (byte)(s0 & 0xff);
            outBytes[off + 1] = (byte)((s0 >> 8) & 0xff);
            outBytes[off + 2] = (byte)(s1 & 0xff);
            outBytes[off + 3] = (byte)((s1 >> 8) & 0xff);
            float ma = Math.Abs(ms), ka = Math.Abs(ks);
            if (ma > mPeak) mPeak = ma;
            if (ka > kPeak) kPeak = ka;
            mSum += ms * ms; kSum += ks * ks;
        }

        Tee?.Append(outBytes);   // debug: mirror exact streamed PCM to local WAV

        // Fold this chunk into the metering accumulators (protected by lock so
        // the summary read is consistent).
        lock (_lock)
        {
            if (mPeak > _meterMeetingPeak) _meterMeetingPeak = mPeak;
            if (kPeak > _meterMicPeak) _meterMicPeak = kPeak;
            _meterMeetingSumSq += mSum;
            _meterMicSumSq += kSum;
            _meterFrames += count;
            _bytesSent += outBytes.Length;
            FramesEmitted += count;
        }

        _onChunk(outBytes);
    }

    /// <summary>
    /// Print a one-line VU meter for both channels ~1×/sec. Lets you confirm at
    /// a glance that ch0 (meeting/system) and ch1 (mic) are BOTH live and not
    /// swapped. A silent channel means its source delivered only silence, or
    /// nothing at all, in which case a follow-up line says how much silence was
    /// padded into it (e.g. system audio while nothing is playing).
    /// </summary>
    private void LogMeter()
    {
        int frames;
        float mPeak, kPeak;
        double mRms, kRms;
        long sent;
        bool isConnected, muted, isPaused;
        int tick, meetingPadded, micPadded;
        SilenceAutoStop.Reading captured;
        lock (_lock)
        {
            frames = _meterFrames;
            mPeak = _meterMeetingPeak; kPeak = _meterMicPeak;
            mRms = frames > 0 ? Math.Sqrt(_meterMeetingSumSq / frames) : 0;
            kRms = frames > 0 ? Math.Sqrt(_meterMicSumSq / frames) : 0;
            sent = _bytesSent;
            isConnected = _connected;
            muted = _micMuted;
            isPaused = _paused;
            meetingPadded = _meterMeetingPadded; micPadded = _meterMicPadded;
            _meterMeetingPadded = 0; _meterMicPadded = 0;
            _meterMeetingPeak = 0; _meterMicPeak = 0;
            _meterMeetingSumSq = 0; _meterMicSumSq = 0; _meterFrames = 0;
            _meterTick++;
            tick = _meterTick;
            captured = SilenceAutoStop.ReadingOf(_capMeetingSumSq, _capMeetingFrames, _capMicSumSq, _capMicFrames);
            _capMeetingSumSq = 0; _capMeetingFrames = 0; _capMicSumSq = 0; _capMicFrames = 0;
        }

        // Seconds of audio drained this interval (should be ~1.0 when healthy).
        double secs = (double)frames / _sampleRate;
        double kb = sent / 1024.0;
        string link = isConnected ? "● live" : "○ buffering(WS down)";
        string micTag = muted ? " [MUTED]" : "";
        // Feed a UI (tray meters) if attached. Values already reflect mute
        // (muted channels contribute zero energy).
        OnLevels?.Invoke((float)mRms, (float)kRms, isConnected, false);
        OnMeter?.Invoke(captured);
        Console.WriteLine(
            $"[meter {tick,3}s] {link} | ch0 meeting {Bar(mRms)} rms {mRms:F3} peak {mPeak:F3} | " +
            $"ch1 mic{micTag} {Bar(kRms)} rms {kRms:F3} peak {kPeak:F3} | {secs:F2}s, {kb:F0} KB");
        if (isPaused)
        {
            // Paused drains discard everything; nothing to diagnose.
        }
        else if (frames == 0)
        {
            Console.WriteLine("           ⚠️  no audio drained this second — neither the mic nor system audio " +
                              "delivered samples (check mic + system-audio permissions)");
        }
        else if (meetingPadded > 0 || micPadded > 0)
        {
            var parts = new List<string>();
            if (meetingPadded > 0) parts.Add($"system audio (ch0) {(double)meetingPadded / _sampleRate:F2}s");
            if (micPadded > 0) parts.Add($"mic (ch1) {(double)micPadded / _sampleRate:F2}s");
            Console.WriteLine($"           ℹ️  padded with silence to keep streaming: {string.Join(", ", parts)}");
        }
    }

    /// <summary>Tiny 10-cell ASCII VU bar from an RMS level in [0,1].</summary>
    private static string Bar(double rms)
    {
        const int cells = 10;
        int lit = Math.Max(0, Math.Min(cells, (int)(rms * 3.0 * cells))); // ×3 gain for visibility
        return "[" + new string('#', lit) + new string('-', cells - lit) + "]";
    }

    /// <summary>Match the browser's clamping (floatTo16BitPCM): [-1,1] → Int16.</summary>
    public static short FloatToInt16(float s)
    {
        float clamped = Math.Max(-1.0f, Math.Min(1.0f, s));
        return (short)(clamped < 0 ? clamped * 32768.0f : clamped * 32767.0f);
    }
}
