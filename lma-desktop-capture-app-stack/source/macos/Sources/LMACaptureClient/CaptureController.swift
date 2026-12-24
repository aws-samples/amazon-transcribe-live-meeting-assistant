import Foundation

/// Shared engine controller used by BOTH the headless CLI (main.swift) and the
/// menu-bar GUI (MenuBarApp.swift). Owns the socket + mixer + capture lifecycle
/// and exposes simple, thread-safe operations (login, start, stop, pause, mute)
/// plus callbacks the UI can bind to. Keeping this UI-agnostic means the CLI
/// path (which the downloadable package ships) is unaffected by the GUI.
///
/// State transitions:
///   idle → (login) → authenticated → (start) → streaming ⇄ paused → (stop) → idle
final class CaptureController {
    enum State: Equatable {
        case idle
        case signingIn
        case authenticated
        case starting
        case streaming
        case stopping
        case error(String)
    }

    /// Decides, from the STREAM of state changes, when a recording session began
    /// and whether it ended well — so the UI announces "your meeting is being
    /// processed" only when a meeting actually got uploaded.
    ///
    /// Why a tracker and not a test on the new state alone: teardown always
    /// passes through `.stopping`, for a clean Stop AND for a fatal auth, so
    /// `.stopping` carries no information about the outcome. Judging it in
    /// isolation is what made a dead session (token rejected, nothing sent)
    /// announce a successful upload with a link to a meeting that was never
    /// created. Instead `.stopping` is treated as "still in flight" and the
    /// outcome is taken from the TERMINAL state that follows it: `.error` failed,
    /// `.authenticated`/`.idle` succeeded.
    ///
    /// This also removes any dependence on the order in which the fatal-auth path
    /// happens to set its states, which is a fragile thing to rely on. Pure and
    /// sequence-tested in SelfTest.
    struct SessionTracker {
        enum Event: Equatable {
            case none
            case started
            case ended(succeeded: Bool)
        }

        /// True while a recording session is in flight (including during teardown).
        private(set) var active = false

        mutating func observe(_ state: State) -> Event {
            switch state {
            case .streaming:
                if active { return .none }   // repeat/no-op
                active = true
                return .started
            case .stopping, .starting, .signingIn:
                // Transient: a session may still be in flight, so decide nothing.
                return .none
            case .error:
                guard active else { return .none }   // e.g. a sign-in or pre-stream failure
                active = false
                return .ended(succeeded: false)
            case .authenticated, .idle:
                guard active else { return .none }
                active = false
                return .ended(succeeded: true)
            }
        }
    }

    private(set) var config: Config
    /// Keeps the access token fresh while signed in. Lives on the CONTROLLER, not
    /// the socket, so it survives Stop/Start and keeps refreshing while nothing
    /// is streaming — that is what makes a Start an hour later succeed instead of
    /// 401ing (issue #535).
    private var tokenStore: TokenStore?
    private var socket: TranscriberSocket?
    private var mixer: StereoMixer?
    private var capture: AudioCapture?
    private var videoSocket: VideoSocket?
    private var videoCapture: VideoCapture?
    /// The in-flight `start()` continuation (capture bring-up). Held so stop()
    /// can cancel it — see the comment at its creation site.
    private var startTask: Task<Void, Never>?
    /// When the audio stream started — baseline for videoTimeOffsetMs.
    private var audioStartDate: Date?
    private let lock = NSLock()
    private var _state: State = .idle

    // UI callbacks (invoked on the main queue).
    var onStateChange: ((State) -> Void)?
    var onLevels: ((_ meetingRMS: Float, _ micRMS: Float, _ connected: Bool, _ paused: Bool) -> Void)?
    var onLog: ((String) -> Void)?
    /// Fired when the chosen video source became unavailable and capture fell
    /// back to something else (e.g. the selected window closed, so the whole
    /// display is now being recorded). Privacy-relevant, so it is surfaced
    /// rather than logged quietly.
    var onVideoFallback: ((String) -> Void)?

    /// The callId of the active/most-recent stream (for "Open in LMA" deep link).
    private(set) var activeCallId: String = ""

    // Settings (persisted by the GUI, applied at start). Empty = use the
    // config/CLI value, so the headless CLI path is completely unaffected.
    /// Speaker label for the mic channel (ch_1 → agentId). GUI default: the
    /// signed-in email.
    var micLabel: String = ""
    /// Speaker label for the system-audio channel (ch_0 → fromNumber).
    var systemLabel: String = ""
    /// Ask Transcribe to tell apart individual voices on the system/meeting
    /// channel (ch_0), appending (spk_0), (spk_1), … to systemLabel.
    ///
    /// `nil` means "not set by the GUI", so the config/CLI value
    /// (--diarize-system / LMA_DIARIZE_SYSTEM) stands — the same convention the
    /// empty-string labels above use. A plain `Bool` would default to false and
    /// silently override the CLI flag, since the headless path never pushes
    /// settings to the controller.
    var diarizeSystemChannel: Bool?
    /// Same for the mic channel (ch_1) — a shared conference-room microphone.
    var diarizeMicChannel: Bool?
    /// CoreAudio UID of the mic to capture from. Empty = system default.
    var micDeviceUID: String = ""
    /// Also capture and stream desktop video (screen or window). Default off.
    var videoEnabled: Bool = false
    /// Persisted video source id ("display:<id>" / "window:<id>"; "" = main display).
    var videoSourceID: String = ""
    /// True while a video stream is running for the active call (UI badge).
    private(set) var isVideoActive: Bool = false

    // Auto-stop after N minutes of silence (SilenceAutoStop.swift). Off by default.
    /// Minutes, 0 = off, set by the GUI from Settings. A launch value
    /// (--auto-stop-silence / LMA_AUTO_STOP_SILENCE, config.autoStopSilenceMinutes)
    /// wins over it for that run. nil = no GUI value.
    var autoStopSilenceMinutes: Int?
    /// The warning before an auto-stop (main queue): seconds left, or nil when the
    /// warning ends (sound returned, paused, Keep recording, or the recording stopped).
    var onAutoStopWarning: ((Int?) -> Void)?
    /// The recording is being stopped for silence (main queue), with the reason.
    /// Fired just before the normal stop().
    var onAutoStopped: ((String) -> Void)?
    /// The timer for the current recording. Used on the main queue only.
    private var silenceTimer = SilenceAutoStop(minutes: 0)
    /// The auto-stop timeout in force for a recording started now (0 = off).
    var effectiveAutoStopMinutes: Int {
        SilenceAutoStop.normalizedMinutes(config.autoStopSilenceMinutes ?? autoStopSilenceMinutes ?? 0)
    }

    // Meeting consent (see Consent.swift). Set by the GUI (or the CLI) before
    // start(); nil when the deployment needs no consent step.
    /// The `consent` field of START.
    var consentPayload: [String: Any]?
    /// An evidence screenshot taken before Start, sent once after START.
    var consentEvidenceJPEG: Data?
    /// A CONSENT_STATE frame for the active meeting (main queue).
    var onConsentState: ((Consent.State) -> Void)?
    /// An opt-in meeting's video lane waits for its consent: the transcriber
    /// refuses a video stream until the meeting may be captured.
    private var videoAwaitsConsent = false
    private var consentAllowsCapture = false

    /// The deployment's consent settings, read from the transcriber (see
    /// ConsentSettingsFetcher). nil when it did not answer.
    func fetchConsentSettings() async -> Consent.Settings? {
        guard !config.accessToken.isEmpty else { return nil }
        return await ConsentSettingsFetcher.fetch(config: config, tokens: tokenStore)
    }

    /// The user reported that a participant objected. The transcriber stops
    /// transcribing and recording at once, ends the meeting and records the
    /// objection, so this stops capture without an END of its own.
    func reportObjection(participantName: String) {
        guard let sock = socket else { return }
        sock.sendConsentFrame(Consent.objectionFrame(participantName: participantName))
        log(sock.isConnected
            ? "Objection reported — recording stopped."
            : "Recording stopped. The connection was down, so the objection may not have been "
              + "recorded on the meeting.")
        // A moment for the frame to go out before the socket closes.
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in
            // Unless the transcriber's answer to the objection already stopped it.
            guard let self = self, self.socket === sock, self.state == .streaming else { return }
            self.stop(sendEnd: false)
        }
    }

    /// An evidence screenshot taken while streaming: sent for this meeting now.
    func sendConsentEvidence(_ jpeg: Data, note: String) {
        guard let frame = Consent.evidenceFrame(jpeg: jpeg, capturedAt: Date(), note: note) else {
            log("The evidence screenshot is too large to send.")
            return
        }
        socket?.sendConsentFrame(frame)
    }

    /// The transcriber's word on this meeting's consent. captureAllowed false
    /// means it has ended the meeting: stop here too, with no END.
    private func handleConsentState(_ state: Consent.State, from sock: TranscriberSocket) {
        onConsentState?(state)
        guard socket === sock else { return }
        if state.captureAllowed == true {
            consentAllowsCapture = true
            if videoAwaitsConsent, self.state == .streaming {
                videoAwaitsConsent = false
                startVideoIfEnabled()
            }
        }
        guard state.stopsCapture else { return }
        let text = Consent.describe(state)
        log(text)
        // An objection ends a meeting that was recorded until then; anything
        // else (refused, consent not recorded) means nothing was captured.
        let objected = state.status == "objected" || state.code == "OBJECTION_RECEIVED"
        stop(then: objected ? nil : .error(text), sendEnd: false)
    }

    init(config: Config) {
        self.config = config
        // A token supplied up front (LMA_ACCESS_TOKEN / --token, plus an optional
        // --refresh-token) deserves the same upkeep as one we signed in for.
        if !config.accessToken.isEmpty { installTokenStore() }
    }

    var state: State { lock.lock(); defer { lock.unlock() }; return _state }

    private func setState(_ s: State) {
        lock.lock(); _state = s; lock.unlock()
        DispatchQueue.main.async { [weak self] in self?.onStateChange?(s) }
    }

    private func log(_ msg: String) {
        DispatchQueue.main.async { [weak self] in self?.onLog?(msg) }
    }

    // MARK: - Auth

    /// Sign in via SRP and store tokens on the config. `password` is not retained.
    func login(username: String, password: String) async -> Bool {
        setState(.signingIn)
        do {
            let tokens = try await SRP.login(
                username: username, password: password,
                poolId: config.userPoolId, clientId: config.clientId,
                region: config.effectiveRegion)
            config.username = username
            config.accessToken = tokens.accessToken
            config.idToken = tokens.idToken
            // KEEP the refresh token. Discarding it here is the root cause of
            // issue #535 — without it the ~1 h access token cannot be renewed and
            // the app can only recover by being quit and relaunched.
            config.refreshToken = tokens.refreshToken
            installTokenStore()
            log("Signed in as \(username)")
            setState(.authenticated)
            return true
        } catch {
            log("Login failed: \(error)")
            setState(.error("\(error)"))
            return false
        }
    }

    /// Build the refresher for the tokens now on `config` and start its proactive
    /// schedule. Refreshed tokens are mirrored back onto `config` so everything
    /// that reads it (isAuthenticated, sockets created later) stays correct.
    private func installTokenStore() {
        // Retire any previous refresher first. Nothing reachable installs a store
        // while another is live (the sign-in form only appears once the tokens are
        // cleared), but an in-flight refresh on an abandoned store would write its
        // stale token onto `config` through onRefresh and clobber the new session.
        // One line to make that unrepresentable rather than merely unreachable.
        tokenStore?.invalidate()
        let store = TokenStore(accessToken: config.accessToken, idToken: config.idToken,
                               refreshToken: config.refreshToken,
                               clientId: config.clientId, region: config.effectiveRegion)
        store.onRefresh = { [weak self] access, id in
            self?.config.accessToken = access
            self?.config.idToken = id
        }
        store.onLog = { [weak self] msg in self?.onLog?(msg) }
        tokenStore = store
        store.armProactiveRefresh()
    }

    /// True when we already have an access token (pasted or from a prior login).
    var isAuthenticated: Bool {
        if case .streaming = state { return true }
        return !config.accessToken.isEmpty || state == .authenticated
    }

    /// Sign out: stop any active stream, clear tokens, return to idle. The
    /// remembered login id (if any) is left intact so the field can prefill.
    func logout() {
        if socket != nil { stop() }
        tokenStore?.invalidate()   // stop refreshing on behalf of a signed-out user
        tokenStore = nil
        config.accessToken = ""
        config.idToken = ""
        config.refreshToken = ""
        log("Signed out")
        setState(.idle)
    }

    /// The access token was rejected AND could not be renewed (revoked refresh
    /// token, changed password, deleted user). Stop the stream and fall back to
    /// the signed-out state CARRYING the reason, so the popover re-shows the
    /// sign-in form with the error — the macOS counterpart of the Windows tray
    /// app's `OnFatalAuth` handler (windows/Engine/CaptureController.cs).
    ///
    /// This replaces an `exit(1)` inside the socket. A menu-bar app must not kill
    /// itself over a recoverable auth error: the process dying is what forced the
    /// quit-and-relaunch reported in issue #535.
    private func handleFatalAuth(_ message: String) {
        log("Token rejected — sign in again.")
        tokenStore?.invalidate()
        tokenStore = nil
        // Clearing the tokens is what makes `isAuthenticated` false, and that is
        // what puts the sign-in form (and this error text) back on screen.
        config.accessToken = ""
        config.idToken = ""
        config.refreshToken = ""
        if socket != nil {
            stop(then: .error(message))
        } else {
            setState(.error(message))
        }
    }

    // MARK: - Streaming lifecycle

    /// Whether this download can continue an existing meeting: its
    /// lma-config.json names LMA's REST API (apiEndpoint) or, from an older
    /// stack, its AppSync endpoint (graphqlEndpoint).
    var canContinueMeetings: Bool {
        MeetingReopen.target(apiEndpoint: config.apiEndpoint, graphqlEndpoint: config.graphqlEndpoint) != nil
    }

    /// Ask LMA to reopen an existing meeting for one more capture session
    /// (MeetingReopen.swift). On success, pass the answer's callId and session
    /// number to start(callId:sessionNumber:).
    func reopenMeeting(callId: String) async -> Result<MeetingReopen.Session, MeetingReopen.Failure> {
        guard canContinueMeetings else { return .failure(.notConfigured) }
        if let tokens = tokenStore, tokens.needsRefreshBeforeUse {
            _ = await tokens.refreshIfNeeded()
        }
        let idToken = tokenStore?.idToken ?? config.idToken
        // The REST API takes the ID token only; AppSync also took the access token.
        let onRest: Bool
        if case .rest = MeetingReopen.target(apiEndpoint: config.apiEndpoint,
                                             graphqlEndpoint: config.graphqlEndpoint) {
            onRest = true
        } else {
            onRest = false
        }
        let token = idToken.isEmpty && !onRest ? (tokenStore?.accessToken ?? config.accessToken) : idToken
        guard !token.isEmpty else { return .failure(.unavailable("You are not signed in.")) }
        return await MeetingReopen.reopen(apiEndpoint: config.apiEndpoint, graphqlEndpoint: config.graphqlEndpoint,
                                          token: token, callId: callId)
    }

    /// Begin capture + streaming. Uses a fresh callId per session unless the
    /// caller set one on the config. Safe to call only when authenticated.
    ///
    /// `sessionNumber` is set only to continue an existing meeting: the session
    /// reopenMeeting answered for `callId`. 0 (the default) starts a new meeting.
    func start(callId: String? = nil, sessionNumber: Int = 0) {
        guard !config.accessToken.isEmpty else { setState(.error("Not signed in")); return }
        setState(.starting)

        config.callId = Config.sessionCallId(requested: callId, configured: config.configuredCallId)
        config.sessionNumber = sessionNumber
        activeCallId = config.callId

        // Apply Settings overrides: speaker labels ride the START frame as
        // agentId (mic/ch_1) and fromNumber (system/ch_0).
        if !micLabel.isEmpty { config.agentId = micLabel }
        if !systemLabel.isEmpty { config.fromNumber = systemLabel }
        // Per-channel speaker identification: only the GUI sets these, so leave
        // the CLI/env value alone when nil.
        if let d = diarizeSystemChannel { config.diarizeSystemChannel = d }
        if let d = diarizeMicChannel { config.diarizeMicChannel = d }

        let sock = TranscriberSocket(config: config, tokens: tokenStore)
        let mix = StereoMixer(sampleRate: config.sampleRate) { [weak sock] chunk in sock?.sendPCM(chunk) }
        let cap = AudioCapture(mixer: mix, targetRate: config.sampleRate, micDeviceUID: micDeviceUID)

        sock.onStateChange = { connected in mix.setConnected(connected) }
        sock.consent = consentPayload
        consentAllowsCapture = false
        videoAwaitsConsent = (consentPayload?["mode"] as? String) == Consent.Mode.optIn.rawValue
        if let jpeg = consentEvidenceJPEG,
           let frame = Consent.evidenceFrame(jpeg: jpeg, capturedAt: Date(),
                                             note: "Captured in the Desktop Capture App before recording started") {
            sock.sendConsentFrame(frame)
        }
        sock.onConsentState = { [weak self, weak sock] state in
            DispatchQueue.main.async {
                guard let self = self, let sock = sock else { return }
                self.handleConsentState(state, from: sock)
            }
        }
        sock.onFatalAuth = { [weak self] msg in
            DispatchQueue.main.async { self?.handleFatalAuth(msg) }
        }
        mix.onLevels = { [weak self] mRMS, kRMS, connected, paused in
            DispatchQueue.main.async { self?.onLevels?(mRMS, kRMS, connected, paused) }
        }
        mix.onMeter = { [weak self, weak mix] reading in
            DispatchQueue.main.async {
                guard let mix = mix else { return }
                self?.observeSilence(reading, mixer: mix)
            }
        }

        silenceTimer = SilenceAutoStop(minutes: effectiveAutoStopMinutes)
        socket = sock; mixer = mix; capture = cap

        sock.connect()
        mix.start()
        audioStartDate = Date()
        // Retained + cancelled by stop(): mic/screen capture can take seconds to
        // come up (a Screen Recording prompt blocks it), and without the
        // cancellation checks a stop that lands first — notably the fatal-auth
        // path — would have its final state overwritten by `.streaming` and
        // would start a video lane after teardown.
        startTask = Task { [weak self] in
            do {
                try await cap.start()
                guard !Task.isCancelled else { return }
                self?.log("Streaming \(self?.activeCallId ?? "")")
                self?.setState(.streaming)
                self?.startVideoWhenConsentAllows()
            } catch {
                guard !Task.isCancelled else { return }
                self?.log("Capture failed: \(error)")
                self?.setState(.error("\(error)"))
            }
        }
    }

    /// Start the video lane now, or, for an opt-in meeting whose consent has not
    /// yet allowed capture, when it does (handleConsentState). On the main queue,
    /// where the consent state is kept.
    private func startVideoWhenConsentAllows() {
        DispatchQueue.main.async { [weak self] in
            guard let self = self, self.state == .streaming else { return }
            if self.videoAwaitsConsent && !self.consentAllowsCapture { return }
            self.videoAwaitsConsent = false
            self.startVideoIfEnabled()
        }
    }

    /// Start the optional desktop-video lane: a second SCK stream feeding
    /// fMP4 segments over a second websocket. Failures here never touch the
    /// audio path — video is best-effort.
    private func startVideoIfEnabled() {
        guard videoEnabled else { return }
        let vSock = VideoSocket(config: config)
        let vCap = VideoCapture(sourceID: videoSourceID) { [weak vSock] segment in
            vSock?.sendSegment(segment)
        }
        // The offset between audio-stream start and the first video frame lets
        // the server align video with the transcript timeline when muxing.
        vCap.onFirstFrame = { [weak self, weak vSock] in
            guard let self = self, let start = self.audioStartDate,
                  let first = self.videoCapture?.firstFrameDate else { return }
            vSock?.videoTimeOffsetMs = max(0, Int(first.timeIntervalSince(start) * 1000))
        }
        // Surface a source fallback (chosen window gone → whole screen).
        vCap.onFallback = { [weak self] message in
            self?.onVideoFallback?(message)
        }
        // Buffer overflow during a long outage (or a server without video
        // support): abandon video for this call; audio continues.
        vSock.onOverflow = { [weak self] in
            self?.stopVideo(sendEnd: false)
            self?.log("Screen video stopped (connection lost); audio unaffected")
        }
        // The transcriber refused the video (screen video is off for the
        // deployment) or stopped it for the meeting's consent: stop the video
        // lane for this meeting, without END_VIDEO, and say why. Audio continues.
        vSock.onRefused = { [weak self] message in
            self?.stopVideo(sendEnd: false)
            self?.log(message)
            self?.onVideoFallback?(message)
        }
        videoSocket = vSock
        videoCapture = vCap
        vSock.connect()
        Task { [weak self] in
            do {
                try await vCap.start()
                self?.isVideoActive = true
                self?.log("Streaming with screen video")
            } catch {
                self?.log("Screen video failed to start (audio unaffected): \(error)")
                self?.stopVideo(sendEnd: false)
            }
        }
    }

    /// Tear down the video lane. When `sendEnd`, flush the encoder's final
    /// segments and send END_VIDEO so the server finalizes the recording.
    private func stopVideo(sendEnd: Bool) {
        guard videoSocket != nil || videoCapture != nil else { return }
        isVideoActive = false
        let vCap = videoCapture
        let vSock = videoSocket
        videoCapture = nil
        videoSocket = nil
        Task {
            // Stopping the writer flushes remaining fMP4 segments through the
            // onSegment callback BEFORE we send END_VIDEO/close.
            await vCap?.stop()
            if sendEnd {
                vSock?.beginClose()
                vSock?.sendEnd()
                try? await Task.sleep(nanoseconds: 400_000_000)
                vSock?.close()
            } else {
                vSock?.close()
            }
        }
    }

    /// Stop: send END, tear down capture + socket, return to authenticated/idle.
    ///
    /// `finalState` overrides where we land. The fatal-auth path needs it: this
    /// teardown finishes asynchronously and would otherwise overwrite the error
    /// state with `.idle`, swallowing the reason the stream stopped.
    ///
    /// `sendEnd` is false when the transcriber already ended the meeting for its
    /// consent; the video lane is then closed without END_VIDEO too, since the
    /// server finalized it.
    func stop(then finalState: State? = nil, sendEnd: Bool = true) {
        setState(.stopping)
        endSilenceTimer()
        startTask?.cancel()      // don't let a late capture bring-up undo this
        startTask = nil
        stopVideo(sendEnd: sendEnd)
        capture?.stop()
        mixer?.stop()
        socket?.beginClose()   // mark intentional first so teardown stays quiet
        if sendEnd { socket?.sendEnd() }
        let sock = socket
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { [weak self] in
            sock?.close()
            self?.socket = nil; self?.mixer = nil; self?.capture = nil
            if let final = finalState {
                self?.setState(final)
            } else {
                self?.setState(self?.config.accessToken.isEmpty == true ? .idle : .authenticated)
            }
        }
    }

    // MARK: - Auto-stop after silence

    /// One per-second reading of the captured audio from the active mixer (main
    /// queue). Paused is asked of the mixer.
    private func observeSilence(_ reading: SilenceAutoStop.Reading, mixer mix: StereoMixer) {
        guard mixer === mix, state == .streaming else { return }
        handleSilence(silenceTimer.observe(reading, paused: mix.isPaused))
    }

    /// The user chose Keep recording: a full silence window starts again (main queue).
    func keepRecording() {
        guard state == .streaming else { return }
        let event = silenceTimer.keepRecording()
        handleSilence(event)
        if event == .warningCleared { log("Recording continues.") }
    }

    private func handleSilence(_ event: SilenceAutoStop.Event) {
        switch event {
        case .none:
            break
        case .warningStarted(let secondsLeft), .countdown(let secondsLeft):
            onAutoStopWarning?(secondsLeft)
        case .warningCleared:
            onAutoStopWarning?(nil)
        case .timedOut:
            // Exactly what the Stop button does: END, then capture and socket
            // torn down, so LMA finalizes the meeting as for a manual stop.
            let reason = SilenceAutoStop.stopReason(minutes: silenceTimer.minutes)
            log(reason)
            onAutoStopWarning?(nil)
            onAutoStopped?(reason)
            stop()
        }
    }

    /// Disarm the timer when a recording ends, and end any warning on screen.
    private func endSilenceTimer() {
        let wasWarning = silenceTimer.isWarning
        silenceTimer = SilenceAutoStop(minutes: 0)
        if wasWarning { DispatchQueue.main.async { [weak self] in self?.onAutoStopWarning?(nil) } }
    }

    // MARK: - Controls (no-ops when not streaming)

    func setPaused(_ p: Bool) { mixer?.setPaused(p); videoCapture?.setPaused(p) }
    func setMicMuted(_ m: Bool) { mixer?.setMicMuted(m) }
    func setMeetingMuted(_ m: Bool) { mixer?.setMeetingMuted(m) }

    var isPaused: Bool { mixer?.isPaused ?? false }
    var isMicMuted: Bool { mixer?.isMicMuted ?? false }
    var isMeetingMuted: Bool { mixer?.isMeetingMuted ?? false }

    /// URL to open the active meeting in the LMA web UI, or the meetings list if
    /// nothing is streaming.
    ///
    /// Uses the configured `webEndpoint` (the web-app CloudFront distribution),
    /// which is DIFFERENT from the WebSocket endpoint host — deriving it from the
    /// WS host yields a 404. Only if webEndpoint is unset do we fall back to the
    /// WS host (best effort).
    func lmaURL() -> URL? {
        var base = config.webEndpoint
        if base.isEmpty {
            guard let comps = URLComponents(string: config.endpoint), let host = comps.host else { return nil }
            base = "https://\(host)/"
        }
        // Normalize to "https://host/" (strip any trailing slash, then add one).
        if base.hasSuffix("/") { base.removeLast() }
        var s = "\(base)/#/calls"
        if !activeCallId.isEmpty {
            // encodeURIComponent-equivalent: encode everything not URL-safe
            // (the web UI uses encodeURIComponent, and callIds contain spaces/colons).
            let allowed = CharacterSet(charactersIn:
                "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.!~*'()")
            let enc = activeCallId.addingPercentEncoding(withAllowedCharacters: allowed) ?? activeCallId
            s += "/" + enc
        }
        return URL(string: s)
    }
}
