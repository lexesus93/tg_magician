import Foundation

@MainActor
final class CommandRunner: ObservableObject {
    @Published var isRunning: Bool = false
    @Published var output: String = ""
    @Published var lastExitCode: Int32?
    @Published var lastError: String?
    @Published var lastQRURL: String?
    @Published var isPaused: Bool = false
    @Published var currentCommand: String?

    @Published var progressStage: String?
    @Published var progressMessage: String?
    @Published var progressDone: Int?
    @Published var progressTotal: Int?

    private var jobId: String?
    private var pollTask: Task<Void, Never>?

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
        jobId = nil
    }

    func stop(baseUrl: String) {
        guard let currentJobId = jobId else { return }
        Task {
            let client = ApiClient(baseUrl: baseUrl)
            try? await client.cancel(jobId: currentJobId)
        }
        isPaused = false
    }

    func run(command: String, baseUrl: String) {
        guard !isRunning else { return }
        clear()
        isRunning = true
        currentCommand = command

        pollTask?.cancel()
        pollTask = Task { [weak self] in
            guard let self else { return }
            do {
                let client = ApiClient(baseUrl: baseUrl)
                let resp = try await client.start(command: command)
                self.jobId = resp.job_id
                try await self.pollJob(jobId: resp.job_id, baseUrl: baseUrl)
            } catch {
                self.lastError = "Не удалось запустить задачу: \(error.localizedDescription)"
                self.isRunning = false
            }
        }
    }

    private func pollJob(jobId: String, baseUrl: String) async throws {
        let client = ApiClient(baseUrl: baseUrl)
        var offset = 0
        while true {
            try Task.checkCancellation()
            let status = try await client.jobStatus(jobId: jobId, offset: offset)
            offset = status.next_offset
            await MainActor.run {
                for line in status.logs {
                    append(line)
                }
                if let progress = status.progress {
                    if let stage = progress["stage"]?.value as? String { progressStage = stage }
                    if let msg = progress["msg"]?.value as? String { progressMessage = msg }
                    if let done = progress["done"]?.value as? Int { progressDone = done } else if let done = progress["done"]?.value as? Double { progressDone = Int(done) }
                    if let total = progress["total"]?.value as? Int { progressTotal = total } else if let total = progress["total"]?.value as? Double { progressTotal = Int(total) }
                    if let status = progress["status"]?.value as? String, status == "done" {
                        progressDone = nil
                        progressTotal = nil
                    }
                }
            }
            if status.status != "running" {
                await MainActor.run {
                    if status.status == "done" {
                        lastExitCode = 0
                    } else {
                        lastExitCode = 1
                        if let err = status.error {
                            lastError = err
                        }
                    }
                    isRunning = false
                    isPaused = false
                    self.jobId = nil
                }
                break
            }
            try await Task.sleep(nanoseconds: 800_000_000)
        }
    }

    func pause() {
        // В API-режиме пауза не поддерживается.
        isPaused = false
    }

    func resume() {
        // В API-режиме пауза не поддерживается.
        isPaused = false
    }

    private func append(_ s: String) {
        output += s
        if let range = output.range(of: "tg://login?token=", options: .backwards) {
            let tail = String(output[range.lowerBound...])
            if let end = tail.firstIndex(where: { $0 == "\n" || $0 == "\r" || $0 == " " }) {
                lastQRURL = String(tail[..<end])
            } else {
                lastQRURL = tail.trimmingCharacters(in: .whitespacesAndNewlines)
            }
        }
    }
}
