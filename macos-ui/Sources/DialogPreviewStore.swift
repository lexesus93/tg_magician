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

    func open(dialogId: Int, projectPath: String, venvActivatePath: String, forceRefresh: Bool = false) {
        guard dialogId != 0 else { return }
        guard !projectPath.isEmpty, !venvActivatePath.isEmpty else { return }
        if !forceRefresh, cache[dialogId] != nil { return }
        if inFlight.contains(dialogId) { return }
        inFlight.insert(dialogId)
        stateByDialog[dialogId] = DialogPreviewState(payload: cache[dialogId], isLoading: true, error: nil)
        objectWillChange.send()

        let gen = generation
        Task.detached(priority: .utility) { [projectPath, venvActivatePath] in
            defer {
                Task { @MainActor in
                    self.inFlight.remove(dialogId)
                }
            }

            let ep = projectPath.replacingOccurrences(of: "\"", with: "\\\"")
            let ev = venvActivatePath.replacingOccurrences(of: "\"", with: "\\\"")
            let base = "cd \"\(ep)\" && source \"\(ev)\" && python -m tg_magician"
            let shell = forceRefresh
                ? "\(base) dialog-preview-refresh \(dialogId) --limit 20"
                : "\(base) dialog-preview-json \(dialogId) --limit 20"

            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/zsh")
            p.arguments = ["-lc", shell]
            p.currentDirectoryURL = URL(fileURLWithPath: projectPath, isDirectory: true)

            let outPipe = Pipe()
            let errPipe = Pipe()
            p.standardOutput = outPipe
            p.standardError = errPipe

            do {
                try p.run()
            } catch {
                await MainActor.run {
                    self.setState(
                        dialogId: dialogId,
                        gen: gen,
                        isLoading: false,
                        error: "Не удалось запустить команду превью: \(error.localizedDescription)"
                    )
                }
                return
            }

            // Если Python/Telethon зависнет (например, ждёт интерактивный ввод) — не держим UI вечно.
            let timeoutSeconds: UInt64 = 20
            let timeoutTask = Task.detached(priority: .utility) {
                try? await Task.sleep(nanoseconds: timeoutSeconds * 1_000_000_000)
                if p.isRunning {
                    p.terminate()
                }
            }

            let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
            let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()
            timeoutTask.cancel()

            if p.terminationStatus != 0 {
                let es = String(data: errData, encoding: .utf8) ?? ""
                let msg = es.split(whereSeparator: \.isNewline).suffix(12).joined(separator: "\n")
                let baseMsg: String = {
                    // 15 = SIGTERM, может быть от нашего timeout
                    if p.terminationReason == .uncaughtSignal, p.terminationStatus == 15 {
                        return "Таймаут: превью не успело загрузиться за \(timeoutSeconds)с. Возможно, требуется логин Telegram или сеть недоступна."
                    }
                    return "Команда завершилась с ошибкой."
                }()
                await MainActor.run {
                    guard self.generation == gen else { return }
                    self.stateByDialog[dialogId] = DialogPreviewState(payload: self.cache[dialogId], isLoading: false, error: msg.isEmpty ? baseMsg : msg)
                    self.objectWillChange.send()
                }
                return
            }

            guard let data = (String(data: outData, encoding: .utf8) ?? "").data(using: .utf8) else { return }
            guard let resp = try? JSONDecoder().decode(DialogPreviewPayload.self, from: data) else {
                let os = String(data: outData, encoding: .utf8) ?? ""
                let snippet = os.trimmingCharacters(in: .whitespacesAndNewlines).prefix(600)
                await MainActor.run {
                    guard self.generation == gen else { return }
                    self.stateByDialog[dialogId] = DialogPreviewState(payload: self.cache[dialogId], isLoading: false, error: "Не удалось распарсить ответ Python.\n\(snippet)")
                    self.objectWillChange.send()
                }
                return
            }

            await MainActor.run {
                // Если за время загрузки была "свежая" операция (generation поменялась) — не кладём в кэш.
                guard self.generation == gen else { return }
                self.cache[resp.dialog_id] = resp
                self.stateByDialog[resp.dialog_id] = DialogPreviewState(payload: resp, isLoading: false, error: nil)
                self.objectWillChange.send()
            }

            // Если в SQLite пусто — автоматически подтягиваем из Telegram один раз за сессию.
            if !forceRefresh, resp.messages.isEmpty {
                await MainActor.run {
                    if !self.refreshedOnceThisSession.contains(dialogId) {
                        self.refreshedOnceThisSession.insert(dialogId)
                        self.open(dialogId: dialogId, projectPath: projectPath, venvActivatePath: venvActivatePath, forceRefresh: true)
                    }
                }
            }
        }
    }
}

