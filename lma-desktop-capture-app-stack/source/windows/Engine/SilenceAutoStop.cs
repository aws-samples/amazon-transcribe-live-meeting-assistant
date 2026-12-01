namespace LMA;

/// <summary>
/// The opt-in "stop recording after N minutes of silence" timer (issue #757).
///
/// Ported from macOS SilenceAutoStop.swift; SelfTestCases() checks the same
/// behaviour as SilenceAutoStopSelfTest.swift. Pure and free of Windows APIs,
/// so it builds and is tested anywhere .NET runs.
///
/// The controller feeds it, once a second, the level of what each capture
/// source delivered that second (StereoMixer.OnMeter; see <see cref="ReadingOf"/>).
/// "Silence" means BOTH channels stayed below <see cref="RmsThreshold"/> for the
/// whole timeout; one reading at or above it on either channel starts the window
/// again. A source that delivered nothing is silent (WASAPI loopback delivers
/// nothing while nothing plays). Only a second in which NEITHER source delivered
/// anything holds the timer, since nothing was heard to judge. Paused time does
/// not count: while paused the timer is held at zero, so a resumed recording
/// gets a full window. <see cref="WarningLead"/> seconds before the
/// deadline it starts a warning, which ends on sound, on pause, or on
/// <see cref="KeepRecording"/>. At the deadline it reports TimedOut once; the
/// caller then performs the normal Stop.
///
/// Time comes from an injected monotonic clock (seconds). The step between two
/// readings is capped at <see cref="MaxStep"/>, so a gap in the readings (the
/// machine slept, the mixer stalled) can never count as minutes of silence.
///
/// Not thread-safe: the caller serializes access.
/// </summary>
public sealed class SilenceAutoStop
{
    /// <summary>
    /// RMS level, in linear full-scale units over the mixer's ~1 s window, below
    /// which a channel counts as silent: 0.01, about -40 dBFS.
    ///
    /// Why this value. The panel's level bars draw RMS x 3, so 0.01 fills 3% of
    /// the bar, which reads as empty; the CLI's 10-cell meter lights its first
    /// cell only at 0.033. Speech over a one-second window, from a laptop mic or
    /// played by a meeting app, is typically -30 to -15 dBFS (0.03 to 0.18), so
    /// even quiet talk is well above it, and a single loud second resets the
    /// timer. The comfort noise Zoom, Teams and Meet play while nobody talks, and
    /// the self-noise of a quiet room through a laptop mic, are typically -60 to
    /// -50 dBFS (0.001 to 0.003); a fan or air conditioning picked up with
    /// automatic gain is around -45 dBFS (0.006). All of those are below it.
    /// These are typical published levels, not measurements of this app. A room
    /// louder than the threshold simply never times out, which is the behaviour
    /// without this feature. A muted channel reports 0.
    /// </summary>
    public const float RmsThreshold = 0.01f;
    /// <summary>The timeouts the Settings picker offers, in minutes.</summary>
    public static readonly int[] TimeoutChoices = { 5, 10, 15, 30 };
    /// <summary>The timeout a newly enabled setting starts with.</summary>
    public const int DefaultMinutes = 10;
    /// <summary>Longest accepted timeout; larger values are clamped to it.</summary>
    public const int MaxMinutes = 240;
    /// <summary>How long before the deadline the warning starts (at most; see WarningLead).</summary>
    public const double MaxWarningLead = 60;
    /// <summary>Longest step between two readings that is counted.</summary>
    public const double MaxStep = 5;

    public enum EventKind { None, WarningStarted, Countdown, WarningCleared, TimedOut }

    /// <summary>
    /// WarningStarted: the recording stops in SecondsLeft unless sound returns or
    /// the user keeps it going. Countdown: the warning continues. WarningCleared:
    /// sound returned, paused, or Keep recording. TimedOut: the whole timeout was
    /// silent; stop the recording (reported once).
    /// </summary>
    public readonly record struct Event(EventKind Kind, int SecondsLeft = 0)
    {
        public static readonly Event None = new(EventKind.None);
        public override string ToString() => Kind switch
        {
            EventKind.WarningStarted => $"warn:{SecondsLeft}",
            EventKind.Countdown => $"countdown:{SecondsLeft}",
            EventKind.WarningCleared => "cleared",
            EventKind.TimedOut => "timedOut",
            _ => "none",
        };
    }

    /// <summary>
    /// One second of captured audio: each channel's RMS (0 for a channel whose
    /// source delivered nothing) and whether either source delivered anything.
    /// </summary>
    public readonly record struct Reading(float MeetingRms, float MicRms, bool HasAudio);

    /// <summary>The reading for one second from the sum of squares and the sample count each source delivered.</summary>
    public static Reading ReadingOf(double meetingSumSq, int meetingFrames, double micSumSq, int micFrames)
    {
        static float Rms(double sumSq, int frames) => frames > 0 ? (float)Math.Sqrt(sumSq / frames) : 0f;
        return new Reading(Rms(meetingSumSq, meetingFrames), Rms(micSumSq, micFrames),
            meetingFrames > 0 || micFrames > 0);
    }

    /// <summary>One second's reading (see <see cref="ReadingOf"/>).</summary>
    public Event Observe(Reading r, bool paused) => Observe(r.MeetingRms, r.MicRms, paused, r.HasAudio);

    /// <summary>The timeout in minutes (0 = off).</summary>
    public int Minutes { get; }
    public double Timeout { get; }
    /// <summary>One minute, or half the timeout when that is shorter.</summary>
    public double WarningLead { get; }
    private readonly Func<double> _clock;

    /// <summary>Silent, unpaused seconds counted so far.</summary>
    public double SilentSeconds { get; private set; }
    public bool IsWarning { get; private set; }
    public bool HasFired { get; private set; }
    private double? _lastReading;

    /// <summary>A monotonic clock in seconds (unaffected by wall-clock changes).</summary>
    public static double MonotonicSeconds() => Environment.TickCount64 / 1000.0;

    public SilenceAutoStop(int minutes, Func<double>? clock = null)
    {
        Minutes = NormalizedMinutes(minutes);
        Timeout = Minutes * 60.0;
        WarningLead = Math.Min(MaxWarningLead, Timeout / 2);
        _clock = clock ?? MonotonicSeconds;
    }

    public bool IsEnabled => Timeout > 0;

    /// <summary>Whole seconds until the recording stops, rounded up.</summary>
    public int SecondsLeft => Math.Max(0, (int)Math.Ceiling(Timeout - SilentSeconds));

    /// <summary>Below the threshold. A NaN level is not silent, so bad data never stops a recording.</summary>
    public static bool IsSilent(float rms) => rms < RmsThreshold;

    public static int NormalizedMinutes(int minutes) => minutes <= 0 ? 0 : Math.Min(minutes, MaxMinutes);

    /// <summary>
    /// A launch value (--auto-stop-silence / LMA_AUTO_STOP_SILENCE): whole minutes,
    /// "0" or "off" for off. null for an empty or invalid value.
    /// </summary>
    public static int? ParseMinutes(string? text)
    {
        var t = (text ?? "").Trim().ToLowerInvariant();
        if (t == "off") return 0;
        return int.TryParse(t, System.Globalization.NumberStyles.AllowLeadingSign,
            System.Globalization.CultureInfo.InvariantCulture, out var m) ? NormalizedMinutes(m) : null;
    }

    /// <summary>"1 minute" / "10 minutes".</summary>
    public static string Describe(int minutes) => minutes == 1 ? "1 minute" : $"{minutes} minutes";

    /// <summary>The reason shown and logged when the timer stops a recording.</summary>
    public static string StopReason(int minutes) => $"Stopped automatically after {Describe(minutes)} of silence.";

    /// <summary>The countdown text the panels show during the warning.</summary>
    public static string WarningText(int secondsLeft) => $"No audio detected. Recording stops in {secondsLeft} s.";

    /// <summary>
    /// One level reading. `paused` holds the timer at zero. `hasAudio` false means
    /// neither source delivered any audio, so there was nothing to judge: that
    /// time is neither counted nor resets the window.
    /// </summary>
    public Event Observe(float meetingRms, float micRms, bool paused, bool hasAudio = true)
    {
        if (!IsEnabled || HasFired) return Event.None;
        var now = _clock();
        var step = _lastReading is double last ? Math.Min(Math.Max(0, now - last), MaxStep) : 0;
        _lastReading = now;
        if (paused) return Restart();
        if (!hasAudio) return Event.None;
        if (!IsSilent(meetingRms) || !IsSilent(micRms)) return Restart();
        SilentSeconds += step;
        if (SilentSeconds >= Timeout)
        {
            HasFired = true;
            IsWarning = false;
            return new Event(EventKind.TimedOut);
        }
        if (SilentSeconds < Timeout - WarningLead) return Event.None;
        if (IsWarning) return new Event(EventKind.Countdown, SecondsLeft);
        IsWarning = true;
        return new Event(EventKind.WarningStarted, SecondsLeft);
    }

    /// <summary>The user chose Keep recording: a full window starts again.</summary>
    public Event KeepRecording()
    {
        if (!IsEnabled || HasFired) return Event.None;
        return Restart();
    }

    private Event Restart()
    {
        SilentSeconds = 0;
        if (!IsWarning) return Event.None;
        IsWarning = false;
        return new Event(EventKind.WarningCleared);
    }

    // MARK: - Self-test (`--selftest`), the same cases as SilenceAutoStopSelfTest.swift

    private sealed class FakeClock { public double Now = 1000; }

    public static List<(string Name, string Got, string Want)> SelfTestCases()
    {
        var o = new List<(string, string, string)>();
        void Check(string n, string g, string w) => o.Add((n, g, w));
        static string F(double d) => d.ToString("0.0", System.Globalization.CultureInfo.InvariantCulture);

        // Feeds `seconds` one-second readings and returns the non-None events.
        static List<string> Feed(SilenceAutoStop t, FakeClock c, int seconds,
            float meeting = 0, float mic = 0, bool paused = false)
        {
            var events = new List<string>();
            for (int i = 0; i < seconds; i++)
            {
                c.Now += 1;
                var e = t.Observe(meeting, mic, paused);
                if (e.Kind != EventKind.None) events.Add(e.ToString());
            }
            return events;
        }
        static (SilenceAutoStop, FakeClock) Make(int minutes)
        {
            var clock = new FakeClock();
            var t = new SilenceAutoStop(minutes, () => clock.Now);
            t.Observe(0, 0, false);   // first reading: the baseline
            return (t, clock);
        }
        static string Join(List<string> l) => string.Join(",", l);
        static string Last(List<string> l) => l.Count > 0 ? l[^1] : "";

        // Off by default: 0 minutes never warns or stops.
        {
            var (t, c) = Make(0);
            Check("off: never warns or stops", Join(Feed(t, c, 4000)), "");
            Check("off: not enabled", t.IsEnabled.ToString().ToLowerInvariant(), "false");
        }
        // A 5-minute timeout: warning 60 s before, stop at 300 s of silence.
        {
            var (t, c) = Make(5);
            Check("5 min: nothing before the warning", Join(Feed(t, c, 239)), "");
            Check("5 min: warning starts 60 s before", Join(Feed(t, c, 1)), "warn:60");
            Check("5 min: countdown follows", Join(Feed(t, c, 2)), "countdown:59,countdown:58");
            Check("5 min: times out at 300 s", Last(Feed(t, c, 58)), "timedOut");
            Check("5 min: times out once", Join(Feed(t, c, 30)), "");
        }
        // Sound on either channel restarts the window.
        {
            var (t, c) = Make(5);
            Feed(t, c, 200);
            Feed(t, c, 1, mic: 0.05f);
            Check("mic sound restarts the window", F(t.SilentSeconds), "0.0");
            Feed(t, c, 200);
            Feed(t, c, 1, meeting: 0.02f);
            Check("meeting sound restarts the window", F(t.SilentSeconds), "0.0");
            Check("no stop while sound keeps returning", t.HasFired.ToString().ToLowerInvariant(), "false");
        }
        // Below-threshold levels (comfort noise, a quiet room) still count as silence.
        {
            var (t, c) = Make(5);
            Check("comfort noise below the threshold counts as silence",
                Last(Feed(t, c, 300, meeting: 0.003f, mic: 0.006f)), "timedOut");
            Check("threshold is 0.01 RMS",
                RmsThreshold.ToString(System.Globalization.CultureInfo.InvariantCulture), "0.01");
            Check("exactly the threshold is sound", IsSilent(0.01f).ToString().ToLowerInvariant(), "false");
            Check("NaN level is not silence", IsSilent(float.NaN).ToString().ToLowerInvariant(), "false");
        }
        // Sound during the warning clears it.
        {
            var (t, c) = Make(5);
            Feed(t, c, 250);
            Check("sound during the warning clears it", Join(Feed(t, c, 1, meeting: 0.2f)), "cleared");
            Check("after clearing, a full window again", Join(Feed(t, c, 239)), "");
        }
        // Keep recording resets the timer.
        {
            var (t, c) = Make(5);
            Feed(t, c, 270);
            Check("keep recording clears the warning", t.KeepRecording().ToString(), "cleared");
            Check("keep recording restarts the window", t.SecondsLeft.ToString(), "300");
            Check("after keep recording, warning again 240 s on", Join(Feed(t, c, 240)), "warn:60");
        }
        {
            var (t, c) = Make(5);
            Feed(t, c, 100);
            Check("keep recording with no warning: no event", t.KeepRecording().ToString(), "none");
            Check("keep recording with no warning still restarts", t.SecondsLeft.ToString(), "300");
        }
        // Paused time does not count, and pausing clears a warning.
        {
            var (t, c) = Make(5);
            Feed(t, c, 200);
            Check("paused time does not count", Join(Feed(t, c, 3600, paused: true)), "");
            Check("resume starts a full window", t.SecondsLeft.ToString(), "300");
            Feed(t, c, 250);
            Check("pausing during the warning clears it", Join(Feed(t, c, 1, paused: true)), "cleared");
        }
        // Readings from captured audio: a source that delivered nothing is a
        // silent channel; only both delivering nothing means "no audio".
        {
            var micOnly = ReadingOf(0, 0, 0.0001 * 48000, 48000);
            Check("reading: no loopback frames, mic frames → has audio", micOnly.HasAudio.ToString().ToLowerInvariant(), "true");
            Check("reading: missing channel reads 0", F(micOnly.MeetingRms), "0.0");
            Check("reading: RMS from sum of squares",
                micOnly.MicRms.ToString("0.000", System.Globalization.CultureInfo.InvariantCulture), "0.010");
            Check("reading: neither source delivered → no audio",
                ReadingOf(0, 0, 0, 0).HasAudio.ToString().ToLowerInvariant(), "false");
            // Mic delivering quiet frames while loopback delivers none (the meeting
            // app closed its call) times out.
            var (t, c) = Make(5);
            var quietMic = ReadingOf(0, 0, 0.003 * 0.003 * 48000, 48000);
            var last = "";
            for (int i = 0; i < 300; i++)
            {
                c.Now += 1;
                var e = t.Observe(quietMic, false);
                if (e.Kind != EventKind.None) last = e.ToString();
            }
            Check("mic frames, no loopback frames: counts and times out", last, "timedOut");
        }
        // A second in which neither source delivered anything holds the timer,
        // neither counting nor resetting.
        {
            var (t, c) = Make(5);
            Feed(t, c, 200);
            var events = new List<string>();
            for (int i = 0; i < 600; i++)
            {
                c.Now += 1;
                var e = t.Observe(0, 0, false, hasAudio: false);
                if (e.Kind != EventKind.None) events.Add(e.ToString());
            }
            Check("no audio drained: no warning or stop", Join(events), "");
            Check("no audio drained: the timer holds", F(t.SilentSeconds), "200.0");
            Check("audio again: counting resumes", Join(Feed(t, c, 40)), "warn:60");
        }
        // A gap in the readings (sleep, a stalled mixer) counts at most MaxStep.
        {
            var (t, c) = Make(5);
            c.Now += 3600;
            t.Observe(0, 0, false);
            Check("an hour-long gap counts as 5 s", F(t.SilentSeconds), "5.0");
            c.Now -= 10;   // a clock that steps back counts nothing
            t.Observe(0, 0, false);
            Check("a backwards clock step counts nothing", F(t.SilentSeconds), "5.0");
        }
        // A 1-minute timeout (launch option for testing): warning at half time.
        {
            var (t, c) = Make(1);
            Check("1 min: warning lead is half the timeout", F(t.WarningLead), "30.0");
            Check("1 min: warns at 30 s", Last(Feed(t, c, 30)), "warn:30");
            Check("1 min: stops at 60 s", Last(Feed(t, c, 30)), "timedOut");
        }
        // Launch values and the texts.
        static string P(string s) => ParseMinutes(s)?.ToString() ?? "nil";
        Check("parse: 10", P("10"), "10");
        Check("parse: off", P("off"), "0");
        Check("parse: 0", P("0"), "0");
        Check("parse: negative is off", P("-5"), "0");
        Check("parse: clamped to 240", P("9999"), "240");
        Check("parse: invalid", P("ten"), "nil");
        Check("parse: empty", P(""), "nil");
        Check("stop reason", StopReason(10), "Stopped automatically after 10 minutes of silence.");
        Check("stop reason, 1 minute", StopReason(1), "Stopped automatically after 1 minute of silence.");
        Check("warning text", WarningText(42), "No audio detected. Recording stops in 42 s.");
        return o;
    }
}
