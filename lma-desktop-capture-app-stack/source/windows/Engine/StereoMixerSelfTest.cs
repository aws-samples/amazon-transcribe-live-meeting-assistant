namespace LMA;

/// <summary>
/// `--selftest` cases for <see cref="StereoMixer"/>, as (name, got, want): a
/// channel that delivers nothing, a short stall that must not be padded,
/// recovery after a long stall, the buffer cap, pause, mute and the final flush
/// on Stop. The mixer is driven directly (no timer, no capture devices) at
/// 1 kHz, so a frame count reads as milliseconds. macOS
/// StereoMixerSelfTest.swift checks the same behaviour.
/// </summary>
public static class StereoMixerSelfTest
{
    private const int Rate = 1000;

    /// <summary>A mixer whose onChunk decodes every emitted chunk back into per-channel samples.</summary>
    private sealed class Harness
    {
        public readonly List<short> Ch0 = new();
        public readonly List<short> Ch1 = new();
        public readonly List<int> ChunkFrames = new();
        public readonly StereoMixer Mixer;

        public Harness() { Mixer = new StereoMixer(Rate, OnChunk); }

        private void OnChunk(byte[] b)
        {
            ChunkFrames.Add(b.Length / 4);
            for (int i = 0; i + 3 < b.Length; i += 4)
            {
                Ch0.Add((short)(b[i] | (b[i + 1] << 8)));
                Ch1.Add((short)(b[i + 2] | (b[i + 3] << 8)));
            }
        }

        public void Clear() { Ch0.Clear(); Ch1.Clear(); ChunkFrames.Clear(); }
        public string Chunks => ChunkFrames.Count == 0 ? "(none)" : string.Join(",", ChunkFrames);
        public string Buffered { get { var (m, k) = Mixer.BufferedFrames; return $"{m}/{k}"; } }
    }

    private static float[] Fill(int n, float v) => Enumerable.Repeat(v, n).ToArray();

    /// <summary>Distinct value per sample index, so misalignment or reordering shows.</summary>
    private static float RampValue(int i) => i / 16384f;
    private static float[] Ramp(int start, int n) => Enumerable.Range(start, n).Select(RampValue).ToArray();

    private static string All(List<short> ch, float v) =>
        (ch.Count > 0 && ch.All(s => s == StereoMixer.FloatToInt16(v))).ToString();

    public static List<(string Name, string Got, string Want)> SelfTestCases()
    {
        var o = new List<(string, string, string)>();
        void Check(string n, string g, string w) => o.Add((n, g, w));

        // System audio idle (WASAPI loopback sends nothing while nothing plays),
        // mic delivering 100 ms per 100 ms drain.
        var h = new Harness();
        for (int tick = 0; tick < 10; tick++) { h.Mixer.AppendMic(Fill(100, 0.5f)); h.Mixer.Drain(); }
        Check("idle system audio: all mic audio streams", h.Ch1.Count.ToString(), "1000");
        Check("idle system audio: ch1 carries the mic", All(h.Ch1, 0.5f), "True");
        Check("idle system audio: ch0 is silence", All(h.Ch0, 0f), "True");
        Check("idle system audio: held back only until the stall threshold, then every drain",
            h.Chunks, "400,100,100,100,100,100,100");
        Check("idle system audio: nothing left buffered", h.Buffered, "0/0");

        // Mic idle while meeting audio delivers.
        h = new Harness();
        h.Mixer.AppendMeeting(Fill(1000, 0.5f));
        h.Mixer.Drain();
        Check("idle mic: all system audio streams", h.Ch0.Count.ToString(), "1000");
        Check("idle mic: ch0 carries system audio", All(h.Ch0, 0.5f), "True");
        Check("idle mic: ch1 is silence", All(h.Ch1, 0f), "True");

        // A stall shorter than the threshold is jitter: hold back, no padding.
        h = new Harness();
        h.Mixer.AppendMeeting(Ramp(0, 100));
        h.Mixer.AppendMic(Ramp(0, 100));
        h.Mixer.Drain();
        h.Mixer.AppendMic(Ramp(100, 250)); // system audio late by 250 ms (< 300 ms)
        h.Mixer.Drain();
        Check("short stall: the leading channel is held back", h.Chunks, "100");
        Check("short stall: nothing padded or dropped while held", h.Buffered, "0/250");
        h.Mixer.AppendMeeting(Ramp(100, 250));
        h.Mixer.Drain();
        Check("short stall: everything drains once the late channel catches up", h.Ch0.Count.ToString(), "350");
        Check("short stall: ch0 and ch1 stay sample-aligned", h.Ch0.SequenceEqual(h.Ch1).ToString(), "True");
        Check("short stall: no silence was inserted",
            h.Ch0.SequenceEqual(Ramp(0, 350).Select(StereoMixer.FloatToInt16)).ToString(), "True");

        // After a long stall, the channels resume aligned: a meeting sample is
        // drained with the mic sample captured at the same time, not with mic
        // audio from the start of the idle period.
        h = new Harness();
        h.Mixer.AppendMic(Fill(1000, 0.25f));
        h.Mixer.Drain();
        h.Clear();
        h.Mixer.AppendMeeting(Fill(100, 0.5f));
        h.Mixer.AppendMic(Fill(100, 0.75f));
        h.Mixer.Drain();
        Check("after a long stall: the next drain is one aligned chunk", h.Chunks, "100");
        Check("after a long stall: ch0 is the new system audio", All(h.Ch0, 0.5f), "True");
        Check("after a long stall: ch1 is the mic audio of the same moment", All(h.Ch1, 0.75f), "True");

        // A source that resumes part way through a drain interval: its first
        // samples line up with the other channel's newest ones, not older ones.
        h = new Harness();
        h.Mixer.AppendMic(Fill(1000, 0.25f));
        h.Mixer.Drain();
        h.Clear();
        h.Mixer.AppendMic(Fill(100, 0.75f));
        h.Mixer.AppendMeeting(Fill(50, 0.5f));        // resumes 50 ms into the interval
        h.Mixer.Drain();
        Check("resume mid-interval: the whole interval drains", h.Chunks, "100");
        Check("resume mid-interval: ch0 is silence, then the resumed audio",
            (h.Ch0.Count == 100 && h.Ch0.Take(50).All(s => s == 0) &&
             h.Ch0.Skip(50).All(s => s == StereoMixer.FloatToInt16(0.5f))).ToString(), "True");
        h.Clear();
        h.Mixer.AppendMeeting(Fill(100, 0.25f));
        h.Mixer.AppendMic(Fill(100, 0.125f));
        h.Mixer.Drain();
        Check("resume mid-interval: afterwards ch0 and ch1 are the same moment",
            (h.Chunks == "100" && All(h.Ch0, 0.25f) == "True" && All(h.Ch1, 0.125f) == "True").ToString(), "True");

        // A source late by more than the threshold, then delivering its backlog
        // at once: both sides get padded, after which the channels are aligned.
        h = new Harness();
        h.Mixer.AppendMic(Fill(400, 0.75f));          // system audio 400 ms late
        h.Mixer.Drain();
        h.Mixer.AppendMeeting(Fill(500, 0.5f));       // its 400 ms backlog + 100 ms current
        h.Mixer.AppendMic(Fill(100, 0.75f));
        h.Mixer.Drain();
        Check("late burst: the backlog drains in full, the mic padded to match", h.Chunks, "400,500");
        Check("late burst: the late audio is paired with silence, not dropped",
            (h.Ch0.Count(s => s == StereoMixer.FloatToInt16(0.5f)) == 500 &&
             h.Ch1.Count(s => s == StereoMixer.FloatToInt16(0.75f)) == 500).ToString(), "True");
        h.Clear();
        h.Mixer.AppendMeeting(Fill(100, 0.25f));
        h.Mixer.AppendMic(Fill(100, 0.125f));
        h.Mixer.Drain();
        Check("late burst: afterwards the channels drain aligned", h.Chunks, "100");
        Check("late burst: afterwards ch0 and ch1 are the same moment",
            (All(h.Ch0, 0.25f) == "True" && All(h.Ch1, 0.125f) == "True").ToString(), "True");

        // Jitter right after a late burst: the channel that was padded to match
        // the burst had delivered audio, so it is not idle, and a late packet on
        // it is held back as jitter rather than padded.
        h = new Harness();
        h.Mixer.AppendMic(Fill(400, 0.75f));
        h.Mixer.Drain();
        h.Mixer.AppendMeeting(Fill(500, 0.5f));
        h.Mixer.AppendMic(Fill(100, 0.75f));
        h.Mixer.Drain();
        h.Clear();
        h.Mixer.AppendMeeting(Fill(100, 0.5f));       // mic packet 100 ms late
        h.Mixer.Drain();
        Check("jitter after a late burst: the late mic is held back, not padded", h.Chunks, "(none)");
        h.Mixer.AppendMeeting(Fill(100, 0.25f));
        h.Mixer.AppendMic(Fill(100, 0.75f));          // the late packet
        h.Mixer.AppendMic(Fill(100, 0.125f));         // and the current one
        h.Mixer.Drain();
        Check("jitter after a late burst: both packets drain aligned", h.Chunks, "200");
        Check("jitter after a late burst: each mic sample pairs with its moment",
            (h.Ch0.Take(100).All(s => s == StereoMixer.FloatToInt16(0.5f)) &&
             h.Ch1.Take(100).All(s => s == StereoMixer.FloatToInt16(0.75f)) &&
             h.Ch0.Skip(100).All(s => s == StereoMixer.FloatToInt16(0.25f)) &&
             h.Ch1.Skip(100).All(s => s == StereoMixer.FloatToInt16(0.125f))).ToString(), "True");

        // Hard cap: with no drain at all, each buffer keeps only the newest 5 s.
        h = new Harness();
        for (int i = 0; i < 8; i++) h.Mixer.AppendMic(Ramp(i * 1000, 1000));
        Check("buffer cap: mic buffer holds at most 5 s", h.Buffered, "0/5000");
        h.Mixer.Drain();
        Check("buffer cap: the oldest mic audio is dropped",
            (h.Ch1.Count == 5000 && h.Ch1[0] == StereoMixer.FloatToInt16(RampValue(3000))).ToString(), "True");
        Check("buffer cap: the newest mic audio is kept",
            (h.Ch1.Count > 0 && h.Ch1[^1] == StereoMixer.FloatToInt16(RampValue(7999))).ToString(), "True");
        h = new Harness();
        h.Mixer.AppendMeeting(Fill(6000, 0.1f));
        Check("buffer cap: system audio buffer holds at most 5 s", h.Buffered, "5000/0");
        h.Mixer.AppendMic(Fill(6000, 0.1f));
        Check("buffer cap: each channel is capped on its own", h.Buffered, "5000/5000");

        // Pause during a stall: the drain pads and discards, so nothing is sent,
        // nothing accumulates, and resuming does not replay stale mic audio.
        h = new Harness();
        h.Mixer.SetPaused(true);
        h.Mixer.AppendMic(Fill(1000, 0.25f));
        h.Mixer.Drain();
        Check("paused during a stall: nothing is sent", h.Chunks, "(none)");
        Check("paused during a stall: the mic buffer is discarded, not kept", h.Buffered, "0/0");
        h.Mixer.SetPaused(false);
        h.Mixer.AppendMeeting(Fill(100, 0.5f));
        h.Mixer.AppendMic(Fill(100, 0.75f));
        h.Mixer.Drain();
        Check("resumed after a stall: one aligned chunk", h.Chunks, "100");
        Check("resumed after a stall: ch1 is current mic audio", All(h.Ch1, 0.75f), "True");

        // Mute during a stall: the stream continues, muted channel zeroed.
        h = new Harness();
        h.Mixer.SetMicMuted(true);
        h.Mixer.AppendMic(Fill(1000, 0.5f));
        h.Mixer.Drain();
        Check("mic muted while system audio is idle: silence still streams", h.Ch1.Count.ToString(), "1000");
        Check("mic muted while system audio is idle: ch1 is zeroed", All(h.Ch1, 0f), "True");
        Check("mic muted while system audio is idle: ch0 is zeroed", All(h.Ch0, 0f), "True");
        h = new Harness();
        h.Mixer.SetMeetingMuted(true);
        h.Mixer.AppendMic(Fill(1000, 0.5f));
        h.Mixer.Drain();
        Check("system audio muted and idle: the mic streams", All(h.Ch1, 0.5f), "True");
        Check("system audio muted and idle: ch0 is silence", All(h.Ch0, 0f), "True");

        // Stop's final flush sends the remainder even below the stall threshold.
        h = new Harness();
        h.Mixer.AppendMic(Fill(200, 0.5f));
        h.Mixer.Drain();
        Check("before Stop: a 200 ms lead is held back", h.Chunks, "(none)");
        h.Mixer.Stop();
        Check("Stop flushes the held-back mic audio", h.Chunks, "200");
        Check("Stop pads the idle channel with silence", All(h.Ch0, 0f), "True");
        Check("Stop leaves nothing buffered", h.Buffered, "0/0");

        return o;
    }
}
