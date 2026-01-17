import Foundation
import AppKit

@MainActor
final class AvatarStore: ObservableObject {
    private let cache = NSCache<NSString, NSImage>()
    private var queuedKeys: Set<String> = []
    private var pending: [String: PendingRequest] = [:]
    private var pendingFlushTask: Task<Void, Never>?
    private var inFlightBatches: Int = 0
    private var backlogBatches: [[PendingRequest]] = []
    private var negativeCacheUntil: [String: Date] = [:]
    private var latestKeyByDialog: [Int: String] = [:]

    private let maxBatchSize = 24
    private let maxConcurrentBatches = 2
    private let batchDelayMs: UInt64 = 150
    private let negativeTtlSeconds: TimeInterval = 600

    private struct PendingRequest {
        let dialogId: Int
        let photoId: Int
        let key: String
        let projectPath: String
        let apiBaseUrl: String
    }

    func image(
        dialogId: Int,
        photoId: Int?,
        projectPath: String,
        apiBaseUrl: String
    ) -> NSImage? {
        guard dialogId != 0, let photoId else { return nil }
        guard !projectPath.isEmpty, !apiBaseUrl.isEmpty else { return nil }

        let key = "\(dialogId):\(photoId)"
        if let img = cache.object(forKey: key as NSString) {
            return img
        }

        if let until = negativeCacheUntil[key], until > Date() {
            return nil
        }

        if let prev = latestKeyByDialog[dialogId], prev != key {
            cache.removeObject(forKey: prev as NSString)
        }
        latestKeyByDialog[dialogId] = key

        if queuedKeys.contains(key) {
            return nil
        }
        queuedKeys.insert(key)
        pending[key] = PendingRequest(
            dialogId: dialogId,
            photoId: photoId,
            key: key,
            projectPath: projectPath,
            apiBaseUrl: apiBaseUrl
        )
        scheduleFlush()

        return nil
    }

    private func scheduleFlush() {
        if pendingFlushTask != nil {
            return
        }
        pendingFlushTask = Task { [batchDelayMs] in
            try? await Task.sleep(nanoseconds: batchDelayMs * 1_000_000)
            await MainActor.run {
                self.pendingFlushTask = nil
                self.flushPending()
            }
        }
    }

    private func flushPending() {
        guard !pending.isEmpty else { return }
        let values = Array(pending.values)
        pending.removeAll()

        let grouped = Dictionary(grouping: values) { req in
            "\(req.apiBaseUrl)||\(req.projectPath)"
        }

        for (_, items) in grouped {
            var batch: [PendingRequest] = []
            for req in items {
                batch.append(req)
                if batch.count >= maxBatchSize {
                    enqueueBatch(batch)
                    batch = []
                }
            }
            if !batch.isEmpty {
                enqueueBatch(batch)
            }
        }
    }

    private func enqueueBatch(_ batch: [PendingRequest]) {
        if inFlightBatches < maxConcurrentBatches {
            startBatch(batch)
        } else {
            backlogBatches.append(batch)
        }
    }

    private func startBatch(_ batch: [PendingRequest]) {
        inFlightBatches += 1
        Task.detached(priority: .utility) { [batch] in
            let result = await Self.fetchBatch(batch)
            await MainActor.run {
                self.applyBatchResult(batch: batch, result: result)
            }
        }
    }

    private static func fetchBatch(_ batch: [PendingRequest]) async -> [String: String]? {
        guard let first = batch.first else { return nil }
        let ids = batch.map { String($0.dialogId) }.joined(separator: ",")
        let cmd = "python -m tg_magician avatar-fetch-batch --ids \"\(ids)\""
        do {
            let client = ApiClient(baseUrl: first.apiBaseUrl)
            let resp = try await client.exec(command: cmd)
            guard resp.exit_code == 0 else { return nil }
            guard let data = resp.stdout.data(using: .utf8) else { return nil }
            return try JSONDecoder().decode([String: String].self, from: data)
        } catch {
            return nil
        }
    }

    private func applyBatchResult(batch: [PendingRequest], result: [String: String]?) {
        let now = Date()
        let until = now.addingTimeInterval(negativeTtlSeconds)
        let res = result ?? [:]
        var didUpdate = false

        for req in batch {
            queuedKeys.remove(req.key)

            let path = res[String(req.dialogId)] ?? ""
            if path.isEmpty {
                negativeCacheUntil[req.key] = until
                continue
            }

            let url: URL = {
                if path.hasPrefix("/") {
                    return URL(fileURLWithPath: path)
                }
                return URL(fileURLWithPath: req.projectPath).appendingPathComponent(path)
            }()

            guard let img = NSImage(contentsOf: url) else {
                negativeCacheUntil[req.key] = until
                continue
            }

            if "\(req.dialogId):\(req.photoId)" != (latestKeyByDialog[req.dialogId] ?? "") {
                continue
            }
            cache.setObject(img, forKey: req.key as NSString)
            didUpdate = true
        }

        inFlightBatches = max(0, inFlightBatches - 1)
        if inFlightBatches < maxConcurrentBatches, !backlogBatches.isEmpty {
            let next = backlogBatches.removeFirst()
            startBatch(next)
        }
        if didUpdate {
            objectWillChange.send()
        }
    }
}
