namespace LMA;

/// <summary>
/// Shared engine controller used by BOTH the headless CLI (Program.cs) and the
/// system-tray GUI (TrayApp.cs). Owns the socket + mixer + capture lifecycle and
/// exposes simple, thread-safe operations (login, start, stop, pause, mute) plus
/// callbacks the UI can bind to. Keeping this UI-agnostic means the CLI path
/// (which the downloadable package ships) is unaffected by the GUI.
///
/// State transitions:
///   idle → (login) → authenticated → (start) → streaming ⇄ paused → (stop) → idle
///
/// Ported verbatim from macOS CaptureController.swift.
/// </summary>
public sealed class CaptureController
{
    public enum StateKind { Idle, SigningIn, Authenticated, Starting, Streaming, Stopping, Error }

    public readonly record struct State(StateKind Kind, string Message = "")
    {
        public static readonly State Idle = new(StateKind.Idle);
        public static readonly State SigningIn = new(StateKind.SigningIn);
        public static readonly State Authenticated = new(StateKind.Authenticated);
        public static readonly State Starting = new(StateKind.Starting);
        public static readonly State Streaming = new(StateKind.Streaming);
        public static readonly State Stopping = new(StateKind.Stopping);
        public static State Err(string m) => new(StateKind.Error, m);
    }

    public Config Config { get; }
    /// <summary>
    /// Keeps the access token fresh while signed in (issue #535). Lives on the
    /// CONTROLLER, not the socket, so it survives Stop/Start and keeps
    /// refreshing while nothing is streaming — that is what makes a Start an
    /// hour later succeed instead of 401ing.
    /// </summary>
    private TokenStore? _tokenStore;
    private TranscriberSocket? _socket;
    private StereoMixer? _mixer;
    private AudioCapture? _capture;
    private WavTee? _tee;
    private VideoSocket? _videoSocket;
    private VideoCapture? _videoCapture;
    private DateTime _audioStartUtc;
    private readonly object _lock = new();
    private State _state = State.Idle;

    // UI callbacks (invoked directly; UI layers marshal to their own thread).
    public Action<State>? OnStateChange;
    public Action<float, float, bool, bool>? OnLevels; // meetingRMS, micRMS, connected, paused
    public Action<string>? OnLog;
    /// <summary>
    /// Fired when the chosen video source became unavailable and capture fell
    /// back to something else (e.g. the selected window closed, so the whole
    /// display is now being recorded). Privacy-relevant, so it is surfaced
    /// rather than logged quietly.
    /// </summary>
    public Action<string>? OnVideoFallback;

    /// <summary>The callId of the active/most-recent stream (for "Open in LMA" deep link).</summary>
    public string ActiveCallId { get; private set; } = "";

    public CaptureController(Config config)
    {
        Config = config;
        // A token supplied up front (LMA_ACCESS_TOKEN / --token, plus an optional
        // refresh token) deserves the same upkeep as one we signed in for.
        if (!string.IsNullOrEmpty(config.AccessToken)) InstallTokenStore();
    }

    public State CurrentState { get { lock (_lock) { return _state; } } }

    private void SetState(State s)
    {
        lock (_lock) { _state = s; }
        OnStateChange?.Invoke(s);
    }

    private void Log(string msg) => OnLog?.Invoke(msg);

    // MARK: - Auth

    /// <summary>Sign in via SRP and store tokens on the config. `password` is not retained.</summary>
    public async Task<bool> LoginAsync(string username, string password)
    {
        SetState(State.SigningIn);
        try
        {
            var tokens = await Srp.LoginAsync(
                username, password,
                Config.UserPoolId, Config.ClientId, Config.EffectiveRegion);
            Config.Username = username;
            Config.AccessToken = tokens.AccessToken;
            Config.IdToken = tokens.IdToken;
            // KEEP the refresh token. Discarding it here is the root cause of
            // issue #535 — without it the ~1 h access token cannot be renewed
            // and the meeting is lost to a forced re-sign-in.
            Config.RefreshToken = tokens.RefreshToken;
            InstallTokenStore();
            Log($"Signed in as {username}");
            SetState(State.Authenticated);
            return true;
        }
        catch (Exception e)
        {
            Log($"Login failed: {e.Message}");
            SetState(State.Err(e.Message));
            return false;
        }
    }

    /// <summary>
    /// Build the refresher for the tokens now on `Config` and start its
    /// proactive schedule. Refreshed tokens are mirrored back onto `Config` so
    /// everything that reads it (IsAuthenticated, VideoSocket) stays correct.
    /// </summary>
    private void InstallTokenStore()
    {
        _tokenStore?.Invalidate();
        var store = new TokenStore(Config.AccessToken, Config.IdToken, Config.RefreshToken,
                                   Config.ClientId, Config.EffectiveRegion);
        store.OnRefresh = (access, id) =>
        {
            Config.AccessToken = access;
            Config.IdToken = id;
        };
        store.OnLog = msg => Log(msg);
        _tokenStore = store;
        store.ArmProactiveRefresh();
    }

    /// <summary>True when we already have an access token (pasted or from a prior login).</summary>
    public bool IsAuthenticated
    {
        get
        {
            var s = CurrentState;
            if (s.Kind == StateKind.Streaming) return true;
            return !string.IsNullOrEmpty(Config.AccessToken) || s.Kind == StateKind.Authenticated;
        }
    }

    /// <summary>
    /// Sign out: stop any active stream, clear tokens, return to idle. The
    /// remembered login id (if any) is left intact so the field can prefill.
    /// </summary>
    public void Logout()
    {
        if (_socket != null) Stop();
        _tokenStore?.Invalidate();   // stop refreshing on behalf of a signed-out user
        _tokenStore = null;
        Config.AccessToken = "";
        Config.IdToken = "";
        Config.RefreshToken = "";
        Log("Signed out");
        SetState(State.Idle);
    }

    /// <summary>
    /// The access token was rejected AND could not be renewed (revoked refresh
    /// token, changed password, deleted user). Stop the stream and fall back to
    /// the signed-out state CARRYING the reason, so the panel re-shows the
    /// sign-in form with the error. The process stays alive — only the session
    /// is over, not the app.
    /// </summary>
    private void HandleFatalAuth(string message)
    {
        Log("Token rejected — sign in again.");
        _tokenStore?.Invalidate();
        _tokenStore = null;
        // Clearing the tokens is what makes `IsAuthenticated` false, and that is
        // what puts the sign-in form (and this error text) back on screen.
        Config.AccessToken = "";
        Config.IdToken = "";
        Config.RefreshToken = "";
        // Set the error BEFORE Stop(): the panel decides on the streaming→false
        // transition whether the stop was clean (it must not announce "your
        // meeting is being processed" for a dead session), and Stop()'s first
        // act is a transition to Stopping. Passing it as the final state too
        // keeps the async teardown from overwriting it with idle.
        SetState(State.Err(message));
        if (_socket != null) Stop(State.Err(message));
    }

    // MARK: - Streaming lifecycle

    /// <summary>
    /// Begin capture + streaming. Uses a fresh callId per session unless the
    /// caller set one on the config. Safe to call only when authenticated.
    /// </summary>
    // Settings (persisted by the GUI, applied at start). Empty = use the
    // config/CLI value, so the headless CLI path is completely unaffected.
    /// <summary>Speaker label for the mic channel (ch_1 → AgentId). GUI default: the signed-in email.</summary>
    public string MicLabel = "";
    /// <summary>Speaker label for the system-audio channel (ch_0 → FromNumber).</summary>
    public string SystemLabel = "";
    /// <summary>
    /// Ask Transcribe to tell apart individual voices on the system/meeting
    /// channel (ch_0), appending (spk_0), (spk_1), … to SystemLabel.
    ///
    /// Nullable because null means "not set by the GUI", so the config/CLI value
    /// (--diarize-system / LMA_DIARIZE_SYSTEM) stands — the same convention the
    /// empty-string labels above use. A plain bool would default to false and
    /// silently override the CLI flag, since the headless path never pushes
    /// settings to the controller.
    /// </summary>
    public bool? DiarizeSystemChannel;
    /// <summary>Same for the mic channel (ch_1) — a shared conference-room microphone.</summary>
    public bool? DiarizeMicChannel;
    /// <summary>MMDevice ID of the mic to capture from. Empty = system default.</summary>
    public string MicDeviceId = "";
    /// <summary>Also capture and stream desktop video (screen or window). Default off.</summary>
    public bool VideoEnabled = false;
    /// <summary>Persisted video source id ("display:&lt;name&gt;" / "window:&lt;handle&gt;"; "" = primary display).</summary>
    public string VideoSourceId = "";
    /// <summary>True while a video stream is running for the active call (UI badge).</summary>
    public bool IsVideoActive { get; private set; }

    // Auto-stop after N minutes of silence (SilenceAutoStop.cs). Off by default.
    /// <summary>
    /// Minutes, 0 = off, set by the GUI from Settings. A launch value
    /// (--auto-stop-silence / LMA_AUTO_STOP_SILENCE, Config.AutoStopSilenceMinutes)
    /// wins over it for that run. null = no GUI value.
    /// </summary>
    public int? AutoStopSilenceMinutes;
    /// <summary>
    /// The warning before an auto-stop (any thread; UI layers marshal): seconds
    /// left, or null when the warning ends (sound returned, paused, Keep
    /// recording, or the recording stopped).
    /// </summary>
    public Action<int?>? OnAutoStopWarning;
    /// <summary>The recording is being stopped for silence, with the reason. Fired just before the normal Stop().</summary>
    public Action<string>? OnAutoStopped;
    /// <summary>The timer for the current recording; guarded by _silenceLock.</summary>
    private SilenceAutoStop _silence = new(0);
    private readonly object _silenceLock = new();
    /// <summary>The auto-stop timeout in force for a recording started now (0 = off).</summary>
    public int EffectiveAutoStopMinutes =>
        SilenceAutoStop.NormalizedMinutes(Config.AutoStopSilenceMinutes ?? AutoStopSilenceMinutes ?? 0);

    // Meeting consent (see Consent.cs). Set by the GUI (or the CLI) before
    // Start(); null when the deployment needs no consent step.
    /// <summary>The `consent` field of START.</summary>
    public Dictionary<string, object>? ConsentPayload;
    /// <summary>An evidence screenshot taken before Start, sent once after START.</summary>
    public byte[]? ConsentEvidenceJpeg;
    /// <summary>A CONSENT_STATE frame for the active meeting (any thread; UI layers marshal).</summary>
    public Action<Consent.State>? OnConsentState;
    // An opt-in meeting's video lane waits for its consent: the transcriber
    // refuses a video stream until the meeting may be captured. 0: no wait (the
    // start path starts the video); 1: waiting; 2: claimed. Whoever moves it
    // from 1 to 2 -- the start path or the consent answer, on different
    // threads -- starts the video, so it starts once.
    private int _videoAwaitsConsent;
    private volatile bool _consentAllowsCapture;

    /// <summary>
    /// The deployment's consent settings, read from the transcriber (see
    /// ConsentSettingsFetcher). null when it did not answer.
    /// </summary>
    public Task<Consent.Settings?> FetchConsentSettingsAsync() =>
        string.IsNullOrEmpty(Config.AccessToken)
            ? Task.FromResult<Consent.Settings?>(null)
            : ConsentSettingsFetcher.FetchAsync(Config, _tokenStore);

    /// <summary>
    /// The user reported that a participant objected. The transcriber stops
    /// transcribing and recording at once, ends the meeting and records the
    /// objection, so this stops capture without an END of its own.
    /// </summary>
    public void ReportObjection(string participantName)
    {
        var sock = _socket;
        if (sock == null) return;
        sock.SendConsentFrame(Consent.ObjectionFrame(participantName));
        Log(sock.IsConnected
            ? "Objection reported — recording stopped."
            : "Recording stopped. The connection was down, so the objection may not have been "
              + "recorded on the meeting.");
        // A moment for the frame to go out before the socket closes.
        Task.Delay(TimeSpan.FromMilliseconds(300)).ContinueWith(_ =>
        {
            // Unless the transcriber's answer to the objection already stopped it.
            if (ReferenceEquals(_socket, sock) && CurrentState.Kind == StateKind.Streaming) Stop(sendEnd: false);
        });
    }

    /// <summary>An evidence screenshot taken while streaming: sent for this meeting now.</summary>
    public void SendConsentEvidence(byte[] jpeg, string note)
    {
        var frame = Consent.EvidenceFrame(jpeg, DateTime.UtcNow, note);
        if (frame == null) { Log("The evidence screenshot is too large to send."); return; }
        _socket?.SendConsentFrame(frame);
    }

    /// <summary>
    /// The transcriber's word on this meeting's consent. captureAllowed false
    /// means it has ended the meeting: stop here too, with no END.
    /// </summary>
    private void HandleConsentState(Consent.State state, TranscriberSocket sock)
    {
        OnConsentState?.Invoke(state);
        if (!ReferenceEquals(_socket, sock)) return;
        if (state.CaptureAllowed == true)
        {
            _consentAllowsCapture = true;
            if (CurrentState.Kind == StateKind.Streaming && Interlocked.CompareExchange(ref _videoAwaitsConsent, 2, 1) == 1)
            {
                StartVideoIfEnabled();
            }
        }
        if (!state.StopsCapture) return;
        var text = Consent.Describe(state);
        Log(text);
        // An objection ends a meeting that was recorded until then; anything else
        // (refused, consent not recorded) means nothing was captured.
        bool objected = state.Status == "objected" || state.Code == "OBJECTION_RECEIVED";
        Stop(objected ? null : State.Err(text), sendEnd: false);
    }

    /// <summary>
    /// Whether this download can continue an existing meeting: its
    /// lma-config.json names LMA's REST API (apiEndpoint) or, from an older
    /// stack, its AppSync endpoint (graphqlEndpoint).
    /// </summary>
    public bool CanContinueMeetings => MeetingReopen.ChooseTarget(Config.ApiEndpoint, Config.GraphqlEndpoint) != null;

    /// <summary>
    /// Ask LMA to reopen an existing meeting for one more capture session
    /// (MeetingReopen.cs). On success, pass the answer's CallId and session number
    /// to Start(callId, sessionNumber).
    /// </summary>
    public async Task<MeetingReopen.Result> ReopenMeetingAsync(string callId)
    {
        if (!CanContinueMeetings)
            return MeetingReopen.Result.Fail(new MeetingReopen.Failure(MeetingReopen.FailureKind.NotConfigured));
        if (_tokenStore is { NeedsRefreshBeforeUse: true }) await _tokenStore.RefreshIfNeededAsync();
        var idToken = _tokenStore?.IdToken ?? Config.IdToken;
        // The REST API takes the ID token only; AppSync also took the access token.
        var onRest = MeetingReopen.ChooseTarget(Config.ApiEndpoint, Config.GraphqlEndpoint)?.Rest == true;
        var token = string.IsNullOrEmpty(idToken) && !onRest ? (_tokenStore?.AccessToken ?? Config.AccessToken) : idToken;
        if (string.IsNullOrEmpty(token))
            return MeetingReopen.Result.Fail(new MeetingReopen.Failure(MeetingReopen.FailureKind.Unavailable,
                Message: "You are not signed in."));
        return await MeetingReopen.ReopenAsync(Config.ApiEndpoint, Config.GraphqlEndpoint, token, callId);
    }

    /// <summary>
    /// Begin capture + streaming. `sessionNumber` is set only to continue an
    /// existing meeting: the session reopenMeeting answered for `callId`. 0 (the
    /// default) starts a new meeting.
    /// </summary>
    public void Start(string? callId = null, int sessionNumber = 0)
    {
        if (string.IsNullOrEmpty(Config.AccessToken)) { SetState(State.Err("Not signed in")); return; }
        SetState(State.Starting);

        Config.CallId = Config.SessionCallId(callId, Config.ConfiguredCallId, DateTime.UtcNow);
        Config.SessionNumber = sessionNumber;
        ActiveCallId = Config.CallId;

        // Apply Settings overrides: speaker labels ride the START frame as
        // AgentId (mic/ch_1) and FromNumber (system/ch_0).
        if (!string.IsNullOrEmpty(MicLabel)) Config.AgentId = MicLabel;
        if (!string.IsNullOrEmpty(SystemLabel)) Config.FromNumber = SystemLabel;
        // Per-channel speaker identification: only the GUI sets these, so leave
        // the CLI/env value alone when null.
        if (DiarizeSystemChannel.HasValue) Config.DiarizeSystemChannel = DiarizeSystemChannel.Value;
        if (DiarizeMicChannel.HasValue) Config.DiarizeMicChannel = DiarizeMicChannel.Value;

        var sock = new TranscriberSocket(Config, _tokenStore);
        var mix = new StereoMixer(Config.SampleRate, chunk => sock.SendPcm(chunk));
        var cap = new AudioCapture(mix, Config.SampleRate, MicDeviceId);

        // Optional: tee the exact streamed PCM to a local stereo WAV for offline
        // verification (per-channel RMS proves ch0=system / ch1=mic, not swapped).
        if (!string.IsNullOrEmpty(Config.DebugWavPath))
        {
            _tee = WavTee.Create(Config.DebugWavPath, Config.SampleRate, 2);
            mix.Tee = _tee;
            if (_tee != null) Console.WriteLine($"  debug-wav: {Config.DebugWavPath} (ch0=Left=system, ch1=Right=mic)");
        }

        sock.OnStateChange = connected => mix.SetConnected(connected);
        sock.ConsentPayload = ConsentPayload;
        _consentAllowsCapture = false;
        _videoAwaitsConsent = ConsentPayload != null
            && ConsentPayload.TryGetValue("mode", out var mode) && Equals(mode, "opt_in") ? 1 : 0;
        if (ConsentEvidenceJpeg is { } jpeg
            && Consent.EvidenceFrame(jpeg, DateTime.UtcNow,
                   "Captured in the Desktop Capture App before recording started") is { } evidence)
        {
            sock.SendConsentFrame(evidence);
        }
        sock.OnConsentState = state => HandleConsentState(state, sock);
        sock.OnFatalAuth = HandleFatalAuth;
        mix.OnLevels = (m, k, connected, paused) => OnLevels?.Invoke(m, k, connected, paused);
        mix.OnMeter = reading => ObserveSilence(reading, mix);

        lock (_silenceLock) { _silence = new SilenceAutoStop(EffectiveAutoStopMinutes); }
        _socket = sock; _mixer = mix; _capture = cap;

        sock.Connect();
        mix.Start();
        _audioStartUtc = DateTime.UtcNow;
        try
        {
            cap.Start();
            Log($"Streaming {ActiveCallId}");
            SetState(State.Streaming);
            // An opt-in meeting starts its video once its consent allows capture
            // (HandleConsentState), unless that already happened.
            if (Volatile.Read(ref _videoAwaitsConsent) == 0)
            {
                StartVideoIfEnabled();
            }
            else if (_consentAllowsCapture && Interlocked.CompareExchange(ref _videoAwaitsConsent, 2, 1) == 1)
            {
                StartVideoIfEnabled();
            }
        }
        catch (Exception e)
        {
            Log($"Capture failed: {e.Message}");
            SetState(State.Err(e.Message));
        }
    }

    /// <summary>
    /// Start the optional desktop-video lane: a second capture (screen/window)
    /// feeding fMP4 fragments over a second websocket. Best-effort — failures
    /// here never touch the audio path.
    /// </summary>
    private void StartVideoIfEnabled()
    {
        if (!VideoEnabled) return;
        var vSock = new VideoSocket(Config);
        var vCap = new VideoCapture(VideoSourceId, seg => vSock.SendSegment(seg));
        vCap.OnFirstFrame = () =>
        {
            if (vCap.FirstFrameDate is { } first)
                vSock.VideoTimeOffsetMs = Math.Max(0, (int)(first - _audioStartUtc).TotalMilliseconds);
        };
        vSock.OnOverflow = () =>
        {
            StopVideo(sendEnd: false);
            Log("Screen video stopped (connection lost); audio unaffected");
        };
        vCap.OnFallback = msg => OnVideoFallback?.Invoke(msg);
        vCap.OnFailed = msg =>
        {
            Log($"Screen video failed (audio unaffected): {msg}");
            StopVideo(sendEnd: false);
        };
        // The transcriber refused the video (screen video is off for the
        // deployment) or stopped it for the meeting's consent: stop the video
        // lane for this meeting, without END_VIDEO, and say why. Audio continues.
        vSock.OnRefused = msg =>
        {
            StopVideo(sendEnd: false);
            Log(msg);
            OnVideoFallback?.Invoke(msg);
        };
        _videoSocket = vSock;
        _videoCapture = vCap;
        vSock.Connect();
        try
        {
            vCap.Start();
            IsVideoActive = true;
            Log("Streaming with screen video");
        }
        catch (Exception e)
        {
            Log($"Screen video failed to start (audio unaffected): {e.Message}");
            StopVideo(sendEnd: false);
        }
    }

    /// <summary>
    /// Tear down the video lane. When sendEnd, flush the encoder's final
    /// fragments and send END_VIDEO so the server finalizes the recording.
    /// </summary>
    private void StopVideo(bool sendEnd)
    {
        var vCap = _videoCapture;
        var vSock = _videoSocket;
        if (vCap == null && vSock == null) return;
        IsVideoActive = false;
        _videoCapture = null;
        _videoSocket = null;
        _ = Task.Run(async () =>
        {
            // Stopping the recorder flushes remaining fMP4 fragments through the
            // callback stream BEFORE we send END_VIDEO/close.
            if (vCap != null) await vCap.StopAsync();
            if (sendEnd)
            {
                vSock?.BeginClose();
                vSock?.SendEnd();
                await Task.Delay(TimeSpan.FromMilliseconds(400));
                vSock?.Close();
            }
            else
            {
                vSock?.Close();
            }
        });
    }

    /// <summary>
    /// Stop: send END, tear down capture + socket, return to authenticated/idle.
    ///
    /// `finalState` overrides where we land. The fatal-auth path needs it: this
    /// teardown finishes asynchronously and would otherwise overwrite the error
    /// state with idle, swallowing the reason the stream stopped.
    /// </summary>
    /// <summary>
    /// Stop: send END, tear down capture + socket. `sendEnd` is false when the
    /// transcriber already ended the meeting for its consent; the video lane is
    /// then closed without END_VIDEO too, since the server finalized it.
    /// </summary>
    public void Stop(State? finalState = null, bool sendEnd = true)
    {
        SetState(State.Stopping);
        EndSilenceTimer();
        StopVideo(sendEnd: sendEnd);
        _capture?.Stop();
        _mixer?.Stop();
        _tee?.Finish();
        _socket?.BeginClose();   // mark intentional first so teardown stays quiet
        if (sendEnd) _socket?.SendEnd();
        var sock = _socket;
        Task.Delay(TimeSpan.FromMilliseconds(400)).ContinueWith(_ =>
        {
            sock?.Close();
            _socket = null; _mixer = null; _capture = null; _tee = null;
            SetState(finalState
                ?? (string.IsNullOrEmpty(Config.AccessToken) ? State.Idle : State.Authenticated));
        });
    }

    // MARK: - Auto-stop after silence

    /// <summary>
    /// One per-second reading of the captured audio from the active mixer (mixer
    /// timer thread). Paused is asked of the mixer.
    /// </summary>
    private void ObserveSilence(SilenceAutoStop.Reading reading, StereoMixer mix)
    {
        if (!ReferenceEquals(_mixer, mix) || CurrentState.Kind != StateKind.Streaming) return;
        SilenceAutoStop.Event e;
        int minutes;
        lock (_silenceLock)
        {
            e = _silence.Observe(reading, mix.IsPaused);
            minutes = _silence.Minutes;
        }
        HandleSilence(e, minutes);
    }

    /// <summary>The user chose Keep recording: a full silence window starts again.</summary>
    public void KeepRecording()
    {
        if (CurrentState.Kind != StateKind.Streaming) return;
        SilenceAutoStop.Event e;
        int minutes;
        lock (_silenceLock) { e = _silence.KeepRecording(); minutes = _silence.Minutes; }
        HandleSilence(e, minutes);
        if (e.Kind == SilenceAutoStop.EventKind.WarningCleared) Log("Recording continues.");
    }

    private void HandleSilence(SilenceAutoStop.Event e, int minutes)
    {
        switch (e.Kind)
        {
            case SilenceAutoStop.EventKind.WarningStarted:
            case SilenceAutoStop.EventKind.Countdown:
                OnAutoStopWarning?.Invoke(e.SecondsLeft);
                break;
            case SilenceAutoStop.EventKind.WarningCleared:
                OnAutoStopWarning?.Invoke(null);
                break;
            case SilenceAutoStop.EventKind.TimedOut:
                // Exactly what the Stop button does: END, then capture and socket
                // torn down, so LMA finalizes the meeting as for a manual stop.
                // Off the mixer's timer thread, since Stop() stops that timer.
                var reason = SilenceAutoStop.StopReason(minutes);
                Log(reason);
                OnAutoStopWarning?.Invoke(null);
                OnAutoStopped?.Invoke(reason);
                Task.Run(() => Stop());
                break;
        }
    }

    /// <summary>Disarm the timer when a recording ends, and end any warning on screen.</summary>
    private void EndSilenceTimer()
    {
        bool wasWarning;
        lock (_silenceLock)
        {
            wasWarning = _silence.IsWarning;
            _silence = new SilenceAutoStop(0);
        }
        if (wasWarning) OnAutoStopWarning?.Invoke(null);
    }

    // MARK: - Controls (no-ops when not streaming)

    public void SetPaused(bool p) { _mixer?.SetPaused(p); _videoCapture?.SetPaused(p); }
    public void SetMicMuted(bool m) => _mixer?.SetMicMuted(m);
    public void SetMeetingMuted(bool m) => _mixer?.SetMeetingMuted(m);

    public bool IsPaused => _mixer?.IsPaused ?? false;
    public bool IsMicMuted => _mixer?.IsMicMuted ?? false;
    public bool IsMeetingMuted => _mixer?.IsMeetingMuted ?? false;

    /// <summary>
    /// URL to open the active meeting in the LMA web UI, or the meetings list if
    /// nothing is streaming.
    ///
    /// Uses the configured `webEndpoint` (the web-app CloudFront distribution),
    /// which is DIFFERENT from the WebSocket endpoint host — deriving it from the
    /// WS host yields a 404. Only if webEndpoint is unset do we fall back to the
    /// WS host (best effort).
    /// </summary>
    public string? LmaUrl()
    {
        var baseUrl = Config.WebEndpoint;
        if (string.IsNullOrEmpty(baseUrl))
        {
            try { baseUrl = $"https://{new Uri(Config.Endpoint).Host}/"; }
            catch { return null; }
        }
        // Normalize to "https://host/" (strip any trailing slash, then add one).
        if (baseUrl.EndsWith("/")) baseUrl = baseUrl.Substring(0, baseUrl.Length - 1);
        var s = $"{baseUrl}/#/calls";
        if (!string.IsNullOrEmpty(ActiveCallId))
        {
            // encodeURIComponent-equivalent (Uri.EscapeDataString matches JS
            // encodeURIComponent's unreserved set: A-Za-z0-9-_.!~*'() ).
            s += "/" + Uri.EscapeDataString(ActiveCallId);
        }
        return s;
    }
}
