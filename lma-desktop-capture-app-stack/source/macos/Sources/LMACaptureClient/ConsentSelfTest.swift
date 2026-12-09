import Foundation

/// `--selftest` cases for the meeting consent step (Consent.swift), as
/// (name, got, want). Kept apart from SelfTest.swift and free of anything but
/// Foundation, so the same cases also run where the rest of the app does not
/// build. The Windows client's SelfTest.cs checks the same behaviour.
enum ConsentSelfTest {
    static func cases() -> [(String, String, String)] {
        var out: [(String, String, String)] = []
        func check(_ name: String, _ got: String, _ want: String) { out.append((name, got, want)) }

        // Frames from the transcriber.
        let settingsJSON = """
        {"event":"CONSENT_SETTINGS","available":true,"mode":"opt_in","rule":"owner_attests","supported":true,
         "noticeTemplate":"{LMA_USER} would like to record {meeting}. Reply \\"{consent_phrase}\\".",
         "consentPhrase":"I consent","objectionPhrase":"I object"}
        """
        guard case .settings(let optIn)? = Consent.parseFrame(settingsJSON) else {
            check("CONSENT_SETTINGS parses", "nil", "settings")
            return out
        }
        check("settings: mode", optIn.mode.rawValue, "opt_in")
        check("settings: no retentionText is empty", optIn.retentionText, "")
        if case .settings(let withRetention)? = Consent.parseFrame(
            "{\"event\":\"CONSENT_SETTINGS\",\"available\":true,\"mode\":\"notify\",\"retentionText\":\"Kept.\"}") {
            check("settings: retentionText", withRetention.retentionText, "Kept.")
        } else {
            check("settings: retentionText", "nil", "Kept.")
        }
        check("settings: required", "\(optIn.required)", "true")
        var off = optIn; off.mode = .off
        check("settings: off needs no step", "\(off.required)", "false")
        var unavailable = optIn; unavailable.available = false
        check("settings: unavailable needs no step", "\(unavailable.required)", "false")
        check("non-consent frame is ignored", "\(Consent.parseFrame("{\"event\":\"OTHER\"}") == nil)", "true")
        check("non-JSON frame is ignored", "\(Consent.parseFrame("hello") == nil)", "true")

        let stop = Consent.parseFrame("""
        {"event":"CONSENT_STATE","callId":"m","captureAllowed":false,"code":"CONSENT_NOT_RECORDED","message":"Not recorded."}
        """)
        if case .state(let s)? = stop {
            check("state: captureAllowed false stops capture", "\(s.stopsCapture)", "true")
            check("state: message is shown as sent", Consent.describe(s), "Not recorded.")
        } else {
            check("CONSENT_STATE parses", "nil", "state")
        }
        let granted = Consent.parseFrame("{\"event\":\"CONSENT_STATE\",\"captureAllowed\":true,\"status\":\"granted\"}")
        if case .state(let s)? = granted {
            check("state: granted does not stop capture", "\(s.stopsCapture)", "false")
        }
        let evidence = Consent.parseFrame(
            "{\"event\":\"CONSENT_STATE\",\"evidence\":{\"evidenceId\":\"e\",\"stored\":true,\"verdict\":\"inconclusive\"}}")
        if case .state(let s)? = evidence {
            check("state: evidence result is evidence", "\(s.isEvidence)", "true")
            check("state: evidence result keeps capture", "\(s.stopsCapture)", "false")
            check("state: evidence verdict described",
                  Consent.describe(s), "Evidence screenshot stored; the check was inconclusive.")
        }
        let contradicts = Consent.parseFrame(
            "{\"event\":\"CONSENT_STATE\",\"evidence\":{\"evidenceId\":\"e\",\"stored\":true,\"verdict\":\"contradicts\"}}")
        if case .state(let s)? = contradicts {
            check("state: a verdict compared with the record described", Consent.describe(s),
                  "Evidence screenshot stored; the check found something in it that the record does not hold.")
        } else {
            check("CONSENT_STATE with a contradicts verdict parses", "nil", "state")
        }

        // The video sentence: the deployment's, or the shipped one.
        check("settings: shipped video sentence when none is sent", optIn.videoNoticeText, Consent.defaultVideoNoticeText)
        check("settings: video allowed when the answer does not say", "\(optIn.videoAllowed)", "true")
        if case .settings(let custom)? = Consent.parseFrame(
            "{\"event\":\"CONSENT_SETTINGS\",\"available\":true,\"mode\":\"notify\",\"videoNoticeText\":\"Video too.\",\"videoAllowed\":false}") {
            check("settings: video sentence read", custom.videoNoticeText, "Video too.")
            check("settings: video not allowed read", "\(custom.videoAllowed)", "false")
            check("notice: no video sentence when the transcriber takes no video",
                  Consent.noticeWithVideo("Recorded.", settings: custom, videoEnabled: true), "Recorded.")
            var allowed = custom; allowed.videoAllowed = true
            check("notice: video sentence while screen video is on",
                  Consent.noticeWithVideo("Recorded.", settings: allowed, videoEnabled: true), "Recorded. Video too.")
            check("notice: no video sentence while screen video is off",
                  Consent.noticeWithVideo("Recorded.", settings: allowed, videoEnabled: false), "Recorded.")
        } else {
            check("CONSENT_SETTINGS with a video sentence parses", "nil", "settings")
        }
        check("shipped video sentence",
              Consent.defaultVideoNoticeText,
              "Video of the meeting, including shared screens and any visible camera feeds, is also recorded.")

        // The notice, filled as the server fills it.
        check("notice placeholders filled",
              Consent.renderNotice(optIn.noticeTemplate, lmaUser: "Ana", meeting: "Sync",
                                   consentPhrase: optIn.consentPhrase, objectionPhrase: optIn.objectionPhrase),
              "Ana would like to record Sync. Reply \"I consent\".")
        check("notice defaults and unknown braces",
              Consent.renderNotice("{LMA_USER}/{meeting}/{other}", lmaUser: "", meeting: "",
                                   consentPhrase: "", objectionPhrase: ""),
              "The meeting organizer/this meeting/{other}")
        check("notice: a value holding a placeholder is not filled again",
              Consent.renderNotice("{LMA_USER}", lmaUser: "{meeting}", meeting: "X",
                                   consentPhrase: "", objectionPhrase: ""),
              "{meeting}")
        check("notice: {retention} filled with the sentences the transcriber gave",
              Consent.renderNotice("{LMA_USER} records. {retention} Nothing yet.", lmaUser: "Ana",
                                   meeting: "", consentPhrase: "", objectionPhrase: "",
                                   retention: "Kept for 90 days."),
              "Ana records. Kept for 90 days. Nothing yet.")
        check("notice: {retention} with no sentences is removed, never shown as written",
              Consent.renderNotice("{LMA_USER} records. {retention} Nothing yet.", lmaUser: "Ana",
                                   meeting: "", consentPhrase: "", objectionPhrase: ""),
              "Ana records. Nothing yet.")

        // Start is held for an unconfirmed opt-in meeting only.
        check("opt-in unconfirmed is held",
              Consent.startBlockedReason(settings: optIn, step: Consent.Step()) ?? "nil",
              "Confirm that everyone agreed before you start.")
        check("opt-in without a method is held",
              Consent.startBlockedReason(settings: optIn, step: Consent.Step(confirmed: true)) ?? "nil",
              "Choose how everyone agreed.")
        check("opt-in confirmed starts",
              Consent.startBlockedReason(settings: optIn,
                                         step: Consent.Step(confirmed: true, method: .chat)) ?? "nil",
              "nil")
        var notify = optIn; notify.mode = .notify
        check("notify starts unconfirmed",
              Consent.startBlockedReason(settings: notify, step: Consent.Step()) ?? "nil", "nil")
        check("no settings starts", Consent.startBlockedReason(settings: nil, step: Consent.Step()) ?? "nil", "nil")
        var unsupported = optIn; unsupported.supported = false; unsupported.reason = "Use a Virtual Participant."
        check("unsupported rule is held",
              Consent.startBlockedReason(settings: unsupported,
                                         step: Consent.Step(confirmed: true, method: .verbal)) ?? "nil",
              "Use a Virtual Participant.")

        // What START carries.
        let payload = Consent.payload(settings: optIn,
                                      step: Consent.Step(confirmed: true, method: .inviteTerms, statement: "  in the invite "),
                                      lmaUser: "Ana", meetingName: "Sync", noticeText: "N")
        check("payload: mode", payload["mode"] as? String ?? "-", "opt_in")
        check("payload: confirmed", "\(payload["confirmed"] as? Bool ?? false)", "true")
        check("payload: method", payload["method"] as? String ?? "-", "invite_terms")
        check("payload: note trimmed", payload["statement"] as? String ?? "-", "in the invite")
        check("payload: client named", payload["client"] as? String ?? "-", Consent.clientName)
        let bare = Consent.payload(settings: notify, step: Consent.Step(), lmaUser: "Ana", meetingName: "", noticeText: "N")
        check("payload: no method or note when none given",
              "\(bare["method"] == nil && bare["statement"] == nil)", "true")

        let notShown = Consent.payload(settings: .notShown, step: Consent.Step(), lmaUser: "Ana",
                                       meetingName: "", noticeText: "")
        check("payload without a step says mode off, unconfirmed",
              "\(notShown["mode"] as? String ?? "-")|\(notShown["confirmed"] as? Bool ?? true)", "off|false")

        // Objection and evidence frames.
        let objection = Consent.objectionFrame(participantName: " Bo Chen ")
        check("objection frame", "\(objection["callEvent"] as? String ?? "-")|\(objection["participantName"] as? String ?? "-")|\(objection["source"] as? String ?? "-")",
              "CONSENT_OBJECTION|Bo Chen|voice")
        check("objection without a name omits it",
              "\(Consent.objectionFrame(participantName: "  ")["participantName"] == nil)", "true")
        let jpeg = Data([0xff, 0xd8, 0xff, 0xe0, 0x01])
        let frame = Consent.evidenceFrame(jpeg: jpeg, capturedAt: Date(timeIntervalSince1970: 0), note: "n")
        check("evidence frame image", frame?["image"] as? String ?? "-", "data:image/jpeg;base64,/9j/4AE=")
        check("evidence frame time", frame?["capturedAt"] as? String ?? "-", "1970-01-01T00:00:00.000Z")
        check("evidence over the checker limit is not sent",
              "\(Consent.evidenceFrame(jpeg: Data(count: Consent.maxEvidenceBytes + 1), capturedAt: Date(), note: "") == nil)",
              "true")
        return out
    }
}
