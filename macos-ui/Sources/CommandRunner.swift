import Foundation
import Darwin

@MainActor
final class CommandRunner: ObservableObject {
    @Published var isRunning: Bool = false
    @Published var output: String = ""
    @Published var lastExitCode: Int32?
    @Published var lastError: String?
    @Published var lastQRURL: String?
    @Published var isPaused: Bool = false
    @Published var currentCommand: String?

    // Прогресс (машиночитаемый) — приходит из Python строками вида:
    // @@progress {"kind":"stage","stage":"dialogs","status":"start","msg":"..."}
    @Published var progressStage: String?
    @Published var progressMessage: String?
    @Published var progressDone: Int?
    @Published var progressTotal: Int?

    private var process: Process?
    private var stdoutTask: Task<Void, Never>?
    private var stderrTask: Task<Void, Never>?

    func clear() {
        output = ""
        lastExitCode = nil
        lastError = nil
        lastQRURL = nil
        progressStage = nil
        progressMessage = nil
        progressDone = nil
        progressTotal = nil
        isPaused = false
        currentCommand = nil
    }

    func stop() {
        isPaused = false
        process?.terminate()
    }

    func run(shellCommand: String, cwd: URL) {
        guard !isRunning else { return }

        isRunning = true
        lastExitCode = nil
        lastError = nil
        progressStage = nil
        progressMessage = nil
        progressDone = nil
        progressTotal = nil
        isPaused = false
        currentCommand = shellCommand

        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/zsh")
        p.arguments = ["-lc", shellCommand]
        p.currentDirectoryURL = cwd

        let outPipe = Pipe()
        let errPipe = Pipe()
        p.standardOutput = outPipe
        p.standardError = errPipe

        func handleProgressLine(_ line: String) -> Bool {
            guard line.hasPrefix("@@progress ") else { return false }
            let jsonText = String(line.dropFirst("@@progress ".count))
            guard let data = jsonText.data(using: .utf8) else { return true }
            do {
                let obj = try JSONSerialization.jsonObject(with: data, options: [])
                guard let dict = obj as? [String: Any] else { return true }
                if let stage = dict["stage"] as? String { progressStage = stage }
                if let msg = dict["msg"] as? String { progressMessage = msg }
                if let done = dict["done"] as? Int { progressDone = done }
                if let total = dict["total"] as? Int { progressTotal = total }
                if let status = dict["status"] as? String, status == "done" {
                    // Для удобства UI: если стадия завершена, сбросим счётчик, но оставим stage/msg.
                    progressDone = nil
                    progressTotal = nil
                }
            } catch {
                // Игнорируем ошибки парсинга прогресса
            }
            return true
        }

        func append(_ s: String) {
            output += s
            // Простая эвристика: ловим tg://login?token=...
            if let range = output.range(of: "tg://login?token=", options: .backwards) {
                let tail = String(output[range.lowerBound...])
                if let end = tail.firstIndex(where: { $0 == "\n" || $0 == "\r" || $0 == " " }) {
                    lastQRURL = String(tail[..<end])
                } else {
                    lastQRURL = tail.trimmingCharacters(in: .whitespacesAndNewlines)
                }
            }
        }

        stdoutTask = Task.detached { [outPipe] in
            do {
                for try await chunk in outPipe.fileHandleForReading.bytes.lines {
                    await MainActor.run {
                        if !handleProgressLine(chunk) {
                            append(chunk + "\n")
                        }
                    }
                }
            } catch {
                await MainActor.run { append("[stdout] read error: \(error)\n") }
            }
        }
        stderrTask = Task.detached { [errPipe] in
            do {
                for try await chunk in errPipe.fileHandleForReading.bytes.lines {
                    await MainActor.run {
                        if !handleProgressLine(chunk) {
                            append(chunk + "\n")
                        }
                    }
                }
            } catch {
                await MainActor.run { append("[stderr] read error: \(error)\n") }
            }
        }

        do {
            try p.run()
        } catch {
            isRunning = false
            lastError = "Не удалось запустить процесс: \(error)"
            return
        }

        process = p
        p.terminationHandler = { proc in
            Task { @MainActor in
                self.lastExitCode = proc.terminationStatus
                self.isRunning = false
                self.isPaused = false
            }
        }
    }

    func pause() {
        guard let proc = process, proc.isRunning else { return }
        if kill(proc.processIdentifier, SIGSTOP) == 0 {
            isPaused = true
        }
    }

    func resume() {
        guard let proc = process, proc.isRunning else { return }
        if kill(proc.processIdentifier, SIGCONT) == 0 {
            isPaused = false
        }
    }
}

