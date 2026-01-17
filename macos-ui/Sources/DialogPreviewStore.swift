import Foundation

struct DialogPreviewMessage: Decodable, Hashable {
    let message_id: Int
    let date: String?
    let sender_id: Int?
    let text: String
}

struct DialogPreviewPayload: Decodable, Hashable {
    let dialog_id: Int
    let messages: [DialogPreviewMessage]
    let refreshed_at: String?
    let source: String?
}

struct DialogPreviewState: Hashable {
    var payload: DialogPreviewPayload?
    var isLoading: Bool
    var error: String?
}

@MainActor
final class DialogPreviewStore: ObservableObject {
    private var cache: [Int: DialogPreviewPayload] = [:]
    private var inFlight: Set<Int> = []
    private var generation: Int = 0
    private var refreshedOnceThisSession: Set<Int> = []
    private var stateByDialog: [Int: DialogPreviewState] = [:]

    private func setState(dialogId: Int, gen: Int, isLoading: Bool, error: String?) {
        guard generation == gen else { return }
        stateByDialog[dialogId] = DialogPreviewState(payload: cache[dialogId], isLoading: isLoading, error: error)
        objectWillChange.send()
    }

    func clear() {
        cache.removeAll()
        inFlight.removeAll()
        generation += 1
        stateByDialog.removeAll()
        refreshedOnceThisSession.removeAll()
        objectWillChange.send()
    }

    func payload(dialogId: Int) -> DialogPreviewPayload? {
        cache[dialogId]
    }

    func state(dialogId: Int) -> DialogPreviewState? {
        stateByDialog[dialogId]
    }

    func open(dialogId: Int, apiBaseUrl: String, forceRefresh: Bool = false) {
        guard dialogId != 0 else { return }
        guard !apiBaseUrl.isEmpty else { return }
        if !forceRefresh, cache[dialogId] != nil { return }
        if inFlight.contains(dialogId) { return }
        inFlight.insert(dialogId)
        stateByDialog[dialogId] = DialogPreviewState(payload: cache[dialogId], isLoading: true, error: nil)
        objectWillChange.send()

        let gen = generation
        Task.detached(priority: .utility) { [apiBaseUrl] in
            defer {
                Task { @MainActor in
                    self.inFlight.remove(dialogId)
                }
            }

            let cmd = forceRefresh
                ? "python -m tg_magician dialog-preview-refresh \(dialogId) --limit 20"
                : "python -m tg_magician dialog-preview-json \(dialogId) --limit 20"

            do {
                let client = ApiClient(baseUrl: apiBaseUrl)
                let resp = try await client.exec(command: cmd)
                if resp.exit_code != 0 {
                    let tail = resp.stderr.split(whereSeparator: \.isNewline).suffix(12).joined(separator: "\n")
                    await MainActor.run {
                        self.setState(dialogId: dialogId, gen: gen, isLoading: false, error: tail)
                    }
                    return
                }
                guard let data = resp.stdout.data(using: .utf8) else { return }
                guard let payload = try? JSONDecoder().decode(DialogPreviewPayload.self, from: data) else {
                    let snippet = resp.stdout.trimmingCharacters(in: .whitespacesAndNewlines).prefix(600)
                    await MainActor.run {
                        self.setState(dialogId: dialogId, gen: gen, isLoading: false, error: "Не удалось распарсить ответ API.\n\(snippet)")
                    }
                    return
                }
                await MainActor.run {
                    guard self.generation == gen else { return }
                    self.cache[payload.dialog_id] = payload
                    self.stateByDialog[payload.dialog_id] = DialogPreviewState(payload: payload, isLoading: false, error: nil)
                    self.objectWillChange.send()
                }

                if !forceRefresh, payload.messages.isEmpty {
                    await MainActor.run {
                        if !self.refreshedOnceThisSession.contains(dialogId) {
                            self.refreshedOnceThisSession.insert(dialogId)
                            self.open(dialogId: dialogId, apiBaseUrl: apiBaseUrl, forceRefresh: true)
                        }
                    }
                }
            } catch {
                await MainActor.run {
                    self.setState(dialogId: dialogId, gen: gen, isLoading: false, error: "Не удалось вызвать API: \(error.localizedDescription)")
                }
            }
        }
    }
}
