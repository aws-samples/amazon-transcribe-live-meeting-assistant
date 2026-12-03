import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// Reads the meeting consent settings from the transcriber before Start.
///
/// The app connects to the transcriber only when a recording starts, so asking
/// what the consent step should show needs a connection of its own: open a
/// socket with the same authentication as TranscriberSocket, send
/// CONSENT_SETTINGS, wait for the answer, close. No meeting is started on it.
///
/// nil when nothing answered in time: a transcriber that predates the consent
/// frames never answers, and the app then shows no step, as before. The server
/// still applies the deployment's settings to the START that follows.
enum ConsentSettingsFetcher {
    static func fetch(config: Config, tokens: TokenStore?, timeout: TimeInterval = 6) async -> Consent.Settings? {
        if let tokens = tokens, tokens.needsRefreshBeforeUse {
            _ = await tokens.refreshIfNeeded()
        }
        let access = tokens?.accessToken ?? config.accessToken
        let idToken = tokens?.idToken ?? config.idToken
        guard !access.isEmpty,
              let body = try? JSONSerialization.data(withJSONObject: Consent.settingsRequest),
              let text = String(data: body, encoding: .utf8) else { return nil }

        let session = URLSession(configuration: .ephemeral)
        defer { session.invalidateAndCancel() }
        // The connection in progress, so the timeout can cancel it.
        let current = CurrentTask()
        return await withTaskGroup(of: Consent.Settings?.self) { group in
            // The capability check and the send are inside the timed task too:
            // both wait on the network, so an unreachable endpoint is bounded by
            // `timeout` rather than by the session's request timeout. The plan
            // has one connection (TranscriberAuth.connectPlan); a send that
            // fails is a connection that did not open, and is not retried.
            group.addTask {
                let support = await TranscriberAuth.tokenProtocolSupport(
                    endpoint: config.endpoint, timeout: min(timeout / 2, 3))
                let plan = TranscriberAuth.connectPlan(support: support)
                var index = 0
                while true {
                    guard let request = TranscriberAuth.upgradeRequest(
                        endpoint: config.endpoint, transport: plan[index], accessToken: access, idToken: idToken)
                    else { return nil }
                    let task = session.webSocketTask(with: request)
                    current.set(task)
                    task.resume()
                    do {
                        try await task.send(.string(text))
                    } catch {
                        task.cancel(with: .normalClosure, reason: nil)
                        guard !Task.isCancelled,
                              let next = TranscriberAuth.nextAttempt(plan, failedAt: index, opened: false)
                        else { return nil }
                        index = next
                        continue
                    }
                    while true {
                        guard let message = try? await task.receive() else { return nil }
                        if case .string(let s) = message, case .settings(let settings)? = Consent.parseFrame(s) {
                            return settings
                        }
                    }
                }
            }
            group.addTask {
                try? await Task.sleep(nanoseconds: UInt64(timeout * 1_000_000_000))
                return nil
            }
            let first = await group.next() ?? nil
            // Cancelling the socket is what ends a receive still waiting.
            current.cancel()
            group.cancelAll()
            return first
        }
    }

    /// The socket a fetch is using now, shared between its connecting task and
    /// the one that ends it.
    private final class CurrentTask: @unchecked Sendable {
        private let lock = NSLock()
        private var task: URLSessionWebSocketTask?
        private var cancelled = false

        func set(_ newTask: URLSessionWebSocketTask) {
            lock.lock(); defer { lock.unlock() }
            task = newTask
            if cancelled { newTask.cancel(with: .normalClosure, reason: nil) }
        }

        func cancel() {
            lock.lock(); defer { lock.unlock() }
            cancelled = true
            task?.cancel(with: .normalClosure, reason: nil)
        }
    }
}
