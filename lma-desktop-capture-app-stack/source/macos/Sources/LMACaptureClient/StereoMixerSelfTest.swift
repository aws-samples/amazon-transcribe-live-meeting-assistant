import Foundation

/// `--selftest` cases for `StereoMixer`, as (name, got, want): a channel that
/// delivers nothing, a short stall that must not be padded, recovery after a
/// long stall, the buffer cap, pause, mute and the final flush on stop. The
/// mixer is driven directly (no timer, no capture devices) at 1 kHz, so a frame
/// count reads as milliseconds. Foundation only, like ConsentSelfTest.swift. The
/// Windows client's StereoMixerSelfTest.cs checks the same behaviour.
enum StereoMixerSelfTest {
    private static let rate = 1000

    /// A mixer whose onChunk decodes every emitted chunk back into per-channel samples.
    private final class Harness {
        var ch0: [Int16] = []
        var ch1: [Int16] = []
        var chunkFrames: [Int] = []
        private(set) var mixer: StereoMixer!

        init() {
            mixer = StereoMixer(sampleRate: StereoMixerSelfTest.rate) { [unowned self] data in
                let bytes = [UInt8](data)
                self.chunkFrames.append(bytes.count / 4)
                var i = 0
                while i + 3 < bytes.count {
                    self.ch0.append(Int16(bitPattern: UInt16(bytes[i]) | (UInt16(bytes[i + 1]) << 8)))
                    self.ch1.append(Int16(bitPattern: UInt16(bytes[i + 2]) | (UInt16(bytes[i + 3]) << 8)))
                    i += 4
                }
            }
        }

        func clear() { ch0 = []; ch1 = []; chunkFrames = [] }
        var chunks: String { chunkFrames.isEmpty ? "(none)" : chunkFrames.map(String.init).joined(separator: ",") }
        var buffered: String { let b = mixer.bufferedFrames; return "\(b.meeting)/\(b.mic)" }
    }

    private static func fill(_ n: Int, _ v: Float) -> [Float] { [Float](repeating: v, count: n) }

    /// Distinct value per sample index, so misalignment or reordering shows.
    private static func rampValue(_ i: Int) -> Float { Float(i) / 16384 }
    private static func ramp(_ start: Int, _ n: Int) -> [Float] { (start..<(start + n)).map(rampValue) }

    private static func all(_ ch: [Int16], _ v: Float) -> String {
        let want = StereoMixer.floatToInt16(v)
        return "\(!ch.isEmpty && ch.allSatisfy { $0 == want })"
    }

    static func cases() -> [(String, String, String)] {
        var out: [(String, String, String)] = []
        func check(_ name: String, _ got: String, _ want: String) { out.append((name, got, want)) }

        // System audio idle (a loopback source that sends nothing while nothing
        // plays), mic delivering 100 ms per 100 ms drain.
        var h = Harness()
        for _ in 0..<10 { h.mixer.appendMic(fill(100, 0.5)); h.mixer.drain() }
        check("idle system audio: all mic audio streams", "\(h.ch1.count)", "1000")
        check("idle system audio: ch1 carries the mic", all(h.ch1, 0.5), "true")
        check("idle system audio: ch0 is silence", all(h.ch0, 0), "true")
        check("idle system audio: held back only until the stall threshold, then every drain",
              h.chunks, "400,100,100,100,100,100,100")
        check("idle system audio: nothing left buffered", h.buffered, "0/0")

        // Mic idle while meeting audio delivers.
        h = Harness()
        h.mixer.appendMeeting(fill(1000, 0.5))
        h.mixer.drain()
        check("idle mic: all system audio streams", "\(h.ch0.count)", "1000")
        check("idle mic: ch0 carries system audio", all(h.ch0, 0.5), "true")
        check("idle mic: ch1 is silence", all(h.ch1, 0), "true")

        // A stall shorter than the threshold is jitter: hold back, no padding.
        h = Harness()
        h.mixer.appendMeeting(ramp(0, 100))
        h.mixer.appendMic(ramp(0, 100))
        h.mixer.drain()
        h.mixer.appendMic(ramp(100, 250)) // system audio late by 250 ms (< 300 ms)
        h.mixer.drain()
        check("short stall: the leading channel is held back", h.chunks, "100")
        check("short stall: nothing padded or dropped while held", h.buffered, "0/250")
        h.mixer.appendMeeting(ramp(100, 250))
        h.mixer.drain()
        check("short stall: everything drains once the late channel catches up", "\(h.ch0.count)", "350")
        check("short stall: ch0 and ch1 stay sample-aligned", "\(h.ch0 == h.ch1)", "true")
        check("short stall: no silence was inserted",
              "\(h.ch0 == ramp(0, 350).map(StereoMixer.floatToInt16))", "true")

        // After a long stall, the channels resume aligned: a meeting sample is
        // drained with the mic sample captured at the same time, not with mic
        // audio from the start of the idle period.
        h = Harness()
        h.mixer.appendMic(fill(1000, 0.25))
        h.mixer.drain()
        h.clear()
        h.mixer.appendMeeting(fill(100, 0.5))
        h.mixer.appendMic(fill(100, 0.75))
        h.mixer.drain()
        check("after a long stall: the next drain is one aligned chunk", h.chunks, "100")
        check("after a long stall: ch0 is the new system audio", all(h.ch0, 0.5), "true")
        check("after a long stall: ch1 is the mic audio of the same moment", all(h.ch1, 0.75), "true")

        // A source that resumes part way through a drain interval: its first
        // samples line up with the other channel's newest ones, not older ones.
        h = Harness()
        h.mixer.appendMic(fill(1000, 0.25))
        h.mixer.drain()
        h.clear()
        h.mixer.appendMic(fill(100, 0.75))
        h.mixer.appendMeeting(fill(50, 0.5))        // resumes 50 ms into the interval
        h.mixer.drain()
        check("resume mid-interval: the whole interval drains", h.chunks, "100")
        let m050 = StereoMixer.floatToInt16(0.5)
        check("resume mid-interval: ch0 is silence, then the resumed audio",
              "\(h.ch0.count == 100 && h.ch0.prefix(50).allSatisfy { $0 == 0 } && h.ch0.dropFirst(50).allSatisfy { $0 == m050 })",
              "true")
        h.clear()
        h.mixer.appendMeeting(fill(100, 0.25))
        h.mixer.appendMic(fill(100, 0.125))
        h.mixer.drain()
        check("resume mid-interval: afterwards ch0 and ch1 are the same moment",
              "\(h.chunks == "100" && all(h.ch0, 0.25) == "true" && all(h.ch1, 0.125) == "true")", "true")

        // A source late by more than the threshold, then delivering its backlog
        // at once: both sides get padded, after which the channels are aligned.
        h = Harness()
        h.mixer.appendMic(fill(400, 0.75))          // system audio 400 ms late
        h.mixer.drain()
        h.mixer.appendMeeting(fill(500, 0.5))       // its 400 ms backlog + 100 ms current
        h.mixer.appendMic(fill(100, 0.75))
        h.mixer.drain()
        check("late burst: the backlog drains in full, the mic padded to match", h.chunks, "400,500")
        let m05 = StereoMixer.floatToInt16(0.5), k075 = StereoMixer.floatToInt16(0.75)
        check("late burst: the late audio is paired with silence, not dropped",
              "\(h.ch0.filter { $0 == m05 }.count == 500 && h.ch1.filter { $0 == k075 }.count == 500)", "true")
        h.clear()
        h.mixer.appendMeeting(fill(100, 0.25))
        h.mixer.appendMic(fill(100, 0.125))
        h.mixer.drain()
        check("late burst: afterwards the channels drain aligned", h.chunks, "100")
        check("late burst: afterwards ch0 and ch1 are the same moment",
              "\(all(h.ch0, 0.25) == "true" && all(h.ch1, 0.125) == "true")", "true")

        // Jitter right after a late burst: the channel that was padded to match
        // the burst had delivered audio, so it is not idle, and a late packet on
        // it is held back as jitter rather than padded.
        h = Harness()
        h.mixer.appendMic(fill(400, 0.75))
        h.mixer.drain()
        h.mixer.appendMeeting(fill(500, 0.5))
        h.mixer.appendMic(fill(100, 0.75))
        h.mixer.drain()
        h.clear()
        h.mixer.appendMeeting(fill(100, 0.5))       // mic packet 100 ms late
        h.mixer.drain()
        check("jitter after a late burst: the late mic is held back, not padded", h.chunks, "(none)")
        h.mixer.appendMeeting(fill(100, 0.25))
        h.mixer.appendMic(fill(100, 0.75))          // the late packet
        h.mixer.appendMic(fill(100, 0.125))         // and the current one
        h.mixer.drain()
        check("jitter after a late burst: both packets drain aligned", h.chunks, "200")
        let j05 = StereoMixer.floatToInt16(0.5), j075 = StereoMixer.floatToInt16(0.75)
        let j025 = StereoMixer.floatToInt16(0.25), j0125 = StereoMixer.floatToInt16(0.125)
        check("jitter after a late burst: each mic sample pairs with its moment",
              "\(h.ch0.prefix(100).allSatisfy { $0 == j05 } && h.ch1.prefix(100).allSatisfy { $0 == j075 } && h.ch0.dropFirst(100).allSatisfy { $0 == j025 } && h.ch1.dropFirst(100).allSatisfy { $0 == j0125 })",
              "true")

        // Hard cap: with no drain at all, each buffer keeps only the newest 5 s.
        h = Harness()
        for i in 0..<8 { h.mixer.appendMic(ramp(i * 1000, 1000)) }
        check("buffer cap: mic buffer holds at most 5 s", h.buffered, "0/5000")
        h.mixer.drain()
        check("buffer cap: the oldest mic audio is dropped",
              "\(h.ch1.count == 5000 && h.ch1.first == StereoMixer.floatToInt16(rampValue(3000)))", "true")
        check("buffer cap: the newest mic audio is kept",
              "\(h.ch1.last == StereoMixer.floatToInt16(rampValue(7999)))", "true")
        h = Harness()
        h.mixer.appendMeeting(fill(6000, 0.1))
        check("buffer cap: system audio buffer holds at most 5 s", h.buffered, "5000/0")
        h.mixer.appendMic(fill(6000, 0.1))
        check("buffer cap: each channel is capped on its own", h.buffered, "5000/5000")

        // Pause during a stall: the drain pads and discards, so nothing is sent,
        // nothing accumulates, and resuming does not replay stale mic audio.
        h = Harness()
        h.mixer.setPaused(true)
        h.mixer.appendMic(fill(1000, 0.25))
        h.mixer.drain()
        check("paused during a stall: nothing is sent", h.chunks, "(none)")
        check("paused during a stall: the mic buffer is discarded, not kept", h.buffered, "0/0")
        h.mixer.setPaused(false)
        h.mixer.appendMeeting(fill(100, 0.5))
        h.mixer.appendMic(fill(100, 0.75))
        h.mixer.drain()
        check("resumed after a stall: one aligned chunk", h.chunks, "100")
        check("resumed after a stall: ch1 is current mic audio", all(h.ch1, 0.75), "true")

        // Mute during a stall: the stream continues, muted channel zeroed.
        h = Harness()
        h.mixer.setMicMuted(true)
        h.mixer.appendMic(fill(1000, 0.5))
        h.mixer.drain()
        check("mic muted while system audio is idle: silence still streams", "\(h.ch1.count)", "1000")
        check("mic muted while system audio is idle: ch1 is zeroed", all(h.ch1, 0), "true")
        check("mic muted while system audio is idle: ch0 is zeroed", all(h.ch0, 0), "true")
        h = Harness()
        h.mixer.setMeetingMuted(true)
        h.mixer.appendMic(fill(1000, 0.5))
        h.mixer.drain()
        check("system audio muted and idle: the mic streams", all(h.ch1, 0.5), "true")
        check("system audio muted and idle: ch0 is silence", all(h.ch0, 0), "true")

        // stop()'s final flush sends the remainder even below the stall threshold.
        h = Harness()
        h.mixer.appendMic(fill(200, 0.5))
        h.mixer.drain()
        check("before stop: a 200 ms lead is held back", h.chunks, "(none)")
        h.mixer.stop()
        check("stop flushes the held-back mic audio", h.chunks, "200")
        check("stop pads the idle channel with silence", all(h.ch0, 0), "true")
        check("stop leaves nothing buffered", h.buffered, "0/0")

        return out
    }
}
